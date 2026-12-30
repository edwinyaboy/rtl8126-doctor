"""Controlled, explicitly invoked LAN/WAN benchmark engine for rtl8126-doctor.

The benchmark engine runs only the explicitly requested iperf3 client or
native Ookla Speedtest CLI command. It never starts a listener, installs tools,
modifies network configuration, uploads telemetry or runs during diagnose.
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import time

from . import (
    STATUS_AVAILABLE,
    STATUS_PARTIAL,
    STATUS_UNAVAILABLE,
    __version__,
)
from .collect import Collector
from .detect import CommonBridge, DoctorRoot, run_command
from .interpret import interpret
from .privacy import Redactor
from .telemetry import (
    COMPETING_ACTIVITY_THRESHOLD_BYTES,
    TelemetryCollector,
    compute_telemetry_delta,
)

BENCHMARK_REPORT_TYPE = "rtl8126-doctor-benchmark-report"
BENCHMARK_SCHEMA_VERSION = "1.0"

CPU_BUSY_HIGH_PERCENT = 85.0
CPU_CORE_BUSY_HIGH_PERCENT = 95.0
RETRANSMISSION_HIGH_RATIO = 0.01

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_BENCHMARK_FAILED = 2
EXIT_UNAVAILABLE = 3
EXIT_CANCELLED = 130


class BenchmarkError(Exception):
    """Configuration or target-selection error (no traffic started)."""


@dataclass
class BenchmarkConfig:
    mode: str  # lan | wan | compare
    include_sensitive: bool = False
    output_format: str = "human"
    history_dir: str | None = None
    interface: str | None = None

    # LAN / iperf3
    server: str | None = None
    port: int | None = None
    reverse: bool = False
    streams: int | None = None
    duration: float | None = None
    warmup: float | None = None
    runs: int | None = None
    udp: bool = False
    udp_bandwidth: str | None = None
    bind_address: str | None = None

    # WAN / Ookla
    server_id: str | None = None

    # Compare
    baseline: str | None = None
    candidate: str | None = None


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hash_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _sanitize_raw(value, redactor: Redactor):
    sensitive_keys = {
        "host", "hostname", "host_name", "ip", "ip_address", "remote_host", "local_host",
        "server", "server_name", "server_id", "server_host", "name", "location",
        "country", "isp", "url", "result", "interface", "externalip", "internalip",
        "external_ip", "internal_ip", "mac", "id", "cookie", "system_info",
    }
    if isinstance(value, dict):
        sanitized = {}
        for key, item in value.items():
            if key.lower() in sensitive_keys and isinstance(item, (str, int, float)) and not isinstance(item, bool):
                sanitized[key] = redactor.token("raw-sensitive", str(item))
            else:
                sanitized[key] = _sanitize_raw(item, redactor)
        return sanitized
    if isinstance(value, list):
        return [_sanitize_raw(item, redactor) for item in value]
    if isinstance(value, str):
        return redactor.text(value)
    return value


def _number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _speed_mbps_from_bits(bits):
    number = _number(bits)
    return round(number / 1_000_000.0, 6) if number is not None else None


def _speed_mbps_from_bytes(bandwidth_bytes_per_sec):
    number = _number(bandwidth_bytes_per_sec)
    if number is None or number <= 0:
        return None
    return round(number * 8.0 / 1_000_000.0, 6)


def _parse_float_line(text: str | None) -> str | None:
    if text is None:
        return None
    value = text.strip().splitlines()
    return value[0].strip() if value and value[0].strip() else None


def resolve_target(root: DoctorRoot, redactor: Redactor, requested_iface: str | None) -> dict:
    bridge = CommonBridge(root)
    discovery = bridge.discover()
    if discovery.status != STATUS_AVAILABLE:
        raise BenchmarkError(f"RTL8126 detection unavailable: {discovery.reason or 'unknown reason'}")
    adapter_map = {item["bdf"]: item for item in discovery.adapters}
    rtl_interfaces: dict[str, str] = {}
    for adapter in discovery.adapters:
        for iface in adapter.get("interfaces", []):
            rtl_interfaces[iface["name"]] = adapter["bdf"]
    if requested_iface:
        if requested_iface not in rtl_interfaces:
            raise BenchmarkError(
                "--interface does not identify an RTL8126 interface discovered through sysfs/common.sh"
            )
        raw_iface = requested_iface
        raw_bdf = rtl_interfaces[requested_iface]
    else:
        names = sorted(rtl_interfaces)
        if not names:
            raise BenchmarkError("no RTL8126 network interface found for benchmarking")
        if len(names) > 1:
            raise BenchmarkError(
                "multiple RTL8126 interfaces found; specify --interface explicitly"
            )
        raw_iface = names[0]
        raw_bdf = rtl_interfaces[raw_iface]

    dev_prefix = root.path("sys", "bus", "pci", "devices", raw_bdf)
    def pci(name: str) -> str:
        raw = root.read_text("sys", "bus", "pci", "devices", raw_bdf, name)
        return raw.strip().lower() if raw else "UNKNOWN"

    vendor = pci("vendor")
    device = pci("device")
    subsystem = f"{pci('subsystem_vendor')}:{pci('subsystem_device')}"
    revision = pci("revision")
    adapter = adapter_map.get(raw_bdf, {})
    driver = adapter.get("driver") or "none"
    kernel_res = run_command(["uname", "-r"], timeout=3.0)
    if kernel_res.ok and kernel_res.stdout.strip():
        kernel_release = kernel_res.stdout.strip()
    else:
        kernel_release = _parse_float_line(root.read_text("proc", "sys", "kernel", "osrelease")) or "UNKNOWN"
    if not dev_prefix.is_dir():
        raise BenchmarkError("selected RTL8126 PCI sysfs path is unavailable")

    interface_token = redactor.token("iface", raw_iface)
    bdf_token = redactor.token("pci", raw_bdf)
    return {
        "raw_interface": raw_iface,
        "raw_bdf": raw_bdf,
        "target": {
            "interface": interface_token,
            "bdf": bdf_token,
            "vendor_id": vendor,
            "device_id": device,
            "subsystem_id": subsystem,
            "revision": revision,
            "driver": driver,
            "kernel_release": kernel_release,
        },
        "hardware_key": {
            "vendor_id": vendor,
            "device_id": device,
            "subsystem_id": subsystem,
            "revision": revision,
        },
        "interface_fingerprint": _hash_text(f"{raw_bdf}|{raw_iface}"),
        "driver": driver,
        "kernel_release": kernel_release,
    }


def detect_iperf3() -> dict:
    res = run_command(["iperf3", "--version"], timeout=4.0)
    if not res.available:
        return {"name": "iperf3", "status": STATUS_UNAVAILABLE, "version": None, "reason": res.reason}
    text = (res.stdout + "\n" + res.stderr).strip()
    if not res.ok:
        return {"name": "iperf3", "status": STATUS_UNAVAILABLE, "version": None, "reason": res.reason or "iperf3 --version failed"}
    first = text.splitlines()[0].strip() if text else ""
    match = re.search(r"iperf\s+([0-9][^\s]*)", first, re.I)
    version = match.group(1) if match else (first or "UNKNOWN")
    return {"name": "iperf3", "status": STATUS_AVAILABLE, "version": version, "reason": None}


def detect_speedtest() -> dict:
    res = run_command(["speedtest", "--version"], timeout=6.0)
    if not res.available:
        return {"name": "speedtest", "status": STATUS_UNAVAILABLE, "version": None, "reason": res.reason}
    text = (res.stdout + "\n" + res.stderr).strip()
    if not res.ok:
        return {"name": "speedtest", "status": STATUS_UNAVAILABLE, "version": None, "reason": res.reason or "speedtest --version failed"}
    if "speedtest by ookla" not in text.lower():
        first = text.splitlines()[0].strip() if text else "no version output"
        return {
            "name": "speedtest",
            "status": STATUS_UNAVAILABLE,
            "version": None,
            "reason": f"native Ookla Speedtest CLI not detected: {first}",
        }
    match = re.search(r"speedtest by ookla\s+([0-9][^\s]*)", text, re.I)
    version = match.group(1) if match else (text.splitlines()[0].strip() if text else "UNKNOWN")
    return {"name": "speedtest", "status": STATUS_AVAILABLE, "version": version, "reason": None}


def _build_lan_plan(config: BenchmarkConfig, redactor: Redactor, target: dict) -> dict:
    server = config.server or ""
    duration = float(config.duration if config.duration is not None else 5.0)
    warmup = float(config.warmup if config.warmup is not None else 1.0)
    streams = int(config.streams if config.streams is not None else 1)
    runs = int(config.runs if config.runs is not None else 3)
    port = int(config.port if config.port is not None else 5201)
    direction = "download" if config.reverse else "upload"
    protocol = "udp" if config.udp else "tcp"
    endpoint_token = redactor.token("endpoint", server)
    endpoint_fp = _hash_text(f"iperf3|{server}|{port}|{protocol}")
    estimated = round((duration + warmup) * runs, 3)
    return {
        "tool": "iperf3",
        "protocol": protocol,
        "role": "client",
        "listener_started": False,
        "direction": direction,
        "endpoint": endpoint_token,
        "endpoint_fingerprint": endpoint_fp,
        "server": server,
        "port": port,
        "streams": streams,
        "stream_mode": "single" if streams == 1 else "multi",
        "duration_seconds": duration,
        "warmup_seconds": warmup,
        "runs_requested": runs,
        "estimated_max_traffic_duration_seconds": estimated,
        "bind_address": redactor.token("bind", config.bind_address) if config.bind_address else None,
        "udp_bandwidth": config.udp_bandwidth if config.udp else None,
    }


def _build_wan_plan(config: BenchmarkConfig, redactor: Redactor) -> dict:
    runs = int(config.runs if config.runs is not None else 1)
    server_token = redactor.token("server", config.server_id) if config.server_id else "auto"
    return {
        "tool": "ookla-speedtest",
        "protocol": "http",
        "direction": "download+upload",
        "server_id": server_token,
        "server_selection": "explicit" if config.server_id else "automatic",
        "server_id_fingerprint": _hash_text(f"speedtest|{config.server_id}") if config.server_id else "auto",
        "runs_requested": runs,
        "estimated_duration_per_run_seconds": "provider-controlled (typically roughly 10-20 seconds; not fixed by this tool)",
        "network_impact": "WAN speed test can consume significant downstream/upstream bandwidth and provider data allowance for each run.",
    }


def _run_process(args: list[str], timeout: float, cancel_event=None) -> dict:
    executable = shutil.which(args[0])
    if executable is None:
        return {
            "available": False, "returncode": None, "stdout": "", "stderr": "",
            "cancelled": False, "timed_out": False,
            "duration_seconds": 0.0, "error": f"{args[0]} command not found",
        }
    env = os.environ.copy()
    env.setdefault("LC_ALL", "C")
    env.setdefault("LANG", "C")
    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            [executable, *args[1:]],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            env=env,
            start_new_session=True,
        )
    except OSError as exc:
        return {
            "available": True, "returncode": None, "stdout": "", "stderr": "",
            "cancelled": False, "timed_out": False,
            "duration_seconds": 0.0, "error": str(exc),
        }

    def terminate_group():
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass

    stdout = stderr = ""
    cancelled = False
    timed_out = False
    while True:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            terminate_group()
            break
        try:
            stdout, stderr = proc.communicate(timeout=0.1)
            break
        except subprocess.TimeoutExpired:
            if time.monotonic() - start > timeout:
                timed_out = True
                terminate_group()
                break
            continue
        except KeyboardInterrupt:
            cancelled = True
            terminate_group()
            break
    if cancelled or timed_out:
        try:
            remainder_out, remainder_err = proc.communicate(timeout=1.0)
            stdout = stdout + remainder_out
            stderr = stderr + remainder_err
        except (subprocess.TimeoutExpired, ValueError):
            pass
    duration = max(0.0, time.monotonic() - start)
    return {
        "available": True,
        "returncode": proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "cancelled": cancelled,
        "timed_out": timed_out,
        "duration_seconds": round(duration, 3),
        "error": None if not cancelled and not timed_out else (
            "cancelled by user" if cancelled else "benchmark command timed out"
        ),
    }


def _parse_iperf3_run(outcome: dict, config: BenchmarkConfig, redactor: Redactor) -> tuple[dict, object]:
    base = {
        "tool": "iperf3",
        "protocol": "udp" if config.udp else "tcp",
        "direction": "download" if config.reverse else "upload",
        "streams": int(config.streams if config.streams is not None else 1),
        "configured_duration_seconds": float(config.duration if config.duration is not None else 5.0),
        "warmup_seconds": float(config.warmup if config.warmup is not None else 1.0),
        "throughput_mbps": None,
        "sent_mbps": None,
        "received_mbps": None,
        "retransmits": None,
        "jitter_ms": None,
        "lost_packets": None,
        "lost_percent": None,
        "status": "FAILED",
        "error": None,
    }
    if outcome.get("cancelled"):
        base.update({"status": "CANCELLED", "error": outcome.get("error") or "cancelled by user"})
        return base, None
    if outcome.get("timed_out"):
        base.update({"status": "TIMED_OUT", "error": outcome.get("error") or "benchmark command timed out"})
        return base, None
    stdout = outcome.get("stdout", "")
    try:
        parsed = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        base["error"] = (outcome.get("stderr") or "invalid iperf3 JSON output").strip()
        return base, {"raw_stdout": stdout[:20000]}
    if not isinstance(parsed, dict):
        base["error"] = "iperf3 JSON output is not an object"
        return base, _sanitize_raw(parsed, redactor)
    raw_result = _sanitize_raw(parsed, redactor)
    if outcome.get("returncode") != 0:
        error = parsed.get("error") or (outcome.get("stderr") or f"iperf3 exited {outcome.get('returncode')}")
        base.update({"status": "FAILED", "error": str(error).strip()})
        return base, raw_result
    if parsed.get("error"):
        base.update({"status": "FAILED", "error": str(parsed.get("error")).strip()})
        return base, raw_result
    end = parsed.get("end") if isinstance(parsed.get("end"), dict) else {}
    sent = end.get("sum_sent") if isinstance(end.get("sum_sent"), dict) else {}
    received = end.get("sum_received") if isinstance(end.get("sum_received"), dict) else {}
    udp_sum = end.get("sum") if isinstance(end.get("sum"), dict) else {}
    source = udp_sum if config.udp and udp_sum else received
    bits = source.get("bits_per_second")
    if bits is None and sent.get("bits_per_second") is None:
        base.update({"status": "INCOMPLETE", "error": "iperf3 JSON has no end summary throughput"})
        return base, raw_result
    base["sent_mbps"] = _speed_mbps_from_bits(sent.get("bits_per_second"))
    base["received_mbps"] = _speed_mbps_from_bits(received.get("bits_per_second"))
    base["throughput_mbps"] = _speed_mbps_from_bits(bits)
    retrans = sent.get("retransmits")
    base["retransmits"] = int(retrans) if isinstance(retrans, int) else None
    if config.udp:
        base["jitter_ms"] = _number(source.get("jitter_ms"))
        lost = source.get("lost_packets")
        base["lost_packets"] = int(lost) if isinstance(lost, int) else None
        base["lost_percent"] = _number(source.get("lost_percent"))
    if base["throughput_mbps"] is None:
        base.update({"status": "INCOMPLETE", "error": "throughput missing from iperf3 result"})
    else:
        base["status"] = "COMPLETE"
    return base, raw_result


def _ookla_server_tokens(result: dict, redactor: Redactor) -> dict:
    server = result.get("server") if isinstance(result.get("server"), dict) else {}
    raw_id = server.get("id")
    raw_name = server.get("name")
    raw_location = server.get("location")
    raw_host = server.get("host") or server.get("ip")
    fingerprint_source = str(raw_id if raw_id is not None else (raw_host or raw_name or "unknown"))
    return {
        "id": redactor.token("server-id", str(raw_id)) if raw_id is not None else None,
        "name": redactor.token("server-name", str(raw_name)) if raw_name is not None else None,
        "location": redactor.token("server-location", str(raw_location)) if raw_location is not None else None,
        "host": redactor.token("server-host", str(raw_host)) if raw_host is not None else None,
        "fingerprint": _hash_text(f"ookla-server|{fingerprint_source}"),
        "raw_id": raw_id,
    }


def _parse_speedtest_run(outcome: dict, redactor: Redactor, explicit_server_id: str | None) -> tuple[dict, object]:
    base = {
        "tool": "ookla-speedtest",
        "protocol": "http",
        "download_mbps": None,
        "upload_mbps": None,
        "download_status": "FAILED",
        "upload_status": "FAILED",
        "latency_ms": None,
        "jitter_ms": None,
        "packet_loss_percent": None,
        "latency_source": "provider_reported",
        "locally_measured": {
            "latency_ms": "NOT_MEASURED",
            "jitter_ms": "NOT_MEASURED",
            "packet_loss_percent": "NOT_MEASURED",
            "note": "This report includes provider-reported WAN metrics; it does not generate ping/ICMP traffic or claim local latency measurements.",
        },
        "server": {
            "id": None, "name": None, "location": None, "host": None,
            "fingerprint": None, "selection": "explicit" if explicit_server_id else "automatic",
        },
        "status": "FAILED",
        "error": None,
    }
    if outcome.get("cancelled"):
        base.update({"status": "CANCELLED", "error": outcome.get("error") or "cancelled by user"})
        return base, None
    if outcome.get("timed_out"):
        base.update({"status": "TIMED_OUT", "error": outcome.get("error") or "benchmark command timed out"})
        return base, None
    stdout = outcome.get("stdout", "")
    try:
        parsed = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        base["error"] = (outcome.get("stderr") or "invalid Ookla JSON output").strip()
        return base, {"raw_stdout": stdout[:20000]}
    if not isinstance(parsed, dict):
        base["error"] = "Ookla JSON output is not an object"
        return base, _sanitize_raw(parsed, redactor)
    raw_result = _sanitize_raw(parsed, redactor)
    if outcome.get("returncode") != 0 or parsed.get("error"):
        error = parsed.get("error") or outcome.get("stderr") or f"speedtest exited {outcome.get('returncode')}"
        base.update({"status": "FAILED", "error": str(error).strip()})
        return base, raw_result
    server_info = _ookla_server_tokens(parsed, redactor)
    base["server"].update({k: v for k, v in server_info.items() if k != "raw_id"})
    download = parsed.get("download") if isinstance(parsed.get("download"), dict) else {}
    upload = parsed.get("upload") if isinstance(parsed.get("upload"), dict) else {}
    base["download_mbps"] = _speed_mbps_from_bytes(download.get("bandwidth"))
    base["upload_mbps"] = _speed_mbps_from_bytes(upload.get("bandwidth"))
    base["download_status"] = "COMPLETE" if base["download_mbps"] is not None else "INCOMPLETE"
    base["upload_status"] = "COMPLETE" if base["upload_mbps"] is not None else "INCOMPLETE"
    ping = parsed.get("ping") if isinstance(parsed.get("ping"), dict) else {}
    base["latency_ms"] = _number(ping.get("latency"))
    base["jitter_ms"] = _number(ping.get("jitter"))
    loss = parsed.get("packetLoss")
    base["packet_loss_percent"] = _number(loss)
    if base["download_mbps"] is not None and base["upload_mbps"] is not None:
        base["status"] = "COMPLETE"
    elif base["download_mbps"] is not None or base["upload_mbps"] is not None:
        base["status"] = "INCOMPLETE"
        missing = []
        if base["download_mbps"] is None:
            missing.append("download")
        if base["upload_mbps"] is None:
            missing.append("upload")
        base["error"] = "incomplete Ookla result: missing " + "/".join(missing)
    else:
        base["status"] = "INCOMPLETE"
        base["error"] = "incomplete Ookla result: missing download and upload bandwidth"
    return base, raw_result


def _stats(values: list[float]) -> dict:
    """Summarize values using the historical *_mbps field names.

    Provider-reported latency, jitter and packet-loss blocks reuse this helper
    and therefore keep the same field names for schema compatibility; their
    values are milliseconds, milliseconds and percent as documented.
    """
    clean = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not clean:
        return {
            "sample_count": 0,
            "median_mbps": None,
            "min_mbps": None,
            "max_mbps": None,
            "range_mbps": None,
            "relative_range_percent": None,
            "mean_mbps": None,
            "sample_stdev_mbps": None,
        }
    median = statistics.median(clean)
    minimum = min(clean)
    maximum = max(clean)
    span = maximum - minimum
    stdev = statistics.stdev(clean) if len(clean) > 1 else None
    return {
        "sample_count": len(clean),
        "median_mbps": round(median, 6),
        "min_mbps": round(minimum, 6),
        "max_mbps": round(maximum, 6),
        "range_mbps": round(span, 6),
        "relative_range_percent": round((span / median) * 100.0, 4) if median > 0 else None,
        "mean_mbps": round(statistics.fmean(clean), 6),
        "sample_stdev_mbps": round(stdev, 6) if stdev is not None else None,
    }


def _aggregate_telemetry(runs: list[dict]) -> dict:
    tcp_retrans = 0
    tcp_out = 0
    tcp_available = 0
    errors: dict[str, int] = {}
    error_available = 0
    cpu_busy_values = []
    cpu_core_max = []
    soft_rx = 0
    soft_tx = 0
    soft_available = 0
    competing_detected = []
    competing_status_available = 0
    carrier_changes = 0
    reset_changes = 0
    link_available = 0
    for run in runs:
        delta = run.get("telemetry_delta", {})
        tcp = delta.get("tcp", {})
        if tcp.get("status") == STATUS_AVAILABLE:
            tcp_available += 1
            if isinstance(tcp.get("retrans_segs_delta"), int):
                tcp_retrans += tcp["retrans_segs_delta"]
            if isinstance(tcp.get("out_segs_delta"), int):
                tcp_out += tcp["out_segs_delta"]
        io = delta.get("interface_io", {})
        if io.get("status") in (STATUS_AVAILABLE, STATUS_PARTIAL):
            error_available += 1
            for key, value in io.get("errors_drops", {}).items():
                if isinstance(value, int):
                    errors[key] = errors.get(key, 0) + value
        cpu = delta.get("cpu", {})
        if cpu.get("status") == STATUS_AVAILABLE:
            if isinstance(cpu.get("busy_percent"), (int, float)):
                cpu_busy_values.append(float(cpu["busy_percent"]))
            for value in cpu.get("per_core_busy_percent", {}).values():
                if isinstance(value, (int, float)):
                    cpu_core_max.append(float(value))
        soft = delta.get("softirqs", {})
        if soft.get("status") == STATUS_AVAILABLE:
            soft_available += 1
            if isinstance(soft.get("net_rx_delta"), int):
                soft_rx += soft["net_rx_delta"]
            if isinstance(soft.get("net_tx_delta"), int):
                soft_tx += soft["net_tx_delta"]
        comp = delta.get("competing_activity", {})
        if comp.get("status") == STATUS_AVAILABLE:
            competing_status_available += 1
            if comp.get("detected"):
                competing_detected.append(run.get("run_index"))
        link = delta.get("link", {})
        if link.get("status") == STATUS_AVAILABLE:
            link_available += 1
            if isinstance(link.get("carrier_changes_delta"), int):
                carrier_changes += link["carrier_changes_delta"]
            if isinstance(link.get("driver_resets_delta"), int):
                reset_changes += link["driver_resets_delta"]
    ratio = round(tcp_retrans / tcp_out, 8) if tcp_out > 0 else None
    return {
        "tcp_retransmissions": {
            "status": STATUS_AVAILABLE if tcp_available else STATUS_UNAVAILABLE,
            "runs_with_data": tcp_available,
            "retrans_segments_delta_total": tcp_retrans if tcp_available else None,
            "out_segments_delta_total": tcp_out if tcp_available else None,
            "retransmission_ratio": ratio,
            "note": "TCP SNMP counters are system-wide deltas around each run, not interface-isolated or per-socket values.",
        },
        "interface_errors_drops": {
            "status": STATUS_AVAILABLE if error_available else STATUS_UNAVAILABLE,
            "runs_with_data": error_available,
            "deltas_total": errors,
        },
        "cpu": {
            "status": STATUS_AVAILABLE if cpu_busy_values else STATUS_UNAVAILABLE,
            "runs_with_data": len(cpu_busy_values),
            "median_busy_percent": round(statistics.median(cpu_busy_values), 3) if cpu_busy_values else None,
            "max_observed_busy_percent": round(max(cpu_busy_values), 3) if cpu_busy_values else None,
            "max_per_core_busy_percent": round(max(cpu_core_max), 3) if cpu_core_max else None,
            "note": "CPU utilization is local-processor delta around each benchmark run; it is not a universal score.",
        },
        "softirqs": {
            "status": STATUS_AVAILABLE if soft_available else STATUS_UNAVAILABLE,
            "runs_with_data": soft_available,
            "net_rx_delta_total": soft_rx if soft_available else None,
            "net_tx_delta_total": soft_tx if soft_available else None,
        },
        "competing_activity": {
            "status": STATUS_AVAILABLE if competing_status_available else STATUS_UNAVAILABLE,
            "runs_with_data": competing_status_available,
            "any_detected": True if competing_detected else (False if competing_status_available else None),
            "run_indices": competing_detected,
            "threshold_bytes_per_run": COMPETING_ACTIVITY_THRESHOLD_BYTES,
        },
        "carrier_and_resets": {
            "status": STATUS_AVAILABLE if link_available else STATUS_UNAVAILABLE,
            "runs_with_data": link_available,
            "carrier_changes_delta_total": carrier_changes if link_available else None,
            "driver_resets_delta_total": reset_changes if link_available else None,
        },
    }


def _parse_run_outcome(outcome: dict, config: BenchmarkConfig, redactor: Redactor):
    if config.mode == "lan":
        return _parse_iperf3_run(outcome, config, redactor)
    return _parse_speedtest_run(outcome, redactor, config.server_id)


def _plan_notice(mode: str, plan: dict) -> str:
    if mode == "lan":
        lines = [
            "Benchmark plan (LAN, explicit user request):",
            f"  tool: iperf3 {plan.get('protocol', 'tcp')} client, direction={plan.get('direction')}, endpoint={plan.get('endpoint')}, port={plan.get('port')}, streams={plan.get('streams')}, duration={plan.get('duration_seconds')}s, warmup={plan.get('warmup_seconds')}s, runs={plan.get('runs_requested')}",
            f"  estimated maximum traffic duration: {plan.get('estimated_max_traffic_duration_seconds')}s (results depend on endpoint/server availability and network conditions).",
        ]
        if plan.get("protocol") == "udp":
            lines.append("  UDP is an optional diagnostic mode, not the default throughput test.")
        if plan.get("bind_address"):
            lines.append("  address binding requested.")
        lines.append("  No listener/server will be started; only an iperf3 client will connect to the explicitly supplied endpoint.")
        return "\n".join(lines) + "\n"
    lines = [
        "Benchmark plan (WAN, explicit user request):",
        f"  tool: native Ookla Speedtest CLI; server selection={plan.get('server_selection')} (server={plan.get('server_id')}); runs={plan.get('runs_requested')}",
        f"  expected duration: {plan.get('estimated_duration_per_run_seconds')}",
        f"  network impact: {plan.get('network_impact')}",
        "  No tool installation, listener, or background benchmark will be started.",
    ]
    return "\n".join(lines) + "\n"


def _environment_compatibility(diagnostic_report: dict, target: dict) -> dict:
    token = target["target"]["interface"]
    interfaces = diagnostic_report.get("interfaces", [])
    iface = next((item for item in interfaces if item.get("name") == token), None)
    if iface is None:
        iface = next((item for item in interfaces if item.get("is_rtl8126")), None)
    qdisc = iface.get("qdisc", {}) if iface else {}
    link = iface.get("link", {}) if iface else {}
    nic = iface.get("nic", {}) if iface else {}
    offloads = nic.get("offloads", {}) if nic else {}
    features = offloads.get("features", {}) if offloads.get("status") == STATUS_AVAILABLE else {}
    qdisc_available = qdisc.get("status") == STATUS_AVAILABLE
    qdisc_state = {
        key: qdisc.get(key)
        for key in (
            "status", "matches_desired", "matches_normal_boot",
            "matches_recoverable_mq1", "root_kind", "root_handle",
            "leaf_count", "leaf_kind", "leaf_handle", "leaf_parent",
            "leaf_parameters",
        )
    }
    if not qdisc_available:
        classification = "UNAVAILABLE"
    elif qdisc.get("matches_desired"):
        classification = "desired_fq_pacing"
    elif qdisc.get("matches_recoverable_mq1"):
        classification = "recoverable_mq1_fq_codel"
    elif qdisc.get("matches_normal_boot"):
        classification = "normal_boot_mq0_fq_codel"
    else:
        classification = "other"
    tcp_cc = diagnostic_report.get("tcp", {}).get("congestion_control", "UNAVAILABLE")
    return {
        "qdisc_fingerprint": _hash_text(json.dumps(qdisc_state, sort_keys=True))
        if qdisc_available else "UNAVAILABLE",
        "qdisc_classification": classification,
        "tcp_congestion_control": str(tcp_cc),
        "offloads_fingerprint": _hash_text(json.dumps(features, sort_keys=True))
        if features else "UNAVAILABLE",
        "link_speed_mbps": link.get("speed_mbps", "UNAVAILABLE")
        if link.get("status") in (STATUS_AVAILABLE, STATUS_PARTIAL) else "UNAVAILABLE",
        "link_autoneg": link.get("autoneg", "UNAVAILABLE")
        if link.get("status") in (STATUS_AVAILABLE, STATUS_PARTIAL) else "UNAVAILABLE",
        "link_duplex": link.get("duplex", "UNAVAILABLE")
        if link.get("status") in (STATUS_AVAILABLE, STATUS_PARTIAL) else "UNAVAILABLE",
    }


def _compatibility_fields(config: BenchmarkConfig, plan: dict, target: dict,
                          aggregate: dict, tool_info: dict,
                          diagnostic_report: dict | None = None) -> dict:
    fields = {
        "mode": config.mode,
        # Compatibility keeps the command name ("speedtest" or "iperf3") here
        # so existing saved reports remain comparable.
        "transport": tool_info.get("name"),
        "protocol": plan.get("protocol"),
        "interface_fingerprint": target["interface_fingerprint"],
        "hardware_key": target["hardware_key"],
        "driver": target["driver"],
        "kernel_release": target["kernel_release"],
        "endpoint_fingerprint": plan.get("endpoint_fingerprint")
        or plan.get("server_id_fingerprint")
        or "auto",
        "direction": plan.get("direction"),
        "streams": plan.get("streams"),
        "duration_seconds": plan.get("duration_seconds"),
        "warmup_seconds": plan.get("warmup_seconds"),
        "server_selection": plan.get("server_selection"),
    }
    if config.mode == "wan":
        fields["selected_server_fingerprints"] = aggregate.get(
            "selected_server_fingerprints", []
        )
    if diagnostic_report is not None:
        fields.update(_environment_compatibility(diagnostic_report, target))
    return fields


def run_benchmark(config: BenchmarkConfig, *, notice_stream=None, cancel_event=None,
                  history_records: list[dict] | None = None) -> dict:
    if config.mode not in ("lan", "wan"):
        raise BenchmarkError("run_benchmark requires mode 'lan' or 'wan'")
    root = DoctorRoot()
    redactor = Redactor(root, include_sensitive=config.include_sensitive)
    target = resolve_target(root, redactor, config.interface)

    # Diagnostic context is read-only and never generates traffic; it is used only
    # to offer adaptive diagnostic hypotheses and does not block explicit tests.
    diagnostic_report = Collector(root, redactor, include_sensitive=config.include_sensitive).collect()
    diagnostic_findings, _diagnostic_assessment = interpret(diagnostic_report)

    tool_info = detect_iperf3() if config.mode == "lan" else detect_speedtest()
    if config.mode == "lan":
        plan = _build_lan_plan(config, redactor, target)
    else:
        plan = _build_wan_plan(config, redactor)
    base_report = {
        "schema_version": BENCHMARK_SCHEMA_VERSION,
        "report_type": BENCHMARK_REPORT_TYPE,
        "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "benchmark"},
        "generated_at": _utc_now(),
        "mode": config.mode,
        "privacy": {
            "redacted": not config.include_sensitive,
            "include_sensitive": config.include_sensitive,
            "credentials_collected": False,
        },
        "target": target["target"],
        "interface_fingerprint": target["interface_fingerprint"],
        "hardware_key": target["hardware_key"],
        "reference_kernel": {
            "driver": target["driver"],
            "kernel_release": target["kernel_release"],
        },
        "tool_info": tool_info,
        "plan": plan,
        "status": STATUS_UNAVAILABLE,
        "runs": [],
        "aggregate": {},
        "diagnostic_context": {
            # Keep the phase1_* field names for schema compatibility; the
            # values are diagnostic findings collected before the benchmark.
            "phase1_finding_rule_ids": [item["rule_id"] for item in diagnostic_findings],
            "phase1_findings": diagnostic_findings,
        },
        "hypotheses": [],
        "history": {"requested": bool(config.history_dir), "saved": False, "record_path": None},
        "limitations": [
            "The benchmark command does not apply configuration changes, repairs or driver/qdisc/NetworkManager changes.",
            "LAN throughput is iperf3 endpoint-dependent; WAN metrics are provider-reported by the native Ookla CLI, not locally measured latency/jitter/loss.",
            "Telemetry is local before/after delta data; unavailable counters are reported explicitly rather than as zero.",
        ],
    }
    if tool_info.get("status") != STATUS_AVAILABLE:
        base_report["status"] = STATUS_UNAVAILABLE
        base_report["error"] = tool_info.get("reason") or "benchmark tool unavailable"
        base_report["aggregate"] = _empty_aggregate(config, tool_info)
        base_report["compatibility"] = _compatibility_fields(
            config, plan, target, base_report["aggregate"], tool_info, diagnostic_report
        )
        return redactor.structure(base_report)

    if notice_stream is not None:
        notice_stream.write(_plan_notice(config.mode, plan))
        notice_stream.flush()

    runs = []
    runs_requested = int(plan["runs_requested"])
    duration = float(plan.get("duration_seconds", 0.0)) if config.mode == "lan" else 0.0
    warmup = float(plan.get("warmup_seconds", 0.0)) if config.mode == "lan" else 0.0
    command_timeout = max(30.0, duration + warmup + 20.0) if config.mode == "lan" else 240.0
    telemetry = TelemetryCollector(root, redactor, target["raw_interface"], target["raw_bdf"])

    for index in range(runs_requested):
        if cancel_event is not None and cancel_event.is_set():
            break
        if config.mode == "lan":
            args = [
                "iperf3", "-c", config.server or "", "-p", str(plan["port"]),
                "-t", str(plan["duration_seconds"]), "-P", str(plan["streams"]), "-J",
            ]
            if plan["warmup_seconds"] > 0:
                args.extend(["-O", str(plan["warmup_seconds"])])
            if config.reverse:
                args.append("-R")
            if config.bind_address:
                args.extend(["-B", config.bind_address])
            if config.udp:
                args.append("-u")
                args.extend(["-b", config.udp_bandwidth or "100M"])
        else:
            args = ["speedtest", "--format=json", "--accept-license", "--accept-gdpr"]
            if config.server_id:
                args.append(f"--server-id={config.server_id}")

        before = telemetry.snapshot()
        started = _utc_now()
        outcome = _run_process(args, timeout=command_timeout, cancel_event=cancel_event)
        ended = _utc_now()
        after = telemetry.snapshot()
        delta = compute_telemetry_delta(
            before, after, outcome.get("duration_seconds", 0.0)
        )
        measurement, raw_result = _parse_run_outcome(outcome, config, redactor)
        run_status = measurement["status"]
        run = {
            "run_index": index,
            "started_at": started,
            "ended_at": ended,
            "duration_seconds": outcome.get("duration_seconds", 0.0),
            "status": run_status,
            "error": measurement.get("error"),
            "measurement": measurement,
            "raw_result": raw_result,
            "telemetry_before": before,
            "telemetry_after": after,
            "telemetry_delta": delta,
            "competing_activity_warning": bool(
                delta.get("competing_activity", {}).get("detected")
            ) if delta.get("competing_activity", {}).get("status") == STATUS_AVAILABLE else False,
        }
        runs.append(run)
        if run_status == "CANCELLED":
            break

    aggregate = _aggregate_runs(config, plan, runs, runs_requested, tool_info, target, redactor)
    base_report["runs"] = runs
    base_report["aggregate"] = aggregate
    base_report["status"] = aggregate["status"]
    base_report["plan"] = plan
    base_report["compatibility"] = _compatibility_fields(
        config, plan, target, aggregate, tool_info, diagnostic_report
    )
    base_report["hypotheses"] = build_hypotheses(
        diagnostic_findings, base_report, history_records=history_records
    )
    return redactor.structure(base_report)


def _empty_aggregate(config: BenchmarkConfig, tool_info: dict) -> dict:
    empty_stats = _stats([])
    aggregate = {
        "status": STATUS_UNAVAILABLE,
        "runs_requested": int(config.runs if config.runs is not None else (3 if config.mode == "lan" else 1)),
        "runs_executed": 0,
        "runs_complete": 0,
        "runs_incomplete": 0,
        "runs_failed": 0,
        "runs_cancelled": 0,
        "telemetry": _aggregate_telemetry([]),
        "reason": tool_info.get("reason") or "benchmark tool unavailable",
    }
    if config.mode == "lan":
        aggregate["throughput"] = empty_stats
    else:
        aggregate["download"] = empty_stats
        aggregate["upload"] = empty_stats
    return aggregate


def _run_counts(runs: list[dict], requested: int) -> dict:
    return {
        "runs_requested": requested,
        "runs_executed": len(runs),
        "runs_complete": sum(1 for r in runs if r["status"] == "COMPLETE"),
        "runs_incomplete": sum(1 for r in runs if r["status"] == "INCOMPLETE"),
        "runs_failed": sum(1 for r in runs if r["status"] in ("FAILED", "TIMED_OUT")),
        "runs_cancelled": sum(1 for r in runs if r["status"] == "CANCELLED"),
        "runs_not_run": max(0, requested - len(runs)),
    }


def _aggregate_runs(config: BenchmarkConfig, plan: dict, runs: list[dict], requested: int,
                    tool_info: dict, target: dict, redactor: Redactor) -> dict:
    counts = _run_counts(runs, requested)
    overall_status = "COMPLETE"
    if counts["runs_cancelled"] or counts["runs_not_run"]:
        overall_status = "CANCELLED"
    elif counts["runs_complete"] == requested and counts["runs_failed"] == 0 and counts["runs_incomplete"] == 0:
        overall_status = "COMPLETE"
    elif counts["runs_complete"] == 0 and counts["runs_failed"] == requested:
        overall_status = "FAILED"
    else:
        overall_status = "INCOMPLETE"
    if config.mode == "lan":
        values = [
            run["measurement"]["throughput_mbps"]
            for run in runs
            if run["status"] == "COMPLETE" and isinstance(run["measurement"].get("throughput_mbps"), (int, float))
        ]
        stats = _stats(values)
        retrans_values = [
            run["measurement"].get("retransmits") for run in runs
            if run["status"] == "COMPLETE"
        ]
        aggregate = {
            "status": overall_status,
            **counts,
            "direction": plan["direction"],
            "streams": plan["streams"],
            "stream_mode": plan["stream_mode"],
            "protocol": plan["protocol"],
            "duration_seconds": plan["duration_seconds"],
            "warmup_seconds": plan["warmup_seconds"],
            "throughput": stats,
            "iperf3_retransmits": {
                "sample_count": sum(1 for v in retrans_values if isinstance(v, int)),
                "values": retrans_values,
                "note": "iperf3 per-run retransmits are optional; None means the tool did not report them.",
            },
            "telemetry": _aggregate_telemetry(runs),
        }
        if overall_status == "CANCELLED":
            aggregate["reason"] = "benchmark cancelled before all requested runs completed"
        elif overall_status == "FAILED":
            aggregate["reason"] = "all requested iperf3 runs failed"
        elif overall_status == "INCOMPLETE":
            aggregate["reason"] = "one or more runs failed, timed out, or were incomplete"
    else:
        download_values = [
            run["measurement"].get("download_mbps") for run in runs
            if isinstance(run["measurement"].get("download_mbps"), (int, float))
        ]
        upload_values = [
            run["measurement"].get("upload_mbps") for run in runs
            if isinstance(run["measurement"].get("upload_mbps"), (int, float))
        ]
        server_fps = [
            run["measurement"].get("server", {}).get("fingerprint")
            for run in runs
            if run["measurement"].get("server", {}).get("fingerprint")
        ]
        latency_values = [
            run["measurement"].get("latency_ms") for run in runs
            if isinstance(run["measurement"].get("latency_ms"), (int, float))
        ]
        jitter_values = [
            run["measurement"].get("jitter_ms") for run in runs
            if isinstance(run["measurement"].get("jitter_ms"), (int, float))
        ]
        packet_loss_values = [
            run["measurement"].get("packet_loss_percent") for run in runs
            if isinstance(run["measurement"].get("packet_loss_percent"), (int, float))
        ]
        aggregate = {
            "status": overall_status,
            **counts,
            "download": _stats(download_values),
            "upload": _stats(upload_values),
            "provider_reported": {
                "latency_ms": _stats(latency_values),
                "jitter_ms": _stats(jitter_values),
                "packet_loss_percent": _stats(packet_loss_values),
                "source": "provider-reported (Ookla CLI), not locally measured",
            },
            "local_latency": "NOT_MEASURED",
            "selected_server_fingerprints": sorted(set(server_fps)),
            "telemetry": _aggregate_telemetry(runs),
        }
        if overall_status == "CANCELLED":
            aggregate["reason"] = "benchmark cancelled before all requested runs completed"
        elif overall_status == "FAILED":
            aggregate["reason"] = "all requested Ookla runs failed"
        elif overall_status == "INCOMPLETE":
            aggregate["reason"] = "one or more runs failed, timed out, were incomplete, or lacked upload/download data"
    return aggregate


# ---------------------------------------------------------------------------
# Adaptive diagnostic hypotheses (never automatic changes)


def build_hypotheses(diagnostic_findings: list[dict], report: dict,
                     history_records: list[dict] | None = None) -> list[dict]:
    hypotheses: list[dict] = []
    rules = {item.get("rule_id") for item in diagnostic_findings}

    def add(rule_id, title, severity, evidence, explanation, confidence, next_step):
        hypotheses.append(
            {
                "rule_id": rule_id,
                "title": title,
                "severity": severity,
                "evidence": evidence,
                "explanation": explanation,
                "confidence": confidence,
                "status": "suspected",
                "next_step": next_step,
            }
        )

    aggregate = report.get("aggregate", {})
    runs = report.get("runs", [])
    telemetry = aggregate.get("telemetry", {})
    link_rule_ids = {
        "link.carrier_unavailable", "link.autonegotiation_disabled",
        "link.negotiated_speed_below_capability", "link.low_negotiated_speed",
    }
    link_hits = sorted(rules & link_rule_ids)
    if link_hits:
        add(
            "adaptive.link_investigation_first",
            "Investigate physical link/negotiation findings before interpreting throughput",
            "warning",
            [f"Diagnostic findings: {', '.join(link_hits)}"],
            "A carrier, autonegotiation or speed-capability finding can cap or invalidate throughput measurements. This is a diagnostic warning, not proof of a driver defect.",
            "medium",
            "Resolve or explicitly confirm the physical link/switch-port configuration, then repeat the benchmark under stable conditions.",
        )
    errors_drops = telemetry.get("interface_errors_drops", {}).get("deltas_total") or {}
    if any(value > 0 for value in errors_drops.values()):
        add(
            "adaptive.interface_errors_during_run",
            "Interface error/drop counters increased during benchmark runs",
            "warning",
            [f"Counter deltas: {errors_drops}"],
            "Errors/drops during traffic can reflect link/cable/switch issues, ring/queue pressure, or offload/driver behavior; they are not automatically a NIC defect.",
            "medium",
            "Repeat with a stable link and inspect interface/driver counter deltas and switch counters during a controlled test.",
        )
    retrans = telemetry.get("tcp_retransmissions", {})
    ratio = retrans.get("retransmission_ratio")
    retrans_total = retrans.get("retrans_segments_delta_total")
    if (isinstance(ratio, (int, float)) and ratio > RETRANSMISSION_HIGH_RATIO) or (
        ratio is None and isinstance(retrans_total, int) and retrans_total > 0
    ):
        evidence = [
            f"system-wide TCP retransmissions delta={retrans_total}, ratio={ratio}",
        ]
        if report.get("plan", {}).get("tool") == "ookla-speedtest":
            evidence.append("Remote endpoint makes local-vs-WAN attribution ambiguous")
        add(
            "adaptive.local_retransmissions_high",
            "Elevated TCP retransmissions observed during the benchmark",
            "warning",
            evidence,
            "System-wide TCP retransmissions can originate on the local link, local congestion path, or beyond the local segment. A focused LAN test helps separate local transport behavior from WAN conditions.",
            "medium",
            "Run a controlled LAN benchmark to the same local segment and compare retransmission deltas before considering driver/qdisc/TCP changes.",
        )
    cpu_busy = telemetry.get("cpu", {})
    busy_median = cpu_busy.get("median_busy_percent")
    busy_core = cpu_busy.get("max_per_core_busy_percent")
    if (isinstance(busy_median, (int, float)) and busy_median >= CPU_BUSY_HIGH_PERCENT) or (
        isinstance(busy_core, (int, float)) and busy_core >= CPU_CORE_BUSY_HIGH_PERCENT
    ):
        add(
            "adaptive.cpu_or_interrupt_saturation",
            "High CPU or per-core utilization observed during the benchmark",
            "warning",
            [f"median CPU busy={busy_median}%; max per-core busy={busy_core}%"],
            "CPU/softirq/interrupt processing can limit throughput independently of the NIC or network path. This is a suspected bottleneck, not a proven cause.",
            "medium",
            "Inspect per-core utilization, softirq and interrupt deltas, and process/IRQ placement before tuning network parameters.",
        )
    competing = telemetry.get("competing_activity", {})
    if competing.get("any_detected"):
        add(
            "adaptive.measurement_interference",
            "Potentially competing network activity was recorded during benchmark runs",
            "warning",
            [f"Run indices with activity above threshold: {competing.get('run_indices')}"],
            "Other interfaces moved above the byte threshold during a run. Background traffic, updates, sync, or another benchmark can distort throughput and latency comparisons.",
            "medium",
            "Repeat the benchmark with background traffic stopped and confirm no competing activity is recorded before comparing results.",
        )
    mode = report.get("mode") or ("lan" if report.get("plan", {}).get("tool") == "iperf3" else "wan")
    plan = report.get("plan", {})
    target = report.get("target", {})
    if mode == "lan" and plan.get("streams") == 1 and report.get("status") == "COMPLETE":
        link_speed = None
        for run in runs:
            speed = run.get("telemetry_delta", {}).get("link", {}).get("speed_after_mbps")
            if isinstance(speed, int):
                link_speed = speed
                break
        stats = aggregate.get("throughput", {})
        if isinstance(stats.get("median_mbps"), (int, float)):
            evidence = [
                f"single-stream median={stats.get('median_mbps')} Mbps; link speed={link_speed if link_speed is not None else 'UNKNOWN'} Mbps"
            ]
            if link_speed and stats["median_mbps"] < 0.5 * link_speed:
                add(
                    "adaptive.single_stream_low_vs_link",
                    "Single-stream throughput is below half of negotiated link speed",
                    "info",
                    evidence,
                    "A single TCP stream may be limited by per-flow window, congestion-control behavior, endpoint CPU, or latency rather than aggregate link capacity. This is only a hypothesis; multi-stream and LAN/WAN context are needed.",
                    "low",
                    "Run the same LAN test with multiple streams (for example --streams 4) and compare while keeping endpoint, direction and duration fixed.",
                )
            else:
                add(
                    "adaptive.single_stream_context",
                    "Single-stream result only; multi-stream context not yet measured",
                    "info",
                    evidence,
                    "Aggregate capacity and per-stream/fairness behavior can differ.",
                    "low",
                    "If symptoms involve throughput collapse under concurrency, compare a controlled multi-stream run with identical parameters.",
                )
    if mode == "wan" and report.get("status") in ("COMPLETE", "INCOMPLETE"):
        dl = aggregate.get("download", {}).get("median_mbps")
        ul = aggregate.get("upload", {}).get("median_mbps")
        link_speed = None
        for run in runs:
            speed = run.get("telemetry_delta", {}).get("link", {}).get("speed_after_mbps")
            if isinstance(speed, int):
                link_speed = speed
                break
        if isinstance(dl, (int, float)) and isinstance(link_speed, int) and link_speed >= 1000 and dl < 0.5 * link_speed:
            add(
                "adaptive.wan_below_link_capacity",
                "WAN throughput is below negotiated link capacity",
                "info",
                [
                    f"WAN download median={dl} Mbps; negotiated link speed={link_speed} Mbps; upload median={ul}",
                ],
                "Internet throughput below LAN link speed is expected when the service plan/provider path is slower. This alone does not indicate an RTL8126/NIC defect; a healthy LAN test is needed to separate local hardware from external path.",
                "medium",
                "Run a controlled LAN benchmark and compare with WAN results; investigate provider/service-plan/endpoint path before attributing to the NIC.",
            )
    if mode == "wan" and history_records:
        lan_medians = []
        for record in history_records:
            if (record.get("mode") == "lan" and record.get("status") == "COMPLETE"
                    and record.get("interface_fingerprint") == report.get("interface_fingerprint")):
                value = record.get("aggregate", {}).get("throughput", {}).get("median_mbps")
                if isinstance(value, (int, float)):
                    lan_medians.append((value, record.get("generated_at")))
        wan_median = aggregate.get("download", {}).get("median_mbps")
        if lan_medians and isinstance(wan_median, (int, float)):
            best_lan, when = max(lan_medians, key=lambda item: item[0])
            if best_lan > 0 and wan_median < 0.5 * best_lan:
                add(
                    "adaptive.lan_healthy_wan_poor",
                    "Prior LAN benchmark is substantially faster than current WAN result",
                    "info",
                    [
                        f"prior LAN median={best_lan} Mbps (record {when}); current WAN download median={wan_median} Mbps"
                    ],
                    "A healthy local LAN result alongside lower WAN throughput points toward external/provider path or WAN endpoint behavior rather than a local NIC defect. Different test types are not treated as equivalent performance measurements.",
                    "medium",
                    "Investigate provider/service-plan/remote path and test a second known-good WAN endpoint before changing local NIC settings.",
                )
    return hypotheses
