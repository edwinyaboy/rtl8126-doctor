"""CLI helpers for ``rtl8126-doctor benchmark``."""

from __future__ import annotations

import argparse
import datetime as _dt
import json
from pathlib import Path
import sys

from . import (
    __version__,
)
from .benchmark_engine import (
    BENCHMARK_REPORT_TYPE,
    BENCHMARK_SCHEMA_VERSION,
    BenchmarkConfig,
    BenchmarkError,
    EXIT_BENCHMARK_FAILED,
    EXIT_CANCELLED,
    EXIT_OK,
    EXIT_UNAVAILABLE,
    EXIT_USAGE,
    run_benchmark,
)
from .benchmark_history import (
    HistoryError,
    compare_benchmark_records,
    load_history_records,
    load_report_file,
    save_history_record,
)
from .benchmark_report import render_benchmark_human
from .detect import DoctorRoot
from .human_style import color_enabled
from .privacy import Redactor


def add_benchmark_parser(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "benchmark",
        help="run a controlled LAN/WAN benchmark or compare recorded results",
        description=(
            "Run an explicitly requested LAN or WAN speed test, or compare saved "
            "results. Diagnose never generates traffic. LAN uses an iperf3 client "
            "and a server you name; WAN uses the separately installed Ookla "
            "Speedtest CLI. No system configuration is changed."
        ),
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--lan", action="store_true", help="run an explicit iperf3 LAN test against --server")
    mode.add_argument("--wan", action="store_true", help="run the native Ookla Speedtest CLI for WAN throughput")
    mode.add_argument("--compare", action="store_true", help="compare two compatible recorded benchmark results without network traffic")

    parser.add_argument("--format", choices=("human", "json"), default="human", help="output format (default: human)")
    parser.add_argument("--json", action="store_true", help="shortcut for --format json")
    parser.add_argument("--include-sensitive", action="store_true", help="opt in to unredacted identifiers in the report")
    parser.add_argument("--history-dir", help="opt-in local directory for saving/loading benchmark history records")
    parser.add_argument("--interface", help="RTL8126 interface name (required when multiple RTL8126 interfaces exist)")

    parser.add_argument("--server", help="iperf3 server endpoint (required for --lan; never inferred from the gateway)")
    parser.add_argument("--port", type=int, help="iperf3 port (default 5201)")
    parser.add_argument("--reverse", action="store_true", help="iperf3 reverse/download direction (server sends to client)")
    parser.add_argument("--streams", type=int, help="iperf3 parallel streams (default 1)")
    parser.add_argument("--duration", type=float, help="iperf3 measured duration in seconds per run (default 5)")
    parser.add_argument("--warmup", type=float, help="iperf3 omitted warm-up seconds per run (default 1)")
    parser.add_argument("--runs", type=int, help="measured runs (LAN default 3; WAN default 1)")
    parser.add_argument("--udp", action="store_true", help="optional iperf3 UDP diagnostic mode (not default throughput test)")
    parser.add_argument("--udp-bandwidth", help="iperf3 UDP target bandwidth (default 100M when --udp)")
    parser.add_argument("--bind-address", help="optional iperf3 client bind address (-B)")
    parser.add_argument("--server-id", help="optional explicit native Ookla server ID for --wan")
    parser.add_argument("--baseline", help="baseline JSON benchmark report for --compare")
    parser.add_argument("--candidate", help="candidate JSON benchmark report for --compare")
    return parser


def _config_from_args(args) -> BenchmarkConfig:
    if args.lan:
        mode = "lan"
    elif args.wan:
        mode = "wan"
    else:
        mode = "compare"

    if mode == "compare":
        for label, value in (
            ("--server", args.server), ("--port", args.port), ("--streams", args.streams),
            ("--duration", args.duration), ("--warmup", args.warmup), ("--runs", args.runs),
            ("--udp-bandwidth", args.udp_bandwidth), ("--bind-address", args.bind_address),
            ("--server-id", args.server_id),
        ):
            if value is not None:
                raise BenchmarkError(f"{label} is not valid with --compare")
        if args.reverse or args.udp or args.interface:
            raise BenchmarkError("--reverse/--udp/--interface are not valid with --compare")
        if bool(args.baseline) != bool(args.candidate):
            raise BenchmarkError("--compare requires both --baseline and --candidate together, or --history-dir")
        if not args.baseline and not args.candidate and not args.history_dir:
            raise BenchmarkError("--compare requires --baseline/--candidate or --history-dir")
        return BenchmarkConfig(
            mode="compare",
            include_sensitive=args.include_sensitive,
            output_format="json" if args.json else args.format,
            history_dir=args.history_dir,
            baseline=args.baseline,
            candidate=args.candidate,
        )

    if args.baseline or args.candidate:
        raise BenchmarkError("--baseline/--candidate are only valid with --compare")
    if mode == "lan":
        if args.server_id is not None:
            raise BenchmarkError("--server-id is only valid with --wan; use --server for --lan")
        server = (args.server or "").strip()
        if not server:
            raise BenchmarkError("--lan requires an explicit --server endpoint (default gateway is never assumed)")
        if any(ch.isspace() for ch in server):
            raise BenchmarkError("--server must not contain whitespace")
        port = 5201 if args.port is None else args.port
        if not (1 <= port <= 65535):
            raise BenchmarkError("--port must be between 1 and 65535")
        streams = 1 if args.streams is None else args.streams
        if streams < 1 or streams > 1024:
            raise BenchmarkError("--streams must be between 1 and 1024")
        duration = 5.0 if args.duration is None else args.duration
        if not (duration > 0) or duration > 86400:
            raise BenchmarkError("--duration must be > 0 and <= 86400 seconds")
        warmup = 1.0 if args.warmup is None else args.warmup
        if warmup < 0 or warmup >= duration:
            raise BenchmarkError("--warmup must be >= 0 and smaller than --duration")
        runs = 3 if args.runs is None else args.runs
        if runs < 1 or runs > 100:
            raise BenchmarkError("--runs must be between 1 and 100 for LAN")
        udp_bandwidth = args.udp_bandwidth
        if args.udp and not udp_bandwidth:
            udp_bandwidth = "100M"
        if not args.udp and udp_bandwidth is not None:
            raise BenchmarkError("--udp-bandwidth requires --udp")
        return BenchmarkConfig(
            mode="lan", include_sensitive=args.include_sensitive,
            output_format="json" if args.json else args.format,
            history_dir=args.history_dir, interface=args.interface,
            server=server, port=port, reverse=args.reverse, streams=streams,
            duration=duration, warmup=warmup, runs=runs, udp=args.udp,
            udp_bandwidth=udp_bandwidth, bind_address=args.bind_address,
        )

    # WAN
    if args.server is not None:
        raise BenchmarkError("--server is only valid with --lan; use --server-id for --wan")
    if args.port is not None:
        raise BenchmarkError("--port is not valid with --wan")
    if args.reverse or args.streams is not None or args.duration is not None or args.warmup is not None:
        raise BenchmarkError("--reverse/--streams/--duration/--warmup are only valid with --lan")
    if args.udp or args.udp_bandwidth is not None:
        raise BenchmarkError("--udp/--udp-bandwidth are only valid with --lan")
    if args.bind_address is not None:
        raise BenchmarkError("--bind-address is only valid with --lan")
    runs = 1 if args.runs is None else args.runs
    if runs < 1 or runs > 10:
        raise BenchmarkError("--runs must be between 1 and 10 for WAN; each run consumes significant bandwidth")
    server_id = args.server_id.strip() if args.server_id else None
    if server_id is not None and not server_id:
        raise BenchmarkError("--server-id must not be empty")
    if server_id and any(ch.isspace() for ch in server_id):
        raise BenchmarkError("--server-id must not contain whitespace")
    return BenchmarkConfig(
        mode="wan", include_sensitive=args.include_sensitive,
        output_format="json" if args.json else args.format,
        history_dir=args.history_dir, interface=args.interface,
        runs=runs, server_id=server_id,
    )


def _output(report: dict, output_format: str) -> None:
    if output_format == "json":
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(render_benchmark_human(report, color=color_enabled(sys.stdout)))


def run_benchmark_cli(args) -> int:
    try:
        config = _config_from_args(args)
    except BenchmarkError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_USAGE
    output_format = "json" if args.json else args.format

    if config.mode == "compare":
        try:
            if config.baseline and config.candidate:
                baseline = load_report_file(config.baseline)
                candidate = load_report_file(config.candidate)
            else:
                records = load_history_records(config.history_dir or "")
                if len(records) < 2:
                    raise HistoryError("at least two recorded benchmark results are required for --compare --history-dir")
                baseline, candidate = records[-2], records[-1]
            comparison = compare_benchmark_records(baseline, candidate)
        except HistoryError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return EXIT_USAGE
        report = {
            "schema_version": BENCHMARK_SCHEMA_VERSION,
            "report_type": BENCHMARK_REPORT_TYPE,
            "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "benchmark"},
            "generated_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": "compare",
            "status": "COMPARISON",
            "privacy": {
                "redacted": not config.include_sensitive,
                "include_sensitive": config.include_sensitive,
                "credentials_collected": False,
            },
            "comparison": comparison,
            "limitations": [
                "Comparison is intentionally limited to compatible tests; incompatible endpoints, conditions, drivers, kernels, stream counts or durations are flagged, not treated as equivalent.",
                "An improvement is declared only when the median delta exceeds the larger baseline/candidate run-to-run range and each side has at least two measured samples.",
                "The benchmark command does not change system configuration.",
            ],
        }
        root = DoctorRoot()
        redactor = Redactor(root, include_sensitive=config.include_sensitive)
        for rec in (baseline, candidate):
            target = rec.get("target") if isinstance(rec, dict) else None
            if isinstance(target, dict):
                if target.get("interface"):
                    redactor.token("iface", str(target["interface"]))
                if target.get("bdf"):
                    redactor.token("pci", str(target["bdf"]))
        report = redactor.structure(report)
        _output(report, output_format)
        return EXIT_OK

    history_records = []
    history_error = None
    if config.history_dir:
        try:
            if Path(config.history_dir).is_dir():
                history_records = load_history_records(config.history_dir)
        except HistoryError as exc:
            history_error = str(exc)
            history_records = []
    if history_error:
        print(f"Note: saved benchmark history could not be read: {history_error}", file=sys.stderr)

    try:
        report = run_benchmark(
            config,
            notice_stream=sys.stderr,
            history_records=history_records if history_records else None,
        )
    except BenchmarkError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        report = {
            "schema_version": BENCHMARK_SCHEMA_VERSION,
            "report_type": BENCHMARK_REPORT_TYPE,
            "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "benchmark"},
            "mode": config.mode,
            "status": "CANCELLED",
            "error": "benchmark cancelled by user",
            "privacy": {"redacted": not config.include_sensitive, "include_sensitive": config.include_sensitive, "credentials_collected": False},
            "runs": [],
            "aggregate": {"status": "CANCELLED"},
            "hypotheses": [],
        }
        _output(report, output_format)
        return EXIT_CANCELLED

    if config.history_dir and report.get("runs"):
        try:
            saved_path = save_history_record(config.history_dir, report)
            report["history"] = {
                "requested": True,
                "saved": True,
                "record_path": str(saved_path),
                "reason": None,
            }
        except OSError as exc:
            report["history"] = {
                "requested": True,
                "saved": False,
                "record_path": None,
                "reason": str(exc),
            }
    root = DoctorRoot()
    redactor = Redactor(root, include_sensitive=config.include_sensitive)
    report = redactor.structure(report)
    _output(report, output_format)
    status = report.get("status")
    if status == "CANCELLED":
        return EXIT_CANCELLED
    if status == "UNAVAILABLE":
        return EXIT_UNAVAILABLE
    if status in ("FAILED", "INCOMPLETE"):
        return EXIT_BENCHMARK_FAILED
    return EXIT_OK
