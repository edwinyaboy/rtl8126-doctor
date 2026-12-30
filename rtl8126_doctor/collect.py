"""Collect read-only observations for the RTL8126 diagnostic report."""

from __future__ import annotations

import datetime as _dt
import json
import math
from pathlib import Path
import re

from . import (
    SCHEMA_VERSION,
    STATUS_AVAILABLE,
    STATUS_NOT_APPLICABLE,
    STATUS_PARTIAL,
    STATUS_UNAVAILABLE,
    STATUS_UNKNOWN,
    __version__,
)
from .detect import CommonBridge, DoctorRoot, command_exists, run_command
from .privacy import Redactor

SCAN_WORK_TOTAL = 1000
SCAN_STAGE_WEIGHTS = {
    "system": 80,
    "hardware_discovery": 80,
    "interfaces": 250,
    "drivers": 160,
    "tcp": 100,
    "kernel_log": 100,
    "network": 140,
    "report": 90,
}
VERIFICATION_CHECK_COUNT = 8
# Scan work is expressed in fixed work units. 1000 completed units earn the
# 55 formation shots (one per alien); a successful report verification check
# earns one boss hit in the interactive presentation.
assert sum(SCAN_STAGE_WEIGHTS.values()) == SCAN_WORK_TOTAL


class ProgressEvent(str):
    """String-compatible progress event carrying real completed work units."""

    def __new__(
        cls,
        label: str,
        *,
        phase: str = "scan",
        earned: int = 0,
        total: int = SCAN_WORK_TOTAL,
        ok: bool | None = None,
        check_id: str | None = None,
        detail: str | None = None,
    ):
        obj = super().__new__(cls, label)
        obj.label = label
        obj.phase = phase
        obj.earned = earned
        obj.total = total
        obj.ok = ok
        obj.check_id = check_id
        obj.detail = detail
        return obj


UTILITY_SPECS = [
    ("bash", True, "shared PCI/interface/driver detection helpers"),
    ("uname", True, "kernel release and architecture"),
    ("ethtool", False, "link, firmware, channels, ring, coalescing, pause, offloads, statistics"),
    ("tc", False, "qdisc topology and parameters"),
    ("ip", False, "default routes and route metrics"),
    ("nmcli", False, "NetworkManager availability and connection state"),
    ("systemctl", False, "systemd availability and version"),
    ("modinfo", False, "kernel module metadata"),
    ("dkms", False, "DKMS status"),
    ("journalctl", False, "kernel log events"),
    ("dmesg", False, "kernel log fallback"),
    ("sysctl", False, "fallback when /proc/sys values are unavailable"),
]

INTERFACE_ERROR_KEYS = (
    "rx_errors",
    "tx_errors",
    "rx_dropped",
    "tx_dropped",
    "rx_crc_errors",
    "rx_fifo_errors",
    "tx_fifo_errors",
    "rx_missed_errors",
    "rx_over_errors",
    "rx_length_errors",
    "rx_frame_errors",
    "collisions",
    "tx_aborted_errors",
    "tx_carrier_errors",
    "rx_nohandler",
)
STAT_STAT_KEYS = [
    "rx_bytes",
    "tx_bytes",
    "rx_packets",
    "tx_packets",
    *INTERFACE_ERROR_KEYS,
]

TCP_SETTING_KEYS = [
    "net.ipv4.tcp_congestion_control",
    "net.ipv4.tcp_available_congestion_control",
    "net.ipv4.tcp_ecn",
    "net.ipv4.tcp_rmem",
    "net.ipv4.tcp_wmem",
    "net.ipv4.tcp_mtu_probing",
    "net.ipv4.tcp_window_scaling",
    "net.ipv4.tcp_sack",
    "net.ipv4.tcp_timestamps",
    "net.ipv4.tcp_slow_start_after_idle",
    "net.core.default_qdisc",
    "net.core.rmem_max",
    "net.core.wmem_max",
]


def _parse_int(text: str | None):
    if text is None:
        return None
    value = text.strip()
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return None


def _parse_os_release(text: str) -> dict:
    data: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        data[key.strip()] = value
    return data


def _parse_key_values(output: str) -> dict[str, str]:
    values: dict[str, str] = {}
    header_prefixes = (
        "features for ",
        "nic statistics for ",
        "ring parameters for ",
        "channel parameters for ",
        "pause parameters for ",
        "coalesce parameters for ",
    )
    for raw in output.splitlines():
        line = raw.strip()
        if not line or ":" not in line:
            continue
        low = line.lower()
        if low.startswith(header_prefixes):
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if not key:
            continue
        values[key] = value.strip()
    return values


def _parse_ethtool_link(output: str) -> dict:
    result = {
        "speed_mbps": "UNAVAILABLE",
        "speed_text": "UNAVAILABLE",
        "duplex": "UNAVAILABLE",
        "autoneg": "UNAVAILABLE",
        "port": "UNAVAILABLE",
        "link_detected": "UNAVAILABLE",
        "supported_link_modes": [],
        "advertised_link_modes": [],
        "link_partner": {
            "advertised_link_modes": [],
            "advertised_pause_frame_use": "UNAVAILABLE",
            "advertised_auto_negotiation": "UNAVAILABLE",
        },
    }
    section: str | None = None
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            section = None
            continue
        lowered = line.lower()
        if lowered.startswith("supported link modes:"):
            section = "supported"
            continue
        if lowered.startswith("advertised link modes:"):
            section = "advertised"
            continue
        if lowered.startswith("link partner advertised link modes:"):
            section = "partner_modes"
            continue
        if lowered.startswith("link partner advertised pause frame use:"):
            result["link_partner"]["advertised_pause_frame_use"] = line.split(":", 1)[1].strip()
            section = None
            continue
        if lowered.startswith("link partner advertised auto-negotiation:"):
            result["link_partner"]["advertised_auto_negotiation"] = line.split(":", 1)[1].strip()
            section = None
            continue
        if section in ("supported", "advertised", "partner_modes") and ":" not in line:
            modes = result["supported_link_modes"] if section == "supported" else (
                result["advertised_link_modes"] if section == "advertised"
                else result["link_partner"]["advertised_link_modes"]
            )
            modes.extend(line.split())
            continue
        if ":" not in line:
            section = None
            continue
        key, value = line.split(":", 1)
        key_l = key.strip().lower()
        value = value.strip()
        if key_l == "speed":
            result["speed_text"] = value
            match = re.search(r"(\d+)\s*Mb/s", value)
            if match:
                result["speed_mbps"] = int(match.group(1))
        elif key_l == "duplex":
            result["duplex"] = value
        elif key_l == "auto-negotiation":
            result["autoneg"] = value.lower()
        elif key_l == "port":
            result["port"] = value
        elif key_l == "link detected":
            result["link_detected"] = value.lower() == "yes"
    return result


def _parse_channel_sections(output: str) -> dict:
    sections: dict[str, dict] = {"current": {}, "maximum": {}, "supported": {}}
    current: str | None = None
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("current hardware settings"):
            current = "current"
            continue
        if low.startswith("pre-set maximums"):
            current = "maximum"
            continue
        if "supported" in low and low.endswith(":"):
            current = "supported"
            continue
        if current and ":" in line:
            key, value = line.split(":", 1)
            value = value.strip()
            key = key.strip().lower()
            if key in ("rx", "tx", "combined"):
                sections[current][key] = _parse_int(value) if _parse_int(value) is not None else value
    return sections


def _parse_ring_sections(output: str) -> dict:
    sections: dict[str, dict] = {"current": {}, "maximum": {}}
    current: str | None = None
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("pre-set maximums"):
            current = "maximum"
            continue
        if low.startswith("current hardware settings"):
            current = "current"
            continue
        if current and ":" in line:
            key, value = line.split(":", 1)
            key = key.strip().lower().replace(" ", "_")
            sections[current][key] = _parse_int(value)
    return sections


def _parse_coalesce(output: str) -> dict:
    values: dict[str, object] = {}
    for raw in output.splitlines():
        line = raw.strip()
        if not line or ":" not in line:
            continue
        if line.lower().startswith("coalesce parameters"):
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower().replace("-", "_").replace(" ", "_")
        value = value.strip()
        parsed = _parse_int(value)
        values[key] = parsed if parsed is not None else value
    return values


def _parse_pause(output: str) -> dict:
    values: dict[str, str] = {}
    for raw in output.splitlines():
        line = raw.strip()
        if not line or ":" not in line:
            continue
        if line.lower().startswith("pause parameters"):
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower().replace("-", "_").replace(" ", "_")
        values[key] = value.strip()
    return values


def _parse_driver_info(output: str) -> dict:
    values = _parse_key_values(output)
    normalized = {
        "driver": values.get("driver", "UNAVAILABLE"),
        "version": values.get("version", "UNAVAILABLE"),
        "firmware_version": values.get("firmware-version", "UNAVAILABLE"),
        "bus_info": values.get("bus-info", "UNAVAILABLE"),
        "expansion_rom_version": values.get("expansion-rom-version", "UNAVAILABLE"),
        "supports_statistics": values.get("supports-statistics", "UNAVAILABLE"),
        "supports_test": values.get("supports-test", "UNAVAILABLE"),
        "supports_eeprom_access": values.get("supports-eeprom-access", "UNAVAILABLE"),
        "supports_register_dump": values.get("supports-register-dump", "UNAVAILABLE"),
        "supports_priv_flags": values.get("supports-priv-flags", "UNAVAILABLE"),
        "supports_netlink": values.get("supports-netlink", "UNAVAILABLE"),
    }
    return normalized


def _parse_terse_table(output: str) -> list[list[str]]:
    rows: list[list[str]] = []
    for raw in output.splitlines():
        if not raw.strip():
            continue
        fields: list[str] = []
        current: list[str] = []
        escaped = False
        for char in raw:
            if escaped:
                current.append(char)
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == ":":
                fields.append("".join(current))
                current = []
            else:
                current.append(char)
        fields.append("".join(current))
        rows.append(fields)
    return rows


class Collector:
    def __init__(self, root: DoctorRoot, redactor: Redactor, include_sensitive: bool = False):
        self.root = root
        self.redactor = redactor
        self.include_sensitive = include_sensitive
        self.bridge = CommonBridge(root)
        self.module_cache: dict[str, dict] = {}
        self.command_cache: dict[tuple[str, ...], object] = {}
        self.dkms_entries: list[str] = []
        self.kernel_release = "UNAVAILABLE"

    @staticmethod
    def _notify_progress(
        progress_callback,
        label: str,
        *,
        earned: int = 0,
        total: int = SCAN_WORK_TOTAL,
        phase: str = "scan",
        ok: bool | None = None,
        check_id: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Best-effort progress notification; never affects collection."""
        if progress_callback is None:
            return
        event = ProgressEvent(
            label,
            phase=phase,
            earned=earned,
            total=total,
            ok=ok,
            check_id=check_id,
            detail=detail,
        )
        try:
            progress_callback(event)
        except Exception:
            # Presentation must never block, delay, or change diagnostics.
            pass

    def _cmd(self, args: list[str], timeout: float = 5.0) -> object:
        key = tuple(args)
        if key not in self.command_cache:
            self.command_cache[key] = run_command(args, timeout=timeout)
        return self.command_cache[key]

    def _ethtool(self, iface: str, extra: list[str] | None = None) -> dict:
        args = ["ethtool", *([] if extra is None else extra), iface]
        res = self._cmd(args)
        if not res.available:
            return {"status": STATUS_UNAVAILABLE, "reason": res.reason}
        if not res.ok:
            return {
                "status": STATUS_UNAVAILABLE,
                "reason": res.reason,
                "stderr": res.stderr.strip() or None,
            }
        return {"status": STATUS_AVAILABLE, "reason": None, "stdout": res.stdout}

    def _read_stat_file(self, iface: str, key: str):
        return _parse_int(self.root.read_text("sys", "class", "net", iface, "statistics", key))

    def collect_system(self) -> dict:
        utilities = {}
        for name, required, purpose in UTILITY_SPECS:
            utilities[name] = {
                "available": command_exists(name),
                "required": required,
                "purpose": purpose,
            }
        # Distribution from /etc/os-release.
        os_release_text = self.root.read_text("etc", "os-release")
        distro = {
            "status": STATUS_UNAVAILABLE,
            "support": STATUS_UNKNOWN,
            "id": None,
            "id_like": [],
            "version_id": None,
            "pretty_name": None,
            "source": "/etc/os-release",
            "reason": "os-release not found",
        }
        if os_release_text is not None:
            parsed = _parse_os_release(os_release_text)
            distro_id = parsed.get("ID")
            pretty = parsed.get("PRETTY_NAME")
            if not distro_id and not pretty:
                distro["status"] = STATUS_UNKNOWN
                distro["reason"] = "os-release contains no ID or PRETTY_NAME"
            else:
                distro_id_lower = (distro_id or "").lower()
                id_like = parsed.get("ID_LIKE", "").split()
                id_like_lower = [item.lower() for item in id_like]
                distro.update(
                    {
                        "status": STATUS_AVAILABLE,
                        "reason": None,
                        "id": distro_id,
                        "id_like": id_like,
                        "version_id": parsed.get("VERSION_ID"),
                        "pretty_name": pretty,
                    }
                )
                if distro_id_lower == "cachyos":
                    distro["support"] = "PRIMARY"
                elif distro_id_lower == "arch" or "arch" in id_like_lower:
                    distro["support"] = "ARCH_DERIVED"
                else:
                    distro["support"] = "OTHER_LINUX"

        uname_r = self._cmd(["uname", "-r"])
        uname_m = self._cmd(["uname", "-m"])
        uname_v = self._cmd(["uname", "-v"])
        release = uname_r.stdout.strip() if uname_r.ok and uname_r.stdout.strip() else None
        architecture = uname_m.stdout.strip() if uname_m.ok and uname_m.stdout.strip() else None
        if release:
            self.kernel_release = release
        proc_version = self.root.read_text("proc", "version")
        kernel_build = proc_version.strip() if proc_version and proc_version.strip() else None
        if kernel_build is None and uname_v.ok and uname_v.stdout.strip():
            kernel_build = uname_v.stdout.strip()
        kernel_sources = []
        if release or architecture:
            kernel_sources.append("uname")
        if proc_version:
            kernel_sources.append("/proc/version")
        kernel = {
            "status": STATUS_AVAILABLE if (release and architecture) else (
                STATUS_PARTIAL if (release or architecture or kernel_build) else STATUS_UNAVAILABLE
            ),
            "release": release or "UNAVAILABLE",
            "architecture": architecture or "UNAVAILABLE",
            "build": kernel_build or "UNAVAILABLE",
            "sources": kernel_sources,
            "reason": None if (release and architecture) else "kernel identity partially unavailable",
        }

        # systemd availability/version.
        systemd = {
            "available": utilities["systemctl"]["available"],
            "status": STATUS_UNAVAILABLE,
            "version": None,
            "reason": None,
        }
        if systemd["available"]:
            res = self._cmd(["systemctl", "--version"])
            if res.ok and res.stdout.strip():
                first = res.stdout.strip().splitlines()[0].split()
                version = first[1] if len(first) > 1 and first[0].lower() == "systemd" else (
                    first[0] if first else None
                )
                systemd.update(
                    {"status": STATUS_AVAILABLE, "version": version, "reason": None}
                )
            else:
                systemd["reason"] = res.reason or "systemctl --version produced no output"
        else:
            systemd["reason"] = "systemctl command not found"

        # NetworkManager availability/version.
        nm = {
            "available": utilities["nmcli"]["available"],
            "status": STATUS_UNAVAILABLE,
            "version": None,
            "reason": None,
        }
        if nm["available"]:
            res = self._cmd(["nmcli", "--version"])
            if res.ok and res.stdout.strip():
                tokens = res.stdout.strip().split()
                nm.update(
                    {"status": STATUS_AVAILABLE, "version": tokens[-1], "reason": None}
                )
            else:
                nm["reason"] = res.reason or "nmcli --version produced no output"
        else:
            nm["reason"] = "nmcli command not found"

        # DKMS.
        dkms = {
            "available": utilities["dkms"]["available"],
            "status": STATUS_UNAVAILABLE,
            "entries": [],
            "r8126_entries": [],
            "reason": None,
        }
        if dkms["available"]:
            res = self._cmd(["dkms", "status"], timeout=6.0)
            if res.ok:
                entries = [line.strip() for line in res.stdout.splitlines() if line.strip()]
                self.dkms_entries = entries
                dkms.update(
                    {
                        "status": STATUS_AVAILABLE,
                        "entries": entries,
                        "r8126_entries": [line for line in entries if "r8126" in line],
                        "reason": None,
                    }
                )
            else:
                dkms["reason"] = res.reason or "dkms status failed"
        else:
            dkms["reason"] = "dkms command not found"

        # Kernel headers for the running kernel.
        headers = {
            "status": STATUS_UNAVAILABLE,
            "release": release or "UNAVAILABLE",
            "build_path": None,
            "headers_dir": None,
            "reason": None,
        }
        if release:
            build_rel = ("lib", "modules", release, "build")
            headers_rel = ("usr", "src", f"linux-headers-{release}")
            build_exists = self.root.exists(*build_rel)
            headers_exists = self.root.is_dir(*headers_rel)
            if build_exists or headers_exists:
                headers.update(
                    {
                        "status": STATUS_AVAILABLE,
                        "build_path": self.root.logical(*build_rel) if build_exists else None,
                        "headers_dir": self.root.logical(*headers_rel) if headers_exists else None,
                        "reason": None,
                    }
                )
            else:
                headers["reason"] = f"no kernel headers/build tree for {release}"
        else:
            headers["status"] = STATUS_UNKNOWN
            headers["reason"] = "kernel release unavailable"

        hostname_raw = self.root.read_text("proc", "sys", "kernel", "hostname")
        if hostname_raw is None:
            hostname_raw = self.root.read_text("etc", "hostname")
        hostname_raw = hostname_raw.strip() if hostname_raw else None
        hostname = {
            "status": STATUS_AVAILABLE if hostname_raw else STATUS_UNAVAILABLE,
            "value": self.redactor.token("hostname", hostname_raw) if hostname_raw else None,
            "reason": None if hostname_raw else "hostname unavailable",
        }

        system = {
            "distribution": distro,
            "kernel": kernel,
            "hostname": hostname,
            "systemd": systemd,
            "network_manager": nm,
            "utilities": utilities,
            "dkms": dkms,
            "kernel_headers": headers,
        }
        return system

    def collect_module(self, name: str) -> dict:
        if name in self.module_cache:
            return self.module_cache[name]
        loaded = None
        loaded_status = STATUS_UNKNOWN
        if self.root.is_dir("sys", "module"):
            loaded = self.root.is_dir("sys", "module", name)
            loaded_status = STATUS_AVAILABLE
        result = {
            "name": name,
            "status": STATUS_UNAVAILABLE,
            "reason": None,
            "version": None,
            "filename": None,
            "description": None,
            "license": None,
            "srcversion": None,
            "vermagic": None,
            "depends": None,
            "loaded": loaded,
            "loaded_status": loaded_status,
            "origin": STATUS_UNKNOWN,
            "origin_basis": [],
        }
        res = self._cmd(["modinfo", name])
        if not res.available:
            result["reason"] = res.reason
        elif not res.ok:
            result["reason"] = res.reason or "modinfo returned nonzero"
        else:
            fields = _parse_key_values(res.stdout)
            result.update(
                {
                    "status": STATUS_AVAILABLE,
                    "reason": None,
                    "version": fields.get("version"),
                    "filename": fields.get("filename"),
                    "description": fields.get("description"),
                    "license": fields.get("license"),
                    "srcversion": fields.get("srcversion"),
                    "vermagic": fields.get("vermagic"),
                    "depends": fields.get("depends"),
                }
            )
        filename = result.get("filename")
        basis = []
        origin = STATUS_UNKNOWN
        dkms_match = any(name in line for line in self.dkms_entries)
        if filename:
            low = str(filename).lower()
            if "(builtin)" in low:
                origin = "built-in"
                basis.append("modinfo filename=(builtin)")
            elif "/updates/dkms/" in low or dkms_match:
                origin = "dkms"
                basis.append("dkms path/status")
            elif "/kernel/" in low:
                origin = "in-tree"
                basis.append("in-tree module path")
            elif "/updates/" in low or "/extra/" in low or low.startswith("/"):
                origin = "external"
                basis.append("external module path")
        if origin == STATUS_UNKNOWN and self.kernel_release != "UNAVAILABLE":
            rel = ("lib", "modules", self.kernel_release)
            try:
                dkms_candidates = list(self.root.path(*rel, "updates", "dkms").glob(f"{name}.ko*"))
            except OSError:
                dkms_candidates = []
            if dkms_candidates:
                origin = "dkms"
                basis.append(f"filesystem {self.root.logical(*rel, 'updates', 'dkms')}")
        if origin == STATUS_UNKNOWN and loaded_status == STATUS_AVAILABLE:
            if loaded:
                origin = "loaded (origin undetermined)"
                basis.append("sysfs module loaded without modinfo filename")
        result["origin"] = origin
        result["origin_basis"] = basis
        self.module_cache[name] = result
        return result

    def _probe_proc_sys(self, key: str) -> tuple[str | None, str | None]:
        rel = ("proc", "sys", *key.split("."))
        text = self.root.read_text(*rel)
        if text is not None and text.strip() != "":
            return text.strip(), "procfs"
        res = self._cmd(["sysctl", "-n", key])
        if res.available and res.ok and res.stdout.strip():
            return res.stdout.strip(), "sysctl"
        if text is not None:
            return text.strip(), "procfs"
        return None, None

    def collect_tcp(self) -> dict:
        settings: dict[str, object] = {}
        sources: set[str] = set()
        for key in TCP_SETTING_KEYS:
            value, source = self._probe_proc_sys(key)
            settings[key] = value if value is not None else "UNAVAILABLE"
            if source:
                sources.add(source)
        current = settings.get("net.ipv4.tcp_congestion_control", "UNAVAILABLE")
        available_raw = settings.get("net.ipv4.tcp_available_congestion_control", "UNAVAILABLE")
        available_list = (
            str(available_raw).split() if available_raw != "UNAVAILABLE" else "UNAVAILABLE"
        )
        module = self.collect_module("tcp_bbr")
        loaded = module.get("loaded")
        if loaded is None or module.get("loaded_status") != STATUS_AVAILABLE:
            loaded_value = STATUS_UNKNOWN
        else:
            loaded_value = bool(loaded)
        listed = (
            "bbr" in available_list if isinstance(available_list, list) else STATUS_UNKNOWN
        )
        module_present = module.get("status") == STATUS_AVAILABLE
        if module_present or listed is True or loaded_value is True:
            bbr_status = STATUS_AVAILABLE
        elif (
            module.get("status") == STATUS_UNAVAILABLE
            and listed is False
            and loaded_value is False
        ):
            bbr_status = STATUS_UNAVAILABLE
        else:
            bbr_status = STATUS_UNKNOWN
        tcp = {
            "status": STATUS_AVAILABLE if len(sources) == 1 and len(
                [v for v in settings.values() if v != "UNAVAILABLE"]
            ) == len(TCP_SETTING_KEYS) else (
                STATUS_PARTIAL if sources else STATUS_UNAVAILABLE
            ),
            "source": next(iter(sources)) if len(sources) == 1 else (
                "mixed" if sources else None
            ),
            "congestion_control": current,
            "available_algorithms": available_list,
            "bbr": {
                "status": bbr_status,
                "module": module,
                "listed_in_available_algorithms": listed,
                "loaded": loaded_value,
                "reason": None if bbr_status != STATUS_UNKNOWN else "BBR presence could not be determined",
            },
            "settings": settings,
        }
        return tcp

    def _collect_ethtool_nic(self, iface: str) -> dict:
        channels_raw = self._ethtool(iface, ["-l"])
        channels = {"status": channels_raw["status"], "reason": channels_raw.get("reason")}
        if channels_raw["status"] == STATUS_AVAILABLE:
            parsed = _parse_channel_sections(channels_raw["stdout"])
            channels.update(
                {
                    "current": parsed["current"],
                    "maximum": parsed["maximum"],
                    "supported": parsed["supported"],
                }
            )
        else:
            channels.update({"current": {}, "maximum": {}, "supported": {}})

        ring_raw = self._ethtool(iface, ["-g"])
        ring = {"status": ring_raw["status"], "reason": ring_raw.get("reason")}
        if ring_raw["status"] == STATUS_AVAILABLE:
            parsed = _parse_ring_sections(ring_raw["stdout"])
            ring.update({"current": parsed["current"], "maximum": parsed["maximum"]})
        else:
            ring.update({"current": {}, "maximum": {}})

        coalesce_raw = self._ethtool(iface, ["-c"])
        coalesce = {"status": coalesce_raw["status"], "reason": coalesce_raw.get("reason")}
        if coalesce_raw["status"] == STATUS_AVAILABLE:
            coalesce["values"] = _parse_coalesce(coalesce_raw["stdout"])
        else:
            coalesce["values"] = {}

        pause_raw = self._ethtool(iface, ["-a"])
        pause = {"status": pause_raw["status"], "reason": pause_raw.get("reason")}
        if pause_raw["status"] == STATUS_AVAILABLE:
            pause["values"] = _parse_pause(pause_raw["stdout"])
        else:
            pause["values"] = {}

        offloads_raw = self._ethtool(iface, ["-k"])
        offloads = {"status": offloads_raw["status"], "reason": offloads_raw.get("reason")}
        if offloads_raw["status"] == STATUS_AVAILABLE:
            offloads["features"] = _parse_key_values(offloads_raw["stdout"])
        else:
            offloads["features"] = {}

        stats_raw = self._ethtool(iface, ["-S"])
        driver_stats = {"status": stats_raw["status"], "reason": stats_raw.get("reason")}
        if stats_raw["status"] == STATUS_AVAILABLE:
            values = {}
            for key, value in _parse_key_values(stats_raw["stdout"]).items():
                parsed = _parse_int(value)
                values[key] = parsed if parsed is not None else value
            driver_stats["values"] = values
        else:
            driver_stats["values"] = {}

        return {
            "channels": channels,
            "ring": ring,
            "coalesce": coalesce,
            "pause": pause,
            "offloads": offloads,
            "driver_statistics": driver_stats,
        }

    def _collect_rss_and_irq(self, iface: str) -> tuple[dict, dict]:
        queues_dir = self.root.path("sys", "class", "net", iface, "queues")
        rx_queue_dirs: list[Path] = []
        tx_queue_dirs: list[Path] = []
        if queues_dir.is_dir():
            try:
                entries = sorted(queues_dir.iterdir(), key=lambda p: p.name)
            except OSError:
                entries = []
            rx_queue_dirs = [p for p in entries if p.name.startswith("rx-")]
            tx_queue_dirs = [p for p in entries if p.name.startswith("tx-")]
        queues = {
            "status": STATUS_AVAILABLE if queues_dir.is_dir() else STATUS_UNAVAILABLE,
            "reason": None if queues_dir.is_dir() else "/sys/class/net interface queues unavailable",
            "rx": len(rx_queue_dirs) if queues_dir.is_dir() else None,
            "tx": len(tx_queue_dirs) if queues_dir.is_dir() else None,
            "rx_queue_ids": [p.name for p in rx_queue_dirs],
            "tx_queue_ids": [p.name for p in tx_queue_dirs],
        }
        rps: dict[str, dict] = {}
        for qdir in rx_queue_dirs:
            entry = {}
            for filename in ("rps_cpus", "rps_flow_cnt"):
                try:
                    entry[filename] = (qdir / filename).read_text(encoding="utf-8").strip()
                except OSError:
                    pass
            if entry:
                rps[qdir.name] = entry
        if queues_dir.is_dir():
            rss = {
                "status": STATUS_AVAILABLE if rps else STATUS_UNAVAILABLE,
                "reason": None if rps else "no per-queue RPS/RSS sysfs attributes exposed",
                "rps": rps,
            }
        else:
            rss = {"status": STATUS_UNAVAILABLE, "reason": "queues unavailable", "rps": {}}

        irq = {
            "status": STATUS_UNAVAILABLE,
            "reason": None,
            "msi_irqs": [],
            "device_irq": None,
        }
        msi_dir = self.root.path("sys", "class", "net", iface, "device", "msi_irqs")
        if msi_dir.is_dir():
            try:
                irq["msi_irqs"] = sorted(p.name for p in msi_dir.iterdir())
            except OSError:
                irq["msi_irqs"] = []
            irq["status"] = STATUS_AVAILABLE
        device_irq = self.root.read_text("sys", "class", "net", iface, "device", "irq")
        if device_irq and device_irq.strip():
            irq["device_irq"] = _parse_int(device_irq)
            irq["status"] = STATUS_AVAILABLE
        if irq["status"] != STATUS_AVAILABLE:
            irq["reason"] = "MSI IRQ/device irq sysfs attributes unavailable"
        return queues, {"rss": rss, "interrupts": irq}

    def _collect_stats(self, iface: str) -> dict:
        stats_dir = self.root.path("sys", "class", "net", iface, "statistics")
        if not stats_dir.is_dir():
            return {
                "status": STATUS_UNAVAILABLE,
                "reason": "interface statistics sysfs directory unavailable",
                "values": {key: None for key in STAT_STAT_KEYS},
            }
        values = {}
        present = 0
        for key in STAT_STAT_KEYS:
            value = self._read_stat_file(iface, key)
            values[key] = value
            if value is not None:
                present += 1
        status = STATUS_AVAILABLE if present == len(STAT_STAT_KEYS) else (
            STATUS_PARTIAL if present else STATUS_UNAVAILABLE
        )
        return {
            "status": status,
            "reason": None if status == STATUS_AVAILABLE else "some interface counters unavailable",
            "values": values,
        }

    def _collect_link(self, iface: str) -> dict:
        oper_raw = self.root.read_text("sys", "class", "net", iface, "operstate")
        carrier_raw = self.root.read_text("sys", "class", "net", iface, "carrier")
        mtu_raw = self.root.read_text("sys", "class", "net", iface, "mtu")
        operstate = oper_raw.strip() if oper_raw and oper_raw.strip() else STATUS_UNKNOWN
        if carrier_raw is None:
            carrier: object = STATUS_UNKNOWN
        elif carrier_raw.strip() == "1":
            carrier = True
        elif carrier_raw.strip() == "0":
            carrier = False
        else:
            carrier = STATUS_UNKNOWN
        mtu = _parse_int(mtu_raw)
        mtu_value: object = mtu if mtu is not None else STATUS_UNKNOWN

        eth_raw = self._ethtool(iface)
        if eth_raw["status"] == STATUS_AVAILABLE:
            parsed = _parse_ethtool_link(eth_raw["stdout"])
            eth_status = STATUS_AVAILABLE
            eth_reason = None
        else:
            parsed = _parse_ethtool_link("")
            eth_status = STATUS_UNAVAILABLE
            eth_reason = eth_raw.get("reason")
        sysfs_known = (oper_raw is not None) or (carrier_raw is not None) or (mtu_raw is not None)
        if eth_status == STATUS_AVAILABLE and sysfs_known:
            status = STATUS_AVAILABLE
        elif eth_status == STATUS_AVAILABLE or sysfs_known:
            status = STATUS_PARTIAL
        else:
            status = STATUS_UNAVAILABLE
        reason = eth_reason if eth_status != STATUS_AVAILABLE else None
        link = {
            "status": status,
            "reason": reason,
            "operstate": operstate,
            "carrier": carrier,
            "mtu": mtu_value,
            "ethtool_status": eth_status,
            "ethtool_reason": eth_reason,
        }
        link.update(parsed)
        return link

    def _collect_interface(self, raw_iface: str, owner_bdf: str | None, adapter_by_bdf: dict,
                           interface_ids: dict, interface_tokens: dict) -> dict:
        iid = interface_ids[raw_iface]
        name_token = interface_tokens[raw_iface]
        type_raw = _parse_int(self.root.read_text("sys", "class", "net", raw_iface, "type"))
        wireless = self.root.is_dir("sys", "class", "net", raw_iface, "wireless") or \
            self.root.exists("sys", "class", "net", raw_iface, "phy80211")
        if wireless:
            iface_type = "wireless"
        elif type_raw == 1:
            iface_type = "wired"
        elif type_raw is None:
            iface_type = STATUS_UNKNOWN
        else:
            iface_type = "other"

        owner_adapter = adapter_by_bdf.get(owner_bdf) if owner_bdf else None
        if owner_adapter:
            owner_status = "RTL8126"
            adapter_id = owner_adapter["id"]
        elif owner_bdf:
            owner_status = "OTHER_PCI"
            adapter_id = None
        else:
            owner_status = "NO_PCI_OWNER"
            adapter_id = None

        addr_raw = self.root.read_text("sys", "class", "net", raw_iface, "address")
        mac_value = None
        if addr_raw and re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", addr_raw.strip()):
            mac_value = self.redactor.token("mac", addr_raw.strip())
        oper_raw = self.root.read_text("sys", "class", "net", raw_iface, "operstate")
        carrier_raw = self.root.read_text("sys", "class", "net", raw_iface, "carrier")
        if carrier_raw is None:
            carrier_value: object = STATUS_UNKNOWN
        elif carrier_raw.strip() == "1":
            carrier_value = True
        elif carrier_raw.strip() == "0":
            carrier_value = False
        else:
            carrier_value = STATUS_UNKNOWN

        is_rtl = bool(owner_adapter)
        interface = {
            "id": iid,
            "name": name_token,
            "type": iface_type,
            "is_rtl8126": is_rtl,
            "adapter_id": adapter_id,
            "owner_status": owner_status,
            "mac_address": mac_value if mac_value is not None else "UNAVAILABLE",
            "operational": {
                "operstate": oper_raw.strip() if oper_raw and oper_raw.strip() else STATUS_UNKNOWN,
                "carrier": carrier_value,
            },
            "statistics": self._collect_stats(raw_iface),
            "link": {},
            "nic": {},
            "qdisc": {},
            "network_config": {},
        }
        if is_rtl:
            interface["link"] = self._collect_link(raw_iface)
            queues, rss_irq = self._collect_rss_and_irq(raw_iface)
            nic = {
                "status": STATUS_AVAILABLE,
                "queues": queues,
                "rss": rss_irq["rss"],
                "interrupts": rss_irq["interrupts"],
            }
            nic.update(self._collect_ethtool_nic(raw_iface))
            driver_info_raw = self._ethtool(raw_iface, ["-i"])
            if driver_info_raw["status"] == STATUS_AVAILABLE:
                nic["driver_info"] = {
                    "status": STATUS_AVAILABLE,
                    "reason": None,
                    "values": _parse_driver_info(driver_info_raw["stdout"]),
                }
            else:
                nic["driver_info"] = {
                    "status": STATUS_UNAVAILABLE,
                    "reason": driver_info_raw.get("reason"),
                    "values": {},
                }
            interface["nic"] = nic
            interface["qdisc"] = self.bridge.qdisc_state(raw_iface)
        else:
            interface["link"] = {
                "status": STATUS_NOT_APPLICABLE,
                "reason": "not an RTL8126 interface",
            }
            interface["nic"] = {
                "status": STATUS_NOT_APPLICABLE,
                "reason": "not an RTL8126 interface",
            }
            interface["qdisc"] = {
                "status": STATUS_NOT_APPLICABLE,
                "reason": "not an RTL8126 interface",
            }
        return interface

    def _collect_kernel_log(self, raw_ifaces: list[str], interface_ids: dict) -> dict:
        source = None
        text = None
        reason = None
        for name, args in (
            ("journalctl", ["journalctl", "-k", "-b", "-n", "500", "--no-pager"]),
            ("dmesg", ["dmesg"]),
        ):
            if not command_exists(name):
                reason = f"{name} command not found"
                continue
            res = self._cmd(args, timeout=8.0)
            if res.ok:
                source = name
                text = res.stdout
                break
            reason = res.reason or f"{name} failed"
        if text is None:
            return {
                "status": STATUS_UNAVAILABLE,
                "reason": reason or "no kernel log source available",
                "source": None,
                "lines_examined": 0,
                "events": {
                    "netdev_watchdog": 0,
                    "tx_timeout": 0,
                    "rtl_rxtx_empty_cond": 0,
                    "driver_reset": 0,
                },
                "per_interface": {},
            }
        lines = text.splitlines()
        if source == "dmesg":
            lines = lines[-500:]
        patterns = {
            "netdev_watchdog": re.compile(r"NETDEV WATCHDOG", re.I),
            "tx_timeout": re.compile(
                r"transmit queue .* timed out|TX timeout|TX .*timed out|timed out \d+ ms", re.I
            ),
            "rtl_rxtx_empty_cond": re.compile(r"rtl_rxtx_empty_cond", re.I),
            "driver_reset": re.compile(
                r"(?i)(?:r8169|r8126).{0,80}\breset\b|\breset\b.{0,80}(?:r8169|r8126)"
            ),
        }
        totals = {key: 0 for key in patterns}
        per_iface: dict[str, dict[str, int]] = {}
        raw_to_id = {raw: interface_ids[raw] for raw in raw_ifaces if raw in interface_ids}
        for line in lines:
            matched_any: list[str] = []
            for event, pattern in patterns.items():
                if pattern.search(line):
                    totals[event] += 1
                    matched_any.append(event)
            if not matched_any:
                continue
            for raw, iid in raw_to_id.items():
                if raw in line:
                    bucket = per_iface.setdefault(
                        iid, {key: 0 for key in patterns}
                    )
                    for event in matched_any:
                        bucket[event] += 1
        return {
            "status": STATUS_AVAILABLE,
            "reason": None,
            "source": source,
            "lines_examined": len(lines),
            "events": totals,
            "per_interface": per_iface,
        }

    def _collect_network(self, system: dict, all_ifaces: list[dict],
                         interface_ids: dict, interface_tokens: dict,
                         adapter_by_bdf: dict) -> dict:
        nm_info = system["network_manager"]
        nm_devices = {
            "status": STATUS_UNAVAILABLE,
            "reason": nm_info.get("reason"),
            "devices": [],
            "connection_methods": {},
        }
        if nm_info["available"]:
            res = self._cmd(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device"])
            if res.ok:
                rows = _parse_terse_table(res.stdout)
                devices = []
                connection_methods: dict[str, dict] = {}
                for fields in rows:
                    if len(fields) < 4:
                        continue
                    raw_dev, dev_type, state, raw_conn = fields[0], fields[1], fields[2], fields[3]
                    if raw_dev == "lo":
                        continue
                    conn_raw = None if raw_conn in ("", "--") else raw_conn
                    conn_token = self.redactor.token("connection", conn_raw) if conn_raw else None
                    dev_token = (
                        interface_tokens.get(raw_dev)
                        or self.redactor.token("iface", raw_dev)
                    )
                    row = {
                        "interface_id": interface_ids.get(raw_dev),
                        "interface": dev_token,
                        "nm_type": dev_type,
                        "state": state,
                        "connection": conn_token,
                        "ipv4_method": "UNKNOWN",
                        "ipv6_method": "UNKNOWN",
                        "ipv4_configuration": "UNKNOWN",
                        "method_status": "UNKNOWN",
                    }
                    if conn_raw and raw_conn not in connection_methods:
                        method_res = run_command(
                            [
                                "nmcli", "-t", "-f", "ipv4.method,ipv6.method",
                                "connection", "show", raw_conn,
                            ]
                        )
                        methods: dict[str, str] = {}
                        if method_res.ok:
                            for line in method_res.stdout.splitlines():
                                if ":" in line:
                                    key, value = line.split(":", 1)
                                    methods[key.strip()] = value.strip()
                            connection_methods[raw_conn] = {
                                "status": STATUS_AVAILABLE,
                                "ipv4_method": methods.get("ipv4.method", "UNKNOWN"),
                                "ipv6_method": methods.get("ipv6.method", "UNKNOWN"),
                                "reason": None,
                            }
                        else:
                            connection_methods[raw_conn] = {
                                "status": STATUS_UNAVAILABLE,
                                "ipv4_method": "UNKNOWN",
                                "ipv6_method": "UNKNOWN",
                                "reason": method_res.reason or "nmcli connection show failed",
                            }
                    if conn_raw:
                        methods = connection_methods.get(raw_conn, {})
                        row["ipv4_method"] = methods.get("ipv4_method", "UNKNOWN")
                        row["ipv6_method"] = methods.get("ipv6_method", "UNKNOWN")
                        row["method_status"] = methods.get("status", STATUS_UNKNOWN)
                        if row["ipv4_method"] == "auto":
                            row["ipv4_configuration"] = "dhcp"
                        elif row["ipv4_method"] == "manual":
                            row["ipv4_configuration"] = "static"
                        elif row["ipv4_method"] == "disabled":
                            row["ipv4_configuration"] = "disabled"
                    devices.append(row)
                nm_devices = {
                    "status": STATUS_AVAILABLE,
                    "reason": None,
                    "devices": devices,
                    "connection_methods": {
                        (self.redactor.token("connection", name) or name): {
                            "status": info["status"],
                            "ipv4_method": info["ipv4_method"],
                            "ipv6_method": info["ipv6_method"],
                            "reason": info["reason"],
                        }
                        for name, info in connection_methods.items()
                    },
                }
            else:
                nm_devices["reason"] = res.reason or "nmcli device query failed"

        routes = {
            "status": STATUS_UNAVAILABLE,
            "reason": None,
            "default_routes": [],
        }
        route_errors = []
        route_ok = False
        for family, flag in (("ipv4", "-4"), ("ipv6", "-6")):
            if not command_exists("ip"):
                route_errors.append("ip command not found")
                break
            res = self._cmd(["ip", "-o", flag, "route", "show", "default"])
            if not res.ok:
                route_errors.append(res.reason or f"ip {flag} route failed")
                continue
            route_ok = True
            for line in res.stdout.splitlines():
                tokens = line.split()
                if not tokens or tokens[0] != "default":
                    continue
                dev = None
                metric = None
                via = None
                proto = None
                src = None
                i = 1
                while i < len(tokens):
                    token = tokens[i]
                    if token in ("dev", "via", "metric", "proto", "src") and i + 1 < len(tokens):
                        value = tokens[i + 1]
                        if token == "dev":
                            dev = value
                        elif token == "metric":
                            metric = _parse_int(value)
                        elif token == "via":
                            via = value
                        elif token == "proto":
                            proto = value
                        elif token == "src":
                            src = value
                        i += 2
                    else:
                        i += 1
                row = {
                    "family": family,
                    "interface_id": interface_ids.get(dev) if dev else None,
                    "interface": (
                        interface_tokens.get(dev)
                        or (self.redactor.token("iface", dev) if dev else None)
                    ),
                    "metric": metric,
                    "protocol": proto if proto else "UNKNOWN",
                    "gateway": self.redactor.token("ip", via) if via else None,
                    "source_address": self.redactor.token("ip", src) if src else None,
                }
                routes["default_routes"].append(row)
        if route_ok:
            routes["status"] = STATUS_AVAILABLE if not route_errors else STATUS_PARTIAL
            routes["reason"] = "; ".join(route_errors) if route_errors else None
        else:
            routes["reason"] = "; ".join(route_errors) or "route query unavailable"

        wired = [
            iface["id"] for iface in all_ifaces if iface.get("type") == "wired"
        ]
        wireless = [
            iface["id"] for iface in all_ifaces if iface.get("type") == "wireless"
        ]
        coexistence = {
            "wired_interface_ids": wired,
            "wireless_interface_ids": wireless,
            "wired_present": bool(wired),
            "wireless_present": bool(wireless),
            "coexistence": bool(wired and wireless),
        }

        # Attach NetworkManager observations to matching interfaces.
        by_iid = {row["interface_id"]: row for row in nm_devices["devices"] if row.get("interface_id")}
        for iface in all_ifaces:
            row = by_iid.get(iface["id"])
            if row:
                iface["network_config"] = {
                    "status": STATUS_AVAILABLE,
                    "network_manager_state": row["state"],
                    "network_manager_type": row["nm_type"],
                    "connection": row["connection"],
                    "ipv4_method": row["ipv4_method"],
                    "ipv6_method": row["ipv6_method"],
                    "ipv4_configuration": row["ipv4_configuration"],
                    "method_status": row["method_status"],
                }
            else:
                iface["network_config"] = {
                    "status": STATUS_UNAVAILABLE if nm_devices["status"] == STATUS_UNAVAILABLE else STATUS_UNKNOWN,
                    "reason": nm_devices["reason"] if nm_devices["status"] == STATUS_UNAVAILABLE else "no NetworkManager device row",
                    "network_manager_state": STATUS_UNKNOWN,
                    "connection": None,
                    "ipv4_method": STATUS_UNKNOWN,
                    "ipv6_method": STATUS_UNKNOWN,
                    "ipv4_configuration": STATUS_UNKNOWN,
                }
        network = {
            "manager": {
                "available": nm_info["available"],
                "version": nm_info["version"],
                "status": nm_info["status"],
            },
            "devices": nm_devices,
            "default_routes": routes,
            "coexistence": coexistence,
        }
        return network

    def collect(self, progress_callback=None) -> dict:
        system = self.collect_system()
        self._notify_progress(
            progress_callback,
            "system information",
            earned=SCAN_STAGE_WEIGHTS["system"],
        )
        discovery = self.bridge.discover()
        self._notify_progress(
            progress_callback,
            "hardware discovery",
            earned=SCAN_STAGE_WEIGHTS["hardware_discovery"],
        )

        adapter_raw_list = sorted(discovery.adapters, key=lambda item: item["bdf"])
        # Interface names and ownership from the shared bridge.
        all_iface_raw: dict[str, str | None] = {}
        for entry in discovery.all_interfaces:
            if entry["name"] == "lo":
                continue
            all_iface_raw[entry["name"]] = entry["owner_bdf"]
        for adapter in adapter_raw_list:
            for iface_entry in adapter["interfaces"]:
                all_iface_raw[iface_entry["name"]] = adapter["bdf"]

        adapter_by_bdf: dict[str, dict] = {}
        for index, adapter in enumerate(adapter_raw_list, 1):
            bdf = adapter["bdf"]
            adapter_by_bdf[bdf] = {
                "id": f"adapter-{index}",
                "raw_bdf": bdf,
                "bdf": self.redactor.token("pci", bdf),
                "discovery": adapter,
            }

        raw_ifaces = sorted(all_iface_raw)
        interface_ids: dict[str, str] = {}
        interface_tokens: dict[str, str] = {}
        for index, raw_name in enumerate(raw_ifaces, 1):
            interface_ids[raw_name] = f"interface-{index}"
            interface_tokens[raw_name] = self.redactor.token("iface", raw_name)

        # Interfaces (all non-loopback) are collected before adapters so that
        # firmware strings can refine hardware variant identification.
        interfaces: list[dict] = []
        interface_weight = SCAN_STAGE_WEIGHTS["interfaces"]
        interface_count = len(raw_ifaces)
        base_weight, remainder = (
            divmod(interface_weight, interface_count) if interface_count else (0, 0)
        )
        for index, raw_name in enumerate(raw_ifaces):
            interfaces.append(
                self._collect_interface(
                    raw_name,
                    all_iface_raw.get(raw_name),
                    adapter_by_bdf,
                    interface_ids,
                    interface_tokens,
                )
            )
            earned = base_weight + (1 if index < remainder else 0)
            self._notify_progress(
                progress_callback,
                f"interface check {interface_ids[raw_name]}",
                earned=earned,
            )
        if not raw_ifaces:
            self._notify_progress(
                progress_callback, "interface checks", earned=interface_weight
            )

        adapters: list[dict] = []
        for raw_adapter in adapter_raw_list:
            bdf = raw_adapter["bdf"]
            info = adapter_by_bdf[bdf]
            dev_prefix = ("sys", "bus", "pci", "devices", bdf)
            vendor = (self.root.read_text(*dev_prefix, "vendor") or "").strip().lower()
            device = (self.root.read_text(*dev_prefix, "device") or "").strip().lower()
            subsystem_vendor = (self.root.read_text(*dev_prefix, "subsystem_vendor") or "").strip().lower()
            subsystem_device = (self.root.read_text(*dev_prefix, "subsystem_device") or "").strip().lower()
            revision = (self.root.read_text(*dev_prefix, "revision") or "").strip().lower() or None
            pci_class = (self.root.read_text(*dev_prefix, "class") or "").strip().lower() or None
            pci_status = STATUS_AVAILABLE if vendor and device else STATUS_PARTIAL

            iface_ids = [
                interface_ids[iface_entry["name"]]
                for iface_entry in raw_adapter["interfaces"]
                if iface_entry["name"] in interface_ids
            ]
            first_iface = next(
                (iface for iface in interfaces if iface["id"] in iface_ids),
                None,
            )
            firmware_value = "UNAVAILABLE"
            driver_info_values: dict = {}
            if first_iface is not None:
                d_info = first_iface.get("nic", {}).get("driver_info", {})
                if d_info.get("status") == STATUS_AVAILABLE:
                    driver_info_values = d_info.get("values", {})
                    firmware_value = driver_info_values.get("firmware_version", "UNAVAILABLE")
            variant = "UNKNOWN"
            if isinstance(firmware_value, str) and re.search(r"rtl8126a", firmware_value, re.I):
                variant = "RTL8126A"
            matches_rtl8126 = vendor == "0x10ec" and device == "0x8126"
            hardware = {
                "status": STATUS_AVAILABLE if matches_rtl8126 else STATUS_UNKNOWN,
                "vendor_name": "Realtek" if vendor == "0x10ec" else STATUS_UNKNOWN,
                "device_name": "RTL8126" if matches_rtl8126 else STATUS_UNKNOWN,
                "variant": variant,
                "reason": None if matches_rtl8126 else "PCI IDs do not match 10ec:8126",
            }
            current_driver = raw_adapter.get("driver") or "none"
            if discovery.status != STATUS_AVAILABLE:
                current_driver = STATUS_UNKNOWN
            driver = {
                "status": STATUS_AVAILABLE if discovery.status == STATUS_AVAILABLE else STATUS_UNAVAILABLE,
                "reason": discovery.reason if discovery.status != STATUS_AVAILABLE else None,
                "current_driver": current_driver,
                "vendor_driver": "r8126",
                "recovery_driver": "r8169",
                "module": self.collect_module("r8126"),
                "recovery_module": self.collect_module("r8169"),
                "firmware": {
                    "status": STATUS_AVAILABLE if firmware_value != "UNAVAILABLE" else STATUS_UNAVAILABLE,
                    "value": firmware_value,
                    "reason": None if firmware_value != "UNAVAILABLE" else "ethtool -i firmware-version unavailable",
                },
                "interface_driver_info": driver_info_values,
            }
            pci_attr = lambda name: (self.root.read_text(*dev_prefix, name) or "").strip()
            pcie_link = {
                "status": STATUS_UNAVAILABLE,
                "reason": "PCIe link sysfs attributes unavailable",
                "current_speed": pci_attr("current_link_speed") or "UNAVAILABLE",
                "max_speed": pci_attr("max_link_speed") or "UNAVAILABLE",
                "current_width": pci_attr("current_link_width") or "UNAVAILABLE",
                "max_width": pci_attr("max_link_width") or "UNAVAILABLE",
            }
            if any(
                pcie_link[key] != "UNAVAILABLE"
                for key in ("current_speed", "max_speed", "current_width", "max_width")
            ):
                pcie_link["status"] = STATUS_AVAILABLE
                pcie_link["reason"] = None
            adapters.append(
                {
                    "id": info["id"],
                    "pci": {
                        "status": pci_status,
                        "bdf": info["bdf"],
                        "vendor_id": vendor or "UNKNOWN",
                        "device_id": device or "UNKNOWN",
                        "subsystem_vendor_id": subsystem_vendor or "UNKNOWN",
                        "subsystem_device_id": subsystem_device or "UNKNOWN",
                        "subsystem_id": (
                            f"{subsystem_vendor}:{subsystem_device}"
                            if subsystem_vendor and subsystem_device else "UNKNOWN"
                        ),
                        "revision": revision if revision is not None else "UNKNOWN",
                        "class": pci_class if pci_class is not None else "UNKNOWN",
                        "pcie_link": pcie_link,
                    },
                    "hardware": hardware,
                    "driver": driver,
                    "interface_ids": iface_ids,
                    "status": STATUS_AVAILABLE if matches_rtl8126 else STATUS_UNKNOWN,
                }
            )

        self._notify_progress(
            progress_callback, "driver and module checks", earned=SCAN_STAGE_WEIGHTS["drivers"]
        )
        tcp = self.collect_tcp()
        self._notify_progress(progress_callback, "TCP settings", earned=SCAN_STAGE_WEIGHTS["tcp"])
        kernel_log = self._collect_kernel_log(raw_ifaces, interface_ids)
        self._notify_progress(progress_callback, "kernel log", earned=SCAN_STAGE_WEIGHTS["kernel_log"])
        network = self._collect_network(
            system, interfaces, interface_ids, interface_tokens, adapter_by_bdf
        )
        self._notify_progress(
            progress_callback, "network and routing", earned=SCAN_STAGE_WEIGHTS["network"]
        )

        detection = {
            "status": discovery.status,
            "reason": discovery.reason,
            "source": "shared common.sh helpers" if discovery.status == STATUS_AVAILABLE else None,
            "rtl8126_adapter_count": len(adapters),
            "interface_count": len(interfaces),
        }

        report = {
            "schema_version": SCHEMA_VERSION,
            "tool": {
                "name": "rtl8126-doctor",
                "version": __version__,
                "mode": "diagnose",
            },
            "generated_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "privacy": {
                "redacted": not self.include_sensitive,
                "include_sensitive": self.include_sensitive,
                "credentials_collected": False,
            },
            "detection": detection,
            "system": system,
            "adapters": adapters,
            "interfaces": interfaces,
            "network": network,
            "tcp": tcp,
            "kernel_log": kernel_log,
            "measurements": {
                "throughput": {
                    "status": "NOT_PERFORMED",
                    "reason": "Diagnostic mode does not generate network traffic or run benchmarks.",
                },
                "latency": {"status": "NOT_PERFORMED", "reason": "No benchmark traffic was generated."},
                "packet_loss": {"status": "NOT_PERFORMED", "reason": "No benchmark traffic was generated."},
                "stability": {
                    "status": STATUS_PARTIAL,
                    "reason": "Kernel-log events are observational only; no controlled stability test was run.",
                },
                "cpu_interrupt_bottleneck": {
                    "status": "NOT_PERFORMED",
                    "reason": "Queue/IRQ layout is reported, but no CPU or interrupt load measurement was performed.",
                },
            },
        }
        return self.redactor.structure(report)


def _verify_schema_and_wrapper(report: dict) -> tuple[bool, str]:
    tool = report.get("tool")
    privacy = report.get("privacy")
    if not isinstance(tool, dict) or tool.get("name") != "rtl8126-doctor":
        return False, "tool metadata is missing or has the wrong name"
    if tool.get("mode") != "diagnose" or not isinstance(tool.get("version"), str):
        return False, "tool mode/version metadata is inconsistent"
    if report.get("schema_version") != SCHEMA_VERSION:
        return False, "schema_version does not match the report schema"
    if not isinstance(report.get("generated_at"), str) or not report.get("generated_at"):
        return False, "generated_at is missing"
    if not isinstance(privacy, dict) or privacy.get("credentials_collected") is not False:
        return False, "privacy wrapper is missing or claims credential collection"
    if not isinstance(privacy.get("redacted"), bool) or not isinstance(privacy.get("include_sensitive"), bool):
        return False, "privacy flags are not boolean"
    return True, "schema, tool, timestamp and privacy wrapper are consistent"


def _verify_required_sections(report: dict) -> tuple[bool, str]:
    expected = {
        "detection": dict,
        "system": dict,
        "adapters": list,
        "interfaces": list,
        "network": dict,
        "tcp": dict,
        "kernel_log": dict,
        "findings": list,
        "assessment": dict,
        "measurements": dict,
    }
    missing = []
    wrong = []
    for key, expected_type in expected.items():
        if key not in report:
            missing.append(key)
        elif not isinstance(report[key], expected_type):
            wrong.append(key)
    if missing or wrong:
        return False, f"missing sections={missing}; wrong types={wrong}"
    return True, "all required diagnostic report sections are present"


def _verify_detection_and_counts(report: dict) -> tuple[bool, str]:
    detection = report["detection"]
    adapters = report["adapters"]
    interfaces = report["interfaces"]
    if not isinstance(detection.get("status"), str):
        return False, "detection status is missing"
    if detection.get("rtl8126_adapter_count") != len(adapters):
        return False, "detection adapter count does not match adapter list"
    if detection.get("interface_count") != len(interfaces):
        return False, "detection interface count does not match interface list"
    return True, "detection status and hardware counts match collected lists"


def _verify_adapter_interface_references(report: dict) -> tuple[bool, str]:
    adapters = report["adapters"]
    interfaces = report["interfaces"]
    interface_ids = [item.get("id") for item in interfaces if isinstance(item, dict)]
    if len(interface_ids) != len(interfaces) or len(set(interface_ids)) != len(interface_ids):
        return False, "interface ids are missing or not unique"
    adapter_ids = [item.get("id") for item in adapters if isinstance(item, dict)]
    if len(adapter_ids) != len(adapters) or len(set(adapter_ids)) != len(adapter_ids):
        return False, "adapter ids are missing or not unique"
    known_interfaces = set(interface_ids)
    for adapter in adapters:
        if not isinstance(adapter, dict) or not isinstance(adapter.get("pci"), dict):
            return False, "adapter entry lacks PCI metadata"
        for iid in adapter.get("interface_ids", []):
            if iid not in known_interfaces:
                return False, f"adapter references unknown interface {iid!r}"
    known_adapters = set(adapter_ids)
    for interface in interfaces:
        if not isinstance(interface, dict):
            return False, "interface entry is not an object"
        if not isinstance(interface.get("qdisc"), dict) or not isinstance(interface.get("operational"), dict):
            return False, "interface entry lacks qdisc or operational state"
        aid = interface.get("adapter_id")
        if aid is not None and aid not in known_adapters:
            return False, f"interface references unknown adapter {aid!r}"
    for index, finding in enumerate(report.get("findings", [])):
        if not isinstance(finding, dict):
            continue
        aid = finding.get("adapter_id")
        if aid is not None and aid not in known_adapters:
            return False, f"finding {index} references unknown adapter {aid!r}"
        iid = finding.get("interface_id")
        if iid is not None and iid not in known_interfaces:
            return False, f"finding {index} references unknown interface {iid!r}"
    return True, "adapter/interface ids and references are internally consistent"


def _verify_network_references(report: dict) -> tuple[bool, str]:
    network = report["network"]
    for key in ("manager", "devices", "default_routes", "coexistence"):
        if key not in network:
            return False, f"network section missing {key}"
    if not isinstance(network.get("manager"), dict) or not isinstance(network.get("coexistence"), dict):
        return False, "network manager/coexistence block has wrong type"
    if not isinstance(network.get("devices"), dict) or not isinstance(network.get("default_routes"), dict):
        return False, "network devices/routes block has wrong type"
    known_interfaces = {
        item.get("id") for item in report["interfaces"] if isinstance(item, dict)
    }
    for row in network.get("devices", {}).get("devices", []):
        if not isinstance(row, dict):
            return False, "NetworkManager device row is not an object"
        iid = row.get("interface_id")
        if iid is not None and iid not in known_interfaces:
            return False, f"NetworkManager row references unknown interface {iid!r}"
    for row in network.get("default_routes", {}).get("default_routes", []):
        if not isinstance(row, dict) or "family" not in row or "metric" not in row:
            return False, "default route row is incomplete"
    return True, "network manager, route and reference structures are complete"


def _verify_tcp_log_and_measurements(report: dict) -> tuple[bool, str]:
    if not isinstance(report["tcp"].get("status"), str):
        return False, "TCP section has no status"
    if not isinstance(report["kernel_log"].get("status"), str):
        return False, "kernel log section has no status"
    measurements = report["measurements"]
    for key in ("throughput", "latency", "packet_loss", "stability", "cpu_interrupt_bottleneck"):
        block = measurements.get(key)
        if not isinstance(block, dict) or not isinstance(block.get("status"), str):
            return False, f"measurement block {key!r} is missing status"
    return True, "TCP, kernel-log and measurement sections are structurally complete"


def _verify_findings_schema(report: dict) -> tuple[bool, str]:
    findings = report["findings"]
    required = (
        "rule_id", "title", "category", "severity", "evidence",
        "explanation", "confidence", "status", "next_step",
    )
    for index, finding in enumerate(findings):
        if not isinstance(finding, dict):
            return False, f"finding {index} is not an object"
        for key in required:
            if key not in finding:
                return False, f"finding {index} missing {key}"
        for key in ("rule_id", "title", "category", "explanation", "next_step"):
            if not isinstance(finding.get(key), str):
                return False, f"finding {index} {key} is not a string"
        if finding.get("severity") not in ("critical", "warning", "info"):
            return False, f"finding {index} has invalid severity"
        if finding.get("status") not in ("confirmed", "suspected"):
            return False, f"finding {index} has invalid status"
        if finding.get("confidence") not in ("high", "medium", "low"):
            return False, f"finding {index} has invalid confidence"
        evidence = finding.get("evidence")
        if not isinstance(evidence, list) or not all(isinstance(item, str) for item in evidence):
            return False, f"finding {index} evidence is not a string list"
        for key in ("adapter_id", "interface_id"):
            if key in finding and finding[key] is not None and not isinstance(finding[key], str):
                return False, f"finding {index} {key} is not a string or null"
        if "suspected_bottleneck" in finding and not isinstance(
            finding["suspected_bottleneck"], bool
        ):
            return False, f"finding {index} suspected_bottleneck is not a boolean"
    return True, "finding records satisfy the report schema"


def _verify_assessment_summary(report: dict) -> tuple[bool, str]:
    findings = report["findings"]
    assessment = report["assessment"]
    summary = assessment.get("summary")
    if not isinstance(summary, dict):
        return False, "assessment summary is missing"
    if summary.get("rtl8126_adapters") != len(report.get("adapters", [])):
        return False, "assessment adapter count does not match adapters"
    if summary.get("interfaces") != len(report.get("interfaces", [])):
        return False, "assessment interface count does not match interfaces"
    if summary.get("findings_total") != len(findings):
        return False, "assessment findings_total does not match findings"
    severity_counts = {"critical": 0, "warning": 0, "info": 0}
    for finding in findings:
        severity = finding.get("severity")
        if severity in severity_counts:
            severity_counts[severity] += 1
    if summary.get("severity_counts") != severity_counts:
        return False, "assessment severity counts do not match findings"
    if summary.get("confirmed_count") != sum(1 for f in findings if f.get("status") == "confirmed"):
        return False, "assessment confirmed count does not match findings"
    if summary.get("suspected_count") != sum(1 for f in findings if f.get("status") == "suspected"):
        return False, "assessment suspected count does not match findings"
    return True, "assessment summary matches the collected findings"


def _verify_serialization_and_privacy(report: dict) -> tuple[bool, str]:
    try:
        encoded = json.dumps(report, sort_keys=True, allow_nan=False)
        decoded = json.loads(encoded)
    except (TypeError, ValueError) as exc:
        return False, f"report is not strict JSON serializable: {exc}"
    if decoded != report:
        return False, "JSON round-trip changed report content"
    for value in _walk_values(report):
        if isinstance(value, float) and not math.isfinite(value):
            return False, "report contains a non-finite number"
    privacy = report.get("privacy", {})
    if privacy.get("include_sensitive") is True and privacy.get("redacted") is not False:
        return False, "sensitive privacy flags are inconsistent"
    if privacy.get("include_sensitive") is False and privacy.get("redacted") is not True:
        return False, "redacted privacy flags are inconsistent"
    return True, "strict JSON round-trip, numeric validity and privacy flags pass"


def _verify_assessment_and_serialization(report: dict) -> tuple[bool, str]:
    ok, detail = _verify_assessment_summary(report)
    if not ok:
        return False, detail
    return _verify_serialization_and_privacy(report)


def _walk_values(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _walk_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_values(item)
    else:
        yield value


_REPORT_VERIFICATION_CHECKS = (
    ("schema_wrapper", "schema and privacy wrapper", _verify_schema_and_wrapper),
    ("required_sections", "required report sections", _verify_required_sections),
    ("detection_counts", "detection and section counts", _verify_detection_and_counts),
    ("adapter_references", "adapter and interface references", _verify_adapter_interface_references),
    ("network_references", "network and route references", _verify_network_references),
    ("tcp_log_measurements", "TCP, log and measurement completeness", _verify_tcp_log_and_measurements),
    ("findings_schema", "finding record schema", _verify_findings_schema),
    (
        "assessment_serialization",
        "assessment consistency and JSON/privacy checks",
        _verify_assessment_and_serialization,
    ),
)
assert len(_REPORT_VERIFICATION_CHECKS) == VERIFICATION_CHECK_COUNT


def verify_diagnostic_report(report: dict, progress_callback=None) -> dict:
    """Run genuine read-only structural/consistency checks on the report."""
    checks = list(_REPORT_VERIFICATION_CHECKS)
    total = len(checks)
    results = []
    for index, (check_id, label, func) in enumerate(checks, 1):
        try:
            ok, detail = func(report)
        except Exception as exc:
            ok, detail = False, f"verification check raised {type(exc).__name__}: {exc}"
        ok = bool(ok)
        results.append(
            {
                "id": check_id,
                "label": label,
                "ok": ok,
                "detail": detail,
            }
        )
        Collector._notify_progress(
            progress_callback,
            label,
            phase="verify",
            earned=1 if ok else 0,
            total=total,
            ok=ok,
            check_id=check_id,
            detail=detail,
        )
    failures = [
        f"{item['label']}: {item['detail']}" for item in results if not item["ok"]
    ]
    return {
        "ok": not failures,
        "total": total,
        "passed": sum(1 for item in results if item["ok"]),
        "checks": results,
        "failures": failures,
    }


def collect_diagnostic_report(root: DoctorRoot, redactor: Redactor,
                              include_sensitive: bool = False,
                              progress_callback=None,
                              verification_callback=None,
                              run_verification: bool = True) -> dict:
    """Run the existing read-only diagnosis pipeline with optional progress."""
    collector = Collector(root, redactor, include_sensitive=include_sensitive)
    report = collector.collect(progress_callback=progress_callback)
    from .interpret import interpret
    findings, assessment = interpret(report)
    report["findings"] = findings
    report["assessment"] = assessment
    report = redactor.structure(report)
    Collector._notify_progress(
        progress_callback, "diagnostic report", earned=SCAN_STAGE_WEIGHTS["report"]
    )
    if run_verification:
        verification = verify_diagnostic_report(report, progress_callback=progress_callback)
        if verification_callback is not None:
            verification_callback(verification)
    return report
