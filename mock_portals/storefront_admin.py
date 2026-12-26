"""Mock Portal B: Legacy HTML Table-Based Storefront Admin (Port 8002).

Deliberately classic retro admin panel styled with gray beveled frames,
navy headers, folder tabs (Starters / Mains / Breads), and a single form POST
that saves edits across all categories simultaneously.
"""

from __future__ import annotations

import html
import json
import os
import re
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

from rpa_engine import ARTIFACTS_DIR, STOREFRONT_PORT, load_menu_catalog

STATE_FILE = ARTIFACTS_DIR / "mock_storefront_state.json"
CATEGORIES = ("Starters", "Mains", "Breads")

_state_lock = threading.Lock()
_menu_state: dict[str, dict[str, Any]] = {}

@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    _load_or_init_state()
    yield


app = FastAPI(title="Legacy Storefront Admin Panel", version="1.0.0", lifespan=_lifespan)


def dish_slug(display_name: str) -> str:
    """Convert dish display name to lowercase hyphenated slug."""
    return re.sub(r"[^a-z0-9]+", "-", display_name.lower()).strip("-")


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
        _persist_state_locked()
        return [dict(v) for v in _menu_state.values()]


def _ensure_state_loaded() -> None:
    if not _menu_state:
        _load_or_init_state()


def _list_items() -> list[dict[str, Any]]:
    _ensure_state_loaded()
    with _state_lock:
        return [dict(v) for v in _menu_state.values()]


def _render_admin_page(
    *,
    items: list[dict[str, Any]],
    active_tab: str = "Starters",
    saved: bool = False,
    error_msg: str | None = None,
) -> str:
    if active_tab not in CATEGORIES:
        active_tab = "Starters"

    grouped: dict[str, list[dict[str, Any]]] = {cat: [] for cat in CATEGORIES}
    for item in items:
        cat = item["category"]
        grouped.setdefault(cat, []).append(item)

    tab_buttons_html = []
    for cat in CATEGORIES:
        is_active = cat == active_tab
        cls = "tab-btn tab-active" if is_active else "tab-btn"
        count = len(grouped.get(cat, []))
        cat_esc = html.escape(cat, quote=True)
        tab_buttons_html.append(
            f'<button type="button" data-testid="tab-{cat_esc}" data-tab="{cat_esc}" '
            f'aria-selected="{"true" if is_active else "false"}" role="tab" class="{cls}">'
            f"{cat_esc} ({count})</button>"
        )

    tab_panels_html = []
    for cat in CATEGORIES:
        is_active = cat == active_tab
        display_style = "block" if is_active else "none"
        cat_esc = html.escape(cat, quote=True)
        rows = []
        for idx, item in enumerate(grouped.get(cat, []), start=1):
            slug = html.escape(item["slug"], quote=True)
            name = html.escape(item["display_name"], quote=True)
            ref_id = html.escape(item.get("petpooja_item_id", ""), quote=True)
            checked_attr = "checked" if item["available"] else ""
            price_val = f"{float(item['price']):.2f}"
            row_cls = "row-even" if idx % 2 == 0 else "row-odd"
            status_text = "Active" if item["available"] else "Hidden (OOS)"
            status_cls = "status-active" if item["available"] else "status-oos"
            rows.append(
                f"""
                <tr
                  data-testid="storefront-row-{slug}"
                  data-dish-name="{name}"
                  data-category="{cat_esc}"
                  class="{row_cls}"
                >
                  <td class="cell-center">{idx}</td>
                  <td><code>{ref_id}</code></td>
                  <td class="cell-name">{name}</td>
                  <td>{cat_esc}</td>
                  <td class="cell-center">
                    <label class="checkbox-wrap">
                      <input
                        type="checkbox"
                        name="avail__{slug}"
                        value="1"
                        data-testid="checkbox-{slug}"
                        aria-label="Available {name}"
                        {checked_attr}
                      />
                      <span class="{status_cls}">{status_text}</span>
                    </label>
                  </td>
                  <td class="cell-right">
                    <span class="currency">Rs.</span>
                    <input
                      type="number"
                      step="0.01"
                      min="0.01"
                      max="10000"
                      name="price__{slug}"
                      data-testid="price-{slug}"
                      aria-label="Price {name}"
                      value="{price_val}"
                      class="price-box"
                    />
                  </td>
                </tr>
                """
            )
        rows_joined = "\n".join(rows)
        tab_panels_html.append(
            f"""
            <div class="tab-panel" data-panel="{cat_esc}" style="display:{display_style};">
              <table class="legacy-table" cellspacing="0" cellpadding="6">
                <thead>
                  <tr>
                    <th style="width:42px;">#</th>
                    <th style="width:92px;">Item Code</th>
                    <th>Dish Name</th>
                    <th style="width:110px;">Category</th>
                    <th style="width:155px;text-align:center;">Available on Site</th>
                    <th style="width:155px;text-align:right;">Menu Price</th>
                  </tr>
                </thead>
                <tbody>
                  {rows_joined}
                </tbody>
              </table>
            </div>
            """
        )

    banner_html = ""
    if saved:
        banner_html = """
        <div data-testid="save-success-banner" role="status" class="banner banner-success">
          <strong>&#10004; Changes Saved:</strong> Storefront catalog has been updated successfully across all categories.
        </div>
        """
    elif error_msg:
        banner_html = f"""
        <div data-testid="save-error-banner" role="alert" class="banner banner-error">
          <strong>&#9888; Save Failed:</strong> {html.escape(error_msg)}
        </div>
        """

    in_stock = sum(1 for i in items if i["available"])
    oos = len(items) - in_stock
    active_tab_esc = html.escape(active_tab, quote=True)
    tabs_joined = "\n".join(tab_buttons_html)
    panels_joined = "\n".join(tab_panels_html)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Direct Storefront Backoffice Admin v2.4</title>
  <style>
    body {{
      margin: 0;
      padding: 18px;
      font-family: Verdana, Tahoma, Arial, sans-serif;
      font-size: 12px;
      color: #111827;
      background: #c8cfd8;
    }}
    .window-shell {{
      max-width: 980px;
      margin: 0 auto;
      background: #e5e7eb;
      border-top: 2px solid #ffffff;
      border-left: 2px solid #ffffff;
      border-right: 2px solid #4b5563;
      border-bottom: 2px solid #4b5563;
      box-shadow: 3px 3px 0 rgba(0,0,0,0.22);
    }}
    .header-bar {{
      background: linear-gradient(90deg, #003366, #004c99);
      color: #ffffff;
      padding: 12px 16px;
      border-bottom: 2px solid #002244;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
    }}
    .header-bar h1 {{
      margin: 0;
      font-size: 15px;
      font-weight: bold;
      letter-spacing: 0.02em;
    }}
    .header-meta {{
      font-size: 11px;
      color: #dbeafe;
    }}
    .toolbar {{
      background: #d4d8de;
      border-bottom: 1px solid #9ca3af;
      padding: 8px 16px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
    }}
    .stat-box {{
      background: #f3f4f6;
      border: 1px solid #9ca3af;
      padding: 3px 8px;
      font-size: 11px;
      font-weight: bold;
    }}
    .content-area {{
      padding: 16px;
    }}
    .banner {{
      padding: 10px 12px;
      margin-bottom: 14px;
      font-size: 12px;
      border: 1px solid;
    }}
    .banner-success {{
      background: #dcfce7;
      border-color: #15803d;
      color: #14532d;
    }}
    .banner-error {{
      background: #fee2e2;
      border-color: #b91c1c;
      color: #7f1d1d;
    }}
    .tab-strip {{
      display: flex;
      gap: 3px;
      margin-bottom: -1px;
      position: relative;
      z-index: 2;
    }}
    .tab-btn {{
      font-family: Verdana, Tahoma, Arial, sans-serif;
      font-size: 12px;
      font-weight: bold;
      padding: 7px 16px;
      background: #d1d5db;
      color: #1f2937;
      border: 1px solid #6b7280;
      border-bottom: 1px solid #4b5563;
      cursor: pointer;
    }}
    .tab-btn:hover {{
      background: #e5e7eb;
    }}
    .tab-active {{
      background: #ffffff;
      color: #003366;
      border-top: 2px solid #003366;
      border-bottom: 1px solid #ffffff;
    }}
    .tab-frame {{
      background: #ffffff;
      border: 1px solid #4b5563;
      padding: 12px;
    }}
    .legacy-table {{
      width: 100%;
      border-collapse: collapse;
      border: 1px solid #9ca3af;
    }}
    .legacy-table th {{
      background: #dce3ec;
      color: #002244;
      border: 1px solid #9ca3af;
      font-size: 11px;
      text-align: left;
      padding: 7px 8px;
    }}
    .legacy-table td {{
      border: 1px solid #cbd5e1;
      padding: 7px 8px;
      vertical-align: middle;
    }}
    .row-odd {{ background: #ffffff; }}
    .row-even {{ background: #f4f6f9; }}
    .cell-center {{ text-align: center; }}
    .cell-right {{ text-align: right; white-space: nowrap; }}
    .cell-name {{ font-weight: bold; color: #0f172a; }}
    .checkbox-wrap {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      cursor: pointer;
    }}
    .status-active {{ color: #166534; font-weight: bold; font-size: 11px; }}
    .status-oos {{ color: #991b1b; font-weight: bold; font-size: 11px; }}
    .currency {{ color: #4b5563; font-size: 11px; margin-right: 4px; }}
    .price-box {{
      width: 82px;
      padding: 4px 6px;
      border: 1px solid #6b7280;
      font-family: "Courier New", monospace;
      font-size: 12px;
      text-align: right;
      background: #ffffff;
    }}
    .form-footer {{
      margin-top: 14px;
      padding: 10px 12px;
      background: #d4d8de;
      border: 1px solid #9ca3af;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
    }}
    .btn-classic {{
      font-family: Verdana, Tahoma, Arial, sans-serif;
      font-size: 12px;
      font-weight: bold;
      padding: 6px 14px;
      background: #e5e7eb;
      color: #111827;
      border-top: 2px solid #ffffff;
      border-left: 2px solid #ffffff;
      border-right: 2px solid #4b5563;
      border-bottom: 2px solid #4b5563;
      cursor: pointer;
    }}
    .btn-classic:active {{
      border-top: 2px solid #4b5563;
      border-left: 2px solid #4b5563;
      border-right: 2px solid #ffffff;
      border-bottom: 2px solid #ffffff;
    }}
    .btn-save-primary {{
      background: #003366;
      color: #ffffff;
      border-top: 2px solid #3b82f6;
      border-left: 2px solid #3b82f6;
      border-right: 2px solid #001a33;
      border-bottom: 2px solid #001a33;
      padding: 7px 18px;
    }}
    .btn-save-primary:hover {{
      background: #004080;
    }}
    .footer-note {{
      text-align: right;
      font-size: 10px;
      color: #4b5563;
      padding: 6px 16px 10px;
    }}
  </style>
</head>
<body>
  <div class="window-shell">
    <div class="header-bar">
      <div>
        <h1>Direct Storefront Menu Administration (Legacy v2.4)</h1>
        <div class="header-meta">Restaurant Backoffice &raquo; Catalog Management &raquo; Port {STOREFRONT_PORT}</div>
      </div>
      <div class="header-meta">Module: <strong>Online Ordering Sync</strong></div>
    </div>

    <div class="toolbar">
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <span class="stat-box">Total Items: {len(items)}</span>
        <span class="stat-box" style="color:#166534;">Available: {in_stock}</span>
        <span class="stat-box" style="color:#991b1b;">Out of Stock: {oos}</span>
      </div>
      <div style="font-size:11px;color:#374151;">
        Note: Unsaved edits are preserved when switching category tabs.
      </div>
    </div>

    <div class="content-area">
      {banner_html}

      <div class="tab-strip" role="tablist" aria-label="Menu categories">
        {tabs_joined}
      </div>

      <form method="post" action="/save" id="storefront-form">
        <input type="hidden" name="active_tab" id="active-tab-input" value="{active_tab_esc}" />

        <div class="tab-frame">
          {panels_joined}
        </div>

        <div class="form-footer">
          <div style="font-size:11px;color:#374151;">
            Single-submit form: clicking <strong>Save Changes</strong> persists all 3 categories.
          </div>
          <div style="display:flex;gap:8px;">
            <button type="button" class="btn-classic" id="reset-defaults-btn">Reset Defaults</button>
            <button type="submit" data-testid="save-changes-btn" class="btn-classic btn-save-primary">Save Changes</button>
          </div>
        </div>
      </form>
    </div>

    <div class="footer-note">
      Legacy Storefront Admin Panel &copy; Local Mock Environment (Zero External Cost)
    </div>
  </div>

  <script>
    const tabButtons = Array.from(document.querySelectorAll(".tab-btn"));
    const tabPanels = Array.from(document.querySelectorAll(".tab-panel"));
    const activeTabInput = document.getElementById("active-tab-input");

    function activateTab(tabName) {{
      tabButtons.forEach(btn => {{
        const active = btn.dataset.tab === tabName;
        btn.className = active ? "tab-btn tab-active" : "tab-btn";
        btn.setAttribute("aria-selected", active ? "true" : "false");
      }});
      tabPanels.forEach(panel => {{
        panel.style.display = panel.dataset.panel === tabName ? "block" : "none";
      }});
      if (activeTabInput) activeTabInput.value = tabName;
    }}

    tabButtons.forEach(btn => {{
      btn.addEventListener("click", () => activateTab(btn.dataset.tab));
    }});

    document.querySelectorAll("input[type='checkbox'][data-testid^='checkbox-']").forEach(cb => {{
      cb.addEventListener("change", () => {{
        const labelSpan = cb.parentElement ? cb.parentElement.querySelector("span") : null;
        if (labelSpan) {{
          labelSpan.textContent = cb.checked ? "Active" : "Hidden (OOS)";
          labelSpan.className = cb.checked ? "status-active" : "status-oos";
        }}
      }});
    }});

    const resetBtn = document.getElementById("reset-defaults-btn");
    if (resetBtn) {{
      resetBtn.addEventListener("click", async () => {{
        const res = await fetch("/api/reset", {{ method: "POST" }});
        if (res.ok) {{
          const tab = activeTabInput ? activeTabInput.value : "Starters";
          window.location.href = `/?tab=${{encodeURIComponent(tab)}}`;
        }}
      }});
    }}
  </script>
</body>
</html>"""


@app.get("/health")
def health() -> dict[str, Any]:
    items = _list_items()
    return {
        "status": "ok",
        "service": "storefront_admin",
        "port": STOREFRONT_PORT,
        "item_count": len(items),
        "state_file": str(STATE_FILE),
    }


@app.get("/api/menu")
def api_get_menu() -> dict[str, Any]:
    items = _list_items()
    return {"items": items, "count": len(items)}


@app.post("/api/reset")
def api_reset() -> JSONResponse:
    items = _reset_state()
    return JSONResponse({"ok": True, "items": items, "count": len(items)})


@app.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    active_tab = request.query_params.get("tab", "Starters")
    saved = request.query_params.get("saved", "").lower() in ("1", "true", "yes")
    items = _list_items()
    return HTMLResponse(_render_admin_page(items=items, active_tab=active_tab, saved=saved))


@app.post("/save", response_model=None)
async def save_changes(request: Request) -> Response:
    raw_body = (await request.body()).decode("utf-8", errors="replace")
    form_data = parse_qs(raw_body, keep_blank_values=True)
    active_tab = (form_data.get("active_tab") or ["Starters"])[0]
    if active_tab not in CATEGORIES:
        active_tab = "Starters"

    _ensure_state_loaded()
    with _state_lock:
        # Validate prices before mutating any state
        pending_updates: dict[str, tuple[bool, float]] = {}
        for slug, current in _menu_state.items():
            available = f"avail__{slug}" in form_data
            raw_price_list = form_data.get(f"price__{slug}")
            raw_price = raw_price_list[0] if raw_price_list else None
            if raw_price is None or str(raw_price).strip() == "":
                price = float(current["price"])
            else:
                try:
                    price = float(str(raw_price).strip())
                except ValueError:
                    items = [dict(v) for v in _menu_state.values()]
                    return HTMLResponse(
                        _render_admin_page(
                            items=items,
                            active_tab=active_tab,
                            error_msg=f"Invalid price for {current['display_name']}: {raw_price}",
                        ),
                        status_code=400,
                    )
                if price <= 0 or price > 10000:
                    items = [dict(v) for v in _menu_state.values()]
                    return HTMLResponse(
                        _render_admin_page(
                            items=items,
                            active_tab=active_tab,
                            error_msg=f"Price for {current['display_name']} must be between 0.01 and 10000.00.",
                        ),
                        status_code=400,
                    )
            pending_updates[slug] = (available, round(price, 2))

        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        for slug, (available, price) in pending_updates.items():
            _menu_state[slug]["available"] = available
            _menu_state[slug]["price"] = price
            _menu_state[slug]["updated_at"] = now_iso
        _persist_state_locked()

    qs = urlencode({"saved": "1", "tab": active_tab})
    return RedirectResponse(url=f"/?{qs}", status_code=303)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=STOREFRONT_PORT)
