# RTL8126 Doctor — Benchmarks

The benchmark command adds explicit, controlled LAN and WAN speed tests on top
of the read-only diagnostic report. **Diagnose never generates traffic.**
Benchmarking starts only after an explicit `rtl8126-doctor benchmark ...`
invocation; no configuration, driver, module, qdisc, sysctl, route,
NetworkManager profile, service or repair is changed. The only file written by
this command is an optional local history record when `--history-dir` is
explicitly supplied.

## Commands

If the files came from a browser upload or ZIP archive, restore the launcher's
executable permission first:

```bash
chmod +x rtl8126-doctor
```

```bash
# LAN: iperf3 client to an explicitly supplied server
./rtl8126-doctor benchmark --lan --server 192.0.2.10 --runs 3 --duration 5 --warmup 1
./rtl8126-doctor benchmark --lan --server lab-iperf.example.test --reverse \
  --streams 4 --duration 10 --warmup 2 --port 5202 --json

# Optional local address binding and UDP diagnostic mode
./rtl8126-doctor benchmark --lan --server 192.0.2.10 --bind-address 192.0.2.50
./rtl8126-doctor benchmark --lan --server 192.0.2.10 --udp --udp-bandwidth 100M

# WAN: native Ookla Speedtest CLI (already installed; never auto-installed)
./rtl8126-doctor benchmark --wan
./rtl8126-doctor benchmark --wan --server-id 12345 --runs 3 --json

# Opt-in local history and comparison (no network traffic)
./rtl8126-doctor benchmark --lan --server 192.0.2.10 --runs 3 --history-dir ~/rtl8126-history
./rtl8126-doctor benchmark --compare --history-dir ~/rtl8126-history
./rtl8126-doctor benchmark --compare --baseline old.json --candidate new.json --json
```

`--compare --history-dir` needs at least two saved records in that directory,
so comparing a fresh directory exits with a usage error.

The CLI validates incompatible options before any tool is launched. `--lan`
requires `--server`; the default gateway is never assumed to be an iperf3
server. `--wan` requires the native Ookla CLI output `Speedtest by Ookla`; a
Python `speedtest-cli` executable is rejected as unavailable. `--compare`
never runs a benchmark.

Human-readable output is the default; `--json` / `--format json` produces a
versioned report (`schema_version: "1.0"`, schema in
[`benchmark-schema.json`](benchmark-schema.json)). Default output is redacted;
`--include-sensitive` is the explicit local opt-in for endpoint/server/interface
identifiers. Credentials are never collected.

### Default plain-language report

Without `--json`, the benchmark prints a short report: the result, the main
speed values, a compact test line and a `WHAT TO DO` list for warnings (with
information-only items under `NOTES`). For comparisons it shows the verdict and
a before/after speed line per metric, plus plain reasons when the two tests
cannot be compared. Detailed per-run data, telemetry snapshots, limitations,
fingerprints and rule IDs are available only in the JSON export. Names and
addresses are omitted from the human report unless `--include-sensitive` is
used.

## LAN (iperf3)

- Executable is detected from `PATH`; version is recorded. Missing tool =>
  `status: UNAVAILABLE`, exit 3, no traffic and no listener.
- Client role only. The tool never starts a listener/server (`-s`) and never
  installs anything.
- Direction: default client-to-server upload/send; `--reverse` selects
  server-to-client download/receive (`-R`).
- Single-stream default (`--streams 1`); `--streams N` configures parallel
  streams; results record `stream_mode` `single`/`multi`.
- `--duration` measured seconds per run (default 5), `--warmup` omitted warm-up
  per run (`-O`, default 1, must be less than duration), `--runs` measured runs
  (default 3, max 100).
- `--port` default 5201; `--bind-address` maps to iperf3 `-B` where supported.
- TCP is the default throughput protocol; `--udp` is explicitly an optional
  diagnostic mode (`-u`, `-b` target bandwidth default 100M), not the default
  throughput test.
- iperf3 JSON output is preserved as parsed `raw_result` (sensitive strings
  redacted by default) and parsed into `throughput_mbps`, sent/received rates,
  optional `retransmits`, and UDP jitter/loss fields.

## WAN (native Ookla Speedtest CLI)

- Only an already-installed native CLI whose `--version` identifies
  `Speedtest by Ookla` is accepted; the tool is never downloaded or installed.
- `--server-id ID` requests an explicit server (`--server-id=ID`); otherwise
  automatic selection is recorded as `automatic`.
- `--runs` defaults to 1 (explicit repeated runs up to 10). Each run consumes
  significant WAN bandwidth; before starting, stderr prints the expected
  provider-controlled duration and bandwidth impact.
- Download and upload are parsed from Ookla JSON `download.bandwidth` and
  `upload.bandwidth`. A missing/zero bandwidth field is reported as
  **INCOMPLETE** with a null throughput, never as zero-speed success.
- `latency_ms`, `jitter_ms` and `packet_loss_percent` are explicitly marked
  `provider_reported`; locally measured latency/jitter/loss is
  `NOT_MEASURED` (no ICMP/ping is generated or assumed permitted).
- Selected server metadata is recorded; default reports use redaction tokens
  and a compatibility fingerprint.

## Telemetry Snapshot and Deltas

For every measured run, a read-only snapshot is taken immediately before and
after the benchmark command, and the report stores `telemetry_before`,
`telemetry_after`, and computed `telemetry_delta`:

- Interface sysfs statistics: RX/TX bytes, packets, errors, drops, CRC/FIFO/
  missed/overrun/frame/collision/abort/carrier/nohandler counters; bytes/sec
  derived from the delta and run duration.
- Link state: carrier before/after, carrier-changed flag, speed, carrier-change
  counter delta.
- Driver statistics: `ethtool -S` numeric key deltas.
- CPU: aggregate and per-core busy percent from `/proc/stat` deltas.
- SoftIRQs: `/proc/softirqs` vector deltas (NET_RX/NET_TX emphasized).
- Interrupts: matching `/proc/interrupts` rows for the target interface/BDF.
- TCP: `/proc/net/snmp` RetransSegs/OutSegs/InSegs deltas and retransmission
  ratio; `/proc/sys/.../tcp_congestion_control` current state. These SNMP
  counters are system-wide, not interface-isolated.
- Interface resets: kernel-log reset matches from `journalctl`/`dmesg` delta
  where available.
- Competing activity: deltas of other network interfaces' byte counters; any
  interface exceeding 1 MiB RX or TX during a run sets
  `competing_activity.detected = true` and adds a measurement-interference
  hypothesis.

Missing counters/tools are explicitly `UNAVAILABLE`/`PARTIAL` with reasons; no
missing measurement is reported as zero. Lifetime counters are never presented
as benchmark results—only deltas are interpreted.

## Methodology and Statistics

- Runs execute sequentially (never parallel), with consistent endpoint,
  direction, stream count, duration, warm-up and protocol.
- Each run records start/end UTC timestamps, command duration, status
  (`COMPLETE`, `INCOMPLETE`, `FAILED`, `CANCELLED`, `TIMED_OUT`), error, parsed
  measurement, raw parsed result and telemetry.
- Per-metric aggregates report `sample_count`, `median_mbps`, `min_mbps`,
  `max_mbps`, `range_mbps`, `relative_range_percent`, `mean_mbps` and sample
  standard deviation. Single-stream and multi-stream results are stored
  separately and never conflated.
- WAN reports download, upload and provider-reported latency/jitter/loss
  separately. Upload/download incomplete runs are counted and excluded from
  that metric's statistics, not converted to zero.
- No universal health score or arbitrary percentage target is calculated.

## Comparison

```bash
rtl8126-doctor benchmark --compare --baseline baseline.json --candidate candidate.json
rtl8126-doctor benchmark --compare --history-dir DIR
```

Compatible comparison requires matching:

- mode, transport/tool, protocol
- interface fingerprint and PCI hardware key (vendor/device/subsystem/revision)
- endpoint fingerprint (LAN endpoint/port/protocol; WAN requested server
  selection and selected Ookla server fingerprints)
- direction, stream count, duration and warm-up
- driver and kernel release
- qdisc classification/fingerprint, TCP congestion control, offloads
  fingerprint, and link speed/autonegotiation/duplex
- overall `COMPLETE` status on both sides
- no competing network activity detected on either side

Any mismatch is listed in `incompatibilities`; the result is
`overall_verdict: INCOMPATIBLE`, `beneficial: false`, and no metric comparison
is declared beneficial. Incomplete/failed reports are not compared as valid
results. A different endpoint, streams, duration, driver, kernel or server is
explicitly flagged rather than treated as equivalent.

For compatible records, each metric reports baseline/candidate medians, delta
and percent change, and `variation_threshold_mbps = max(baseline range,
candidate range)`. At least two measured samples are required on both sides.
An improvement/regression is declared only when the absolute median delta
exceeds that run-to-run variation threshold; otherwise the verdict is
`WITHIN_RUN_TO_RUN_VARIATION`. This prevents a single unusually good run from
being declared beneficial.

History storage is strictly opt-in via `--history-dir`: JSON records are
written with mode 0600 in a mode 0700 directory; no history is written without
the flag.

The repair workflow uses a separate controlled-experiment comparison helper
(`compare_controlled_experiment`) that permits only one explicitly declared
experimental variable (`tcp_congestion_control`, `qdisc`,
`link_autonegotiation`, `driver`, `kernel` or `offloads`) to differ and
verifies the observed `from`/`to` values; every other compatibility field and
the normal comparison safeguards remain enforced. See [`REPAIR.md`](REPAIR.md).

## Adaptive Hypotheses (Not Automatic Changes)

The benchmark report includes diagnostic finding context and `hypotheses` with
evidence, explanation, confidence, `status: suspected`, and a next diagnostic
step. Examples:

- Diagnostic link/carrier/autonegotiation/speed findings → investigate/confirm
  the physical link before interpreting throughput.
- Interface errors/drops during runs → inspect counters/switch/link stability.
- Elevated system-wide TCP retransmissions → focused LAN test to separate
  local transport from WAN/external path.
- High CPU or per-core utilization (>=85% median or >=95% per-core) → inspect
  CPU/softirq/interrupt placement before network tuning.
- Competing interface activity → repeat with a quiet system.
- Single-stream throughput below half link speed → multi-stream comparison
  hypothesis (stream/window/congestion limitation), not a conclusion.
- WAN below link capacity or below a prior compatible-interface LAN result →
  investigate provider/external path rather than declaring NIC defect.

No hypothesis applies any repair or configuration change.

## Cancellation and Safety

- Each benchmark subprocess runs in its own process group. `SIGINT`/Ctrl-C
  sends `SIGTERM` to the group, then `SIGKILL` after a grace period; the
  cancelled run and report status are `CANCELLED` (CLI exit 130). An internal
  timeout is reported as `TIMED_OUT`, treated as a failed/incomplete run, and
  exits 2. No iperf3 client process is left running, and the tool never starts
  a listener.
- `rtl8126-doctor diagnose` is unchanged read-only: it never calls the
  benchmark engine, launches iperf3/speedtest, or generates traffic.
- No driver/module/sysctl/qdisc/NetworkManager/route/link changes, no server
  installation, no background execution and no telemetry uploads.

## Exit Codes

- `0`: COMPLETE benchmark or COMPARISON report generated
- `2`: usage/configuration error, INCOMPLETE/FAILED/TIMED_OUT benchmark, or
  malformed/missing comparison input. A valid comparison that finds the two
  reports incompatible still prints a report and exits 0.
- `3`: benchmark tool unavailable (`UNAVAILABLE`)
- `130`: benchmark cancelled by user

## Limitations

- LAN results depend on the iperf3 server, network path, endpoints and CPU;
  WAN results are provider-reported and depend on service plan/remote server.
- WAN latency/jitter/loss are provider-reported, not independently measured.
- Historical statistics use the field suffix `*_mbps` for every metric. For
  provider-reported latency, jitter and packet-loss blocks the values are in
  milliseconds, milliseconds and percent respectively.
- TCP SNMP retransmission counters are system-wide around the run, not
  per-interface or per-socket.
- CPU/IRQ/softirq deltas are observational; no CPU contention or IRQ affinity
  benchmark is performed.
- Optional tools (`ethtool`, `journalctl`, `dmesg`) may be unavailable; fields
  are then explicitly `UNAVAILABLE`.
- CachyOS/Linux is primary; non-CachyOS tool output may differ and unparsed
  data is reported as unavailable/partial rather than guessed.
- The benchmark command does not repair, tune or automatically change
  anything. Controlled repair experiments are documented separately in
  [`REPAIR.md`](REPAIR.md) and require explicit invocation and approval gates.
