# Evidence

This folder holds the non-identifying measurements and validation record for
the original test case. Addresses, interface and device names, IRQs, exact
times, network/location details, and similar identifiers are omitted. Raw
Ookla JSON files are not published; aggregate fields are in
[`benchmarks.csv`](benchmarks.csv).

## Implementation versions

The failure evidence and benchmarks below came from the original machine and
are independent of how the scripts identify that machine.

The persistence and post-reboot validation in this document were collected with
the earlier fixed-identifier scripts installed on that test machine. The
current repository contains the genericized scripts: auto-detection,
validated overrides, transactional install with manifest/backup/service-state
recovery, strict manifest integrity checks, and shared exact qdisc validation.
Those current generic scripts are covered by the fixture regression suite
(`tests/run.sh`), not by a new physical RTL8126 hardware validation run. Do not
read the earlier boot PASS as physical validation of the rewritten generic
scripts.

## Scope

- System: CachyOS rolling, kernel `7.4.0-3-cachyos`
- CPU: 12-thread Intel desktop processor
- NIC: Realtek RTL8126 5GbE, `[10ec:8126]` rev 01
- Link: 5000 Mb/s, full duplex
- NIC identity: tested variant RTL8126A, XID 649, firmware
  `rtl8126a-2_0.0.2 02/01/24`
- Vendor module info: version `10.018.00`, srcversion `F59F29555B2961260DC18B6`

The built module on this kernel was:

```text
80f91d5a2e90336dbf0a93041e9d81468445adf2975b661b7c166273c023c098
/lib/modules/7.4.0-3-cachyos/updates/dkms/r8126.ko.zst
```

The hash is evidence of what was tested on this build; it is not a general
signature for other kernels or toolchains.

## Failure evidence under `r8169`

One affected boot contained:

- 37 `NETDEV WATCHDOG` messages on the `r8169` RTL8126 device
- 74 `rtl_rxtx_empty_cond` messages: both `rtl_rxtx_empty_cond == 0 (loop:
  42, delay: 100)` and `rtl_rxtx_empty_cond_2 == 0 (loop: 42, delay: 100)` per
  timeout

Sample, with identifiers replaced by placeholders:

```text
r8169 <pci-device> <interface>: NETDEV WATCHDOG: CPU: 0: transmit queue 0 timed out 5004 ms
r8169 <pci-device> <interface>: rtl_rxtx_empty_cond == 0 (loop: 42, delay: 100).
r8169 <pci-device> <interface>: rtl_rxtx_empty_cond_2 == 0 (loop: 42, delay: 100).
```

Observed TX timeouts ranged from roughly 5.0 to 5.5 seconds. The boot showed
the link trained at 5 Gbps and the device identified as:

```text
r8169 <pci-device> <kernel-ifname>: RTL8126A, <address redacted>, XID 649, IRQ <irq> (1 total)
```

Other checks in this investigation:

- No thermal throttling messages.
- No MCE, AER, or PCIe hardware-error messages associated with the failures.
- Download direction remained multi-gigabit.
- Under Windows on the same hardware and network, the observed reference was
  4.36 Gbps download and 4.62 Gbps upload. Those are reference numbers, not
  measurements made by this repository.
- The observed upload failure fell as low as roughly 5 Mbps.

The logs localize the failure to `r8169`'s TX handling for this part. They do
not identify a specific line of upstream code, and this repository makes no
erratum claim.

### Why the vendor driver is part of the fix

`r8126_n.c` contains the "new tx desc format" setup:

```c
//new tx desc format
mac_ocp_data = rtl8126_mac_ocp_read(tp, 0xEB58);
mac_ocp_data &= ~(BIT_0 | BIT_1);
mac_ocp_data |= BIT_1; /* Tx desc V3 */
rtl8126_mac_ocp_write(tp, 0xEB58, mac_ocp_data);
```

and its feature path keeps checksum offloads when `CONFIG_R8126_VLAN` is set:

```c
#ifndef CONFIG_R8126_VLAN
    features &= ~NETIF_F_ALL_CSUM;
#endif
```

The tested module was built with:

```text
-DCONFIG_SOC_LAN -DCONFIG_R8126_VLAN -DENABLE_FIBER_SUPPORT -DCONFIG_ASPM
-DENABLE_S5WOL -DENABLE_TX_NO_CLOSE -DENABLE_USE_FIRMWARE_FILE
-DENABLE_GIGA_LITE
```

`ENABLE_EEE` was not present. `install.sh` checks the DKMS make log for
`-DCONFIG_R8126_VLAN` and rejects a build containing `-DENABLE_EEE`, because
that is the tested configuration.

The `r8126` module switched the device to TX descriptor V3 and eliminated the
watchdog/FIFO-empty failures. TSO, TSO6, checksum offload, and scatter-gather
remained on.

## Benchmark method

All benchmark numbers in [`benchmarks.csv`](benchmarks.csv) were produced with
the official native Ookla Speedtest CLI, version 1.3.0.102, run on the test
machine.

- Server: one nearby Ookla server, held constant for every run
- Source address: the RTL8126 interface's IPv4 address, forced explicitly
- Each configuration was tested three times, except the first
  `fq_codel` baseline run (once)
- Reported values are decimal Gbps derived from Ookla's JSON `bandwidth` field
- The Python `speedtest-cli` package (`/usr/bin/speedtest`) was **not** used
  for any result

The `r8126` driver was already in use for all rows. The first baseline run used
`fq_codel`; after that the leaf was changed to `fq`.

## Benchmark results

| Run | CC | Leaf | Download (Gbps) | Upload (Gbps) | Ping (ms) |
| --- | --- | --- | ---: | ---: | ---: |
| Baseline | CUBIC | `fq_codel` | 4.7087 | 1.2359 | 15.867 |
| 1 | CUBIC | `fq` | 4.7352 | 2.4860 | 15.049 |
| 2 | CUBIC | `fq` | 4.7162 | 1.6740 | 15.791 |
| 3 | CUBIC | `fq` | 4.7276 | 2.4472 | 14.823 |
| 1 | BBR | `fq` | 4.7362 | 4.6020 | 15.804 |
| 2 | BBR | `fq` | 4.7323 | 4.4765 | 16.031 |
| 3 | BBR | `fq` | 4.7456 | 4.3684 | 15.123 |

Ookla reported 0% packet loss on all seven runs.

Medians:

| Configuration | Download (Gbps) | Upload (Gbps) | Ping (ms) |
| --- | ---: | ---: | ---: |
| `fq` + CUBIC | 4.728 | 2.447 | 15.049 |
| `fq` + BBR | 4.736 | 4.477 | 15.804 |

Derived comparisons:

- BBR median upload / CUBIC+fq median upload: `4.4765 / 2.4472 = 1.83`
  (**+83%**).
- BBR median upload vs Windows reference: `4.4765 / 4.62 = 96.9%`.
- Best BBR upload vs Windows reference: `4.602 / 4.62 = 99.6%`.
- BBR median download vs Windows reference: `4.7362 / 4.36 = 108.6%`.

The Windows reference was supplied by the user and was not collected in the
same controlled series. Treat those cross-platform percentages as context,
not a controlled A/B result. The CUBIC-versus-BBR comparison, in contrast, was
run back-to-back on the same machine, kernel, driver, server, and source
address.

BBR's median ping was 0.755 ms higher than CUBIC+fq's. That difference was not
tuned, and latency was not the claimed improvement.

## TCP and qdisc telemetry

Per-socket TCP telemetry during the upload tests showed a clear tradeoff.

Retransmitted segments during the first 3 seconds of upload:

| Configuration | Run 1 | Run 2 | Run 3 |
| --- | ---: | ---: | ---: |
| `fq` + CUBIC | 1,294 | 1,411 | 348 |
| `fq` + BBR | 22,960 | 25,119 | 15,047 |

Congestion-window behavior:

- CUBIC still had initial loss and abrupt congestion-window collapse, even
  with `fq` and even in runs whose retransmission count was much lower.
- BBR had substantially more initial retransmissions, but the congestion
  window held at roughly 1.6k–4.4k packets instead of collapsing, and upload
  completed at multi-gigabit speed.

Across the BBR test telemetry the `fq` qdisc recorded zero drops, zero
requeues, and zero backlog. CPU load during sampling was not saturated.

The practical conclusion is not "BBR reduces retransmissions"; it does not.
BBR tolerates the initial loss without collapsing the window, which is what
changed the upload outcome here.

## What was not changed

The following remained at their pre-test state:

- `net.core.default_qdisc = fq_codel`
- `net.ipv4.tcp_ecn = 2`
- TCP buffer sizes
- IRQ affinity
- Ring sizes
- CPU governor
- TSO/TSO6, checksum offload, scatter-gather
- NetworkManager profiles, DNS, DHCP
- Boot command line and bootloader entry
- `r8169` remained installed and loaded; it was never blacklisted or unloaded

## Persistence tests before reboot

The following were exercised on the live system before the reboot:

- Runtime handoff of the RTL8126 from `r8169` to `r8126` while both modules
  stayed loaded
- Re-running `rtl8126-bind.service` without changing the already-correct state
- Directly invoking the dispatcher for the RTL8126 interface while already in
  the `mq 1:` + `fq 8001:` state; it logged a no-change result
- Manual root recreation from the boot default to `mq 1:` and attaching `fq`
  on `1:1`
- `systemd-analyze verify` on the installed unit
- A DKMS package reinstall: the hook rebuilt `r8126` for the running kernel and
  for the LTS kernel, the build still included `-DCONFIG_R8126_VLAN`, and the
  running kernel's module hash matched the previously tested module
- The kernel and Limine boot entry were unchanged

These tests, run with the earlier fixed-identifier scripts, validated their
behavior and idempotent branches, but the actual boot-transition branches still
needed a reboot. That reboot has now occurred for that implementation.

## Post-reboot validation

After the validation reboot, the boot journal showed the following sequence.
Identifiers in the excerpts are replaced with placeholders.

First the kernel initially bound `r8169` to the device, as expected on a stock
boot. Then the helper started and switched it:

```text
rtl8126-bind[...]: starting: current_driver=r8169 driver_override=(null)
rtl8126-bind[...]: set driver_override=r8126
rtl8126-bind[...]: unbinding <pci-device> from r8169 (r8169 module stays loaded)
rtl8126-bind[...]: device still unbound; explicitly binding <pci-device> to r8126
rtl8126-bind[...]: SUCCESS: <pci-device> bound to r8126; driver_override=r8126
systemd[1]: Finished Bind RTL8126 PCI device to the r8126 driver.
```

After link-up, the NetworkManager dispatcher saw the normal boot topology and
performed the qdisc transition:

```text
rtl8126-qdisc[...]: normal boot hierarchy detected (mq 0: + fq_codel parent :1); recreating root as mq 1:
rtl8126-qdisc[...]: SUCCESS: <interface> qdisc is mq 1: + fq 8001: parent 1:1 with pacing
```

State captured after that boot (relevant fields):

```text
driver=r8126
override=r8126
loaded: r8126, r8169, tcp_bbr, sch_fq
net.ipv4.tcp_congestion_control = bbr
qdisc mq 1: root
qdisc fq 8001: parent 1:1 ... horizon 10s ...
rtl8126-bind.service: enabled, active (exited), main exit status 0
<interface>: connected, default route present
NETDEV WATCHDOG count this boot: 0
rtl_rxtx_empty_cond count this boot: 0
```

Offloads after boot remained `on`:

```text
tx-checksumming: on
    tx-checksum-ipv4: on
    tx-checksum-ipv6: on
scatter-gather: on
    tx-scatter-gather: on
tcp-segmentation-offload: on
    tx-tcp-segmentation: on
    tx-tcp6-segmentation: on
```

The link trained at 5000 Mb/s full duplex. Both modules were loaded:

```text
sch_fq                 24576  1
r8126                 212992  0
r8169                 192512  0
tcp_bbr                20480  131
```

**Boot persistence: PASS for the earlier fixed-identifier implementation.** The
actual boot-transition branches that were pending before the reboot were
executed successfully with the scripts installed at that time. The current
genericized implementation has fixture regression coverage only, as noted under
[Implementation versions](#implementation-versions).

## Reproducing a clean test

1. Reboot with the fix installed.
2. Run the checks in [docs/TROUBLESHOOTING.md § Verify after reboot](../docs/TROUBLESHOOTING.md#verify-after-reboot).
3. Stop applications that use the link (browsers, torrents, sync clients).
4. Confirm the link, interface, and qdisc (set `IFACE` to the RTL8126
   interface, or use the auto-detection snippet at the top of
   [docs/TROUBLESHOOTING.md](../docs/TROUBLESHOOTING.md)):

   ```bash
   ethtool "$IFACE" | grep -E 'Speed:|Duplex:|Link detected:'
   ip -br addr show dev "$IFACE"
   tc qdisc show dev "$IFACE"
   ```

5. Download the official native CLI from <https://www.speedtest.net/apps/cli>.
   Verify `/path/to/speedtest --version` identifies itself as "Speedtest by
   Ookla", not the Python `speedtest-cli`.
6. Force the Ethernet interface's IPv4 address and record JSON.
7. Run the same server/protocol at least three times per configuration.
8. Sample an interface byte counter immediately before the test to verify there
   is no background traffic.
