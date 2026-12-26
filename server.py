"""1-Click RPA Control Room FastAPI Server (Port 8000).

Serves a self-contained dark-mode operations dashboard at GET /, exposes
orchestrator control APIs, static screenshot thumbnails, CSV audit export,
and optional Telegram / WhatsApp webhook endpoints.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from rpa_engine import (
    AGGREGATOR_URL,
    ALL_PLATFORMS,
    CONTROL_ROOM_PORT,
    PLATFORM_EXECUTION_MODES,
    SCREENSHOTS_DIR,
    STOREFRONT_URL,
    get_enabled_platforms,
    is_dry_run,
    load_menu_catalog,
    normalize_item_name,
)
from rpa_engine.queue_manager import QueueManager

logger = logging.getLogger("control_room")

SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)

queue_manager = QueueManager()

app = FastAPI(
    title="1-Click RPA Control Room",
    description="Hybrid Multi-Portal Menu & Out-of-Stock Sync RPA Orchestrator",
    version="1.0.0",
)

app.mount(
    "/screenshots",
    StaticFiles(directory=str(SCREENSHOTS_DIR)),
    name="screenshots",
)

PLATFORM_LABELS: dict[str, str] = {
    "urbanpiper": "UrbanPiper API",
    "petpooja": "Petpooja API",
    "aggregator_rpa": "Aggregator RPA",
    "storefront_rpa": "Storefront RPA",
    "voice_kb": "Voice AI KB",
}


class CommandRequest(BaseModel):
    command_text: str = Field(..., description="English or Hinglish menu command")
    headed: bool = Field(default=False, description="Run Playwright in headed mode")
    chaos: bool = Field(default=False, description="Enable Chaos Mode (?chaos=true)")


class RetryRequest(BaseModel):
    headed: bool = Field(default=False, description="Run Playwright in headed mode")
    chaos: bool = Field(default=False, description="Enable Chaos Mode (?chaos=true)")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")


def _to_screenshot_url(screenshot_path: Optional[str]) -> Optional[str]:
    if not screenshot_path:
        return None
    filename = Path(str(screenshot_path)).name
    if not filename or filename in (".", ".."):
        return None
    return f"/screenshots/{filename}"


def _serialize_job(job: dict[str, Any]) -> dict[str, Any]:
    row = dict(job)
    row["screenshot_url"] = _to_screenshot_url(row.get("screenshot_path"))
    row["platform_label"] = PLATFORM_LABELS.get(
        row.get("platform_name", ""), row.get("platform_name", "")
    )
    return row


def _build_dishes_state() -> list[dict[str, Any]]:
    catalog = load_menu_catalog()
    latest_by_item = queue_manager.get_latest_item_statuses()
    enabled_set = set(get_enabled_platforms())

    dishes: list[dict[str, Any]] = []
    for item in catalog:
        display_name = str(item["display_name"])
        item_key = normalize_item_name(display_name)
        item_platforms = latest_by_item.get(item_key, {})

        # Infer latest successful price and availability for display
        available = True
        current_price = float(item["price"])
        latest_avail_ts = ""
        latest_price_ts = ""

        platform_statuses: dict[str, dict[str, Any]] = {}
        for plat in ALL_PLATFORMS:
            job = item_platforms.get(plat)
            if job:
                status = str(job.get("status", "UNKNOWN"))
                action = str(job.get("action", ""))
                updated_at = str(job.get("updated_at") or "")
                new_price = job.get("new_price")

                if status == "SUCCESS":
                    if action == "MARK_OOS" and updated_at >= latest_avail_ts:
                        available = False
                        latest_avail_ts = updated_at
                    elif action == "RESTORE" and updated_at >= latest_avail_ts:
                        available = True
                        latest_avail_ts = updated_at
                    elif (
                        action == "UPDATE_PRICE"
                        and new_price is not None
                        and updated_at >= latest_price_ts
                    ):
                        current_price = float(new_price)
                        latest_price_ts = updated_at

                platform_statuses[plat] = {
                    "platform_name": plat,
                    "label": PLATFORM_LABELS.get(plat, plat),
                    "execution_mode": job.get("execution_mode")
                    or PLATFORM_EXECUTION_MODES[plat],
                    "enabled": plat in enabled_set,
                    "status": status,
                    "action": action,
                    "new_price": new_price,
                    "attempts": job.get("attempts", 0),
                    "error_type": job.get("error_type"),
                    "error_message": job.get("error_message"),
                    "external_ack_id": job.get("external_ack_id"),
                    "screenshot_url": _to_screenshot_url(job.get("screenshot_path")),
                    "updated_at": updated_at,
                }
            else:
                platform_statuses[plat] = {
                    "platform_name": plat,
                    "label": PLATFORM_LABELS.get(plat, plat),
                    "execution_mode": PLATFORM_EXECUTION_MODES[plat],
                    "enabled": plat in enabled_set,
                    "status": "IDLE",
                    "action": None,
                    "new_price": None,
                    "attempts": 0,
                    "error_type": None,
                    "error_message": None,
                    "external_ack_id": None,
                    "screenshot_url": None,
                    "updated_at": None,
                }

        dishes.append(
            {
                "display_name": display_name,
                "slug": _slugify(display_name),
                "category": str(item.get("category", "General")),
                "base_price": float(item["price"]),
                "current_price": current_price,
                "available": available,
                "urbanpiper_ref_id": item.get("urbanpiper_ref_id", ""),
                "petpooja_item_id": item.get("petpooja_item_id", ""),
                "platforms": platform_statuses,
            }
        )
    return dishes


def _compute_stats(jobs: list[dict[str, Any]]) -> dict[str, int]:
    stats = {
        "total": len(jobs),
        "success": 0,
        "pending_or_retrying": 0,
        "system_error": 0,
        "business_error": 0,
    }
    for job in jobs:
        st = str(job.get("status", "")).upper()
        if st == "SUCCESS":
            stats["success"] += 1
        elif st in ("PENDING", "RETRYING", "RUNNING"):
            stats["pending_or_retrying"] += 1
        elif st == "SYSTEM_ERROR":
            stats["system_error"] += 1
        elif st == "BUSINESS_ERROR":
            stats["business_error"] += 1
    return stats


def _enrich_orchestrator_result(result: dict[str, Any]) -> dict[str, Any]:
    out = dict(result)
    if isinstance(out.get("jobs"), list):
        out["jobs"] = [_serialize_job(j) for j in out["jobs"]]
    if isinstance(out.get("deduplicated_jobs"), list):
        out["deduplicated_jobs"] = [_serialize_job(j) for j in out["deduplicated_jobs"]]
    csv_path = out.get("csv_path")
    out["csv_filename"] = Path(str(csv_path)).name if csv_path else None
    return out


async def _run_command_safe(
    command_text: str, *, headed: bool = False, chaos: bool = False
) -> dict[str, Any]:
    cleaned = (command_text or "").strip()
    if not cleaned:
        return {
            "command_text": command_text,
            "status": "VALIDATION_ERROR",
            "parser_mode": "input_guard",
            "tasks": [],
            "jobs": [],
            "deduplicated_jobs": [],
            "errors": ["Command text cannot be empty."],
            "csv_path": None,
            "csv_filename": None,
            "duration_ms": 0,
        }
    try:
        from rpa_engine.orchestrator import process_manager_command

        result = await process_manager_command(
            cleaned, headed=headed, chaos=chaos
        )
        return _enrich_orchestrator_result(result)
    except Exception as exc:
        logger.exception("Command execution failed unexpectedly")
        return {
            "command_text": cleaned,
            "status": "SYSTEM_ERROR",
            "parser_mode": "unknown",
            "tasks": [],
            "jobs": [],
            "deduplicated_jobs": [],
            "errors": [f"{type(exc).__name__}: {exc}"],
            "csv_path": None,
            "csv_filename": None,
            "duration_ms": 0,
        }


def _summarize_command_result(result: dict[str, Any]) -> str:
    status = result.get("status", "UNKNOWN")
    tasks = result.get("tasks") or []
    jobs = result.get("jobs") or []
    dedup = result.get("deduplicated_jobs") or []
    errors = result.get("errors") or []

    if status == "VALIDATION_ERROR":
        return f"Validation error: {'; '.join(errors) or 'Invalid command'}"
    if status == "DUPLICATE":
        return (
            f"Duplicate command skipped (5-min idempotency window). "
            f"{len(dedup)} existing job(s) matched."
        )
    ok_count = sum(1 for j in jobs if j.get("status") == "SUCCESS")
    parts = [
        f"Status: {status}",
        f"Tasks: {len(tasks)}",
        f"Jobs: {ok_count}/{len(jobs)} succeeded",
    ]
    if errors:
        parts.append(f"Errors: {'; '.join(str(e) for e in errors[:2])}")
    return " | ".join(parts)


async def _send_telegram_reply(chat_id: int | str, text: str) -> bool:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json={"chat_id": chat_id, "text": text})
            return resp.status_code == 200
    except Exception as exc:
        logger.warning("Failed to send Telegram reply: %s", exc)
        return False


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "control-room",
        "port": CONTROL_ROOM_PORT,
        "dry_run": is_dry_run(),
        "enabled_platforms": get_enabled_platforms(),
    }


@app.get("/api/state")
async def get_state() -> dict[str, Any]:
    dishes = _build_dishes_state()
    jobs_raw = queue_manager.list_jobs(limit=200)
    jobs = [_serialize_job(j) for j in jobs_raw]
    latest_csv = queue_manager.get_latest_csv()
    enabled = get_enabled_platforms()
    return {
        "dishes": dishes,
        "jobs": jobs,
        "stats": _compute_stats(jobs),
        "enabled_platforms": enabled,
        "all_platforms": list(ALL_PLATFORMS),
        "platform_labels": PLATFORM_LABELS,
        "platform_modes": dict(PLATFORM_EXECUTION_MODES),
        "dry_run": is_dry_run(),
        "latest_csv": latest_csv.name if latest_csv else None,
        "latest_csv_url": "/api/audit/csv",
        "portal_urls": {
            "aggregator": AGGREGATOR_URL,
            "storefront": STOREFRONT_URL,
        },
        "server_time": _utc_now_iso(),
    }


@app.get("/api/jobs")
async def list_jobs(
    status: Optional[str] = Query(default=None),
    platform_name: Optional[str] = Query(default=None),
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict[str, Any]:
    rows = queue_manager.list_jobs(
        limit=limit,
        status=status or None,
        platform_name=platform_name or None,
    )
    jobs = [_serialize_job(r) for r in rows]
    return {"jobs": jobs, "count": len(jobs)}


@app.post("/api/command")
async def execute_command(payload: CommandRequest) -> JSONResponse:
    result = await _run_command_safe(
        payload.command_text,
        headed=payload.headed,
        chaos=payload.chaos,
    )
    return JSONResponse(status_code=200, content=result)


@app.post("/api/retry-failed")
async def retry_failed(
    payload: Optional[RetryRequest] = Body(default=None),
) -> JSONResponse:
    opts = payload or RetryRequest()
    try:
        from rpa_engine.orchestrator import retry_failed_jobs

        result = await retry_failed_jobs(headed=opts.headed, chaos=opts.chaos)
        return JSONResponse(status_code=200, content=_enrich_orchestrator_result(result))
    except Exception as exc:
        logger.exception("Retry failed jobs encountered an error")
        return JSONResponse(
            status_code=200,
            content={
                "command_text": "RETRY_FAILED",
                "status": "SYSTEM_ERROR",
                "parser_mode": "retry_runner",
                "tasks": [],
                "jobs": [],
                "deduplicated_jobs": [],
                "errors": [f"{type(exc).__name__}: {exc}"],
                "csv_path": None,
                "csv_filename": None,
                "duration_ms": 0,
            },
        )


@app.post("/api/queue/clear")
async def clear_queue() -> dict[str, Any]:
    deleted = queue_manager.clear_jobs()
    return {"status": "ok", "deleted": deleted}


@app.get("/api/audit/csv")
async def download_audit_csv() -> FileResponse:
    csv_path = queue_manager.get_latest_csv()
    if csv_path is None or not csv_path.exists():
        csv_path = queue_manager.export_csv()
    return FileResponse(
        path=str(csv_path),
        media_type="text/csv; charset=utf-8",
        filename=csv_path.name,
    )


@app.post("/webhooks/telegram")
async def telegram_webhook(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            status_code=200,
            content={"ok": False, "error": "Invalid JSON payload"},
        )

    message = body.get("message") or body.get("edited_message") or {}
    text = str(message.get("text") or "").strip()
    chat = message.get("chat") or {}
    chat_id = chat.get("id")

    if not text:
        return JSONResponse(
            status_code=200,
            content={"ok": True, "ignored": True, "reason": "No message.text found"},
        )

    result = await _run_command_safe(text)
    summary = _summarize_command_result(result)
    replied = False
    if chat_id is not None:
        replied = await _send_telegram_reply(chat_id, summary)

    return JSONResponse(
        status_code=200,
        content={
            "ok": True,
            "summary": summary,
            "replied_via_telegram": replied,
            "result": result,
        },
    )


@app.get("/webhooks/whatsapp")
async def whatsapp_verify(
    hub_mode: Optional[str] = Query(default=None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
) -> PlainTextResponse:
    expected = os.getenv("WHATSAPP_VERIFY_TOKEN", "rpa-verify-token").strip()
    if hub_mode == "subscribe" and hub_verify_token == expected and hub_challenge is not None:
        return PlainTextResponse(content=str(hub_challenge), status_code=200)
    raise HTTPException(status_code=403, detail="WhatsApp webhook verification failed")


@app.post("/webhooks/whatsapp")
async def whatsapp_webhook(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            status_code=200,
            content={"ok": False, "error": "Invalid JSON payload"},
        )

    extracted_texts: list[dict[str, str]] = []
    for entry in body.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            for msg in value.get("messages") or []:
                msg_text = ((msg.get("text") or {}).get("body") or "").strip()
                if msg_text:
                    extracted_texts.append(
                        {"from": str(msg.get("from", "")), "text": msg_text}
                    )

    if not extracted_texts:
        return JSONResponse(
            status_code=200,
            content={"ok": True, "ignored": True, "reason": "No incoming text messages"},
        )

    outcomes = []
    for item in extracted_texts:
        result = await _run_command_safe(item["text"])
        outcomes.append(
            {
                "from": item["from"],
                "command_text": item["text"],
                "summary": _summarize_command_result(result),
                "result": result,
            }
        )

    return JSONResponse(
        status_code=200,
        content={"ok": True, "processed": len(outcomes), "outcomes": outcomes},
    )


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>1-Click RPA Control Room</title>
  <style>
    :root {
      --bg-950: #020617;
      --bg-900: #0f172a;
      --bg-850: #131c31;
      --bg-800: #1e293b;
      --bg-700: #334155;
      --border: #253349;
      --border-strong: #3b4f6e;
      --text-100: #f1f5f9;
      --text-200: #e2e8f0;
      --text-300: #cbd5e1;
      --text-400: #94a3b8;
      --text-500: #64748b;
      --emerald-500: #10b981;
      --emerald-bg: rgba(16, 185, 129, 0.14);
      --emerald-border: rgba(16, 185, 129, 0.35);
      --emerald-text: #6ee7b7;
      --amber-500: #f59e0b;
      --amber-bg: rgba(245, 158, 11, 0.14);
      --amber-border: rgba(245, 158, 11, 0.38);
      --amber-text: #fcd34d;
      --rose-500: #f43f5e;
      --rose-bg: rgba(244, 63, 94, 0.14);
      --rose-border: rgba(244, 63, 94, 0.38);
      --rose-text: #fda4af;
      --sky-500: #0ea5e9;
      --sky-bg: rgba(14, 165, 233, 0.14);
      --sky-border: rgba(14, 165, 233, 0.35);
      --sky-text: #7dd3fc;
      --indigo-500: #6366f1;
      --indigo-600: #4f46e5;
      --indigo-bg: rgba(99, 102, 241, 0.16);
      --indigo-border: rgba(99, 102, 241, 0.42);
      --indigo-text: #a5b4fc;
      --violet-bg: rgba(139, 92, 246, 0.16);
      --violet-border: rgba(139, 92, 246, 0.4);
      --violet-text: #c4b5fd;
    }

    *, *::before, *::after { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      background: radial-gradient(circle at top right, #0c1730 0%, var(--bg-950) 55%);
      color: var(--text-100);
      font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      font-size: 13.5px;
      line-height: 1.45;
      min-height: 100vh;
    }
    a { color: inherit; text-decoration: none; }
    button, input, select { font-family: inherit; font-size: inherit; }

    /* Top Bar */
    .topbar {
      position: sticky;
      top: 0;
      z-index: 40;
      backdrop-filter: blur(12px);
      background: rgba(2, 6, 23, 0.88);
      border-bottom: 1px solid var(--border);
    }
    .topbar-inner {
      max-width: 1520px;
      margin: 0 auto;
      padding: 12px 20px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 11px;
    }
    .brand-icon {
      width: 34px;
      height: 34px;
      border-radius: 9px;
      background: linear-gradient(135deg, #4f46e5, #0ea5e9);
      display: grid;
      place-items: center;
      font-weight: 800;
      font-size: 14px;
      letter-spacing: -0.02em;
      box-shadow: 0 4px 16px rgba(79, 70, 229, 0.35);
    }
    .brand-title {
      font-size: 16px;
      font-weight: 700;
      letter-spacing: -0.02em;
      margin: 0;
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .brand-sub {
      font-size: 11.5px;
      color: var(--text-400);
      margin-top: 1px;
    }
    .toolbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }

    /* Pills & Buttons */
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
      letter-spacing: 0.01em;
      border: 1px solid transparent;
      white-space: nowrap;
    }
    .pill-emerald { background: var(--emerald-bg); border-color: var(--emerald-border); color: var(--emerald-text); }
    .pill-amber { background: var(--amber-bg); border-color: var(--amber-border); color: var(--amber-text); }
    .pill-rose { background: var(--rose-bg); border-color: var(--rose-border); color: var(--rose-text); }
    .pill-sky { background: var(--sky-bg); border-color: var(--sky-border); color: var(--sky-text); }
    .pill-indigo { background: var(--indigo-bg); border-color: var(--indigo-border); color: var(--indigo-text); }
    .pill-violet { background: var(--violet-bg); border-color: var(--violet-border); color: var(--violet-text); }
    .pill-slate { background: rgba(148, 163, 184, 0.12); border-color: rgba(148, 163, 184, 0.25); color: var(--text-300); }

    .btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      padding: 7px 12px;
      border-radius: 8px;
      border: 1px solid var(--border-strong);
      background: var(--bg-800);
      color: var(--text-100);
      font-weight: 600;
      font-size: 12.5px;
      cursor: pointer;
      transition: all 0.14s ease;
      white-space: nowrap;
    }
    .btn:hover:not(:disabled) { background: var(--bg-700); border-color: #4b6285; }
    .btn:disabled { opacity: 0.55; cursor: not-allowed; }
    .btn-primary {
      background: linear-gradient(135deg, #4f46e5, #4338ca);
      border-color: #6366f1;
      color: #fff;
      box-shadow: 0 2px 10px rgba(79, 70, 229, 0.35);
    }
    .btn-primary:hover:not(:disabled) { background: linear-gradient(135deg, #6366f1, #4f46e5); }
    .btn-success {
      background: var(--emerald-bg);
      border-color: var(--emerald-border);
      color: var(--emerald-text);
    }
    .btn-success:hover:not(:disabled) { background: rgba(16, 185, 129, 0.25); }
    .btn-danger {
      background: var(--rose-bg);
      border-color: var(--rose-border);
      color: var(--rose-text);
    }
    .btn-danger:hover:not(:disabled) { background: rgba(244, 63, 94, 0.25); }
    .btn-amber {
      background: var(--amber-bg);
      border-color: var(--amber-border);
      color: var(--amber-text);
    }
    .btn-amber:hover:not(:disabled) { background: rgba(245, 158, 11, 0.25); }
    .btn-xs { padding: 4px 8px; font-size: 11.5px; border-radius: 6px; }
    .btn-ghost { background: transparent; border-color: var(--border); color: var(--text-400); }
    .btn-ghost:hover:not(:disabled) { color: var(--text-100); background: var(--bg-800); }

    .toggle-pill {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 6px 11px;
      border-radius: 8px;
      border: 1px solid var(--border-strong);
      background: var(--bg-850);
      font-size: 12px;
      font-weight: 600;
      color: var(--text-300);
      cursor: pointer;
      user-select: none;
      transition: all 0.15s ease;
    }
    .toggle-pill input { accent-color: var(--indigo-500); margin: 0; cursor: pointer; }
    .toggle-pill.active-chaos {
      background: var(--amber-bg);
      border-color: var(--amber-border);
      color: var(--amber-text);
    }
    .toggle-pill.active-headed {
      background: var(--sky-bg);
      border-color: var(--sky-border);
      color: var(--sky-text);
    }

    /* Main Layout */
    .container {
      max-width: 1520px;
      margin: 0 auto;
      padding: 18px 20px 42px;
      display: flex;
      flex-direction: column;
      gap: 18px;
    }
    .card {
      background: rgba(15, 23, 42, 0.92);
      border: 1px solid var(--border);
      border-radius: 12px;
      box-shadow: 0 6px 24px rgba(0, 0, 0, 0.25);
      overflow: hidden;
    }
    .card-header {
      padding: 12px 16px;
      border-bottom: 1px solid var(--border);
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      background: rgba(19, 28, 49, 0.72);
    }
    .card-title {
      font-size: 14px;
      font-weight: 700;
      margin: 0;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .card-body { padding: 14px 16px; }

    /* KPI Strip */
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(5, minmax(0, 1fr));
      gap: 12px;
    }
    @media (max-width: 960px) {
      .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    .kpi-card {
      background: rgba(15, 23, 42, 0.9);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 11px 14px;
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .kpi-label { font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--text-400); font-weight: 600; }
    .kpi-val { font-size: 22px; font-weight: 700; letter-spacing: -0.02em; }
    .kpi-sub { font-size: 11px; color: var(--text-500); }

    /* Command Bar */
    .cmd-form {
      display: flex;
      gap: 10px;
      flex-wrap: wrap;
    }
    .cmd-input {
      flex: 1 1 380px;
      background: var(--bg-950);
      border: 1px solid var(--border-strong);
      border-radius: 9px;
      padding: 10px 14px;
      color: var(--text-100);
      font-size: 13.5px;
      outline: none;
      transition: border-color 0.15s ease, box-shadow 0.15s ease;
    }
    .cmd-input:focus {
      border-color: var(--indigo-500);
      box-shadow: 0 0 0 3px rgba(99, 102, 241, 0.22);
    }
    .chips {
      display: flex;
      flex-wrap: wrap;
      gap: 7px;
      margin-top: 10px;
      align-items: center;
    }
    .chip {
      background: var(--bg-850);
      border: 1px solid var(--border);
      color: var(--text-300);
      border-radius: 999px;
      padding: 4px 10px;
      font-size: 11.5px;
      cursor: pointer;
      transition: all 0.12s ease;
    }
    .chip:hover {
      border-color: var(--indigo-500);
      color: #fff;
      background: var(--indigo-bg);
    }
    .chip-warn:hover { border-color: var(--amber-500); background: var(--amber-bg); color: var(--amber-text); }
    .chip-danger:hover { border-color: var(--rose-500); background: var(--rose-bg); color: var(--rose-text); }

    /* Status Banner */
    .banner {
      margin-top: 12px;
      padding: 11px 14px;
      border-radius: 9px;
      border: 1px solid var(--border-strong);
      background: var(--bg-850);
      display: none;
    }
    .banner.show { display: block; }
    .banner-success { background: var(--emerald-bg); border-color: var(--emerald-border); }
    .banner-warning { background: var(--amber-bg); border-color: var(--amber-border); }
    .banner-error { background: var(--rose-bg); border-color: var(--rose-border); }
    .banner-info { background: var(--sky-bg); border-color: var(--sky-border); }
    .banner-top {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 4px;
    }
    .banner-meta { display: flex; flex-wrap: wrap; gap: 7px; align-items: center; font-size: 12px; }
    .banner-details { font-size: 12px; color: var(--text-200); margin-top: 5px; }
    .task-tag {
      display: inline-block;
      background: rgba(2, 6, 23, 0.55);
      border: 1px solid rgba(148, 163, 184, 0.25);
      border-radius: 6px;
      padding: 2px 7px;
      margin: 2px 4px 2px 0;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 11px;
    }

    /* Filter Tabs */
    .filter-bar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }
    .tab-btn {
      padding: 5px 11px;
      border-radius: 7px;
      border: 1px solid var(--border);
      background: transparent;
      color: var(--text-400);
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }
    .tab-btn:hover { color: var(--text-100); background: var(--bg-800); }
    .tab-btn.active {
      background: var(--indigo-bg);
      border-color: var(--indigo-border);
      color: #fff;
    }
    .search-input {
      background: var(--bg-950);
      border: 1px solid var(--border);
      border-radius: 7px;
      padding: 5px 10px;
      color: var(--text-100);
      font-size: 12px;
      min-width: 190px;
      outline: none;
    }
    .search-input:focus { border-color: var(--indigo-500); }

    /* Tables */
    .table-wrap { overflow-x: auto; }
    table {
      width: 100%;
      border-collapse: collapse;
      text-align: left;
    }
    th {
      padding: 9px 12px;
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--text-400);
      font-weight: 700;
      background: rgba(2, 6, 23, 0.5);
      border-bottom: 1px solid var(--border);
      white-space: nowrap;
    }
    td {
      padding: 9px 12px;
      border-bottom: 1px solid rgba(37, 51, 73, 0.65);
      vertical-align: middle;
    }
    tbody tr:hover { background: rgba(30, 41, 59, 0.35); }
    .dish-name { font-weight: 600; color: var(--text-100); font-size: 13px; }
    .dish-meta { font-size: 11px; color: var(--text-500); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    .price-editor { display: inline-flex; align-items: center; gap: 5px; }
    .price-input {
      width: 78px;
      background: var(--bg-950);
      border: 1px solid var(--border-strong);
      border-radius: 6px;
      padding: 4px 7px;
      color: var(--text-100);
      font-size: 12px;
      font-variant-numeric: tabular-nums;
      text-align: right;
    }
    .price-input.dirty { border-color: var(--amber-500); }
    .price-input:focus { outline: none; border-color: var(--indigo-500); }

    /* Target Status Cells */
    .target-pill {
      display: inline-flex;
      flex-direction: column;
      gap: 1px;
      padding: 4px 8px;
      border-radius: 7px;
      border: 1px solid var(--border);
      font-size: 10.5px;
      min-width: 98px;
      line-height: 1.25;
      background: rgba(15, 23, 42, 0.55);
    }
    .target-pill .t-status { font-weight: 700; letter-spacing: 0.02em; }
    .target-pill .t-sub { color: var(--text-400); font-size: 10px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 115px; }
    .tp-SUCCESS { background: var(--emerald-bg); border-color: var(--emerald-border); color: var(--emerald-text); }
    .tp-SYSTEM_ERROR { background: var(--rose-bg); border-color: var(--rose-border); color: var(--rose-text); }
    .tp-BUSINESS_ERROR { background: var(--amber-bg); border-color: var(--amber-border); color: var(--amber-text); }
    .tp-RETRYING, .tp-PENDING, .tp-RUNNING { background: var(--sky-bg); border-color: var(--sky-border); color: var(--sky-text); }
    .tp-IDLE { background: rgba(148, 163, 184, 0.07); border-color: rgba(148, 163, 184, 0.18); color: var(--text-500); }
    .tp-DISABLED { opacity: 0.45; }

    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px; }
    .err-cell { max-width: 240px; word-break: break-word; font-size: 11.5px; color: var(--rose-text); }
    .thumb-link { display: inline-flex; align-items: center; gap: 5px; cursor: pointer; }
    .thumb-img {
      width: 56px;
      height: 36px;
      object-fit: cover;
      border-radius: 5px;
      border: 1px solid var(--border-strong);
      transition: transform 0.12s ease, border-color 0.12s ease;
    }
    .thumb-img:hover { transform: scale(1.08); border-color: var(--indigo-500); }
    .empty-state {
      text-align: center;
      padding: 28px 16px;
      color: var(--text-400);
      font-size: 13px;
    }
    .select-sm {
      background: var(--bg-950);
      border: 1px solid var(--border);
      border-radius: 7px;
      padding: 5px 8px;
      color: var(--text-200);
      font-size: 12px;
      outline: none;
    }

    /* Spinner */
    .spinner {
      width: 13px;
      height: 13px;
      border: 2px solid rgba(255, 255, 255, 0.3);
      border-top-color: #fff;
      border-radius: 50%;
      animation: spin 0.7s linear infinite;
      display: inline-block;
    }
    @keyframes spin { to { transform: rotate(360deg); } }

    .dot-live {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--emerald-500);
      display: inline-block;
      box-shadow: 0 0 8px var(--emerald-500);
    }
    .dot-paused {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--amber-500);
      display: inline-block;
    }

    /* Lightbox Modal */
    .modal-backdrop {
      position: fixed;
      inset: 0;
      z-index: 90;
      background: rgba(2, 6, 23, 0.85);
      backdrop-filter: blur(6px);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 24px;
    }
    .modal-backdrop.open { display: flex; }
    .modal-box {
      background: var(--bg-900);
      border: 1px solid var(--border-strong);
      border-radius: 12px;
      max-width: 92vw;
      max-height: 90vh;
      overflow: auto;
      padding: 16px;
      box-shadow: 0 20px 60px rgba(0, 0, 0, 0.6);
    }
    .modal-box img {
      max-width: 84vw;
      max-height: 74vh;
      border-radius: 8px;
      border: 1px solid var(--border);
      display: block;
    }
    .modal-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 12px;
    }
    .confirm-box {
      max-width: 420px;
      width: 100%;
    }
    .muted { color: var(--text-400); }
    .text-xs { font-size: 11px; }
  </style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand">
        <div class="brand-icon">RP</div>
        <div>
          <h1 class="brand-title">
            1-Click RPA Control Room
            <span id="dry-run-pill" class="pill pill-emerald">DRY_RUN=true (₹0 local)</span>
          </h1>
          <div class="brand-sub">Hybrid API + Playwright UI + Voice AI KB Menu Orchestrator</div>
        </div>
      </div>

      <div class="toolbar">
        <a id="link-aggregator" href="http://127.0.0.1:8001" target="_blank" rel="noopener" class="btn btn-xs">
          Mock Aggregator :8001 &#8599;
        </a>
        <a id="link-storefront" href="http://127.0.0.1:8002" target="_blank" rel="noopener" class="btn btn-xs">
          Legacy Storefront :8002 &#8599;
        </a>
        <label id="chaos-label" class="toggle-pill" title="Append ?chaos=true to simulate latency, promo popups, and session expiry">
          <input id="chaos-toggle" type="checkbox" />
          Chaos Mode (?chaos=true)
        </label>
        <label id="headed-label" class="toggle-pill" title="Launch visible Chromium browser windows during Playwright RPA execution">
          <input id="headed-toggle" type="checkbox" />
          Headed Browser
        </label>
        <a href="/api/audit/csv" class="btn btn-xs btn-success" id="btn-download-csv">
          &#8595; Download Audit CSV
        </a>
      </div>
    </div>
  </header>

  <main class="container">
    <!-- KPI Strip -->
    <section class="kpi-grid">
      <div class="kpi-card">
        <span class="kpi-label">Total Jobs</span>
        <span class="kpi-val" id="kpi-total">0</span>
        <span class="kpi-sub">SQLite durable queue</span>
      </div>
      <div class="kpi-card">
        <span class="kpi-label">Succeeded</span>
        <span class="kpi-val" style="color: var(--emerald-text);" id="kpi-success">0</span>
        <span class="kpi-sub">Verified across targets</span>
      </div>
      <div class="kpi-card">
        <span class="kpi-label">In Flight / Retrying</span>
        <span class="kpi-val" style="color: var(--sky-text);" id="kpi-pending">0</span>
        <span class="kpi-sub">Backoff: 2s / 4s / 8s</span>
      </div>
      <div class="kpi-card">
        <span class="kpi-label">System Errors</span>
        <span class="kpi-val" style="color: var(--rose-text);" id="kpi-sys-err">0</span>
        <span class="kpi-sub">Retryable via 1-Click</span>
      </div>
      <div class="kpi-card">
        <span class="kpi-label">Business Errors</span>
        <span class="kpi-val" style="color: var(--amber-text);" id="kpi-biz-err">0</span>
        <span class="kpi-sub">0 retries (policy/SKU)</span>
      </div>
    </section>

    <!-- Command Bar -->
    <section class="card">
      <div class="card-header">
        <h2 class="card-title">&#9889; English / Hinglish Command Bar</h2>
        <span class="text-xs muted" id="enabled-targets-label">Targets: loading...</span>
      </div>
      <div class="card-body">
        <form id="command-form" class="cmd-form">
          <input
            id="command-input"
            class="cmd-input"
            type="text"
            placeholder='e.g. "Paneer Tikka 340 kar do aur Dal Makhani band karo"'
            autocomplete="off"
          />
          <button type="submit" id="run-cmd-btn" class="btn btn-primary">
            Run Command
          </button>
        </form>

        <div class="chips">
          <span class="text-xs muted" style="margin-right: 4px;">Quick-fill:</span>
          <button type="button" class="chip" data-cmd="Paneer Tikka 340 kar do aur Dal Makhani band karo">
            Paneer Tikka 340 kar do aur Dal Makhani band karo
          </button>
          <button type="button" class="chip" data-cmd="Mark Mutton Biryani out of stock">
            Mark Mutton Biryani out of stock
          </button>
          <button type="button" class="chip" data-cmd="Restore Mutton Biryani">
            Restore Mutton Biryani
          </button>
          <button type="button" class="chip chip-warn" data-cmd="Mark Sushi Platter out of stock">
            Mark Sushi Platter out of stock (SKU Error)
          </button>
          <button type="button" class="chip chip-danger" data-cmd="Change Butter Naan price to 0">
            Change Butter Naan price to 0 (Validation)
          </button>
        </div>

        <div id="status-banner" class="banner" role="status" aria-live="polite">
          <div class="banner-top">
            <div class="banner-meta" id="banner-meta"></div>
            <button type="button" class="btn btn-xs btn-ghost" id="banner-close">Dismiss</button>
          </div>
          <div class="banner-details" id="banner-details"></div>
        </div>
      </div>
    </section>

    <!-- Menu Matrix -->
    <section class="card">
      <div class="card-header">
        <h2 class="card-title">&#127869; Menu Matrix (15 Canonical Dishes)</h2>
        <div class="filter-bar">
          <div id="category-tabs" style="display:flex; gap:5px; flex-wrap:wrap;">
            <button type="button" class="tab-btn active" data-cat="ALL">All (15)</button>
            <button type="button" class="tab-btn" data-cat="Starters">Starters</button>
            <button type="button" class="tab-btn" data-cat="Mains">Mains</button>
            <button type="button" class="tab-btn" data-cat="Breads">Breads</button>
          </div>
          <input id="menu-search" class="search-input" type="search" placeholder="Search dishes..." />
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Dish &amp; SKU</th>
              <th>Status</th>
              <th>Price (INR) &amp; Quick Action</th>
              <th>UrbanPiper API</th>
              <th>Petpooja API</th>
              <th>Aggregator RPA</th>
              <th>Storefront RPA</th>
              <th>Voice AI KB</th>
            </tr>
          </thead>
          <tbody id="menu-tbody">
            <tr><td colspan="8" class="empty-state">Loading menu catalog...</td></tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- Live Job Queue & Audit Monitor -->
    <section class="card">
      <div class="card-header">
        <div style="display:flex; align-items:center; gap:12px; flex-wrap:wrap;">
          <h2 class="card-title">
            <span id="live-dot" class="dot-live"></span>
            Live SQLite Job Queue &amp; Audit Monitor
          </h2>
          <span class="text-xs muted" id="last-refresh">Never synced</span>
        </div>
        <div class="filter-bar">
          <select id="filter-status" class="select-sm" title="Filter by job status">
            <option value="">All statuses</option>
            <option value="SUCCESS">SUCCESS</option>
            <option value="SYSTEM_ERROR">SYSTEM_ERROR</option>
            <option value="BUSINESS_ERROR">BUSINESS_ERROR</option>
            <option value="RETRYING">RETRYING</option>
            <option value="PENDING">PENDING</option>
          </select>
          <select id="filter-platform" class="select-sm" title="Filter by platform">
            <option value="">All platforms</option>
            <option value="urbanpiper">urbanpiper</option>
            <option value="petpooja">petpooja</option>
            <option value="aggregator_rpa">aggregator_rpa</option>
            <option value="storefront_rpa">storefront_rpa</option>
            <option value="voice_kb">voice_kb</option>
          </select>
          <button type="button" class="btn btn-xs" id="btn-toggle-auto">Pause Auto (4s)</button>
          <button type="button" class="btn btn-xs" id="btn-refresh-now">Refresh</button>
          <button type="button" class="btn btn-xs btn-amber" id="btn-retry-failed">Retry Failed</button>
          <button type="button" class="btn btn-xs btn-ghost" id="btn-clear-queue" title="Clear all SQLite job history">Clear Queue</button>
        </div>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>job_id</th>
              <th>platform_name</th>
              <th>execution_mode</th>
              <th>item_name</th>
              <th>action</th>
              <th>new_price</th>
              <th>status</th>
              <th>attempts</th>
              <th>error_type</th>
              <th>error_message</th>
              <th>external_ack_id</th>
              <th>screenshot</th>
              <th>updated_at</th>
            </tr>
          </thead>
          <tbody id="jobs-tbody">
            <tr><td colspan="13" class="empty-state">No jobs queued yet. Run a command above to start syncing.</td></tr>
          </tbody>
        </table>
      </div>
    </section>
  </main>

  <!-- Screenshot Lightbox Modal -->
  <div id="lightbox-modal" class="modal-backdrop" role="dialog" aria-modal="true">
    <div class="modal-box">
      <div class="modal-header">
        <strong id="lightbox-title" class="mono">Screenshot Preview</strong>
        <div style="display:flex; gap:8px;">
          <a id="lightbox-open-raw" href="#" target="_blank" rel="noopener" class="btn btn-xs">Open Full Size</a>
          <button type="button" id="lightbox-close" class="btn btn-xs btn-danger">Close</button>
        </div>
      </div>
      <img id="lightbox-img" src="" alt="RPA capture" />
    </div>
  </div>

  <!-- Clear Queue Confirm Modal -->
  <div id="confirm-modal" class="modal-backdrop" role="dialog" aria-modal="true">
    <div class="modal-box confirm-box">
      <h3 style="margin:0 0 8px 0;">Clear SQLite Job Queue?</h3>
      <p class="muted" style="margin:0 0 14px 0;">
        This deletes all rows from <span class="mono">rpa_jobs</span> (and resets 5-minute idempotency history). Existing CSV audit logs and screenshots remain untouched.
      </p>
      <div style="display:flex; justify-content:flex-end; gap:8px;">
        <button type="button" id="confirm-cancel" class="btn btn-xs">Cancel</button>
        <button type="button" id="confirm-clear-ok" class="btn btn-xs btn-danger">Confirm Clear</button>
      </div>
    </div>
  </div>

  <script>
    (function () {
      const PLATFORMS = ["urbanpiper", "petpooja", "aggregator_rpa", "storefront_rpa", "voice_kb"];
      const state = {
        dishes: [],
        jobs: [],
        portalUrls: { aggregator: "http://127.0.0.1:8001", storefront: "http://127.0.0.1:8002" },
        category: "ALL",
        search: "",
        autoRefresh: true,
        busy: false,
        dirtyPrices: {},
        refreshTimer: null,
      };

      const el = (id) => document.getElementById(id);

      function escapeHtml(val) {
        if (val === null || val === undefined) return "";
        return String(val)
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;")
          .replace(/'/g, "&#39;");
      }

      function statusPillClass(status) {
        const s = String(status || "").toUpperCase();
        if (s === "SUCCESS") return "pill-emerald";
        if (s === "BUSINESS_ERROR" || s === "PARTIAL") return "pill-amber";
        if (s === "SYSTEM_ERROR" || s === "VALIDATION_ERROR") return "pill-rose";
        if (s === "DUPLICATE") return "pill-violet";
        if (s === "PENDING" || s === "RETRYING" || s === "RUNNING") return "pill-sky";
        return "pill-slate";
      }

      function formatPrice(val) {
        if (val === null || val === undefined || val === "") return "-";
        const num = Number(val);
        return Number.isFinite(num) ? `₹${num.toFixed(num % 1 === 0 ? 0 : 2)}` : String(val);
      }

      function shortTime(ts) {
        if (!ts) return "-";
        return String(ts).replace("T", " ").replace("Z", " UTC");
      }

      function getExecutionFlags() {
        return {
          chaos: el("chaos-toggle").checked,
          headed: el("headed-toggle").checked,
        };
      }

      function updatePortalLinks() {
        const { chaos, headed } = getExecutionFlags();
        el("chaos-label").classList.toggle("active-chaos", chaos);
        el("headed-label").classList.toggle("active-headed", headed);

        const aggBase = state.portalUrls.aggregator || "http://127.0.0.1:8001";
        el("link-aggregator").href = chaos
          ? `${aggBase}${aggBase.includes("?") ? "&" : "?"}chaos=true`
          : aggBase;
        el("link-storefront").href = state.portalUrls.storefront || "http://127.0.0.1:8002";
      }

      function showBanner(result) {
        const banner = el("status-banner");
        const meta = el("banner-meta");
        const details = el("banner-details");

        const st = String(result.status || "UNKNOWN").toUpperCase();
        banner.className = "banner show";
        if (st === "SUCCESS") banner.classList.add("banner-success");
        else if (st === "PARTIAL" || st === "BUSINESS_ERROR") banner.classList.add("banner-warning");
        else if (st === "DUPLICATE") banner.classList.add("banner-info");
        else banner.classList.add("banner-error");

        const csvPart = result.csv_filename
          ? `<a href="/api/audit/csv" class="pill pill-emerald" style="text-decoration:underline;">CSV: ${escapeHtml(result.csv_filename)}</a>`
          : "";
        const durPart = Number.isFinite(result.duration_ms)
          ? `<span class="pill pill-slate">${result.duration_ms} ms</span>`
          : "";
        const parserPart = result.parser_mode
          ? `<span class="pill pill-indigo">Parser: ${escapeHtml(result.parser_mode)}</span>`
          : "";

        meta.innerHTML =
          `<span class="pill ${statusPillClass(st)}">${escapeHtml(st)}</span>` +
          parserPart +
          durPart +
          csvPart;

        const lines = [];
        const tasks = Array.isArray(result.tasks) ? result.tasks : [];
        if (tasks.length > 0) {
          const tags = tasks
            .map((t) => {
              const p = t.new_price !== null && t.new_price !== undefined ? ` -> ₹${t.new_price}` : "";
              return `<span class="task-tag">${escapeHtml(t.action)}: ${escapeHtml(t.item_name)}${escapeHtml(p)}</span>`;
            })
            .join("");
          lines.push(`<div><strong>Tasks split (${tasks.length}):</strong> ${tags}</div>`);
        }

        const dedup = Array.isArray(result.deduplicated_jobs) ? result.deduplicated_jobs : [];
        if (st === "DUPLICATE" || dedup.length > 0) {
          lines.push(
            `<div><strong>Idempotency notice:</strong> ${dedup.length} job(s) already executed inside the 5-minute deduplication window.</div>`
          );
        }

        const jobs = Array.isArray(result.jobs) ? result.jobs : [];
        if (jobs.length > 0) {
          const ok = jobs.filter((j) => j.status === "SUCCESS").length;
          lines.push(`<div><strong>Executed jobs:</strong> ${ok}/${jobs.length} succeeded.</div>`);
        }

        const errors = Array.isArray(result.errors) ? result.errors : [];
        if (errors.length > 0) {
          const errHtml = errors.map((e) => `<li>${escapeHtml(e)}</li>`).join("");
          lines.push(`<ul style="margin:6px 0 0 18px; padding:0; color:var(--rose-text);">${errHtml}</ul>`);
        }

        if (lines.length === 0) {
          lines.push(`<div>Completed command: ${escapeHtml(result.command_text || "")}</div>`);
        }
        details.innerHTML = lines.join("");
      }

      function renderKPIs(stats, enabledCount) {
        el("kpi-total").textContent = stats.total ?? 0;
        el("kpi-success").textContent = stats.success ?? 0;
        el("kpi-pending").textContent = stats.pending_or_retrying ?? 0;
        el("kpi-sys-err").textContent = stats.system_error ?? 0;
        el("kpi-biz-err").textContent = stats.business_error ?? 0;
        el("enabled-targets-label").textContent = `Enabled targets: ${enabledCount}/5`;
      }

      function renderMenu() {
        const tbody = el("menu-tbody");
        const activeEl = document.activeElement;
        const activeSlug = activeEl && activeEl.dataset ? activeEl.dataset.priceSlug : null;

        const q = state.search.trim().toLowerCase();
        const filtered = state.dishes.filter((d) => {
          if (state.category !== "ALL" && d.category !== state.category) return false;
          if (q && !d.display_name.toLowerCase().includes(q) && !d.category.toLowerCase().includes(q)) {
            return false;
          }
          return true;
        });

        if (filtered.length === 0) {
          tbody.innerHTML = `<tr><td colspan="8" class="empty-state">No dishes match your filter.</td></tr>`;
          return;
        }

        // Preserve unsaved/focused input value across auto-refresh
        if (activeSlug && activeEl) {
          state.dirtyPrices[activeSlug] = activeEl.value;
        }

        tbody.innerHTML = filtered
          .map((dish) => {
            const avail = Boolean(dish.available);
            const statusBadge = avail
              ? `<span class="pill pill-emerald">IN STOCK</span>`
              : `<span class="pill pill-rose">OUT OF STOCK</span>`;
            const toggleBtnLabel = avail ? "Mark OOS" : "Restore";
            const toggleBtnClass = avail ? "btn-danger" : "btn-success";
            const toggleCmd = avail
              ? `Mark ${dish.display_name} out of stock`
              : `Restore ${dish.display_name}`;

            const inputVal = Object.prototype.hasOwnProperty.call(state.dirtyPrices, dish.slug)
              ? state.dirtyPrices[dish.slug]
              : String(dish.current_price);
            const isDirty = Object.prototype.hasOwnProperty.call(state.dirtyPrices, dish.slug);

            const targetCells = PLATFORMS.map((plat) => {
              const p = (dish.platforms && dish.platforms[plat]) || { status: "IDLE", enabled: true };
              const st = p.status || "IDLE";
              const sub =
                st === "IDLE"
                  ? p.enabled
                    ? "awaiting"
                    : "disabled"
                  : p.error_type
                  ? p.error_type
                  : p.external_ack_id
                  ? p.external_ack_id
                  : p.action || "";
              const tipParts = [
                `${plat}: ${st}`,
                p.action ? `action=${p.action}` : "",
                p.attempts ? `attempts=${p.attempts}` : "",
                p.external_ack_id ? `ack=${p.external_ack_id}` : "",
                p.error_message ? `error=${p.error_message}` : "",
              ].filter(Boolean);

              return `<td>
                <span class="target-pill tp-${escapeHtml(st)} ${p.enabled ? "" : "tp-DISABLED"}" title="${escapeHtml(tipParts.join(" | "))}">
                  <span class="t-status">${escapeHtml(st)}</span>
                  <span class="t-sub">${escapeHtml(sub)}</span>
                </span>
              </td>`;
            }).join("");

            return `<tr>
              <td>
                <div class="dish-name">${escapeHtml(dish.display_name)}</div>
                <div class="dish-meta">${escapeHtml(dish.category)} &middot; ${escapeHtml(dish.urbanpiper_ref_id)} &middot; ${escapeHtml(dish.petpooja_item_id)}</div>
              </td>
              <td>${statusBadge}</td>
              <td>
                <div style="display:flex; flex-wrap:wrap; align-items:center; gap:6px;">
                  <div class="price-editor">
                    <input
                      type="number"
                      step="1"
                      min="0"
                      class="price-input ${isDirty ? "dirty" : ""}"
                      value="${escapeHtml(inputVal)}"
                      data-price-slug="${escapeHtml(dish.slug)}"
                      data-dish-name="${escapeHtml(dish.display_name)}"
                      aria-label="Price for ${escapeHtml(dish.display_name)}"
                    />
                    <button
                      type="button"
                      class="btn btn-xs"
                      data-save-price-slug="${escapeHtml(dish.slug)}"
                      data-dish-name="${escapeHtml(dish.display_name)}"
                    >Save</button>
                  </div>
                  <button
                    type="button"
                    class="btn btn-xs ${toggleBtnClass}"
                    data-quick-cmd="${escapeHtml(toggleCmd)}"
                  >${escapeHtml(toggleBtnLabel)}</button>
                </div>
              </td>
              ${targetCells}
            </tr>`;
          })
          .join("");

        // Restore focus if user was editing a price input
        if (activeSlug) {
          const restored = tbody.querySelector(`input[data-price-slug="${activeSlug}"]`);
          if (restored) {
            restored.focus();
            try {
              const len = restored.value.length;
              restored.setSelectionRange(len, len);
            } catch (_) {
              // type=number inputs may disallow setSelectionRange in some browsers
            }
          }
        }
      }

      function renderJobs() {
        const tbody = el("jobs-tbody");
        const fStatus = el("filter-status").value;
        const fPlat = el("filter-platform").value;

        const filtered = state.jobs.filter((j) => {
          if (fStatus && String(j.status).toUpperCase() !== fStatus) return false;
          if (fPlat && String(j.platform_name).toLowerCase() !== fPlat) return false;
          return true;
        });

        if (filtered.length === 0) {
          tbody.innerHTML = `<tr><td colspan="13" class="empty-state">No jobs match the current filter.</td></tr>`;
          return;
        }

        tbody.innerHTML = filtered
          .map((j) => {
            const shot = j.screenshot_url
              ? `<span class="thumb-link" data-shot-url="${escapeHtml(j.screenshot_url)}" data-shot-title="${escapeHtml(j.job_id + " (" + j.platform_name + ")")}">
                   <img class="thumb-img" src="${escapeHtml(j.screenshot_url)}" alt="capture" loading="lazy" />
                 </span>`
              : `<span class="muted">-</span>`;

            return `<tr>
              <td class="mono">${escapeHtml(j.job_id)}</td>
              <td class="mono">${escapeHtml(j.platform_name)}</td>
              <td><span class="pill pill-slate">${escapeHtml(j.execution_mode)}</span></td>
              <td><strong>${escapeHtml(j.item_name)}</strong></td>
              <td class="mono">${escapeHtml(j.action)}</td>
              <td class="mono">${escapeHtml(formatPrice(j.new_price))}</td>
              <td><span class="pill ${statusPillClass(j.status)}">${escapeHtml(j.status)}</span></td>
              <td class="mono" style="text-align:center;">${escapeHtml(j.attempts)}</td>
              <td class="mono">${j.error_type ? `<span class="pill ${j.error_type === "BUSINESS_ERROR" ? "pill-amber" : "pill-rose"}">${escapeHtml(j.error_type)}</span>` : "-"}</td>
              <td class="err-cell">${escapeHtml(j.error_message || "-")}</td>
              <td class="mono" style="color:var(--emerald-text);">${escapeHtml(j.external_ack_id || "-")}</td>
              <td>${shot}</td>
              <td class="mono muted" style="white-space:nowrap;">${escapeHtml(shortTime(j.updated_at))}</td>
            </tr>`;
          })
          .join("");
      }

      async function fetchState() {
        try {
          const resp = await fetch("/api/state", { cache: "no-store" });
          if (!resp.ok) return;
          const data = await resp.json();

          state.dishes = Array.isArray(data.dishes) ? data.dishes : [];
          state.jobs = Array.isArray(data.jobs) ? data.jobs : [];
          if (data.portal_urls) state.portalUrls = data.portal_urls;

          const dryPill = el("dry-run-pill");
          if (data.dry_run) {
            dryPill.className = "pill pill-emerald";
            dryPill.textContent = "DRY_RUN=true (₹0 local)";
          } else {
            dryPill.className = "pill pill-amber";
            dryPill.textContent = "DRY_RUN=false (LIVE)";
          }

          updatePortalLinks();
          renderKPIs(data.stats || {}, (data.enabled_platforms || []).length);
          renderMenu();
          renderJobs();

          const nowStr = new Date().toLocaleTimeString();
          el("last-refresh").textContent = `Synced ${nowStr}`;
        } catch (err) {
          el("last-refresh").textContent = "Sync error (retrying...)";
        }
      }

      function showRunningBanner(commandText, flags) {
        const banner = el("status-banner");
        const meta = el("banner-meta");
        const details = el("banner-details");
        const modeTags = [];
        if (flags && flags.headed) modeTags.push(`<span class="pill pill-sky">Headed Browser</span>`);
        if (flags && flags.chaos) modeTags.push(`<span class="pill pill-amber">Chaos Mode</span>`);
        banner.className = "banner show banner-info";
        meta.innerHTML =
          `<span class="pill pill-sky"><span class="spinner" style="width:10px;height:10px;border-width:1.5px;margin-right:3px;"></span>RUNNING</span>` +
          modeTags.join("");
        details.innerHTML = `<div>Executing: <span class="task-tag">${escapeHtml(commandText)}</span> across enabled targets...</div>`;
      }

      async function dispatchCommand(commandText) {
        const cleaned = String(commandText || "").trim();
        if (state.busy) return;
        state.busy = true;

        const runBtn = el("run-cmd-btn");
        const prevText = runBtn.innerHTML;
        runBtn.disabled = true;
        runBtn.innerHTML = `<span class="spinner"></span> Running...`;

        const { headed, chaos } = getExecutionFlags();
        showRunningBanner(cleaned, { headed, chaos });

        try {
          const resp = await fetch("/api/command", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ command_text: cleaned, headed, chaos }),
          });
          const data = await resp.json();
          showBanner(data);
        } catch (err) {
          showBanner({
            status: "SYSTEM_ERROR",
            parser_mode: "network",
            errors: [String(err)],
            tasks: [],
            jobs: [],
            deduplicated_jobs: [],
            duration_ms: 0,
          });
        } finally {
          state.busy = false;
          runBtn.disabled = false;
          runBtn.innerHTML = prevText;
          await fetchState();
        }
      }

      async function retryFailed() {
        const btn = el("btn-retry-failed");
        btn.disabled = true;
        const orig = btn.textContent;
        btn.textContent = "Retrying...";
        try {
          const { headed, chaos } = getExecutionFlags();
          const resp = await fetch("/api/retry-failed", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ headed, chaos }),
          });
          const data = await resp.json();
          showBanner(data);
        } catch (err) {
          showBanner({ status: "SYSTEM_ERROR", errors: [String(err)], tasks: [], jobs: [] });
        } finally {
          btn.disabled = false;
          btn.textContent = orig;
          await fetchState();
        }
      }

      // Event bindings
      el("command-form").addEventListener("submit", (e) => {
        e.preventDefault();
        dispatchCommand(el("command-input").value);
      });

      el("command-input").addEventListener("input", () => {
        if (!state.busy) {
          el("status-banner").classList.remove("show");
        }
      });

      document.querySelectorAll(".chip[data-cmd]").forEach((chip) => {
        chip.addEventListener("click", () => {
          el("command-input").value = chip.dataset.cmd || "";
          if (!state.busy) {
            el("status-banner").classList.remove("show");
          }
          el("command-input").focus();
        });
      });

      el("banner-close").addEventListener("click", () => {
        el("status-banner").classList.remove("show");
      });

      el("chaos-toggle").addEventListener("change", updatePortalLinks);
      el("headed-toggle").addEventListener("change", updatePortalLinks);

      document.querySelectorAll("#category-tabs .tab-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          document.querySelectorAll("#category-tabs .tab-btn").forEach((b) => b.classList.remove("active"));
          btn.classList.add("active");
          state.category = btn.dataset.cat || "ALL";
          renderMenu();
        });
      });

      el("menu-search").addEventListener("input", (e) => {
        state.search = e.target.value || "";
        renderMenu();
      });

      // Delegated events for Menu Matrix actions
      el("menu-tbody").addEventListener("input", (e) => {
        const target = e.target;
        if (target && target.dataset && target.dataset.priceSlug) {
          state.dirtyPrices[target.dataset.priceSlug] = target.value;
          target.classList.add("dirty");
        }
      });

      el("menu-tbody").addEventListener("click", (e) => {
        const target = e.target.closest("button");
        if (!target) return;
        if (target.dataset.quickCmd) {
          el("command-input").value = target.dataset.quickCmd;
          dispatchCommand(target.dataset.quickCmd);
          return;
        }
        if (target.dataset.savePriceSlug) {
          const slug = target.dataset.savePriceSlug;
          const dishName = target.dataset.dishName;
          const inp = el("menu-tbody").querySelector(`input[data-price-slug="${slug}"]`);
          const val = inp ? inp.value.trim() : "";
          delete state.dirtyPrices[slug];
          const cmd = `Change ${dishName} price to ${val}`;
          el("command-input").value = cmd;
          dispatchCommand(cmd);
        }
      });

      // Delegated screenshot lightbox
      el("jobs-tbody").addEventListener("click", (e) => {
        const link = e.target.closest("[data-shot-url]");
        if (!link) return;
        const url = link.dataset.shotUrl;
        const title = link.dataset.shotTitle || "Screenshot Preview";
        el("lightbox-title").textContent = title;
        el("lightbox-img").src = url;
        el("lightbox-open-raw").href = url;
        el("lightbox-modal").classList.add("open");
      });

      el("lightbox-close").addEventListener("click", () => {
        el("lightbox-modal").classList.remove("open");
      });
      el("lightbox-modal").addEventListener("click", (e) => {
        if (e.target === el("lightbox-modal")) el("lightbox-modal").classList.remove("open");
      });

      // Queue monitor controls
      el("filter-status").addEventListener("change", renderJobs);
      el("filter-platform").addEventListener("change", renderJobs);
      el("btn-refresh-now").addEventListener("click", fetchState);
      el("btn-retry-failed").addEventListener("click", retryFailed);

      el("btn-toggle-auto").addEventListener("click", () => {
        state.autoRefresh = !state.autoRefresh;
        el("btn-toggle-auto").textContent = state.autoRefresh ? "Pause Auto (4s)" : "Resume Auto (4s)";
        el("live-dot").className = state.autoRefresh ? "dot-live" : "dot-paused";
      });

      el("btn-clear-queue").addEventListener("click", () => {
        el("confirm-modal").classList.add("open");
      });
      el("confirm-cancel").addEventListener("click", () => {
        el("confirm-modal").classList.remove("open");
      });
      el("confirm-clear-ok").addEventListener("click", async () => {
        el("confirm-modal").classList.remove("open");
        try {
          await fetch("/api/queue/clear", { method: "POST" });
          el("status-banner").classList.remove("show");
        } finally {
          await fetchState();
        }
      });

      // Initial load & 4s auto-refresh loop
      updatePortalLinks();
      fetchState();
      state.refreshTimer = setInterval(() => {
        if (state.autoRefresh && !state.busy) {
          fetchState();
        }
      }, 4000);
    })();
  </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse(content=DASHBOARD_HTML)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="127.0.0.1", port=CONTROL_ROOM_PORT, reload=False)
