# RTL8126 Doctor — Diagnostics

`rtl8126-doctor` is a read-only diagnostic engine for Realtek RTL8126
(`10ec:8126`) adapters. CachyOS is the primary validation target, but the
tool uses standard Linux sysfs, procfs and optional command-line utilities so
other distributions can receive whatever diagnostics their environment
supports.

The diagnostic command **only reads information**. It does not change drivers,
modules, qdiscs, sysctls, NetworkManager profiles, routes, files, services, or
network traffic, and it does not run benchmarks or upload telemetry.

## Usage

If the files came from a browser upload or ZIP archive, restore the launcher's
executable permission first:

```bash
chmod +x rtl8126-doctor
```

Run from a repository checkout (no installation or root required):

```bash
./rtl8126-doctor diagnose
./rtl8126-doctor diagnose --format json
./rtl8126-doctor diagnose --json
./rtl8126-doctor diagnose --include-sensitive --format json
./rtl8126-doctor --help
```

Exit status is 0 when a diagnostic report was produced, including when
findings are present. Invalid CLI usage exits nonzero.

`diagnose` prints reports to stdout and writes no files. Other commands have
their own explicit outputs (`benchmark --history-dir` can save local history;
repair commands can save journals and snapshots as described in their docs).

### Default plain-language report

Without `--json`, `diagnose` prints a short report for ordinary users:

- a `Result:` line (`ALL CLEAR`, `NO WARNINGS`, `NEEDS ATTENTION` or
  `ACTION NEEDED`);
- a compact `YOUR ADAPTER` summary (adapter model, driver, link speed,
  automatic negotiation and any non-zero link errors);
- a `WHAT TO DO` list for warnings and critical findings; and
- a `NOTES` list for information-only findings.

Each item states what was seen and one safe next step, without raw rule IDs,
key=value dumps, evidence arrays or confidence values. Names and addresses are
omitted unless `--include-sensitive` is used. The footer always points to the
full JSON export. `--json` and `--format json` are unchanged and remain the
source for scripts, support requests and technical review.

## Architecture

```
rtl8126-doctor            executable launcher
rtl8126_doctor/
  __init__.py             version/schema/status constants
  detect.py               root fixture hook, read-only command runner,
                          CommonBridge to files/usr/local/lib/rtl8126/common.sh
  privacy.py              default redaction and stable token assignment
  collect.py              read-only collectors for all diagnostic sections
  interpret.py            evidence-based finding rules and assessment
  report.py               plain-language human renderer
  human_messages.py       plain wording for findings and repair items
  human_style.py          optional ANSI styling and line wrapping
  cli.py                  argparse CLI and orchestration
docs/doctor-schema.json   versioned JSON schema (schema_version 1.0)
tests/test_doctor.py      fixture-based diagnostic regression suite
```

The package also contains the interactive terminal UI (`terminal_ui.py`) and the
separate benchmark and repair modules. They are documented in the sections
linked at the end of this file and call the diagnostic pipeline rather than
changing its findings.

### Shared detection instead of duplicated logic

The existing installer, uninstaller and boot helper already share
`files/usr/local/lib/rtl8126/common.sh`. The doctor invokes that library through
`CommonBridge` for:

- RTL8126 PCI enumeration (`rtl8126_list_pci`, `rtl8126_pci_ids`)
- canonical interface ownership (`rtl8126_pci_interfaces`, `rtl8126_iface_pci`)
- current driver detection (`rtl8126_driver_of`)
- qdisc topology parsing and tested-state classification
  (`rtl8126_qdisc_refresh`, `rtl8126_qdisc_is_desired`,
  `rtl8126_qdisc_is_normal_boot`, `rtl8126_qdisc_is_recoverable_mq1`)

This keeps PCI identity, interface matching and qdisc validation aligned with
the installation/recovery workflow without duplicating those rules in Python.
All other probes are read-only filesystem reads or fixed-argument read-only
commands.

## Collected Data Sources

| Section | Sources | If unavailable |
| --- | --- | --- |
| System | `/etc/os-release`, `uname`, `/proc/version`, `systemctl --version`, `nmcli --version`, `dkms status`, kernel-header paths, command availability | explicit `UNAVAILABLE`/`UNKNOWN` status with reason |
| Hardware | `/sys/bus/pci/devices`, shared `common.sh` helpers, sysfs vendor/device/subsystem/revision/class and PCIe current/max speed/width | explicit status; malformed entries are skipped/reported safely |
| Driver | sysfs driver links, `modinfo`, `/sys/module`, module path/DKMS hints, `ethtool -i` firmware | explicit status and reason |
| Physical link | `/sys/class/net/*` operational/carrier/MTU/statistics, `ethtool` standard output for speed/duplex/autoneg/link partner modes | sysfs and `ethtool` field statuses |
| NetworkManager | `nmcli -t device`, active connection method fields (no secrets requested) | `devices.status = UNAVAILABLE` |
| Routing | `ip -o -4/-6 route show default`; route metrics/protocols | `default_routes.status` |
| NIC | sysfs `queues`, RPS attributes, MSI IRQ attributes; `ethtool -l/-g/-c/-a/-k/-S/-i` | per-command status, empty maps |
| Qdisc | shared `common.sh` + `tc -s -d qdisc show dev <iface>` | `UNAVAILABLE` |
| TCP | `/proc/sys/net/...` primary, `sysctl -n` fallback, module metadata | per-setting/status values |
| Kernel log | `journalctl -k -b -n 500 --no-pager`, `dmesg` fallback | `UNAVAILABLE` |

Missing optional utilities never crash the run. The utilities section records
availability, required/optional role and purpose.

## Interpretation

Every finding contains:

- `severity`: `critical`, `warning` or `info`
- `evidence`: observed values that triggered the rule
- `explanation`: why the evidence matters and what it does **not** prove
- `confidence`: `high`, `medium` or `low`
- `status`: `confirmed` (observation confirmed) or `suspected` (meaning/cause
  requires more evidence)
- `next_step`: a concrete read-only diagnostic follow-up
- optional `adapter_id`/`interface_id` attachment and `suspected_bottleneck`

Rules include driver binding/unbinding, missing hardware/interface, kernel
TX-timeout/watchdog/FIFO-empty/reset events, carrier loss, low or below-
capability negotiated speed, forced speed/autonegotiation, interface error/drop
counters, queue count inconsistencies/single-queue suspicion, unsupported qdisc
topology/parameters (`maxrate`, `nopacing`, nonstandard leaves), TCP algorithm
consistency and BBR availability, NetworkManager state/profile conflicts,
default-route selection/metric conflicts, and unknown distribution identity.

### Guardrails against over-diagnosis

- Binding to `r8169` alone produces an **info/suspected** observation, not a
  driver-fault diagnosis. Kernel-log events or measured symptoms must be
  correlated first.
- BBR availability is not treated as proof BBR should be active. BBR is an
  opt-in experiment only when measurements justify a reversible comparison.
- Queue, link and qdisc observations label likely bottlenecks as suspected,
  with confidence and next steps.
- No universal health percentage or arbitrary performance score exists.
- Diagnostics explicitly report throughput, latency, packet loss, latency/jitter,
  stability and CPU/interrupt bottleneck measurements as `NOT_PERFORMED`
  (except kernel-log stability observations, which are marked `PARTIAL` with an
  explicit explanation).

## Privacy

Default output is redacted. The plain-language human report simply omits
sensitive identifiers unless `--include-sensitive` is used; the JSON report
replaces them with tokens:

- PCI BDFs and interface names become stable tokens (`<redacted-pci-1>`,
  `<redacted-iface-1>`), while the adapter ID/interface ID links remain stable
  (`adapter-1`, `interface-1`).
- MAC addresses, IPv4/IPv6 addresses, hostnames, usernames, home paths,
  connection/SSID names, and URLs/emails in free text are replaced.
- Credentials and secrets are never collected: the doctor never runs commands
  that retrieve Wi-Fi/NetworkManager secrets, does not read credential files,
  and keeps `credentials_collected: false`.
- `--include-sensitive` is an explicit local opt-in for unredacted identifiers
  (useful when sharing a private local trace); credentials remain uncollected.

## Machine-readable output

`--json` / `--format json` prints the complete technical export described in
this section; it is what the human report is deliberately kept free of.

JSON uses `schema_version: "1.0"`. Unavailable observations are explicit:
section/command objects carry `status` (`AVAILABLE`, `PARTIAL`, `UNAVAILABLE`,
`UNKNOWN`, `NOT_APPLICABLE`, `NOT_PERFORMED`) and `reason`, and scalar fields
that cannot be read use `"UNAVAILABLE"` or `"UNKNOWN"` as documented by their
section. The formal top-level contract is in
[`doctor-schema.json`](doctor-schema.json).

Example excerpt:

```json
{
  "schema_version": "1.0",
  "tool": {"name": "rtl8126-doctor", "version": "0.2.0", "mode": "diagnose"},
  "privacy": {"redacted": true, "include_sensitive": false, "credentials_collected": false},
  "measurements": {
    "throughput": {"status": "NOT_PERFORMED", "reason": "Diagnostic mode does not generate network traffic or run benchmarks."}
  },
  "adapters": [
    {
      "id": "adapter-1",
      "pci": {"bdf": "<redacted-pci-1>", "vendor_id": "0x10ec", "device_id": "0x8126", "subsystem_id": "0x10ec:0x8126", "revision": "0x01"},
      "hardware": {"device_name": "RTL8126", "variant": "RTL8126A"},
      "driver": {"current_driver": "r8169"}
    }
  ],
  "findings": [
    {
      "rule_id": "driver.bound_to_r8169",
      "severity": "info",
      "status": "suspected",
      "confidence": "low",
      "evidence": ["adapter-1: current bound driver is r8169"],
      "explanation": "r8169 is the normal in-tree driver and is not evidence of a fault by itself...",
      "next_step": "Correlate with kernel-log events and a controlled baseline..."
    }
  ]
}
```

## Limitations and Related Commands

Diagnostics do not:

- apply any change or automatically repair anything;
- benchmark throughput, latency, jitter or packet loss;
- measure CPU/interrupt saturation;
- claim hardware validation on the generic scripts (the historical hardware
  case study applies to the earlier fixed-identifier implementation);
- guarantee the same `ethtool`/`nmcli`/`tc` output format across every
  distribution/tool version; unavailable or unparsed data is reported with an
  explicit status.

Related commands are separate and never run implicitly:

- [`BENCHMARK.md`](BENCHMARK.md) documents the explicitly invoked benchmark
  command for LAN and WAN speed tests.
- [`REPAIR.md`](REPAIR.md) documents controlled, reversible repair experiments.
  Repairs are fixture-validated only here and require explicit invocation,
  approval for high-risk changes and a benchmark baseline for most candidates.

Running `diagnose` never starts a benchmark, generates traffic or changes
configuration.
