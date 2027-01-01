#!/usr/bin/env python3
"""Visual-only preview of RTL8126 Doctor's interactive terminal UI.

This development helper never discovers hardware, runs diagnostics, plans or
executes repairs, benchmarks, or touches network configuration.  It drives the
real terminal renderer/controller with a fixed fixture report and a fixed
progress schedule so the Space Invaders animation, paused menus and explicit
exit sequence can be inspected safely.
"""

from __future__ import annotations

import json
from pathlib import Path
import signal
import sys
import time

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from rtl8126_doctor import __version__  # noqa: E402
from rtl8126_doctor.collect import (  # noqa: E402
    SCAN_STAGE_WEIGHTS,
    SCAN_WORK_TOTAL,
    ProgressEvent,
    verify_diagnostic_report,
)
from rtl8126_doctor.terminal_ui import (  # noqa: E402
    CursesTerminal,
    InteractiveApp,
    is_interactive_terminal,
    normalize_key_code,
    terminal_supports_unicode,
)

# Deterministic fixture-only findings and complete report skeleton.  No real
# hardware or diagnostic data is collected by this preview.
PREVIEW_REPORT = {
    "schema_version": "1.0",
    "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "diagnose"},
    "generated_at": "2026-12-30T00:00:00Z",
    "privacy": {"redacted": True, "include_sensitive": False, "credentials_collected": False},
    "detection": {
        "status": "AVAILABLE",
        "reason": None,
        "source": "preview fixture",
        "rtl8126_adapter_count": 0,
        "interface_count": 0,
    },
    "system": {},
    "adapters": [],
    "interfaces": [],
    "network": {
        "manager": {"available": False, "version": None, "status": "UNAVAILABLE"},
        "devices": {"status": "UNAVAILABLE", "reason": "preview fixture", "devices": []},
        "default_routes": {"status": "UNAVAILABLE", "reason": "preview fixture", "default_routes": []},
        "coexistence": {},
    },
    "tcp": {"status": "AVAILABLE", "reason": None},
    "kernel_log": {"status": "AVAILABLE", "reason": None, "events": {}},
    "findings": [
        {
            "severity": "warning",
            "title": "Example warning from preview data",
            "rule_id": "preview.warning",
            "category": "system",
            "status": "suspected",
            "confidence": "high",
            "evidence": ["deterministic preview evidence only"],
            "explanation": "This example finding comes from the deterministic preview fixture; no live diagnostic data is used.",
            "next_step": "No system action: this preview never changes configuration.",
        },
        {
            "severity": "info",
            "title": "Example information from preview data",
            "rule_id": "preview.info",
            "category": "system",
            "status": "confirmed",
            "confidence": "medium",
            "evidence": ["deterministic preview evidence only"],
            "explanation": "An example informational entry for the findings view.",
            "next_step": "No system action: this preview never changes configuration.",
        },
    ],
    "assessment": {
        "summary": {
            "rtl8126_adapters": 0,
            "interfaces": 0,
            "findings_total": 2,
            "severity_counts": {"critical": 0, "warning": 1, "info": 1},
            "confirmed_count": 1,
            "suspected_count": 1,
        }
    },
    "measurements": {
        "throughput": {"status": "NOT_PERFORMED"},
        "latency": {"status": "NOT_PERFORMED"},
        "packet_loss": {"status": "NOT_PERFORMED"},
        "stability": {"status": "PARTIAL"},
        "cpu_interrupt_bottleneck": {"status": "NOT_PERFORMED"},
    },
}

# Fixed timeline in seconds after boot completes.  Weights match the real
# collector stages and sum to SCAN_WORK_TOTAL (1000), earning all 55 aliens.
PROGRESS_SCHEDULE = (
    (1.00, "system information", SCAN_STAGE_WEIGHTS["system"]),
    (1.55, "hardware discovery", SCAN_STAGE_WEIGHTS["hardware_discovery"]),
    (2.10, "interface check interface-1", SCAN_STAGE_WEIGHTS["interfaces"]),
    (2.65, "driver and module checks", SCAN_STAGE_WEIGHTS["drivers"]),
    (3.20, "TCP settings", SCAN_STAGE_WEIGHTS["tcp"]),
    (3.75, "kernel log", SCAN_STAGE_WEIGHTS["kernel_log"]),
    (4.30, "network and routing", SCAN_STAGE_WEIGHTS["network"]),
    (4.85, "diagnostic report", SCAN_STAGE_WEIGHTS["report"]),
)
DIAGNOSTIC_DONE_AT = 4.90


def preview_plan_loader() -> dict:
    """Never invoke the real repair planner from the preview."""
    return {
        "status": "ERROR",
        "error": "Preview only: repair planning and repair execution are disabled.",
    }


def preview_repair_runner(_candidate: dict) -> dict:
    """Defensive guard: the preview can never run a repair."""
    raise RuntimeError("Preview only: repair execution is disabled.")


def main() -> int:
    if not is_interactive_terminal():
        sys.stderr.write(
            "The visual preview requires a real interactive terminal "
            "(TTY with TERM not set to dumb).\n"
        )
        return 2

    terminal = CursesTerminal()
    try:
        terminal.open()
    except Exception as exc:
        sys.stderr.write(f"Could not open the interactive terminal: {exc}\n")
        return 2

    stop_signal = {"number": None}
    old_handlers = {}

    def handle_stop_signal(signum, _frame):
        stop_signal["number"] = signum

    app = None
    try:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            try:
                old_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, handle_stop_signal)
            except (ValueError, OSError):
                pass
        width, height = terminal.size()
        app = InteractiveApp(
            width=width,
            height=height,
            unicode=terminal_supports_unicode(),
            plan_loader=preview_plan_loader,
            repair_runner=preview_repair_runner,
        )
        last_tick = time.monotonic()
        progress_started = None
        next_event = 0
        diagnostic_sent = False
        while app.mode != "finished":
            if stop_signal["number"] is not None:
                app.interrupt(128 + int(stop_signal["number"]))
                break
            now = time.monotonic()
            dt = max(0.0, min(0.12, now - last_tick))
            last_tick = now
            if progress_started is None and app.mode == "loading":
                progress_started = now
            if progress_started is not None:
                elapsed = now - progress_started
                while (
                    next_event < len(PROGRESS_SCHEDULE)
                    and elapsed >= PROGRESS_SCHEDULE[next_event][0]
                ):
                    _at, label, weight = PROGRESS_SCHEDULE[next_event]
                    app.record_progress(
                        ProgressEvent(
                            label,
                            phase="scan",
                            earned=weight,
                            total=SCAN_WORK_TOTAL,
                        )
                    )
                    next_event += 1
                if (
                    not diagnostic_sent
                    and next_event >= len(PROGRESS_SCHEDULE)
                    and elapsed >= DIAGNOSTIC_DONE_AT
                ):
                    report_copy = json.loads(json.dumps(PREVIEW_REPORT))
                    app.diagnostic_finished(report_copy)
                    verification = verify_diagnostic_report(
                        report_copy,
                        progress_callback=lambda event: app.record_progress(event),
                    )
                    app.verification_finished(verification)
                    diagnostic_sent = True
            width, height = terminal.size()
            app.tick(dt, width, height)
            if app.mode in ("plan_pending", "repair_pending"):
                terminal.draw(app.render())
                if app.mode == "plan_pending":
                    app.execute_pending_plan()
                else:
                    app.execute_pending_repair()
                last_tick = time.monotonic()
                continue
            terminal.draw(app.render())
            if app.mode == "finished":
                break
            code = terminal.key()
            if code == -1:
                continue
            try:
                import curses
                if code == curses.KEY_RESIZE:
                    continue
            except Exception:
                pass
            key = normalize_key_code(code)
            if key is not None:
                app.handle_key(key)
        return app.exit_code
    except KeyboardInterrupt:
        if app is not None:
            app.interrupt(130)
        return 130
    except Exception as exc:
        sys.stderr.write(f"Preview error: {exc}\n")
        return 1
    finally:
        for sig, handler in old_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        terminal.close()


if __name__ == "__main__":
    raise SystemExit(main())
