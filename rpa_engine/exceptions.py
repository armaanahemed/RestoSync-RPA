"""Enterprise REFramework-inspired exception hierarchy for the RPA orchestrator."""

from __future__ import annotations

from typing import Optional


class RPAError(Exception):
    """Base exception for all orchestrator errors."""

    error_type: str = "RPA_ERROR"
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        platform: Optional[str] = None,
        screenshot_path: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.platform = platform
        self.screenshot_path = screenshot_path


class BusinessRuleException(RPAError):
    """Non-retryable data or policy error (0 retries).

    Examples: missing dish SKU, invalid price (<= 0 or > 10000),
    ambiguous dish name, HTTP 400/422 from middleware API.
    """

    error_type: str = "BUSINESS_ERROR"
    retryable: bool = False


class SystemException(RPAError):
    """Transient technical failure (up to 3 retries with 2s/4s/8s backoff).

    Examples: portal timeout, detached DOM element, session expiry redirect,
    blocking promo popup modal, HTTP 429/5xx API error.
    """

    error_type: str = "SYSTEM_ERROR"
    retryable: bool = True


__all__ = ["RPAError", "BusinessRuleException", "SystemException"]
