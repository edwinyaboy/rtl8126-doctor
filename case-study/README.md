# Case study

This folder contains the non-identifying measurements and validation record from
the original CachyOS RTL8126 system used to develop the fix.

- [EVIDENCE.md](EVIDENCE.md) — failure evidence, benchmark method and results,
  TCP/qdisc telemetry, and post-reboot validation
- [benchmarks.csv](benchmarks.csv) — aggregate native Ookla results

The post-reboot validation was collected with the earlier fixed-identifier
scripts. The current auto-detecting/transactional scripts are covered by
fixture tests only; see [Implementation versions](EVIDENCE.md#implementation-versions).

Identifiers such as PCI addresses, interface names, IRQs, MAC/IP addresses,
network location, server IDs, exact timestamps, and account or machine names
are intentionally omitted. The top-level [README](../README.md) is the generic
guide for other systems.
