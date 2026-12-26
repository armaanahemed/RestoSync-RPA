"""Central hybrid RPA orchestrator with SQLite queue, idempotency, and retries."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

from pydantic import ValidationError

from rpa_engine import PLATFORM_EXECUTION_MODES, get_enabled_platforms
from rpa_engine.exceptions import BusinessRuleException, SystemException
from rpa_engine.parser import MenuTask, find_catalog_item, parse_command_async
from rpa_engine.queue_manager import QueueManager
from rpa_engine.workers.aggregator_bot import run_aggregator_bot
from rpa_engine.workers.api_adapters import run_petpooja_adapter, run_urbanpiper_adapter
from rpa_engine.workers.storefront_bot import run_storefront_bot
from rpa_engine.workers.voice_kb_sync import run_voice_kb_sync

RETRY_BACKOFF_SECONDS: tuple[int, ...] = (2, 4, 8)  # 3 retries after initial attempt

# Serialize writes per individual platform within a single event loop while keeping
# all 5 distinct platforms running fully concurrently via asyncio.gather.
_PLATFORM_LOCKS: dict[str, asyncio.Lock] = {}


def _get_platform_lock(platform_name: str) -> asyncio.Lock:
    lock = _PLATFORM_LOCKS.get(platform_name)
    if lock is None:
        lock = asyncio.Lock()
        _PLATFORM_LOCKS[platform_name] = lock
    return lock


def _format_validation_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        parts: list[str] = []
        for err in exc.errors():
            msg = str(err.get("msg", "Invalid input")).replace("Value error, ", "")
            loc = ".".join(str(x) for x in err.get("loc", []))
            parts.append(f"{loc}: {msg}" if loc else msg)
        return "; ".join(parts) if parts else str(exc)
    return str(exc)


async def _dispatch_worker(
    platform_name: str,
    item_name: str,
    action: str,
    new_price: Optional[float],
    *,
    headed: bool,
    chaos: bool,
) -> dict[str, Any]:
    if platform_name == "urbanpiper":
        return await run_urbanpiper_adapter(item_name, action, new_price)
    if platform_name == "petpooja":
        return await run_petpooja_adapter(item_name, action, new_price)
    if platform_name == "aggregator_rpa":
        return await run_aggregator_bot(
            item_name, action, new_price, headed=headed, chaos=chaos
        )
    if platform_name == "storefront_rpa":
        return await run_storefront_bot(
            item_name, action, new_price, headed=headed, chaos=chaos
        )
    if platform_name == "voice_kb":
        return await run_voice_kb_sync(item_name, action, new_price)
    raise BusinessRuleException(
        f"Unknown platform '{platform_name}'", platform=platform_name
    )


async def _execute_job_with_retries(
    queue: QueueManager,
    job: dict[str, Any],
    *,
    headed: bool = False,
    chaos: bool = False,
) -> tuple[dict[str, Any], Optional[str]]:
    job_id = str(job["job_id"])
    platform_name = str(job["platform_name"])
    item_name = str(job["item_name"])
    action = str(job["action"])
    new_price = float(job["new_price"]) if job["new_price"] is not None else None
    max_attempts = 1 + len(RETRY_BACKOFF_SECONDS)

    lock = _get_platform_lock(platform_name)
    last_error: Optional[str] = None
    last_screenshot: Optional[str] = job.get("screenshot_path")

    async with lock:
        for attempt in range(1, max_attempts + 1):
            queue.update_job(
                job_id,
                status="RUNNING" if attempt == 1 else "RETRYING",
                attempts=attempt,
            )
            try:
                res = await _dispatch_worker(
                    platform_name,
                    item_name,
                    action,
                    new_price,
                    headed=headed,
                    chaos=chaos,
                )
                ack_id = str(res.get("ack_id") or "")
                shot = res.get("screenshot_path") or last_screenshot
                updated = queue.update_job(
                    job_id,
                    status="SUCCESS",
                    attempts=attempt,
                    external_ack_id=ack_id,
                    screenshot_path=shot,
                    clear_error=True,
                )
                return updated, None
            except BusinessRuleException as exc:
                # 0 retries for business/policy errors (missing SKU, bad price, HTTP 400/422)
                shot = exc.screenshot_path or last_screenshot
                msg = exc.message
                updated = queue.update_job(
                    job_id,
                    status="BUSINESS_ERROR",
                    attempts=attempt,
                    error_type="BUSINESS_ERROR",
                    error_message=msg,
                    screenshot_path=shot,
                )
                return updated, f"[{platform_name}] {item_name}: {msg}"
            except SystemException as exc:
                last_error = exc.message
                if exc.screenshot_path:
                    last_screenshot = exc.screenshot_path
                if attempt <= len(RETRY_BACKOFF_SECONDS):
                    backoff = RETRY_BACKOFF_SECONDS[attempt - 1]
                    queue.update_job(
                        job_id,
                        status="RETRYING",
                        attempts=attempt,
                        error_type="SYSTEM_ERROR",
                        error_message=f"{last_error} (retrying in {backoff}s)",
                        screenshot_path=last_screenshot,
                    )
                    await asyncio.sleep(backoff)
                    continue
                updated = queue.update_job(
                    job_id,
                    status="SYSTEM_ERROR",
                    attempts=attempt,
                    error_type="SYSTEM_ERROR",
                    error_message=last_error,
                    screenshot_path=last_screenshot,
                )
                return updated, f"[{platform_name}] {item_name}: {last_error}"
            except Exception as exc:
                last_error = f"Unexpected error: {exc}"
                if attempt <= len(RETRY_BACKOFF_SECONDS):
                    backoff = RETRY_BACKOFF_SECONDS[attempt - 1]
                    queue.update_job(
                        job_id,
                        status="RETRYING",
                        attempts=attempt,
                        error_type="SYSTEM_ERROR",
                        error_message=f"{last_error} (retrying in {backoff}s)",
                        screenshot_path=last_screenshot,
                    )
                    await asyncio.sleep(backoff)
                    continue
                updated = queue.update_job(
                    job_id,
                    status="SYSTEM_ERROR",
                    attempts=attempt,
                    error_type="SYSTEM_ERROR",
                    error_message=last_error,
                    screenshot_path=last_screenshot,
                )
                return updated, f"[{platform_name}] {item_name}: {last_error}"

    final = queue.get_job(job_id) or job
    return final, last_error


def _resolve_overall_status(
    executed_jobs: list[dict[str, Any]],
    deduplicated_jobs: list[dict[str, Any]],
) -> str:
    if not executed_jobs:
        return "DUPLICATE" if deduplicated_jobs else "SUCCESS"

    statuses = {str(j.get("status", "")).upper() for j in executed_jobs}
    if statuses == {"SUCCESS"}:
        return "SUCCESS"
    if statuses == {"BUSINESS_ERROR"}:
        return "BUSINESS_ERROR"
    if statuses == {"SYSTEM_ERROR"}:
        return "SYSTEM_ERROR"
    return "PARTIAL"


def _task_to_dict(task: MenuTask) -> dict[str, Any]:
    return {
        "item_name": task.item_name,
        "action": task.action.value,
        "new_price": task.new_price,
    }


async def process_manager_command(
    command_text: str, headed: bool = False, chaos: bool = False
) -> dict[str, Any]:
    """Parse, validate, deduplicate, enqueue, and execute a manager command."""
    started = time.perf_counter()
    raw_command = (command_text or "").strip()

    # Step 1: Parse + Pydantic validation (no browser/API/DB calls on invalid input).
    try:
        parsed = await parse_command_async(raw_command)
    except (ValidationError, ValueError) as exc:
        err_msg = _format_validation_error(exc)
        return {
            "command_text": raw_command,
            "status": "VALIDATION_ERROR",
            "parser_mode": "validation",
            "tasks": [],
            "jobs": [],
            "deduplicated_jobs": [],
            "errors": [err_msg],
            "csv_path": None,
            "duration_ms": int((time.perf_counter() - started) * 1000),
        }

    # Step 2: Enqueue per-platform jobs with 5-minute SHA-256 idempotency.
    queue = QueueManager()
    enabled_platforms = get_enabled_platforms()
    tasks_dicts = [_task_to_dict(t) for t in parsed.tasks]

    new_jobs: list[dict[str, Any]] = []
    deduplicated_jobs: list[dict[str, Any]] = []

    for task in parsed.tasks:
        # Preserve unknown dish names so workers raise BusinessRuleException (0 retries).
        catalog_hit = find_catalog_item(task.item_name)
        canonical_name = (
            str(catalog_hit["display_name"]) if catalog_hit is not None else task.item_name
        )
        for platform in enabled_platforms:
            exec_mode = PLATFORM_EXECUTION_MODES[platform]
            job, created = queue.enqueue_job(
                platform_name=platform,
                execution_mode=exec_mode,
                item_name=canonical_name,
                action=task.action.value,
                new_price=task.new_price,
            )
            if created:
                new_jobs.append(job)
            else:
                deduplicated_jobs.append(job)

    if not new_jobs:
        return {
            "command_text": raw_command,
            "status": "DUPLICATE",
            "parser_mode": parsed.parser_mode,
            "tasks": tasks_dicts,
            "jobs": [],
            "deduplicated_jobs": deduplicated_jobs,
            "errors": [],
            "csv_path": None,
            "duration_ms": int((time.perf_counter() - started) * 1000),
        }

    # Step 3: Execute newly queued jobs concurrently via asyncio.gather.
    results = await asyncio.gather(
        *[
            _execute_job_with_retries(queue, job, headed=headed, chaos=chaos)
            for job in new_jobs
        ]
    )

    executed_jobs: list[dict[str, Any]] = []
    errors: list[str] = []
    for final_job, err in results:
        executed_jobs.append(final_job)
        if err:
            errors.append(err)

    # Step 4: Always export timestamped CSV audit log after executions.
    csv_path = str(queue.export_csv())
    overall_status = _resolve_overall_status(executed_jobs, deduplicated_jobs)

    return {
        "command_text": raw_command,
        "status": overall_status,
        "parser_mode": parsed.parser_mode,
        "tasks": tasks_dicts,
        "jobs": executed_jobs,
        "deduplicated_jobs": deduplicated_jobs,
        "errors": errors,
        "csv_path": csv_path,
        "duration_ms": int((time.perf_counter() - started) * 1000),
    }


async def retry_failed_jobs(
    headed: bool = False, chaos: bool = False
) -> dict[str, Any]:
    """Re-run all SYSTEM_ERROR jobs currently stored in the SQLite queue."""
    started = time.perf_counter()
    queue = QueueManager()
    failed_jobs = queue.get_failed_jobs(include_business_errors=False)

    if not failed_jobs:
        return {
            "command_text": "RETRY_FAILED_JOBS",
            "status": "SUCCESS",
            "parser_mode": "queue_retry",
            "tasks": [],
            "jobs": [],
            "deduplicated_jobs": [],
            "errors": [],
            "csv_path": None,
            "duration_ms": int((time.perf_counter() - started) * 1000),
        }

    results = await asyncio.gather(
        *[
            _execute_job_with_retries(queue, job, headed=headed, chaos=chaos)
            for job in failed_jobs
        ]
    )

    executed_jobs: list[dict[str, Any]] = []
    errors: list[str] = []
    for final_job, err in results:
        executed_jobs.append(final_job)
        if err:
            errors.append(err)

    csv_path = str(queue.export_csv())
    overall_status = _resolve_overall_status(executed_jobs, [])

    return {
        "command_text": "RETRY_FAILED_JOBS",
        "status": overall_status,
        "parser_mode": "queue_retry",
        "tasks": [],
        "jobs": executed_jobs,
        "deduplicated_jobs": [],
        "errors": errors,
        "csv_path": csv_path,
        "duration_ms": int((time.perf_counter() - started) * 1000),
    }


__all__ = [
    "RETRY_BACKOFF_SECONDS",
    "process_manager_command",
    "retry_failed_jobs",
]
