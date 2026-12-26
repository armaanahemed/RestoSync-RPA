"""Async Playwright RPA worker for Portal A (Modern Aggregator, port 8001)."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

from rpa_engine import AGGREGATOR_URL, SCREENSHOTS_DIR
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


async def _dismiss_chaos_modal_if_present(
    page: Page, slug: str, recovery_screenshots: list[str]
) -> bool:
    modal = page.get_by_test_id("chaos-promo-modal")
    try:
        if await modal.count() > 0 and await modal.first.is_visible():
            shot = await _capture_screenshot(page, "aggregator_chaos_popup", slug)
            recovery_screenshots.append(shot)
            dismiss_btn = page.get_by_test_id("chaos-promo-dismiss")
            await dismiss_btn.click(timeout=5000)
            await modal.first.wait_for(state="hidden", timeout=5000)
            return True
    except PlaywrightError:
        pass
    return False


async def _login_if_needed(
    page: Page,
    slug: str,
    recovery_screenshots: list[str],
    username: str,
    password: str,
    timeout_ms: int,
) -> bool:
    login_user = page.get_by_test_id("login-username")
    on_login = "/login" in page.url.lower()
    if not on_login:
        try:
            on_login = await login_user.count() > 0 and await login_user.first.is_visible()
        except PlaywrightError:
            on_login = False

    if not on_login:
        return False

    expired_banner = page.get_by_test_id("session-expired-banner")
    try:
        if await expired_banner.count() > 0 and await expired_banner.first.is_visible():
            shot = await _capture_screenshot(page, "aggregator_chaos_session", slug)
            recovery_screenshots.append(shot)
    except PlaywrightError:
        pass

    await login_user.wait_for(state="visible", timeout=timeout_ms)
    await login_user.fill(username)
    await page.get_by_test_id("login-password").fill(password)
    await page.get_by_test_id("login-submit").click()
    await page.wait_for_timeout(300)
    await page.get_by_test_id("menu-search").wait_for(state="visible", timeout=timeout_ms)
    return True


async def _search_dish(
    page: Page,
    display_name: str,
    slug: str,
    timeout_ms: int,
) -> None:
    search = page.get_by_test_id("menu-search")
    await search.wait_for(state="visible", timeout=timeout_ms)
    await search.fill("")
    await search.fill(display_name)
    row = page.get_by_test_id(f"dish-row-{slug}")
    await row.wait_for(state="visible", timeout=timeout_ms)


async def _wait_for_confirm_and_ok(
    page: Page,
    slug: str,
    recovery_screenshots: list[str],
    username: str,
    password: str,
    timeout_ms: int,
) -> None:
    modal = page.get_by_test_id("confirm-modal")
    ok_btn = page.get_by_test_id("confirm-modal-ok")

    try:
        await modal.wait_for(state="visible", timeout=min(timeout_ms, 8000))
    except PlaywrightTimeoutError:
        # Check if a chaos popup or session expiry intercepted the action.
        if await _dismiss_chaos_modal_if_present(page, slug, recovery_screenshots):
            raise
        if await _login_if_needed(page, slug, recovery_screenshots, username, password, timeout_ms):
            raise
        raise

    try:
        await ok_btn.click(timeout=5000)
    except PlaywrightError:
        if await _dismiss_chaos_modal_if_present(page, slug, recovery_screenshots):
            await ok_btn.click(timeout=5000)
        else:
            raise

    await modal.wait_for(state="hidden", timeout=timeout_ms)


async def _verify_availability(
    page: Page, slug: str, expected_available: bool, timeout_ms: int
) -> None:
    row = page.get_by_test_id(f"dish-row-{slug}")
    badge = page.get_by_test_id(f"status-badge-{slug}")
    expected_attr = "true" if expected_available else "false"
    expected_text = "IN STOCK" if expected_available else "OUT OF STOCK"

    # Wait up to timeout_ms (tolerates ~3s chaos latency) for DOM state to settle.
    deadline_steps = max(1, int(timeout_ms / 250))
    last_attr = None
    last_text = None
    for _ in range(deadline_steps):
        if "/login" in page.url.lower():
            break
        try:
            last_attr = (await row.get_attribute("data-available", timeout=1500) or "").strip().lower()
            last_text = (await badge.inner_text(timeout=1500) or "").strip().upper()
            if last_attr == expected_attr and expected_text in last_text:
                return
        except PlaywrightError:
            pass
        await page.wait_for_timeout(250)

    raise AssertionError(
        f"Post-save verification failed for '{slug}': "
        f"data-available={last_attr!r} (expected {expected_attr!r}), "
        f"badge={last_text!r} (expected {expected_text!r})"
    )


async def _verify_price(
    page: Page, slug: str, expected_price: float, timeout_ms: int
) -> None:
    price_input = page.get_by_test_id(f"price-input-{slug}")
    deadline_steps = max(1, int(timeout_ms / 250))
    last_val = None
    for _ in range(deadline_steps):
        if "/login" in page.url.lower():
            break
        try:
            raw = (await price_input.input_value(timeout=1500)).strip()
            last_val = raw
            if raw and abs(float(raw) - float(expected_price)) < 0.01:
                return
        except (PlaywrightError, ValueError):
            pass
        await page.wait_for_timeout(250)

    raise AssertionError(
        f"Post-save price verification failed for '{slug}': "
        f"got {last_val!r}, expected {expected_price:.2f}"
    )


async def run_aggregator_bot(
    item_name: str,
    action: str,
    new_price: Optional[float] = None,
    *,
    headed: bool = False,
    chaos: bool = False,
    timeout_ms: int = 15000,
) -> dict[str, Any]:
    """Run Playwright automation against Portal A (Aggregator Portal, port 8001)."""
    platform = "aggregator_rpa"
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
    slug = slugify_dish(display_name)
    base_url = os.getenv("AGGREGATOR_URL", AGGREGATOR_URL).rstrip("/")
    target_url = f"{base_url}/?chaos=true" if chaos else f"{base_url}/"
    username = os.getenv("AGGREGATOR_USER", "admin")
    password = os.getenv("AGGREGATOR_PASS", "admin123")

    recovery_screenshots: list[str] = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=not headed,
            slow_mo=150 if headed else 0,
        )
        context = await browser.new_context(viewport={"width": 1366, "height": 900})
        page = await context.new_page()
        page.set_default_timeout(timeout_ms)

        try:
            await page.goto(target_url, wait_until="domcontentloaded")
            await _login_if_needed(
                page, slug, recovery_screenshots, username, password, timeout_ms
            )
            await _dismiss_chaos_modal_if_present(page, slug, recovery_screenshots)

            # Inner recovery loop handles popup / session-expiry mid-action cleanly.
            last_exc: Optional[Exception] = None
            for inner_try in range(3):
                try:
                    await _login_if_needed(
                        page, slug, recovery_screenshots, username, password, timeout_ms
                    )
                    await _dismiss_chaos_modal_if_present(page, slug, recovery_screenshots)
                    await _search_dish(page, display_name, slug, timeout_ms)

                    row = page.get_by_test_id(f"dish-row-{slug}")
                    if await row.count() == 0:
                        raise BusinessRuleException(
                            f"Dish row '{display_name}' ({slug}) not present in Aggregator Portal",
                            platform=platform,
                        )

                    if norm_action in ("MARK_OOS", "RESTORE"):
                        desired_available = norm_action == "RESTORE"
                        current_attr = (await row.get_attribute("data-available") or "").strip().lower()
                        current_available = current_attr == "true"

                        if current_available != desired_available:
                            toggle = page.get_by_test_id(f"toggle-oos-{slug}")
                            await toggle.click(timeout=5000)
                            await _wait_for_confirm_and_ok(
                                page,
                                slug,
                                recovery_screenshots,
                                username,
                                password,
                                timeout_ms,
                            )

                        # Handle session expiry triggered by mutation POST.
                        if await _login_if_needed(
                            page, slug, recovery_screenshots, username, password, timeout_ms
                        ):
                            await _dismiss_chaos_modal_if_present(
                                page, slug, recovery_screenshots
                            )
                            await _search_dish(page, display_name, slug, timeout_ms)
                            cur_after = (
                                await page.get_by_test_id(f"dish-row-{slug}").get_attribute(
                                    "data-available"
                                )
                                or ""
                            ).strip().lower()
                            if (cur_after == "true") != desired_available:
                                raise PlaywrightTimeoutError(
                                    "Session expired during availability update; retrying action"
                                )

                        await _dismiss_chaos_modal_if_present(
                            page, slug, recovery_screenshots
                        )
                        await _verify_availability(
                            page, slug, desired_available, timeout_ms
                        )
                    else:
                        price_input = page.get_by_test_id(f"price-input-{slug}")
                        save_btn = page.get_by_test_id(f"save-price-{slug}")
                        target_price = float(new_price)  # type: ignore[arg-type]
                        price_str = (
                            str(int(target_price))
                            if target_price.is_integer()
                            else f"{target_price:.2f}"
                        )
                        await price_input.fill(price_str)
                        await save_btn.click(timeout=5000)
                        await _wait_for_confirm_and_ok(
                            page,
                            slug,
                            recovery_screenshots,
                            username,
                            password,
                            timeout_ms,
                        )

                        if await _login_if_needed(
                            page, slug, recovery_screenshots, username, password, timeout_ms
                        ):
                            await _dismiss_chaos_modal_if_present(
                                page, slug, recovery_screenshots
                            )
                            await _search_dish(page, display_name, slug, timeout_ms)
                            cur_val = (
                                await page.get_by_test_id(f"price-input-{slug}").input_value()
                            ).strip()
                            if not cur_val or abs(float(cur_val) - target_price) >= 0.01:
                                raise PlaywrightTimeoutError(
                                    "Session expired during price update; retrying action"
                                )

                        await _dismiss_chaos_modal_if_present(
                            page, slug, recovery_screenshots
                        )
                        await _verify_price(page, slug, target_price, timeout_ms)

                    last_exc = None
                    break
                except BusinessRuleException:
                    raise
                except (PlaywrightTimeoutError, PlaywrightError, AssertionError) as exc:
                    last_exc = exc
                    if inner_try < 2:
                        await _dismiss_chaos_modal_if_present(
                            page, slug, recovery_screenshots
                        )
                        await _login_if_needed(
                            page, slug, recovery_screenshots, username, password, timeout_ms
                        )
                        await page.wait_for_timeout(400)
                    continue

            if last_exc is not None:
                shot = await _capture_screenshot(page, f"aggregator_rpa_{norm_action.lower()}", slug)
                raise SystemException(
                    f"Aggregator RPA failed for '{display_name}' ({norm_action}): {last_exc}",
                    platform=platform,
                    screenshot_path=shot,
                ) from last_exc

            ack_id = f"AGG-{uuid.uuid4().hex[:8].upper()}"
            return {
                "ack_id": ack_id,
                "platform": platform,
                "item_name": display_name,
                "slug": slug,
                "action": norm_action,
                "verified": True,
                "chaos_recovered": bool(recovery_screenshots),
                "screenshot_path": recovery_screenshots[-1] if recovery_screenshots else None,
            }
        except (BusinessRuleException, SystemException):
            raise
        except Exception as exc:
            shot: Optional[str] = None
            try:
                shot = await _capture_screenshot(page, f"aggregator_rpa_err", slug)
            except Exception:
                pass
            raise SystemException(
                f"Aggregator RPA unexpected error for '{display_name}': {exc}",
                platform=platform,
                screenshot_path=shot,
            ) from exc
        finally:
            await context.close()
            await browser.close()


__all__ = ["run_aggregator_bot"]
