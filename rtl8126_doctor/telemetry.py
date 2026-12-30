"""Read-only system telemetry snapshots and before/after deltas for benchmarks."""

from __future__ import annotations

import datetime as _dt
import re

from . import (
    STATUS_AVAILABLE,
    STATUS_PARTIAL,
    STATUS_UNAVAILABLE,
    STATUS_UNKNOWN,
)
from .collect import (
    INTERFACE_ERROR_KEYS,
    STAT_STAT_KEYS,
    _parse_ethtool_link,
    _parse_key_values,
)
from .detect import DoctorRoot, command_exists, run_command

COMPETING_ACTIVITY_THRESHOLD_BYTES = 1024 * 1024
_TCP_RESET_RE = re.compile(
    r"(?i)(?:r8169|r8126).{0,80}\breset\b|\breset\b.{0,80}(?:r8169|r8126)"
)


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_proc_stat(text: str) -> dict:
    aggregate = None
    per_core: dict[str, dict] = {}
    for raw in text.splitlines():
        fields = raw.split()
        if not fields:
            continue
        name = fields[0]
        if name != "cpu" and not re.fullmatch(r"cpu\d+", name):
            continue
        try:
            values = [int(x) for x in fields[1:]]
        except ValueError:
            continue
        if len(values) < 4:
            continue
        total = sum(values)
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        entry = {"total": total, "idle": idle}
        if name == "cpu":
            aggregate = entry
        else:
            per_core[name] = entry
    return {"aggregate": aggregate, "per_core": per_core}


def _parse_softirqs(text: str) -> dict:
    lines = text.splitlines()
    if not lines:
        return {"vectors": {}, "cpu_count": 0}
    header = lines[0].split()
    cpu_count = len(header)
    vectors: dict[str, list[int]] = {}
    for raw in lines[1:]:
        if ":" not in raw:
            continue
        name, rest = raw.split(":", 1)
        tokens = rest.split()
        nums = []
        for token in tokens[:cpu_count]:
            try:
                nums.append(int(token))
            except ValueError:
                nums.append(0)
        if len(nums) == cpu_count and cpu_count:
            vectors[name.strip()] = nums
    return {"vectors": vectors, "cpu_count": cpu_count}


def _parse_interrupts(text: str, target_iface: str, target_bdf: str) -> dict:
    lines = text.splitlines()
    if not lines:
        return {"cpu_count": 0, "entries": {}}
    cpu_count = len(lines[0].split())
    entries: dict[str, list[int]] = {}
    for raw in lines[1:]:
        if ":" not in raw:
            continue
        irq, rest = raw.split(":", 1)
        tokens = rest.split()
        if len(tokens) < cpu_count:
            continue
        counts = []
        for token in tokens[:cpu_count]:
            try:
                counts.append(int(token))
            except ValueError:
                counts.append(0)
        label = " ".join(tokens[cpu_count:]).strip()
        if not label:
            continue
        low_label = label.lower()
        if target_iface.lower() in low_label or target_bdf.lower() in low_label:
            entries[f"{irq.strip()}:{label}"] = counts
    return {"cpu_count": cpu_count, "entries": entries}


def _parse_snmp_tcp(text: str) -> dict:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for index, line in enumerate(lines[:-1]):
        if line.startswith("Tcp:"):
            next_line = lines[index + 1]
            if not next_line.startswith("Tcp:"):
                continue
            keys = line.split()[1:]
            values = next_line.split()[1:]
            result = {}
            for key, value in zip(keys, values):
                try:
                    result[key] = int(value)
                except ValueError:
                    pass
            return result
    return {}


class TelemetryCollector:
    """Capture read-only counters around one explicit benchmark run."""

    def __init__(self, root: DoctorRoot, redactor, target_raw_iface: str,
                 target_bdf: str):
        self.root = root
        self.redactor = redactor
        self.target_raw_iface = target_raw_iface
        self.target_bdf = target_bdf
        self.target_display = redactor.token("iface", target_raw_iface)

    def _interface_stats(self, iface: str) -> dict:
        stat_dir = self.root.path("sys", "class", "net", iface, "statistics")
        if not stat_dir.is_dir():
            return {
                "status": STATUS_UNAVAILABLE,
                "reason": "interface statistics sysfs unavailable",
                "values": {key: None for key in STAT_STAT_KEYS},
            }
        values = {}
        present = 0
        for key in STAT_STAT_KEYS:
            raw = self.root.read_text("sys", "class", "net", iface, "statistics", key)
            value = int(raw.strip()) if raw and raw.strip().lstrip("-").isdigit() else None
            values[key] = value
            if value is not None:
                present += 1
        status = STATUS_AVAILABLE if present == len(STAT_STAT_KEYS) else (
            STATUS_PARTIAL if present else STATUS_UNAVAILABLE
        )
        return {
            "status": status,
            "reason": None if status == STATUS_AVAILABLE else "some statistics unavailable",
            "values": values,
        }

    def _link(self) -> dict:
        oper = self.root.read_text("sys", "class", "net", self.target_raw_iface, "operstate")
        carrier_raw = self.root.read_text("sys", "class", "net", self.target_raw_iface, "carrier")
        if carrier_raw is None:
            carrier = STATUS_UNKNOWN
        elif carrier_raw.strip() == "1":
            carrier = True
        elif carrier_raw.strip() == "0":
            carrier = False
        else:
            carrier = STATUS_UNKNOWN
        speed_mbps = STATUS_UNAVAILABLE
        eth_status = STATUS_UNAVAILABLE
        eth_reason = "ethtool unavailable"
        res = run_command(["ethtool", self.target_raw_iface], timeout=4.0)
        if res.available and res.ok:
            eth_status = STATUS_AVAILABLE
            eth_reason = None
            parsed = _parse_ethtool_link(res.stdout)
            if isinstance(parsed.get("speed_mbps"), int):
                speed_mbps = parsed["speed_mbps"]
        elif res.available:
            eth_reason = res.reason
        raw_speed = self.root.read_text("sys", "class", "net", self.target_raw_iface, "speed")
        if speed_mbps == STATUS_UNAVAILABLE and raw_speed and raw_speed.strip().lstrip("-").isdigit():
            value = int(raw_speed.strip())
            if value > 0:
                speed_mbps = value
        carrier_changes = self.root.read_text(
            "sys", "class", "net", self.target_raw_iface, "carrier_changes"
        )
        changes_value = (
            int(carrier_changes.strip())
            if carrier_changes and carrier_changes.strip().isdigit()
            else None
        )
        return {
            "status": STATUS_AVAILABLE if eth_status == STATUS_AVAILABLE and carrier != STATUS_UNKNOWN else STATUS_PARTIAL,
            "operstate": oper.strip() if oper and oper.strip() else STATUS_UNKNOWN,
            "carrier": carrier,
            "speed_mbps": speed_mbps,
            "carrier_changes": changes_value if changes_value is not None else STATUS_UNAVAILABLE,
            "ethtool_status": eth_status,
            "ethtool_reason": eth_reason,
        }

    def _driver_stats(self) -> dict:
        res = run_command(["ethtool", "-S", self.target_raw_iface], timeout=5.0)
        if not res.available:
            return {"status": STATUS_UNAVAILABLE, "reason": res.reason, "values": {}}
        if not res.ok:
            return {"status": STATUS_UNAVAILABLE, "reason": res.reason, "values": {}}
        values = {}
        for key, value in _parse_key_values(res.stdout).items():
            if re.fullmatch(r"-?\d+", value):
                values[key] = int(value)
        return {"status": STATUS_AVAILABLE, "reason": None, "values": values}

    def _cpu(self) -> dict:
        text = self.root.read_text("proc", "stat")
        if text is None:
            return {"status": STATUS_UNAVAILABLE, "reason": "/proc/stat unavailable"}
        parsed = _parse_proc_stat(text)
        if parsed["aggregate"] is None:
            return {"status": STATUS_UNAVAILABLE, "reason": "/proc/stat has no aggregate cpu line"}
        return {
            "status": STATUS_AVAILABLE,
            "reason": None,
            "aggregate": parsed["aggregate"],
            "per_core": parsed["per_core"],
        }

    def _softirqs(self) -> dict:
        text = self.root.read_text("proc", "softirqs")
        if text is None:
            return {"status": STATUS_UNAVAILABLE, "reason": "/proc/softirqs unavailable", "vectors": {}}
        parsed = _parse_softirqs(text)
        return {
            "status": STATUS_AVAILABLE if parsed["vectors"] else STATUS_UNAVAILABLE,
            "reason": None if parsed["vectors"] else "no softirq vectors parsed",
            "cpu_count": parsed["cpu_count"],
            "vectors": parsed["vectors"],
        }

    def _interrupts(self) -> dict:
        text = self.root.read_text("proc", "interrupts")
        if text is None:
            return {"status": STATUS_UNAVAILABLE, "reason": "/proc/interrupts unavailable", "entries": {}}
        parsed = _parse_interrupts(text, self.target_raw_iface, self.target_bdf)
        return {
            "status": STATUS_AVAILABLE,
            "reason": None,
            "cpu_count": parsed["cpu_count"],
            "entries": parsed["entries"],
        }

    def _tcp(self) -> dict:
        text = self.root.read_text("proc", "net", "snmp")
        cc = self.root.read_text("proc", "sys", "net", "ipv4", "tcp_congestion_control")
        if text is None:
            return {
                "status": STATUS_UNAVAILABLE,
                "reason": "/proc/net/snmp unavailable",
                "retrans_segs": None,
                "out_segs": None,
                "in_segs": None,
                "congestion_control": cc.strip() if cc and cc.strip() else STATUS_UNAVAILABLE,
            }
        values = _parse_snmp_tcp(text)
        if not values:
            return {
                "status": STATUS_UNAVAILABLE,
                "reason": "Tcp counters not found in /proc/net/snmp",
                "retrans_segs": None,
                "out_segs": None,
                "in_segs": None,
                "congestion_control": cc.strip() if cc and cc.strip() else STATUS_UNAVAILABLE,
            }
        return {
            "status": STATUS_AVAILABLE,
            "reason": None,
            "retrans_segs": values.get("RetransSegs"),
            "out_segs": values.get("OutSegs"),
            "in_segs": values.get("InSegs"),
            "congestion_control": cc.strip() if cc and cc.strip() else STATUS_UNAVAILABLE,
        }

    def _kernel_resets(self) -> dict:
        for name, args in (
            ("journalctl", ["journalctl", "-k", "-b", "-n", "200", "--no-pager"]),
            ("dmesg", ["dmesg"]),
        ):
            if not command_exists(name):
                continue
            res = run_command(args, timeout=6.0)
            if res.ok:
                lines = res.stdout.splitlines()[-200:]
                return {
                    "status": STATUS_AVAILABLE,
                    "source": name,
                    "count": sum(1 for line in lines if _TCP_RESET_RE.search(line)),
                    "reason": None,
                }
        return {
            "status": STATUS_UNAVAILABLE,
            "source": None,
            "count": None,
            "reason": "journalctl/dmesg unavailable for reset counters",
        }

    def _other_interfaces(self) -> dict:
        net_dir = self.root.path("sys", "class", "net")
        result: dict[str, dict] = {}
        if not net_dir.is_dir():
            return {"status": STATUS_UNAVAILABLE, "reason": "/sys/class/net unavailable", "interfaces": result}
        try:
            names = sorted(p.name for p in net_dir.iterdir())
        except OSError:
            names = []
        available = 0
        for raw in names:
            if raw == "lo" or raw == self.target_raw_iface:
                continue
            token = self.redactor.token("iface", raw)
            rx = self.root.read_text("sys", "class", "net", raw, "statistics", "rx_bytes")
            tx = self.root.read_text("sys", "class", "net", raw, "statistics", "tx_bytes")
            rx_val = int(rx.strip()) if rx and rx.strip().isdigit() else None
            tx_val = int(tx.strip()) if tx and tx.strip().isdigit() else None
            if rx_val is not None or tx_val is not None:
                available += 1
            result[token] = {"rx_bytes": rx_val, "tx_bytes": tx_val}
        status = STATUS_AVAILABLE if available or not result else STATUS_UNAVAILABLE
        return {
            "status": status,
            "reason": None if status == STATUS_AVAILABLE else "other interface counters unavailable",
            "interfaces": result,
        }

    def snapshot(self) -> dict:
        return {
            "captured_at": _utc_now(),
            "interface": self.target_display,
            "interface_bdf": self.redactor.token("pci", self.target_bdf),
            "interface_statistics": self._interface_stats(self.target_raw_iface),
            "link": self._link(),
            "driver_statistics": self._driver_stats(),
            "cpu": self._cpu(),
            "softirqs": self._softirqs(),
            "interrupts": self._interrupts(),
            "tcp": self._tcp(),
            "kernel_resets": self._kernel_resets(),
            "other_interfaces": self._other_interfaces(),
        }


def _delta_num(before, after):
    if isinstance(before, int) and isinstance(after, int):
        return after - before
    return None


def compute_telemetry_delta(
    before: dict, after: dict, duration_seconds: float | None
) -> dict:
    duration = duration_seconds if duration_seconds is not None and duration_seconds > 0 else None
    b_stats = before.get("interface_statistics", {})
    a_stats = after.get("interface_statistics", {})
    b_vals = b_stats.get("values", {})
    a_vals = a_stats.get("values", {})
    stat_deltas = {}
    for key in STAT_STAT_KEYS:
        delta = _delta_num(b_vals.get(key), a_vals.get(key))
        if delta is not None:
            stat_deltas[key] = delta
    stats_status = (
        STATUS_AVAILABLE
        if b_stats.get("status") == STATUS_AVAILABLE and a_stats.get("status") == STATUS_AVAILABLE
        else (STATUS_PARTIAL if stat_deltas else STATUS_UNAVAILABLE)
    )
    io = {
        "status": stats_status,
        "reason": None if stats_status == STATUS_AVAILABLE else "before/after interface counters incomplete",
        "counters": stat_deltas,
        "rx_bytes_delta": stat_deltas.get("rx_bytes"),
        "tx_bytes_delta": stat_deltas.get("tx_bytes"),
        "rx_packets_delta": stat_deltas.get("rx_packets"),
        "tx_packets_delta": stat_deltas.get("tx_packets"),
        "errors_drops": {
            key: stat_deltas[key]
            for key in INTERFACE_ERROR_KEYS
            if key in stat_deltas
        },
        "rx_bytes_per_second": (
            stat_deltas["rx_bytes"] / duration
            if duration and stat_deltas.get("rx_bytes") is not None else None
        ),
        "tx_bytes_per_second": (
            stat_deltas["tx_bytes"] / duration
            if duration and stat_deltas.get("tx_bytes") is not None else None
        ),
    }

    b_drv = before.get("driver_statistics", {})
    a_drv = after.get("driver_statistics", {})
    drv_deltas = {}
    if b_drv.get("status") == STATUS_AVAILABLE and a_drv.get("status") == STATUS_AVAILABLE:
        for key in sorted(set(b_drv.get("values", {})) & set(a_drv.get("values", {}))):
            delta = _delta_num(b_drv["values"][key], a_drv["values"][key])
            if delta is not None:
                drv_deltas[key] = delta
        driver_stats = {"status": STATUS_AVAILABLE, "reason": None, "deltas": drv_deltas}
    else:
        driver_stats = {
            "status": STATUS_UNAVAILABLE if (
                b_drv.get("status") == STATUS_UNAVAILABLE or a_drv.get("status") == STATUS_UNAVAILABLE
            ) else STATUS_PARTIAL,
            "reason": b_drv.get("reason") or a_drv.get("reason"),
            "deltas": drv_deltas,
        }

    def cpu_pct(b_entry, a_entry):
        if not isinstance(b_entry, dict) or not isinstance(a_entry, dict):
            return None
        total = _delta_num(b_entry.get("total"), a_entry.get("total"))
        idle = _delta_num(b_entry.get("idle"), a_entry.get("idle"))
        if total is None or idle is None or total <= 0:
            return None
        return round(max(0.0, min(100.0, (1.0 - idle / total) * 100.0)), 3)

    b_cpu = before.get("cpu", {})
    a_cpu = after.get("cpu", {})
    if b_cpu.get("status") == STATUS_AVAILABLE and a_cpu.get("status") == STATUS_AVAILABLE:
        per_core = {}
        for core in sorted(set(b_cpu.get("per_core", {})) & set(a_cpu.get("per_core", {}))):
            pct = cpu_pct(b_cpu["per_core"][core], a_cpu["per_core"][core])
            if pct is not None:
                per_core[core] = pct
        cpu = {
            "status": STATUS_AVAILABLE,
            "reason": None,
            "busy_percent": cpu_pct(b_cpu.get("aggregate"), a_cpu.get("aggregate")),
            "per_core_busy_percent": per_core,
        }
    else:
        cpu = {
            "status": STATUS_UNAVAILABLE,
            "reason": b_cpu.get("reason") or a_cpu.get("reason"),
            "busy_percent": None,
            "per_core_busy_percent": {},
        }

    def vector_delta(b_vec: dict, a_vec: dict) -> dict:
        result = {}
        for name in sorted(set(b_vec) & set(a_vec)):
            b_vals = b_vec[name]
            a_vals = a_vec[name]
            if len(b_vals) == len(a_vals):
                result[name] = sum(a - b for a, b in zip(a_vals, b_vals))
        return result

    b_soft = before.get("softirqs", {})
    a_soft = after.get("softirqs", {})
    if b_soft.get("status") == STATUS_AVAILABLE and a_soft.get("status") == STATUS_AVAILABLE:
        vec = vector_delta(b_soft.get("vectors", {}), a_soft.get("vectors", {}))
        softirqs = {
            "status": STATUS_AVAILABLE,
            "reason": None,
            "vector_deltas": vec,
            "net_rx_delta": vec.get("NET_RX"),
            "net_tx_delta": vec.get("NET_TX"),
        }
    else:
        softirqs = {
            "status": STATUS_UNAVAILABLE,
            "reason": b_soft.get("reason") or a_soft.get("reason"),
            "vector_deltas": {},
            "net_rx_delta": None,
            "net_tx_delta": None,
        }

    b_int = before.get("interrupts", {})
    a_int = after.get("interrupts", {})
    if b_int.get("status") == STATUS_AVAILABLE and a_int.get("status") == STATUS_AVAILABLE:
        b_entries = b_int.get("entries", {})
        a_entries = a_int.get("entries", {})
        entry_deltas = {}
        for label in sorted(set(b_entries) & set(a_entries)):
            if len(b_entries[label]) == len(a_entries[label]):
                entry_deltas[label] = sum(
                    a_val - b_val
                    for b_val, a_val in zip(b_entries[label], a_entries[label])
                )
        interrupts = {
            "status": STATUS_AVAILABLE,
            "reason": None if entry_deltas else "no matching interrupt lines in before/after snapshots",
            "entry_deltas": entry_deltas,
            "total_delta": sum(entry_deltas.values()) if entry_deltas else None,
        }
    else:
        interrupts = {
            "status": STATUS_UNAVAILABLE,
            "reason": b_int.get("reason") or a_int.get("reason"),
            "entry_deltas": {},
            "total_delta": None,
        }

    b_tcp = before.get("tcp", {})
    a_tcp = after.get("tcp", {})
    if b_tcp.get("status") == STATUS_AVAILABLE and a_tcp.get("status") == STATUS_AVAILABLE:
        retrans_delta = _delta_num(b_tcp.get("retrans_segs"), a_tcp.get("retrans_segs"))
        out_delta = _delta_num(b_tcp.get("out_segs"), a_tcp.get("out_segs"))
        in_delta = _delta_num(b_tcp.get("in_segs"), a_tcp.get("in_segs"))
        ratio = (
            round(retrans_delta / out_delta, 8)
            if retrans_delta is not None and out_delta and out_delta > 0 else None
        )
        tcp = {
            "status": STATUS_AVAILABLE,
            "reason": None,
            "retrans_segs_delta": retrans_delta,
            "out_segs_delta": out_delta,
            "in_segs_delta": in_delta,
            "retransmission_ratio": ratio,
            "congestion_control": a_tcp.get("congestion_control", STATUS_UNKNOWN),
        }
    else:
        tcp = {
            "status": STATUS_UNAVAILABLE,
            "reason": b_tcp.get("reason") or a_tcp.get("reason"),
            "retrans_segs_delta": None,
            "out_segs_delta": None,
            "in_segs_delta": None,
            "retransmission_ratio": None,
            "congestion_control": a_tcp.get("congestion_control", STATUS_UNKNOWN),
        }

    b_link = before.get("link", {})
    a_link = after.get("link", {})
    carrier_before = b_link.get("carrier")
    carrier_after = a_link.get("carrier")
    b_changes = b_link.get("carrier_changes")
    a_changes = a_link.get("carrier_changes")
    carrier_changes_delta = (
        a_changes - b_changes if isinstance(b_changes, int) and isinstance(a_changes, int) else None
    )
    b_reset = before.get("kernel_resets", {})
    a_reset = after.get("kernel_resets", {})
    reset_delta = (
        a_reset.get("count") - b_reset.get("count")
        if isinstance(a_reset.get("count"), int) and isinstance(b_reset.get("count"), int)
        else None
    )
    link = {
        "status": STATUS_AVAILABLE if a_link.get("status") in (STATUS_AVAILABLE, STATUS_PARTIAL) else STATUS_UNAVAILABLE,
        "carrier_before": carrier_before,
        "carrier_after": carrier_after,
        "carrier_changed": (
            carrier_before != carrier_after
            if carrier_before in (True, False) and carrier_after in (True, False)
            else None
        ),
        "speed_before_mbps": b_link.get("speed_mbps", STATUS_UNAVAILABLE),
        "speed_after_mbps": a_link.get("speed_mbps", STATUS_UNAVAILABLE),
        "carrier_changes_delta": carrier_changes_delta,
        "driver_resets_delta": reset_delta,
        "kernel_reset_status": a_reset.get("status", STATUS_UNAVAILABLE),
    }

    b_other = before.get("other_interfaces", {})
    a_other = after.get("other_interfaces", {})
    if b_other.get("status") == STATUS_AVAILABLE and a_other.get("status") == STATUS_AVAILABLE:
        details = []
        detected = False
        for token in sorted(set(b_other.get("interfaces", {})) & set(a_other.get("interfaces", {}))):
            b_vals = b_other["interfaces"][token]
            a_vals = a_other["interfaces"][token]
            rx_delta = _delta_num(b_vals.get("rx_bytes"), a_vals.get("rx_bytes"))
            tx_delta = _delta_num(b_vals.get("tx_bytes"), a_vals.get("tx_bytes"))
            active = any(
                isinstance(v, int) and v > COMPETING_ACTIVITY_THRESHOLD_BYTES
                for v in (rx_delta, tx_delta)
            )
            detected = detected or active
            details.append(
                {
                    "interface": token,
                    "rx_bytes_delta": rx_delta,
                    "tx_bytes_delta": tx_delta,
                    "over_threshold": active,
                }
            )
        competing = {
            "status": STATUS_AVAILABLE,
            "reason": None,
            "detected": detected,
            "threshold_bytes_per_run": COMPETING_ACTIVITY_THRESHOLD_BYTES,
            "interfaces": details,
        }
    else:
        competing = {
            "status": STATUS_UNAVAILABLE,
            "reason": b_other.get("reason") or a_other.get("reason"),
            "detected": None,
            "threshold_bytes_per_run": COMPETING_ACTIVITY_THRESHOLD_BYTES,
            "interfaces": [],
        }

    return {
        "duration_seconds": round(duration_seconds, 3) if duration_seconds is not None else None,
        "interface_io": io,
        "driver_statistics": driver_stats,
        "cpu": cpu,
        "softirqs": softirqs,
        "interrupts": interrupts,
        "tcp": tcp,
        "link": link,
        "competing_activity": competing,
    }
