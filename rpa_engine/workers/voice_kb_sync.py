"""Local atomic Voice AI Knowledge Base sync worker (JSON + Markdown)."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from rpa_engine import (
    ARTIFACTS_DIR,
    VOICE_KB_JSON_PATH,
    VOICE_KB_MD_PATH,
    load_menu_catalog,
)
from rpa_engine.exceptions import BusinessRuleException
from rpa_engine.parser import find_catalog_item

_WRITE_LOCK = asyncio.Lock()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _seed_or_load_state(catalog: list[dict[str, Any]], now_iso: str) -> dict[str, Any]:
    existing_items_by_name: dict[str, dict[str, Any]] = {}
    if VOICE_KB_JSON_PATH.exists():
        try:
            data = json.loads(VOICE_KB_JSON_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                for entry in data["items"]:
                    if isinstance(entry, dict) and entry.get("display_name"):
                        existing_items_by_name[str(entry["display_name"]).strip().lower()] = entry
        except Exception:
            existing_items_by_name = {}

    merged: list[dict[str, Any]] = []
    for cat in catalog:
        display = str(cat["display_name"])
        key = display.strip().lower()
        prev = existing_items_by_name.get(key, {})
        merged.append(
            {
                "display_name": display,
                "category": str(cat.get("category", "Other")),
                "price": float(prev.get("price", cat.get("price", 0.0))),
                "available": bool(prev.get("available", True)),
                "urbanpiper_ref_id": str(cat.get("urbanpiper_ref_id", "")),
                "petpooja_item_id": str(cat.get("petpooja_item_id", "")),
                "updated_at": str(prev.get("updated_at", now_iso)),
            }
        )
    return {
        "schema_version": "1.0",
        "updated_at": now_iso,
        "total_items": len(merged),
        "available_items": sum(1 for i in merged if i["available"]),
        "out_of_stock_items": sum(1 for i in merged if not i["available"]),
        "items": merged,
    }


def _render_markdown(state: dict[str, Any]) -> str:
    lines = [
        "# Voice AI Agent Menu Knowledge Base",
        "",
        f"- **Last Synced (UTC):** `{state['updated_at']}`",
        f"- **Total Dishes:** {state['total_items']}",
        f"- **In Stock:** {state['available_items']}",
        f"- **Out of Stock:** {state['out_of_stock_items']}",
        "",
        "Use this live menu snapshot when answering diner calls. "
        "Do NOT accept orders for dishes marked **OUT OF STOCK**.",
        "",
    ]

    categories: dict[str, list[dict[str, Any]]] = {}
    for item in state["items"]:
        categories.setdefault(item["category"], []).append(item)

    for category, items in categories.items():
        lines.append(f"## {category}")
        lines.append("")
        lines.append("| Dish | Price (INR) | Availability | Updated (UTC) |")
        lines.append("| --- | ---: | --- | --- |")
        for item in items:
            status = "IN STOCK" if item["available"] else "OUT OF STOCK"
            lines.append(
                f"| {item['display_name']} | ₹{item['price']:.2f} | {status} | {item['updated_at']} |"
            )
        lines.append("")

    oos = [i["display_name"] for i in state["items"] if not i["available"]]
    lines.append("## Out-of-Stock Quick List")
    lines.append("")
    if oos:
        for name in oos:
            lines.append(f"- {name}")
    else:
        lines.append("- None (all dishes currently available)")
    lines.append("")
    return "\n".join(lines)


async def run_voice_kb_sync(
    item_name: str,
    action: str,
    new_price: Optional[float] = None,
) -> dict[str, Any]:
    """Atomically update artifacts/voice_agent_menu.json and .md for Voice AI agents."""
    platform = "voice_kb"
    catalog = load_menu_catalog()
    catalog_item = find_catalog_item(item_name, catalog)
    if catalog_item is None:
        raise BusinessRuleException(
            f"SKU not found in menu_catalog.json for dish '{item_name}'",
            platform=platform,
        )

    norm_action = action.strip().upper()
    if norm_action == "UPDATE_PRICE":
        if new_price is None or new_price <= 0 or new_price > 10000:
            raise BusinessRuleException(
                f"Invalid price '{new_price}' for '{item_name}': must be > 0 and <= 10000",
                platform=platform,
            )
    elif norm_action not in ("MARK_OOS", "RESTORE"):
        raise BusinessRuleException(
            f"Unsupported action '{action}' for platform '{platform}'",
            platform=platform,
        )

    display_name = str(catalog_item["display_name"])
    async with _WRITE_LOCK:
        ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
        now_iso = _utc_now_iso()
        state = _seed_or_load_state(catalog, now_iso)

        for entry in state["items"]:
            if entry["display_name"] == display_name:
                if norm_action == "MARK_OOS":
                    entry["available"] = False
                elif norm_action == "RESTORE":
                    entry["available"] = True
                elif norm_action == "UPDATE_PRICE":
                    entry["price"] = round(float(new_price), 2)  # type: ignore[arg-type]
                entry["updated_at"] = now_iso
                break

        state["updated_at"] = now_iso
        state["total_items"] = len(state["items"])
        state["available_items"] = sum(1 for i in state["items"] if i["available"])
        state["out_of_stock_items"] = sum(1 for i in state["items"] if not i["available"])

        json_text = json.dumps(state, indent=2, ensure_ascii=False) + "\n"
        md_text = _render_markdown(state)

        _atomic_write_text(VOICE_KB_JSON_PATH, json_text)
        _atomic_write_text(VOICE_KB_MD_PATH, md_text)

    ack_id = f"VKB-{uuid.uuid4().hex[:8].upper()}"
    return {
        "ack_id": ack_id,
        "platform": platform,
        "item_name": display_name,
        "action": norm_action,
        "updated_at": now_iso,
        "json_path": str(VOICE_KB_JSON_PATH),
        "md_path": str(VOICE_KB_MD_PATH),
    }


__all__ = ["run_voice_kb_sync"]
