"""Single-command local demo launcher for all 3 FastAPI services.

Starts:
  - mock_portals.aggregator_portal:app on port 8001
  - mock_portals.storefront_admin:app  on port 8002
  - server:app                         on port 8000

Polls /health on each service, prints clickable local URLs, and shuts down
all child processes cleanly on Ctrl+C / SIGTERM (Windows-safe).
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Optional

from rpa_engine import AGGREGATOR_PORT, CONTROL_ROOM_PORT, STOREFRONT_PORT


@dataclass(frozen=True)
class ServiceSpec:
    name: str
    app_target: str
    port: int
    note: str


SERVICES: tuple[ServiceSpec, ...] = (
    ServiceSpec(
        name="Mock Aggregator",
        app_target="mock_portals.aggregator_portal:app",
        port=AGGREGATOR_PORT,
        note="Portal A (login: admin / admin123)",
    ),
    ServiceSpec(
        name="Legacy Storefront",
        app_target="mock_portals.storefront_admin:app",
        port=STOREFRONT_PORT,
        note="Portal B (classic HTML table)",
    ),
    ServiceSpec(
        name="RPA Control Room",
        app_target="server:app",
        port=CONTROL_ROOM_PORT,
        note="1-Click Dashboard & APIs",
    ),
)

HOST = "127.0.0.1"
HEALTH_TIMEOUT_SECONDS = 25.0


def _check_health(port: int, timeout: float = 1.0) -> bool:
    url = f"http://{HOST}:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, OSError, TimeoutError):
        return False


def _spawn_service(spec: ServiceSpec) -> subprocess.Popen[bytes]:
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        spec.app_target,
        "--host",
        HOST,
        "--port",
        str(spec.port),
        "--log-level",
        "warning",
    ]
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"

    return subprocess.Popen(
        cmd,
        env=env,
        creationflags=creationflags,
    )


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            proc.terminate()
        else:
            proc.send_signal(signal.SIGTERM)
    except OSError:
        pass


def _shutdown_all(running: list[tuple[ServiceSpec, subprocess.Popen[bytes]]]) -> None:
    if not running:
        return
    print("\nShutting down all services cleanly...")
    for _, proc in running:
        _terminate_process(proc)

    deadline = time.monotonic() + 5.0
    for spec, proc in running:
        remaining = max(0.2, deadline - time.monotonic())
        if proc.poll() is None:
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except OSError:
                    pass
        print(f"  [stopped] {spec.name} (:{spec.port})")


def _print_banner(ready_map: dict[int, bool]) -> None:
    line = "=" * 78
    print("\n" + line)
    print("  Hybrid Multi-Portal Menu & Out-of-Stock Sync RPA - Local Demo Stack")
    print(line)
    print(f"  {'SERVICE':<20} {'STATUS':<9} {'URL':<30} {'NOTES'}")
    print("  " + "-" * 74)
    for spec in SERVICES:
        status = "READY" if ready_map.get(spec.port) else "STARTING"
        url = f"http://{HOST}:{spec.port}"
        print(f"  {spec.name:<20} {status:<9} {url:<30} {spec.note}")
    print("  " + "-" * 74)
    print(f"  Chaos Mode URL : http://{HOST}:{AGGREGATOR_PORT}?chaos=true")
    print(f"  Audit CSV URL  : http://{HOST}:{CONTROL_ROOM_PORT}/api/audit/csv")
    print(f"  Press Ctrl+C to stop all 3 services.")
    print(line + "\n")


def main() -> int:
    running: list[tuple[ServiceSpec, subprocess.Popen[bytes]]] = []
    stop_requested = False

    def _handle_signal(signum: int, _frame: Optional[object]) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _handle_signal)

    try:
        print("Launching 3 FastAPI services...")
        for spec in SERVICES:
            proc = _spawn_service(spec)
            running.append((spec, proc))
            print(f"  [spawned] {spec.name} -> {spec.app_target} (pid={proc.pid}, port={spec.port})")

        ready_map: dict[int, bool] = {s.port: False for s in SERVICES}
        deadline = time.monotonic() + HEALTH_TIMEOUT_SECONDS
        while time.monotonic() < deadline and not stop_requested:
            for spec, proc in running:
                if proc.poll() is not None:
                    print(
                        f"  [error] {spec.name} exited early with code {proc.returncode}"
                    )
                    return 1
                if not ready_map[spec.port] and _check_health(spec.port):
                    ready_map[spec.port] = True
            if all(ready_map.values()):
                break
            time.sleep(0.35)

        _print_banner(ready_map)

        if not all(ready_map.values()):
            missing = [s.name for s in SERVICES if not ready_map[s.port]]
            print(f"Warning: Health check timed out for: {', '.join(missing)}")

        while not stop_requested:
            for spec, proc in running:
                code = proc.poll()
                if code is not None:
                    print(f"Service '{spec.name}' exited unexpectedly (code={code}).")
                    stop_requested = True
                    break
            time.sleep(0.5)

        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        _shutdown_all(running)


if __name__ == "__main__":
    raise SystemExit(main())
