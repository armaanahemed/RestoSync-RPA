"""Hybrid Multi-Portal Menu & Out-of-Stock Sync RPA Orchestrator.

Frozen shared constants and package exports.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env", override=False)

# Frozen local ports
CONTROL_ROOM_PORT = int(os.getenv("CONTROL_ROOM_PORT", "8000"))
AGGREGATOR_PORT = int(os.getenv("AGGREGATOR_PORT", "8001"))
STOREFRONT_PORT = int(os.getenv("STOREFRONT_PORT", "8002"))

# Frozen URLs
AGGREGATOR_URL = os.getenv("AGGREGATOR_URL", f"http://127.0.0.1:{AGGREGATOR_PORT}")
STOREFRONT_URL = os.getenv("STOREFRONT_URL", f"http://127.0.0.1:{STOREFRONT_PORT}")

# Frozen platform identifiers and execution modes
ALL_PLATFORMS = (
    "urbanpiper",
    "petpooja",
    "aggregator_rpa",
    "storefront_rpa",
    "voice_kb",
)

PLATFORM_EXECUTION_MODES: dict[str, str] = {
    "urbanpiper": "API",
    "petpooja": "API",
    "aggregator_rpa": "RPA",
    "storefront_rpa": "RPA",
    "voice_kb": "LOCAL_SYNC",
}

# Frozen artifact paths
ARTIFACTS_DIR = PROJECT_ROOT / "artifacts"
SCREENSHOTS_DIR = ARTIFACTS_DIR / "screenshots"
AUDIT_LOGS_DIR = ARTIFACTS_DIR / "audit_logs"
VOICE_KB_JSON_PATH = ARTIFACTS_DIR / "voice_agent_menu.json"
VOICE_KB_MD_PATH = ARTIFACTS_DIR / "voice_agent_menu.md"


def get_menu_catalog_path() -> Path:
    raw = os.getenv("MENU_CATALOG_PATH", "menu_catalog.json")
    path = Path(raw)
    return path if path.is_absolute() else PROJECT_ROOT / path


def get_sqlite_db_path() -> Path:
    raw = os.getenv("SQLITE_DB_PATH", "artifacts/rpa_queue.db")
    path = Path(raw)
    return path if path.is_absolute() else PROJECT_ROOT / path


def is_dry_run() -> bool:
    return os.getenv("DRY_RUN", "true").strip().lower() not in ("0", "false", "no")


def get_enabled_platforms() -> list[str]:
    raw = os.getenv("ENABLED_PLATFORMS", ",".join(ALL_PLATFORMS))
    parsed = [p.strip().lower() for p in raw.split(",") if p.strip()]
    return [p for p in parsed if p in PLATFORM_EXECUTION_MODES]


def load_menu_catalog() -> list[dict[str, Any]]:
    """Load the 15-dish canonical menu catalog from menu_catalog.json."""
    path = get_menu_catalog_path()
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, list):
        raise ValueError(f"Expected list in {path}, got {type(data).__name__}")
    return data


def normalize_item_name(name: str) -> str:
    """Normalize dish names for case-insensitive matching and idempotency hashing."""
    return " ".join(name.strip().lower().split())


__all__ = [
    "PROJECT_ROOT",
    "CONTROL_ROOM_PORT",
    "AGGREGATOR_PORT",
    "STOREFRONT_PORT",
    "AGGREGATOR_URL",
    "STOREFRONT_URL",
    "ALL_PLATFORMS",
    "PLATFORM_EXECUTION_MODES",
    "ARTIFACTS_DIR",
    "SCREENSHOTS_DIR",
    "AUDIT_LOGS_DIR",
    "VOICE_KB_JSON_PATH",
    "VOICE_KB_MD_PATH",
    "get_menu_catalog_path",
    "get_sqlite_db_path",
    "is_dry_run",
    "get_enabled_platforms",
    "load_menu_catalog",
    "normalize_item_name",
]
