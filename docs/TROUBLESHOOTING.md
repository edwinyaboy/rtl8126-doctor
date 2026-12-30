# Troubleshooting

This fix targets a CachyOS system with one Realtek RTL8126 PCI device
(`10ec:8126`), its `r8126` driver, and one configured TX queue. The scripts
auto-detect the device and interface; no interface or PCI address is hard-coded.

For the commands below, set two shell variables. This assumes exactly one
RTL8126 on the system.

```bash
PCI=$(
  for d in /sys/bus/pci/devices/*; do
    if [[ "$(<"$d/vendor")" == 0x10ec && "$(<"$d/device")" == 0x8126 ]]; then
      basename "$d"
    fi
  done
)
DEV="/sys/bus/pci/devices/$PCI"
IF=$(basename "$(echo "$DEV"/net/*)")
printf 'device=%s interface=%s\n' "$PCI" "$IF"
```

## Installing and removing the CachyOS workaround

The installer is separate from the RTL8126 Doctor diagnostic and benchmark
commands. Use it only for the tested CachyOS upload-stall and transmit-timeout
problem described in the project README.

### Requirements

- CachyOS and exactly one RTL8126 PCI device (`10ec:8126`), unless a validated
  `RTL8126_PCI_DEV`/`RTL8126_IFACE` override is supplied.
- The `r8126-dkms` package providing version `10.018.00` (tested with
  `r8126-dkms 10.018.00-2`). This repository does not redistribute or package
  Realtek's driver.
- `dkms`, matching kernel headers, and the normal CachyOS networking tools
  (`ethtool`, `tc`, NetworkManager and systemd).
- The in-kernel `r8169` module available as the recovery driver.
- On Secure Boot systems, the out-of-tree `r8126` module must be signed by a
  key trusted by the firmware, or enrolled through MOK. This repository does
  not enroll keys, disable Secure Boot or bypass module-signature enforcement.

### Install

If the project came from a ZIP or browser upload, Linux executable permissions
may be missing. Restore them before running the installer:

```bash
chmod +x rtl8126-doctor install.sh uninstall.sh
```

Then:

```bash
./install.sh --help
sudo ./install.sh
```

The installer checks the adapter, version, DKMS build flags, `r8169` recovery
availability and conflicting BBR settings before changing anything. It does
not install packages or download the driver. It saves files, service state and
the runtime congestion-control value it will replace, and recovers an
interrupted earlier install or uninstall transaction before starting a new
one. If a later step fails, it rolls back files, service state and runtime
settings.

If the adapter already uses `r8126`, the installer validates the boot service
and tries the qdisc dispatcher for the current connection. Otherwise, the
service is enabled for the next reboot.

To switch immediately instead of waiting for a reboot, make sure you have local
console or Wi-Fi access first. Starting the service interrupts the Ethernet
connection briefly. Then run:

```bash
sudo systemctl start rtl8126-bind.service
```

### Secure Boot and DKMS

`r8126` is an out-of-tree kernel module and taints the kernel when loaded.
After every kernel change or DKMS update, check that DKMS rebuilt `r8126` for
the new kernel before rebooting or switching back to it.

The installer checks the `r8126` version, the DKMS build log for the running
kernel, the `-DCONFIG_R8126_VLAN` build flag and the absence of
`-DENABLE_EEE`. The tracked
[`dkms.conf`](../files/usr/src/r8126-10.018.00/dkms.conf) includes the VLAN
flag and omits `ENABLE_EEE`. A DKMS package update can replace `dkms.conf`;
back up any local copy before replacing it. See
[section 3](#3-installer-reports-a-missing-build-flag-or-enable_eee) for the
backup, copy, rebuild and recheck commands.

### Installed files

| Installed path | Purpose |
| --- | --- |
| `/usr/local/lib/rtl8126/common.sh` | Shared detection, validation and restore helpers |
| `/usr/local/libexec/rtl8126-bind` | Boot-time bind, verify and rollback helper |
| `/etc/systemd/system/rtl8126-bind.service` | Oneshot service, ordered before NetworkManager |
| `/etc/NetworkManager/dispatcher.d/90-rtl8126-fq` | RTL8126-only qdisc handler |
| `/etc/modules-load.d/tcp_bbr.conf` | Loads `tcp_bbr` |
| `/etc/sysctl.d/99-tcp-bbr.conf` | Sets only TCP congestion control to BBR |

The installer records what it creates or replaces in the root-only manifest
under `/var/lib/rtl8126-fix` and keeps backups under `/var/backups/rtl8126-fix`.
The manifest and checksums are verified before files are removed or restored.

### Verify after reboot

The variables `$DEV` and `$IF` are defined at the top of this page. After a
reboot, check the basic state:

```bash
basename "$(readlink -f "$DEV/driver")"
cat "$DEV/driver_override" 2>/dev/null || true
sysctl net.ipv4.tcp_congestion_control
tc qdisc show dev "$IF"
systemctl is-enabled rtl8126-bind.service
systemctl is-active rtl8126-bind.service
journalctl -b -u rtl8126-bind.service --no-pager
```

Expected: driver and override `r8126`; BBR active; `mq 1:` as the root queue
with `fq 8001:` pacing on parent `1:1`; and `rtl8126-bind.service` enabled and
active. The complete layer-by-layer checklist is in
[section 1](#1-check-the-layers).

### Uninstall and restore r8169

```bash
./uninstall.sh --help
sudo ./uninstall.sh

# Also return the adapter to r8169 during uninstall
sudo ./uninstall.sh --restore-r8169
```

Normal uninstall preflights the whole manifest before changing anything. It
restores managed files and the supported qdisc state, sets TCP congestion
control to CUBIC, removes the boot service and writes an `uninstalled` marker.
Backups are retained, and a second uninstall is a no-op. Modules are not
unloaded.

Without `--restore-r8169`, `r8126` remains bound until the next boot because
the boot service has been removed. With `--restore-r8169`, selection and
`r8169` recovery are preflighted before any file is removed. If the adapter is
ambiguous, missing, in an unexpected driver state or lacks `r8169`, nothing is
removed. Interrupted installs and uninstalls are recovered on the next run.
See [section 8](#8-rollback-and-emergency-recovery) for uninstall refusal
cases, manual recovery and emergency rebinding.

Diagnose in this order: PCI bind, module version/build flags, qdisc topology,
then BBR.

## 1. Check the layers

```bash
printf 'driver='; basename "$(readlink -f "$DEV/driver" 2>/dev/null || echo none)"
printf 'override='; cat "$DEV/driver_override" 2>/dev/null || true
modinfo -F version r8126
modinfo -F filename r8126
sysctl net.ipv4.tcp_congestion_control
tc qdisc show dev "$IF"
ethtool -l "$IF" | sed -n '/Current hardware settings:/,/^$/p'
systemctl is-enabled rtl8126-bind.service
systemctl is-active rtl8126-bind.service
journalctl -b -u rtl8126-bind.service --no-pager
journalctl -b -t rtl8126-qdisc --no-pager
```

Healthy state after boot:

```text
driver=r8126
override=r8126
10.018.00
bbr
qdisc mq 1: root
qdisc fq 8001: parent 1:1 ...
enabled
active
```

## 2. Installer says no `r8126` version 10.018.00

```text
ERROR: r8126 module is not installed.
ERROR: r8126 version is '...', tested version is 10.018.00.
```

Install the `r8126-dkms` package that provides 10.018.00. The tested package
was `r8126-dkms 10.018.00-2`. Verify with:

```bash
modinfo -F version r8126
```

Do not change the version check unless you are prepared to retest.

## 3. Installer reports a missing build flag or ENABLE_EEE

```text
ERROR: r8126 build for ... was not compiled with CONFIG_R8126_VLAN.
ERROR: r8126 build for ... includes ENABLE_EEE; ...
```

`install.sh` reads the first matching DKMS `make.log` for the running kernel
(shell glob order) under:

```text
/var/lib/dkms/r8126/10.018.00/<kernel>/*/log/make.log
```

Check the configuration:

```bash
cat /usr/src/r8126-10.018.00/dkms.conf
```

It should match
[`files/usr/src/r8126-10.018.00/dkms.conf`](../files/usr/src/r8126-10.018.00/dkms.conf):

- `-DCONFIG_R8126_VLAN` is present
- `-DENABLE_EEE` is absent

Back up the existing configuration, copy the tracked one and rebuild for the
running kernel:

```bash
sudo cp -a /usr/src/r8126-10.018.00/dkms.conf \
  /usr/src/r8126-10.018.00/dkms.conf.bak 2>/dev/null || true
sudo install -m 0644 \
  files/usr/src/r8126-10.018.00/dkms.conf \
  /usr/src/r8126-10.018.00/dkms.conf

sudo dkms build   -m r8126 -v 10.018.00 -k "$(uname -r)" --force
sudo dkms install -m r8126 -v 10.018.00 -k "$(uname -r)" --force
```

Recheck:

```bash
grep -m1 -- '-DCONFIG_R8126_VLAN' \
  /var/lib/dkms/r8126/10.018.00/"$(uname -r)"/*/log/make.log
! grep -q -- '-DENABLE_EEE' \
  /var/lib/dkms/r8126/10.018.00/"$(uname -r)"/*/log/make.log
```

A DKMS reinstall or upgrade can replace `dkms.conf` or rebuild the module.
Verify the flags again afterward. If `r8126` is currently bound, the rebuilt
module is used on the next boot; the helper never reloads or unloads a bound
module.

## 4. Service fails or the NIC does not switch at boot

Check the helper log first:

```bash
journalctl -b -u rtl8126-bind.service --no-pager
```

The log also prints the detected PCI device.

| Log line | Meaning |
| --- | --- |
| `already configured: ...` | Device was already bound to `r8126` with `driver_override=r8126` |
| `set driver_override=r8126` | Service is taking the device from `r8169` or an unbound state |
| `device still unbound; explicitly binding ... to r8126` | Normal if udev did not auto-bind after unbind; not itself an error |
| `SUCCESS: ... bound to r8126` | Final success |
| `ERROR: r8126 driver is not registered` | `modprobe r8126` failed; inspect module/DKMS errors |
| `ROLLBACK: r8169 restored and driver_override cleared` | Service failed and restored the recovery driver |

If the service failed and rollback succeeded, `r8169` should be bound and the
override clear:

```bash
printf 'driver='; basename "$(readlink -f "$DEV/driver")"
cat "$DEV/driver_override"
```

The helper does not unload `r8169`. If the device is left unbound and recovery
is needed, use section 8.

### Service says success but the interface is not connected

The driver switch is separate from NetworkManager:

```bash
nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device | grep "^${IF}:"
ip -br addr show dev "$IF"
ip route
```

Use a local console or another network connection to inspect NetworkManager.
This fix does not modify connection profiles, addressing, or DHCP.

## 5. Driver is right, but the qdisc is `mq 0:` or `fq_codel`

Inspect logs and live state:

```bash
journalctl -b -t rtl8126-qdisc --no-pager
tc qdisc show dev "$IF"
ethtool -l "$IF" | sed -n '/Current hardware settings:/,/^$/p'
```

The dispatcher handles an RTL8126 interface on a NetworkManager `up` event only
while that device is bound to `r8126` and has one configured TX queue.

It accepts two starting topologies:

1. `mq 0:` root with one `fq_codel` leaf on parent `:1` (normal boot); it
   recreates root `mq 1:` and attaches `fq`
2. `mq 1:` root with one `fq_codel 8001:` leaf on parent `1:1` using the exact
   tested parameters; other handles or parameters are refused

It leaves an already-correct `mq 1:` + `fq 8001:` state untouched. Any other
topology logs an error and is refused:

```text
ERROR: unexpected qdisc topology for <interface>: ...; refusing to modify
```

That refusal is intentional. Inspect with:

```bash
tc -s qdisc show dev "$IF"
```

Do not force a handle change over an unknown hierarchy. A reboot with the
dispatcher installed recreates the supported boot topology.

To re-run the dispatcher manually as root while the interface is up:

```bash
sudo /etc/NetworkManager/dispatcher.d/90-rtl8126-fq "$IF" up
```

If attaching `fq` fails, the dispatcher restores the saved original `fq_codel`
parameters and exits nonzero. `fq_codel` is restored at explicit handle `8001:`
on parent `1:1`; if `tc replace` rejects the type change at that handle, the
dispatcher deletes only that validated leaf and adds `fq_codel` back with the
saved parameters.

`uninstall.sh` applies the same exact validation before touching the qdisc. It
only changes a validated `mq 1:` + `fq 8001:` (or already-restored `fq_codel`)
state. An unexpected leaf or parameter set under `mq 1:` is refused before any
installed file is removed, and the qdisc is left unchanged. Normal boot
`mq 0:` + `fq_codel` needs no qdisc change during uninstall.

## 6. BBR is not active

```bash
sysctl net.ipv4.tcp_congestion_control
lsmod | grep '^tcp_bbr '
```

Expected:

```text
net.ipv4.tcp_congestion_control = bbr
tcp_bbr ...
```

Check the boot files and service ordering:

```bash
cat /etc/modules-load.d/tcp_bbr.conf
cat /etc/sysctl.d/99-tcp-bbr.conf
systemctl status systemd-modules-load.service systemd-sysctl.service --no-pager
```

Apply BBR now without reboot:

```bash
sudo modprobe tcp_bbr
sudo sysctl -w net.ipv4.tcp_congestion_control=bbr
```

Only new TCP connections use the selected algorithm; existing sockets keep the
algorithm they were created with. If `bbr` is still absent from
`net.ipv4.tcp_available_congestion_control`, investigate `tcp_bbr` before
changing anything else.

## 7. Link or performance still looks wrong

With the shell variables from the top of this page:

```bash
ethtool "$IF" | grep -E 'Speed:|Duplex:|Link detected:'
ethtool -k "$IF" | grep -E '^(tcp-segmentation-offload|tx-checksumming|scatter-gather):'
journalctl -b -k --no-pager | grep -c 'NETDEV WATCHDOG'
journalctl -b -k --no-pager | grep -c 'rtl_rxtx_empty_cond'
tc -s qdisc show dev "$IF"
ip -s link show dev "$IF"
```

Look for:

- link at 5000 Mb/s, full duplex, `Link detected: yes`
- TSO, checksumming, and scatter-gather still `on`
- `mq 1:` and `fq 8001:` present
- no watchdog or FIFO-empty messages
- active default route through the RTL8126 interface
- no competing bulk traffic

If all of those are true, the local configuration is intact and a throughput
result below expectation may be on the network path. Use a like-for-like test:

- the same server and IP version for every run
- no background traffic; sample interface byte counters immediately beforehand
- the official native Ookla CLI, not Python `speedtest-cli`
- at least three runs per configuration

The web version of Speedtest can show upload as `--` or `0.00` when its own
server-side upload-statistics feed fails, even while upload traffic is flowing.
Confirm with the native CLI and interface counters before changing local
settings.

Do not respond to a slow external path by disabling TSO, changing buffers, or
swapping drivers without new evidence.

## 8. Rollback and emergency recovery

Normal rollback:

```bash
sudo ./uninstall.sh
```

Immediate rebind to `r8169` as well:

```bash
sudo ./uninstall.sh --restore-r8169
```

Both leave modules loaded. Without `--restore-r8169`, `r8126` stays bound until
the next boot because the boot service has been removed. A validated qdisc is
restored to default `fq_codel`; the automatic `mq 0:` root returns after reboot.

Uninstall refuses rather than guesses when:

```text
installed file was modified after installation
manifest contains unmanaged path / malformed manifest ...
installation manifest is missing an entry
backup path is invalid or missing
service state record is missing
unexpected qdisc topology ... refusing to replace arbitrary leaf
```

Replaced files and the pre-existing unit's enable/active state are restored
from the manifest/backups under `/var/backups/rtl8126-fix/` and
`/var/lib/rtl8126-fix/service-state`. Backups are retained; the active manifest
and service-state record are removed and `/var/lib/rtl8126-fix/uninstalled` is
written. A second uninstall reports nothing to do.

`install.sh` and `uninstall.sh` also recover a transaction snapshot left at
`/var/backups/rtl8126-fix/tx-*` by an interrupted install or uninstall. A
snapshot without a commit marker is restored before the new operation starts;
a committed snapshot is discarded. Uninstall snapshots restore the pre-uninstall
installed state; install snapshots restore the pre-install state. Do not delete
`tx-*` directories or the manifest manually if the scripts refuse—resolve the
reported path or restore the backup first.

With `--restore-r8169`, selection and `r8169` recovery are preflighted before
any installed file is removed. If the device is ambiguous, missing, has an
unexpected driver, or `r8169` is unavailable, nothing is removed. This path does
not run if the RTL8126 device is absent.

If the scripts are unavailable and the RTL8126 interface must return to `r8169`
immediately, as root:

```bash
PCI=$(
  for d in /sys/bus/pci/devices/*; do
    if [[ "$(<"$d/vendor")" == 0x10ec && "$(<"$d/device")" == 0x8126 ]]; then
      basename "$d"
    fi
  done
)
DEV="/sys/bus/pci/devices/$PCI"

# Register the recovery driver without unloading anything.
modprobe r8169

# Allow only r8169 to claim the device before detaching r8126.
printf 'r8169\n' > "$DEV/driver_override"

printf '%s\n' "$PCI" > /sys/bus/pci/drivers/r8126/unbind

# Bind explicitly if udev has not already done so.
[ -L "$DEV/driver" ] || printf '%s\n' "$PCI" > /sys/bus/pci/drivers/r8169/bind

# Verify, then clear the override only after confirming r8169.
DRIVER="$(basename "$(readlink -f "$DEV/driver" 2>/dev/null || echo none)")"
printf 'driver=%s\n' "$DRIVER"
if [ "$DRIVER" = "r8169" ]; then
    printf '\n' > "$DEV/driver_override"
else
    printf 'r8169 binding not verified; leaving driver_override=r8169\n' >&2
fi
```

If the device does not bind to `r8169`, the override remains `r8169`; use a
local console or another connection to inspect `dmesg`.

## 9. Things not to use for this fix

- `rmmod r8169`, `rmmod r8126`, or `modprobe -r` for either driver
- blacklisting `r8169`
- disabling TSO or other offloads as a substitute for the fix
- unmeasured `modprobe.d` options for buffers, ring sizes, or EEE
- NetworkManager profile or boot command-line changes
- Python `speedtest-cli` for comparisons

The tested configuration keeps all offloads enabled and both drivers loaded.
