"""API-first middleware adapters for UrbanPiper (Zomato/Swiggy) and Petpooja POS."""

from __future__ import annotations

import os
import uuid
from typing import Any, Optional

import httpx

from rpa_engine import is_dry_run
from rpa_engine.exceptions import BusinessRuleException, SystemException
from rpa_engine.parser import find_catalog_item


def _validate_and_resolve(
    platform: str,
    item_name: str,
    action: str,
    new_price: Optional[float],
    sku_field: str,
) -> tuple[dict[str, Any], str, str]:
    catalog_item = find_catalog_item(item_name)
    if catalog_item is None:
        raise BusinessRuleException(
            f"SKU not found in menu_catalog.json for dish '{item_name}'",
            platform=platform,
        )
    sku_id = str(catalog_item.get(sku_field, "")).strip()
    if not sku_id:
        raise BusinessRuleException(
            f"Missing '{sku_field}' mapping for dish '{catalog_item.get('display_name')}'",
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
    return catalog_item, sku_id, norm_action


def _handle_http_response(platform: str, resp: httpx.Response) -> dict[str, Any]:
    if resp.status_code in (400, 422):
        raise BusinessRuleException(
            f"{platform} API rejected payload ({resp.status_code}): {resp.text[:240]}",
            platform=platform,
        )
    if resp.status_code == 429 or resp.status_code >= 500:
        raise SystemException(
            f"{platform} API transient failure ({resp.status_code}): {resp.text[:240]}",
            platform=platform,
        )
    if resp.status_code >= 400:
        raise BusinessRuleException(
            f"{platform} API client error ({resp.status_code}): {resp.text[:240]}",
            platform=platform,
        )
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {"raw": data}
    except Exception:
        return {"raw_text": resp.text[:240]}


async def run_urbanpiper_adapter(
    item_name: str,
    action: str,
    new_price: Optional[float] = None,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """Execute a menu stock/price mutation against the UrbanPiper Atlas API."""
    platform = "urbanpiper"
    catalog_item, sku_id, norm_action = _validate_and_resolve(
        platform, item_name, action, new_price, "urbanpiper_ref_id"
    )
    display_name = str(catalog_item["display_name"])
    base_url = os.getenv("URBANPIPER_BASE_URL", "https://api.urbanpiper.com").rstrip("/")
    api_key = os.getenv("URBANPIPER_API_KEY", "").strip()
    store_id = os.getenv("URBANPIPER_STORE_ID", "").strip()

    if norm_action == "UPDATE_PRICE":
        endpoint = f"{base_url}/hub/api/v1/items/"
        payload: dict[str, Any] = {
            "location_ref_id": store_id or "DRY_RUN_STORE",
            "item_ref_id": sku_id,
            "action": "update_price",
            "price": round(float(new_price), 2),  # type: ignore[arg-type]
        }
    else:
        endpoint = f"{base_url}/hub/api/v1/items/"
        payload = {
            "location_ref_id": store_id or "DRY_RUN_STORE",
            "item_ref_ids": [sku_id],
            "action": "enable" if norm_action == "RESTORE" else "disable",
            "platforms": ["zomato", "swiggy"],
        }

    # Default ₹0 simulation path when DRY_RUN=true
    if is_dry_run():
        ack_id = f"UP-DRY-{uuid.uuid4().hex[:6].upper()}"
        return {
            "ack_id": ack_id,
            "platform": platform,
            "dry_run": True,
            "item_name": display_name,
            "sku_id": sku_id,
            "action": norm_action,
            "payload": payload,
            "endpoint": endpoint,
        }

    if not api_key or not store_id:
        raise SystemException(
            "URBANPIPER_API_KEY and URBANPIPER_STORE_ID are required when DRY_RUN=false",
            platform=platform,
        )

    headers = {
        "Authorization": f"apikey {api_key}",
        "Content-Type": "application/json",
    }
    try:
        if client is not None:
            resp = await client.post(endpoint, headers=headers, json=payload)
        else:
            async with httpx.AsyncClient(timeout=15.0) as local_client:
                resp = await local_client.post(endpoint, headers=headers, json=payload)
        body = _handle_http_response(platform, resp)
    except (BusinessRuleException, SystemException):
        raise
    except (httpx.TimeoutException, httpx.RequestError) as exc:
        raise SystemException(
            f"UrbanPiper API network error: {exc}", platform=platform
        ) from exc

    ack_id = str(body.get("reference") or body.get("id") or f"UP-LIVE-{uuid.uuid4().hex[:6].upper()}")
    return {
        "ack_id": ack_id,
        "platform": platform,
        "dry_run": False,
        "item_name": display_name,
        "sku_id": sku_id,
        "action": norm_action,
        "payload": payload,
        "response": body,
    }


async def run_petpooja_adapter(
    item_name: str,
    action: str,
    new_price: Optional[float] = None,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """Execute a menu stock/price mutation against the Petpooja POS API."""
    platform = "petpooja"
    catalog_item, sku_id, norm_action = _validate_and_resolve(
        platform, item_name, action, new_price, "petpooja_item_id"
    )
    display_name = str(catalog_item["display_name"])
    base_url = os.getenv("PETPOOJA_BASE_URL", "https://api.petpooja.com").rstrip("/")
    app_key = os.getenv("PETPOOJA_APP_KEY", "").strip()
    app_secret = os.getenv("PETPOOJA_APP_SECRET", "").strip()
    access_token = os.getenv("PETPOOJA_ACCESS_TOKEN", "").strip()
    rest_id = os.getenv("PETPOOJA_REST_ID", "").strip()

    if norm_action == "UPDATE_PRICE":
        endpoint = f"{base_url}/V1/thirdparty/genericpos/update_item_price"
        payload: dict[str, Any] = {
            "restID": rest_id or "DRY_RUN_REST",
            "type": "item",
            "itemID": [sku_id],
            "price": round(float(new_price), 2),  # type: ignore[arg-type]
        }
    else:
        endpoint = f"{base_url}/V1/thirdparty/genericpos/update_item_stock"
        payload = {
            "restID": rest_id or "DRY_RUN_REST",
            "inStock": norm_action == "RESTORE",
            "type": "item",
            "itemID": [sku_id],
            "autoTurnOnTime": "",
        }

    # Default ₹0 simulation path when DRY_RUN=true
    if is_dry_run():
        ack_id = f"PP-DRY-{uuid.uuid4().hex[:6].upper()}"
        return {
            "ack_id": ack_id,
            "platform": platform,
            "dry_run": True,
            "item_name": display_name,
            "sku_id": sku_id,
            "action": norm_action,
            "payload": payload,
            "endpoint": endpoint,
        }

    if not (app_key and app_secret and access_token and rest_id):
        raise SystemException(
            "PETPOOJA credentials (APP_KEY, APP_SECRET, ACCESS_TOKEN, REST_ID) "
            "are required when DRY_RUN=false",
            platform=platform,
        )

    headers = {
        "app-key": app_key,
        "app-secret": app_secret,
        "access-token": access_token,
        "Content-Type": "application/json",
    }
    try:
        if client is not None:
            resp = await client.post(endpoint, headers=headers, json=payload)
        else:
            async with httpx.AsyncClient(timeout=15.0) as local_client:
                resp = await local_client.post(endpoint, headers=headers, json=payload)
        body = _handle_http_response(platform, resp)
    except (BusinessRuleException, SystemException):
        raise
    except (httpx.TimeoutException, httpx.RequestError) as exc:
        raise SystemException(
            f"Petpooja API network error: {exc}", platform=platform
        ) from exc

    ack_id = str(body.get("request_id") or body.get("id") or f"PP-LIVE-{uuid.uuid4().hex[:6].upper()}")
    return {
        "ack_id": ack_id,
        "platform": platform,
        "dry_run": False,
        "item_name": display_name,
        "sku_id": sku_id,
        "action": norm_action,
        "payload": payload,
        "response": body,
    }


__all__ = ["run_urbanpiper_adapter", "run_petpooja_adapter"]
