"""Command-line entry point for rtl8126-doctor."""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .benchmark_cli import add_benchmark_parser, run_benchmark_cli
from .collect import collect_diagnostic_report
from .detect import DoctorRoot
from .privacy import Redactor
from .repair_cli import add_repair_parser, run_repair_cli
from .report import render_human
from .human_style import color_enabled


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rtl8126-doctor",
        description=(
            "Inspect RTL8126 hardware, run controlled speed tests, and try approved "
            "repairs. Diagnose is read-only; benchmarks run only when requested; "
            "repairs require explicit commands, administrator rights for live "
            "changes, and never persist automatically."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)
    diagnose = subparsers.add_parser(
        "diagnose",
        help="collect a read-only diagnostic report",
        description=(
            "Inspect the RTL8126 adapter, driver, link, network configuration, "
            "queueing rules and system logs. This command only reads information: "
            "it does not change settings, run benchmarks or generate network traffic."
        ),
    )
    diagnose.add_argument(
        "--format",
        choices=("human", "json"),
        default="human",
        help="output format (default: human)",
    )
    diagnose.add_argument(
        "--json",
        action="store_true",
        help="shortcut for --format json",
    )
    diagnose.add_argument(
        "--include-sensitive",
        action="store_true",
        help=(
            "opt in to unredacted host/network identifiers such as interface and "
            "PCI address names, MAC/IP addresses, connection names, hostname and "
            "paths. Credentials are never collected."
        ),
    )
    interactive = subparsers.add_parser(
        "interactive",
        help="run the interactive Space Invaders diagnostic terminal",
        description=(
            "Run the read-only diagnostic with a Space Invaders loading screen and "
            "simple paused menus. Non-interactive or unsupported terminals fall back "
            "to the normal text report. Repair choices show a separate plan and "
            "confirmation; high-risk changes need explicit approval and critical "
            "boot changes are always refused."
        ),
    )
    interactive.add_argument(
        "--include-sensitive",
        action="store_true",
        help=(
            "opt in to unredacted host/network identifiers in the report and session. "
            "Credentials are never collected."
        ),
    )
    add_benchmark_parser(subparsers)
    add_repair_parser(subparsers)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "diagnose":
        root = DoctorRoot()
        redactor = Redactor(root, include_sensitive=args.include_sensitive)
        report = collect_diagnostic_report(
            root, redactor, args.include_sensitive, run_verification=False
        )
        output_format = "json" if args.json else args.format
        if output_format == "json":
            sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        else:
            rendered = render_human(report, color=color_enabled(sys.stdout))
            if not args.include_sensitive:
                rendered = redactor.text(rendered)
            sys.stdout.write(rendered)
        return 0
    if args.command == "interactive":
        from .terminal_ui import run_interactive_cli
        return run_interactive_cli(args)
    if args.command == "benchmark":
        return run_benchmark_cli(args)
    if args.command == "repair":
        return run_repair_cli(args)
    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
