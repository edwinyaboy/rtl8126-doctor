#!/usr/bin/env python3
"""Fixture-based regression tests for rtl8126-doctor (no live hardware)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parent.parent
DOCTOR = REPO / "rtl8126-doctor"

FAKE_COMMAND = r'''#!/usr/bin/env python3
import json, os, sys
name = os.path.basename(sys.argv[0])
args = " ".join(sys.argv[1:])
with open(os.environ["DOCTOR_FAKE_COMMANDS"], encoding="utf-8") as fh:
    data = json.load(fh)
spec = data.get(name)
if spec is None:
    sys.stderr.write(f"fake {name}: command mapping missing\n")
    sys.exit(127)
entry = None
if isinstance(spec, dict):
    if args in spec:
        entry = spec[args]
    elif "*" in spec:
        entry = spec["*"]
else:
    entry = spec
if entry is None:
    sys.stderr.write(f"fake {name}: unsupported arguments: {args}\n")
    sys.exit(1)
if isinstance(entry, str):
    out, err, rc = entry, "", 0
elif isinstance(entry, list):
    out, err, rc = "\n".join(entry) + ("\n" if entry else ""), "", 0
else:
    out = entry.get("stdout", "")
    err = entry.get("stderr", "")
    rc = int(entry.get("rc", 0))
sys.stdout.write(out)
sys.stderr.write(err)
raise SystemExit(rc)
'''

DEFAULT_OS_RELEASE = """NAME="CachyOS Linux"
PRETTY_NAME="CachyOS Linux"
ID=cachyos
ID_LIKE=arch
VERSION_ID=rolling
"""

DEFAULT_MODINFO = {
    "r8126": """filename: /lib/modules/6.12.0-fixture/updates/dkms/r8126.ko.zst
version: 10.018.00
description: Realtek RTL8125/RTL8126 vendor driver
license: GPL
srcversion: FIXTURE8126
vermagic: 6.12.0-fixture SMP preempt mod_unload
""",
    "r8169": """filename: /lib/modules/6.12.0-fixture/kernel/drivers/net/ethernet/realtek/r8169.ko.zst
version: 6.12.0
description: RealTek RTL-8169 Gigabit Ethernet driver
license: GPL
srcversion: FIXTURE8169
""",
    "tcp_bbr": """filename: /lib/modules/6.12.0-fixture/kernel/net/ipv4/tcp_bbr.ko.zst
version: 1.0
description: TCP BBR congestion control
license: GPL
""",
}

ETHTOOL_LINK_DEFAULT = """Settings for {iface}:
Speed: {speed}Mb/s
Duplex: {duplex}
Auto-negotiation: {autoneg}
Port: Twisted Pair
Link detected: {detected}
Supported link modes: {supported}
Advertised link modes: {supported}
Link partner advertised link modes: {partner}
Link partner advertised pause frame use: Symmetric
Link partner advertised auto-negotiation: Yes
"""

ETHTOOL_CHANNELS_DEFAULT = """Channel parameters for {iface}:
Pre-set maximums:
RX:             4
TX:             4
Other:          n/a
Combined:       4
Current hardware settings:
RX:             {rx}
TX:             {tx}
Other:          n/a
Combined:       {combined}
"""

ETHTOOL_RING_DEFAULT = """Ring parameters for {iface}:
Pre-set maximums:
RX:             4096
TX:             4096
Current hardware settings:
RX:             1024
TX:             1024
"""

ETHTOOL_COALESCE_DEFAULT = """Coalesce parameters for {iface}:
Adaptive RX: on  TX: on
rx-usecs: 50
tx-usecs: 50
"""

ETHTOOL_PAUSE_DEFAULT = """Pause parameters for {iface}:
Autonegotiate: on
RX: on
TX: on
"""

ETHTOOL_OFFLOADS_DEFAULT = """Features for {iface}:
tcp-segmentation-offload: on
generic-segmentation-offload: on
rx-checksumming: on
tx-checksumming: on
scatter-gather: on
"""

ETHTOOL_STATS_DEFAULT = """NIC statistics for {iface}:
rx_packets: 100
tx_packets: 100
rx_errors: 0
"""


class DoctorFixture:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rtl8126-doctor-test-"))
        self.root = self.tmp / "root"
        self.bin = self.tmp / "bin"
        self.root.mkdir()
        self.bin.mkdir()
        self.commands: dict[str, object] = {}
        self.cmd_file = self.tmp / "commands.json"
        self.user = "fixtureuser"
        self.home = "/home/fixtureuser"
        self._baseline_symlinks()
        self._base_filesystem()
        self.add_fake_command("uname")
        self.commands["uname"] = {
            "-r": "6.12.0-fixture\n",
            "-m": "x86_64\n",
            "-v": "#1 SMP PREEMPT fixture\n",
        }
        self.add_fake_command("modinfo")
        self.commands["modinfo"] = dict(DEFAULT_MODINFO)
        self.write_root("proc/sys/net/ipv4/tcp_congestion_control", "cubic\n")
        self.write_root("proc/sys/net/ipv4/tcp_available_congestion_control", "reno cubic\n")
        self.write_root("proc/sys/net/ipv4/tcp_ecn", "2\n")
        self.write_root("proc/sys/net/ipv4/tcp_rmem", "4096 87380 6291456\n")
        self.write_root("proc/sys/net/ipv4/tcp_wmem", "4096 16384 4194304\n")
        self.write_root("proc/sys/net/ipv4/tcp_mtu_probing", "0\n")
        self.write_root("proc/sys/net/ipv4/tcp_window_scaling", "1\n")
        self.write_root("proc/sys/net/ipv4/tcp_sack", "1\n")
        self.write_root("proc/sys/net/ipv4/tcp_timestamps", "1\n")
        self.write_root("proc/sys/net/ipv4/tcp_slow_start_after_idle", "1\n")
        self.write_root("proc/sys/net/core/default_qdisc", "fq_codel\n")
        self.write_root("proc/sys/net/core/rmem_max", "212992\n")
        self.write_root("proc/sys/net/core/wmem_max", "212992\n")
        self.write_root("proc/sys/kernel/hostname", "fixture-host\n")
        self.write_root("proc/version", "Linux version 6.12.0-fixture (builder@fixture-host) #1 SMP PREEMPT\n")

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _baseline_symlinks(self):
        for name in ("bash", "readlink", "tr", "basename", "awk"):
            target = shutil.which(name)
            if target:
                os.symlink(os.path.realpath(target), self.bin / name)
        python_target = os.path.realpath(sys.executable)
        os.symlink(python_target, self.bin / "python3")

    def _base_filesystem(self):
        self.mkdir_root("sys/module")
        self.mkdir_root("sys/bus/pci/devices")
        self.mkdir_root("sys/bus/pci/drivers")
        self.mkdir_root("sys/class/net")
        self.mkdir_root("proc/sys/net/ipv4")
        self.mkdir_root("proc/sys/net/core")
        self.mkdir_root("etc")
        self.mkdir_root("lib/modules/6.12.0-fixture")
        self.write_root("etc/os-release", DEFAULT_OS_RELEASE)
        self.write_root("lib/modules/6.12.0-fixture/build", "")

    def write_root(self, rel: str, content: str):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def mkdir_root(self, rel: str):
        (self.root / rel).mkdir(parents=True, exist_ok=True)

    def add_fake_command(self, name: str):
        script = self.bin / name
        script.write_text(FAKE_COMMAND, encoding="utf-8")
        script.chmod(0o755)
        self.commands.setdefault(name, {})

    def remove_fake_command(self, name: str):
        path = self.bin / name
        if path.exists():
            path.unlink()
        self.commands.pop(name, None)

    def set_command(self, name: str, mapping):
        if not (self.bin / name).exists():
            self.add_fake_command(name)
        self.commands[name] = mapping

    def set_default_ethtool(self, iface: str, *, driver: str, bdf: str,
                            rx: int = 4, tx: int = 4, speed: str = "5000",
                            duplex: str = "Full", autoneg: str = "on",
                            detected: str = "yes",
                            supported: str | None = None,
                            partner: str | None = None,
                            firmware: str = "rtl8126a-2_0.0.2 02/01/24"):
        if "ethtool" not in self.commands:
            self.add_fake_command("ethtool")
        supported_text = supported if supported is not None else (
            "\n\t\t\t\t1000baseT/Full\n\t\t\t\t2500baseT/Full\n\t\t\t\t5000baseT/Full"
        )
        partner_text = partner if partner is not None else supported_text
        combined = rx if rx == tx else 0
        self.commands["ethtool"].update(
            {
                iface: ETHTOOL_LINK_DEFAULT.format(
                    iface=iface, speed=speed, duplex=duplex, autoneg=autoneg,
                    detected=detected, supported=supported_text, partner=partner_text,
                ),
                f"-i {iface}": (
                    f"driver: {driver}\nversion: 10.018.00\n"
                    f"firmware-version: {firmware}\nbus-info: {bdf}\n"
                ),
                f"-l {iface}": ETHTOOL_CHANNELS_DEFAULT.format(
                    iface=iface, rx=rx, tx=tx, combined=combined
                ),
                f"-g {iface}": ETHTOOL_RING_DEFAULT.format(iface=iface),
                f"-c {iface}": ETHTOOL_COALESCE_DEFAULT.format(iface=iface),
                f"-a {iface}": ETHTOOL_PAUSE_DEFAULT.format(iface=iface),
                f"-k {iface}": ETHTOOL_OFFLOADS_DEFAULT.format(iface=iface),
                f"-S {iface}": ETHTOOL_STATS_DEFAULT.format(iface=iface),
            }
        )

    def set_ethtool(self, iface: str, flag: str | None, output: str):
        if "ethtool" not in self.commands:
            self.add_fake_command("ethtool")
        key = iface if flag is None else f"{flag} {iface}"
        self.commands["ethtool"][key] = output

    def add_interface(self, name: str, *, owner_bdf: str | None = None, wireless: bool = False,
                      operstate: str = "up", carrier: str = "1", mtu: str = "1500",
                      mac: str = "02:00:00:00:00:01", rx_queues: int = 4, tx_queues: int = 4,
                      stats: dict[str, int] | None = None, create_device_dir: bool = True):
        iface_dir = self.root / "sys" / "class" / "net" / name
        iface_dir.mkdir(parents=True, exist_ok=True)
        self.write_root(f"sys/class/net/{name}/operstate", f"{operstate}\n")
        self.write_root(f"sys/class/net/{name}/carrier", f"{carrier}\n")
        self.write_root(f"sys/class/net/{name}/mtu", f"{mtu}\n")
        self.write_root(f"sys/class/net/{name}/type", "1\n")
        self.write_root(f"sys/class/net/{name}/address", f"{mac}\n")
        if wireless:
            self.mkdir_root(f"sys/class/net/{name}/wireless")
        if owner_bdf:
            dev_dir = self.root / "sys" / "bus" / "pci" / "devices" / owner_bdf
            (dev_dir / "net" / name).mkdir(parents=True, exist_ok=True)
            if create_device_dir:
                if (iface_dir / "device").is_symlink() or (iface_dir / "device").exists():
                    (iface_dir / "device").unlink()
                os.symlink(str(dev_dir), iface_dir / "device")
            self.mkdir_root(f"sys/bus/pci/devices/{owner_bdf}/msi_irqs")
            for index in range(max(rx_queues, tx_queues)):
                self.write_root(
                    f"sys/bus/pci/devices/{owner_bdf}/msi_irqs/{128 + index}", ""
                )
        stats = stats or {}
        for idx in range(rx_queues):
            qdir = self.root / "sys" / "class" / "net" / name / "queues" / f"rx-{idx}"
            qdir.mkdir(parents=True, exist_ok=True)
            (qdir / "rps_cpus").write_text(f"{1 << idx:x}\n", encoding="utf-8")
            (qdir / "rps_flow_cnt").write_text("0\n", encoding="utf-8")
        for idx in range(tx_queues):
            (self.root / "sys" / "class" / "net" / name / "queues" / f"tx-{idx}").mkdir(
                parents=True, exist_ok=True
            )
        stat_keys = [
            "rx_bytes", "tx_bytes", "rx_packets", "tx_packets", "rx_errors", "tx_errors",
            "rx_dropped", "tx_dropped", "rx_crc_errors", "rx_fifo_errors", "tx_fifo_errors",
            "rx_missed_errors", "rx_over_errors", "rx_length_errors", "rx_frame_errors",
            "collisions", "tx_aborted_errors", "tx_carrier_errors", "rx_nohandler",
        ]
        for key in stat_keys:
            self.write_root(
                f"sys/class/net/{name}/statistics/{key}", f"{stats.get(key, 0)}\n"
            )

    def add_adapter(self, bdf: str, *, iface: str | None = "eth0", driver: str | None = "r8169",
                    vendor: str = "0x10ec", device: str = "0x8126",
                    subsystem_vendor: str = "0x10ec", subsystem_device: str = "0x8126",
                    revision: str = "0x01", rx_queues: int = 4, tx_queues: int = 4,
                    firmware: str = "rtl8126a-2_0.0.2 02/01/24",
                    speed: str = "5000", duplex: str = "Full", autoneg: str = "on",
                    detected: str = "yes", supported: str | None = None,
                    partner: str | None = None,
                    pcie_link: dict[str, str] | None = None, **iface_kwargs):
        dev_dir = self.root / "sys" / "bus" / "pci" / "devices" / bdf
        dev_dir.mkdir(parents=True, exist_ok=True)
        for key, value in (
            ("vendor", vendor), ("device", device),
            ("subsystem_vendor", subsystem_vendor), ("subsystem_device", subsystem_device),
            ("revision", revision), ("class", "0x020000"),
        ):
            (dev_dir / key).write_text(f"{value}\n", encoding="utf-8")
        link_attrs = {
            "current_link_speed": "16.0 GT/s PCIe",
            "max_link_speed": "16.0 GT/s PCIe",
            "current_link_width": "4",
            "max_link_width": "4",
        }
        if pcie_link:
            link_attrs.update(pcie_link)
        for key, value in link_attrs.items():
            if value is not None:
                (dev_dir / key).write_text(f"{value}\n", encoding="utf-8")
        if driver:
            drv_dir = self.root / "sys" / "bus" / "pci" / "drivers" / driver
            drv_dir.mkdir(parents=True, exist_ok=True)
            (drv_dir / "bind").write_text("", encoding="utf-8")
            link = dev_dir / "driver"
            if link.is_symlink() or link.exists():
                link.unlink()
            os.symlink(str(drv_dir), link)
        if iface:
            self.add_interface(
                iface, owner_bdf=bdf, rx_queues=rx_queues, tx_queues=tx_queues,
                **iface_kwargs,
            )
            self.set_default_ethtool(
                iface, driver=driver or "none", bdf=bdf, rx=rx_queues, tx=tx_queues,
                firmware=firmware, speed=speed, duplex=duplex, autoneg=autoneg,
                detected=detected, supported=supported, partner=partner,
            )
        return dev_dir

    def set_qdisc(self, iface: str, qdisc_text: str):
        if "tc" not in self.commands:
            self.add_fake_command("tc")
        self.commands["tc"] = {f"-s -d qdisc show dev {iface}": qdisc_text}

    def set_nmcli(self, devices_lines: list[str], methods: dict[str, str] | None = None,
                  version: str = "1.50.0"):
        self.set_command(
            "nmcli",
            {
                "--version": f"nmcli tool, version {version}\n",
                "-t -f DEVICE,TYPE,STATE,CONNECTION device": "\n".join(devices_lines) + "\n",
            },
        )
        for connection, method_output in (methods or {}).items():
            self.commands["nmcli"][
                f"-t -f ipv4.method,ipv6.method connection show {connection}"
            ] = method_output

    def set_routes(self, v4: list[str] | None = None, v6: list[str] | None = None):
        self.set_command(
            "ip",
            {
                "-o -4 route show default": "\n".join(v4 or []) + ("\n" if v4 else ""),
                "-o -6 route show default": "\n".join(v6 or []) + ("\n" if v6 else ""),
            },
        )

    def set_kernel_log(self, lines: list[str]):
        self.set_command(
            "journalctl",
            {"-k -b -n 500 --no-pager": "\n".join(lines) + ("\n" if lines else "")},
        )

    def set_module_loaded(self, name: str, loaded: bool):
        mod_dir = self.root / "sys" / "module" / name
        if loaded:
            mod_dir.mkdir(parents=True, exist_ok=True)
        elif mod_dir.exists():
            shutil.rmtree(mod_dir)

    def run(self, *args: str, include_sensitive: bool = False, env_extra: dict | None = None):
        self.cmd_file.write_text(json.dumps(self.commands), encoding="utf-8")
        env = {
            "PATH": str(self.bin),
            "RTL8126_DOCTOR_ROOT": str(self.root),
            "DOCTOR_FAKE_COMMANDS": str(self.cmd_file),
            "USER": self.user,
            "LOGNAME": self.user,
            "HOME": self.home,
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if env_extra:
            env.update(env_extra)
        argv = [str(DOCTOR), *args]
        if include_sensitive and args and args[0] == "diagnose" and "--include-sensitive" not in args:
            argv.append("--include-sensitive")
        return subprocess.run(argv, env=env, capture_output=True, text=True, check=False)

    def diagnose_json(self, include_sensitive: bool = False) -> dict:
        proc = self.run("diagnose", "--json", include_sensitive=include_sensitive)
        if proc.returncode != 0:
            raise AssertionError(f"doctor failed rc={proc.returncode}: {proc.stderr}\n{proc.stdout}")
        return json.loads(proc.stdout)


def finding_rules(report: dict) -> set[str]:
    return {item["rule_id"] for item in report.get("findings", [])}


def adapter_report(report: dict) -> dict:
    assert report["adapters"], "expected at least one adapter"
    return report["adapters"][0]


def interface_report(report: dict, index: int = 0) -> dict:
    assert report["interfaces"], "expected at least one interface"
    return report["interfaces"][index]


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.fx = DoctorFixture()

    def tearDown(self):
        self.fx.cleanup()

    def test_rtl8126a_identification_and_schema(self):
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8126")
        report = self.fx.diagnose_json()
        self.assertEqual(report["schema_version"], "1.0")
        self.assertEqual(report["tool"]["name"], "rtl8126-doctor")
        self.assertEqual(report["tool"]["mode"], "diagnose")
        self.assertFalse(report["privacy"]["include_sensitive"])
        self.assertTrue(report["privacy"]["redacted"])
        adapter = adapter_report(report)
        self.assertEqual(adapter["pci"]["vendor_id"], "0x10ec")
        self.assertEqual(adapter["pci"]["device_id"], "0x8126")
        self.assertEqual(adapter["pci"]["subsystem_vendor_id"], "0x10ec")
        self.assertEqual(adapter["pci"]["subsystem_device_id"], "0x8126")
        self.assertEqual(adapter["pci"]["revision"], "0x01")
        self.assertEqual(adapter["pci"]["pcie_link"]["status"], "AVAILABLE")
        self.assertEqual(adapter["pci"]["pcie_link"]["current_speed"], "16.0 GT/s PCIe")
        self.assertEqual(adapter["pci"]["pcie_link"]["current_width"], "4")
        self.assertEqual(adapter["hardware"]["device_name"], "RTL8126")
        self.assertEqual(adapter["hardware"]["variant"], "RTL8126A")
        self.assertEqual(adapter["driver"]["current_driver"], "r8126")
        module = adapter["driver"]["module"]
        self.assertEqual(module["status"], "AVAILABLE")
        self.assertEqual(module["version"], "10.018.00")
        self.assertEqual(module["origin"], "dkms")
        self.assertEqual(module["filename"], "/lib/modules/6.12.0-fixture/updates/dkms/r8126.ko.zst")
        iface = interface_report(report)
        self.assertTrue(iface["is_rtl8126"])
        self.assertEqual(iface["link"]["status"], "AVAILABLE")
        self.assertEqual(iface["link"]["speed_mbps"], 5000)
        self.assertEqual(iface["link"]["autoneg"], "on")
        self.assertEqual(iface["operational"]["carrier"], True)
        self.assertEqual(iface["statistics"]["values"]["rx_errors"], 0)
        self.assertEqual(iface["nic"]["queues"]["rx"], 4)
        self.assertEqual(iface["nic"]["queues"]["tx"], 4)
        self.assertEqual(iface["nic"]["offloads"]["status"], "AVAILABLE")
        self.assertEqual(iface["qdisc"]["status"], "UNAVAILABLE")
        self.assertEqual(report["tcp"]["congestion_control"], "cubic")
        self.assertEqual(report["measurements"]["throughput"]["status"], "NOT_PERFORMED")
        # Required schema keys and finding field types.
        for key in (
            "generated_at", "detection", "system", "adapters", "interfaces",
            "network", "tcp", "kernel_log", "findings", "assessment", "measurements",
        ):
            self.assertIn(key, report)
        for finding in report["findings"]:
            for key in (
                "rule_id", "title", "category", "severity", "evidence", "explanation",
                "confidence", "status", "next_step",
            ):
                self.assertIn(key, finding)
            self.assertIn(finding["severity"], ("critical", "warning", "info"))
            self.assertIn(finding["status"], ("confirmed", "suspected"))
            self.assertIsInstance(finding["evidence"], list)
            self.assertTrue(finding["next_step"])

    def test_different_subsystem_ids_and_privacy_default(self):
        self.fx.user = "alice"
        self.fx.home = "/home/alice"
        self.fx.write_root("proc/sys/kernel/hostname", "fixture-host\n")
        self.fx.write_root(
            "proc/version",
            "Linux version 6.12.0-fixture (alice@fixture-host) #1 /home/alice/build\n",
        )
        self.fx.add_adapter(
            "0000:02:00.0", iface="lan9", driver="r8169",
            subsystem_vendor="0x10ec", subsystem_device="0x8127", revision="0x02",
            mac="02:aa:bb:cc:dd:ee",
        )
        self.fx.add_interface("wlp9s0", wireless=True, mac="02:11:22:33:44:55")
        self.fx.set_nmcli(
            ["lan9:802-3-ethernet:connected:Corp Secret SSID", "wlp9s0:wifi:connected:Corp Secret SSID"],
            methods={
                "Corp Secret SSID": "ipv4.method:auto\nipv6.method:auto\n",
            },
        )
        self.fx.set_routes(v4=["default via 192.0.2.1 dev lan9 proto dhcp src 192.0.2.10 metric 100"])
        self.fx.set_kernel_log([
            "r8169 0000:02:00.0 lan9: NETDEV WATCHDOG: transmit queue 0 timed out 5004 ms",
        ])
        proc = self.fx.run("diagnose", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        raw_text = proc.stdout
        for sensitive in (
            "0000:02:00.0", "lan9", "wlp9s0", "02:aa:bb:cc:dd:ee",
            "192.0.2.1", "192.0.2.10", "Corp Secret SSID", "fixture-host",
            "alice", "/home/alice", "02:11:22:33:44:55",
        ):
            self.assertNotIn(sensitive, raw_text, f"privacy leak: {sensitive}")
        report = json.loads(raw_text)
        adapter = adapter_report(report)
        self.assertEqual(adapter["pci"]["subsystem_id"], "0x10ec:0x8127")
        self.assertEqual(adapter["pci"]["revision"], "0x02")
        self.assertEqual(adapter["pci"]["bdf"], "<redacted-pci-1>")
        iface = next(item for item in report["interfaces"] if item["name"] == "<redacted-iface-1>")
        self.assertEqual(iface["mac_address"], "<redacted-mac-1>")
        self.assertEqual(iface["network_config"]["ipv4_configuration"], "dhcp")
        self.assertEqual(report["system"]["hostname"]["value"], "<redacted-hostname>")
        self.assertIn("log.tx_timeout_or_watchdog", finding_rules(report))
        self.assertNotIn("alice", report["system"]["kernel"]["build"])
        self.assertNotIn("fixture-host", report["system"]["kernel"]["build"])
        self.assertNotIn("alice", report["system"]["kernel"]["build"].lower())

        # Explicit opt-in reveals identifiers but never credentials (none collected).
        sensitive_report = self.fx.diagnose_json(include_sensitive=True)
        self.assertTrue(sensitive_report["privacy"]["include_sensitive"])
        self.assertFalse(sensitive_report["privacy"]["redacted"])
        self.assertEqual(sensitive_report["adapters"][0]["pci"]["bdf"], "0000:02:00.0")
        self.assertIn("lan9", {i["name"] for i in sensitive_report["interfaces"]})
        self.assertEqual(
            sensitive_report["system"]["hostname"]["value"], "fixture-host"
        )
        human = self.fx.run("diagnose")
        self.assertEqual(human.returncode, 0)
        self.assertNotIn("Corp Secret SSID", human.stdout)
        self.assertNotIn("02:aa:bb:cc:dd:ee", human.stdout)

    def test_multiple_adapters_and_interface_renaming(self):
        self.fx.add_adapter("0000:03:00.0", iface="lan0", driver="r8169")
        self.fx.add_adapter("0000:04:00.0", iface="wan1", driver="r8126")
        report = self.fx.diagnose_json()
        self.assertEqual(len(report["adapters"]), 2)
        self.assertEqual([a["id"] for a in report["adapters"]], ["adapter-1", "adapter-2"])
        self.assertEqual(len(report["interfaces"]), 2)
        self.assertEqual(
            {a["id"]: len(a["interface_ids"]) for a in report["adapters"]},
            {"adapter-1": 1, "adapter-2": 1},
        )
        for iface in report["interfaces"]:
            self.assertTrue(iface["is_rtl8126"])
            self.assertEqual(iface["owner_status"], "RTL8126")
            self.assertNotIn(iface["name"], ("lan0", "wan1"))
        self.assertIn("hardware.multiple_adapters", finding_rules(report))
        drivers = {a["id"]: a["driver"]["current_driver"] for a in report["adapters"]}
        self.assertEqual(drivers, {"adapter-1": "r8169", "adapter-2": "r8126"})
        self.assertIn("driver.bound_to_r8169", finding_rules(report))

    def test_r8169_and_r8126_binding_and_missing_driver_info(self):
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8169")
        report = self.fx.diagnose_json()
        self.assertEqual(adapter_report(report)["driver"]["current_driver"], "r8169")
        r8169_finding = next(
            item for item in report["findings"] if item["rule_id"] == "driver.bound_to_r8169"
        )
        self.assertEqual(r8169_finding["severity"], "info")
        self.assertEqual(r8169_finding["status"], "suspected")
        self.assertIn("not evidence of a fault", r8169_finding["explanation"])
        # r8169 loaded/bound alone does not produce a warning/critical finding.
        self.assertFalse(
            any(
                item["rule_id"] == "driver.bound_to_r8169" and item["severity"] != "info"
                for item in report["findings"]
            )
        )

        self.fx.add_adapter("0000:02:00.0", iface="enp2s0", driver="r8126")
        self.fx.set_module_loaded("r8126", True)
        report2 = self.fx.diagnose_json()
        self.assertEqual(report2["adapters"][1]["driver"]["current_driver"], "r8126")
        self.assertEqual(report2["adapters"][1]["driver"]["module"]["loaded"], True)

        # Missing driver/module information is reported as UNAVAILABLE, not fatal.
        self.fx.remove_fake_command("modinfo")
        self.fx.remove_fake_command("ethtool")
        report3 = self.fx.diagnose_json()
        adapter3 = adapter_report(report3)
        self.assertEqual(adapter3["driver"]["module"]["status"], "UNAVAILABLE")
        self.assertEqual(adapter3["driver"]["firmware"]["status"], "UNAVAILABLE")
        self.assertEqual(interface_report(report3)["nic"]["driver_info"]["status"], "UNAVAILABLE")

    def test_unbound_driver_and_raw_pci_detection(self):
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver=None)
        report = self.fx.diagnose_json()
        self.assertEqual(adapter_report(report)["driver"]["current_driver"], "none")
        self.assertIn("driver.unbound", finding_rules(report))

    def test_carrier_down(self):
        self.fx.add_adapter(
            "0000:01:00.0", iface="enp1s0", driver="r8169", carrier="0",
            operstate="down", speed="Unknown!", detected="no",
        )
        report = self.fx.diagnose_json()
        iface = interface_report(report)
        self.assertEqual(iface["operational"]["carrier"], False)
        self.assertEqual(iface["operational"]["operstate"], "down")
        self.assertIn("link.carrier_unavailable", finding_rules(report))

    def test_negotiated_speeds_and_forced_autoneg(self):
        # Negotiated speed below advertised/common capability.
        self.fx.add_adapter(
            "0000:01:00.0", iface="enp1s0", driver="r8169", speed="1000",
            supported="\n\t\t\t\t1000baseT/Full\n\t\t\t\t2500baseT/Full\n\t\t\t\t5000baseT/Full",
            partner="\n\t\t\t\t1000baseT/Full\n\t\t\t\t2500baseT/Full\n\t\t\t\t5000baseT/Full",
        )
        report = self.fx.diagnose_json()
        self.assertEqual(interface_report(report)["link"]["speed_mbps"], 1000)
        self.assertIn("link.negotiated_speed_below_capability", finding_rules(report))

        self.fx.cleanup()
        self.fx = DoctorFixture()
        self.fx.add_adapter(
            "0000:01:00.0", iface="enp1s0", driver="r8169", speed="100",
            supported="\n\t\t\t\t5000baseT/Full", partner="\n\t\t\t\t5000baseT/Full",
        )
        report = self.fx.diagnose_json()
        self.assertEqual(interface_report(report)["link"]["speed_mbps"], 100)
        self.assertIn("link.negotiated_speed_below_capability", finding_rules(report))

        self.fx.cleanup()
        self.fx = DoctorFixture()
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8169", speed="5000")
        report = self.fx.diagnose_json()
        self.assertNotIn("link.negotiated_speed_below_capability", finding_rules(report))
        self.assertNotIn("link.low_negotiated_speed", finding_rules(report))

        self.fx.cleanup()
        self.fx = DoctorFixture()
        self.fx.add_adapter(
            "0000:01:00.0", iface="enp1s0", driver="r8169", speed="1000",
            autoneg="off", duplex="Full",
        )
        report = self.fx.diagnose_json()
        self.assertEqual(interface_report(report)["link"]["autoneg"], "off")
        self.assertIn("link.autonegotiation_disabled", finding_rules(report))

    def test_pcie_link_below_maximum(self):
        self.fx.add_adapter(
            "0000:01:00.0", iface="enp1s0", driver="r8169",
            pcie_link={
                "current_link_speed": "8.0 GT/s PCIe",
                "max_link_speed": "16.0 GT/s PCIe",
                "current_link_width": "2",
                "max_link_width": "4",
            },
        )
        report = self.fx.diagnose_json()
        pcie = adapter_report(report)["pci"]["pcie_link"]
        self.assertEqual(pcie["current_speed"], "8.0 GT/s PCIe")
        self.assertEqual(pcie["max_width"], "4")
        self.assertIn("pcie.link_below_max", finding_rules(report))

    def test_interface_errors_and_drops(self):
        self.fx.add_adapter(
            "0000:01:00.0", iface="enp1s0", driver="r8169",
            stats={"rx_errors": 2, "rx_crc_errors": 1, "tx_dropped": 3},
        )
        report = self.fx.diagnose_json()
        finding = next(
            item for item in report["findings"] if item["rule_id"] == "link.errors_or_drops"
        )
        self.assertEqual(finding["severity"], "warning")
        evidence = " ".join(finding["evidence"])
        self.assertIn("rx_errors=2", evidence)
        self.assertIn("rx_crc_errors=1", evidence)
        self.assertIn("tx_dropped=3", evidence)

    def test_missing_ethtool_and_nm_systemd(self):
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8169")
        self.fx.remove_fake_command("ethtool")
        # Deliberately do not add fake nmcli, systemctl, modinfo.
        self.fx.remove_fake_command("modinfo")
        report = self.fx.diagnose_json()
        iface = interface_report(report)
        self.assertEqual(iface["link"]["ethtool_status"], "UNAVAILABLE")
        self.assertEqual(iface["link"]["speed_mbps"], "UNAVAILABLE")
        self.assertEqual(iface["link"]["status"], "PARTIAL")
        self.assertEqual(report["system"]["network_manager"]["available"], False)
        self.assertEqual(report["system"]["network_manager"]["status"], "UNAVAILABLE")
        self.assertEqual(report["system"]["systemd"]["available"], False)
        self.assertEqual(report["system"]["systemd"]["status"], "UNAVAILABLE")
        self.assertEqual(report["network"]["devices"]["status"], "UNAVAILABLE")
        self.assertEqual(report["system"]["utilities"]["ethtool"]["available"], False)
        self.assertEqual(report["system"]["utilities"]["nmcli"]["available"], False)
        self.assertEqual(report["system"]["utilities"]["systemctl"]["available"], False)
        human = self.fx.run("diagnose")
        self.assertEqual(human.returncode, 0)
        self.assertIn("Connection: link details not available", human.stdout)
        self.assertIn("install 'ethtool'", human.stdout)
        self.assertNotIn("UNAVAILABLE", human.stdout)

    def test_missing_bbr_and_tcp_findings(self):
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8169")
        self.fx.write_root("proc/sys/net/ipv4/tcp_congestion_control", "cubic\n")
        self.fx.write_root("proc/sys/net/ipv4/tcp_available_congestion_control", "reno cubic\n")
        self.fx.commands["modinfo"]["tcp_bbr"] = {"stdout": "", "stderr": "not found", "rc": 1}
        report = self.fx.diagnose_json()
        self.assertEqual(report["tcp"]["bbr"]["status"], "UNAVAILABLE")
        self.assertEqual(report["tcp"]["bbr"]["loaded"], False)
        self.assertIn("tcp.bbr_unavailable", finding_rules(report))
        # BBR listed/available but not active is only an info/suspected experiment.
        self.fx.commands["modinfo"]["tcp_bbr"] = dict(DEFAULT_MODINFO)["tcp_bbr"]
        self.fx.write_root(
            "proc/sys/net/ipv4/tcp_available_congestion_control", "reno cubic bbr\n"
        )
        report = self.fx.diagnose_json()
        self.assertEqual(report["tcp"]["bbr"]["status"], "AVAILABLE")
        finding = next(
            item for item in report["findings"] if item["rule_id"] == "tcp.bbr_available_not_active"
        )
        self.assertEqual(finding["severity"], "info")
        self.assertEqual(finding["status"], "suspected")

    def test_queue_counts_and_rss_irq(self):
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8169", rx_queues=4, tx_queues=4)
        report = self.fx.diagnose_json()
        iface = interface_report(report)
        self.assertEqual(iface["nic"]["queues"]["rx"], 4)
        self.assertEqual(iface["nic"]["queues"]["tx"], 4)
        self.assertEqual(len(iface["nic"]["queues"]["rx_queue_ids"]), 4)
        self.assertEqual(iface["nic"]["rss"]["status"], "AVAILABLE")
        self.assertIn("rx-0", iface["nic"]["rss"]["rps"])
        self.assertEqual(iface["nic"]["interrupts"]["status"], "AVAILABLE")
        self.assertTrue(iface["nic"]["interrupts"]["msi_irqs"])
        self.assertNotIn("nic.single_queue", finding_rules(report))
        self.assertNotIn("nic.rx_tx_queue_mismatch", finding_rules(report))

        self.fx.cleanup()
        self.fx = DoctorFixture()
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8169", rx_queues=1, tx_queues=1)
        report = self.fx.diagnose_json()
        self.assertIn("nic.single_queue", finding_rules(report))
        self.assertNotIn("nic.rx_tx_queue_mismatch", finding_rules(report))

        self.fx.cleanup()
        self.fx = DoctorFixture()
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8169", rx_queues=2, tx_queues=4)
        report = self.fx.diagnose_json()
        iface = interface_report(report)
        self.assertEqual(iface["nic"]["queues"]["rx"], 2)
        self.assertEqual(iface["nic"]["queues"]["tx"], 4)
        self.assertIn("nic.rx_tx_queue_mismatch", finding_rules(report))

    def test_qdisc_topologies_and_parameters(self):
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8126")
        normal = (
            "qdisc mq 0: root \n"
            "qdisc fq_codel 0: parent :1 limit 10240p flows 1024 quantum 1514 "
            "target 5ms interval 100ms memory_limit 32Mb ecn drop_batch 64 \n"
        )
        self.fx.set_qdisc("enp1s0", normal)
        report = self.fx.diagnose_json()
        qdisc = interface_report(report)["qdisc"]
        self.assertEqual(qdisc["status"], "AVAILABLE")
        self.assertTrue(qdisc["matches_normal_boot"])
        self.assertFalse(qdisc["matches_desired"])
        self.assertNotIn("qdisc.unsupported_mq1_topology", finding_rules(report))

        desired = (
            "qdisc mq 1: root \n"
            "qdisc fq 8001: parent 1:1 limit 10000p flow_limit 100p buckets 1024 "
            "orphan_mask 1023 bands 3 priomap 1 2 2 2 1 2 0 0 1 1 1 1 1 1 1 1 "
            "weights 589824 196608 65536 quantum 3028b initial_quantum 15140b "
            "low_rate_threshold 550Kbit refill_delay 40ms timer_slack 10us "
            "horizon 10s horizon_drop offload_horizon 0us \n"
        )
        self.fx.set_qdisc("enp1s0", desired)
        report = self.fx.diagnose_json()
        qdisc = interface_report(report)["qdisc"]
        self.assertTrue(qdisc["matches_desired"])
        self.assertNotIn("qdisc.unsupported_mq1_topology", finding_rules(report))
        self.assertNotIn("qdisc.fq_maxrate", finding_rules(report))

        maxrate = desired.replace("horizon_drop offload_horizon 0us", "horizon_drop offload_horizon 0us maxrate 1Gbit")
        self.fx.set_qdisc("enp1s0", maxrate)
        report = self.fx.diagnose_json()
        rules = finding_rules(report)
        self.assertIn("qdisc.fq_maxrate", rules)
        self.assertIn("qdisc.unsupported_mq1_topology", rules)
        maxrate_finding = next(item for item in report["findings"] if item["rule_id"] == "qdisc.fq_maxrate")
        self.assertEqual(maxrate_finding["severity"], "warning")

        unpaced = desired.replace("horizon_drop offload_horizon 0us", "horizon_drop offload_horizon 0us nopacing")
        self.fx.set_qdisc("enp1s0", unpaced)
        report = self.fx.diagnose_json()
        self.assertIn("qdisc.fq_pacing_disabled", finding_rules(report))

        custom_fq_codel = (
            "qdisc mq 1: root \n"
            "qdisc fq_codel 8001: parent 1:1 limit 500p flows 1024 quantum 1514 "
            "target 5ms interval 100ms memory_limit 32Mb ecn drop_batch 64 \n"
        )
        self.fx.set_qdisc("enp1s0", custom_fq_codel)
        report = self.fx.diagnose_json()
        self.assertIn("qdisc.unsupported_mq1_topology", finding_rules(report))

        pfifo = "qdisc mq 1: root \nqdisc pfifo_fast 0: parent 1:1 bands 3 \n"
        self.fx.set_qdisc("enp1s0", pfifo)
        report = self.fx.diagnose_json()
        self.assertIn("qdisc.unsupported_mq1_topology", finding_rules(report))

    def test_missing_or_malformed_sysfs(self):
        # No PCI devices at all.
        report = self.fx.diagnose_json()
        self.assertEqual(report["detection"]["status"], "AVAILABLE")
        self.assertEqual(report["adapters"], [])
        self.assertIn("hardware.no_rtl8126", finding_rules(report))
        # Malformed PCI data must not crash; unowned/malformed interface is reported safely.
        self.fx.mkdir_root("sys/bus/pci/devices/0000:05:00.0")
        self.fx.write_root("sys/bus/pci/devices/0000:05:00.0/vendor", "not-a-vendor\n")
        self.fx.write_root("sys/bus/pci/devices/0000:05:00.0/device", "garbage\n")
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8169")
        # Corrupt a few per-interface attributes.
        self.fx.write_root("sys/class/net/enp1s0/carrier", "garbage\n")
        self.fx.write_root("sys/class/net/enp1s0/mtu", "not-a-number\n")
        shutil.rmtree(self.fx.root / "sys" / "class" / "net" / "enp1s0" / "statistics", ignore_errors=True)
        report = self.fx.diagnose_json()
        self.assertEqual(len(report["adapters"]), 1)
        iface = interface_report(report)
        self.assertEqual(iface["operational"]["carrier"], "UNKNOWN")
        self.assertEqual(iface["link"]["mtu"], "UNKNOWN")
        self.assertEqual(iface["statistics"]["status"], "UNAVAILABLE")

    def test_unknown_distributions(self):
        (self.fx.root / "etc" / "os-release").unlink()
        report = self.fx.diagnose_json()
        self.assertEqual(report["system"]["distribution"]["status"], "UNAVAILABLE")
        self.assertEqual(report["system"]["distribution"]["support"], "UNKNOWN")
        self.assertIn("system.distribution_unknown", finding_rules(report))
        self.fx.write_root("etc/os-release", 'PRETTY_NAME="Mystery Linux"\nID=mysteryos\n')
        report = self.fx.diagnose_json()
        self.assertEqual(report["system"]["distribution"]["status"], "AVAILABLE")
        self.assertEqual(report["system"]["distribution"]["support"], "OTHER_LINUX")
        self.assertNotIn("system.distribution_unknown", finding_rules(report))
        self.fx.write_root("etc/os-release", "not valid os-release data\n")
        report = self.fx.diagnose_json()
        self.assertEqual(report["system"]["distribution"]["status"], "UNKNOWN")
        self.assertIn("system.distribution_unknown", finding_rules(report))

    def test_network_manager_routing_and_coexistence(self):
        self.fx.add_adapter("0000:01:00.0", iface="lan0", driver="r8169")
        self.fx.add_interface("wlan0", wireless=True, mac="02:00:00:00:00:02")
        self.fx.set_nmcli(
            [
                "lan0:802-3-ethernet:connected:Wired Profile",
                "wlan0:wifi:connected:Wireless Secret SSID",
            ],
            methods={
                "Wired Profile": "ipv4.method:auto\nipv6.method:auto\n",
                "Wireless Secret SSID": "ipv4.method:manual\nipv6.method:disabled\n",
            },
        )
        self.fx.set_routes(
            v4=[
                "default via 192.0.2.1 dev wlan0 proto static metric 100",
                "default via 198.51.100.1 dev lan0 proto dhcp metric 100",
            ]
        )
        report = self.fx.diagnose_json()
        lan = next(item for item in report["interfaces"] if item["is_rtl8126"])
        wlan = next(item for item in report["interfaces"] if not item["is_rtl8126"])
        self.assertEqual(lan["network_config"]["ipv4_configuration"], "dhcp")
        self.assertEqual(wlan["network_config"]["ipv4_configuration"], "static")
        self.assertEqual(wlan["type"], "wireless")
        self.assertTrue(report["network"]["coexistence"]["coexistence"])
        self.assertEqual(report["network"]["default_routes"]["status"], "AVAILABLE")
        self.assertTrue(
            any(route["interface_id"] == lan["id"] for route in report["network"]["default_routes"]["default_routes"])
        )
        rules = finding_rules(report)
        self.assertIn("network.equal_metric_default_routes", rules)
        # Only wireless default route: RTL is carrier-up but not on the default route.
        self.fx.set_routes(v4=["default via 192.0.2.1 dev wlan0 proto static metric 100"])
        report = self.fx.diagnose_json()
        self.assertIn("network.default_route_not_via_rtl8126", finding_rules(report))
        # Carrier up but NetworkManager reports disconnected.
        self.fx.set_nmcli(
            ["lan0:802-3-ethernet:disconnected:--", "wlan0:wifi:connected:Wireless Secret SSID"],
            methods={"Wireless Secret SSID": "ipv4.method:auto\nipv6.method:auto\n"},
        )
        report = self.fx.diagnose_json()
        self.assertIn("network.manager_state_mismatch", finding_rules(report))
        self.assertEqual(report["network"]["devices"]["status"], "AVAILABLE")
        proc = self.fx.run("diagnose", "--json")
        self.assertNotIn("Wired Profile", proc.stdout)
        self.assertNotIn("Wireless Secret SSID", proc.stdout)
        self.assertNotIn("192.0.2.1", proc.stdout)
        self.assertNotIn("wlan0", proc.stdout)
        self.assertNotIn("lan0", proc.stdout)

    def test_network_manager_profile_conflict_and_stderr_redaction(self):
        self.fx.add_adapter("0000:01:00.0", iface="lan0", driver="r8169")
        self.fx.set_nmcli(
            [
                "lan0:802-3-ethernet:connected:Profile One",
                "lan0:802-3-ethernet:connected:Profile Two",
            ],
            methods={
                "Profile One": "ipv4.method:auto\nipv6.method:auto\n",
                "Profile Two": "ipv4.method:manual\nipv6.method:auto\n",
            },
        )
        self.fx.set_routes(v4=["default via 192.0.2.1 dev lan0 proto dhcp metric 100"])
        report = self.fx.diagnose_json()
        self.assertIn("network.nm_profile_conflict", finding_rules(report))

    def test_human_report_sections_and_unavailable_notes(self):
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8169")
        self.fx.set_qdisc(
            "enp1s0",
            "qdisc mq 0: root \nqdisc fq_codel 0: parent :1 limit 10240p flows 1024 "
            "quantum 1514 target 5ms interval 100ms memory_limit 32Mb ecn drop_batch 64 \n",
        )
        proc = self.fx.run("diagnose")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = proc.stdout
        # Plain-language report: short answer, adapter summary and findings,
        # without raw technical dumps or rule identifiers.
        for heading in ("Result:", "YOUR ADAPTER", "NOTES"):
            self.assertIn(heading, out)
        self.assertIn("Network adapter check (read-only diagnostic)", out)
        self.assertNotIn("NOT_PERFORMED", out)
        self.assertNotIn("driver.bound_to_r8169", out)
        self.assertNotIn("schema_version", out)
        self.assertNotIn("0000:01:00.0", out)
        self.assertNotIn("enp1s0", out)
        self.assertIn("--json", out)

        technical = self.fx.diagnose_json()
        self.assertEqual(technical["schema_version"], "1.0")
        self.assertIn("driver.bound_to_r8169", finding_rules(technical))
        self.assertIn("assessment", technical)

    def test_schema_document_and_doctor_schema_validity(self):
        schema_path = REPO / "docs" / "doctor-schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertEqual(schema["properties"]["schema_version"]["const"], "1.0")
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8126")
        report = self.fx.diagnose_json()
        for key in schema["required"]:
            self.assertIn(key, report, f"missing schema-required top-level key {key}")
        item_schema = schema["properties"]["findings"]["items"]
        for finding in report["findings"]:
            for key in item_schema["required"]:
                self.assertIn(key, finding)
            self.assertIn(finding["severity"], item_schema["properties"]["severity"]["enum"])
            self.assertIn(finding["confidence"], item_schema["properties"]["confidence"]["enum"])
            self.assertIn(finding["status"], item_schema["properties"]["status"]["enum"])

    def test_report_verification_runs_eight_real_checks_and_reports_failures(self):
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from rtl8126_doctor.collect import (
            VERIFICATION_CHECK_COUNT,
            verify_diagnostic_report,
        )

        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8126")
        report = self.fx.diagnose_json()
        before = json.dumps(report, sort_keys=True)
        events = []
        valid = verify_diagnostic_report(report, progress_callback=events.append)
        self.assertTrue(valid["ok"], valid["failures"])
        self.assertEqual(valid["total"], VERIFICATION_CHECK_COUNT)
        self.assertEqual(valid["passed"], VERIFICATION_CHECK_COUNT)
        self.assertEqual(len(valid["checks"]), VERIFICATION_CHECK_COUNT)
        self.assertEqual(len(events), VERIFICATION_CHECK_COUNT)
        self.assertTrue(all(event.ok and event.earned == 1 for event in events))
        self.assertEqual(json.dumps(report, sort_keys=True), before)

        def mutate_schema_wrapper(copy):
            copy["privacy"]["credentials_collected"] = True

        def mutate_required_sections(copy):
            del copy["tcp"]

        def mutate_detection_counts(copy):
            copy["detection"]["interface_count"] += 1

        def mutate_adapter_references(copy):
            copy["adapters"][0]["interface_ids"].append("interface-999")

        def mutate_network_references(copy):
            del copy["network"]["coexistence"]

        def mutate_tcp_log_measurements(copy):
            del copy["measurements"]["throughput"]

        def mutate_findings_schema(copy):
            copy["findings"].append({"title": "incomplete fixture finding"})

        def mutate_assessment(copy):
            copy["assessment"]["summary"]["findings_total"] += 1

        cases = (
            ("schema_wrapper", mutate_schema_wrapper),
            ("required_sections", mutate_required_sections),
            ("detection_counts", mutate_detection_counts),
            ("adapter_references", mutate_adapter_references),
            ("network_references", mutate_network_references),
            ("tcp_log_measurements", mutate_tcp_log_measurements),
            ("findings_schema", mutate_findings_schema),
            ("assessment_serialization", mutate_assessment),
        )
        for expected_id, mutate in cases:
            with self.subTest(check=expected_id):
                broken = json.loads(json.dumps(report))
                mutate(broken)
                check_events = []
                broken_before = json.dumps(broken, sort_keys=True)
                result = verify_diagnostic_report(
                    broken, progress_callback=check_events.append
                )
                self.assertFalse(result["ok"])
                self.assertEqual(result["total"], VERIFICATION_CHECK_COUNT)
                failed_ids = {
                    check["id"] for check in result["checks"] if not check["ok"]
                }
                self.assertIn(expected_id, failed_ids)
                self.assertTrue(result["failures"])
                self.assertEqual(len(check_events), VERIFICATION_CHECK_COUNT)
                target_events = [
                    event for event in check_events if event.check_id == expected_id
                ]
                self.assertEqual(len(target_events), 1)
                self.assertFalse(target_events[0].ok)
                self.assertEqual(target_events[0].earned, 0)
                self.assertTrue(target_events[0].detail)
                # Read-only verification never mutates the collected report.
                self.assertEqual(json.dumps(broken, sort_keys=True), broken_before)

    def test_cli_help_and_invalid_usage(self):
        help_proc = self.fx.run("--help")
        self.assertEqual(help_proc.returncode, 0)
        self.assertIn("diagnose", help_proc.stdout)
        diag_help = self.fx.run("diagnose", "--help")
        self.assertEqual(diag_help.returncode, 0)
        self.assertIn("--include-sensitive", diag_help.stdout)
        bad = self.fx.run("diagnose", "--format", "yaml")
        self.assertNotEqual(bad.returncode, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
