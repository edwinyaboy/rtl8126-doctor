#!/usr/bin/env python3
"""Fixture-only tests for the benchmark engine (no real network traffic)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest

TESTS_DIR = Path(__file__).resolve().parent
REPO = TESTS_DIR.parent
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(REPO))

from test_doctor import DoctorFixture  # noqa: E402
from rtl8126_doctor.benchmark_history import compare_benchmark_records  # noqa: E402

DOCTOR = REPO / "rtl8126-doctor"

FAKE_TOOL = r'''#!/usr/bin/env python3
import json, os, pathlib, sys, time
name = os.path.basename(sys.argv[0])
root = pathlib.Path(os.environ["RTL8126_DOCTOR_ROOT"])
cfg_path = root / f"benchmark_fake_{name}.json"
if not cfg_path.is_file():
    sys.stderr.write(f"no fake config for {name}\n")
    raise SystemExit(127)
cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
args = sys.argv[1:]
if args == ["--version"]:
    out = cfg.get("version_stdout", "fake version\n")
    err = cfg.get("version_stderr", "")
    sys.stdout.write(out)
    sys.stderr.write(err)
    raise SystemExit(int(cfg.get("version_rc", 0)))
log = root / "fake_args.log"
with log.open("a", encoding="utf-8") as fh:
    fh.write(name + " " + " ".join(args) + "\n")
state_file = root / f".fake_{name}_state"
idx = int(state_file.read_text().strip()) if state_file.is_file() else 0
state_file.write_text(str(idx + 1), encoding="utf-8")
responses = cfg.get("responses", [])
resp = responses[idx] if idx < len(responses) else cfg.get("default", {})
for rel, content in resp.get("mutations", {}).items():
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
pidfile = resp.get("pidfile")
if pidfile:
    (root / pidfile).write_text(str(os.getpid()), encoding="utf-8")
sleep = resp.get("sleep", 0)
if sleep:
    time.sleep(float(sleep))
sys.stdout.write(resp.get("stdout", ""))
sys.stderr.write(resp.get("stderr", ""))
raise SystemExit(int(resp.get("rc", 0)))
'''


def _iperf_result(throughput_mbps, retransmits=0, remote_host="198.51.100.20",
                  local_host="192.0.2.10", udp=False, jitter=None, lost=None):
    bits = float(throughput_mbps) * 1_000_000.0
    sent = {"bits_per_second": bits, "retransmits": retransmits}
    received = {"bits_per_second": bits}
    end = {"sum_sent": sent, "sum_received": received}
    if udp:
        end["sum"] = {
            "bits_per_second": bits,
            "jitter_ms": jitter if jitter is not None else 0.5,
            "lost_packets": lost if lost is not None else 2,
            "lost_percent": 0.1,
        }
    return json.dumps(
        {
            "start": {
                "connected": [
                    {"local_host": local_host, "remote_host": remote_host, "remote_port": 5201}
                ]
            },
            "intervals": [],
            "end": end,
        }
    )


def _ookla_result(download_mbps=800.0, upload_mbps=400.0, latency=12.5, jitter=1.5,
                  packet_loss=0.0, server=None, include_upload=True, include_download=True):
    data = {
        "type": "result",
        "ping": {"latency": latency, "jitter": jitter, "low": 10.0, "high": 15.0},
        "timestamp": "2026-12-29T00:00:00Z",
        "server": server
        or {
            "id": 12345,
            "name": "Fixture Server",
            "location": "Fixture City",
            "country": "XX",
            "host": "speedtest.example.test",
            "port": 8080,
            "ip": "198.51.100.30",
        },
        "interface": {
            "internalIp": "192.0.2.10",
            "externalIp": "203.0.113.5",
        },
        "result": {"url": "https://example.test/result/12345"},
    }
    if include_download and download_mbps is not None:
        data["download"] = {
            "bandwidth": float(download_mbps) * 1_000_000.0 / 8.0,
            "bytes": 1_000_000_000,
            "elapsed": 10000,
        }
    if include_upload and upload_mbps is not None:
        data["upload"] = {
            "bandwidth": float(upload_mbps) * 1_000_000.0 / 8.0,
            "bytes": 500_000_000,
            "elapsed": 10000,
        }
    if packet_loss is not None:
        data["packetLoss"] = packet_loss
    return data


class BenchFixture:
    def __init__(self):
        self.fx = DoctorFixture()
        self.fx.add_adapter("0000:01:00.0", iface="enp1s0", driver="r8169", rx_queues=4, tx_queues=4)
        self.fx.add_interface("other0", mac="02:00:00:00:00:02")
        self.fx.write_root("sys/class/net/enp1s0/statistics/rx_bytes", "1000\n")
        self.fx.write_root("sys/class/net/enp1s0/statistics/tx_bytes", "2000\n")
        self.fx.write_root("sys/class/net/enp1s0/statistics/rx_packets", "10\n")
        self.fx.write_root("sys/class/net/enp1s0/statistics/tx_packets", "20\n")
        self.fx.write_root("sys/class/net/enp1s0/carrier_changes", "0\n")
        self.fx.write_root("sys/class/net/other0/statistics/rx_bytes", "100\n")
        self.fx.write_root("sys/class/net/other0/statistics/tx_bytes", "100\n")
        self.base_mutations = {
            "proc/stat": (
                "cpu 100 0 50 850 0 0 0 0\n"
                "cpu0 100 0 50 850 0 0 0 0\n"
            ),
            "proc/softirqs": "        CPU0\nNET_RX: 100\nNET_TX: 50\n",
            "proc/interrupts": "           CPU0\n130:       10    enp1s0-rx-0\n",
            "proc/net/snmp": (
                "Tcp: RtoAlgorithm RtoMin RtoMax MaxConn ActiveOpens PassiveOpens "
                "AttemptFails EstabResets CurrEstab InSegs OutSegs RetransSegs "
                "InErrs OutRsts InCsumErrors\n"
                "Tcp: 1 200 120000 -1 10 10 0 0 5 1000 1000 10 0 0 0\n"
            ),
        }
        for rel, content in self.base_mutations.items():
            self.fx.write_root(rel, content)

    def cleanup(self):
        self.fx.cleanup()

    def install_tool(self, name: str, config: dict):
        path = self.fx.bin / name
        path.write_text(FAKE_TOOL, encoding="utf-8")
        path.chmod(0o755)
        self.fx.write_root(f"benchmark_fake_{name}.json", json.dumps(config))

    def telemetry_mutations(self, run_number: int, *, competing: bool = False,
                            high_cpu: bool = False, retrans_per_run: int = 5):
        busy = 950 if high_cpu else 500
        idle = 50 if high_cpu else 500
        total_before = 1000
        mutations = {
            "sys/class/net/enp1s0/statistics/rx_bytes": str(1000 + run_number * 1_000_000),
            "sys/class/net/enp1s0/statistics/tx_bytes": str(2000 + run_number * 2_000_000),
            "sys/class/net/enp1s0/statistics/rx_packets": str(10 + run_number * 100),
            "sys/class/net/enp1s0/statistics/tx_packets": str(20 + run_number * 200),
            "sys/class/net/enp1s0/statistics/rx_errors": str(run_number * 2),
            "sys/class/net/enp1s0/statistics/tx_dropped": str(run_number * 3),
            "sys/class/net/enp1s0/carrier_changes": str(run_number),
            "proc/stat": (
                f"cpu {100 + run_number * busy} 0 50 {850 + run_number * idle} 0 0 0 0\n"
                f"cpu0 {100 + run_number * busy} 0 50 {850 + run_number * idle} 0 0 0 0\n"
            ),
            "proc/softirqs": f"        CPU0\nNET_RX: {100 + run_number * 100}\nNET_TX: {50 + run_number * 50}\n",
            "proc/interrupts": f"           CPU0\n130:       {10 + run_number * 5}    enp1s0-rx-0\n",
            "proc/net/snmp": (
                "Tcp: RtoAlgorithm RtoMin RtoMax MaxConn ActiveOpens PassiveOpens "
                "AttemptFails EstabResets CurrEstab InSegs OutSegs RetransSegs "
                "InErrs OutRsts InCsumErrors\n"
                f"Tcp: 1 200 120000 -1 10 10 0 0 5 1000 {1000 + run_number * 1000} "
                f"{10 + run_number * retrans_per_run} 0 0 0\n"
            ),
        }
        if competing:
            mutations["sys/class/net/other0/statistics/rx_bytes"] = str(100 + run_number * 3_000_000)
        return mutations

    def iperf_responses(self, throughputs, *, retransmits=None, competing_run=None,
                        high_cpu=False, retrans_per_run=5, rc_list=None, stderr_list=None,
                        udp=False):
        responses = []
        for idx, mbps in enumerate(throughputs, 1):
            retransmits = retransmits or [0] * len(throughputs)
            rc = (rc_list or [0] * len(throughputs))[idx - 1]
            stderr = (stderr_list or [""] * len(throughputs))[idx - 1]
            response = {
                "stdout": _iperf_result(mbps, retransmits=retransmits[idx - 1], udp=udp) if rc == 0 else "",
                "stderr": stderr,
                "rc": rc,
                "mutations": self.telemetry_mutations(
                    idx, competing=(competing_run == idx),
                    high_cpu=high_cpu, retrans_per_run=retrans_per_run,
                ),
            }
            responses.append(response)
        return {"version_stdout": "iperf 3.16 (cJSON 1.7.15)\n", "responses": responses, "default": {"rc": 1, "stderr": "no fake response\n"}}

    def speedtest_responses(self, results, *, rc_list=None, stderr_list=None):
        responses = []
        for idx, result in enumerate(results, 1):
            rc = (rc_list or [0] * len(results))[idx - 1]
            stderr = (stderr_list or [""] * len(results))[idx - 1]
            stdout = json.dumps(result) + "\n" if isinstance(result, dict) else str(result)
            responses.append(
                {
                    "stdout": stdout if rc == 0 else "",
                    "stderr": stderr,
                    "rc": rc,
                    "mutations": self.telemetry_mutations(idx),
                }
            )
        return {"version_stdout": "Speedtest by Ookla 1.2.3.0 (fixture)\n", "responses": responses, "default": {"rc": 1, "stderr": "no fake response\n"}}

    def run(self, *args: str, env_extra: dict | None = None):
        return self.fx.run(*args)


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.bf = BenchFixture()

    def tearDown(self):
        self.bf.cleanup()

    def test_iperf3_missing(self):
        proc = self.bf.run("benchmark", "--lan", "--server", "iperf.example.test", "--json")
        self.assertEqual(proc.returncode, 3)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "UNAVAILABLE")
        self.assertEqual(report["tool_info"]["status"], "UNAVAILABLE")
        self.assertEqual(report["runs"], [])
        self.assertIn("iperf3", report["tool_info"]["reason"])
        self.assertFalse((self.bf.fx.root / "fake_args.log").exists())

    def test_different_endpoints_have_distinct_fingerprints(self):
        self.bf.install_tool("iperf3", self.bf.iperf_responses([500.0, 510.0]))
        first = self.bf.run(
            "benchmark", "--lan", "--server", "server-a.example.test", "--runs", "1", "--json"
        )
        second = self.bf.run(
            "benchmark", "--lan", "--server", "server-b.example.test", "--runs", "1", "--json"
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        report_a = json.loads(first.stdout)
        report_b = json.loads(second.stdout)
        self.assertEqual(report_a["plan"]["role"], "client")
        self.assertFalse(report_a["plan"]["listener_started"])
        self.assertNotEqual(
            report_a["plan"]["endpoint_fingerprint"],
            report_b["plan"]["endpoint_fingerprint"],
        )
        # Both reports are otherwise compatible except for the endpoint.
        comparison = compare_benchmark_records(report_a, report_b)
        self.assertFalse(comparison["compatible"])
        self.assertIn("endpoint_fingerprint", {i["field"] for i in comparison["incompatibilities"]})

    def test_ookla_missing_and_non_native(self):
        proc = self.bf.run("benchmark", "--wan", "--json")
        self.assertEqual(proc.returncode, 3)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "UNAVAILABLE")
        self.assertIn("speedtest", report["tool_info"]["reason"])
        self.bf.install_tool("speedtest", {"version_stdout": "speedtest-cli 2.1.3\n"})
        proc = self.bf.run("benchmark", "--wan", "--json")
        self.assertEqual(proc.returncode, 3)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "UNAVAILABLE")
        self.assertIn("native Ookla", report["tool_info"]["reason"])
        self.assertEqual(report["runs"], [])
        self.assertFalse((self.bf.fx.root / "fake_args.log").exists())

    def test_lan_success_statistics_telemetry_notice_and_privacy(self):
        self.bf.install_tool(
            "iperf3",
            self.bf.iperf_responses([900.0, 950.0, 1000.0], retransmits=[2, 0, 1]),
        )
        proc = self.bf.run(
            "benchmark", "--lan", "--server", "iperf.example.test", "--duration", "5",
            "--warmup", "1", "--runs", "3", "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Benchmark plan (LAN", proc.stderr)
        self.assertIn("No listener/server", proc.stderr)
        self.assertNotIn("iperf.example.test", proc.stderr)
        self.assertNotIn("iperf.example.test", proc.stdout)
        self.assertNotIn("198.51.100.20", proc.stdout)
        self.assertNotIn("192.0.2.10", proc.stdout)
        self.assertNotIn("enp1s0", proc.stdout)
        self.assertNotIn("0000:01:00.0", proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(report["mode"], "lan")
        self.assertEqual(report["status"], "COMPLETE")
        self.assertEqual(len(report["runs"]), 3)
        self.assertEqual(report["aggregate"]["runs_complete"], 3)
        stats = report["aggregate"]["throughput"]
        self.assertEqual(stats["sample_count"], 3)
        self.assertEqual(stats["median_mbps"], 950.0)
        self.assertEqual(stats["min_mbps"], 900.0)
        self.assertEqual(stats["max_mbps"], 1000.0)
        self.assertEqual(stats["range_mbps"], 100.0)
        self.assertEqual(stats["relative_range_percent"], round(100.0 / 950.0 * 100.0, 4))
        self.assertEqual(report["aggregate"]["streams"], 1)
        self.assertEqual(report["aggregate"]["stream_mode"], "single")
        first_delta = report["runs"][0]["telemetry_delta"]
        self.assertEqual(first_delta["interface_io"]["rx_bytes_delta"], 1_000_000)
        self.assertEqual(first_delta["interface_io"]["tx_bytes_delta"], 2_000_000)
        self.assertEqual(first_delta["interface_io"]["errors_drops"]["rx_errors"], 2)
        self.assertEqual(first_delta["interface_io"]["errors_drops"]["tx_dropped"], 3)
        self.assertEqual(first_delta["tcp"]["retrans_segs_delta"], 5)
        self.assertEqual(first_delta["tcp"]["out_segs_delta"], 1000)
        self.assertEqual(first_delta["tcp"]["retransmission_ratio"], 0.005)
        self.assertEqual(first_delta["cpu"]["busy_percent"], 50.0)
        self.assertEqual(first_delta["softirqs"]["net_rx_delta"], 100)
        self.assertEqual(first_delta["softirqs"]["net_tx_delta"], 50)
        self.assertEqual(first_delta["interrupts"]["total_delta"], 5)
        self.assertEqual(first_delta["link"]["carrier_changes_delta"], 1)
        self.assertFalse(first_delta["competing_activity"]["detected"])
        self.assertEqual(report["runs"][0]["measurement"]["retransmits"], 2)
        self.assertEqual(report["runs"][1]["measurement"]["retransmits"], 0)
        self.assertEqual(report["runs"][2]["measurement"]["retransmits"], 1)
        self.assertEqual(report["aggregate"]["iperf3_retransmits"]["sample_count"], 3)
        args_log = (self.bf.fx.root / "fake_args.log").read_text(encoding="utf-8")
        self.assertIn("iperf3 -c iperf.example.test -p 5201 -t 5.0 -P 1 -J -O 1.0", args_log)
        self.assertNotIn(" -s", args_log)
        # Raw result is preserved without leaking the remote/local hosts.
        raw_connected = report["runs"][0]["raw_result"]["start"]["connected"][0]
        self.assertNotIn("198.51.100.20", json.dumps(raw_connected))
        self.assertNotIn("192.0.2.10", json.dumps(raw_connected))
        self.assertEqual(report["history"]["saved"], False)
        self.assertEqual(report["history"]["requested"], False)

    def test_lan_options_reverse_streams_duration_port_bind_udp(self):
        self.bf.install_tool("iperf3", self.bf.iperf_responses([500.0, 520.0], udp=True))
        proc = self.bf.run(
            "benchmark", "--lan", "--server", "iperf.example.test", "--port", "5202",
            "--reverse", "--streams", "4", "--duration", "10", "--warmup", "2",
            "--runs", "2", "--bind-address", "192.0.2.10", "--udp",
            "--udp-bandwidth", "200M", "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["plan"]["direction"], "download")
        self.assertEqual(report["plan"]["streams"], 4)
        self.assertEqual(report["plan"]["stream_mode"], "multi")
        self.assertEqual(report["plan"]["protocol"], "udp")
        self.assertEqual(report["plan"]["port"], 5202)
        self.assertEqual(report["aggregate"]["streams"], 4)
        self.assertEqual(report["aggregate"]["stream_mode"], "multi")
        self.assertEqual(report["aggregate"]["throughput"]["median_mbps"], 510.0)
        measurement = report["runs"][0]["measurement"]
        self.assertEqual(measurement["jitter_ms"], 0.5)
        self.assertEqual(measurement["lost_packets"], 2)
        self.assertEqual(measurement["lost_percent"], 0.1)
        args_log = (self.bf.fx.root / "fake_args.log").read_text(encoding="utf-8")
        for token in ("-p 5202", "-t 10.0", "-P 4", "-O 2.0", "-R", "-B 192.0.2.10", "-u", "-b 200M"):
            self.assertIn(token, args_log)
        self.assertNotIn(" -s", args_log)
        self.assertNotIn("192.0.2.10", proc.stdout)

    def test_lan_failed_connection_and_invalid_incomplete_measurements(self):
        # Failed connection.
        self.bf.install_tool(
            "iperf3",
            self.bf.iperf_responses(
                [0.0], rc_list=[1], stderr_list=["iperf3: error - unable to connect to server: Connection refused\n"]
            ),
        )
        proc = self.bf.run("benchmark", "--lan", "--server", "iperf.example.test", "--runs", "1", "--json")
        self.assertEqual(proc.returncode, 2)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(report["runs"][0]["status"], "FAILED")
        self.assertIsNone(report["runs"][0]["measurement"]["throughput_mbps"])
        self.assertIn("unable to connect", report["runs"][0]["measurement"]["error"])
        self.assertEqual(report["aggregate"]["runs_failed"], 1)
        self.assertEqual(report["aggregate"]["throughput"]["sample_count"], 0)
        self.assertEqual(len(report["runs"][0]["telemetry_delta"]["interface_io"]["counters"]) > 0, True)

        # Invalid JSON output.
        self.bf.cleanup()
        self.bf = BenchFixture()
        self.bf.install_tool("iperf3", {"version_stdout": "iperf 3.16\n", "responses": [{"stdout": "not-json\n", "rc": 0}]})
        proc = self.bf.run("benchmark", "--lan", "--server", "iperf.example.test", "--json")
        self.assertEqual(proc.returncode, 2)
        report = json.loads(proc.stdout)
        self.assertEqual(report["runs"][0]["status"], "FAILED")
        self.assertIsNone(report["runs"][0]["measurement"]["throughput_mbps"])

        # rc 0 but missing end summary: incomplete, not zero.
        self.bf.cleanup()
        self.bf = BenchFixture()
        self.bf.install_tool(
            "iperf3",
            {"version_stdout": "iperf 3.16\n", "responses": [{"stdout": json.dumps({"start": {}, "end": {}}), "rc": 0}]},
        )
        proc = self.bf.run("benchmark", "--lan", "--server", "iperf.example.test", "--json")
        self.assertEqual(proc.returncode, 2)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "INCOMPLETE")
        self.assertEqual(report["runs"][0]["status"], "INCOMPLETE")
        self.assertIsNone(report["runs"][0]["measurement"]["throughput_mbps"])
        self.assertEqual(report["aggregate"]["throughput"]["median_mbps"], None)

    def test_wan_complete_repeated_and_provider_metadata(self):
        results = [
            _ookla_result(800.0, 400.0, latency=12.5, jitter=1.5, packet_loss=0.0),
            _ookla_result(820.0, 420.0, latency=13.0, jitter=1.7, packet_loss=0.0),
        ]
        self.bf.install_tool("speedtest", self.bf.speedtest_responses(results))
        proc = self.bf.run(
            "benchmark", "--wan", "--runs", "2", "--server-id", "12345", "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Benchmark plan (WAN", proc.stderr)
        self.assertIn("significant downstream/upstream bandwidth", proc.stderr)
        self.assertNotIn("speedtest.example.test", proc.stdout)
        self.assertNotIn("198.51.100.30", proc.stdout)
        self.assertNotIn("12345", proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "COMPLETE")
        self.assertEqual(report["aggregate"]["runs_complete"], 2)
        self.assertEqual(report["aggregate"]["download"]["median_mbps"], 810.0)
        self.assertEqual(report["aggregate"]["upload"]["median_mbps"], 410.0)
        self.assertEqual(report["aggregate"]["provider_reported"]["latency_ms"]["median_mbps"], 12.75)
        self.assertEqual(report["aggregate"]["provider_reported"]["jitter_ms"]["median_mbps"], 1.6)
        self.assertEqual(report["aggregate"]["provider_reported"]["packet_loss_percent"]["median_mbps"], 0.0)
        self.assertEqual(report["aggregate"]["local_latency"], "NOT_MEASURED")
        self.assertEqual(report["runs"][0]["measurement"]["latency_source"], "provider_reported")
        self.assertEqual(report["runs"][0]["measurement"]["locally_measured"]["latency_ms"], "NOT_MEASURED")
        self.assertTrue(report["runs"][0]["measurement"]["server"]["fingerprint"])
        self.assertEqual(report["runs"][0]["measurement"]["server"]["selection"], "explicit")
        args_log = (self.bf.fx.root / "fake_args.log").read_text(encoding="utf-8")
        self.assertIn("speedtest --format=json --accept-license --accept-gdpr --server-id=12345", args_log)

    def test_wan_incomplete_upload_not_zero_and_failed(self):
        incomplete = _ookla_result(800.0, 400.0, include_upload=False)
        complete = _ookla_result(820.0, 420.0)
        self.bf.install_tool("speedtest", self.bf.speedtest_responses([incomplete, complete]))
        proc = self.bf.run("benchmark", "--wan", "--runs", "2", "--json")
        self.assertEqual(proc.returncode, 2)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "INCOMPLETE")
        first = report["runs"][0]
        self.assertEqual(first["status"], "INCOMPLETE")
        self.assertIsNone(first["measurement"]["upload_mbps"])
        self.assertEqual(first["measurement"]["upload_status"], "INCOMPLETE")
        self.assertEqual(first["measurement"]["download_mbps"], 800.0)
        self.assertIn("missing upload", first["measurement"]["error"])
        # Aggregate upload must not be zero and uses only the one complete sample.
        self.assertEqual(report["aggregate"]["upload"]["sample_count"], 1)
        self.assertEqual(report["aggregate"]["upload"]["median_mbps"], 420.0)
        self.assertEqual(report["aggregate"]["download"]["sample_count"], 2)
        self.assertEqual(report["aggregate"]["download"]["median_mbps"], 810.0)
        self.assertEqual(report["aggregate"]["runs_incomplete"], 1)
        self.assertEqual(report["aggregate"]["runs_complete"], 1)

        self.bf.cleanup()
        self.bf = BenchFixture()
        self.bf.install_tool(
            "speedtest",
            {
                "version_stdout": "Speedtest by Ookla 1.2.3.0 (fixture)\n",
                "responses": [{"stdout": "", "stderr": "speedtest failed\n", "rc": 1}],
            },
        )
        proc = self.bf.run("benchmark", "--wan", "--json")
        self.assertEqual(proc.returncode, 2)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(report["runs"][0]["status"], "FAILED")
        self.assertIsNone(report["runs"][0]["measurement"]["upload_mbps"])
        self.assertIsNone(report["runs"][0]["measurement"]["download_mbps"])
        self.assertIn("speedtest failed", report["runs"][0]["measurement"]["error"])

    def test_wan_privacy_include_sensitive(self):
        self.bf.install_tool(
            "speedtest",
            self.bf.speedtest_responses([_ookla_result(), _ookla_result(), _ookla_result()]),
        )
        default = self.bf.run("benchmark", "--wan", "--json")
        self.assertEqual(default.returncode, 0, default.stderr)
        for sensitive in (
            "speedtest.example.test", "198.51.100.30", "Fixture Server", "Fixture City",
            "203.0.113.5", "192.0.2.10", "example.test/result", "enp1s0", "0000:01:00.0",
        ):
            self.assertNotIn(sensitive, default.stdout)
        self.assertNotIn("Fixture Server", self.bf.run("benchmark", "--wan").stdout)

        sensitive = self.bf.run("benchmark", "--wan", "--json", "--include-sensitive")
        self.assertEqual(sensitive.returncode, 0, sensitive.stderr)
        report = json.loads(sensitive.stdout)
        self.assertEqual(report["target"]["interface"], "enp1s0")
        self.assertEqual(report["target"]["bdf"], "0000:01:00.0")
        self.assertEqual(report["runs"][0]["measurement"]["server"]["name"], "Fixture Server")
        self.assertEqual(report["runs"][0]["measurement"]["server"]["host"], "speedtest.example.test")

    def test_competing_activity_detection_and_hypothesis(self):
        self.bf.install_tool("iperf3", self.bf.iperf_responses([500.0], competing_run=1))
        proc = self.bf.run("benchmark", "--lan", "--server", "iperf.example.test", "--runs", "1", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        competing = report["runs"][0]["telemetry_delta"]["competing_activity"]
        self.assertEqual(competing["status"], "AVAILABLE")
        self.assertTrue(competing["detected"])
        self.assertTrue(competing["interfaces"][0]["over_threshold"])
        self.assertTrue(report["aggregate"]["telemetry"]["competing_activity"]["any_detected"])
        self.assertIn("adaptive.measurement_interference", {h["rule_id"] for h in report["hypotheses"]})
        self.assertTrue(report["runs"][0]["competing_activity_warning"])

    def test_missing_telemetry_sources(self):
        for rel in (
            "proc/stat", "proc/softirqs", "proc/interrupts", "proc/net/snmp",
        ):
            (self.bf.fx.root / rel).unlink()
        # Remove target stats and other0 stats, and ethtool for missing driver stats/link.
        shutil_rm(self.bf.fx.root / "sys/class/net/enp1s0/statistics")
        shutil_rm(self.bf.fx.root / "sys/class/net/other0/statistics")
        self.bf.fx.remove_fake_command("ethtool")
        self.bf.install_tool("iperf3", self.bf.iperf_responses([500.0]))
        proc = self.bf.run("benchmark", "--lan", "--server", "iperf.example.test", "--runs", "1", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        delta = report["runs"][0]["telemetry_delta"]
        self.assertEqual(delta["interface_io"]["status"], "UNAVAILABLE")
        self.assertEqual(delta["driver_statistics"]["status"], "UNAVAILABLE")
        self.assertEqual(delta["cpu"]["status"], "UNAVAILABLE")
        self.assertEqual(delta["softirqs"]["status"], "UNAVAILABLE")
        self.assertEqual(delta["interrupts"]["status"], "UNAVAILABLE")
        self.assertEqual(delta["tcp"]["status"], "UNAVAILABLE")
        self.assertEqual(delta["competing_activity"]["status"], "UNAVAILABLE")
        aggregate_telemetry = report["aggregate"]["telemetry"]
        self.assertEqual(aggregate_telemetry["interface_errors_drops"]["status"], "UNAVAILABLE")
        self.assertEqual(aggregate_telemetry["cpu"]["status"], "UNAVAILABLE")
        self.assertEqual(aggregate_telemetry["tcp_retransmissions"]["status"], "UNAVAILABLE")

    def test_cancellation_stops_run_and_cleans_child_process(self):
        self.bf.install_tool(
            "iperf3",
            {
                "version_stdout": "iperf 3.16\n",
                "responses": [
                    {"stdout": _iperf_result(100), "rc": 0, "sleep": 20, "pidfile": "fake_iperf.pid"},
                    {"stdout": _iperf_result(100), "rc": 0},
                ],
            },
        )
        self.bf.fx.cmd_file.write_text(json.dumps(self.bf.fx.commands), encoding="utf-8")
        env = {
            "PATH": str(self.bf.fx.bin),
            "RTL8126_DOCTOR_ROOT": str(self.bf.fx.root),
            "DOCTOR_FAKE_COMMANDS": str(self.bf.fx.cmd_file),
            "USER": self.bf.fx.user,
            "LOGNAME": self.bf.fx.user,
            "HOME": self.bf.fx.home,
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = subprocess.Popen(
            [str(DOCTOR), "benchmark", "--lan", "--server", "iperf.example.test", "--runs", "2", "--json"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        pidfile = self.bf.fx.root / "fake_iperf.pid"
        deadline = time.time() + 8
        while not pidfile.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(pidfile.exists(), "fake iperf3 did not start in time")
        child_pid = int(pidfile.read_text(encoding="utf-8"))
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            self.fail("fake iperf3 child was not alive before cancellation")
        proc.send_signal(signal.SIGINT)
        out, err = proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, 130, f"stdout={out}\nstderr={err}")
        report = json.loads(out)
        self.assertEqual(report["status"], "CANCELLED")
        self.assertEqual(len(report["runs"]), 1)
        self.assertEqual(report["runs"][0]["status"], "CANCELLED")
        self.assertEqual(report["runs"][0]["measurement"]["status"], "CANCELLED")
        # Child process group must be gone (no lingering iperf3 listener/client).
        deadline = time.time() + 3
        alive = True
        while time.time() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        self.assertFalse(alive, "cancelled fake iperf3 process is still running")
        # Human plan notice was emitted before traffic started.
        self.assertIn("Benchmark plan (LAN", err)

    def test_adaptive_hypotheses_cpu_retrans_link_and_single_stream(self):
        # Link issue in phase-1 context plus high CPU/retrans and single-stream low throughput.
        self.bf.fx.remove_fake_command("ethtool")
        self.bf.fx.add_adapter(
            "0000:02:00.0", iface="enp2s0", driver="r8169", carrier="0", operstate="down",
            rx_queues=4, tx_queues=4,
        )
        # Make target the first/only carrier? We already have enp1s0 from setUp; use it and
        # set its carrier down + speed data manually.
        self.bf.fx.write_root("sys/class/net/enp1s0/carrier", "0\n")
        self.bf.fx.write_root("sys/class/net/enp1s0/operstate", "down\n")
        self.bf.install_tool(
            "iperf3",
            self.bf.iperf_responses([100.0], high_cpu=True, retrans_per_run=100),
        )
        proc = self.bf.run(
            "benchmark", "--lan", "--server", "iperf.example.test", "--interface", "enp1s0",
            "--runs", "1", "--json",
        )
        # Multiple RTL interfaces exist; explicit --interface selects enp1s0.
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        rules = {h["rule_id"] for h in report["hypotheses"]}
        self.assertIn("adaptive.link_investigation_first", rules)
        self.assertIn("adaptive.cpu_or_interrupt_saturation", rules)
        self.assertIn("adaptive.local_retransmissions_high", rules)
        # Single-stream hypothesis is generated for an explicit single stream.
        self.assertIn("adaptive.single_stream_context", rules)
        self.assertEqual(report["target"]["interface"], "<redacted-iface-1>")

    def test_history_compare_compatible_incompatible_and_variation(self):
        import tempfile
        history = Path(tempfile.mkdtemp(prefix="rtl8126-history-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(history, ignore_errors=True))
        # Baseline: 3 runs median 950, range 100.
        self.bf.install_tool("iperf3", self.bf.iperf_responses([900.0, 950.0, 1000.0]))
        proc = self.bf.run(
            "benchmark", "--lan", "--server", "iperf.example.test", "--runs", "3",
            "--history-dir", str(history), "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        base = json.loads(proc.stdout)
        self.assertTrue(base["history"]["saved"])
        self.assertTrue(Path(base["history"]["record_path"]).is_file())
        base_path = Path(base["history"]["record_path"])
        self.assertEqual(oct(base_path.stat().st_mode & 0o777), "0o600")

        # Candidate: median 1150, range 100 -> delta 200 > max range 100.
        self.bf.cleanup()
        self.bf = BenchFixture()
        self.bf.install_tool("iperf3", self.bf.iperf_responses([1100.0, 1150.0, 1200.0]))
        proc = self.bf.run(
            "benchmark", "--lan", "--server", "iperf.example.test", "--runs", "3",
            "--history-dir", str(history), "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cand = json.loads(proc.stdout)
        cand_path = Path(cand["history"]["record_path"])
        self.assertEqual(len(list(history.glob("benchmark-*.json"))), 2)

        comp_proc = self.bf.run("benchmark", "--compare", "--history-dir", str(history), "--json")
        self.assertEqual(comp_proc.returncode, 0, comp_proc.stderr)
        comp_report = json.loads(comp_proc.stdout)
        self.assertEqual(comp_report["mode"], "compare")
        self.assertEqual(comp_report["status"], "COMPARISON")
        comparison = comp_report["comparison"]
        self.assertTrue(comparison["compatible"])
        self.assertEqual(comparison["overall_verdict"], "IMPROVEMENT_EXCEEDS_VARIATION")
        self.assertTrue(comparison["beneficial"])
        metric = comparison["metrics"]["throughput"]
        self.assertEqual(metric["delta_mbps"], 200.0)
        self.assertEqual(metric["variation_threshold_mbps"], 100.0)
        self.assertTrue(metric["exceeds_run_to_run_variation"])

        # Baseline/candidate file compare with one sample each -> insufficient repetitions.
        one_path = self.bf.fx.tmp / "one.json"
        one = json.loads(json.dumps(cand))
        one["aggregate"]["throughput"] = {
            "sample_count": 1, "median_mbps": 1200.0, "min_mbps": 1200.0,
            "max_mbps": 1200.0, "range_mbps": 0.0, "relative_range_percent": 0.0,
            "mean_mbps": 1200.0, "sample_stdev_mbps": None,
        }
        one_path.write_text(json.dumps(one), encoding="utf-8")
        comp = self.bf.run(
            "benchmark", "--compare", "--baseline", str(base_path), "--candidate", str(one_path), "--json"
        )
        comparison = json.loads(comp.stdout)["comparison"]
        self.assertTrue(comparison["compatible"])
        self.assertEqual(comparison["overall_verdict"], "INSUFFICIENT_REPETITIONS")
        self.assertFalse(comparison["beneficial"])

        # Incompatible endpoint.
        other = json.loads(json.dumps(cand))
        other["compatibility"]["endpoint_fingerprint"] = "different-endpoint"
        other_path = self.bf.fx.tmp / "other-endpoint.json"
        other_path.write_text(json.dumps(other), encoding="utf-8")
        comp = self.bf.run(
            "benchmark", "--compare", "--baseline", str(cand_path), "--candidate", str(other_path), "--json"
        )
        comparison = json.loads(comp.stdout)["comparison"]
        self.assertFalse(comparison["compatible"])
        self.assertEqual(comparison["overall_verdict"], "INCOMPATIBLE")
        self.assertFalse(comparison["beneficial"])
        self.assertIn("endpoint_fingerprint", {i["field"] for i in comparison["incompatibilities"]})

        # Incompatible stream count / driver / duration / incomplete status.
        for field, value in (
            ("streams", 4), ("driver", "r8126"), ("duration_seconds", 10.0),
        ):
            modified = json.loads(json.dumps(cand))
            modified["compatibility"][field] = value
            mod_path = self.bf.fx.tmp / f"modified-{field}.json"
            mod_path.write_text(json.dumps(modified), encoding="utf-8")
            comp = self.bf.run(
                "benchmark", "--compare", "--baseline", str(cand_path), "--candidate", str(mod_path), "--json"
            )
            comparison = json.loads(comp.stdout)["comparison"]
            self.assertFalse(comparison["compatible"], field)
            self.assertIn(field, {i["field"] for i in comparison["incompatibilities"]})
        incomplete = json.loads(json.dumps(cand))
        incomplete["status"] = "INCOMPLETE"
        inc_path = self.bf.fx.tmp / "incomplete.json"
        inc_path.write_text(json.dumps(incomplete), encoding="utf-8")
        comp = self.bf.run(
            "benchmark", "--compare", "--baseline", str(cand_path), "--candidate", str(inc_path), "--json"
        )
        comparison = json.loads(comp.stdout)["comparison"]
        self.assertFalse(comparison["compatible"])
        self.assertIn("status", {i["field"] for i in comparison["incompatibilities"]})

    def test_direct_compare_rejects_competing_activity(self):
        base = {
            "report_type": "rtl8126-doctor-benchmark-report",
            "schema_version": "1.0",
            "mode": "lan", "status": "COMPLETE",
            "compatibility": {
                "mode": "lan", "transport": "iperf3", "protocol": "tcp",
                "interface_fingerprint": "iface-fp", "hardware_key": {"vendor_id": "0x10ec"},
                "endpoint_fingerprint": "ep-fp", "direction": "upload", "streams": 1,
                "duration_seconds": 5.0, "warmup_seconds": 1.0, "driver": "r8169",
                "kernel_release": "6.12.0", "server_selection": None,
            },
            "aggregate": {
                "throughput": {"sample_count": 2, "median_mbps": 900.0, "range_mbps": 20.0},
                "telemetry": {"competing_activity": {"any_detected": False}},
            },
            "target": {"interface": "<redacted-iface-1>"},
        }
        candidate = json.loads(json.dumps(base))
        candidate["aggregate"]["throughput"]["median_mbps"] = 1000.0
        candidate["aggregate"]["telemetry"]["competing_activity"]["any_detected"] = True
        result = compare_benchmark_records(base, candidate)
        self.assertFalse(result["compatible"])
        self.assertIn("competing_network_activity", {i["field"] for i in result["incompatibilities"]})
        self.assertFalse(result["beneficial"])

    def test_benchmark_schema_document_and_report_shape(self):
        schema = json.loads((REPO / "docs" / "benchmark-schema.json").read_text(encoding="utf-8"))
        self.bf.install_tool("iperf3", self.bf.iperf_responses([500.0]))
        proc = self.bf.run(
            "benchmark", "--lan", "--server", "iperf.example.test", "--runs", "1", "--json"
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        for key in schema["required"]:
            self.assertIn(key, report, f"missing schema-required key {key}")
        run_schema = schema["properties"]["runs"]["items"]
        for key in run_schema["required"]:
            self.assertIn(key, report["runs"][0])
        hypothesis_schema = schema["properties"]["hypotheses"]["items"]
        for hyp in report["hypotheses"]:
            for key in hypothesis_schema["required"]:
                self.assertIn(key, hyp)

    def test_cli_validation_requires_explicit_mode_and_server(self):
        for args in (
            ("benchmark",),
            ("benchmark", "--lan"),
            ("benchmark", "--lan", "--server", "x", "--server-id", "1"),
            ("benchmark", "--wan", "--server", "x"),
            ("benchmark", "--wan", "--duration", "5"),
            ("benchmark", "--compare"),
            ("benchmark", "--compare", "--baseline", "x"),
            ("benchmark", "--lan", "--server", "x", "--warmup", "5", "--duration", "5"),
            ("benchmark", "--wan", "--runs", "11"),
        ):
            proc = self.bf.run(*args)
            self.assertNotEqual(proc.returncode, 0, args)
            self.assertFalse((self.bf.fx.root / "fake_args.log").exists(), args)

    def test_diagnose_does_not_generate_benchmark_traffic(self):
        self.bf.install_tool("iperf3", self.bf.iperf_responses([500.0]))
        self.bf.install_tool("speedtest", self.bf.speedtest_responses([_ookla_result()]))
        proc = self.bf.run("diagnose", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((self.bf.fx.root / "fake_args.log").exists())

    def test_human_report_is_plain_and_json_export_is_unchanged(self):
        self.bf.install_tool(
            "iperf3",
            self.bf.iperf_responses([900.0, 950.0, 1000.0], retransmits=[2, 0, 1]),
        )
        common = (
            "benchmark", "--lan", "--server", "iperf.example.test",
            "--runs", "3", "--duration", "5",
        )
        human = self.bf.run(*common)
        self.assertEqual(human.returncode, 0, human.stderr)
        out = human.stdout
        self.assertIn("LAN speed test (read-only)", out)
        self.assertIn("Result: Test finished", out)
        self.assertIn("Median speed: 950 Mbps", out)
        self.assertIn("WHAT TO DO", out)
        self.assertNotIn("schema_version", out)
        self.assertNotIn('"throughput"', out)
        self.assertNotIn("aggregate", out)
        self.assertNotIn("iperf.example.test", out)
        self.assertIn("--json", out)

        (self.bf.fx.root / ".fake_iperf3_state").unlink(missing_ok=True)
        exported = self.bf.run(*common, "--json")
        self.assertEqual(exported.returncode, 0, exported.stderr)
        report = json.loads(exported.stdout)
        self.assertEqual(report["schema_version"], "1.0")
        self.assertEqual(report["status"], "COMPLETE")
        self.assertEqual(report["aggregate"]["throughput"]["median_mbps"], 950.0)
        self.assertEqual(len(report["runs"]), 3)
        self.assertIn("hypotheses", report)


def shutil_rm(path: Path):
    import shutil
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    elif path.exists():
        path.unlink()


if __name__ == "__main__":
    unittest.main(verbosity=2)
