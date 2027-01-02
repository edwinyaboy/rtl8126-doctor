# RTL8126 Doctor

**A Linux diagnostic and repair helper for Realtek RTL8126 and RTL8126A 5GbE Ethernet adapters.**

Created by [shrine](https://github.com/edwinyaboy) · [MIT License](LICENSE)

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg?style=flat-square)](LICENSE)
![Platform: Linux](https://img.shields.io/badge/Platform-Linux-2f6f9f.svg?style=flat-square&logo=linux&logoColor=white)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg?style=flat-square&logo=python&logoColor=white)
[![CI](https://github.com/edwinyaboy/rtl8126-doctor/actions/workflows/validate.yml/badge.svg?branch=main)](https://github.com/edwinyaboy/rtl8126-doctor/actions/workflows/validate.yml)

## What is RTL8126 Doctor?

RTL8126 Doctor is a command-line tool for Linux users with a Realtek RTL8126
or RTL8126A 5GbE Ethernet adapter. It helps you find out why the adapter is
slow or unreliable, collect a useful report, and try a small set of supported
fixes safely.

It was built around a problem seen on CachyOS: uploads stalled and the kernel
logged transmit timeouts while the adapter was using Linux's built-in `r8169`
driver. The same diagnostic checks are useful on other Linux systems too, but
CachyOS is the main tested platform.

## Does this sound familiar?

If your RTL8126 adapter is causing trouble, you might see one or more of these:

- Uploads are much slower than downloads.
- Downloads or uploads stall for several seconds.
- Ethernet speed is far below what the link should support.
- The connection drops, resets, or feels unreliable.
- The system log mentions `NETDEV WATCHDOG`, `TX timeout`, or
  `rtl_rxtx_empty_cond`.

These symptoms are clues, not a diagnosis. Cables, switch ports, drivers,
power settings, and other parts of the system can cause similar problems.

## What does it do?

RTL8126 Doctor has three main jobs.

**1. It examines the adapter and looks for likely problems.**

It collects information about the network card, its driver, firmware, Ethernet
link, packet errors, queues, interrupts, and Linux packet queueing rules
(called `qdisc`). It also checks the kernel log for driver and link warnings.
The result is a report with findings that explain the evidence and a sensible
next step.

**2. It can measure network performance when you ask.**

Optional benchmarks can test LAN speed with `iperf3` or WAN speed with the
native Ookla Speedtest command-line tool. They also record useful before/after
clues such as packet drops, error counters, TCP retransmissions, and CPU load.
Benchmarks only run when you start them.

**3. It can recommend and apply supported repairs.**

A repair plan shows which fixes are eligible and why. Repairs that are offered
are explicitly approved, save the original setting first, and can be rolled
back. If a repair is not appropriate for your system, the tool says so instead
of forcing it.

The doctor does not promise to fix every RTL8126 problem. Bad cables, a faulty
switch port, an upstream network issue, or an unrelated driver bug are outside
what it can repair.

## Screenshots

These are fixture-backed examples of the default plain-language terminal
output. They show the report formats; they are not evidence of a physical
hardware repair.

| **Diagnostic report** — the result and what to do | **More diagnostic findings** — link warnings and errors in plain language |
| --- | --- |
| [![Example plain-language diagnostic report showing an RTL8126 adapter and a short list of things to do](docs/screenshots/diagnose.png)](docs/screenshots/diagnose.png) | [![Example plain-language diagnostic report showing link negotiation, connection warnings and interface errors](docs/screenshots/driver-link.png)](docs/screenshots/driver-link.png) |
| **Repair plan** — which fixes are available | **Benchmark report** — optional performance testing |
| [![Example read-only repair plan showing one fix that can be tried and why others are not available](docs/screenshots/repair-plan.png)](docs/screenshots/repair-plan.png) | [![Example LAN speed test report showing measured speed and plain-language advice](docs/screenshots/benchmark.png)](docs/screenshots/benchmark.png) |
| **Repair status** — what was tried and whether it was undone | **About these examples** |
| [![Example repair status showing a repair that was rolled back and the original settings restored](docs/screenshots/repair-status.png)](docs/screenshots/repair-status.png) | All screenshots use deterministic fixture data and were captured from the real terminal output. They show the simplified default report, not a repair on physical hardware. The full technical details remain available with `--json`. |

## Getting started

The tool runs directly from a repository checkout. You need Linux, Python 3.10
or newer, and Git (or you can download the repository as a ZIP). Run these
commands in a terminal:

```bash
git clone https://github.com/edwinyaboy/rtl8126-doctor.git
cd rtl8126-doctor
chmod +x rtl8126-doctor install.sh uninstall.sh
./rtl8126-doctor diagnose
```

If you downloaded the project as a ZIP or uploaded it through a browser,
Linux executable permissions may be missing. The `chmod +x` line above
restores them for the doctor, installer and uninstaller. If you also run the
fixture tests, restore the test scripts too:
`chmod +x tests/run.sh tests/helper_runner.sh tests/mutation_hook.sh tests/preview_terminal_ui.py`.

The first diagnostic is read-only for the system. It does not change drivers,
settings, or network traffic, and basic diagnosis does not need root access.
It prints a short, plain-language report to the terminal and does not create a
report file itself. Read the **Result** line first, then the **WHAT TO DO**
list. Technical evidence is kept out of the default report and is available in
the JSON export.

Like most Python programs, Python may create a small `__pycache__` cache folder
inside the repository when it runs. If you want to avoid even that cache, set
`PYTHONDONTWRITEBYTECODE=1` for the command.

### Optional features

**Interactive terminal view.** Run the same read-only diagnostic with a
progress display:

```bash
./rtl8126-doctor interactive
```

Viewing the diagnostic this way does not change the system. When the scan
finishes, a simple Space Invaders-style menu offers the main choices:

```text
[1] Attempt Suggested Fix(es)
[2] Revert All Changes
[3] View Diagnostic Findings
[4] Exit
```

Choose with the arrow keys and Enter, or press the number key directly. A
repair is still explained and approved before anything changes, and it follows
the same safety and rollback rules described below. Revert All Changes restores
all repairs that were applied by the tool, newest first, and recovers an
interrupted repair when needed.

**Full technical report.** The default terminal report is kept short on
purpose. When you need the evidence, confidence, rule IDs and raw measurements
for support or scripts, save the complete JSON report:

```bash
./rtl8126-doctor diagnose --json > rtl8126-report.json
```

The `>` part is your shell saving the output; the doctor itself prints to
standard output and does not create the file. The same full export is
available for benchmarks and repairs with `--json` or `--format json`. Reports
hide interface names, PCI addresses, IP addresses and hostnames by default.
They never collect passwords or other credentials. Add `--include-sensitive`
only if you need a local report with those identifiers, and think before
sharing it. See [docs/DOCTOR.md](docs/DOCTOR.md) for the JSON format and
privacy details.

**Optional CachyOS boot-time workaround.** If you need the tested boot-time
fix for RTL8126 upload stalls and transmit timeouts, it is installed separately
and requires root access. Read the full
[installation, safety and removal instructions](docs/TROUBLESHOOTING.md#installing-and-removing-the-cachyos-workaround)
before running `./install.sh`.

## What happens when it finds something?

The default report does not simply say "healthy" or "broken." It gives you:

- a one-line result;
- a short summary of your adapter and connection;
- a **WHAT TO DO** list for warnings; and
- a **NOTES** list for things that are only for information.

The full JSON report has the technical detail behind each finding: severity,
evidence, confidence, what the evidence does **not** prove, and the rule ID.
For example, the built-in `r8169` driver being loaded is normal. That fact alone
is not treated as a fault. A problem needs supporting evidence, such as kernel
transmit timeouts, link errors, or measurements from a benchmark.

When you want to look at repairs, start with the read-only plan:

```bash
./rtl8126-doctor repair plan
```

The plan gives a short answer about which repairs can be tried, explains why
other repairs are not available yet, and keeps full details in the JSON export.
Some repairs need a benchmark report first; the queue-pacing repair can run
without one. Nothing changes during a plan.

Before applying anything, you choose a repair and approve it explicitly.
Changes to the running system require root access. A typical run looks like
this:

```bash
sudo ./rtl8126-doctor repair experiment \
  --candidate qdisc_mq_fq_pacing --json
```

Supported repairs are deliberately limited. For example, the queue-pacing
repair only accepts a specific, well-understood starting state. It refuses
unusual configurations instead of guessing. Critical changes to boot settings
or driver blacklists are never executed. High-risk repairs need a separate,
explicit approval for that exact repair.

Before a repair changes anything, it saves the original runtime state and
records each step. If a handled failure or regression happens, it tries to
restore the original setting automatically. If the process is interrupted or
the machine crashes or reboots, automatic rollback cannot run. The saved
state remains for a later explicit recovery:

```bash
sudo ./rtl8126-doctor repair rollback --json
sudo ./rtl8126-doctor repair recover --json
./rtl8126-doctor repair status --json
```

`repair status` only reads information. `repair rollback` restores a selected
or most recent successful repair. `repair recover` handles interrupted repairs
and reports anything that still needs attention. These commands never
overwrite unrelated changes made after the repair.

Nothing is made permanent across reboots automatically. Saving a repair for
future boots requires a separate explicit action. Old runtime queue settings
from a previous boot are refused rather than replayed, because they may no
longer match the system.

## Is it safe?

The tool separates careful inspection from system changes:

- **The default diagnostic is read-only for the system.** `diagnose` does not
  change drivers, settings, routes, services, or network traffic, and it does
  not run benchmarks. It prints its report to standard output. Python may
  create a `__pycache__` cache folder in the checkout, and a shell redirection
  such as `> rtl8126-report.json` creates a file because you asked the shell
  to.
- **Benchmarks only run when requested.** A LAN test connects to the server
  you name with `iperf3`. A WAN test uses the already-installed Ookla CLI.
  Neither changes system configuration. By default, the benchmark report is
  printed only; if you pass `--history-dir`, it creates that directory when
  needed and saves local history records there.
- **Repairs are explicit.** `repair plan` and `repair status` only read
  information and do not write state. A repair that changes the running system
  needs root access and an explicit command. Before changing anything, it
  creates root-only working folders under `/var/lib/rtl8126-doctor` and
  `/var/backups/rtl8126-doctor` for journals and snapshots. High-risk repairs
  also need individual approval.
- **Dangerous changes are refused.** Critical boot and module-blacklist
  changes are never executed.
- **The optional installer is separate.** It writes system files only when
  you explicitly run it with root access. See
  [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) for installation and
  removal details.
- **Original state is saved first.** Repair snapshots and journals are kept
  in root-only locations so they can be used for rollback or recovery.
- **Limits are reported.** If a repair cannot be verified, the tool rolls back
  and keeps the snapshot for manual attention. It does not claim success.

There are limits you should know about:

- The runtime repair paths are tested with fixture-based tests in this
  repository. They have not been validated as live repairs on every RTL8126
  system. The original physical case study used earlier fixed-identifier
  scripts.
- Automatic rollback only covers handled failures and catchable signals. A
  crash, forced kill, power loss, or reboot needs explicit recovery.
- The tool only targets RTL8126/RTL8126A adapters supported by its checks. It
  is not a general cure for Ethernet, cable, switch, router, or broadband
  problems.
- The optional boot-time installer targets CachyOS. Other Linux systems can
  use the diagnostic and benchmark tools, but their tools and paths may
  differ.
- The installer uses `r8126-dkms` supplied by your package source. This
  project does not redistribute the Realtek driver.
- The optional interactive presentation includes third-party-inspired arcade
  artwork as a homage. That artwork remains the property of its original
  owners and is not relicensed by this project's MIT license.

## More information

- [Diagnostic checks, privacy and JSON output](docs/DOCTOR.md)
- [LAN and WAN benchmarks, comparison rules and limits](docs/BENCHMARK.md)
- [Repairs, approval, rollback, recovery and persistence](docs/REPAIR.md)
- [Installation and recovery troubleshooting](docs/TROUBLESHOOTING.md)
- [Original hardware case study](case-study/EVIDENCE.md)

For contributors, the test suite and helper scripts are in `tests/` and the
main Python code is in `rtl8126_doctor/`. Run the tests with:

```bash
chmod +x tests/run.sh tests/helper_runner.sh tests/mutation_hook.sh tests/preview_terminal_ui.py
./tests/run.sh
PYTHONDONTWRITEBYTECODE=1 python3 tests/test_doctor.py
PYTHONDONTWRITEBYTECODE=1 python3 tests/test_benchmark.py
PYTHONDONTWRITEBYTECODE=1 python3 tests/test_repair.py
PYTHONDONTWRITEBYTECODE=1 python3 tests/test_terminal_ui.py
```

The JSON schemas are in
[`docs/doctor-schema.json`](docs/doctor-schema.json),
[`docs/benchmark-schema.json`](docs/benchmark-schema.json), and
[`docs/repair-schema.json`](docs/repair-schema.json).

## License and attribution

RTL8126 Doctor was created by [shrine](https://github.com/edwinyaboy). It is
released under the [MIT License](LICENSE).

Copyright (c) 2026 shrine.
