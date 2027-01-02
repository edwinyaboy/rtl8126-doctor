#!/usr/bin/env python3
"""Fixture-only tests for the controlled repair and experiment engine."""

from __future__ import annotations

import copy
import json
import fcntl
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO = TESTS_DIR.parent
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(REPO))

from test_benchmark import BenchFixture, _iperf_result  # noqa: E402
from rtl8126_doctor.benchmark_history import compare_controlled_experiment  # noqa: E402
from rtl8126_doctor.detect import DoctorRoot  # noqa: E402
from rtl8126_doctor.privacy import Redactor  # noqa: E402
from rtl8126_doctor.repair_engine import (  # noqa: E402
    ApplyError,
    _qdisc_desired_supported,
    _qdisc_original_supported,
    _qdisc_restore_parameters,
    _run_qdisc_restore,
    build_repair_context,
    capture_state,
    files_match_snapshot,
    restore_snapshot_files,
    snapshot_paths,
    state_matches,
)
from rtl8126_doctor.repair_registry import get_candidate  # noqa: E402

DOCTOR = REPO / "rtl8126-doctor"
SERVER = "iperf.example.test"
BDF = "0000:01:00.0"
IFACE = "enp1s0"

FQ_PARAMS = (
    "limit 10000p flow_limit 100p buckets 1024 orphan_mask 1023 bands 3 "
    "priomap 1 2 2 2 1 2 0 0 1 1 1 1 1 1 1 1 "
    "weights 589824 196608 65536 quantum 3028b initial_quantum 15140b "
    "low_rate_threshold 550Kbit refill_delay 40ms timer_slack 10us "
    "horizon 10s horizon_drop offload_horizon 0us"
)
FQ_CODEL_PARAMS = (
    "limit 10240p flows 1024 quantum 1514 target 5ms interval 100ms "
    "memory_limit 32Mb ecn drop_batch 64"
)
QDISC_RECOVERABLE = (
    "qdisc mq 1: root \n"
    f"qdisc fq_codel 8001: parent 1:1 {FQ_CODEL_PARAMS} \n"
)
QDISC_DESIRED = (
    "qdisc mq 1: root \n"
    f"qdisc fq 8001: parent 1:1 {FQ_PARAMS} \n"
)


def iperf_responses(specs):
    """Build fake iperf3 responses.

    Each spec is a dict with mbps, run_number (for telemetry progression),
    optional retrans_per_run, errors_scale_per_run, competing, rc, stderr.
    """
    responses = []
    for spec in specs:
        rc = spec.get("rc", 0)
        response = {
            "stdout": _iperf_result(
                spec["mbps"],
                retransmits=spec.get("retransmits", 0),
                udp=spec.get("udp", False),
            ) if rc == 0 else "",
            "stderr": spec.get("stderr", ""),
            "rc": rc,
        }
        run_number = spec["run_number"]
        mutations = spec.get("mutations")
        if mutations is None:
            mutations = spec.get(
                "_telemetry",
                None,
            )
        if mutations is None:
            mutations = {}
        response["mutations"] = mutations
        responses.append(response)
    return {
        "version_stdout": "iperf 3.16 (cJSON 1.7.15)\n",
        "responses": responses,
        "default": {"rc": 1, "stderr": "no fake response\n"},
    }


class RepairFixture:
    def __init__(self):
        self.bf = BenchFixture()
        self.fx = self.bf.fx
        self.fx.write_root("proc/sys/net/ipv4/tcp_available_congestion_control", "reno cubic bbr\n")
        self.fx.write_root("proc/sys/kernel/random/boot_id", "fixture-boot-1\n")
        self.tc_state = self.fx.root / "fake_tc_state.txt"
        self.tc_log = self.fx.root / "fake_tc.log"
        self._base_iperf_config = None

    def cleanup(self):
        self.bf.cleanup()

    def run(self, *args: str, env_extra: dict | None = None):
        return self.fx.run(*args, env_extra=env_extra)

    def popen(self, *args: str, env_extra: dict | None = None):
        self.fx.cmd_file.write_text(json.dumps(self.fx.commands), encoding="utf-8")
        env = {
            "PATH": str(self.fx.bin),
            "RTL8126_DOCTOR_ROOT": str(self.fx.root),
            "DOCTOR_FAKE_COMMANDS": str(self.fx.cmd_file),
            "USER": self.fx.user,
            "LOGNAME": self.fx.user,
            "HOME": self.fx.home,
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if env_extra:
            env.update(env_extra)
        return subprocess.Popen(
            [str(DOCTOR), *args], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def install_tc(self, state_text: str):
        state = self.tc_state
        state.write_text(state_text, encoding="utf-8")
        script = self.fx.bin / "tc"
        shutil.copyfile(TESTS_DIR / "fake_tc.py", script)
        script.chmod(0o755)
        self.default_env = {
            "FAKE_TC_STATE": str(self.tc_state),
            "FAKE_TC_LOG": str(self.tc_log),
        }

    def tc_show(self) -> str:
        return self.tc_state.read_text(encoding="utf-8")

    def install_ethtool_state(self, *, speed: int = 5000, duplex: str = "Full", autoneg: str = "on",
                              detected: str = "yes", driver: str = "r8169"):
        state_file = self.fx.root / "fake_ethtool_state.json"
        state = {
            "speed": speed, "duplex": duplex, "autoneg": autoneg,
            "detected": detected, "driver": driver, "iface": IFACE,
        }
        state_file.write_text(json.dumps(state), encoding="utf-8")
        script = self.fx.bin / "ethtool"
        script.write_text(ETHTOOL_STATE_SCRIPT, encoding="utf-8")
        script.chmod(0o755)
        self.ethtool_state = state_file

    def set_ethtool_state(self, **changes):
        data = json.loads(self.ethtool_state.read_text(encoding="utf-8"))
        data.update(changes)
        self.ethtool_state.write_text(json.dumps(data), encoding="utf-8")

    def install_driver_helper_support(self):
        for driver in ("r8126", "r8169"):
            drv_dir = self.fx.root / "sys/bus/pci/drivers" / driver
            drv_dir.mkdir(parents=True, exist_ok=True)
            for name in ("bind", "unbind"):
                (drv_dir / name).write_text("", encoding="utf-8")
        modprobe = self.fx.bin / "modprobe"
        modprobe.write_text(
            "#!/bin/sh\n"
            "printf 'modprobe %s\\n' \"$*\" >> \"$RTL8126_DOCTOR_ROOT/fake_modprobe.log\"\n"
            "if [ -n \"${FAKE_MODPROBE_FAIL:-}\" ]; then\n"
            "    for arg in \"$@\"; do\n"
            "        [ \"$arg\" = \"$FAKE_MODPROBE_FAIL\" ] && exit 1\n"
            "    done\n"
            "fi\n"
            "if [ \"${FAKE_MODPROBE_REGISTER_R8126_DROP_R8169:-}\" = \"1\" ] && [ \"$#\" -eq 1 ] && [ \"$1\" = \"r8126\" ]; then\n"
            "    mkdir -p \"$RTL8126_SYSFS_ROOT/bus/pci/drivers/r8126\"\n"
            "    : > \"$RTL8126_SYSFS_ROOT/bus/pci/drivers/r8126/bind\"\n"
            "    rm -f \"$RTL8126_SYSFS_ROOT/bus/pci/drivers/r8169/bind\"\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        modprobe.chmod(0o755)
        for name in ("sleep", "grep"):
            tool = self.fx.bin / name
            if not tool.exists():
                os.symlink(os.path.realpath(shutil.which(name)), tool)
        kernel = self.fx.commands["uname"]["-r"].strip()
        modinfo = self.fx.commands["modinfo"]
        modinfo["-F version r8126"] = "10.018.00\n"
        modinfo["-F vermagic r8126"] = f"{kernel} SMP preempt mod_unload\n"
        modinfo["-F vermagic r8169"] = f"{kernel} SMP preempt mod_unload\n"
        build_log = (
            self.fx.root / "var/lib/dkms/r8126/10.018.00" / kernel / "x86_64/log/make.log"
        )
        build_log.parent.mkdir(parents=True, exist_ok=True)
        build_log.write_text(
            "make EXTRA_CFLAGS='-DCONFIG_SOC_LAN -DCONFIG_R8126_VLAN -DENABLE_FIBER_SUPPORT'\n",
            encoding="utf-8",
        )
        self.driver_build_log = build_log
        self.driver_env = {
            "RTL8126_TEST_BIN": str(self.fx.bin),
            "RTL8126_TEST_MUTATION_HOOK": str(TESTS_DIR / "mutation_hook.sh"),
            "CASE_DIR": str(self.fx.root),
            "RTL8126_POLL_TRIES": "2",
        }
        return self.driver_env

    def remove_interface(self, name: str = IFACE):
        targets = [
            self.fx.root / "sys/class/net" / name,
            self.fx.root / "sys/bus/pci/devices" / BDF / "net" / name,
        ]
        for path in targets:
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path)

    def rename_interface(self, old: str = IFACE, new: str = "renamed0"):
        class_old = self.fx.root / "sys/class/net" / old
        class_new = self.fx.root / "sys/class/net" / new
        dev_old = self.fx.root / "sys/bus/pci/devices" / BDF / "net" / old
        dev_new = self.fx.root / "sys/bus/pci/devices" / BDF / "net" / new
        if class_old.exists():
            class_old.rename(class_new)
        if dev_old.exists():
            dev_old.rename(dev_new)
        ethtool_state = getattr(self, "ethtool_state", None)
        if ethtool_state and Path(ethtool_state).is_file():
            data = json.loads(Path(ethtool_state).read_text(encoding="utf-8"))
            if data.get("iface") == old:
                data["iface"] = new
                Path(ethtool_state).write_text(json.dumps(data), encoding="utf-8")

    def driver_plan_entry(self, env_extra=None):
        proc, plan = self.repair_json("plan", env_extra=env_extra)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr + proc.stdout)
        return next(
            item for item in plan["plan"]["candidates"]
            if item["candidate"]["id"] == "driver_r8126_binding"
        )

    def keep_driver_experiment(self, driver_env=None):
        if driver_env is None:
            driver_env = self.install_driver_helper_support()
        self.fx.set_kernel_log([
            "r8169 0000:01:00.0 enp1s0: NETDEV WATCHDOG: transmit queue 0 timed out 5004 ms",
        ])
        baseline_path, _ = self.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        proc = self.experiment(
            "driver_r8126_binding", baseline_path,
            "--approve-high", "driver_r8126_binding",
            env_extra=driver_env,
        )
        if proc.returncode != 0:
            raise AssertionError(proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        if exp.get("status") != "KEPT":
            raise AssertionError(f"driver experiment not kept: {exp}")
        return exp, driver_env

    def driver_link_name(self) -> str:
        link = self.fx.root / "sys/bus/pci/devices" / BDF / "driver"
        if not link.is_symlink() and not link.exists():
            return "none"
        return Path(os.path.realpath(link)).name

    def _telemetry_mutations(self, run_number: int, *, retrans_per_run: int = 5,
                             errors_scale_per_run: int | None = None,
                             competing: bool = False):
        mutations = self.bf.telemetry_mutations(
            run_number, competing=competing, retrans_per_run=retrans_per_run
        )
        if errors_scale_per_run is not None:
            mutations["sys/class/net/enp1s0/statistics/rx_errors"] = str(run_number * errors_scale_per_run)
            mutations["sys/class/net/enp1s0/statistics/tx_dropped"] = str(run_number * errors_scale_per_run)
        return mutations

    def sequence_specs(self, runs, start_run_number=1, *, telemetry=True, **common):
        """Convert simple (mbps, options) sequence into iperf fake specs."""
        specs = []
        for idx, item in enumerate(runs):
            if isinstance(item, (int, float)):
                mbps, opts = item, {}
            else:
                mbps, opts = item
            spec = {"mbps": mbps, "run_number": start_run_number + idx}
            merged = dict(common)
            merged.update(opts)
            if telemetry:
                spec["mutations"] = self._telemetry_mutations(
                    spec["run_number"],
                    retrans_per_run=merged.get("retrans_per_run", 5),
                    errors_scale_per_run=merged.get("errors_scale_per_run"),
                    competing=merged.get("competing", False),
                )
            else:
                spec["mutations"] = merged.get("mutations", {})
            for key in ("rc", "stderr", "retransmits", "udp"):
                if key in merged:
                    spec[key] = merged[key]
            specs.append(spec)
        return specs

    def configure_iperf(self, specs):
        self.bf.install_tool("iperf3", iperf_responses(specs))
    def strip_future_iperf_mutations(self, keep_tcp: bool = False):
        """Prevent remaining candidate fake runs from recreating removed telemetry."""
        cfg_path = self.fx.root / "benchmark_fake_iperf3.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        state_file = self.fx.root / ".fake_iperf3_state"
        idx = int(state_file.read_text(encoding="utf-8").strip()) if state_file.is_file() else 0
        for response in cfg.get("responses", [])[idx:]:
            mutations = response.get("mutations", {})
            if keep_tcp:
                response["mutations"] = {
                    key: value for key, value in mutations.items()
                    if not key.startswith("sys/class/net/enp1s0/statistics/")
                }
            else:
                response["mutations"] = {}
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")


    def make_baseline(self, baseline_runs=(900.0, 910.0), candidate_runs=None, *,
                      env_extra=None):
        specs = self.sequence_specs(baseline_runs, start_run_number=1)
        if candidate_runs is not None:
            specs.extend(
                self.sequence_specs(candidate_runs, start_run_number=1 + len(baseline_runs))
            )
        self.configure_iperf(specs)
        path = self.fx.root / "baseline.json"
        proc = self.run(
            "benchmark", "--lan", "--server", SERVER, "--duration", "1", "--warmup", "0",
            "--runs", str(len(baseline_runs)), "--json",
            env_extra=env_extra or getattr(self, "default_env", None),
        )
        if proc.returncode != 0:
            raise AssertionError(f"baseline benchmark failed: {proc.stderr}\n{proc.stdout}")
        path.write_text(proc.stdout, encoding="utf-8")
        return path, json.loads(proc.stdout)

    def experiment(self, candidate, baseline_path, *extra, env_extra=None):
        env = dict(getattr(self, "default_env", None) or {})
        if env_extra:
            env.update(env_extra)
        return self.run(
            "repair", "experiment", "--candidate", candidate, "--baseline", str(baseline_path),
            "--benchmark-server", SERVER, *extra, "--json", env_extra=env or None,
        )

    def repair_json(self, *args, env_extra=None):
        env = dict(getattr(self, "default_env", None) or {})
        if env_extra:
            env.update(env_extra)
        proc = self.run("repair", *args, "--json", env_extra=env or None)
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise AssertionError(f"repair output not JSON rc={proc.returncode}: {proc.stderr}\n{proc.stdout}") from exc
        return proc, data

    def status(self, env_extra=None):
        return self.repair_json("status", env_extra=env_extra)


ETHTOOL_STATE_SCRIPT = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
root = Path(os.environ["RTL8126_DOCTOR_ROOT"])
state_path = root / "fake_ethtool_state.json"
state = json.loads(state_path.read_text(encoding="utf-8"))
iface = state.get("iface", "enp1s0")
args = sys.argv[1:]
if args == ["--version"]:
    print("ethtool version 6.10")
    raise SystemExit(0)
if args and args[0] == "-s":
    # ethtool -s IFACE autoneg on|off [speed N] [duplex Full|Half]
    rest = args[2:]
    i = 0
    while i < len(rest):
        key = rest[i]
        if key in ("autoneg", "duplex") and i + 1 < len(rest):
            val = rest[i + 1]
            state[key] = val if key == "duplex" else val.lower()
            i += 2
        elif key == "speed" and i + 1 < len(rest):
            state["speed"] = int(rest[i + 1])
            i += 2
        else:
            i += 1
    if state.get("autoneg") == "on":
        state["speed"] = 2500
        state["duplex"] = "Full"
        state["detected"] = "yes"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    raise SystemExit(0)
flag = args[0] if args else ""
target = args[1] if len(args) > 1 else ""
if len(args) == 1 and args[0] == iface:
    print(f"""Settings for {iface}:
Speed: {state['speed']}Mb/s
Duplex: {state['duplex']}
Auto-negotiation: {state['autoneg']}
Port: Twisted Pair
Link detected: {state['detected']}
Supported link modes: 1000baseT/Full
Advertised link modes: 1000baseT/Full
Link partner advertised link modes: 1000baseT/Full
Link partner advertised pause frame use: Symmetric
Link partner advertised auto-negotiation: Yes
""")
    raise SystemExit(0)
if flag == "-i" and target == iface:
    print(f"driver: {state['driver']}\nversion: 10.018.00\nfirmware-version: rtl8126a-2_0.0.2 02/01/24\nbus-info: 0000:01:00.0\n")
    raise SystemExit(0)
if flag == "-l" and target == iface:
    print(f"Channel parameters for {iface}:\nPre-set maximums:\nRX:             4\nTX:             4\nOther:          n/a\nCombined:       4\nCurrent hardware settings:\nRX:             4\nTX:             4\nOther:          n/a\nCombined:       4\n")
    raise SystemExit(0)
if flag == "-g" and target == iface:
    print(f"Ring parameters for {iface}:\nPre-set maximums:\nRX:             4096\nTX:             4096\nCurrent hardware settings:\nRX:             1024\nTX:             1024\n")
    raise SystemExit(0)
if flag == "-c" and target == iface:
    print(f"Coalesce parameters for {iface}:\nAdaptive RX: on  TX: on\nrx-usecs: 50\ntx-usecs: 50\n")
    raise SystemExit(0)
if flag == "-a" and target == iface:
    print(f"Pause parameters for {iface}:\nAutonegotiate: on\nRX: on\nTX: on\n")
    raise SystemExit(0)
if flag == "-k" and target == iface:
    print(f"Features for {iface}:\ntcp-segmentation-offload: on\ngeneric-segmentation-offload: on\nrx-checksumming: on\ntx-checksumming: on\nscatter-gather: on\n")
    raise SystemExit(0)
if flag == "-S" and target == iface:
    print(f"NIC statistics for {iface}:\nrx_packets: 100\ntx_packets: 100\nrx_errors: 0\n")
    raise SystemExit(0)
sys.stderr.write("unsupported fake ethtool args: " + " ".join(args) + "\n")
raise SystemExit(1)
'''


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.rf = RepairFixture()
        self.rf.install_tc(QDISC_RECOVERABLE)

    def tearDown(self):
        self.rf.cleanup()

    def test_successful_reversible_tcp_experiment_keeps_change_without_persistence(self):
        baseline_path, _baseline = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        report = json.loads(proc.stdout)
        exp = report["experiment"]
        self.assertEqual(exp["status"], "KEPT")
        self.assertEqual(exp["evaluation"]["classification"], "PERFORMANCE_IMPROVEMENT")
        self.assertEqual(exp["rollback"], None)
        self.assertEqual(exp["persistence"]["status"], "NOT_PERSISTED")
        # Runtime change is applied, persistence files were not written.
        self.assertEqual(
            (self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control").read_text().strip(),
            "bbr",
        )
        self.assertFalse((self.rf.fx.root / "etc/sysctl.d/99-rtl8126-doctor-bbr.conf").exists())
        self.assertFalse((self.rf.fx.root / "etc/modules-load.d/rtl8126-doctor-bbr.conf").exists())
        # Externally-initiated rollback restores exact original value.
        rb_proc, rb = self.rf.repair_json("rollback", "--experiment", exp["experiment_id"])
        self.assertEqual(rb_proc.returncode, 0, rb_proc.stderr)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        self.assertEqual(
            (self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control").read_text().strip(),
            "cubic",
        )
        snap = Path(rb["experiment"]["backup_dir"])
        self.assertTrue((snap / "original_state.json").is_file())


    def test_regression_rolls_back_to_original(self):
        baseline_path, _ = self.rf.make_baseline(
            (1000.0, 1020.0), candidate_runs=(880.0, 900.0)
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "ROLLED_BACK")
        self.assertEqual(exp["evaluation"]["classification"], "PERFORMANCE_REGRESSION")
        self.assertTrue(exp["evaluation"]["rollback_required"])
        self.assertEqual(
            (self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control").read_text().strip(),
            "cubic",
        )

    def test_candidate_benchmark_failure_rolls_back_applied_change(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0),
            candidate_runs=(
                (0.0, {"rc": 1, "stderr": "iperf3: error - connection refused\n"}),
                (0.0, {"rc": 1, "stderr": "iperf3: error - connection refused\n"}),
            ),
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "ROLLED_BACK")
        self.assertEqual(exp["evaluation"]["classification"], "INCOMPATIBLE")
        self.assertTrue(exp["evaluation"]["rollback_required"])
        self.assertEqual(
            (self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control").read_text().strip(),
            "cubic",
        )

    def test_inconclusive_result_rolls_back(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 920.0), candidate_runs=(910.0, 930.0)
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "ROLLED_BACK")
        self.assertEqual(exp["evaluation"]["classification"], "INCONCLUSIVE_WITHIN_VARIATION")
        self.assertEqual(
            (self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control").read_text().strip(),
            "cubic",
        )

    def test_excessive_variability_is_inconclusive_and_rolled_back(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(500.0, 1000.0)
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "ROLLED_BACK")
        self.assertEqual(exp["evaluation"]["classification"], "INCONCLUSIVE_EXCESSIVE_VARIABILITY")
        self.assertGreater(exp["evaluation"]["max_relative_range_percent"], 25.0)
        self.assertEqual(
            (self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control").read_text().strip(),
            "cubic",
        )

    def test_improvement_with_stability_regression_rolls_back(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0),
            candidate_runs=(
                (1000.0, {"errors_scale_per_run": 100}),
                (1020.0, {"errors_scale_per_run": 100}),
            ),
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "ROLLED_BACK")
        self.assertEqual(exp["evaluation"]["classification"], "STABILITY_REGRESSION")
        self.assertTrue(exp["evaluation"]["stability_regressions"])

    def test_missing_stability_telemetry_is_inconclusive_and_rolled_back(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        self.rf.strip_future_iperf_mutations(keep_tcp=True)
        stat_dir = self.rf.fx.root / "sys/class/net/enp1s0/statistics"
        shutil.rmtree(stat_dir)
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "ROLLED_BACK")
        self.assertEqual(exp["evaluation"]["classification"], "INCONCLUSIVE_STABILITY_UNAVAILABLE")
        self.assertTrue(any("interface error/drop telemetry unavailable" in r for r in exp["evaluation"]["reasons"]))
        self.assertTrue(exp["evaluation"]["stability_evidence"]["candidate"]["interface_errors_drops_available"] is False)
        self.assertTrue(exp["evaluation"]["stability_evidence"]["candidate"]["tcp_retransmissions_available"] is True)
        self.assertEqual(
            (self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control").read_text().strip(),
            "cubic",
        )

    def test_missing_retransmission_telemetry_is_inconclusive_and_rolled_back(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        self.rf.strip_future_iperf_mutations()
        (self.rf.fx.root / "proc/net/snmp").unlink()
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "ROLLED_BACK")
        self.assertEqual(exp["evaluation"]["classification"], "INCONCLUSIVE_STABILITY_UNAVAILABLE")
        self.assertTrue(any("TCP retransmission telemetry unavailable" in r for r in exp["evaluation"]["reasons"]))
        self.assertTrue(exp["evaluation"]["stability_evidence"]["candidate"]["tcp_retransmissions_available"] is False)
        self.assertTrue(exp["evaluation"]["stability_evidence"]["candidate"]["interface_errors_drops_available"] is True)

    def test_both_stability_telemetry_sources_missing_is_inconclusive(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        self.rf.strip_future_iperf_mutations()
        shutil.rmtree(self.rf.fx.root / "sys/class/net/enp1s0/statistics")
        (self.rf.fx.root / "proc/net/snmp").unlink()
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "ROLLED_BACK")
        self.assertEqual(exp["evaluation"]["classification"], "INCONCLUSIVE_STABILITY_UNAVAILABLE")
        reasons = " ".join(exp["evaluation"]["reasons"])
        self.assertIn("interface error/drop telemetry unavailable", reasons)
        self.assertIn("TCP retransmission telemetry unavailable", reasons)

    def test_measured_zero_error_and_retransmission_deltas_allow_improvement_keep(self):
        baseline_path, _ = self.rf.make_baseline(
            (
                (900.0, {"errors_scale_per_run": 0, "retrans_per_run": 0}),
                (910.0, {"errors_scale_per_run": 0, "retrans_per_run": 0}),
            ),
            candidate_runs=(
                (1000.0, {"errors_scale_per_run": 0, "retrans_per_run": 0}),
                (1020.0, {"errors_scale_per_run": 0, "retrans_per_run": 0}),
            ),
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "KEPT")
        self.assertEqual(exp["evaluation"]["classification"], "PERFORMANCE_IMPROVEMENT")
        for side in ("baseline", "candidate"):
            evidence = exp["evaluation"]["stability_evidence"][side]
            self.assertTrue(evidence["interface_errors_drops_available"])
            self.assertTrue(evidence["tcp_retransmissions_available"])
        self.assertEqual(
            (self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control").read_text().strip(),
            "bbr",
        )

    def test_retransmission_telemetry_regression_rolls_back(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0),
            candidate_runs=(
                (1000.0, {"retrans_per_run": 200}),
                (1020.0, {"retrans_per_run": 200}),
            ),
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "ROLLED_BACK")
        self.assertEqual(exp["evaluation"]["classification"], "STABILITY_REGRESSION")
        self.assertTrue(any("TCP retransmission ratio increased" in r for r in exp["evaluation"]["stability_regressions"]))

    def test_qdisc_success_and_reversible_rollback(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        proc = self.rf.experiment("qdisc_mq_fq_pacing", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "KEPT")
        self.assertEqual(exp["declared_change"]["variable"], "qdisc")
        self.assertIn(" fq ", self.rf.tc_show())
        self.assertIn(" 8001: parent 1:1 ", self.rf.tc_show())
        self.assertIn("qdisc fq 8001: parent 1:1", self.rf.tc_show())
        rb_proc, rb = self.rf.repair_json("rollback", "--experiment", exp["experiment_id"])
        self.assertEqual(rb_proc.returncode, 0, rb_proc.stderr)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc mq 1: root", show)
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        self.assertIn(FQ_CODEL_PARAMS, show)

    def test_apply_failure_rolls_back_partial_qdisc_change(self):
        baseline_path, _ = self.rf.make_baseline((900.0, 910.0))
        proc = self.rf.experiment(
            "qdisc_mq_fq_pacing", baseline_path,
            env_extra={"FAKE_TC_FAIL": "pacing"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "ROLLED_BACK")
        self.assertIn("tc failed", exp["error"])
        self.assertEqual(exp["evaluation"]["classification"], "APPLY_FAILED")
        self.assertTrue(exp["rollback"]["success"])
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc mq 1: root", show)
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        self.assertIn(FQ_CODEL_PARAMS, show)
        self.assertNotIn("qdisc fq 8001", show)
        self.assertEqual(len([line for line in self.rf.tc_show().splitlines() if line.strip()]), 2)

    def test_qdisc_reference_fq_is_already_at_target_without_tc_writes(self):
        self.rf.tc_state.write_text(QDISC_DESIRED, encoding="utf-8")
        baseline_path, _ = self.rf.make_baseline((900.0, 910.0))
        before = self.rf.tc_state.read_text(encoding="utf-8")
        proc, plan = self.rf.repair_json("plan", "--baseline", str(baseline_path))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        qdisc_entry = next(
            item for item in plan["plan"]["candidates"]
            if item["candidate"]["id"] == "qdisc_mq_fq_pacing"
        )
        self.assertFalse(qdisc_entry["eligible"])
        self.assertEqual(qdisc_entry["classification"], "ALREADY_AT_TARGET")
        self.assertTrue(qdisc_entry["already_at_target"])
        self.assertIn("ALREADY_AT_TARGET", " ".join(qdisc_entry["reasons"]))
        self.assertNotIn("rollback prerequisite unavailable", " ".join(qdisc_entry["reasons"]))
        proc, no_base_plan = self.rf.repair_json("plan")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        no_base_entry = next(
            item for item in no_base_plan["plan"]["candidates"]
            if item["candidate"]["id"] == "qdisc_mq_fq_pacing"
        )
        self.assertFalse(no_base_entry["eligible"])
        self.assertEqual(no_base_entry["classification"], "ALREADY_AT_TARGET")
        self.assertEqual(no_base_entry["benchmark_requirement"], "OPTIONAL")
        proc = self.rf.experiment("qdisc_mq_fq_pacing", baseline_path)
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "REFUSED")
        self.assertIn("ALREADY_AT_TARGET", report["error"])
        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing"
        )
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        self.assertEqual(report["status"], "REFUSED")
        self.assertIn("ALREADY_AT_TARGET", report["error"])
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), before)
        self.assertFalse(self.rf.tc_log.exists())

    def test_qdisc_custom_fq_topologies_refused_without_tc_writes(self):
        custom_states = [
            f"qdisc mq 1: root \nqdisc fq 8001: parent 1:1 {FQ_PARAMS} maxrate 100Mbit \n",
            f"qdisc mq 1: root \nqdisc fq 9001: parent 1:1 {FQ_PARAMS} \n",
            f"qdisc mq 2: root \nqdisc fq 8001: parent 2:1 {FQ_PARAMS} \n",
            f"qdisc mq 1: root \nqdisc fq_codel 8001: parent 1:1 {FQ_CODEL_PARAMS.replace('10240p', '500p')} \n",
            f"qdisc mq 1: root \nqdisc fq_codel 8002: parent 1:1 {FQ_CODEL_PARAMS} \n",
        ]
        for custom in custom_states:
            self.rf.tc_state.write_text(custom, encoding="utf-8")
            if self.rf.tc_log.exists():
                self.rf.tc_log.unlink()
            state_file = self.rf.fx.root / ".fake_iperf3_state"
            if state_file.exists():
                state_file.unlink()
            baseline_path, _ = self.rf.make_baseline((900.0, 910.0))
            before = self.rf.tc_state.read_text(encoding="utf-8")
            proc, plan = self.rf.repair_json("plan", "--baseline", str(baseline_path))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            qdisc_entry = next(
                item for item in plan["plan"]["candidates"]
                if item["candidate"]["id"] == "qdisc_mq_fq_pacing"
            )
            self.assertFalse(qdisc_entry["eligible"])
            self.assertNotEqual(qdisc_entry["classification"], "ALREADY_AT_TARGET")
            self.assertIn("not the exact recoverable", " ".join(qdisc_entry["reasons"]))
            proc = self.rf.experiment("qdisc_mq_fq_pacing", baseline_path)
            self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
            self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), before)
            self.assertFalse(self.rf.tc_log.exists())

    def test_qdisc_exact_fq_snapshot_roundtrip_and_exact_restore(self):
        self.rf.tc_state.write_text(QDISC_DESIRED, encoding="utf-8")
        self.rf.fx.cmd_file.write_text(json.dumps(self.rf.fx.commands), encoding="utf-8")
        env = {
            "PATH": str(self.rf.fx.bin),
            "RTL8126_DOCTOR_ROOT": str(self.rf.fx.root),
            "DOCTOR_FAKE_COMMANDS": str(self.rf.fx.cmd_file),
            "LC_ALL": "C",
            "LANG": "C",
        }
        env.update(self.rf.default_env)
        with mock.patch.dict(os.environ, env, clear=False):
            root = DoctorRoot()
            redactor = Redactor(root)
            ctx = build_repair_context(root, redactor, IFACE)
            candidate = get_candidate("qdisc_mq_fq_pacing")
            snapshot = capture_state(candidate, ctx)
            self.assertTrue(_qdisc_desired_supported(snapshot))
            self.assertFalse(_qdisc_original_supported(snapshot))
            self.assertEqual(snapshot["root_kind"], "mq")
            self.assertEqual(snapshot["root_handle"], "1:")
            self.assertEqual(snapshot["leaf_kind"], "fq")
            self.assertEqual(snapshot["leaf_handle"], "8001:")
            self.assertEqual(snapshot["leaf_parent"], "1:1")
            self.assertEqual(snapshot["leaf_parameters"], FQ_PARAMS)
            roundtrip = json.loads(json.dumps(snapshot))
            self.assertEqual(roundtrip, snapshot)
            self.assertTrue(state_matches(candidate, roundtrip, snapshot))
            # Restore from a drifted state reconstructs fq type/params, not fq_codel.
            self.rf.tc_state.write_text(QDISC_RECOVERABLE, encoding="utf-8")
            _run_qdisc_restore(candidate, ctx, snapshot)
            show = " ".join(self.rf.tc_show().split())
            self.assertIn("qdisc fq 8001: parent 1:1", show)
            self.assertIn(FQ_PARAMS, show)
            self.assertNotIn("fq_codel", show)
            log = self.rf.tc_log.read_text(encoding="utf-8")
            self.assertIn("handle 8001: fq limit 10000 flow_limit 100 ", log)
            self.assertNotIn("10000p", log)
            self.assertNotIn("flow_limit 100p", log)
            restored = capture_state(candidate, ctx)
            self.assertTrue(state_matches(candidate, restored, snapshot))

    def test_qdisc_restore_parameter_conversion_is_parameter_aware(self):
        codel_tokens = FQ_CODEL_PARAMS.split()
        codel_converted = _qdisc_restore_parameters("fq_codel", FQ_CODEL_PARAMS)
        self.assertEqual(len(codel_converted), len(codel_tokens))
        limit_index = codel_tokens.index("limit") + 1
        self.assertEqual(codel_tokens[limit_index], "10240p")
        self.assertEqual(codel_converted[limit_index], "10240")
        self.assertEqual(
            codel_converted[:limit_index] + codel_converted[limit_index + 1:],
            codel_tokens[:limit_index] + codel_tokens[limit_index + 1:],
        )
        self.assertNotIn("10240p", codel_converted)

        fq_tokens = FQ_PARAMS.split()
        fq_converted = _qdisc_restore_parameters("fq", FQ_PARAMS)
        self.assertEqual(len(fq_converted), len(fq_tokens))
        self.assertEqual(
            [(before, after) for before, after in zip(fq_tokens, fq_converted) if before != after],
            [("10000p", "10000"), ("100p", "100")],
        )
        self.assertNotIn("10000p", fq_converted)
        self.assertNotIn("100p", fq_converted)

    def test_qdisc_restore_parameter_conversion_rejects_invalid_representations(self):
        invalid_codel = [
            FQ_CODEL_PARAMS.replace("limit 10240p", "limit 10240x"),
            FQ_CODEL_PARAMS.replace("limit 10240p", "limit 10240"),
            FQ_CODEL_PARAMS.replace("limit 10240p", "limit 10240p extra"),
            FQ_CODEL_PARAMS + " maxrate 100Mbit",
            FQ_CODEL_PARAMS.replace("drop_batch 64", "drop_batch 32"),
            FQ_CODEL_PARAMS.replace("drop_batch 64", ""),
            FQ_CODEL_PARAMS + " ecn",
            FQ_CODEL_PARAMS.replace("limit 10240p", "limit 10240p;rm"),
            FQ_CODEL_PARAMS.replace("flows 1024", "flows 1024 flows 1024"),
        ]
        for params in invalid_codel:
            with self.subTest(params=params):
                with self.assertRaises(ApplyError):
                    _qdisc_restore_parameters("fq_codel", params)
        for params in (
            "",
            None,
            123,
        ):
            with self.subTest(params=params):
                with self.assertRaises(ApplyError):
                    _qdisc_restore_parameters("fq_codel", params)
        with self.assertRaises(ApplyError):
            _qdisc_restore_parameters("fq", FQ_PARAMS.replace("flow_limit 100p", "flow_limit 100x"))
        with self.assertRaises(ApplyError):
            _qdisc_restore_parameters("fq", FQ_PARAMS.replace("limit 10000p", "limit 10000"))
        with self.assertRaises(ApplyError):
            _qdisc_restore_parameters("unknown", FQ_CODEL_PARAMS)

    def test_qdisc_root_only_recovery_converts_arguments_and_repeat_is_noop(self):
        self.rf.fx.cmd_file.write_text(json.dumps(self.rf.fx.commands), encoding="utf-8")
        env = {
            "PATH": str(self.rf.fx.bin),
            "RTL8126_DOCTOR_ROOT": str(self.rf.fx.root),
            "DOCTOR_FAKE_COMMANDS": str(self.rf.fx.cmd_file),
            "LC_ALL": "C",
            "LANG": "C",
        }
        env.update(self.rf.default_env)
        with mock.patch.dict(os.environ, env, clear=False):
            root = DoctorRoot()
            redactor = Redactor(root)
            ctx = build_repair_context(root, redactor, IFACE)
            candidate = get_candidate("qdisc_mq_fq_pacing")
            original = capture_state(candidate, ctx)
            self.assertEqual(original["leaf_parameters"], FQ_CODEL_PARAMS)
            # Interruption immediately after deleting the target leaf leaves root-only state.
            self.rf.tc_state.write_text("qdisc mq 1: root \n", encoding="utf-8")
            if self.rf.tc_log.exists():
                self.rf.tc_log.unlink()
            _run_qdisc_restore(candidate, ctx, original)
            restored_show = self.rf.tc_show()
            self.assertEqual(" ".join(restored_show.split()), " ".join(QDISC_RECOVERABLE.split()))
            restored = capture_state(candidate, ctx)
            self.assertTrue(state_matches(candidate, restored, original))
            self.assertEqual(restored["leaf_parameters"], FQ_CODEL_PARAMS)
            log = self.rf.tc_log.read_text(encoding="utf-8")
            self.assertIn(
                "qdisc add dev enp1s0 parent 1:1 handle 8001: fq_codel limit 10240 flows 1024 ",
                log,
            )
            self.assertNotIn("10240p", log)
            self.assertNotIn("qdisc del", log)
            log_before = self.rf.tc_log.read_text(encoding="utf-8")
            _run_qdisc_restore(candidate, ctx, original)
            self.assertEqual(self.rf.tc_log.read_text(encoding="utf-8"), log_before)
            self.assertEqual(self.rf.tc_show(), restored_show)

    def test_invalid_captured_parameters_fail_safe_without_tc_mutation(self):
        self.rf.fx.cmd_file.write_text(json.dumps(self.rf.fx.commands), encoding="utf-8")
        env = {
            "PATH": str(self.rf.fx.bin),
            "RTL8126_DOCTOR_ROOT": str(self.rf.fx.root),
            "DOCTOR_FAKE_COMMANDS": str(self.rf.fx.cmd_file),
            "LC_ALL": "C",
            "LANG": "C",
        }
        env.update(self.rf.default_env)
        with mock.patch.dict(os.environ, env, clear=False):
            root = DoctorRoot()
            redactor = Redactor(root)
            ctx = build_repair_context(root, redactor, IFACE)
            candidate = get_candidate("qdisc_mq_fq_pacing")
            original = capture_state(candidate, ctx)
            invalid = copy.deepcopy(original)
            invalid["leaf_parameters"] = FQ_CODEL_PARAMS.replace("limit 10240p", "limit 10240x")
            self.rf.tc_state.write_text(QDISC_DESIRED, encoding="utf-8")
            if self.rf.tc_log.exists():
                self.rf.tc_log.unlink()
            with self.assertRaises(ApplyError):
                _run_qdisc_restore(candidate, ctx, invalid)
            self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), QDISC_DESIRED)
            self.assertFalse(self.rf.tc_log.exists())

    def test_qdisc_supported_start_is_eligible_and_validated_without_benchmark(self):
        self.assertFalse((self.rf.fx.bin / "iperf3").exists())
        self.assertFalse((self.rf.fx.bin / "speedtest").exists())
        etc_root = self.rf.fx.root / "etc"
        etc_before = sorted(
            str(path.relative_to(self.rf.fx.root))
            for path in etc_root.rglob("*") if path.is_file()
        )
        proc, plan = self.rf.repair_json("plan")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(plan["plan"]["baseline_requirement"]["provided"], False)
        self.assertIn("qdisc_mq_fq_pacing", plan["plan"]["baseline_requirement"]["optional_for"])
        qdisc_entry = next(
            item for item in plan["plan"]["candidates"]
            if item["candidate"]["id"] == "qdisc_mq_fq_pacing"
        )
        self.assertTrue(qdisc_entry["eligible"], qdisc_entry["reasons"])
        self.assertEqual(qdisc_entry["classification"], "ELIGIBLE")
        self.assertEqual(qdisc_entry["benchmark_requirement"], "OPTIONAL")
        self.assertEqual(qdisc_entry["reasons"], [])
        tcp_entry = next(
            item for item in plan["plan"]["candidates"]
            if item["candidate"]["id"] == "tcp_congestion_bbr"
        )
        self.assertFalse(tcp_entry["eligible"])
        self.assertTrue(any("baseline" in r for r in tcp_entry["reasons"]))
        proc, refused = self.rf.repair_json(
            "experiment", "--candidate", "tcp_congestion_bbr"
        )
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        self.assertEqual(refused["status"], "REFUSED")
        self.assertIn("--baseline", refused["error"])
        self.assertIn("benchmark baseline", refused["error"])
        proc, refused = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing", "--save-best"
        )
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        self.assertIn("--save-best requires a valid benchmark baseline", refused["error"])
        self.assertFalse(self.rf.tc_log.exists())

        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue(report["changed_configuration"])
        exp = report["experiment"]
        self.assertEqual(exp["status"], "VALIDATED")
        self.assertEqual(exp["evaluation"]["classification"], "VALIDATED_CONFIGURATION")
        self.assertEqual(exp["benchmark_mode"], "CONFIGURATION_ONLY")
        self.assertEqual(exp["baseline_provided"], False)
        self.assertEqual(exp["persistence"]["status"], "NOT_PERSISTED")
        self.assertTrue(exp["verification"]["qdisc_target_valid"])
        self.assertTrue(exp["verification"]["interface_operational"])
        self.assertTrue(exp["verification"]["driver_binding_unchanged"])
        self.assertTrue(exp["verification"]["link_state_unchanged"])
        self.assertTrue(exp["verification"]["route_network_manager_unchanged"])
        self.assertTrue(exp["verification"]["snapshot_valid"])
        self.assertIn("no benchmark baseline was supplied", " ".join(exp["evaluation"]["reasons"]))
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc mq 1: root", show)
        self.assertIn("qdisc fq 8001: parent 1:1", show)
        self.assertIn(FQ_PARAMS, show)
        self.assertNotIn("fq_codel", show)
        self.assertNotIn("maxrate", show)
        snap = Path(exp["backup_dir"])
        self.assertTrue((snap / "original_state.json").is_file())
        self.assertTrue((snap / "applied_state.json").is_file())
        self.assertFalse((snap / "baseline.json").exists())
        self.assertFalse((snap / "candidate.json").exists())
        etc_after = sorted(
            str(path.relative_to(self.rf.fx.root))
            for path in etc_root.rglob("*") if path.is_file()
        )
        self.assertEqual(etc_after, etc_before)
        journal = json.loads(
            (self.rf.fx.root / "var/lib/rtl8126-doctor/experiments" / f"{exp['experiment_id']}.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(journal["persistence"], {"status": "NOT_PERSISTED", "automatic": False})
        self.assertEqual(len(journal["snapshot_sha256"]), 64)
        proc, status = self.rf.repair_json("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(status["live_configuration"]["qdisc_classification"], "ALREADY_AT_TARGET")
        self.assertEqual(status["last_applied_repair"]["experiment_id"], exp["experiment_id"])
        self.assertEqual(status["last_applied_repair"]["status"], "VALIDATED")
        self.assertEqual(status["available_rollback_snapshot"], exp["backup_dir"])
        self.assertIsNone(status["rollback_verified"])
        self.assertFalse(status["recovery_required"])

    def test_guided_qdisc_repair_without_benchmark_creates_validated_result(self):
        proc, report = self.rf.repair_json(
            "--guided", "--max-experiments", "1",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        session = report["session"]
        self.assertEqual(session["status"], "STOPPED")
        self.assertEqual(session["stopped_reason"], "max_experiments_reached")
        self.assertEqual(len(session["experiments"]), 1)
        exp = session["experiments"][0]
        self.assertEqual(exp["candidate_id"], "qdisc_mq_fq_pacing")
        self.assertEqual(exp["status"], "VALIDATED")
        self.assertEqual(exp["evaluation"]["classification"], "VALIDATED_CONFIGURATION")
        self.assertIn("qdisc fq 8001: parent 1:1", " ".join(self.rf.tc_show().split()))
        self.assertEqual(exp["persistence"]["status"], "NOT_PERSISTED")

    def test_qdisc_post_apply_safety_failure_restores_exact_original(self):
        # Install a tc wrapper that degrades carrier immediately after the fq
        # target is applied, proving the post-apply safety gate rolls back.
        fake_tc = self.rf.fx.bin / "_fake_tc_impl.py"
        shutil.copyfile(TESTS_DIR / "fake_tc.py", fake_tc)
        wrapper = self.rf.fx.bin / "tc"
        wrapper.write_text(
            "#!/usr/bin/env python3\n"
            "import os, pathlib, runpy, sys\n"
            "impl = pathlib.Path(__file__).with_name('_fake_tc_impl.py')\n"
            "rc = 0\n"
            "try:\n"
            "    runpy.run_path(str(impl), run_name='__main__')\n"
            "except SystemExit as exc:\n"
            "    rc = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)\n"
            "if rc == 0 and os.environ.get('FAKE_TC_DEGRADE_CARRIER') == '1' and 'add' in sys.argv and 'fq' in sys.argv and 'pacing' in sys.argv:\n"
            "    root = pathlib.Path(os.environ['RTL8126_DOCTOR_ROOT'])\n"
            "    (root / 'sys/class/net/enp1s0/carrier').write_text('0\\n', encoding='utf-8')\n"
            "raise SystemExit(rc)\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing",
            env_extra={"FAKE_TC_DEGRADE_CARRIER": "1"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = report["experiment"]
        self.assertEqual(exp["status"], "ROLLED_BACK")
        self.assertEqual(exp["evaluation"]["classification"], "POST_APPLY_VALIDATION_FAILED")
        self.assertIn("carrier state degraded", " ".join(exp["evaluation"]["reasons"]))
        self.assertFalse(exp["verification"]["link_state_unchanged"])
        self.assertTrue(exp["rollback"]["success"])
        self.assertTrue(exp["qdisc_restored"])
        self.assertTrue(exp["rollback"]["qdisc_restored"])
        self.assertTrue(any("carrier/link state" in item for item in exp["environment_attention"]))
        self.assertFalse(exp["environment_verification"]["link_state_healthy"])
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc mq 1: root", show)
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        self.assertIn(FQ_CODEL_PARAMS, show)
        self.assertNotIn("qdisc fq 8001", show)

    def test_qdisc_missing_required_safety_evidence_refused_without_mutation(self):
        self.rf.fx.remove_fake_command("ethtool")
        before = self.rf.tc_state.read_text(encoding="utf-8")
        proc, plan = self.rf.repair_json("plan")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        qdisc_entry = next(
            item for item in plan["plan"]["candidates"]
            if item["candidate"]["id"] == "qdisc_mq_fq_pacing"
        )
        self.assertFalse(qdisc_entry["eligible"])
        self.assertIn("required link safety evidence unavailable", " ".join(qdisc_entry["reasons"]))
        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing"
        )
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        self.assertEqual(report["status"], "REFUSED")
        self.assertIn("required link safety evidence unavailable", report["error"])
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), before)
        self.assertFalse(self.rf.tc_log.exists())

    def test_qdisc_snapshot_corruption_prevents_application(self):
        before = self.rf.tc_state.read_text(encoding="utf-8")
        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing",
            env_extra={"RTL8126_DOCTOR_TEST_CORRUPT_ORIGINAL_SNAPSHOT_BEFORE_VERIFY": "1"},
        )
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        exp = report["experiment"]
        self.assertEqual(exp["status"], "FAILED")
        self.assertIn("snapshot verification failed before apply", exp["error"])
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), before)
        self.assertFalse(self.rf.tc_log.exists())

    def test_qdisc_rollback_after_interface_rename_uses_device_identity(self):
        self.rf.install_ethtool_state(speed=5000, duplex="Full", autoneg="on")
        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = report["experiment"]
        self.assertEqual(exp["status"], "VALIDATED")
        self.assertIn("qdisc fq 8001: parent 1:1", " ".join(self.rf.tc_show().split()))
        self.rf.rename_interface("enp1s0", "renamed0")
        proc, rb = self.rf.repair_json(
            "rollback", "--experiment", exp["experiment_id"], "--include-sensitive",
            env_extra={"FAKE_TC_STATE": str(self.rf.tc_state), "FAKE_TC_LOG": str(self.rf.tc_log)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        self.assertEqual(rb["experiment"]["rollback"]["success"], True)
        self.assertTrue(rb["rollback_verified"])
        self.assertFalse(rb["recovery_required"])
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc mq 1: root", show)
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        self.assertIn(FQ_CODEL_PARAMS, show)
        attention = rb["experiment"]["interface_attention"]
        self.assertEqual(attention["status"], "ATTENTION_REQUIRED")
        self.assertEqual(attention["observed_interfaces"], ["renamed0"])
        self.assertEqual(rb["live_configuration"]["qdisc_classification"], "RECOVERABLE_MQ1_FQ_CODEL")

    def test_qdisc_recovery_available_after_process_exit(self):
        env = dict(self.rf.default_env)
        env["RTL8126_DOCTOR_TEST_CRASH_AFTER_APPLY"] = "1"
        proc = self.rf.run(
            "repair", "experiment", "--candidate", "qdisc_mq_fq_pacing", "--json",
            env_extra=env,
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        self.assertIn("qdisc fq 8001: parent 1:1", " ".join(self.rf.tc_show().split()))
        journal_path = sorted(
            (self.rf.fx.root / "var/lib/rtl8126-doctor/experiments").glob("exp-*.json")
        )[0]
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        self.assertEqual(journal["status"], "APPLIED")
        proc, status = self.rf.repair_json("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(status["pending_recovery"]), 1)
        self.assertTrue(status["recovery_required"])
        proc, rb = self.rf.repair_json(
            "rollback", "--experiment", journal["experiment_id"]
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        self.assertTrue(rb["rollback_verified"])
        self.assertFalse(rb["recovery_required"])
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        self.assertIn(FQ_CODEL_PARAMS, show)

    def test_missing_rollback_prerequisites_refused(self):
        normal = (
            "qdisc mq 0: root \n"
            f"qdisc fq_codel 0: parent :1 {FQ_CODEL_PARAMS} \n"
        )
        self.rf.tc_state.write_text(normal, encoding="utf-8")
        baseline_path, _ = self.rf.make_baseline((900.0, 910.0))
        proc, plan = self.rf.repair_json("plan", "--baseline", str(baseline_path))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        qdisc_entry = next(
            item for item in plan["plan"]["candidates"]
            if item["candidate"]["id"] == "qdisc_mq_fq_pacing"
        )
        self.assertFalse(qdisc_entry["eligible"])
        self.assertIn("exact recoverable mq", " ".join(qdisc_entry["reasons"]))
        proc = self.rf.experiment("qdisc_mq_fq_pacing", baseline_path)
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "REFUSED")
        self.assertIn("qdisc", report["error"])
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), normal)

        # Read-only runtime tcp path also fails rollback-readiness preflight.
        tcp_path = self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control"
        tcp_path.chmod(0o444)
        try:
            proc, plan = self.rf.repair_json("plan", "--baseline", str(baseline_path))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            tcp_entry = next(
                item for item in plan["plan"]["candidates"]
                if item["candidate"]["id"] == "tcp_congestion_bbr"
            )
            self.assertFalse(tcp_entry["eligible"])
            self.assertIn("not writable", " ".join(tcp_entry["reasons"]))
            proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
            self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
            self.assertIn("not writable", json.loads(proc.stdout)["error"])
        finally:
            tcp_path.chmod(0o644)

    def test_unrelated_drift_refused_before_apply(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        # Change qdisc after baseline generation; tcp experiment must refuse.
        self.rf.tc_state.write_text(
            "qdisc mq 1: root \n"
            "qdisc fq 8001: parent 1:1 limit 10000p flow_limit 100p buckets 1024 "
            "orphan_mask 1023 bands 3 priomap 1 2 2 2 1 2 0 0 1 1 1 1 1 1 1 1 "
            "weights 589824 196608 65536 quantum 3028b initial_quantum 15140b "
            "low_rate_threshold 550Kbit refill_delay 40ms timer_slack 10us "
            "horizon 10s horizon_drop offload_horizon 0us \n",
            encoding="utf-8",
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "REFUSED")
        self.assertIn("qdisc", report["error"])
        self.assertEqual(
            (self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control").read_text().strip(),
            "cubic",
        )
        experiments_dir = self.rf.fx.root / "var/lib/rtl8126-doctor/experiments"
        self.assertFalse(experiments_dir.exists() and any(experiments_dir.glob("exp-*.json")))

    def test_link_high_risk_requires_approval_then_keeps_and_rolls_back(self):
        self.rf.install_ethtool_state(speed=1000, duplex="Full", autoneg="off")
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1180.0, 1200.0)
        )
        proc = self.rf.experiment("link_autonegotiation_on", baseline_path)
        self.assertEqual(proc.returncode, 5, proc.stderr + proc.stdout)
        refused = json.loads(proc.stdout)
        self.assertEqual(refused["status"], "AWAITING_APPROVAL")
        self.assertEqual(refused["awaiting_approval"], "link_autonegotiation_on")
        self.assertFalse(refused["changed_configuration"])
        state = json.loads(self.rf.ethtool_state.read_text(encoding="utf-8"))
        self.assertEqual(state["autoneg"], "off")
        self.assertEqual(state["speed"], 1000)

        proc = self.rf.experiment(
            "link_autonegotiation_on", baseline_path,
            "--approve-high", "link_autonegotiation_on",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "KEPT")
        self.assertEqual(exp["evaluation"]["classification"], "PERFORMANCE_IMPROVEMENT")
        self.assertEqual(exp["declared_change"]["variable"], "link_autonegotiation")
        state = json.loads(self.rf.ethtool_state.read_text(encoding="utf-8"))
        self.assertEqual(state["autoneg"], "on")
        self.assertEqual(state["speed"], 2500)
        rb_proc, rb = self.rf.repair_json("rollback", "--experiment", exp["experiment_id"])
        self.assertEqual(rb_proc.returncode, 0, rb_proc.stderr)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        state = json.loads(self.rf.ethtool_state.read_text(encoding="utf-8"))
        self.assertEqual(state["autoneg"], "off")
        self.assertEqual(state["speed"], 1000)
        self.assertEqual(state["duplex"], "Full")

    def test_repair_schema_document_and_report_shape(self):
        schema_path = REPO / "docs" / "repair-schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertEqual(schema["properties"]["schema_version"]["const"], "1.0")
        proc, plan_report = self.rf.repair_json("plan")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for key in schema["required"]:
            self.assertIn(key, plan_report, f"missing schema-required key {key}")
        self.assertIn(plan_report["action"], schema["properties"]["action"]["enum"])
        self.assertIn(plan_report["status"], schema["properties"]["status"]["enum"])
        self.assertIn(plan_report["tool"]["mode"], ("repair",))
        plan_schema = schema["properties"]["plan"]
        for key in plan_schema["required"]:
            self.assertIn(key, plan_report["plan"], f"missing plan key {key}")
        candidate_schema = plan_schema["properties"]["candidates"]["items"]
        for entry in plan_report["plan"]["candidates"]:
            for key in candidate_schema["required"]:
                self.assertIn(key, entry)
            for key in candidate_schema["properties"]["candidate"]["required"]:
                self.assertIn(key, entry["candidate"])
            self.assertIn(
                entry["candidate"]["risk"],
                candidate_schema["properties"]["candidate"]["properties"]["risk"]["enum"],
            )
        self.assertTrue((REPO / "docs" / "REPAIR.md").is_file())

    def test_critical_candidate_always_refused(self):
        proc, plan = self.rf.repair_json("plan")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        candidate_ids = {item["candidate"]["id"] for item in plan["plan"]["candidates"]}
        self.assertNotIn("critical_boot_driver_blacklist", candidate_ids)
        self.assertEqual(
            plan["plan"]["excluded_critical"][0]["candidate_id"],
            "critical_boot_driver_blacklist",
        )
        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "critical_boot_driver_blacklist",
            "--approve-high", "critical_boot_driver_blacklist",
        )
        self.assertEqual(proc.returncode, 6, proc.stderr + proc.stdout)
        self.assertEqual(report["status"], "CRITICAL_REFUSED")
        self.assertFalse(report["changed_configuration"])

    def test_driver_high_risk_experiment_uses_helper_with_approval_and_rolls_back(self):
        driver_env = self.rf.install_driver_helper_support()
        self.rf.fx.set_kernel_log([
            "r8169 0000:01:00.0 enp1s0: NETDEV WATCHDOG: transmit queue 0 timed out 5004 ms",
        ])
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        plan_proc, plan = self.rf.repair_json(
            "plan", "--baseline", str(baseline_path), env_extra=driver_env
        )
        self.assertEqual(plan_proc.returncode, 0, plan_proc.stderr)
        driver_entry = next(
            item for item in plan["plan"]["candidates"]
            if item["candidate"]["id"] == "driver_r8126_binding"
        )
        self.assertTrue(driver_entry["eligible"], driver_entry["reasons"])
        self.assertTrue(driver_entry["requires_individual_high_risk_approval"])
        self.assertEqual(self.rf.driver_link_name(), "r8169")

        proc = self.rf.experiment(
            "driver_r8126_binding", baseline_path,
            "--approve-high", "driver_r8126_binding",
            env_extra=driver_env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "KEPT")
        self.assertEqual(exp["declared_change"], {"variable": "driver", "from": "r8169", "to": "r8126"})
        self.assertEqual(self.rf.driver_link_name(), "r8126")
        override = (self.rf.fx.root / "sys/bus/pci/devices" / BDF / "driver_override").read_text().strip()
        self.assertEqual(override, "r8126")

        rb_proc, rb = self.rf.repair_json(
            "rollback", "--experiment", exp["experiment_id"], env_extra=driver_env
        )
        self.assertEqual(rb_proc.returncode, 0, rb_proc.stderr + rb_proc.stdout)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        self.assertEqual(self.rf.driver_link_name(), "r8169")
        override = (self.rf.fx.root / "sys/bus/pci/devices" / BDF / "driver_override").read_text()
        self.assertEqual(override.strip(), "")
        self.assertTrue((Path(exp["backup_dir"]) / "original_state.json").is_file())

    def test_driver_rollback_succeeds_without_original_interface(self):
        exp, driver_env = self.rf.keep_driver_experiment()
        self.rf.remove_interface()
        proc, rb = self.rf.repair_json(
            "rollback", "--experiment", exp["experiment_id"], env_extra=driver_env
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        self.assertEqual(self.rf.driver_link_name(), "r8169")
        attention = rb["experiment"]["interface_attention"]
        self.assertEqual(attention["status"], "ATTENTION_REQUIRED")
        self.assertFalse(attention["present"])
        self.assertEqual(attention["observed_interfaces"], [])
        self.assertIn("Verify udev/NetworkManager", attention["reason"])
        self.assertTrue((Path(exp["backup_dir"]) / "original_state.json").is_file())

    def test_driver_rollback_succeeds_when_interface_is_renamed(self):
        exp, driver_env = self.rf.keep_driver_experiment()
        self.rf.rename_interface("enp1s0", "renamed0")
        proc, rb = self.rf.repair_json(
            "rollback", "--experiment", exp["experiment_id"],
            "--include-sensitive", env_extra=driver_env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        self.assertEqual(self.rf.driver_link_name(), "r8169")
        attention = rb["experiment"]["interface_attention"]
        self.assertEqual(attention["status"], "ATTENTION_REQUIRED")
        self.assertEqual(attention["original_interface"], "enp1s0")
        self.assertFalse(attention["present"])
        self.assertEqual(attention["observed_interfaces"], ["renamed0"])
        self.assertIn("renamed0", attention["reason"])

    def test_interrupted_driver_recovery_without_original_interface(self):
        driver_env = self.rf.install_driver_helper_support()
        self.rf.fx.set_kernel_log([
            "r8169 0000:01:00.0 enp1s0: NETDEV WATCHDOG: transmit queue 0 timed out 5004 ms",
        ])
        baseline_path, _ = self.rf.make_baseline((900.0, 910.0))
        crash_env = dict(driver_env)
        crash_env["RTL8126_DOCTOR_TEST_CRASH_AFTER_APPLY"] = "1"
        proc = self.rf.experiment(
            "driver_r8126_binding", baseline_path,
            "--approve-high", "driver_r8126_binding",
            env_extra=crash_env,
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        self.assertEqual(self.rf.driver_link_name(), "r8126")
        self.rf.remove_interface()
        journals = sorted((self.rf.fx.root / "var/lib/rtl8126-doctor/experiments").glob("exp-*.json"))
        self.assertEqual(len(journals), 1)
        before_bytes = journals[0].read_bytes()

        proc, status = self.rf.repair_json("status", env_extra=driver_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(status["pending_recovery"]), 1)
        self.assertEqual(status["pending_recovery"][0]["action"], "recover")
        self.assertEqual(status["experiments"][0]["status"], "BENCHMARKING")
        self.assertEqual(journals[0].read_bytes(), before_bytes)
        self.assertEqual(self.rf.driver_link_name(), "r8126")

        proc, recovered = self.rf.repair_json("recover", env_extra=driver_env)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(recovered["status"], "RECOVERED")
        self.assertEqual(len(recovered["pending_before"]), 1)
        self.assertEqual(recovered["pending_before"][0]["status"], "BENCHMARKING")
        self.assertEqual(recovered["recovered"][0]["status"], "ROLLED_BACK")
        self.assertEqual(recovered["recovered"][0]["action"], "recovered")
        self.assertEqual(self.rf.driver_link_name(), "r8169")
        attention = recovered["experiments"][0]["interface_attention"]
        self.assertEqual(attention["status"], "ATTENTION_REQUIRED")
        proc, again = self.rf.repair_json("recover", env_extra=driver_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(again["pending_before"], [])
        self.assertEqual(again["recovered"], [])

    def test_failed_driver_rollback_retains_snapshot_and_retry_succeeds(self):
        exp, driver_env = self.rf.keep_driver_experiment()
        self.rf.remove_interface()
        fail_env = dict(driver_env)
        fail_env["FAIL_BIND"] = "r8169"
        proc, failed = self.rf.repair_json(
            "rollback", "--experiment", exp["experiment_id"], env_extra=fail_env
        )
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        failed_exp = failed["experiment"]
        self.assertEqual(failed_exp["status"], "ROLLBACK_FAILED")
        self.assertFalse(failed_exp["rollback"]["success"])
        self.assertIn("Manual recovery may be required", failed_exp["manual_recovery"])
        self.assertEqual(self.rf.driver_link_name(), "none")
        snap = Path(exp["backup_dir"])
        for name in ("original_state.json", "baseline.json", "applied_state.json", "candidate.json"):
            self.assertTrue((snap / name).is_file(), name)

        proc, retried = self.rf.repair_json(
            "rollback", "--experiment", exp["experiment_id"], env_extra=driver_env
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(retried["experiment"]["status"], "ROLLED_BACK")
        self.assertTrue(retried["experiment"]["rollback"]["success"])
        self.assertEqual(self.rf.driver_link_name(), "r8169")
        self.assertEqual(
            (self.rf.fx.root / "sys/bus/pci/devices" / BDF / "driver_override").read_text().strip(),
            "",
        )
        self.assertEqual(retried["experiment"]["interface_attention"]["status"], "ATTENTION_REQUIRED")
        self.assertTrue((snap / "original_state.json").is_file())

    def test_driver_recovery_refuses_unexpected_driver_and_wrong_pci_identity(self):
        exp, driver_env = self.rf.keep_driver_experiment()
        dev_dir = self.rf.fx.root / "sys/bus/pci/devices" / BDF
        driver_link = dev_dir / "driver"
        hook_log = self.rf.fx.root / "hook.log"
        before_hook = hook_log.read_text(encoding="utf-8") if hook_log.exists() else ""

        unexpected_drv = self.rf.fx.root / "sys/bus/pci/drivers/e1000e"
        unexpected_drv.mkdir(parents=True, exist_ok=True)
        (unexpected_drv / "bind").write_text("", encoding="utf-8")
        driver_link.unlink()
        os.symlink(str(unexpected_drv), driver_link)
        proc, refused = self.rf.repair_json(
            "rollback", "--experiment", exp["experiment_id"], env_extra=driver_env
        )
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        self.assertEqual(refused["status"], "REFUSED")
        self.assertIn("unexpected current driver 'e1000e'", refused["error"])
        self.assertEqual(self.rf.driver_link_name(), "e1000e")
        after_hook = hook_log.read_text(encoding="utf-8") if hook_log.exists() else ""
        self.assertEqual(after_hook, before_hook)

        driver_link.unlink()
        os.symlink(str(self.rf.fx.root / "sys/bus/pci/drivers/r8126"), driver_link)
        self.rf.fx.write_root(f"sys/bus/pci/devices/{BDF}/vendor", "0x8086\n")
        proc, refused = self.rf.repair_json(
            "rollback", "--experiment", exp["experiment_id"], env_extra=driver_env
        )
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        self.assertEqual(refused["status"], "REFUSED")
        self.assertIn("not RTL8126 0x10ec:0x8126", refused["error"])
        self.assertEqual(self.rf.driver_link_name(), "r8126")
        after_hook = hook_log.read_text(encoding="utf-8") if hook_log.exists() else ""
        self.assertEqual(after_hook, before_hook)
        self.assertTrue((Path(exp["backup_dir"]) / "original_state.json").is_file())

    def test_driver_preflight_rejects_versions_builds_flags_and_load_failures(self):
        driver_env = self.rf.install_driver_helper_support()
        modinfo = self.rf.fx.commands["modinfo"]
        build_log = self.rf.driver_build_log
        valid_log = build_log.read_text(encoding="utf-8")
        old_version = modinfo["-F version r8126"]
        old_vermagic_r8126 = modinfo["-F vermagic r8126"]
        old_metadata = modinfo["r8126"]
        r8126_bind = self.rf.fx.root / "sys/bus/pci/drivers/r8126/bind"
        r8169_bind = self.rf.fx.root / "sys/bus/pci/drivers/r8169/bind"

        def assert_reason(expected, env=None):
            entry = self.rf.driver_plan_entry(env or driver_env)
            self.assertFalse(entry["eligible"])
            self.assertIn(expected, " ".join(entry["reasons"]))

        modinfo["-F version r8126"] = "9.9.9\n"
        assert_reason("r8126 version is '9.9.9'")
        modinfo["-F version r8126"] = old_version

        build_log.write_text(valid_log + "make: *** [Makefile:1: all] Error 2\n", encoding="utf-8")
        assert_reason("did not succeed")
        build_log.write_text(valid_log, encoding="utf-8")

        build_log.unlink()
        assert_reason("No DKMS build log found")
        build_log.write_text(valid_log, encoding="utf-8")

        modinfo["-F vermagic r8126"] = "6.13.0-other SMP preempt mod_unload\n"
        assert_reason("r8126 module vermagic does not match")
        modinfo["-F vermagic r8126"] = old_vermagic_r8126

        build_log.write_text(
            "make EXTRA_CFLAGS='-DCONFIG_SOC_LAN -DENABLE_FIBER_SUPPORT'\n",
            encoding="utf-8",
        )
        assert_reason("not compiled with CONFIG_R8126_VLAN")
        build_log.write_text(valid_log, encoding="utf-8")

        build_log.write_text(
            "make EXTRA_CFLAGS='-DCONFIG_SOC_LAN -DCONFIG_R8126_VLAN -DENABLE_EEE'\n",
            encoding="utf-8",
        )
        assert_reason("includes ENABLE_EEE")
        build_log.write_text(valid_log, encoding="utf-8")

        r8126_bind.unlink()
        assert_reason(
            "r8126 module is not loadable or its PCI driver is not registered",
            {**driver_env, "FAKE_MODPROBE_FAIL": "r8126"},
        )
        r8126_bind.write_text("", encoding="utf-8")

        r8169_bind.unlink()
        assert_reason(
            "r8169 recovery module is not loadable or its PCI driver is not registered",
            {**driver_env, "FAKE_MODPROBE_FAIL": "r8169"},
        )
        r8169_bind.write_text("", encoding="utf-8")

        modinfo["r8126"] = old_metadata.replace("/updates/dkms/r8126.ko.zst", "/kernel/drivers/net/r8126.ko.zst")
        assert_reason("expected dkms")
        modinfo["r8126"] = old_metadata

    def test_driver_post_apply_recovery_module_loss_fails_closed_with_snapshot(self):
        driver_env = self.rf.install_driver_helper_support()
        self.rf.fx.set_kernel_log([
            "r8169 0000:01:00.0 enp1s0: NETDEV WATCHDOG: transmit queue 0 timed out 5004 ms",
        ])
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        (self.rf.fx.root / "sys/bus/pci/drivers/r8126/bind").unlink()
        env = dict(driver_env)
        env.update({
            "FAKE_MODPROBE_REGISTER_R8126_DROP_R8169": "1",
            "FAKE_MODPROBE_FAIL": "r8169",
        })
        proc = self.rf.experiment(
            "driver_r8126_binding", baseline_path,
            "--approve-high", "driver_r8126_binding",
            env_extra=env,
        )
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "ROLLBACK_FAILED")
        self.assertFalse(exp["rollback"]["success"])
        snap = Path(exp["backup_dir"])
        self.assertTrue((snap / "original_state.json").is_file())
        self.assertTrue((snap / "baseline.json").is_file())
        self.assertIn("Manual recovery may be required", exp["manual_recovery"])
        # The recovery module bind file was removed by the fixture and cannot be reloaded.
        self.assertFalse((self.rf.fx.root / "sys/bus/pci/drivers/r8169/bind").exists())

    def test_explicit_persistence_requires_approval_and_clean_rollback(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "KEPT")
        self.assertEqual(exp["persistence"]["status"], "NOT_PERSISTED")
        sysctl_path = self.rf.fx.root / "etc/sysctl.d/99-rtl8126-doctor-bbr.conf"
        modules_path = self.rf.fx.root / "etc/modules-load.d/rtl8126-doctor-bbr.conf"
        self.assertFalse(sysctl_path.exists())
        self.assertFalse(modules_path.exists())

        proc, refused = self.rf.repair_json(
            "persist", "--experiment", exp["experiment_id"]
        )
        self.assertEqual(proc.returncode, 5, proc.stderr + proc.stdout)
        self.assertEqual(refused["status"], "AWAITING_APPROVAL")
        self.assertFalse(sysctl_path.exists())
        self.assertFalse(modules_path.exists())

        proc, persisted = self.rf.repair_json(
            "persist", "--experiment", exp["experiment_id"], "--approve-persist"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(persisted["status"], "PERSISTED")
        self.assertEqual(sysctl_path.read_text(encoding="utf-8"), "net.ipv4.tcp_congestion_control = bbr\n")
        self.assertEqual(modules_path.read_text(encoding="utf-8"), "tcp_bbr\n")

        proc, rb = self.rf.repair_json("rollback", "--experiment", exp["experiment_id"])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        self.assertFalse(sysctl_path.exists())
        self.assertFalse(modules_path.exists())
        self.assertEqual(
            (self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control").read_text().strip(),
            "cubic",
        )

    def test_user_modified_persistent_configuration_is_not_overwritten(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        sysctl_path = self.rf.fx.root / "etc/sysctl.d/99-rtl8126-doctor-bbr.conf"
        modules_path = self.rf.fx.root / "etc/modules-load.d/rtl8126-doctor-bbr.conf"
        self.rf.fx.write_root("etc/sysctl.d/99-rtl8126-doctor-bbr.conf", "# user custom\n")
        proc, refused = self.rf.repair_json(
            "persist", "--experiment", exp["experiment_id"], "--approve-persist"
        )
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        self.assertEqual(refused["status"], "DRIFT_REFUSED")
        self.assertIn("user-modified persistent configuration", refused["error"])
        self.assertEqual(sysctl_path.read_text(encoding="utf-8"), "# user custom\n")
        self.assertFalse(modules_path.exists())

        # Remove the user's pre-existing file, persist successfully, then modify
        # the generated file and verify rollback refuses to overwrite it.
        sysctl_path.unlink()
        proc, persisted = self.rf.repair_json(
            "persist", "--experiment", exp["experiment_id"], "--approve-persist"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(persisted["status"], "PERSISTED")
        sysctl_path.write_text("# user changed later\n", encoding="utf-8")
        proc, blocked = self.rf.repair_json(
            "rollback", "--experiment", exp["experiment_id"]
        )
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        self.assertEqual(blocked["status"], "ROLLBACK_BLOCKED_DRIFT")
        self.assertIn(
            "user-modified persistent configuration",
            blocked["experiment"]["rollback"]["reason"],
        )
        self.assertEqual(sysctl_path.read_text(encoding="utf-8"), "# user changed later\n")
        self.assertEqual(
            (self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control").read_text().strip(),
            "bbr",
        )

    def test_snapshot_hash_mode_ownership_drift_and_restoration_failure(self):
        fx = self.rf.fx
        fx.write_root("etc/snapshot-test.conf", "original\n")
        target = fx.root / "etc/snapshot-test.conf"
        target.chmod(0o600)
        root = DoctorRoot(str(fx.root))
        backup_dir = fx.root / "var/backups/snapshot-unit"
        backup_dir.mkdir(parents=True, exist_ok=True)
        snapshot = snapshot_paths(root, backup_dir, ["/etc/snapshot-test.conf"])
        meta = snapshot["/etc/snapshot-test.conf"]
        self.assertTrue(meta["exists"])
        self.assertEqual(meta["mode"], 0o600)
        self.assertTrue((backup_dir / meta["backup_file"]).is_file())

        target.write_text("changed\n", encoding="utf-8")
        target.chmod(0o644)
        ok, mismatches = files_match_snapshot(root, snapshot)
        self.assertFalse(ok)
        self.assertTrue(any("content differs" in item for item in mismatches))
        self.assertTrue(any("mode differs" in item for item in mismatches))

        ownership_drift = {
            "/etc/snapshot-test.conf": dict(
                meta, uid=meta["uid"] + 1, gid=meta["gid"] + 1
            )
        }
        ok, mismatches = files_match_snapshot(root, ownership_drift)
        self.assertFalse(ok)
        self.assertTrue(any("ownership uid differs" in item for item in mismatches))
        self.assertTrue(any("ownership gid differs" in item for item in mismatches))

        errors = restore_snapshot_files(root, backup_dir, snapshot)
        self.assertEqual(errors, [])
        self.assertEqual(target.read_text(encoding="utf-8"), "original\n")
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)

        owned_snapshot = {
            "/etc/snapshot-test.conf": dict(
                meta, uid=meta["uid"] + 10, gid=meta["gid"] + 10
            )
        }
        target.write_text("before chown restore\n", encoding="utf-8")
        target.chmod(0o644)
        with mock.patch("rtl8126_doctor.repair_engine.os.chown") as chown:
            errors = restore_snapshot_files(root, backup_dir, owned_snapshot)
        self.assertEqual(errors, [])
        self.assertTrue(chown.called)
        chown_path, chown_uid, chown_gid = chown.call_args.args
        self.assertIn(".snapshot-test.conf.restore.", str(chown_path))
        self.assertEqual(chown_uid, meta["uid"] + 10)
        self.assertEqual(chown_gid, meta["gid"] + 10)
        self.assertEqual(target.read_text(encoding="utf-8"), "original\n")
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)

        backup_file = backup_dir / meta["backup_file"]
        backup_file.write_text("tampered backup\n", encoding="utf-8")
        target.write_text("user-modified\n", encoding="utf-8")
        errors = restore_snapshot_files(root, backup_dir, snapshot)
        self.assertTrue(errors)
        self.assertIn("SHA-256 mismatch", " ".join(errors))
        self.assertEqual(target.read_text(encoding="utf-8"), "user-modified\n")
        self.assertTrue(backup_file.is_file())

    def test_persist_detects_mode_drift_and_corrupted_backup_blocks_rollback(self):
        sysctl_rel = "etc/sysctl.d/99-rtl8126-doctor-bbr.conf"
        self.rf.fx.write_root(sysctl_rel, "# original\n")
        sysctl_path = self.rf.fx.root / sysctl_rel
        sysctl_path.chmod(0o600)
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "KEPT")

        sysctl_path.chmod(0o640)
        proc, drift = self.rf.repair_json(
            "persist", "--experiment", exp["experiment_id"], "--approve-persist"
        )
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        self.assertEqual(drift["status"], "DRIFT_REFUSED")
        self.assertIn("mode differs", drift["error"])
        self.assertEqual(sysctl_path.read_text(encoding="utf-8"), "# original\n")

        sysctl_path.chmod(0o600)
        proc, persisted = self.rf.repair_json(
            "persist", "--experiment", exp["experiment_id"], "--approve-persist"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(persisted["status"], "PERSISTED")
        self.assertEqual(sysctl_path.read_text(encoding="utf-8"),
                         "net.ipv4.tcp_congestion_control = bbr\n")
        modules_path = self.rf.fx.root / "etc/modules-load.d/rtl8126-doctor-bbr.conf"
        self.assertTrue(modules_path.is_file())
        persist_backup = (
            Path(exp["backup_dir"]) / "persist" / "files" / sysctl_rel
        )
        self.assertTrue(persist_backup.is_file())
        self.assertEqual(persist_backup.read_text(encoding="utf-8"), "# original\n")

        persist_backup.write_text("# tampered backup\n", encoding="utf-8")
        proc, blocked = self.rf.repair_json(
            "rollback", "--experiment", exp["experiment_id"]
        )
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        self.assertEqual(blocked["experiment"]["status"], "ROLLBACK_BLOCKED_DRIFT")
        reason = blocked["experiment"]["rollback"]["reason"]
        self.assertIn("backup SHA-256 mismatch", reason)
        self.assertEqual(sysctl_path.read_text(encoding="utf-8"),
                         "net.ipv4.tcp_congestion_control = bbr\n")
        self.assertTrue(modules_path.is_file())
        self.assertTrue(persist_backup.is_file())

    def test_partial_persistence_failure_rolls_back_and_retains_snapshot(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "KEPT")
        modules_path = self.rf.fx.root / "etc/modules-load.d/rtl8126-doctor-bbr.conf"
        self.assertFalse(modules_path.exists())
        blocker = self.rf.fx.root / "etc/sysctl.d"
        if blocker.exists() and blocker.is_dir():
            shutil.rmtree(blocker)
        blocker.parent.mkdir(parents=True, exist_ok=True)
        blocker.write_text("blocks directory creation\n", encoding="utf-8")

        proc, failed = self.rf.repair_json(
            "persist", "--experiment", exp["experiment_id"], "--approve-persist"
        )
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        self.assertEqual(failed["status"], "REFUSED")
        self.assertIn("persistence write failed", failed["error"])
        self.assertIn("rolled back", failed["error"])
        self.assertFalse(modules_path.exists())
        self.assertEqual(blocker.read_text(encoding="utf-8"), "blocks directory creation\n")
        journal_path = (
            self.rf.fx.root / "var/lib/rtl8126-doctor/experiments"
            / f"{exp['experiment_id']}.json"
        )
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        persistence = journal["persistence"]
        self.assertEqual(persistence["status"], "FAILED")
        self.assertTrue(persistence["snapshot_retained"])
        self.assertEqual(persistence["restore_errors"], [])
        self.assertTrue((Path(exp["backup_dir"]) / "persist").is_dir())

    def test_known_good_restore_and_environment_mismatch(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path, "--save-best")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "KEPT")
        self.assertTrue(exp["best_known_saved"])
        best_path = self.rf.fx.root / "var/lib/rtl8126-doctor/best-known.json"
        self.assertTrue(best_path.is_file())
        best = json.loads(best_path.read_text(encoding="utf-8"))
        self.assertEqual(best["candidate_id"], "tcp_congestion_bbr")
        self.assertEqual(best["runtime_config"]["tcp_congestion_control"], "bbr")

        tcp_path = self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control"
        tcp_path.write_text("cubic\n", encoding="utf-8")
        proc, restored = self.rf.repair_json("restore-best")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(restored["status"], "KEPT")
        self.assertEqual(
            restored["experiment"]["evaluation"]["classification"],
            "RESTORED_BEST_KNOWN",
        )
        self.assertEqual(tcp_path.read_text(encoding="utf-8").strip(), "bbr")

        tcp_path.write_text("cubic\n", encoding="utf-8")
        self.rf.fx.commands["uname"]["-r"] = "6.13.0-fixture-other\n"
        proc, mismatch = self.rf.repair_json("restore-best")
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        self.assertEqual(mismatch["status"], "INCOMPATIBLE_ENVIRONMENT")
        self.assertIn("kernel/driver environment", mismatch["error"])
        self.assertEqual(tcp_path.read_text(encoding="utf-8").strip(), "cubic")

    def test_qdisc_known_good_restore(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        proc = self.rf.experiment("qdisc_mq_fq_pacing", baseline_path, "--save-best")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "KEPT")
        self.assertTrue(exp["best_known_saved"])
        rb_proc, rb = self.rf.repair_json("rollback", "--experiment", exp["experiment_id"])
        self.assertEqual(rb_proc.returncode, 0, rb_proc.stderr)
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        proc, restored = self.rf.repair_json("restore-best")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(restored["status"], "KEPT")
        self.assertEqual(
            restored["experiment"]["evaluation"]["classification"],
            "RESTORED_BEST_KNOWN",
        )
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq 8001: parent 1:1", show)
        # Restoring again recognizes the existing desired fq state without tc writes.
        before_state = self.rf.tc_state.read_text(encoding="utf-8")
        before_log = self.rf.tc_log.read_text(encoding="utf-8") if self.rf.tc_log.exists() else ""
        proc, again = self.rf.repair_json("restore-best")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(again["status"], "KEPT")
        self.assertEqual(
            again["experiment"]["evaluation"]["classification"],
            "ALREADY_AT_BEST_KNOWN",
        )
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), before_state)
        after_log = self.rf.tc_log.read_text(encoding="utf-8") if self.rf.tc_log.exists() else ""
        self.assertEqual(after_log, before_log)

    def test_guided_multiple_experiment_sequence_stops_at_limit(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0),
            candidate_runs=(1000.0, 1020.0, 1160.0, 1180.0),
        )
        proc, report = self.rf.repair_json(
            "--guided", "--baseline", str(baseline_path),
            "--max-experiments", "2", "--benchmark-server", SERVER,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        session = report["session"]
        self.assertEqual(session["status"], "STOPPED")
        self.assertEqual(session["stopped_reason"], "max_experiments_reached")
        self.assertEqual(len(session["experiments"]), 2)
        self.assertEqual(
            [item["candidate_id"] for item in session["experiments"]],
            ["tcp_congestion_bbr", "qdisc_mq_fq_pacing"],
        )
        self.assertEqual([item["status"] for item in session["experiments"]], ["KEPT", "KEPT"])
        self.assertEqual(
            (self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control").read_text().strip(),
            "bbr",
        )
        self.assertIn(" fq ", self.rf.tc_show())
        proc, status = self.rf.repair_json("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(status["experiments"]), 2)
        # One declared variable per experiment.
        for exp in status["experiments"]:
            self.assertEqual(exp["declared_change"]["variable"],
                             "tcp_congestion_control" if exp["candidate_id"] == "tcp_congestion_bbr" else "qdisc")

    def test_guided_session_stops_for_high_risk_approval(self):
        self.rf.fx.commands["modinfo"].pop("tcp_bbr")
        self.rf.fx.commands["modinfo"].pop("r8126")
        self.rf.fx.write_root("proc/sys/net/ipv4/tcp_available_congestion_control", "reno cubic\n")
        self.rf.tc_state.write_text(
            "qdisc mq 0: root \n"
            f"qdisc fq_codel 0: parent :1 {FQ_CODEL_PARAMS} \n",
            encoding="utf-8",
        )
        self.rf.install_ethtool_state(speed=1000, duplex="Full", autoneg="off")
        baseline_path, _ = self.rf.make_baseline((900.0, 910.0))
        proc, report = self.rf.repair_json(
            "--guided", "--baseline", str(baseline_path),
            "--max-experiments", "1", "--benchmark-server", SERVER,
        )
        self.assertEqual(proc.returncode, 5, proc.stderr + proc.stdout)
        session = report["session"]
        self.assertEqual(session["status"], "AWAITING_HIGH_RISK_APPROVAL")
        self.assertEqual(session["experiments"], [])
        self.assertEqual(session["awaiting_approval"]["candidate_id"], "link_autonegotiation_on")
        self.assertIn("high_risk_approval_required", session["stopped_reason"])
        state = json.loads(self.rf.ethtool_state.read_text(encoding="utf-8"))
        self.assertEqual(state["autoneg"], "off")
        self.assertEqual(state["speed"], 1000)

    def test_repeated_failure_suppression_and_explicit_retry_plan(self):
        baseline_path, _ = self.rf.make_baseline(
            (1000.0, 1020.0), candidate_runs=(880.0, 900.0)
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(json.loads(proc.stdout)["experiment"]["status"], "ROLLED_BACK")
        proc, plan = self.rf.repair_json("plan", "--baseline", str(baseline_path))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        tcp_entry = next(
            item for item in plan["plan"]["candidates"]
            if item["candidate"]["id"] == "tcp_congestion_bbr"
        )
        self.assertFalse(tcp_entry["eligible"])
        self.assertIn("previously failed", " ".join(tcp_entry["reasons"]))
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "REFUSED")
        self.assertIn("previously failed", report["error"])
        proc, retry_plan = self.rf.repair_json(
            "plan", "--baseline", str(baseline_path), "--retry-failed"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        tcp_entry = next(
            item for item in retry_plan["plan"]["candidates"]
            if item["candidate"]["id"] == "tcp_congestion_bbr"
        )
        self.assertTrue(tcp_entry["eligible"])

    def test_interrupted_experiment_recovered_by_explicit_recover_status_read_only(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        proc = self.rf.experiment(
            "tcp_congestion_bbr", baseline_path,
            env_extra={"RTL8126_DOCTOR_TEST_CRASH_AFTER_APPLY": "1"},
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        tcp_path = self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control"
        self.assertEqual(tcp_path.read_text().strip(), "bbr")
        journal = sorted((self.rf.fx.root / "var/lib/rtl8126-doctor/experiments").glob("exp-*.json"))[0]
        before = journal.read_bytes()
        proc, status = self.rf.repair_json("status")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(status["recovered"], [])
        self.assertEqual(status["changed_configuration"], False)
        self.assertEqual(len(status["pending_recovery"]), 1)
        self.assertEqual(status["pending_recovery"][0]["status"], "BENCHMARKING")
        self.assertEqual(status["experiments"][0]["status"], "BENCHMARKING")
        self.assertEqual(journal.read_bytes(), before)
        self.assertEqual(tcp_path.read_text().strip(), "bbr")

        proc, recovered = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(recovered["status"], "RECOVERED")
        self.assertEqual(len(recovered["pending_before"]), 1)
        self.assertEqual(recovered["pending_before"][0]["experiment_id"], status["experiments"][0]["experiment_id"])
        self.assertEqual(len(recovered["recovered"]), 1)
        self.assertEqual(recovered["recovered"][0]["action"], "recovered")
        self.assertEqual(recovered["recovered"][0]["status"], "ROLLED_BACK")
        self.assertEqual(recovered["experiments"][0]["status"], "ROLLED_BACK")
        self.assertTrue(recovered["experiments"][0]["rollback"]["success"])
        self.assertEqual(tcp_path.read_text().strip(), "cubic")
        snap = Path(status["experiments"][0]["backup_dir"])
        self.assertTrue((snap / "original_state.json").is_file())
        proc, again = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(again["pending_before"], [])
        self.assertEqual(again["recovered"], [])

    def test_status_is_strictly_read_only_for_healthy_journal(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "KEPT")
        state_root = self.rf.fx.root / "var/lib/rtl8126-doctor"
        before_files = {
            str(path.relative_to(self.rf.fx.root)): path.read_bytes()
            for path in sorted(state_root.rglob("*"))
            if path.is_file()
        }
        tcp_path = self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control"
        before_tcp = tcp_path.read_text()
        proc, status = self.rf.repair_json("status")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(status["recovered"], [])
        self.assertEqual(status["pending_recovery"], [])
        self.assertEqual(status["experiments"][0]["status"], "KEPT")
        after_files = {
            str(path.relative_to(self.rf.fx.root)): path.read_bytes()
            for path in sorted(state_root.rglob("*"))
            if path.is_file()
        }
        self.assertEqual(before_files, after_files)
        self.assertEqual(tcp_path.read_text(), before_tcp)


    def test_failed_rollback_retains_snapshot_and_can_be_retried(self):
        baseline_path, _ = self.rf.make_baseline(
            (1000.0, 1020.0), candidate_runs=(880.0, 900.0)
        )
        proc = self.rf.experiment(
            "qdisc_mq_fq_pacing", baseline_path,
            env_extra={"FAKE_TC_FAIL": "fq_codel"},
        )
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        exp = json.loads(proc.stdout)["experiment"]
        self.assertEqual(exp["status"], "ROLLBACK_FAILED")
        self.assertFalse(exp["rollback"]["success"])
        self.assertIn("Manual recovery may be required", exp["manual_recovery"])
        snap = Path(exp["backup_dir"])
        for name in (
            "original_state.json", "baseline.json", "applied_state.json", "candidate.json",
        ):
            self.assertTrue((snap / name).is_file(), name)
        self.assertNotIn("fq_codel", self.rf.tc_show())
        original_snapshot = json.loads((snap / "original_state.json").read_text(encoding="utf-8"))
        self.assertEqual(original_snapshot["leaf_parameters"], FQ_CODEL_PARAMS)
        log_before_retry = self.rf.tc_log.read_text(encoding="utf-8")
        # Retry after the transient tc failure is cleared.
        proc, rb = self.rf.repair_json("rollback", "--experiment", exp["experiment_id"])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        self.assertTrue(rb["experiment"]["rollback"]["success"])
        self.assertTrue((snap / "original_state.json").is_file())
        retry_log = self.rf.tc_log.read_text(encoding="utf-8")[len(log_before_retry):]
        self.assertIn("fq_codel limit 10240 flows 1024", retry_log)
        self.assertNotIn("10240p", retry_log)
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)

    def test_privacy_redaction_of_experiment_history(self):
        baseline_path, _ = self.rf.make_baseline(
            (900.0, 910.0), candidate_runs=(1000.0, 1020.0)
        )
        proc = self.rf.experiment("tcp_congestion_bbr", baseline_path)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        proc, status = self.rf.repair_json("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        raw = proc.stdout
        for sensitive in (
            IFACE, BDF, SERVER, "198.51.100.20", "192.0.2.10", "fixture-host",
            "fixtureuser", "/home/fixtureuser",
        ):
            self.assertNotIn(sensitive, raw)
        self.assertIn("<redacted-iface-", raw)
        self.assertIn("<redacted-pci-", raw)
        experiment = status["experiments"][0]
        self.assertEqual(experiment["target"]["interface"], "<redacted-iface-1>")
        self.assertEqual(experiment["target"]["bdf"], "<redacted-pci-1>")

        proc = self.rf.run(
            "repair", "status", "--json", "--include-sensitive",
            env_extra=getattr(self.rf, "default_env", None),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(IFACE, proc.stdout)
        self.assertIn(BDF, proc.stdout)


    def test_human_reports_are_plain_and_json_keeps_details(self):
        plan_human = self.rf.run("repair", "plan", env_extra=self.rf.default_env)
        self.assertEqual(plan_human.returncode, 0, plan_human.stderr)
        out = plan_human.stdout
        self.assertIn("Repair plan (read-only)", out)
        self.assertIn("Result: 1 repair can be tried now.", out)
        self.assertIn("READY TO TRY", out)
        self.assertIn("Improve packet pacing with the fq queue rule", out)
        self.assertIn("NOT AVAILABLE NOW", out)
        self.assertIn("NEVER RUN AUTOMATICALLY", out)
        self.assertNotIn("classification=", out)
        self.assertNotIn("schema_version", out)
        self.assertIn("--json", out)

        proc, plan_json = self.rf.repair_json("plan")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(plan_json["schema_version"], "1.0")
        self.assertNotIn("human", plan_json)
        self.assertTrue(any(item.get("eligible") for item in plan_json["plan"]["candidates"]))

        proc, experiment = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        experiment_id = experiment["experiment"]["experiment_id"]
        self.assertEqual(experiment["status"], "VALIDATED")

        active = self.rf.run("repair", "status", env_extra=self.rf.default_env)
        self.assertEqual(active.returncode, 0, active.stderr)
        self.assertIn("currently active", active.stdout)
        self.assertIn("Result: Applied and checked", active.stdout)
        self.assertNotIn("experiment_id", active.stdout)
        self.assertNotIn(experiment_id, active.stdout)

        rollback = self.rf.run(
            "repair", "rollback", "--experiment", experiment_id,
            env_extra=self.rf.default_env,
        )
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        self.assertIn("Result: The repair was rolled back.", rollback.stdout)
        self.assertIn("Queue rule:", rollback.stdout)
        self.assertNotIn("schema_version", rollback.stdout)

        after = self.rf.run("repair", "status", env_extra=self.rf.default_env)
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertIn("No repair changes are currently active.", after.stdout)
        self.assertIn("Result: Rolled back", after.stdout)
        self.assertNotIn(experiment_id, after.stdout)

        proc, status_json = self.rf.repair_json("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(status_json["schema_version"], "1.0")
        self.assertTrue(status_json["experiments"])
        self.assertEqual(status_json["experiments"][0]["experiment_id"], experiment_id)


def make_compat(driver="r8169", kernel="6.12.0-fixture",
                qdisc_fp="qfp-a", qdisc_class="recoverable_mq1_fq_codel",
                tcp_cc="cubic", link_autoneg="on", link_speed=5000,
                link_duplex="Full", offloads="ofp-a", endpoint="ep-a",
                interface_fp="ifp-a"):
    return {
        "mode": "lan",
        "transport": "iperf3",
        "protocol": "tcp",
        "interface_fingerprint": interface_fp,
        "hardware_key": {"vendor_id": "0x10ec", "device_id": "0x8126",
                         "subsystem_id": "0x10ec:0x8126", "revision": "0x01"},
        "driver": driver,
        "kernel_release": kernel,
        "endpoint_fingerprint": endpoint,
        "direction": "upload",
        "streams": 1,
        "duration_seconds": 1.0,
        "warmup_seconds": 0.0,
        "server_selection": None,
        "qdisc_fingerprint": qdisc_fp,
        "qdisc_classification": qdisc_class,
        "tcp_congestion_control": tcp_cc,
        "offloads_fingerprint": offloads,
        "link_speed_mbps": link_speed,
        "link_autoneg": link_autoneg,
        "link_duplex": link_duplex,
    }


def make_record(compat, median=1000.0, low=990.0, high=1010.0):
    stats = {
        "sample_count": 2,
        "median_mbps": median,
        "min_mbps": low,
        "max_mbps": high,
        "range_mbps": round(high - low, 6),
        "mean_mbps": median,
        "relative_range_percent": round((high - low) / median * 100.0, 4) if median else None,
    }
    return {
        "schema_version": "1.0",
        "report_type": "rtl8126-doctor-benchmark-report",
        "generated_at": "2026-12-29T00:00:00Z",
        "mode": "lan",
        "status": "COMPLETE",
        "compatibility": compat,
        "aggregate": {
            "status": "COMPLETE",
            "runs_complete": 2,
            "runs_failed": 0,
            "runs_incomplete": 0,
            "throughput": stats,
            "telemetry": {
                "generated_at": "2026-12-29T00:00:00Z",
                "interface_errors_drops": {"status": "AVAILABLE", "deltas_total": {}},
                "tcp_retransmissions": {
                    "status": "AVAILABLE", "retransmission_ratio": 0.005,
                },
                "competing_activity": {"status": "AVAILABLE", "any_detected": False},
            },
        },
    }


class RepairRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.rf = RepairFixture()
        self.rf.install_tc(QDISC_RECOVERABLE)

    def tearDown(self):
        self.rf.cleanup()

    def _env(self, extra=None):
        env = dict(getattr(self.rf, "default_env", None) or {})
        if extra:
            env.update(extra)
        return env

    def _experiments_dir(self):
        return self.rf.fx.root / "var/lib/rtl8126-doctor/experiments"

    def _only_journal(self):
        paths = sorted(self._experiments_dir().glob("exp-*.json"))
        self.assertEqual(len(paths), 1, paths)
        return paths[0], json.loads(paths[0].read_text(encoding="utf-8"))

    def test_qdisc_validation_phase_crash_is_pending_and_recoverable(self):
        proc = self.rf.run(
            "repair", "experiment", "--candidate", "qdisc_mq_fq_pacing", "--json",
            env_extra=self._env({"RTL8126_DOCTOR_TEST_CRASH_DURING_VALIDATION": "1"}),
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        self.assertIn("qdisc fq 8001: parent 1:1", " ".join(self.rf.tc_show().split()))
        _path, journal = self._only_journal()
        self.assertEqual(journal["status"], "VALIDATING")
        self.assertEqual(journal["transaction"]["phase"], "VALIDATING")
        proc, status = self.rf.repair_json("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        pending = status["pending_recovery"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["status"], "VALIDATING")
        self.assertEqual(pending[0]["action"], "recover")
        self.assertTrue(status["recovery_required"])
        proc, recovered = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(recovered["recovered"][0]["status"], "ROLLED_BACK")
        self.assertTrue(recovered["recovered"][0]["action"] == "recovered")
        self.assertIn("qdisc fq_codel 8001: parent 1:1", " ".join(self.rf.tc_show().split()))
        _path, journal = self._only_journal()
        self.assertEqual(journal["status"], "ROLLED_BACK")
        self.assertEqual(journal["transaction"]["phase"], "ROLLED_BACK")
        self.assertIsNone(journal["transaction"]["active_step"])

    def test_qdisc_apply_delete_crash_without_applied_state_recovers_original(self):
        proc = self.rf.run(
            "repair", "experiment", "--candidate", "qdisc_mq_fq_pacing", "--json",
            env_extra=self._env({"RTL8126_DOCTOR_TEST_CRASH_BEFORE_QDISC_MUTATION": "apply_add_target_leaf"}),
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        self.assertEqual(" ".join(self.rf.tc_show().split()), "qdisc mq 1: root")
        _path, journal = self._only_journal()
        self.assertEqual(journal["status"], "APPLYING")
        self.assertIsNone(journal["applied_state"])
        self.assertEqual(journal["transaction"]["active_step"]["operation"], "apply_add_target_leaf")
        proc, status = self.rf.repair_json("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(status["pending_recovery"][0]["status"], "APPLYING")
        self.assertEqual(status["pending_recovery"][0]["action"], "recover")
        proc, recovered = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(recovered["recovered"][0]["status"], "ROLLED_BACK")
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc mq 1: root", show)
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        self.assertNotIn("qdisc fq 8001", show)
        _path, journal = self._only_journal()
        self.assertEqual(journal["status"], "ROLLED_BACK")
        self.assertIsNone(journal["transaction"]["active_step"])

    def test_qdisc_apply_first_and_second_mutation_crash_boundaries_recover(self):
        # Crash before the first apply mutation: original state, active step recorded.
        proc = self.rf.run(
            "repair", "experiment", "--candidate", "qdisc_mq_fq_pacing", "--json",
            env_extra=self._env({"RTL8126_DOCTOR_TEST_CRASH_BEFORE_QDISC_MUTATION": "apply_delete_original_leaf"}),
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), QDISC_RECOVERABLE)
        _path, journal = self._only_journal()
        self.assertEqual(journal["status"], "APPLYING")
        self.assertIsNone(journal["applied_state"])
        self.assertEqual(journal["transaction"]["active_step"]["operation"], "apply_delete_original_leaf")
        self.assertFalse(self.rf.tc_log.exists())
        proc, recovered = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(recovered["recovered"][0]["status"], "ROLLED_BACK")
        self.assertFalse(self.rf.tc_log.exists())
        # Crash after the second apply mutation but before its completion record.
        proc = self.rf.run(
            "repair", "experiment", "--candidate", "qdisc_mq_fq_pacing",
            "--retry-failed", "--json",
            env_extra=self._env({"RTL8126_DOCTOR_TEST_CRASH_AFTER_QDISC_MUTATION": "apply_add_target_leaf"}),
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq 8001: parent 1:1", show)
        journal_path = sorted(self._experiments_dir().glob("exp-*.json"))[-1]
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        self.assertEqual(journal["status"], "APPLYING")
        self.assertIsNone(journal["applied_state"])
        self.assertEqual(journal["transaction"]["active_step"]["operation"], "apply_add_target_leaf")
        proc, recovered = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(recovered["recovered"][0]["status"], "ROLLED_BACK")
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        self.assertNotIn("qdisc fq 8001", show)

    def test_qdisc_applying_without_applied_state_refuses_unrelated_drift(self):
        proc = self.rf.run(
            "repair", "experiment", "--candidate", "qdisc_mq_fq_pacing", "--json",
            env_extra=self._env({"RTL8126_DOCTOR_TEST_CRASH_BEFORE_QDISC_MUTATION": "apply_add_target_leaf"}),
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        drifted = QDISC_DESIRED.replace("offload_horizon 0us", "offload_horizon 0us maxrate 100Mbit")
        self.rf.tc_state.write_text(drifted, encoding="utf-8")
        before = self.rf.tc_state.read_text(encoding="utf-8")
        proc, recovered = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        self.assertEqual(recovered["recovered"][0]["status"], "ROLLBACK_BLOCKED_DRIFT")
        self.assertEqual(recovered["recovered"][0]["action"], "manual_required")
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), before)
        _path, journal = self._only_journal()
        self.assertEqual(journal["status"], "ROLLBACK_BLOCKED_DRIFT")
        self.assertIn("unrelated", journal["rollback"]["reason"])
        self.assertTrue((Path(journal["backup_dir"]) / "original_state.json").is_file())

    def test_qdisc_rollback_crash_after_delete_recovers_without_deleting_absent_leaf(self):
        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = report["experiment"]
        proc = self.rf.run(
            "repair", "rollback", "--experiment", exp["experiment_id"], "--json",
            env_extra=self._env({"RTL8126_DOCTOR_TEST_CRASH_AFTER_QDISC_MUTATION": "rollback_delete_current_leaf"}),
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        self.assertEqual(" ".join(self.rf.tc_show().split()), "qdisc mq 1: root")
        _path, journal = self._only_journal()
        self.assertEqual(journal["status"], "ROLLING_BACK")
        self.assertEqual(journal["transaction"]["phase"], "ROLLING_BACK")
        self.assertEqual(journal["transaction"]["active_step"]["operation"], "rollback_delete_current_leaf")
        proc, status = self.rf.repair_json("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(status["pending_recovery"][0]["status"], "ROLLING_BACK")
        self.assertEqual(status["pending_recovery"][0]["action"], "recover")
        log_before = self.rf.tc_log.read_text(encoding="utf-8") if self.rf.tc_log.exists() else ""
        proc, recovered = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(recovered["recovered"][0]["status"], "ROLLED_BACK")
        log_after = self.rf.tc_log.read_text(encoding="utf-8")
        new_log = log_after[len(log_before):]
        self.assertNotIn(" del ", new_log)
        self.assertIn(" add ", new_log)
        self.assertIn("fq_codel limit 10240 flows 1024", new_log)
        self.assertNotIn("10240p", new_log)
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        self.assertNotIn("qdisc fq 8001", show)
        # Repeating recovery after exact restoration must not perform any tc writes.
        state_after = self.rf.tc_show()
        log_after_recovery = self.rf.tc_log.read_text(encoding="utf-8")
        proc, again = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(again["recovered"], [])
        self.assertEqual(self.rf.tc_show(), state_after)
        self.assertEqual(self.rf.tc_log.read_text(encoding="utf-8"), log_after_recovery)

    def test_qdisc_rollback_crash_at_every_restore_boundary_is_idempotent(self):
        proc, report = self.rf.repair_json("experiment", "--candidate", "qdisc_mq_fq_pacing")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = report["experiment"]
        # Crash before the restore add: leaf is absent and rollback is resumable.
        proc = self.rf.run(
            "repair", "rollback", "--experiment", exp["experiment_id"], "--json",
            env_extra=self._env({"RTL8126_DOCTOR_TEST_CRASH_BEFORE_QDISC_MUTATION": "rollback_add_original_leaf"}),
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        self.assertEqual(" ".join(self.rf.tc_show().split()), "qdisc mq 1: root")
        _path, journal = self._only_journal()
        self.assertEqual(journal["status"], "ROLLING_BACK")
        self.assertEqual(journal["transaction"]["active_step"]["operation"], "rollback_add_original_leaf")
        # Retry crashes after the add mutation but before the step result is persisted.
        proc = self.rf.run(
            "repair", "rollback", "--experiment", exp["experiment_id"], "--json",
            env_extra=self._env({"RTL8126_DOCTOR_TEST_CRASH_AFTER_QDISC_MUTATION": "rollback_add_original_leaf"}),
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        _path, journal = self._only_journal()
        self.assertEqual(journal["status"], "ROLLING_BACK")
        self.assertEqual(journal["transaction"]["active_step"]["operation"], "rollback_add_original_leaf")
        log_before = self.rf.tc_log.read_text(encoding="utf-8")
        proc, recovered = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(recovered["recovered"][0]["status"], "ROLLED_BACK")
        self.assertEqual(self.rf.tc_log.read_text(encoding="utf-8"), log_before)

    def test_qdisc_rollback_with_missing_leaf_does_not_delete_and_restores(self):
        proc, report = self.rf.repair_json("experiment", "--candidate", "qdisc_mq_fq_pacing")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = report["experiment"]
        self.rf.tc_state.write_text("qdisc mq 1: root \n", encoding="utf-8")
        log_before = self.rf.tc_log.read_text(encoding="utf-8")
        proc, rb = self.rf.repair_json("rollback", "--experiment", exp["experiment_id"])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        new_log = self.rf.tc_log.read_text(encoding="utf-8")[len(log_before):]
        self.assertNotIn(" del ", new_log)
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        self.assertNotIn("qdisc fq 8001", show)

    def test_qdisc_rollback_refuses_changed_root_and_foreign_topology(self):
        proc, report = self.rf.repair_json("experiment", "--candidate", "qdisc_mq_fq_pacing")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = report["experiment"]
        drifted = (
            "qdisc mq 0: root \n"
            f"qdisc fq_codel 0: parent :1 {FQ_CODEL_PARAMS} \n"
        )
        self.rf.tc_state.write_text(drifted, encoding="utf-8")
        log_before = self.rf.tc_log.read_text(encoding="utf-8")
        proc, rb = self.rf.repair_json("rollback", "--experiment", exp["experiment_id"])
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        self.assertEqual(rb["experiment"]["status"], "ROLLBACK_BLOCKED_DRIFT")
        self.assertFalse(rb["experiment"]["qdisc_restored"])
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), drifted)
        self.assertEqual(self.rf.tc_log.read_text(encoding="utf-8"), log_before)

    def test_qdisc_stale_boot_journal_is_not_replayed_after_reboot(self):
        proc = self.rf.run(
            "repair", "experiment", "--candidate", "qdisc_mq_fq_pacing", "--json",
            env_extra=self._env({"RTL8126_DOCTOR_TEST_CRASH_AFTER_APPLY": "1"}),
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        self.assertIn("qdisc fq 8001: parent 1:1", " ".join(self.rf.tc_show().split()))
        journal_path, journal = self._only_journal()
        before_journal = journal_path.read_bytes()
        self.rf.fx.write_root("proc/sys/kernel/random/boot_id", "fixture-boot-2\n")
        tc_before = self.rf.tc_state.read_text(encoding="utf-8")
        log_before = self.rf.tc_log.read_text(encoding="utf-8")
        proc, status = self.rf.repair_json("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        pending = status["pending_recovery"][0]
        self.assertEqual(pending["status"], "REBOOT_STALE")
        self.assertEqual(pending["action"], "manual_required")
        self.assertIn("boot", pending["reason"])
        self.assertTrue(status["recovery_required"])
        self.assertEqual(journal_path.read_bytes(), before_journal)
        proc, recovered = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        self.assertEqual(recovered["recovered"][0]["status"], "REBOOT_STALE")
        self.assertEqual(recovered["recovered"][0]["action"], "manual_required")
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), tc_before)
        self.assertEqual(self.rf.tc_log.read_text(encoding="utf-8"), log_before)
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
        self.assertEqual(journal["status"], "REBOOT_STALE")
        self.assertEqual(journal["transaction"]["phase"], "REBOOT_STALE")
        self.assertFalse(journal["rollback"]["success"])
        self.assertTrue((Path(journal["backup_dir"]) / "original_state.json").is_file())
        proc, rb = self.rf.repair_json("rollback", "--experiment", journal["experiment_id"])
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        self.assertEqual(rb["experiment"]["status"], "REBOOT_STALE")
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), tc_before)
        self.assertEqual(self.rf.tc_log.read_text(encoding="utf-8"), log_before)

    def test_corrupt_and_malformed_journals_reported_preserved_and_block_default_rollback(self):
        proc, report = self.rf.repair_json("experiment", "--candidate", "qdisc_mq_fq_pacing")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = report["experiment"]
        expdir = self._experiments_dir()
        truncated = expdir / "exp-truncated.json"
        malformed = expdir / "exp-malformed.json"
        bad_phase = expdir / "exp-badphase.json"
        truncated.write_text('{"schema_version": "1.0", "experiment_id": "', encoding="utf-8")
        malformed.write_text(json.dumps({"schema_version": "1.0", "experiment_id": "exp-malformed", "status": "APPLIED"}), encoding="utf-8")
        valid_journal = json.loads((expdir / f"{exp['experiment_id']}.json").read_text(encoding="utf-8"))
        bad = copy.deepcopy(valid_journal)
        bad["experiment_id"] = "exp-badphase"
        bad["transaction"]["phase"] = "NOT_A_PHASE"
        bad_phase.write_text(json.dumps(bad), encoding="utf-8")
        snapshot_group = {
            truncated: truncated.read_bytes(),
            malformed: malformed.read_bytes(),
            bad_phase: bad_phase.read_bytes(),
        }
        tc_before = self.rf.tc_state.read_text(encoding="utf-8")
        proc, status = self.rf.repair_json("status")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        error_names = {item["file"] for item in status["journal_errors"]}
        self.assertEqual(error_names, {"exp-truncated.json", "exp-malformed.json", "exp-badphase.json"})
        invalid_pending = [item for item in status["pending_recovery"] if item.get("status") == "INVALID_JOURNAL"]
        self.assertEqual({item["file"] for item in invalid_pending}, {"exp-truncated.json", "exp-malformed.json", "exp-badphase.json"})
        self.assertTrue(all(item["action"] == "manual_required" for item in invalid_pending))
        self.assertTrue(status["recovery_required"])
        self.assertEqual(len(status["experiments"]), 1)
        for path, content in snapshot_group.items():
            self.assertEqual(path.read_bytes(), content)
        proc, recovered = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        invalid_recovered = [item for item in recovered["recovered"] if item.get("status") == "INVALID_JOURNAL"]
        self.assertEqual(len(invalid_recovered), 3)
        self.assertEqual(len(recovered["journal_errors"]), 3)
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), tc_before)
        for path, content in snapshot_group.items():
            self.assertEqual(path.read_bytes(), content)
        proc, refused = self.rf.repair_json("rollback")
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        self.assertEqual(refused["status"], "REFUSED")
        self.assertIn("invalid/corrupt journals", refused["error"])
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), tc_before)
        for path, content in snapshot_group.items():
            self.assertEqual(path.read_bytes(), content)
        # An explicit valid experiment remains selectable while bad files stay visible/preserved.
        proc, rb = self.rf.repair_json("rollback", "--experiment", exp["experiment_id"])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        for path, content in snapshot_group.items():
            self.assertEqual(path.read_bytes(), content)

    def test_default_rollback_and_status_ignore_newer_non_success_journals(self):
        proc, report = self.rf.repair_json("experiment", "--candidate", "qdisc_mq_fq_pacing")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = report["experiment"]
        expdir = self._experiments_dir()
        base = json.loads((expdir / f"{exp['experiment_id']}.json").read_text(encoding="utf-8"))
        newer = {}
        for idx, status in enumerate(("FAILED", "ABORTED", "PLANNED"), start=1):
            item = copy.deepcopy(base)
            item["experiment_id"] = f"exp-newer-{status.lower()}"
            item["created_at"] = f"2099-01-0{idx}T00:00:00Z"
            item["updated_at"] = item["created_at"]
            item["status"] = status
            item["transaction"]["phase"] = status
            item["transaction"]["active_step"] = None
            (expdir / f"{item['experiment_id']}.json").write_text(json.dumps(item), encoding="utf-8")
            newer[item["experiment_id"]] = status
        proc, status = self.rf.repair_json("status")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(status["last_applied_repair"]["experiment_id"], exp["experiment_id"])
        self.assertEqual(status["newest_transaction"]["experiment_id"], "exp-newer-planned")
        proc, rb = self.rf.repair_json("rollback")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(rb["experiment"]["experiment_id"], exp["experiment_id"])
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        self.assertNotIn("qdisc fq 8001", show)
        for exp_id, expected_status in newer.items():
            saved = json.loads((expdir / f"{exp_id}.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], expected_status)

    def test_exclusive_lock_serializes_mutations_and_status_stays_read_only(self):
        proc, report = self.rf.repair_json("experiment", "--candidate", "qdisc_mq_fq_pacing")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = report["experiment"]
        state_dir = self.rf.fx.root / "var/lib/rtl8126-doctor"
        state_dir.mkdir(parents=True, exist_ok=True)
        lock_path = state_dir / "repair.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proc, refused = self.rf.repair_json("rollback", "--experiment", exp["experiment_id"])
            self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
            self.assertEqual(refused["status"], "REFUSED")
            self.assertIn("transaction lock held", refused["error"])
            proc, refused = self.rf.repair_json("recover")
            self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
            self.assertIn("transaction lock held", refused["error"])
            proc, status = self.rf.repair_json("status")
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertEqual(status["last_applied_repair"]["experiment_id"], exp["experiment_id"])
            self.assertIn("qdisc fq 8001: parent 1:1", " ".join(self.rf.tc_show().split()))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        proc, rb = self.rf.repair_json("rollback", "--experiment", exp["experiment_id"])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")

    def test_initial_durability_failures_abort_before_first_mutation(self):
        # Directory fsync failure during initial state/backup setup.
        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing",
            env_extra={"RTL8126_DOCTOR_TEST_FAIL_DIR_FSYNC": "backups/rtl8126-doctor"},
        )
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        self.assertEqual(report["status"], "REFUSED")
        self.assertIn("cannot prepare durable repair state directories", report["error"])
        self.assertFalse(self.rf.tc_log.exists())
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), QDISC_RECOVERABLE)

        # Initial journal write failure aborts before tc mutation and still reports FAILED.
        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing",
            env_extra={"RTL8126_DOCTOR_TEST_FAIL_JOURNAL_WRITE": "1"},
        )
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        self.assertEqual(report["experiment"]["status"], "FAILED")
        self.assertEqual(report["experiment"]["transaction"]["phase"], "FAILED")
        self.assertIn("cannot durably write initial snapshot/journal", report["experiment"]["error"])
        self.assertFalse(self.rf.tc_log.exists())
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), QDISC_RECOVERABLE)

        # Initial snapshot write failure aborts before mutation; journal records FAILED.
        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing",
            env_extra={"RTL8126_DOCTOR_TEST_FAIL_WRITE_PATH": "original_state.json"},
        )
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        exp = report["experiment"]
        self.assertEqual(exp["status"], "FAILED")
        self.assertIn("cannot durably write initial snapshot/journal", exp["error"])
        self.assertFalse(self.rf.tc_log.exists())
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), QDISC_RECOVERABLE)
        self.assertFalse((Path(exp["backup_dir"]) / "original_state.json").exists())

    def test_later_storage_failure_after_apply_rolls_back_and_retains_recovery_material(self):
        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing",
            env_extra={"RTL8126_DOCTOR_TEST_FAIL_JOURNAL_WRITE": "APPLIED"},
        )
        # The APPLIED transition cannot be persisted; the engine restores and
        # records ROLLED_BACK rather than losing the snapshot.
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = report["experiment"]
        self.assertEqual(exp["status"], "ROLLED_BACK")
        self.assertTrue(exp["rollback"]["success"])
        self.assertTrue((Path(exp["backup_dir"]) / "original_state.json").is_file())
        self.assertTrue((Path(exp["backup_dir"]) / "applied_state.json").is_file())
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        self.assertNotIn("qdisc fq 8001", show)

    def test_rollback_journal_write_failure_reports_unresolved_and_recovers(self):
        proc, report = self.rf.repair_json("experiment", "--candidate", "qdisc_mq_fq_pacing")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = report["experiment"]
        proc, failed = self.rf.repair_json(
            "rollback", "--experiment", exp["experiment_id"],
            env_extra={"RTL8126_DOCTOR_TEST_FAIL_JOURNAL_WRITE": "ROLLED_BACK"},
        )
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        self.assertEqual(failed["experiment"]["status"], "ROLLBACK_FAILED")
        self.assertFalse(failed["experiment"]["rollback"]["success"])
        self.assertIn("could not be completed/persisted", failed["experiment"]["rollback"]["reason"])
        # Qdisc operations completed, but durable journal recording failed.
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        self.assertTrue((Path(exp["backup_dir"]) / "original_state.json").is_file())
        proc, retired = self.rf.repair_json("rollback", "--experiment", exp["experiment_id"])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(retired["experiment"]["status"], "ROLLED_BACK")
        self.assertTrue(retired["experiment"]["rollback"]["success"])
        self.assertTrue((Path(exp["backup_dir"]) / "original_state.json").is_file())

    def test_qdisc_apply_signal_triggers_controlled_rollback(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=sig):
                prior_log = self.rf.tc_log.read_text(encoding="utf-8") if self.rf.tc_log.exists() else ""
                prior_count = prior_log.count("fq pacing")
                proc = self.rf.popen(
                    "repair", "experiment", "--candidate", "qdisc_mq_fq_pacing",
                    "--retry-failed", "--json",
                    env_extra=self._env({
                        "FAKE_TC_DELAY_MATCH": "fq pacing",
                        "FAKE_TC_DELAY_SECONDS": "5",
                    }),
                )
                deadline = time.monotonic() + 10
                started = False
                while time.monotonic() < deadline:
                    current = self.rf.tc_log.read_text(encoding="utf-8") if self.rf.tc_log.exists() else ""
                    if current.count("fq pacing") > prior_count:
                        started = True
                        break
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                if not started:
                    out, err = proc.communicate(timeout=5)
                    self.fail(f"slow apply tc did not start: rc={proc.returncode} {err} {out}")
                proc.send_signal(sig)
                out, err = proc.communicate(timeout=20)
                self.assertEqual(proc.returncode, 0, f"{sig}: {err}\n{out}")
                report = json.loads(out)
                exp = report["experiment"]
                self.assertEqual(exp["status"], "ROLLED_BACK")
                self.assertEqual(exp["evaluation"]["classification"], "INTERRUPTED")
                self.assertTrue(exp["rollback"]["success"])
                show = " ".join(self.rf.tc_show().split())
                self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
                self.assertNotIn("qdisc fq 8001", show)
                journal = json.loads(
                    (self._experiments_dir() / f"{exp['experiment_id']}.json").read_text(encoding="utf-8")
                )
                self.assertEqual(journal["status"], "ROLLED_BACK")

    def test_keyboard_interrupt_during_apply_and_rollback_is_handled(self):
        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing",
            env_extra={"RTL8126_DOCTOR_TEST_RAISE_KEYBOARD_INTERRUPT": "apply_add_target_leaf"},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = report["experiment"]
        self.assertEqual(exp["status"], "ROLLED_BACK")
        self.assertEqual(exp["evaluation"]["classification"], "INTERRUPTED")
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)
        self.assertNotIn("qdisc fq 8001", show)
        # A second successful apply followed by KeyboardInterrupt during manual
        # rollback must leave a durable resumable ROLLING_BACK journal.
        proc, report = self.rf.repair_json(
            "experiment", "--candidate", "qdisc_mq_fq_pacing", "--retry-failed"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        exp = report["experiment"]
        proc, interrupted = self.rf.repair_json(
            "rollback", "--experiment", exp["experiment_id"],
            env_extra={"RTL8126_DOCTOR_TEST_RAISE_KEYBOARD_INTERRUPT": "rollback_delete_current_leaf"},
        )
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        self.assertEqual(interrupted["experiment"]["status"], "ROLLING_BACK")
        self.assertEqual(interrupted["experiment"]["transaction"]["phase"], "ROLLING_BACK")
        proc, recovered = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(recovered["recovered"][0]["status"], "ROLLED_BACK")
        show = " ".join(self.rf.tc_show().split())
        self.assertIn("qdisc fq_codel 8001: parent 1:1", show)

    def test_tcp_applying_without_applied_state_refuses_unrelated_user_value(self):
        baseline_path, _ = self.rf.make_baseline((900.0, 910.0))
        proc = self.rf.run(
            "repair", "experiment", "--candidate", "tcp_congestion_bbr",
            "--baseline", str(baseline_path), "--benchmark-server", SERVER, "--json",
            env_extra=self._env({"RTL8126_DOCTOR_TEST_CRASH_AFTER_TCP_WRITE": "1"}),
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        _path, journal = self._only_journal()
        self.assertEqual(journal["status"], "APPLYING")
        self.assertIsNone(journal["applied_state"])
        tcp_path = self.rf.fx.root / "proc/sys/net/ipv4/tcp_congestion_control"
        self.assertEqual(tcp_path.read_text().strip(), "bbr")
        tcp_path.write_text("reno\n", encoding="utf-8")
        proc, recovered = self.rf.repair_json("recover")
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        self.assertEqual(recovered["recovered"][0]["status"], "ROLLBACK_BLOCKED_DRIFT")
        self.assertEqual(tcp_path.read_text().strip(), "reno")
        tcp_path.write_text("bbr\n", encoding="utf-8")
        proc, recovered = self.rf.repair_json("recover", )
        # Already blocked; recovery requires explicit rollback retry after drift is corrected.
        self.assertEqual(recovered["recovered"][0]["status"], "ROLLBACK_BLOCKED_DRIFT")
        proc, rb = self.rf.repair_json("rollback", "--experiment", journal["experiment_id"])
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(rb["experiment"]["status"], "ROLLED_BACK")
        self.assertEqual(tcp_path.read_text().strip(), "cubic")

    def test_qdisc_recovery_refuses_ambiguous_interfaces_and_invalid_snapshot(self):
        proc = self.rf.run(
            "repair", "experiment", "--candidate", "qdisc_mq_fq_pacing", "--json",
            env_extra=self._env({"RTL8126_DOCTOR_TEST_CRASH_AFTER_APPLY": "1"}),
        )
        self.assertEqual(proc.returncode, 99, proc.stderr + proc.stdout)
        _path, journal = self._only_journal()
        snapshot = Path(journal["backup_dir"]) / "original_state.json"
        snapshot.unlink()
        proc, failed = self.rf.repair_json("rollback", "--experiment", journal["experiment_id"])
        self.assertEqual(proc.returncode, 7, proc.stderr + proc.stdout)
        self.assertEqual(failed["experiment"]["status"], "ROLLBACK_FAILED")
        self.assertIn("snapshot verification failed", failed["experiment"]["rollback"]["reason"])
        self.assertIn("qdisc fq 8001: parent 1:1", " ".join(self.rf.tc_show().split()))
        # Restore snapshot for the ambiguity check using a fresh journal.
        snapshot.write_text(json.dumps(journal["original_state"]), encoding="utf-8")
        self.rf.rename_interface("enp1s0", "renamed0")
        self.rf.fx.add_interface("extra0", owner_bdf=BDF)
        tc_before = self.rf.tc_state.read_text(encoding="utf-8")
        log_before = self.rf.tc_log.read_text(encoding="utf-8")
        proc, rb = self.rf.repair_json("rollback", "--experiment", journal["experiment_id"])
        self.assertEqual(proc.returncode, 4, proc.stderr + proc.stdout)
        self.assertEqual(rb["status"], "REFUSED")
        self.assertIn("multiple interfaces", rb["error"])
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), tc_before)
        self.assertEqual(self.rf.tc_log.read_text(encoding="utf-8"), log_before)

    def test_fake_tc_delete_absent_leaf_fails(self):
        self.rf.tc_state.write_text("qdisc mq 1: root \n", encoding="utf-8")
        env = {
            "FAKE_TC_STATE": str(self.rf.tc_state),
            "FAKE_TC_LOG": str(self.rf.tc_log),
        }
        proc = subprocess.run(
            [str(self.rf.fx.bin / "tc"), "qdisc", "del", "dev", IFACE, "parent", "1:1"],
            env={**os.environ, **env}, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("No such file or directory", proc.stderr)
        self.assertEqual(self.rf.tc_state.read_text(encoding="utf-8"), "qdisc mq 1: root \n")


class ControlledComparisonTests(unittest.TestCase):
    def _pair(self, variable, from_value, to_value, **cand_changes):
        baseline_compat = make_compat()
        candidate_compat = make_compat(**cand_changes)
        baseline = make_record(baseline_compat, median=905.0, low=900.0, high=910.0)
        candidate = make_record(candidate_compat, median=1190.0, low=1180.0, high=1200.0)
        declared = {"variable": variable, "from": from_value, "to": to_value}
        return baseline, candidate, declared

    def test_driver_kernel_qdisc_cc_and_link_controlled_comparisons(self):
        cases = [
            ("tcp_congestion_control", "cubic", "bbr", {"tcp_cc": "bbr"}),
            ("driver", "r8169", "r8126", {"driver": "r8126"}),
            ("kernel", "6.12.0-fixture", "6.13.0-fixture", {"kernel": "6.13.0-fixture"}),
            ("qdisc", "recoverable_mq1_fq_codel", "desired_fq_pacing",
             {"qdisc_class": "desired_fq_pacing", "qdisc_fp": "qfp-b"}),
            ("link_autonegotiation", "off", "on",
             {"link_autoneg": "on", "link_speed": 2500, "link_duplex": "Full"}),
        ]
        for variable, source, target, changes in cases:
            if variable == "link_autonegotiation":
                baseline_compat = make_compat(link_autoneg="off", link_speed=1000)
                candidate_compat = make_compat(**changes)
                baseline = make_record(baseline_compat, median=905.0, low=900.0, high=910.0)
                candidate = make_record(candidate_compat, median=1190.0, low=1180.0, high=1200.0)
                declared = {"variable": variable, "from": source, "to": target}
            else:
                baseline, candidate, declared = self._pair(variable, source, target, **changes)
            result = compare_controlled_experiment(baseline, candidate, declared)
            self.assertTrue(result["compatible"], (variable, result["incompatibilities"]))
            self.assertEqual(result["overall_verdict"], "IMPROVEMENT_EXCEEDS_VARIATION", variable)
            self.assertTrue(result["beneficial"], variable)

    def test_multiple_changes_or_unrelated_drift_rejected(self):
        baseline, candidate, declared = self._pair(
            "tcp_congestion_control", "cubic", "bbr",
            tcp_cc="bbr", qdisc_fp="qfp-b", qdisc_class="desired_fq_pacing",
        )
        result = compare_controlled_experiment(baseline, candidate, declared)
        self.assertFalse(result["compatible"])
        fields = {item["field"] for item in result["incompatibilities"]}
        self.assertIn("qdisc_fingerprint", fields)
        self.assertIn("qdisc_classification", fields)
        self.assertIn("qdisc_fingerprint",
                      {item["field"] for item in result["unrelated_environment_changes"]})

        # Declared value not actually observed must be rejected too.
        baseline, candidate, declared = self._pair(
            "tcp_congestion_control", "reno", "bbr", tcp_cc="bbr"
        )
        result = compare_controlled_experiment(baseline, candidate, declared)
        self.assertFalse(result["compatible"])
        self.assertIn(
            "declared_change.tcp_congestion_control.baseline",
            {item["field"] for item in result["incompatibilities"]},
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
