"""CLI entrypoint for the Hybrid Multi-Portal Menu & Out-of-Stock Sync Orchestrator."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from rpa_engine.orchestrator import process_manager_command, retry_failed_jobs
from rpa_engine.queue_manager import QueueManager

console = Console()


def _status_style(status: str) -> str:
    s = status.upper()
    if s == "SUCCESS":
        return "bold green"
    if s == "DUPLICATE":
        return "bold cyan"
    if s in ("VALIDATION_ERROR", "BUSINESS_ERROR"):
        return "bold yellow"
    if s == "PARTIAL":
        return "bold magenta"
    return "bold red"


def _render_result(result: dict[str, Any]) -> None:
    status = str(result.get("status", "UNKNOWN"))
    style = _status_style(status)
    console.print(
        Panel.fit(
            f"[bold]Status:[/bold] [{style}]{status}[/{style}]   "
            f"[bold]Parser:[/bold] {result.get('parser_mode')}   "
            f"[bold]Duration:[/bold] {result.get('duration_ms', 0)} ms\n"
            f"[bold]Command:[/bold] {result.get('command_text')}",
            title="Hybrid Menu RPA Orchestrator",
            border_style="cyan",
        )
    )

    jobs = result.get("jobs") or []
    dedup = result.get("deduplicated_jobs") or []
    display_rows = jobs if jobs else dedup

    if display_rows:
        table = Table(
            title="Executed Jobs" if jobs else "Deduplicated Jobs (5-min Window)",
            show_header=True,
            header_style="bold white on blue",
        )
        table.add_column("Job ID", style="dim")
        table.add_column("Platform")
        table.add_column("Item")
        table.add_column("Action")
        table.add_column("Status")
        table.add_column("Attempts", justify="right")
        table.add_column("Error Type")
        table.add_column("Ack ID")
        table.add_column("Screenshot")

        for row in display_rows:
            st = str(row.get("status") or "")
            st_fmt = f"[{_status_style(st)}]{st}[/{_status_style(st)}]"
            table.add_row(
                str(row.get("job_id") or ""),
                str(row.get("platform_name") or ""),
                str(row.get("item_name") or ""),
                str(row.get("action") or ""),
                st_fmt,
                str(row.get("attempts") or 0),
                str(row.get("error_type") or "-"),
                str(row.get("external_ack_id") or "-"),
                str(row.get("screenshot_path") or "-"),
            )
        console.print(table)

    errors = result.get("errors") or []
    if errors:
        console.print("[bold red]Errors:[/bold red]")
        for err in errors:
            console.print(f"  - {err}")

    if result.get("csv_path"):
        console.print(f"[bold green]Audit CSV Exported:[/bold green] {result['csv_path']}")


def _exit_code_for_status(status: str) -> int:
    s = status.upper()
    if s in ("SUCCESS", "DUPLICATE"):
        return 0
    if s in ("VALIDATION_ERROR", "BUSINESS_ERROR"):
        return 2
    return 1


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Trigger Hybrid Multi-Portal Menu & Out-of-Stock Sync RPA Bot"
    )
    parser.add_argument(
        "command",
        nargs="?",
        help='Natural-language English/Hinglish command (e.g. "Paneer Tikka 340 kar do aur Dal Makhani band karo")',
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Launch Chromium visibly for live Playwright demo",
    )
    parser.add_argument(
        "--chaos",
        action="store_true",
        help="Enable Chaos Mode (?chaos=true) on mock portals",
    )
    parser.add_argument(
        "--export-csv",
        action="store_true",
        help="Force-export full SQLite audit log to CSV",
    )
    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help="Re-run all SYSTEM_ERROR jobs from SQLite queue",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print raw JSON result to stdout instead of Rich table",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if not args.command and not args.retry_failed and not args.export_csv:
        parser.error("Provide a command string, or use --retry-failed / --export-csv")

    if args.retry_failed:
        result = asyncio.run(retry_failed_jobs(headed=args.headed, chaos=args.chaos))
    elif args.command:
        result = asyncio.run(
            process_manager_command(args.command, headed=args.headed, chaos=args.chaos)
        )
    else:
        queue = QueueManager()
        csv_path = str(queue.export_csv())
        result = {
            "command_text": "EXPORT_CSV",
            "status": "SUCCESS",
            "parser_mode": "export_only",
            "tasks": [],
            "jobs": [],
            "deduplicated_jobs": [],
            "errors": [],
            "csv_path": csv_path,
            "duration_ms": 0,
        }

    if args.export_csv and not result.get("csv_path"):
        result["csv_path"] = str(QueueManager().export_csv())

    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        _render_result(result)

    return _exit_code_for_status(str(result.get("status", "SYSTEM_ERROR")))


if __name__ == "__main__":
    sys.exit(main())
