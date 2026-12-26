"""Mock Portal A: Modern Aggregator Partner Portal (Port 8001).

FastAPI + Tailwind CSS SPA (self-contained HTML, zero build step) with:
- Signed HMAC session-cookie authentication (works on 127.0.0.1 and localhost)
- All 15 dishes loaded from menu_catalog.json, persisted to artifacts/mock_aggregator_state.json
- Live search, OOS/Restore toggle switch, inline price editor, and confirmation modal
- Chaos Mode (?chaos=true and optional ?chaos_mode=popup|session|lag)
- Clean REST API for inspection and reset
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import random
import re
import secrets
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import parse_qs, urlencode

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from rpa_engine import AGGREGATOR_PORT, ARTIFACTS_DIR, load_menu_catalog

STATE_FILE = ARTIFACTS_DIR / "mock_aggregator_state.json"
SESSION_COOKIE_NAME = "agg_session"
CHAOS_CLIENT_COOKIE_NAME = "agg_cid"
SESSION_TTL_SECONDS = 8 * 60 * 60
CHAOS_LAG_SECONDS = 3.0
CHAOS_INJECT_PROBABILITY = 0.70

_SECRET_KEY = os.getenv("AGGREGATOR_SESSION_SECRET") or hashlib.sha256(
    f"rpa-cb200-aggregator-{os.getenv('AGGREGATOR_PASS', 'admin123')}".encode("utf-8")
).digest()

_state_lock = threading.Lock()
_menu_state: dict[str, dict[str, Any]] = {}
_chaos_state: dict[str, dict[str, Any]] = {}

@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    _load_or_init_state()
    yield


app = FastAPI(title="Mock Aggregator Partner Portal", version="1.0.0", lifespan=_lifespan)


def dish_slug(display_name: str) -> str:
    """Convert dish display name to lowercase hyphenated slug."""
    return re.sub(r"[^a-z0-9]+", "-", display_name.lower()).strip("-")


def _get_credentials() -> tuple[str, str]:
    return (
        os.getenv("AGGREGATOR_USER", "admin"),
        os.getenv("AGGREGATOR_PASS", "admin123"),
    )


def _seed_items() -> dict[str, dict[str, Any]]:
    seeded: dict[str, dict[str, Any]] = {}
    for entry in load_menu_catalog():
        name = str(entry["display_name"])
        slug = dish_slug(name)
        seeded[slug] = {
            "slug": slug,
            "display_name": name,
            "category": str(entry["category"]),
            "price": round(float(entry["price"]), 2),
            "available": True,
            "urbanpiper_ref_id": entry.get("urbanpiper_ref_id", ""),
            "petpooja_item_id": entry.get("petpooja_item_id", ""),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    return seeded


def _persist_state_locked() -> None:
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = STATE_FILE.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(list(_menu_state.values()), fh, indent=2)
    os.replace(tmp_path, STATE_FILE)


def _load_or_init_state() -> None:
    global _menu_state
    with _state_lock:
        seeded = _seed_items()
        if STATE_FILE.exists():
            try:
                raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    loaded: dict[str, dict[str, Any]] = {}
                    for item in raw:
                        if isinstance(item, dict) and item.get("slug") in seeded:
                            slug = str(item["slug"])
                            base = seeded[slug].copy()
                            base["available"] = bool(item.get("available", True))
                            price = float(item.get("price", base["price"]))
                            if 0 < price <= 10000:
                                base["price"] = round(price, 2)
                            if item.get("updated_at"):
                                base["updated_at"] = str(item["updated_at"])
                            loaded[slug] = base
                    # Fill any newly added catalog items
                    for slug, val in seeded.items():
                        loaded.setdefault(slug, val)
                    _menu_state = loaded
                    return
            except Exception:
                pass
        _menu_state = seeded
        _persist_state_locked()


def _reset_state() -> list[dict[str, Any]]:
    global _menu_state
    with _state_lock:
        _menu_state = _seed_items()
        _chaos_state.clear()
        _persist_state_locked()
        return [dict(v) for v in _menu_state.values()]


def _ensure_state_loaded() -> None:
    if not _menu_state:
        _load_or_init_state()


def _list_items() -> list[dict[str, Any]]:
    _ensure_state_loaded()
    with _state_lock:
        return [dict(v) for v in _menu_state.values()]


def _sign_token(username: str) -> str:
    payload = {
        "u": username,
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
        "sid": secrets.token_hex(8),
    }
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(_SECRET_KEY, raw, hashlib.sha256).hexdigest().encode("ascii")
    return f"{raw.decode('ascii')}.{sig.decode('ascii')}"


def _verify_token(token: str | None) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    try:
        raw_str, sig_str = token.rsplit(".", 1)
        expected = hmac.new(_SECRET_KEY, raw_str.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig_str):
            return None
        payload = json.loads(base64.urlsafe_b64decode(raw_str.encode("ascii")).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def _is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _extract_chaos_params(request: Request) -> tuple[bool, str | None]:
    chaos_flag = _is_truthy(request.query_params.get("chaos"))
    chaos_mode = (request.query_params.get("chaos_mode") or "").strip().lower() or None
    if chaos_mode not in (None, "popup", "session", "lag"):
        chaos_mode = None
    if chaos_mode is not None:
        chaos_flag = True
    return chaos_flag, chaos_mode


def _build_query(
    *,
    chaos: bool = False,
    chaos_mode: str | None = None,
    expired: bool = False,
) -> str:
    params: dict[str, str] = {}
    if expired:
        params["expired"] = "1"
    if chaos:
        params["chaos"] = "true"
    if chaos_mode:
        params["chaos_mode"] = chaos_mode
    return f"?{urlencode(params)}" if params else ""


def _get_or_assign_cid(request: Request) -> tuple[str, bool]:
    existing = request.cookies.get(CHAOS_CLIENT_COOKIE_NAME)
    if existing and re.fullmatch(r"[a-f0-9]{16}", existing):
        return existing, False
    return secrets.token_hex(8), True


def _get_client_chaos_record(cid: str) -> dict[str, Any]:
    with _state_lock:
        rec = _chaos_state.get(cid)
        if rec is None:
            rec = {
                "page_hits": 0,
                "action_hits": 0,
                "session_expired_once": False,
                "chosen_random_mode": None,
                "popup_shown_count": 0,
            }
            _chaos_state[cid] = rec
        return rec


def _pick_random_chaos_mode(rec: dict[str, Any]) -> str | None:
    """Decide whether to inject a chaos fault on first hit (~70%) and avoid loops."""
    if rec["chosen_random_mode"] is None:
        if random.random() < CHAOS_INJECT_PROBABILITY:
            rec["chosen_random_mode"] = random.choice(["popup", "lag", "session"])
        else:
            rec["chosen_random_mode"] = "none"
    return rec["chosen_random_mode"] if rec["chosen_random_mode"] != "none" else None


def _render_login_page(
    *,
    chaos: bool,
    chaos_mode: str | None,
    expired: bool = False,
    error_msg: str | None = None,
    username_value: str = "",
) -> str:
    expired_html = ""
    if expired:
        expired_html = """
        <div data-testid="session-expired-banner" role="alert"
             class="banner banner-warn mb-5 rounded-xl border border-amber-400/50 bg-amber-500/15 px-4 py-3 text-sm text-amber-200 flex items-start gap-2.5">
          <span class="font-bold">&#9888;</span>
          <div>
            <p class="font-semibold text-amber-100">Session Expired</p>
            <p class="text-xs text-amber-200/90 mt-0.5">Your partner session timed out. Please sign in again to continue updating the menu.</p>
          </div>
        </div>
        """

    error_html = ""
    if error_msg:
        error_html = f"""
        <div data-testid="login-error" role="alert"
             class="banner banner-error mb-5 rounded-xl border border-rose-400/50 bg-rose-500/15 px-4 py-3 text-sm text-rose-200">
          {html.escape(error_msg)}
        </div>
        """

    chaos_badge = ""
    if chaos:
        label = f"Chaos Mode Active ({chaos_mode})" if chaos_mode else "Chaos Mode Active (Random)"
        chaos_badge = f"""
        <span class="inline-flex items-center gap-1.5 rounded-full border border-orange-400/40 bg-orange-500/15 px-3 py-1 text-xs font-semibold text-orange-200">
          <span class="h-2 w-2 rounded-full bg-orange-400"></span>
          {html.escape(label)}
        </span>
        """

    chaos_hidden = "true" if chaos else ""
    chaos_mode_hidden = html.escape(chaos_mode or "", quote=True)
    username_escaped = html.escape(username_value, quote=True)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Aggregator Partner Portal — Sign In</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      font-family: Inter, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: radial-gradient(circle at top right, #1e293b 0%, #0f172a 55%, #020617 100%);
      color: #e2e8f0;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 24px;
    }}
    .card {{
      width: 100%;
      max-width: 420px;
      background: rgba(15, 23, 42, 0.92);
      border: 1px solid rgba(148, 163, 184, 0.2);
      border-radius: 18px;
      padding: 32px;
      box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.55);
    }}
    .field-input {{
      width: 100%;
      background: #0f172a;
      border: 1px solid #334155;
      color: #f8fafc;
      border-radius: 10px;
      padding: 10px 14px;
      font-size: 14px;
      outline: none;
    }}
    .field-input:focus {{
      border-color: #f97316;
      box-shadow: 0 0 0 3px rgba(249, 115, 22, 0.2);
    }}
    .btn-primary {{
      width: 100%;
      background: linear-gradient(135deg, #f97316, #ea580c);
      color: #fff;
      font-weight: 600;
      border: none;
      border-radius: 10px;
      padding: 11px 16px;
      cursor: pointer;
      font-size: 14px;
    }}
    .btn-primary:hover {{ filter: brightness(1.08); }}
    .banner {{ margin-bottom: 16px; padding: 12px 14px; border-radius: 10px; font-size: 13px; }}
    .banner-warn {{ background: rgba(245, 158, 11, 0.14); border: 1px solid rgba(251, 191, 36, 0.45); color: #fde68a; }}
    .banner-error {{ background: rgba(244, 63, 94, 0.14); border: 1px solid rgba(251, 113, 133, 0.45); color: #fecdd3; }}
  </style>
</head>
<body class="bg-slate-950 text-slate-100">
  <div class="card">
    <div class="flex items-center justify-between gap-3 mb-6">
      <div class="flex items-center gap-3">
        <div class="h-10 w-10 rounded-xl bg-orange-500/20 border border-orange-400/40 flex items-center justify-center text-orange-400 font-bold text-lg" style="width:40px;height:40px;border-radius:10px;background:rgba(249,115,22,0.2);border:1px solid rgba(251,146,60,0.4);display:flex;align-items:center;justify-content:center;color:#fb923c;font-weight:700;">
          A
        </div>
        <div>
          <h1 class="text-lg font-bold text-white leading-tight" style="margin:0;font-size:18px;font-weight:700;color:#fff;">Aggregator Portal</h1>
          <p class="text-xs text-slate-400" style="margin:2px 0 0;font-size:12px;color:#94a3b8;">Partner Menu &amp; Stock Console (Port {AGGREGATOR_PORT})</p>
        </div>
      </div>
      {chaos_badge}
    </div>

    {expired_html}
    {error_html}

    <form method="post" action="/login" class="space-y-4">
      <input type="hidden" name="chaos" value="{chaos_hidden}" />
      <input type="hidden" name="chaos_mode" value="{chaos_mode_hidden}" />

      <div style="margin-bottom:14px;">
        <label for="username" class="block text-xs font-medium text-slate-300 mb-1.5" style="display:block;font-size:12px;color:#cbd5e1;margin-bottom:6px;">Username</label>
        <input
          id="username"
          name="username"
          type="text"
          autocomplete="username"
          required
          value="{username_escaped}"
          data-testid="login-username"
          aria-label="Username"
          placeholder="admin"
          class="field-input"
        />
      </div>

      <div style="margin-bottom:18px;">
        <label for="password" class="block text-xs font-medium text-slate-300 mb-1.5" style="display:block;font-size:12px;color:#cbd5e1;margin-bottom:6px;">Password</label>
        <input
          id="password"
          name="password"
          type="password"
          autocomplete="current-password"
          required
          data-testid="login-password"
          aria-label="Password"
          placeholder="••••••••"
          class="field-input"
        />
      </div>

      <button type="submit" data-testid="login-submit" class="btn-primary">Sign In</button>
    </form>

    <div class="mt-6 pt-4 border-t border-slate-800 text-xs text-slate-400 flex items-center justify-between" style="margin-top:20px;padding-top:14px;border-top:1px solid #1e293b;font-size:12px;color:#94a3b8;display:flex;justify-content:space-between;">
      <span>Mock Demo Credentials</span>
      <code class="text-slate-300 bg-slate-800/80 px-2 py-0.5 rounded">admin / admin123</code>
    </div>
  </div>
</body>
</html>"""


def _render_spa_page(
    *,
    username: str,
    items: list[dict[str, Any]],
    chaos: bool,
    chaos_mode: str | None,
    show_popup: bool,
) -> str:
    rows_html_parts: list[str] = []
    for item in items:
        slug = html.escape(item["slug"], quote=True)
        name = html.escape(item["display_name"], quote=True)
        category = html.escape(item["category"], quote=True)
        ref_id = html.escape(item.get("urbanpiper_ref_id", ""), quote=True)
        avail = bool(item["available"])
        avail_str = "true" if avail else "false"
        badge_text = "IN STOCK" if avail else "OUT OF STOCK"
        badge_class = "badge-in" if avail else "badge-out"
        switch_class = "switch-on" if avail else "switch-off"
        price_val = f"{float(item['price']):.2f}"
        rows_html_parts.append(
            f"""
            <tr
              data-testid="dish-row-{slug}"
              data-dish-name="{name}"
              data-category="{category}"
              data-available="{avail_str}"
              class="dish-row border-b border-slate-800/80 hover:bg-slate-800/40 transition-colors"
            >
              <td class="px-5 py-3.5">
                <div class="font-semibold text-white">{name}</div>
                <div class="text-xs text-slate-400 mt-0.5">{category} &middot; <span class="font-mono text-slate-500">{ref_id}</span></div>
              </td>
              <td class="px-4 py-3.5">
                <span
                  data-testid="status-badge-{slug}"
                  class="status-badge {badge_class}"
                >{badge_text}</span>
              </td>
              <td class="px-4 py-3.5">
                <div class="flex items-center gap-2.5">
                  <button
                    type="button"
                    role="switch"
                    aria-checked="{avail_str}"
                    aria-label="Toggle availability for {name}"
                    data-testid="toggle-oos-{slug}"
                    data-slug="{slug}"
                    data-name="{name}"
                    class="toggle-switch {switch_class}"
                  >
                    <span class="toggle-knob"></span>
                  </button>
                  <span class="text-xs text-slate-400 switch-hint">{"Available" if avail else "86'd"}</span>
                </div>
              </td>
              <td class="px-5 py-3.5">
                <div class="flex items-center justify-end gap-2">
                  <span class="text-slate-400 text-sm">&#8377;</span>
                  <input
                    type="number"
                    step="0.01"
                    min="0.01"
                    max="10000"
                    value="{price_val}"
                    data-testid="price-input-{slug}"
                    data-slug="{slug}"
                    data-current-price="{price_val}"
                    aria-label="Price for {name}"
                    class="price-input"
                  />
                  <button
                    type="button"
                    data-testid="save-price-{slug}"
                    data-slug="{slug}"
                    data-name="{name}"
                    aria-label="Save price for {name}"
                    class="btn-save"
                  >Save</button>
                </div>
              </td>
            </tr>
            """
        )

    rows_html = "\n".join(rows_html_parts)
    in_stock_count = sum(1 for i in items if i["available"])
    oos_count = len(items) - in_stock_count

    chaos_pill = ""
    if chaos:
        mode_desc = chaos_mode.upper() if chaos_mode else "RANDOM"
        chaos_pill = f"""
        <span data-testid="chaos-indicator" class="pill pill-chaos">
          CHAOS: {html.escape(mode_desc)}
        </span>
        """

    popup_display = "flex" if show_popup else "none"
    initial_state_json = json.dumps(
        {
            "chaos": chaos,
            "chaosMode": chaos_mode,
            "showPopup": show_popup,
        }
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Aggregator Partner Portal — Menu Manager</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      font-family: Inter, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: #0b1120;
      color: #e2e8f0;
    }}
    .topbar {{
      background: rgba(15, 23, 42, 0.95);
      border-bottom: 1px solid rgba(148, 163, 184, 0.16);
      position: sticky;
      top: 0;
      z-index: 20;
      backdrop-filter: blur(8px);
    }}
    .container-main {{
      max-width: 1120px;
      margin: 0 auto;
      padding: 18px 24px;
    }}
    .panel {{
      background: #0f172a;
      border: 1px solid rgba(148, 163, 184, 0.16);
      border-radius: 16px;
      overflow: hidden;
      box-shadow: 0 20px 35px -20px rgba(0, 0, 0, 0.65);
    }}
    table {{ width: 100%; border-collapse: collapse; text-align: left; }}
    th {{
      background: #131e33;
      color: #94a3b8;
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      padding: 12px 18px;
      border-bottom: 1px solid rgba(148, 163, 184, 0.16);
    }}
    td {{ padding: 13px 18px; vertical-align: middle; }}
    .dish-row {{ border-bottom: 1px solid rgba(51, 65, 85, 0.6); }}
    .dish-row:hover {{ background: rgba(30, 41, 59, 0.45); }}
    .pill {{
      display: inline-flex;
      align-items: center;
      border-radius: 9999px;
      padding: 4px 10px;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.04em;
    }}
    .pill-chaos {{
      background: rgba(249, 115, 22, 0.18);
      border: 1px solid rgba(251, 146, 60, 0.5);
      color: #fdba74;
    }}
    .status-badge {{
      display: inline-flex;
      align-items: center;
      border-radius: 9999px;
      padding: 4px 10px;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.04em;
      white-space: nowrap;
    }}
    .badge-in {{
      background: rgba(16, 185, 129, 0.16);
      border: 1px solid rgba(52, 211, 153, 0.4);
      color: #6ee7b7;
    }}
    .badge-out {{
      background: rgba(244, 63, 94, 0.16);
      border: 1px solid rgba(251, 113, 133, 0.4);
      color: #fda4af;
    }}
    .toggle-switch {{
      position: relative;
      width: 46px;
      height: 25px;
      border-radius: 9999px;
      border: 1px solid rgba(148, 163, 184, 0.25);
      cursor: pointer;
      padding: 0;
      transition: background 0.18s ease;
    }}
    .switch-on {{ background: #10b981; }}
    .switch-off {{ background: #475569; }}
    .toggle-knob {{
      position: absolute;
      top: 2px;
      width: 19px;
      height: 19px;
      border-radius: 9999px;
      background: #ffffff;
      box-shadow: 0 1px 3px rgba(0,0,0,0.35);
      transition: left 0.18s ease;
    }}
    .switch-on .toggle-knob {{ left: 23px; }}
    .switch-off .toggle-knob {{ left: 2px; }}
    .price-input {{
      width: 96px;
      background: #0b1120;
      border: 1px solid #334155;
      color: #f8fafc;
      border-radius: 8px;
      padding: 6px 10px;
      font-size: 13px;
      text-align: right;
    }}
    .price-input:focus {{ outline: none; border-color: #f97316; }}
    .btn-save {{
      background: #2563eb;
      color: #fff;
      border: none;
      border-radius: 8px;
      padding: 6px 13px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }}
    .btn-save:hover {{ background: #1d4ed8; }}
    .btn-ghost {{
      background: rgba(30, 41, 59, 0.9);
      color: #cbd5e1;
      border: 1px solid #334155;
      border-radius: 8px;
      padding: 6px 12px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      text-decoration: none;
    }}
    .btn-ghost:hover {{ background: #334155; color: #fff; }}
    .search-input {{
      width: 100%;
      max-width: 340px;
      background: #0b1120;
      border: 1px solid #334155;
      color: #f8fafc;
      border-radius: 10px;
      padding: 9px 14px;
      font-size: 14px;
    }}
    .search-input:focus {{ outline: none; border-color: #f97316; }}
    .modal-backdrop {{
      position: fixed;
      inset: 0;
      background: rgba(2, 6, 23, 0.78);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 16px;
      z-index: 60;
    }}
    .promo-backdrop {{
      position: fixed;
      inset: 0;
      background: rgba(2, 6, 23, 0.84);
      display: {popup_display};
      align-items: center;
      justify-content: center;
      padding: 16px;
      z-index: 100;
    }}
    .modal-card {{
      width: 100%;
      max-width: 440px;
      background: #0f172a;
      border: 1px solid #334155;
      border-radius: 16px;
      padding: 24px;
      box-shadow: 0 25px 50px -12px rgba(0,0,0,0.7);
    }}
    .btn-ok {{
      background: #f97316;
      color: #fff;
      border: none;
      border-radius: 9px;
      padding: 8px 16px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
    }}
    .btn-ok:hover {{ background: #ea580c; }}
    .btn-cancel {{
      background: #1e293b;
      color: #cbd5e1;
      border: 1px solid #334155;
      border-radius: 9px;
      padding: 8px 16px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
    }}
    .btn-cancel:hover {{ background: #334155; }}
    #toast {{
      position: fixed;
      bottom: 20px;
      right: 20px;
      padding: 10px 16px;
      border-radius: 10px;
      font-size: 13px;
      font-weight: 500;
      background: #1e293b;
      border: 1px solid #334155;
      color: #f8fafc;
      display: none;
      z-index: 120;
      box-shadow: 0 12px 24px rgba(0,0,0,0.45);
    }}
  </style>
</head>
<body>
  <header class="topbar">
    <div class="container-main flex flex-wrap items-center justify-between gap-4" style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;">
      <div class="flex items-center gap-3" style="display:flex;align-items:center;gap:12px;">
        <div style="width:36px;height:36px;border-radius:10px;background:rgba(249,115,22,0.2);border:1px solid rgba(251,146,60,0.4);display:flex;align-items:center;justify-content:center;color:#fb923c;font-weight:800;">
          A
        </div>
        <div>
          <h1 style="margin:0;font-size:17px;font-weight:700;color:#fff;">Aggregator Partner Portal</h1>
          <p style="margin:0;font-size:12px;color:#94a3b8;">Signed in as <strong>{html.escape(username)}</strong> &middot; Live Menu Manager</p>
        </div>
        {chaos_pill}
      </div>

      <div class="flex items-center gap-2.5" style="display:flex;align-items:center;gap:10px;">
        <span class="pill" style="background:rgba(16,185,129,0.14);border:1px solid rgba(52,211,153,0.35);color:#6ee7b7;" id="count-in-stock">
          IN STOCK: {in_stock_count}
        </span>
        <span class="pill" style="background:rgba(244,63,94,0.14);border:1px solid rgba(251,113,133,0.35);color:#fda4af;" id="count-oos">
          OOS: {oos_count}
        </span>
        <button type="button" id="reset-btn" class="btn-ghost">Reset Menu</button>
        <form method="post" action="/logout" style="margin:0;">
          <button type="submit" class="btn-ghost">Sign Out</button>
        </form>
      </div>
    </div>
  </header>

  <main class="container-main">
    <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:16px;">
      <input
        id="menu-search"
        type="search"
        data-testid="menu-search"
        aria-label="Search dishes"
        placeholder="Search dishes by name or category..."
        class="search-input"
      />
      <div style="font-size:12px;color:#94a3b8;">
        Showing <span id="visible-count">{len(items)}</span> of {len(items)} dishes &middot; Confirm dialog required before saving changes
      </div>
    </div>

    <div class="panel">
      <div style="overflow-x:auto;">
        <table>
          <thead>
            <tr>
              <th>Dish / Category</th>
              <th>Status</th>
              <th>Availability</th>
              <th style="text-align:right;">Price (INR)</th>
            </tr>
          </thead>
          <tbody id="menu-tbody">
            {rows_html}
          </tbody>
        </table>
      </div>
    </div>
  </main>

  <!-- Confirmation Modal -->
  <div id="confirm-modal" data-testid="confirm-modal" role="dialog" aria-modal="true" aria-labelledby="confirm-modal-title" class="modal-backdrop">
    <div class="modal-card">
      <h2 id="confirm-modal-title" style="margin:0 0 8px;font-size:17px;font-weight:700;color:#fff;">Confirm Menu Update</h2>
      <p id="confirm-modal-message" style="margin:0 0 20px;font-size:14px;color:#cbd5e1;line-height:1.5;">
        Apply this menu change?
      </p>
      <div style="display:flex;justify-content:flex-end;gap:10px;">
        <button type="button" id="confirm-modal-cancel" data-testid="confirm-modal-cancel" class="btn-cancel">Cancel</button>
        <button type="button" id="confirm-modal-ok" data-testid="confirm-modal-ok" class="btn-ok">Confirm</button>
      </div>
    </div>
  </div>

  <!-- Chaos Mode Promotional Overlay -->
  <div id="chaos-promo-modal" data-testid="chaos-promo-modal" role="dialog" aria-modal="true" aria-labelledby="chaos-promo-title" class="promo-backdrop">
    <div class="modal-card" style="border-color:rgba(251,146,60,0.65);background:linear-gradient(160deg,#1e1b4b,#0f172a);">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:10px;">
        <span class="pill pill-chaos">PARTNER PROMOTION</span>
        <button
          type="button"
          id="chaos-promo-dismiss"
          data-testid="chaos-promo-dismiss"
          aria-label="Close promotion"
          style="background:#334155;color:#fff;border:none;border-radius:8px;width:30px;height:30px;font-size:16px;font-weight:700;cursor:pointer;"
        >&times;</button>
      </div>
      <h2 id="chaos-promo-title" style="margin:0 0 8px;font-size:19px;font-weight:800;color:#fff;">Boost Weekend Orders by 30%!</h2>
      <p style="margin:0 0 18px;font-size:13px;color:#cbd5e1;line-height:1.5;">
        Enable Gold Sponsored Listings today to unlock top placement during peak dinner rush. (Simulated Chaos Mode click-blocking popup.)
      </p>
      <button type="button" id="chaos-promo-dismiss-cta" class="btn-ok" style="width:100%;">No Thanks, Back to Menu</button>
    </div>
  </div>

  <div id="toast"></div>

  <script>
    const PORTAL_CFG = {initial_state_json};

    let pendingAction = null;
    const confirmModal = document.getElementById("confirm-modal");
    const confirmMessage = document.getElementById("confirm-modal-message");
    const confirmOkBtn = document.getElementById("confirm-modal-ok");
    const confirmCancelBtn = document.getElementById("confirm-modal-cancel");
    const promoModal = document.getElementById("chaos-promo-modal");
    const searchInput = document.getElementById("menu-search");
    const visibleCountEl = document.getElementById("visible-count");
    const toastEl = document.getElementById("toast");
    let toastTimer = null;

    function buildApiQuery() {{
      const params = new URLSearchParams();
      if (PORTAL_CFG.chaos) params.set("chaos", "true");
      if (PORTAL_CFG.chaosMode) params.set("chaos_mode", PORTAL_CFG.chaosMode);
      const q = params.toString();
      return q ? `?${{q}}` : "";
    }}

    function showToast(msg, isError = false) {{
      toastEl.textContent = msg;
      toastEl.style.display = "block";
      toastEl.style.borderColor = isError ? "#f43f5e" : "#10b981";
      toastEl.style.color = isError ? "#fecdd3" : "#d1fae5";
      if (toastTimer) clearTimeout(toastTimer);
      toastTimer = setTimeout(() => {{ toastEl.style.display = "none"; }}, 3500);
    }}

    function refreshCounts() {{
      const rows = Array.from(document.querySelectorAll(".dish-row"));
      const inStock = rows.filter(r => r.dataset.available === "true").length;
      const oos = rows.length - inStock;
      const inEl = document.getElementById("count-in-stock");
      const oosEl = document.getElementById("count-oos");
      if (inEl) inEl.textContent = `IN STOCK: ${{inStock}}`;
      if (oosEl) oosEl.textContent = `OOS: ${{oos}}`;
    }}

    function applyRowState(item) {{
      const slug = item.slug;
      const row = document.querySelector(`[data-testid="dish-row-${{slug}}"]`);
      const badge = document.querySelector(`[data-testid="status-badge-${{slug}}"]`);
      const sw = document.querySelector(`[data-testid="toggle-oos-${{slug}}"]`);
      const priceInput = document.querySelector(`[data-testid="price-input-${{slug}}"]`);
      if (!row) return;

      const avail = Boolean(item.available);
      row.setAttribute("data-available", avail ? "true" : "false");
      if (badge) {{
        badge.textContent = avail ? "IN STOCK" : "OUT OF STOCK";
        badge.className = `status-badge ${{avail ? "badge-in" : "badge-out"}}`;
      }}
      if (sw) {{
        sw.setAttribute("aria-checked", avail ? "true" : "false");
        sw.className = `toggle-switch ${{avail ? "switch-on" : "switch-off"}}`;
        const hint = sw.parentElement ? sw.parentElement.querySelector(".switch-hint") : null;
        if (hint) hint.textContent = avail ? "Available" : "86'd";
      }}
      if (priceInput) {{
        const formatted = Number(item.price).toFixed(2);
        priceInput.value = formatted;
        priceInput.setAttribute("data-current-price", formatted);
      }}
      refreshCounts();
    }}

    function openConfirmModal(message, actionFn) {{
      confirmMessage.textContent = message;
      pendingAction = actionFn;
      confirmModal.style.display = "flex";
    }}

    function closeConfirmModal() {{
      pendingAction = null;
      confirmModal.style.display = "none";
      confirmOkBtn.disabled = false;
      confirmOkBtn.textContent = "Confirm";
    }}

    async function runApi(url, payload) {{
      const res = await fetch(url, {{
        method: "POST",
        headers: {{
          "Content-Type": "application/json",
          "Accept": "application/json"
        }},
        body: JSON.stringify(payload || {{}})
      }});
      const data = await res.json().catch(() => ({{}}));
      if (res.status === 401 && data.redirect) {{
        window.location.href = data.redirect;
        return null;
      }}
      if (!res.ok) {{
        throw new Error(data.detail || `Request failed (${{res.status}})`);
      }}
      return data;
    }}

    // Search filter
    searchInput.addEventListener("input", () => {{
      const term = searchInput.value.trim().toLowerCase();
      let visible = 0;
      document.querySelectorAll(".dish-row").forEach(row => {{
        const name = (row.dataset.dishName || "").toLowerCase();
        const cat = (row.dataset.category || "").toLowerCase();
        const match = !term || name.includes(term) || cat.includes(term);
        row.style.display = match ? "" : "none";
        if (match) visible += 1;
      }});
      visibleCountEl.textContent = String(visible);
    }});

    // Toggle switches
    document.querySelectorAll("[data-testid^='toggle-oos-']").forEach(btn => {{
      btn.addEventListener("click", () => {{
        const slug = btn.dataset.slug;
        const name = btn.dataset.name;
        const currentlyAvailable = btn.getAttribute("aria-checked") === "true";
        const targetAvailable = !currentlyAvailable;
        const label = targetAvailable ? "IN STOCK" : "OUT OF STOCK";
        openConfirmModal(`Mark "${{name}}" as ${{label}}?`, async () => {{
          const data = await runApi(`/api/menu/${{slug}}/toggle${{buildApiQuery()}}`, {{ available: targetAvailable }});
          if (data && data.item) {{
            applyRowState(data.item);
            showToast(`${{data.item.display_name}} updated to ${{data.item.available ? "IN STOCK" : "OUT OF STOCK"}}`);
          }}
        }});
      }});
    }});

    // Save price buttons
    document.querySelectorAll("[data-testid^='save-price-']").forEach(btn => {{
      btn.addEventListener("click", () => {{
        const slug = btn.dataset.slug;
        const name = btn.dataset.name;
        const input = document.querySelector(`[data-testid="price-input-${{slug}}"]`);
        if (!input) return;
        const parsed = Number(input.value);
        if (!Number.isFinite(parsed) || parsed <= 0 || parsed > 10000) {{
          showToast("Price must be between 0.01 and 10000.00", true);
          return;
        }}
        const oldPrice = input.getAttribute("data-current-price") || "";
        const newPrice = parsed.toFixed(2);
        openConfirmModal(`Update price of "${{name}}" from ₹${{oldPrice}} to ₹${{newPrice}}?`, async () => {{
          const data = await runApi(`/api/menu/${{slug}}/price${{buildApiQuery()}}`, {{ price: parsed }});
          if (data && data.item) {{
            applyRowState(data.item);
            showToast(`${{data.item.display_name}} price saved: ₹${{Number(data.item.price).toFixed(2)}}`);
          }}
        }});
      }});
    }});

    confirmCancelBtn.addEventListener("click", closeConfirmModal);

    confirmOkBtn.addEventListener("click", async () => {{
      if (!pendingAction) return;
      const fn = pendingAction;
      confirmOkBtn.disabled = true;
      confirmOkBtn.textContent = "Saving...";
      try {{
        await fn();
      }} catch (err) {{
        showToast(err.message || "Update failed", true);
      }} finally {{
        closeConfirmModal();
      }}
    }});

    // Chaos popup dismissal
    function dismissPromo() {{
      if (promoModal) promoModal.style.display = "none";
    }}
    const promoDismissBtn = document.getElementById("chaos-promo-dismiss");
    const promoDismissCta = document.getElementById("chaos-promo-dismiss-cta");
    if (promoDismissBtn) promoDismissBtn.addEventListener("click", dismissPromo);
    if (promoDismissCta) promoDismissCta.addEventListener("click", dismissPromo);

    // Reset button
    const resetBtn = document.getElementById("reset-btn");
    if (resetBtn) {{
      resetBtn.addEventListener("click", async () => {{
        try {{
          const res = await fetch("/api/reset", {{ method: "POST" }});
          const data = await res.json();
          if (res.ok && Array.isArray(data.items)) {{
            data.items.forEach(applyRowState);
            showToast("Menu reset to catalog defaults");
          }}
        }} catch (err) {{
          showToast("Failed to reset menu", true);
        }}
      }});
    }}
  </script>
</body>
</html>"""


async def _maybe_apply_action_chaos(request: Request) -> JSONResponse | None:
    chaos, chaos_mode = _extract_chaos_params(request)
    if not chaos:
        return None

    cid, is_new = _get_or_assign_cid(request)
    rec = _get_client_chaos_record(cid)
    with _state_lock:
        rec["action_hits"] += 1
        effective_mode = chaos_mode or _pick_random_chaos_mode(rec)

    if effective_mode == "lag":
        await asyncio.sleep(CHAOS_LAG_SECONDS)
        return None

    if effective_mode == "session":
        should_expire = False
        with _state_lock:
            if not rec["session_expired_once"]:
                rec["session_expired_once"] = True
                should_expire = True
        if should_expire:
            redirect_url = f"/login{_build_query(expired=True, chaos=True, chaos_mode=chaos_mode)}"
            resp = JSONResponse(
                status_code=401,
                content={
                    "detail": "Session expired due to security timeout. Please sign in again.",
                    "error": "session_expired",
                    "redirect": redirect_url,
                },
            )
            resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
            if is_new:
                resp.set_cookie(CHAOS_CLIENT_COOKIE_NAME, cid, httponly=True, samesite="lax", path="/")
            return resp

    return None


@app.get("/health")
def health() -> dict[str, Any]:
    items = _list_items()
    return {
        "status": "ok",
        "service": "aggregator_portal",
        "port": AGGREGATOR_PORT,
        "item_count": len(items),
        "state_file": str(STATE_FILE),
    }


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request) -> HTMLResponse:
    chaos, chaos_mode = _extract_chaos_params(request)
    expired = _is_truthy(request.query_params.get("expired"))
    html_body = _render_login_page(chaos=chaos, chaos_mode=chaos_mode, expired=expired)
    resp = HTMLResponse(html_body)
    cid, is_new = _get_or_assign_cid(request)
    if is_new:
        resp.set_cookie(CHAOS_CLIENT_COOKIE_NAME, cid, httponly=True, samesite="lax", path="/")
    return resp


@app.post("/login", response_model=None)
async def login_submit(request: Request) -> Response:
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        body = await request.json()
        username = str(body.get("username", "")).strip()
        password = str(body.get("password", ""))
        chaos = _is_truthy(str(body.get("chaos", "")))
        chaos_mode = str(body.get("chaos_mode", "")).strip().lower() or None
    else:
        raw_body = (await request.body()).decode("utf-8", errors="replace")
        form_data = parse_qs(raw_body, keep_blank_values=True)
        username = (form_data.get("username") or [""])[0].strip()
        password = (form_data.get("password") or [""])[0]
        chaos = _is_truthy((form_data.get("chaos") or [""])[0])
        chaos_mode = (form_data.get("chaos_mode") or [""])[0].strip().lower() or None

    if chaos_mode not in (None, "popup", "session", "lag"):
        chaos_mode = None
    if chaos_mode:
        chaos = True

    expected_user, expected_pass = _get_credentials()
    if username == expected_user and password == expected_pass:
        token = _sign_token(username)
        target = f"/{_build_query(chaos=chaos, chaos_mode=chaos_mode)}"
        resp = RedirectResponse(url=target, status_code=303)
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=SESSION_TTL_SECONDS,
        )
        cid, is_new = _get_or_assign_cid(request)
        if is_new:
            resp.set_cookie(CHAOS_CLIENT_COOKIE_NAME, cid, httponly=True, samesite="lax", path="/")
        return resp

    html_body = _render_login_page(
        chaos=chaos,
        chaos_mode=chaos_mode,
        expired=False,
        error_msg="Invalid username or password. Try admin / admin123.",
        username_value=username,
    )
    return HTMLResponse(html_body, status_code=401)


@app.post("/logout", response_model=None)
def logout(request: Request) -> Response:
    chaos, chaos_mode = _extract_chaos_params(request)
    target = f"/login{_build_query(chaos=chaos, chaos_mode=chaos_mode)}"
    accept = request.headers.get("accept", "")
    if "application/json" in accept and "text/html" not in accept:
        resp: JSONResponse | RedirectResponse = JSONResponse({"ok": True, "redirect": target})
    else:
        resp = RedirectResponse(url=target, status_code=303)
    resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return resp


@app.get("/", response_class=HTMLResponse, response_model=None)
def index(request: Request) -> Response:
    chaos, chaos_mode = _extract_chaos_params(request)
    session = _verify_token(request.cookies.get(SESSION_COOKIE_NAME))
    if not session:
        target = f"/login{_build_query(chaos=chaos, chaos_mode=chaos_mode)}"
        return RedirectResponse(url=target, status_code=302)

    cid, is_new = _get_or_assign_cid(request)
    show_popup = False
    if chaos:
        rec = _get_client_chaos_record(cid)
        with _state_lock:
            rec["page_hits"] += 1
            effective_mode = chaos_mode or _pick_random_chaos_mode(rec)
            if effective_mode == "popup" and rec["popup_shown_count"] < 1:
                show_popup = True
                rec["popup_shown_count"] += 1
            elif chaos_mode == "popup":
                # Deterministic popup mode shows once per fresh page load
                show_popup = True

    items = _list_items()
    html_body = _render_spa_page(
        username=str(session.get("u", "admin")),
        items=items,
        chaos=chaos,
        chaos_mode=chaos_mode,
        show_popup=show_popup,
    )
    resp = HTMLResponse(html_body)
    if is_new:
        resp.set_cookie(CHAOS_CLIENT_COOKIE_NAME, cid, httponly=True, samesite="lax", path="/")
    return resp


@app.get("/api/menu")
def api_get_menu() -> dict[str, Any]:
    items = _list_items()
    return {"items": items, "count": len(items)}


@app.post("/api/menu/{slug}/toggle")
async def api_toggle_item(slug: str, request: Request) -> JSONResponse:
    session = _verify_token(request.cookies.get(SESSION_COOKIE_NAME))
    if not session:
        chaos, chaos_mode = _extract_chaos_params(request)
        return JSONResponse(
            status_code=401,
            content={
                "detail": "Authentication required",
                "error": "session_expired",
                "redirect": f"/login{_build_query(expired=True, chaos=chaos, chaos_mode=chaos_mode)}",
            },
        )

    chaos_resp = await _maybe_apply_action_chaos(request)
    if chaos_resp is not None:
        return chaos_resp

    desired: bool | None = None
    try:
        raw_body = await request.body()
        if raw_body.strip():
            body = json.loads(raw_body.decode("utf-8"))
            if isinstance(body, dict) and "available" in body:
                desired = bool(body["available"])
    except Exception:
        return JSONResponse(status_code=400, content={"detail": "Invalid JSON body"})

    _ensure_state_loaded()
    with _state_lock:
        if slug not in _menu_state:
            return JSONResponse(status_code=404, content={"detail": f"Dish not found: {slug}"})
        item = _menu_state[slug]
        item["available"] = (not item["available"]) if desired is None else desired
        item["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _persist_state_locked()
        updated = dict(item)

    return JSONResponse({"ok": True, "item": updated})


@app.post("/api/menu/{slug}/price")
async def api_update_price(slug: str, request: Request) -> JSONResponse:
    session = _verify_token(request.cookies.get(SESSION_COOKIE_NAME))
    if not session:
        chaos, chaos_mode = _extract_chaos_params(request)
        return JSONResponse(
            status_code=401,
            content={
                "detail": "Authentication required",
                "error": "session_expired",
                "redirect": f"/login{_build_query(expired=True, chaos=chaos, chaos_mode=chaos_mode)}",
            },
        )

    chaos_resp = await _maybe_apply_action_chaos(request)
    if chaos_resp is not None:
        return chaos_resp

    try:
        body = await request.json()
        raw_price = body.get("price") if isinstance(body, dict) else None
        price = float(raw_price)
    except Exception:
        return JSONResponse(status_code=422, content={"detail": "Invalid price payload"})

    if price <= 0 or price > 10000:
        return JSONResponse(
            status_code=422,
            content={"detail": f"Price must be > 0 and <= 10000, got {price}"},
        )

    _ensure_state_loaded()
    with _state_lock:
        if slug not in _menu_state:
            return JSONResponse(status_code=404, content={"detail": f"Dish not found: {slug}"})
        item = _menu_state[slug]
        item["price"] = round(price, 2)
        item["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _persist_state_locked()
        updated = dict(item)

    return JSONResponse({"ok": True, "item": updated})


@app.post("/api/reset")
def api_reset() -> JSONResponse:
    items = _reset_state()
    resp = JSONResponse({"ok": True, "items": items, "count": len(items)})
    resp.delete_cookie(CHAOS_CLIENT_COOKIE_NAME, path="/")
    return resp


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=AGGREGATOR_PORT)
