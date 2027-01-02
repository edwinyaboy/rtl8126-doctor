# RTL8126 Doctor — Controlled Repair Experiments

The repair command adds an explicitly invoked, reversible experiment engine on
top of the diagnostic report and benchmark tool. It plans from a fixed list of
candidates, snapshots the original runtime state, applies **one** change, and
validates it against exact configuration/safety checks or an optional
controlled benchmark comparison. It keeps only a validated configuration or a
clear stable measured improvement and rolls back regressions, inconsistencies,
failed checks and inconclusive results. The known-good runtime qdisc repair
does not require a benchmark baseline.

**The repair workflow is fixture-validated in this repository. No live repair
experiment was executed on RTL8126 hardware, and no live driver, sysctl, link,
module or NetworkManager experiment was performed during development.** An
isolated user/network-namespace check of qdisc handle behavior is noted below;
physical hardware validation is still required before relying on runtime repair
automation. No package is installed, no module is
loaded/unloaded by the doctor, and no benchmark listener is started.

## Commands

If the files came from a browser upload or ZIP archive, restore the launcher's
executable permission first:

```bash
chmod +x rtl8126-doctor
```

```bash
# Read-only plan (no configuration changes, no traffic)
./rtl8126-doctor repair plan
./rtl8126-doctor repair plan --baseline baseline.json --json

# Known-good runtime qdisc repair without a benchmark baseline
sudo ./rtl8126-doctor repair experiment \
  --candidate qdisc_mq_fq_pacing --json

# One explicitly named benchmark-backed experiment
sudo ./rtl8126-doctor repair experiment \
  --candidate tcp_congestion_bbr \
  --baseline baseline.json \
  --benchmark-server iperf.example.test --json

# Guided sequence: selected candidates only, one at a time, stop at the budget
sudo ./rtl8126-doctor repair --guided \
  --baseline baseline.json --benchmark-server iperf.example.test \
  --max-experiments 2 --json

# HIGH-risk candidates require individual approval (repeat the flag per ID)
sudo ./rtl8126-doctor repair experiment \
  --candidate link_autonegotiation_on --baseline baseline.json \
  --benchmark-server iperf.example.test \
  --approve-high link_autonegotiation_on --json

# Status is strictly read-only; explicit recover handles interrupted experiments
./rtl8126-doctor repair status --json
sudo ./rtl8126-doctor repair recover --json
sudo ./rtl8126-doctor repair rollback --experiment exp-... --json
sudo ./rtl8126-doctor repair rollback --json

# Optional opt-in best-known record (KEPT experiments only)
sudo ./rtl8126-doctor repair experiment --candidate tcp_congestion_bbr \
  --baseline baseline.json --benchmark-server iperf.example.test \
  --save-best --json
sudo ./rtl8126-doctor repair restore-best --json

# Explicit, separately approved persistence (TCP runtime candidate only)
sudo ./rtl8126-doctor repair persist --experiment exp-... --approve-persist --json
```

`plan` and `status` are strictly read-only and never modify journals,
snapshots, runtime state or configuration. `recover` is the explicit mutating
operation for interrupted experiments; it reports `pending_before` before
applying recovery and returns `RECOVERED`. Execution requires root for live
runtime changes; fixture tests use `RTL8126_DOCTOR_ROOT`.

Without `--json`, repair commands print a short plain-language report: the
result, what can be tried now, why other repairs are not available yet, and a
compact history of what was applied or rolled back. Each repair shows at most
one plain reason in the human report; the complete reasons, eligibility data,
experiment IDs, rollback verification fields and environment checks remain in
the `--json` export. Use the JSON output for scripts and detailed review.

For the known-good qdisc configuration repair, `--baseline` is optional: the
repair captures the exact runtime configuration, applies the canonical target,
validates configuration and device/interface/link/route/NetworkManager/kernel-
log safety, and reports `VALIDATED` / `VALIDATED_CONFIGURATION` without
claiming a measured performance improvement. Other candidates still require a
valid benchmark baseline for controlled performance comparison. Candidate
benchmarks use the same iperf3/Ookla tool and traffic rules;
`--benchmark-server` / `--benchmark-server-id` must match the baseline endpoint
fingerprint. Missing baseline tools/endpoints, invalid supplied baselines or
drift refuse before any change.

## Simple interactive menu

For ordinary use, start the arcade-style terminal and let the diagnostic scan
finish:

```bash
./rtl8126-doctor interactive
```

The pause menu after the scan keeps the repair choices deliberately simple:

```text
[1] Attempt Suggested Fix(es)
[2] Revert All Changes
[3] View Diagnostic Findings
[4] Exit
```

Use the arrow keys and Enter, or press the matching number key. **Attempt
Suggested Fix(es)** runs the same read-only plan first, shows a plain-language
approval dialog, and executes only the suggested fix you explicitly approve.
**Revert All Changes** restores every repair that this tool applied, newest
first, using the existing audited rollback path. It also recovers an
interrupted repair through the existing recovery path before continuing. If a
rollback is blocked, the menu reports the error and makes no further automatic
changes. The detailed
`repair plan`, `repair experiment`, `repair rollback`, `repair recover` and
`repair status` commands above remain available for advanced control and
scripting.

## Candidate registry

Candidates are typed records in `rtl8126_doctor/repair_registry.py`. User/model
text is never interpolated into shell commands; operations are fixed typed
allowlists with argument lists.

| Candidate ID | Risk | Experimental variable | Apply / rollback operations | Scope |
| --- | --- | --- | --- | --- |
| `tcp_congestion_bbr` | MODERATE | `tcp_congestion_control` | runtime write `bbr` / exact original value | Requires BBR available, diagnostic evidence and a baseline; runtime only unless separately persisted with approval |
| `qdisc_mq_fq_pacing` | MODERATE | `qdisc` | `tc qdisc del/add` on parent `1:1` / exact original hierarchy/parameters (`fq_codel` or supported exact `fq`) | Benchmark baseline is optional. Accepts exact recoverable `mq 1:` + one `fq_codel 8001:` parent `1:1` leaf with tested params for transition to the canonical `fq 8001:` target, or recognizes the exact validated `fq 8001:` reference state as `ALREADY_AT_TARGET` without tc writes; custom/maxrate/incorrect handles and normal-boot `mq 0:` are excluded. Runtime repair is never persisted. |
| `link_autonegotiation_on` | HIGH | `link_autonegotiation` | `ethtool -s IFACE autoneg on` / forced original speed+duplex+autoneg | Requires finding `link.autonegotiation_disabled`, exact numeric speed/duplex, individual approval, and remote/recovery-path gate |
| `driver_r8126_binding` | HIGH | `driver` | existing `rtl8126-bind` helper (per-PCI device) / existing `rtl8126_restore_r8169` | Requires r8169 binding **plus** concrete timeout/FIFO/error/retransmission evidence, exact RTL8126 PCI identity, shared installer-equivalent r8126/r8169 build/version/DKMS/vermagic/loadability preflight, existing helper/common, empty `driver_override`, individual approval, and remote/recovery-path gate; rollback is BDF-authoritative and interface-independent |
| `critical_boot_driver_blacklist` | CRITICAL | none | never executed | Always refused and excluded from guided selection; bootloader/blacklist changes can destroy recovery access |

Risk gates:

- **LOW/MODERATE** candidates may run in a guided sequence when eligible.
- **HIGH** candidates always require explicit per-candidate
  `--approve-high CANDIDATE_ID`; an unapproved HIGH candidate stops a guided
  session at `AWAITING_HIGH_RISK_APPROVAL` without changing runtime state.
  Connectivity-interrupting candidates are refused in a detected remote session
  unless another RTL8126/network interface has carrier as an independent
  recovery path.
- **CRITICAL** operations are always refused (exit 6), even with approval.

### Why normal-boot `mq 0:` qdisc is excluded

The qdisc experiment accepts the exact recoverable `mq 1:` + fixed
`fq_codel 8001: parent 1:1` state for the transition, and recognizes the
previously hardware-validated reference `mq 1:` + `fq 8001: parent 1:1`
pacing state as `ALREADY_AT_TARGET` with no `tc` writes. An `mq 0:` root handle
is auto-assigned by the kernel; `tc` cannot guarantee restoring that exact `0:`
handle after a delete/re-add (verified in an isolated user/network namespace
during design work). Refusing that topology is safer than silently leaving a
changed qdisc. Unsupported/malformed topologies, custom `fq`
parameters, `maxrate` and missing `tc` remain refused.

### Known-good qdisc runtime repair (benchmark optional)

This is the practical runtime-only repair workflow for an eligible system with
the exact supported starting topology:

```bash
./rtl8126-doctor repair plan --json
sudo ./rtl8126-doctor repair experiment --candidate qdisc_mq_fq_pacing --json
./rtl8126-doctor repair status --json
sudo ./rtl8126-doctor repair rollback --experiment exp-... --json   # omit --experiment for most recent successful applied repair
```

**Supported starting configuration:** exact recoverable `mq 1:` root with one
`fq_codel 8001:` leaf on parent `1:1` and the complete tested/default parameter
set defined by the shared validators in `common.sh`/the existing registry
(`limit 10240p`, `flows 1024`, etc.), plus a canonically owned RTL8126
interface, readable driver binding, operational carrier/link evidence and
available `tc`/root permissions. The canonical target is the already-defined
`mq 1:` + `fq 8001:` parent `1:1` pacing layout with the complete tested FQ
parameter set (no `maxrate`, pacing enabled). No parameters are invented from
abbreviated reports; the source of truth is the repository implementation.

**Already at target:** the exact reference `mq 1:` + `fq 8001:` pacing
configuration (including the live reference machine) is classified
`ALREADY_AT_TARGET`; no experiment is applied and no `tc` write occurs.

**Refused:** normal-boot `mq 0:`, custom `fq`/`fq_codel` parameters, `maxrate`,
incorrect handles/parents, multiple/unexpected leaves, missing/ambiguous device
or interface identity, missing link/driver safety evidence, missing `tc`,
insufficient permissions, missing recovery snapshot capability and any topology
whose exact restoration cannot be guaranteed.

**Before applying:** the engine captures the complete original parsed qdisc
state (root kind/handle, leaf count/kind/handle/parent and full leaf
parameters), device/interface identity, driver, link/carrier/speed/duplex/
autoneg, MTU/operstate, route/NetworkManager snapshot and available kernel-log
event counters. It writes a root-only journal plus `original_state.json`
(including all recovery data and a SHA-256 snapshot digest), verifies the
snapshot/backup integrity, and refuses before any mutation if verification
fails. `--baseline` is optional for this candidate; if omitted, no benchmark
runs.

**Apply and post-change validation:** apply only changes the qdisc leaf under
the recorded `mq 1:` hierarchy through the durably journaled transaction. Before
each individual mutation (`tc qdisc del` and `tc qdisc add`) the engine verifies
the expected current state, durably records the intended operation and permitted
resulting intermediate state, mutates, observes again, and durably records the
result. After apply, validation checks the complete exact target hierarchy and
parameters (including pacing and no `maxrate`), interface presence/operational
carrier and link state unchanged, RTL8126 driver binding unchanged,
route/NetworkManager state unchanged, no new relevant kernel/driver events
during the observation window, and that the recovery snapshot/journal remain
valid. Required safety evidence that is unavailable fails closed. Configuration
validation is not a performance claim.

**In-process rollback and interruption limits:** apply/partial-apply failures,
target mismatches, missing/failed safety checks, interface/driver degradation,
snapshot verification failure and handled in-process signals (`SIGINT`,
`SIGTERM`, `SIGHUP`, `KeyboardInterrupt`) trigger a journaled rollback attempt
that restores the exact captured original qdisc hierarchy/parameters (not a
generic `fq_codel`/default guess). Rollback is its own durable, resumable,
idempotent transaction with `ROLLING_BACK` intent and per-step intent/result
records. It verifies the recorded root hierarchy, accepts only exact original,
exact target, or the explicitly recorded `mq 1:` root-only intermediate state,
and never deletes an absent leaf blindly. Restoration is read back and verified;
if restoration cannot be verified the journal reports `ROLLBACK_FAILED` or
`ROLLBACK_BLOCKED_DRIFT`, preserves the snapshot and does not report success.
A process killed with `SIGKILL`, a process crash, power loss or a reboot cannot
auto-rollback. The durable journal remains active or `ROLLING_BACK` for explicit
`repair recover`; after a different boot ID, qdisc journals are conservatively
marked `REBOOT_STALE` and old runtime qdisc state is never replayed automatically.

**Manual reversal and recovery:** `repair rollback --experiment ID` (or without
ID for the most recent successful applied repair, never a newer
planned/failed/aborted/unrelated transaction) remains available in a fresh
process and restores and verifies the exact captured original state. Recovery
for qdisc/driver is PCI-BDF-authoritative: if the original interface name
changed, a single canonical interface owned by the exact same RTL8126 device is
resolved; missing, multiple/ambiguous or foreign devices refuse recovery. The
recorded original `mq 1:` root is verified rather than assumed, and rollback
does not recreate a missing root; changed or foreign root topology blocks with
`ROLLBACK_BLOCKED_DRIFT`. Qdisc restoration is reported separately from
environment verification: `qdisc_restored` says only that the qdisc hierarchy
was restored, while `environment_attention` and
`environment_verification` report interface/device/driver/link/route/
NetworkManager/kernel-log issues that still need attention. `repair status` is
read-only and reports current live qdisc configuration, `last_applied_repair`,
`newest_transaction`, available rollback snapshot, whether rollback has been
verified, pending recovery (including `VALIDATING` and `ROLLING_BACK`), corrupt
journal reports and whether recovery is required. Runtime qdisc repair never
writes systemd, boot, module, NetworkManager or sysctl persistence; persistence
remains a separate, explicitly implemented and approved workflow.

**Result naming:** configuration-only success is `VALIDATED` with
`VALIDATED_CONFIGURATION`; actual benchmark comparison keeps existing `KEPT`
(`PERFORMANCE_IMPROVEMENT`) or rolls back on regression/inconclusive results.
Optional benchmark unavailability does not block eligibility. A supplied
benchmark baseline still requires compatible repeated measurements and stable
telemetry before any `KEPT`/performance claim.

### Qdisc reference state and exact fq handling

The reference state is identified using the shared exact validators
(`rtl8126_qdisc_is_desired` / `rtl8126_fq_params_valid`). Planning marks the
qdisc candidate `classification: "ALREADY_AT_TARGET"`, `eligible: false`,
`already_at_target: true`; executing the candidate refuses without `tc` writes.
It is never rewritten or substituted with `fq_codel`. Custom `fq` parameters
(including `maxrate`), incorrect handles/parents and unexpected hierarchies
remain refused, while the exact `fq_codel 8001:` transition is preserved.

Snapshots record the exact parsed root/leaf type, handles, parent and
parameters. If an exact supported `fq` snapshot must be restored, the restore
operation reconstructs `fq` with the recorded parameters rather than
substituting `fq_codel`. `restore-best` recognizes an already desired exact
`fq` state without issuing `tc` writes.

## Driver recovery and preflight

Driver recovery uses the recorded PCI BDF as the authoritative identifier and
validates strict BDF syntax, sysfs path containment, exact `0x10ec:0x8126`
vendor/device identity and canonical shared discovery before any helper write.
It does not require the original interface to exist or keep its name. If the
interface disappeared or was renamed after driver rollback, the driver is still
restored by BDF and a separate `interface_attention` record reports the missing
or observed interface for manual udev/NetworkManager verification; the engine
never guesses an interface or targets unrelated hardware. Unexpected current
drivers and wrong PCI identity refuse recovery while preserving snapshots.

Driver preflight reuses shared validation in `common.sh`
(`rtl8126_validate_r8126_build`, `rtl8126_module_vermagic_matches`,
`rtl8126_module_loadable_or_registered`), with the build checks also used by
`install.sh`: `r8126` version `10.018.00`, DKMS build log for the running
kernel, no failed-build markers, `-DCONFIG_R8126_VLAN`, no `-DENABLE_EEE`,
module vermagic matching the running kernel, r8126/r8169 loadability or PCI
driver registration, and DKMS origin from the diagnostic report. After apply,
the availability of the `r8169` recovery module is re-verified before an
experiment can be KEPT.

## Transactional state and recovery

State is kept separately from the installer/uninstaller state:

- `/var/lib/rtl8126-doctor/experiments/exp-*.json` — root-only (0600) atomic
  experiment journal. Directories are mode 0700.
- `/var/backups/rtl8126-doctor/experiments/<experiment-id>/` — retained backup
  directory containing `original_state.json`, `baseline.json`,
  `applied_state.json`, `candidate.json`, copied persistent-file snapshots
  under `files/`, and persistence pre-write snapshots under `persist/`.
- `/var/lib/rtl8126-doctor/best-known.json` — optional opt-in best-known
  record; only written with `--save-best` on a KEPT experiment.

The installer/uninstaller manifest and backups remain under
`/var/lib/rtl8126-fix` and `/var/backups/rtl8126-fix`; the repair workflow does
not edit them.

Each experiment records target hardware/interface/kernel/driver fingerprints,
the exact original value (including qdisc handles/parameters or forced
link/override state), the declared single change with `from`/`to`, approval
booleans, baseline validation, remote/recovery-path context, events and
evaluation. Journal/status writes are atomic (same-directory temp + rename).

Lifecycle/transaction phases include `PLANNED`, `APPLYING`, `APPLIED`,
`VALIDATING`, `VALIDATED`, `ROLLING_BACK`, `ROLLED_BACK`, `ROLLBACK_FAILED`,
`ROLLBACK_BLOCKED_DRIFT`, `REBOOT_STALE`, `BENCHMARKING`, `EVALUATING`, `KEPT`,
`FAILED` and `ABORTED`. `repair status` is strictly read-only and reports
`pending_recovery`, `journal_errors`, `last_applied_repair`,
`newest_transaction` and `recovery_required`. Journal phases, required fields,
types, snapshot digest and transaction references are validated on load;
corrupt/truncated or malformed journal files are preserved, reported as invalid,
and never silently skipped. Explicit `repair recover` lists `pending_before`
(active `APPLYING`/`APPLIED`/`VALIDATING`/`ROLLING_BACK`/`BENCHMARKING`/
`EVALUATING` entries, `PLANNED` entries, stale-boot entries, invalid journals
and manual-required failed entries) before rolling back active experiments from
recorded snapshots; `PLANNED` entries are marked `ABORTED`. Explicitly invoked
mutating operations (`experiment`/`--guided`) take an exclusive process-safe
lock and retain safe pre-run recovery of interrupted active experiments.
Driver/qdisc recovery uses the BDF context described above, so it remains
reachable without the original interface name. Default `repair rollback`
refuses when corrupt journals exist and otherwise selects the most recent
successful applied repair (`VALIDATED`/`KEPT`), not simply the newest journal.

Rollback safety:

- Rollback is idempotent and resumable at every mutation boundary: if the
  runtime already matches the original snapshot it records `ROLLED_BACK`
  without writing; a crash after the rollback delete is resumed from the
  verified root-only intermediate state without deleting an absent leaf.
- Rollback refuses to overwrite later user/drift changes
  (`ROLLBACK_BLOCKED_DRIFT`), retaining the snapshot and manual-recovery text.
  With no `applied_state` recorded, only an exact recognized original, target,
  or recorded root-only intermediate state is recoverable; unrelated state is
  never overwritten unconditionally (including TCP/link/driver states).
- A failed rollback (`ROLLBACK_FAILED`) retains all snapshot files and prints
  manual-recovery instructions; it records the failed current state so an
  explicit later `rollback --experiment` retry can succeed after the blocking
  condition is fixed, while still detecting unrelated user changes.
- Successful rollback still keeps the backup snapshot for audit/recovery.
- If a later journal/state write fails after a mutation, the engine either
  restores and records the outcome or reports unresolved `ROLLBACK_FAILED`
  with the snapshot retained for explicit retry; it never deletes recovery
  material or claims success without a durable journal record.

Snapshot integrity and restoration:

- State/backup directory creation, snapshot writes, journal writes and phase
  transitions are ordered with file-content and directory `fsync`. Required
  directory/fsync failures are not swallowed: failures before the first
  mutation abort the transaction, while later failures retain recovery
  material and report unresolved status.
- Journals record the boot identifier and validate required fields, types,
  phases, experiment/journal identity, candidate reference and snapshot
  SHA-256. Corrupt/truncated/malformed journals are preserved and reported,
  block default rollback selection, and make recovery report needs-attention.
- Backup copies store SHA-256 plus mode/UID/GID. Restore pre-validates every
  referenced backup and SHA-256 before modifying any target; a corrupted or
  missing backup fails closed without partial overwrite.
- Restore applies recorded mode and attempts UID/GID restoration where
  permitted; drift checks include content, existence, mode and ownership.
- Persistence checks user modification and pre-write snapshots; all restoration
  error lists are checked and partial persistence rollback is reported while
  snapshots are retained. Backup directories are never deleted automatically.
- Exclusive `flock` locking serializes rtl8126-doctor apply/rollback/recovery/
  persist/restore operations across processes. External tools (for example a
  NetworkManager dispatcher or manual `tc`) do not take this lock, so every
  qdisc mutation re-reads and compares live state immediately before acting and
  refuses detected external drift.

## Controlled experiment comparison and acceptance rule

Normal benchmark comparison remains strict: **all** environment and condition
fields must match. Repair experiments use a separate controlled comparison
that permits **only** the one declared experimental variable to differ:

- `tcp_congestion_control` (observed `cubic` → `bbr`)
- `qdisc` (classification/fingerprint `recoverable_mq1_fq_codel` →
  `desired_fq_pacing`)
- `link_autonegotiation` (`off` → `on`, with link speed/duplex changes)
- `driver` (`r8169` → `r8126`)
- `kernel` / `offloads` are supported by the comparison helper for future
  candidates, but no supported repair changes kernel or offloads.

The declared `from`/`to` values must match the observed baseline/candidate
compatibility fields. Any other compatibility difference (interface/hardware,
endpoint/server, direction, streams, duration, warm-up, protocol, kernel,
driver, qdisc, TCP, offloads, link when undeclared, competing activity, status
or DNS/route fingerprints) produces `compatible: false` and forces rollback.
This enforces one-change-at-a-time and rejects unrelated drift.

Before execution, the baseline must be `COMPLETE`, the benchmark tool must be
`AVAILABLE`, there must be at least two complete samples per compared metric,
the interface/hardware fingerprints must match, the baseline environment must
not have drifted from current state, and baseline relative run-to-run range
must be ≤25%. The candidate benchmark is run with the same endpoint/protocol/
direction/streams/duration/warm-up/run count reconstructed from the baseline,
using the benchmark engine and telemetry.

For the qdisc configuration repair without a supplied baseline, no performance
comparison is made: success is `VALIDATED_CONFIGURATION` after exact target and
post-change safety validation. When a baseline is supplied (optional), the
following measured acceptance rule also applies and `KEEP`/`KEPT` requires:


1. Candidate benchmark is `COMPLETE` and the controlled comparison is
   compatible (only the declared variable differs).
2. Both sides have ≥2 samples and the median improvement exceeds the larger of
   baseline/candidate run-to-run ranges (no arbitrary performance percentage
   target or universal health score).
3. Candidate relative run-to-run range is ≤25% (otherwise
   `INCONCLUSIVE_EXCESSIVE_VARIABILITY`).
4. Stability telemetry is available on both sides: interface error/drop deltas
   and TCP retransmission ratio must be measured (not missing/unavailable). A
   measured zero delta is valid; unavailable telemetry produces
   `INCONCLUSIVE_STABILITY_UNAVAILABLE` and rollback.
5. No stability regression is observed: interface error/drop deltas do not
   increase; TCP retransmission ratio does not increase while above 1%; and for
   WAN, provider-reported latency/loss does not regress beyond observed
   variance.
6. The candidate is not a regression exceeding variation.

Verdicts: `PERFORMANCE_IMPROVEMENT` → `KEEP`; `PERFORMANCE_REGRESSION`,
`STABILITY_REGRESSION`, `INCOMPATIBLE`, `INCONCLUSIVE_STABILITY_UNAVAILABLE`,
`INCONCLUSIVE_WITHIN_VARIATION`, `INCONCLUSIVE_INSUFFICIENT_REPETITIONS` and
`INCONCLUSIVE_EXCESSIVE_VARIABILITY` all roll back and record the reason.
Evaluation records `stability_evidence` availability per side.
Rollback failures use the statuses above. There is no claim that BBR, fq
pacing, autonegotiation or r8126 is universally better; each is only a tested
hypothesis under the measured conditions.

### Repeated failures and guided sessions

- A failed/inconclusive candidate for the same hardware/interface is suppressed
  from later plans/experiments (`previously failed/inconclusive ...`). Use
  explicit `--retry-failed` to try it again; changed evidence or conditions do
  not automatically clear suppression. Suppression is per candidate, hardware
  key and interface fingerprint.
- A guided session plans only eligible candidates, runs them one at a time,
  and after a KEPT result uses that candidate's benchmark report as the fixed
  baseline for the next single-change experiment (rebuilding diagnosis context
  after re-reading kept state).
- `--max-experiments N` (default 1) is a hard stop and reports
  `STOPPED`/`max_experiments_reached`. A HIGH candidate without approval stops
  with `AWAITING_HIGH_RISK_APPROVAL` and approval instructions. A refusal or a
  rollback needing attention stops the session. Guided sessions never execute
  CRITICAL candidates.

## Persistence and best-known configuration (explicit opt-in only)

**No persistence is automatic.** A runtime `KEPT` or `VALIDATED` qdisc
experiment leaves only the runtime change and records
`persistence.status = NOT_PERSISTED`. Qdisc runtime repair never installs
systemd services, boot hooks, module options, sysctl files or NetworkManager
configuration. `--save-best` requires a benchmark baseline and is not allowed
for configuration-only validation.

Explicit `repair persist --experiment ID --approve-persist` is implemented only
for `tcp_congestion_bbr` and writes exactly:

- `/etc/modules-load.d/rtl8126-doctor-bbr.conf` (`tcp_bbr`)
- `/etc/sysctl.d/99-rtl8126-doctor-bbr.conf`
  (`net.ipv4.tcp_congestion_control = bbr`)

It requires a KEPT experiment, explicit approval, matching runtime value, and
that neither target file differs from the experiment-start snapshot. If a user
modified/created a persistent config file, persistence refuses with
`DRIFT_REFUSED` and leaves the user's content untouched. Rollback of a persisted
experiment restores pre-persistence files and also refuses to overwrite
user-modified generated files (`ROLLBACK_BLOCKED_DRIFT`). Qdisc, link and
driver persistence are intentionally excluded from the repair workflow in
favor of the existing installer/NetworkManager workflow.

`--save-best` on a KEPT experiment writes an opt-in local best-known record for
supported candidates (`tcp_congestion_bbr`, `qdisc_mq_fq_pacing`); it is not
saved automatically and is not a claim of universal optimality. The record
contains the hardware/interface/kernel/driver fingerprints, target, benchmark
environment, runtime configuration, evidence aggregates and stability notes.
`repair restore-best` restores a compatible record (hardware/interface,
kernel, and driver fingerprints must match; HIGH-risk candidates still require
individual approval). TCP restores the validated runtime congestion-control
value; qdisc restores the validated desired `mq 1:`/`fq 8001:` pacing layout
only from the supported recoverable layout or when already at the best-known
layout. Incompatible hardware/environment returns `INCOMPATIBLE_HARDWARE` /
`INCOMPATIBLE_ENVIRONMENT`; unsupported/unsafe qdisc layouts are refused.

## Privacy

Default human/JSON reports redact interface names, PCI BDFs, endpoints/IPs,
hostnames, usernames/home paths and URLs; `--include-sensitive` is the local
opt-in, and credentials are never collected. Experiment **history reports**
(`status`, `recover`, action results) redact target identifiers and observed
interface-attention names via the shared `Redactor`. Local journals and
snapshots under `/var/lib/rtl8126-doctor` and `/var/backups/rtl8126-doctor` are
root-only and contain the exact original runtime state and raw target
identifiers required for rollback; they are not included in default reports. Share redacted reports or explicitly opt in when
collecting diagnostic history; do not publish local journal files.

## Exit codes

- `0`: plan/status/recover or experiment action completed (including
  KEPT/ROLLED_BACK/PERSISTED/RECOVERED and stopped guided sessions)
- `2`: usage error
- `4`: refused (invalid baseline, eligibility, prerequisite or environment)
- `5`: explicit approval required (`AWAITING_APPROVAL` /
  `AWAITING_HIGH_RISK_APPROVAL`, including `persist` without `--approve-persist`)
- `6`: CRITICAL operation refused
- `7`: needs attention (rollback failed, blocked by drift, stale boot,
  invalid journal, user-modified persistent configuration or other drift
  refusal)

## JSON schema

Action reports are versioned (`schema_version: "1.0"`, `report_type:
"rtl8126-doctor-repair-action"`) and documented in
[`repair-schema.json`](repair-schema.json). Journals are local root-only
`rtl8126-doctor-repair-experiment` records; guided session reports are
`rtl8126-doctor-repair-session` metadata. The schema example fields list the
required action wrapper keys (`schema_version`, `report_type`, `tool`,
`generated_at`, `action`, `status`, `changed_configuration`, `privacy`) plus
plan/session/experiment/recovery properties.

## Limitations

- Repair runtime mutations are fixture-validated only; live driver binding,
  link renegotiation, qdisc changes, sysctl writes, benchmark-based decisions,
  module/DKMS verification and hardware compatibility must still be validated on
  physical hardware before operational use. The live reference machine
  (CachyOS kernel `7.4.0-6-cachyos`, RTL8126 on a redacted PCI address and
  interface, `r8126` 10.018.00, 5000 Mb/s full duplex, BBR, exact `mq 1:` +
  `fq 8001:` pacing) is classified by repair planning as `ALREADY_AT_TARGET`;
  no live repair was executed and fixture behavior is not physical repair
  validation.
  Driver/qdisc interface-attention and rename recovery are fixture-tested, not
  hardware-validated.
- Live kernel/system behavior may differ from fake sysfs/procfs/command
  fixtures; in particular `mode 0` qdisc handle restoration is unsafe and
  excluded, and driver bind/restore uses the existing helper/common transaction
  paths (which are themselves only fixture-tested in this repository). The
  optional isolated netns/`veth` real-`tc` integration test is not part of the
  default fixture suite and no physical RTL8126 qdisc mutation was validated.
- Process death by `SIGKILL`, power loss, kernel crash or reboot cannot trigger
  an in-process rollback. Recovery is explicit via `repair recover`/`rollback`;
  runtime qdisc snapshots from a previous boot are conservatively refused as
  `REBOOT_STALE` rather than replayed.
- The repair process lock coordinates only rtl8126-doctor operations. Other
  actors such as NetworkManager dispatcher scripts or manual commands can
  still change runtime state outside the lock; live pre-mutation re-reads
  detect drift and fail closed rather than overwriting it.
- Rollback verifies only the recorded original `mq 1:` root; it does not
  recreate a deleted/changed root and refuses such topology as
  `ROLLBACK_BLOCKED_DRIFT`. Environment issues observed before or during
  rollback (carrier/link/route/NetworkManager/driver/kernel-log) are reported
  as `environment_attention` separately from `qdisc_restored`.
- Benchmark decisions depend on the benchmark tool and network conditions; no
  improvement is declared without repeated compatible samples, and no
  universal score or arbitrary throughput/latency percentage target is used.
- Candidate tests consume network traffic; WAN tests consume provider data.
  No tool/package installation occurs; `iperf3` may be missing on a host.
- Missing rollback prerequisites, missing baseline files/tools, remote sessions
  without an independent recovery path, and user-modified config/state cause
  explicit refusal rather than best-effort changes.
- CRITICAL boot/driver-blacklist changes are never automated. No bootloader,
  initramfs, kernel command line, module unload/blacklist or NetworkManager
  profile edits are performed by the repair workflow.
