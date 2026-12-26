"""Natural-language command parser with Pydantic v2 validation.

Supports optional Gemini / OpenRouter LLM parsing (via httpx, zero heavy SDKs)
and a rock-solid zero-cost offline English + Hinglish regex fallback.
"""

from __future__ import annotations

import json
import os
import re
from enum import Enum
from typing import Any, Optional

import httpx
from pydantic import BaseModel, Field, ValidationError, model_validator

from rpa_engine import load_menu_catalog, normalize_item_name


class ActionType(str, Enum):
    """Supported canonical menu mutation intents."""

    MARK_OOS = "MARK_OOS"
    RESTORE = "RESTORE"
    UPDATE_PRICE = "UPDATE_PRICE"


class MenuTask(BaseModel):
    """Single validated menu update task extracted from a manager command."""

    item_name: str = Field(..., min_length=1, max_length=120)
    action: ActionType
    new_price: Optional[float] = None

    @model_validator(mode="after")
    def validate_task(self) -> "MenuTask":
        cleaned = " ".join(self.item_name.strip().split())
        if not cleaned:
            raise ValueError("item_name cannot be empty")
        self.item_name = cleaned

        if self.action == ActionType.UPDATE_PRICE:
            if self.new_price is None:
                raise ValueError("new_price is required for UPDATE_PRICE action")
            if self.new_price <= 0 or self.new_price > 10000:
                raise ValueError(
                    f"Invalid price {self.new_price}: must be > 0 and <= 10000"
                )
        elif self.new_price is not None:
            if self.new_price <= 0 or self.new_price > 10000:
                raise ValueError(
                    f"Invalid price {self.new_price}: must be > 0 and <= 10000"
                )
        return self


class ParseResult(BaseModel):
    """Structured parser output containing all extracted MenuTasks."""

    tasks: list[MenuTask]
    parser_mode: str
    raw_command: str


def slugify_dish(name: str) -> str:
    """Convert display name to frozen portal slug (lowercase, non-alnum -> '-')."""
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")


def find_catalog_item(
    name: str, catalog: Optional[list[dict[str, Any]]] = None
) -> Optional[dict[str, Any]]:
    """Find a dish record in menu_catalog.json by normalized name or slug."""
    items = catalog if catalog is not None else load_menu_catalog()
    target_norm = normalize_item_name(name)
    target_slug = slugify_dish(name)
    for item in items:
        display = str(item.get("display_name", ""))
        if normalize_item_name(display) == target_norm:
            return item
        if slugify_dish(display) == target_slug:
            return item
    return None


def _match_catalog_in_text(
    text: str, catalog: list[dict[str, Any]]
) -> Optional[str]:
    """Return canonical display_name if a catalog dish appears in text (longest first)."""
    norm_text = f" {normalize_item_name(text)} "
    candidates = sorted(
        (str(item.get("display_name", "")) for item in catalog if item.get("display_name")),
        key=len,
        reverse=True,
    )
    for display in candidates:
        norm_dish = normalize_item_name(display)
        if re.search(rf"(?<!\w){re.escape(norm_dish)}(?!\w)", norm_text):
            return display
    return None


# Ordered regex rules for offline English + Hinglish intent parsing.
_SPLIT_RE = re.compile(r"\s+(?:aur|and)\s+|[,;&]+", flags=re.IGNORECASE)

_OOS_PATTERNS = [
    r"\bnot\s+in\s+stock\b",
    r"\bout\s+of\s+stock\b",
    r"\bsold\s+out\b",
    r"\bnot\s+available\b",
    r"\bno\s+longer\s+available\b",
    r"\bunavailable\b",
    r"\bband\s+kar\s*do\b",
    r"\bband\s+kardo\b",
    r"\bband\s+karo\b",
    r"\bband\b",
    r"\bkhatam\s+ho\s+gaya\b",
    r"\bkhatam\b",
    r"\boos\b",
    r"\bdisable\b",
    r"\bremove\b",
    r"\bstop\b",
    r"\bturn\s+off\b",
    r"\bswitch\s+off\b",
    r"\bmark\s+off\b",
    r"\boff\b",
    r"\b86\b",
]

_RESTORE_PATTERNS = [
    r"\bback\s+in\s+stock\b",
    r"\bin\s+stock\b",
    r"\bchalu\s+kar\s*do\b",
    r"\bchalu\s+kardo\b",
    r"\bchalu\s+karo\b",
    r"\bchalu\b",
    r"\bwapas\s+on\b",
    r"\bwapas\s+chalu\b",
    r"\bwapas\b",
    r"\brestore\b",
    r"\bavailable\b",
    r"\benable\b",
    r"\bresume\b",
    r"\bturn\s+on\b",
    r"\bswitch\s+on\b",
    r"\bbring\s+back\b",
    r"\bback\b",
    r"\bon\b",
]

_OOS_RE = re.compile("|".join(_OOS_PATTERNS), flags=re.IGNORECASE)
_RESTORE_RE = re.compile("|".join(_RESTORE_PATTERNS), flags=re.IGNORECASE)

_EXPLICIT_PRICE_PATTERNS = [
    re.compile(
        r"(?:price|rate|cost)\s*(?:of\s+.*?)?(?:to|=|:|at|as|is)?\s*(?:rs\.?|inr|₹)?\s*(-?\d+(?:\.\d+)?)\b",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"(?:rs\.?|inr|₹)\s*(-?\d+(?:\.\d+)?)\b",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"(-?\d+(?:\.\d+)?)\s*(?:rs\.?|inr|rupees?|₹)?\s*(?:kar\s*do|kardo|karo|set\s+karo)\b",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:set|change|update|make)\s+.+?\s+to\s+(?:rs\.?|inr|₹)?\s*(-?\d+(?:\.\d+)?)\b",
        flags=re.IGNORECASE,
    ),
    re.compile(
        r"\bto\s+(?:rs\.?|inr|₹)?\s*(-?\d+(?:\.\d+)?)\s*$",
        flags=re.IGNORECASE,
    ),
]

_PRICE_KEYWORD_RE = re.compile(
    r"\b(?:price|rate|cost|rs\.?|inr|rupees?|kar\s*do|kardo)\b|₹",
    flags=re.IGNORECASE,
)

_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9])(-?\d+(?:\.\d+)?)(?![A-Za-z0-9])")

_FILLER_WORDS = {
    "mark",
    "set",
    "change",
    "update",
    "make",
    "put",
    "please",
    "pls",
    "plz",
    "kindly",
    "turn",
    "switch",
    "the",
    "a",
    "an",
    "as",
    "of",
    "to",
    "for",
    "at",
    "is",
    "in",
    "from",
    "by",
    "ka",
    "ki",
    "ke",
    "ko",
    "kar",
    "do",
    "karo",
    "kardo",
    "price",
    "rate",
    "cost",
    "rs",
    "inr",
    "rupee",
    "rupees",
    "item",
    "dish",
    "menu",
    "now",
    "today",
    "immediately",
    "currently",
    "status",
    "stock",
    "hai",
    "ho",
    "gaya",
    "gayi",
    "se",
    "pe",
    "par",
    "it",
    "this",
}


def _strip_noise_for_item_name(
    clause: str,
    catalog: list[dict[str, Any]],
    matched_number_raw: Optional[str] = None,
) -> str:
    """Extract dish name cleanly, preferring canonical catalog match when present."""
    catalog_match = _match_catalog_in_text(clause, catalog)
    if catalog_match:
        return catalog_match

    cleaned = clause
    if matched_number_raw is not None:
        cleaned = re.sub(
            rf"(?<![A-Za-z0-9]){re.escape(matched_number_raw)}(?![A-Za-z0-9])",
            " ",
            cleaned,
        )
    cleaned = _OOS_RE.sub(" ", cleaned)
    cleaned = _RESTORE_RE.sub(" ", cleaned)
    cleaned = cleaned.replace("₹", " ").replace("=", " ").replace(":", " ")
    cleaned = re.sub(r"\brs\.?\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_.,;:")

    tokens = cleaned.split()
    while tokens and tokens[0].lower().strip(".,;:") in _FILLER_WORDS:
        tokens.pop(0)
    while tokens and tokens[-1].lower().strip(".,;:") in _FILLER_WORDS:
        tokens.pop()

    # Also drop standalone trailing/leading connector words inside
    filtered = [t for t in tokens if t.lower().strip(".,;:") not in {"price", "rate", "cost", "rs", "inr", "rupee", "rupees"}]
    result = " ".join(filtered).strip(" -_.,;:")
    return result


def _extract_price(clause: str) -> tuple[Optional[float], Optional[str]]:
    """Extract explicit or bare numeric price from clause.

    Returns (price_float, raw_number_str). Does NOT treat '86' as a price
    unless explicit price keywords are present.
    """
    has_price_kw = bool(_PRICE_KEYWORD_RE.search(clause))

    for pat in _EXPLICIT_PRICE_PATTERNS:
        m = pat.search(clause)
        if m:
            raw = m.group(1)
            return float(raw), raw

    # Fallback: standalone number (e.g., "Butter Naan 15000" or "Paneer Tikka -50")
    nums = list(_NUMBER_RE.finditer(clause))
    if nums:
        # Take the last number in the clause
        raw = nums[-1].group(1)
        if raw == "86" and not has_price_kw:
            return None, None
        return float(raw), raw

    return None, None


def _parse_single_clause(
    clause: str, catalog: list[dict[str, Any]]
) -> tuple[Optional[MenuTask], Optional[str]]:
    """Parse one clause. Returns (MenuTask | None, unresolved_item_name | None)."""
    text = clause.strip()
    if not text:
        return None, None

    has_price_kw = bool(_PRICE_KEYWORD_RE.search(text))
    has_oos = bool(_OOS_RE.search(text))
    has_restore = bool(_RESTORE_RE.search(text))

    price_val, price_raw = _extract_price(text)

    action: Optional[ActionType] = None
    new_price: Optional[float] = None

    if price_val is not None and (has_price_kw or not (has_oos or has_restore)):
        # Price update intent — pass price_val straight to MenuTask so invalid prices
        # like 0, -50, or 15000 raise pydantic.ValidationError!
        action = ActionType.UPDATE_PRICE
        new_price = price_val
    elif has_oos:
        # Check OOS before Restore so 'unavailable' / 'not available' / 'out of stock' win.
        # Special case: "not in stock" or "wapas band karo"
        action = ActionType.MARK_OOS
    elif has_restore:
        action = ActionType.RESTORE
    else:
        item_only = _strip_noise_for_item_name(text, catalog)
        return None, (item_only if item_only else None)

    item_name = _strip_noise_for_item_name(text, catalog, matched_number_raw=price_raw)
    if not item_name:
        raise ValueError(f"Could not determine dish name in clause: {text!r}")

    task = MenuTask(item_name=item_name, action=action, new_price=new_price)
    return task, None


def parse_with_regex(
    command_text: str, catalog: Optional[list[dict[str, Any]]] = None
) -> list[MenuTask]:
    """Offline English + Hinglish regex parser (zero external API cost)."""
    items = catalog if catalog is not None else load_menu_catalog()
    raw = command_text.strip()
    if not raw:
        raise ValueError("Command text cannot be empty")

    clauses = [c.strip() for c in _SPLIT_RE.split(raw) if c.strip()]
    parsed_slots: list[tuple[Optional[MenuTask], Optional[str]]] = [
        _parse_single_clause(clause, items) for clause in clauses
    ]

    # Collect inheritable non-price actions for phrases like:
    # "Mark Butter Naan and Garlic Naan out of stock"
    # "Band karo Paneer Tikka aur Dal Makhani"
    inheritable_actions = [
        t.action
        for t, _ in parsed_slots
        if t is not None and t.action in (ActionType.MARK_OOS, ActionType.RESTORE)
    ]

    tasks: list[MenuTask] = []
    for idx, (task, unresolved_item) in enumerate(parsed_slots):
        if task is not None:
            tasks.append(task)
            continue
        if unresolved_item and inheritable_actions:
            # Prefer nearest neighbor non-price action (forward first, else backward)
            chosen: Optional[ActionType] = None
            for nxt_task, _ in parsed_slots[idx + 1 :]:
                if nxt_task is not None and nxt_task.action in (
                    ActionType.MARK_OOS,
                    ActionType.RESTORE,
                ):
                    chosen = nxt_task.action
                    break
            if chosen is None:
                for prev_task, _ in reversed(parsed_slots[:idx]):
                    if prev_task is not None and prev_task.action in (
                        ActionType.MARK_OOS,
                        ActionType.RESTORE,
                    ):
                        chosen = prev_task.action
                        break
            if chosen is not None:
                tasks.append(MenuTask(item_name=unresolved_item, action=chosen))

    if not tasks:
        raise ValueError(f"Could not parse any menu action from: {command_text!r}")
    return tasks


def _build_llm_prompt(command_text: str, catalog: list[dict[str, Any]]) -> str:
    dish_names = [str(item.get("display_name", "")) for item in catalog]
    return (
        "You are an intent parser for a restaurant menu RPA orchestrator. "
        "Convert the manager's English or Hinglish command into a JSON array of objects.\n"
        "Each object MUST have keys: item_name (string), action (one of MARK_OOS, RESTORE, UPDATE_PRICE), "
        "new_price (number or null).\n"
        f"Known menu dishes: {', '.join(dish_names)}.\n"
        "Preserve unknown dish names exactly (do NOT drop them). "
        "Preserve invalid numeric prices (like 0, -50, 15000) so downstream validation rejects them. "
        "Return ONLY raw JSON array, no markdown fences.\n"
        f"Command: {command_text}"
    )


def _extract_json_array(text: str) -> list[dict[str, Any]]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("[")
    end = cleaned.rfind("]")
    if start == -1 or end == -1 or end < start:
        raise ValueError("LLM response did not contain a JSON array")
    data = json.loads(cleaned[start : end + 1])
    if not isinstance(data, list) or not data:
        raise ValueError("LLM JSON payload must be a non-empty list")
    return data


def _determine_llm_provider() -> Optional[str]:
    configured = os.getenv("LLM_PROVIDER", "").strip().lower()
    if configured in ("regex", "offline", "none", "false", "0"):
        return None
    if configured == "gemini":
        return "gemini" if os.getenv("GEMINI_API_KEY", "").strip() else None
    if configured == "openrouter":
        return "openrouter" if os.getenv("OPENROUTER_API_KEY", "").strip() else None
    if not configured:
        if os.getenv("GEMINI_API_KEY", "").strip():
            return "gemini"
        if os.getenv("OPENROUTER_API_KEY", "").strip():
            return "openrouter"
    return None


async def _parse_with_gemini(
    command_text: str, catalog: list[dict[str, Any]]
) -> list[MenuTask]:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model = os.getenv("GEMINI_MODEL", "gemini-2.0-flash").strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    prompt = _build_llm_prompt(command_text, catalog)
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.0},
    }
    async with httpx.AsyncClient(timeout=12.0) as client:
        resp = await client.post(url, params={"key": api_key}, json=payload)
        resp.raise_for_status()
        body = resp.json()
    text = body["candidates"][0]["content"]["parts"][0]["text"]
    raw_items = _extract_json_array(text)
    return [MenuTask.model_validate(item) for item in raw_items]


async def _parse_with_openrouter(
    command_text: str, catalog: list[dict[str, Any]]
) -> list[MenuTask]:
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    model = os.getenv("OPENROUTER_MODEL", "google/gemini-2.0-flash-001").strip()
    url = "https://openrouter.ai/api/v1/chat/completions"
    prompt = _build_llm_prompt(command_text, catalog)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "temperature": 0.0,
        "messages": [{"role": "user", "content": prompt}],
    }
    async with httpx.AsyncClient(timeout=12.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()
    text = body["choices"][0]["message"]["content"]
    raw_items = _extract_json_array(text)
    return [MenuTask.model_validate(item) for item in raw_items]


async def parse_command_async(command_text: str) -> ParseResult:
    """Parse a manager command using configured LLM with graceful regex fallback.

    Pydantic ValidationError (e.g. invalid price <= 0 or > 10000) is NEVER swallowed
    so the orchestrator immediately halts with VALIDATION_ERROR.
    """
    catalog = load_menu_catalog()
    provider = _determine_llm_provider()

    if provider == "gemini":
        try:
            tasks = await _parse_with_gemini(command_text, catalog)
            return ParseResult(
                tasks=tasks, parser_mode="gemini", raw_command=command_text
            )
        except ValidationError:
            raise
        except Exception:
            pass
    elif provider == "openrouter":
        try:
            tasks = await _parse_with_openrouter(command_text, catalog)
            return ParseResult(
                tasks=tasks, parser_mode="openrouter", raw_command=command_text
            )
        except ValidationError:
            raise
        except Exception:
            pass

    tasks = parse_with_regex(command_text, catalog)
    return ParseResult(tasks=tasks, parser_mode="regex", raw_command=command_text)


def parse_command(command_text: str) -> ParseResult:
    """Synchronous regex parser helper (always offline, ₹0 cost)."""
    catalog = load_menu_catalog()
    tasks = parse_with_regex(command_text, catalog)
    return ParseResult(tasks=tasks, parser_mode="regex", raw_command=command_text)


__all__ = [
    "ActionType",
    "MenuTask",
    "ParseResult",
    "slugify_dish",
    "find_catalog_item",
    "parse_with_regex",
    "parse_command",
    "parse_command_async",
]
