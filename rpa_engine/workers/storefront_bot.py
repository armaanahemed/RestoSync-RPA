"""Async Playwright RPA worker for Portal B (Legacy Storefront Admin, port 8002)."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

from rpa_engine import SCREENSHOTS_DIR, STOREFRONT_URL
from rpa_engine.exceptions import BusinessRuleException, SystemException
from rpa_engine.parser import find_catalog_item, slugify_dish


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")


async def _capture_screenshot(page: Page, prefix: str, slug: str) -> str:
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
    path: Path = SCREENSHOTS_DIR / f"{prefix}_{slug}_{_stamp()}.png"
    try:
        await page.screenshot(path=str(path), full_page=True)
    except Exception:
        await page.screenshot(path=str(path))
    return str(path)


async def run_storefront_bot(
    item_name: str,
    action: str,
    new_price: Optional[float] = None,
    *,
    headed: bool = False,
    chaos: bool = False,
    timeout_ms: int = 15000,
) -> dict[str, Any]:
    """Run Playwright automation against Portal B (Legacy Storefront Admin, port 8002)."""
    platform = "storefront_rpa"
    catalog_item = find_catalog_item(item_name)
    if catalog_item is None:
        raise BusinessRuleException(
            f"Dish '{item_name}' not found in menu_catalog.json (SKU missing)",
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
    category = str(catalog_item["category"])
    slug = slugify_dish(display_name)
    base_url = os.getenv("STOREFRONT_URL", STOREFRONT_URL).rstrip("/")
    target_url = f"{base_url}/?chaos=true" if chaos else f"{base_url}/"

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=not headed,
            slow_mo=150 if headed else 0,
        )
        context = await browser.new_context(viewport={"width": 1280, "height": 900})
        page = await context.new_page()
        page.set_default_timeout(timeout_ms)

        try:
            await page.goto(target_url, wait_until="domcontentloaded")

            tab = page.get_by_test_id(f"tab-{category}")
            await tab.wait_for(state="visible", timeout=timeout_ms)
            await tab.click()

            row = page.get_by_test_id(f"storefront-row-{slug}")
            if await row.count() == 0:
                raise BusinessRuleException(
                    f"Dish row '{display_name}' ({slug}) not found in Storefront Admin",
                    platform=platform,
                )
            await row.wait_for(state="visible", timeout=timeout_ms)

            if norm_action in ("MARK_OOS", "RESTORE"):
                desired_checked = norm_action == "RESTORE"
                checkbox = page.get_by_test_id(f"checkbox-{slug}")
                await checkbox.set_checked(desired_checked)
            else:
                target_price = float(new_price)  # type: ignore[arg-type]
                price_str = (
                    str(int(target_price))
                    if target_price.is_integer()
                    else f"{target_price:.2f}"
                )
                price_input = page.get_by_test_id(f"price-{slug}")
                await price_input.fill(price_str)

            save_btn = page.get_by_test_id("save-changes-btn")
            await save_btn.click()

            banner = page.get_by_test_id("save-success-banner")
            await banner.wait_for(state="visible", timeout=timeout_ms)

            # Reload & re-verify persisted state from server.
            await page.reload(wait_until="domcontentloaded")
            await page.get_by_test_id(f"tab-{category}").click()
            await page.get_by_test_id(f"storefront-row-{slug}").wait_for(
                state="visible", timeout=timeout_ms
            )

            if norm_action in ("MARK_OOS", "RESTORE"):
                expected = norm_action == "RESTORE"
                actual = await page.get_by_test_id(f"checkbox-{slug}").is_checked()
                if actual != expected:
                    raise AssertionError(
                        f"Storefront post-reload check failed for '{slug}': "
                        f"checkbox={actual}, expected={expected}"
                    )
            else:
                target_price = float(new_price)  # type: ignore[arg-type]
                raw_val = (
                    await page.get_by_test_id(f"price-{slug}").input_value()
                ).strip()
                if not raw_val or abs(float(raw_val) - target_price) >= 0.01:
                    raise AssertionError(
                        f"Storefront post-reload price mismatch for '{slug}': "
                        f"got {raw_val!r}, expected {target_price:.2f}"
                    )

            ack_id = f"SF-{uuid.uuid4().hex[:8].upper()}"
            return {
                "ack_id": ack_id,
                "platform": platform,
                "item_name": display_name,
                "slug": slug,
                "category": category,
                "action": norm_action,
                "verified": True,
                "screenshot_path": None,
            }
        except (BusinessRuleException, SystemException):
            raise
        except (PlaywrightTimeoutError, PlaywrightError, AssertionError, ValueError) as exc:
            shot = await _capture_screenshot(
                page, f"storefront_rpa_{norm_action.lower()}", slug
            )
            raise SystemException(
                f"Storefront RPA failed for '{display_name}' ({norm_action}): {exc}",
                platform=platform,
                screenshot_path=shot,
            ) from exc
        except Exception as exc:
            shot: Optional[str] = None
            try:
                shot = await _capture_screenshot(page, "storefront_rpa_err", slug)
            except Exception:
                pass
            raise SystemException(
                f"Storefront RPA unexpected error for '{display_name}': {exc}",
                platform=platform,
                screenshot_path=shot,
            ) from exc
        finally:
            await context.close()
            await browser.close()


__all__ = ["run_storefront_bot"]
