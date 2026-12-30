"""Turn collected RTL8126 observations into evidence-backed findings."""

from __future__ import annotations

import re

from . import (
    STATUS_AVAILABLE,
    STATUS_PARTIAL,
    STATUS_UNAVAILABLE,
    STATUS_UNKNOWN,
)
from .collect import INTERFACE_ERROR_KEYS

_SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}


def _finding(
    *,
    rule_id: str,
    title: str,
    category: str,
    severity: str,
    evidence: list[str],
    explanation: str,
    confidence: str,
    status: str,
    next_step: str,
    adapter_id: str | None = None,
    interface_id: str | None = None,
    bottleneck: bool = False,
) -> dict:
    assert severity in _SEVERITY_ORDER, severity
    assert status in ("confirmed", "suspected"), status
    assert confidence in ("high", "medium", "low"), confidence
    return {
        "rule_id": rule_id,
        "title": title,
        "category": category,
        "severity": severity,
        "evidence": evidence,
        "explanation": explanation,
        "confidence": confidence,
        "status": status,
        "adapter_id": adapter_id,
        "interface_id": interface_id,
        "next_step": next_step,
        "suspected_bottleneck": bottleneck,
    }


def _max_mode_mbps(modes) -> int | None:
    if not isinstance(modes, list):
        return None
    values = []
    for mode in modes:
        match = re.match(r"^(\d+)base", str(mode), re.I)
        if match:
            values.append(int(match.group(1)))
    return max(values) if values else None


def _error_counter_summary(statistics: dict) -> dict[str, int]:
    if not isinstance(statistics, dict) or statistics.get("status") not in (
        STATUS_AVAILABLE,
        STATUS_PARTIAL,
    ):
        return {}
    values = statistics.get("values", {})
    result = {}
    for key in INTERFACE_ERROR_KEYS:
        value = values.get(key)
        if isinstance(value, int) and value > 0:
            result[key] = value
    return result


def interpret(report: dict) -> tuple[list[dict], dict]:
    findings: list[dict] = []
    add = findings.append
    adapters = report.get("adapters", [])
    interfaces = report.get("interfaces", [])
    interfaces_by_id = {item["id"]: item for item in interfaces}
    adapters_by_id = {item["id"]: item for item in adapters}
    detection = report.get("detection", {})

    if detection.get("status") != STATUS_AVAILABLE:
        add(
            _finding(
                rule_id="detection.unavailable",
                title="RTL8126 PCI/interface detection unavailable",
                category="system",
                severity="warning",
                evidence=[f"shared detection status: {detection.get('status')}", str(detection.get("reason") or "no reason reported")],
                explanation="The diagnostic could not use the repository's shared sysfs detection helpers, so hardware absence cannot be inferred.",
                confidence="high",
                status="confirmed",
                next_step="Verify bash and the bundled common.sh helper are present and readable, then rerun the diagnostic.",
            )
        )
    elif not adapters:
        add(
            _finding(
                rule_id="hardware.no_rtl8126",
                title="No Realtek RTL8126 PCI device detected",
                category="hardware",
                severity="warning",
                evidence=["No PCI device with vendor 0x10ec and device 0x8126 was discovered"],
                explanation="The diagnostic found no supported RTL8126 PCI function. This does not by itself explain an unrelated network problem.",
                confidence="high",
                status="confirmed",
                next_step="Confirm the adapter is visible with `lspci -nn` and check sysfs `/sys/bus/pci/devices`.",
            )
        )

    if len(adapters) > 1:
        add(
            _finding(
                rule_id="hardware.multiple_adapters",
                title="Multiple RTL8126 adapters detected",
                category="hardware",
                severity="info",
                evidence=[
                    f"Detected {len(adapters)} RTL8126 adapters: "
                    + ", ".join(item["id"] for item in adapters)
                ],
                explanation="Each adapter is reported separately; interface and driver state may differ between adapters. Existing repair helpers target one validated adapter at a time.",
                confidence="high",
                status="confirmed",
                next_step="Review each adapter entry and run any future repair with an explicit validated adapter selection.",
            )
        )

    # Driver and hardware findings.
    for adapter in adapters:
        aid = adapter["id"]
        aid_interfaces = [interfaces_by_id[i] for i in adapter.get("interface_ids", []) if i in interfaces_by_id]
        driver = adapter.get("driver", {})
        current = driver.get("current_driver")
        hardware = adapter.get("hardware", {})
        if not adapter.get("interface_ids"):
            add(
                _finding(
                    rule_id="driver.no_interface",
                    title="RTL8126 adapter has no discovered network interface",
                    category="driver",
                    severity="warning",
                    evidence=[f"{aid}: PCI IDs {adapter.get('pci', {}).get('vendor_id')}:{adapter.get('pci', {}).get('device_id')}; no owned interface in sysfs"],
                    explanation="An interface may be absent because no driver is bound, the driver failed to probe, or sysfs information is incomplete.",
                    confidence="medium",
                    status="confirmed",
                    next_step="Inspect kernel logs and `/sys/bus/pci/devices/<BDF>/net`; verify the expected driver module is available.",
                    adapter_id=aid,
                )
            )
        if current == "none":
            add(
                _finding(
                    rule_id="driver.unbound",
                    title="RTL8126 device has no bound driver",
                    category="driver",
                    severity="warning",
                    evidence=[f"{aid}: sysfs driver link is absent; interface_ids={adapter.get('interface_ids', [])}"],
                    explanation="A PCI function without a bound driver cannot pass traffic; this may be an intentional unbound state or a probe/load failure.",
                    confidence="high",
                    status="confirmed",
                    next_step="Check kernel logs and module availability; verify whether the device is intentionally unbound or failed to probe.",
                    adapter_id=aid,
                )
            )
        elif current == "r8169":
            add(
                _finding(
                    rule_id="driver.bound_to_r8169",
                    title="RTL8126 is bound to the in-tree r8169 driver",
                    category="driver",
                    severity="info",
                    evidence=[f"{aid}: current bound driver is r8169"],
                    explanation="r8169 is the normal in-tree driver and is not evidence of a fault by itself. Only symptoms such as TX timeouts, watchdog resets, link errors, or measured throughput collapse justify investigating driver alternatives.",
                    confidence="low",
                    status="suspected",
                    next_step="Correlate with kernel-log events and a controlled baseline before considering any driver change.",
                    adapter_id=aid,
                )
            )
        elif current not in ("r8126", "r8169", "none", STATUS_UNKNOWN, STATUS_UNAVAILABLE):
            add(
                _finding(
                    rule_id="driver.unexpected",
                    title="RTL8126 is bound to an unexpected driver",
                    category="driver",
                    severity="warning",
                    evidence=[f"{aid}: bound driver={current}; expected r8126 or r8169"],
                    explanation="An unexpected driver binding can indicate an intentional override or a device-management conflict.",
                    confidence="medium",
                    status="confirmed",
                    next_step="Identify who bound the driver (`driverctl`, udev rules, kernel command line, or manual override) before changing anything.",
                    adapter_id=aid,
                )
            )
        pcie = adapter.get("pci", {}).get("pcie_link", {})
        if pcie.get("status") == STATUS_AVAILABLE:
            cur_speed = pcie.get("current_speed")
            max_speed = pcie.get("max_speed")
            cur_width = pcie.get("current_width")
            max_width = pcie.get("max_width")
            width_lower = (
                isinstance(cur_width, int) and isinstance(max_width, int)
                and cur_width < max_width
            ) or (
                str(cur_width).isdigit() and str(max_width).isdigit()
                and int(cur_width) < int(max_width)
            )
            speed_lower = (
                cur_speed not in (STATUS_UNAVAILABLE, STATUS_UNKNOWN, None)
                and max_speed not in (STATUS_UNAVAILABLE, STATUS_UNKNOWN, None)
                and str(cur_speed).strip().lower() != str(max_speed).strip().lower()
            )
            if width_lower or speed_lower:
                add(
                    _finding(
                        rule_id="pcie.link_below_max",
                        title="PCIe link is trained below the adapter's maximum link capability",
                        category="hardware",
                        severity="info",
                        evidence=[
                            f"{aid}: current={cur_speed} x{cur_width}; maximum={max_speed} x{max_width}"
                        ],
                        explanation="A lower-than-maximum PCIe link can be caused by platform lane allocation, power management, slot wiring, or a marginal connection. It is not proof of an RTL8126 defect and may be normal for the platform.",
                        confidence="medium",
                        status="suspected",
                        next_step="Inspect `lspci -vv` link capability/status for this function and confirm platform slot/ASPM behavior before treating it as a bottleneck.",
                        adapter_id=aid,
                        bottleneck=True,
                    )
                )

    # Per-interface link, NIC, qdisc and log findings.
    for iface in interfaces:
        if not iface.get("is_rtl8126"):
            continue
        iid = iface["id"]
        aid = iface.get("adapter_id")
        link = iface.get("link", {})
        oper = iface.get("operational", {})
        carrier = oper.get("carrier")
        operstate = oper.get("operstate")
        if carrier is False or operstate in ("down", "lowerlayerdown", "notpresent"):
            add(
                _finding(
                    rule_id="link.carrier_unavailable",
                    title="RTL8126 interface has no carrier",
                    category="link",
                    severity="warning",
                    evidence=[f"{iid}: operstate={operstate}, carrier={carrier}"],
                    explanation="The interface exists but the physical link is not reported up. This can be a cable, switch port, power-saving, or link-partner issue and does not by itself identify a driver defect.",
                    confidence="high",
                    status="confirmed",
                    next_step="Check cable, switch port, link partner, and `ethtool` output; verify the interface is administratively up.",
                    adapter_id=aid,
                    interface_id=iid,
                )
            )
        eth_status = link.get("ethtool_status", STATUS_UNAVAILABLE)
        if eth_status == STATUS_AVAILABLE:
            autoneg = str(link.get("autoneg", "")).lower()
            speed = link.get("speed_mbps")
            if autoneg == "off":
                add(
                    _finding(
                        rule_id="link.autonegotiation_disabled",
                        title="Link autonegotiation is disabled or forced",
                        category="link",
                        severity="warning",
                        evidence=[
                            f"{iid}: auto-negotiation={link.get('autoneg')}, speed={link.get('speed_text')}, duplex={link.get('duplex')}"
                        ],
                        explanation="Forced speed/duplex disables autonegotiation and can cause link instability or a mismatch with a partner; it may also be intentional switch configuration.",
                        confidence="high",
                        status="confirmed",
                        next_step="Confirm whether forced speed/duplex is intended on both ends, otherwise enable autonegotiation on the switch and host.",
                        adapter_id=aid,
                        interface_id=iid,
                        bottleneck=True,
                    )
                )
            if isinstance(speed, int) and carrier is not False:
                supported_max = _max_mode_mbps(link.get("supported_link_modes"))
                partner = link.get("link_partner", {})
                partner_max = _max_mode_mbps(partner.get("advertised_link_modes"))
                common_max = None
                if supported_max and partner_max:
                    common_max = min(supported_max, partner_max)
                elif supported_max:
                    common_max = supported_max
                elif partner_max:
                    common_max = partner_max
                if common_max and speed < common_max:
                    add(
                        _finding(
                            rule_id="link.negotiated_speed_below_capability",
                            title="Negotiated link speed is below advertised capability",
                            category="link",
                            severity="warning",
                            evidence=[
                                f"{iid}: negotiated={speed} Mb/s, supported_max={supported_max or 'UNKNOWN'} Mb/s, partner_max={partner_max or 'UNKNOWN'} Mb/s"
                            ],
                            explanation="The link trained below the highest mutually advertised rate. Cable quality, switch port configuration, autonegotiation, or partner capabilities may explain this; it is not proof of a NIC defect.",
                            confidence="medium",
                            status="confirmed",
                            next_step="Verify switch port speed/autonegotiation and cabling, then confirm the negotiated mode with `ethtool <interface>`.",
                            adapter_id=aid,
                            interface_id=iid,
                            bottleneck=True,
                        )
                    )
                elif speed < 1000:
                    add(
                        _finding(
                            rule_id="link.low_negotiated_speed",
                            title="Negotiated link speed is below 1 Gbps",
                            category="link",
                            severity="warning",
                            evidence=[f"{iid}: negotiated={speed} Mb/s; capped link throughput"],
                            explanation="A 100 Mb/s or 10 Mb/s link substantially caps physical capacity. Available link-mode details were insufficient to prove a higher common capability.",
                            confidence="medium",
                            status="confirmed",
                            next_step="Check cable category, switch port speed, and autonegotiation settings; confirm with `ethtool <interface>`.",
                            adapter_id=aid,
                            interface_id=iid,
                            bottleneck=True,
                        )
                    )
            elif str(link.get("link_detected")).lower() == "true" and not isinstance(speed, int):
                add(
                    _finding(
                        rule_id="link.speed_unknown",
                        title="Link is detected but negotiated speed is unavailable",
                        category="link",
                        severity="info",
                        evidence=[f"{iid}: ethtool link detected, speed={link.get('speed_text')}"],
                        explanation="The link reports up but no numeric speed was parsed; this may be limited by the driver or ethtool output.",
                        confidence="low",
                        status="suspected",
                        next_step="Inspect `ethtool <interface>` directly and verify the interface is a supported RTL8126 function.",
                        adapter_id=aid,
                        interface_id=iid,
                    )
                )

        error_summary = _error_counter_summary(iface.get("statistics", {}))
        if error_summary:
            add(
                _finding(
                    rule_id="link.errors_or_drops",
                    title="Non-zero interface errors or dropped packets observed",
                    category="link",
                    severity="warning",
                    evidence=[
                        f"{iid}: " + ", ".join(f"{k}={v}" for k, v in sorted(error_summary.items()))
                    ],
                    explanation="Cumulative error/drop counters alone do not identify the cause: cable/link problems, ring pressure, offloads, or driver bugs can all contribute. Compare counters over time and workload.",
                    confidence="medium",
                    status="confirmed",
                    next_step="Record a counter delta during reproducible traffic and compare with switch-side counters and `ethtool -S`.",
                    adapter_id=aid,
                    interface_id=iid,
                    bottleneck=True,
                )
            )

        # Queue and NIC consistency.
        nic = iface.get("nic", {})
        queues = nic.get("queues", {})
        if queues.get("status") == STATUS_AVAILABLE:
            rx_q = queues.get("rx")
            tx_q = queues.get("tx")
            ctx = f"{iid}: rx_queues={rx_q}, tx_queues={tx_q}"
            if rx_q == 0 or tx_q == 0:
                add(
                    _finding(
                        rule_id="nic.queue_configuration",
                        title="Zero RX or TX queues reported",
                        category="nic",
                        severity="warning",
                        evidence=[ctx],
                        explanation="A usable network interface normally exposes at least one RX and TX queue; zero may indicate incomplete driver initialization or malformed sysfs.",
                        confidence="high",
                        status="confirmed",
                        next_step="Inspect driver probe logs and sysfs `/sys/class/net/<interface>/queues`.",
                        adapter_id=aid,
                        interface_id=iid,
                        bottleneck=True,
                    )
                )
            if isinstance(rx_q, int) and isinstance(tx_q, int) and rx_q != tx_q:
                add(
                    _finding(
                        rule_id="nic.rx_tx_queue_mismatch",
                        title="RX and TX queue counts differ",
                        category="nic",
                        severity="info",
                        evidence=[ctx],
                        explanation="Asymmetric RX/TX queue counts can be intentional, but differences may matter for RSS/IRQ distribution and queue-to-queue workloads.",
                        confidence="low",
                        status="suspected",
                        next_step="Compare queue and channel settings with `ethtool -l <interface>` and verify the driver's supported topology.",
                        adapter_id=aid,
                        interface_id=iid,
                    )
                )
            if isinstance(tx_q, int) and tx_q <= 1:
                add(
                    _finding(
                        rule_id="nic.single_queue",
                        title="Single TX queue may limit multi-flow throughput",
                        category="nic",
                        severity="info",
                        evidence=[f"{iid}: tx_queues={tx_q}; rx_queues={rx_q}"],
                        explanation="One TX queue may serialize concurrent flows and concentrate interrupts on one CPU. This is not a fault and may be expected on some configurations or hardware revisions.",
                        confidence="medium",
                        status="suspected",
                        next_step="If throughput collapses under concurrent flows, verify channel count support (`ethtool -l`) and CPU/interrupt distribution before changing queue settings.",
                        adapter_id=aid,
                        interface_id=iid,
                        bottleneck=True,
                    )
                )
        channels = nic.get("channels", {})
        if channels.get("status") == STATUS_AVAILABLE and queues.get("status") == STATUS_AVAILABLE:
            current = channels.get("current", {})
            rx_q = queues.get("rx")
            tx_q = queues.get("tx")
            ch_rx = current.get("rx")
            ch_tx = current.get("tx")
            if isinstance(ch_rx, int) and isinstance(ch_tx, int) and isinstance(rx_q, int) and isinstance(tx_q, int):
                if (ch_rx, ch_tx) != (rx_q, tx_q):
                    add(
                        _finding(
                            rule_id="nic.channel_queue_mismatch",
                            title="ethtool channel counts do not match sysfs queue counts",
                            category="nic",
                            severity="warning",
                            evidence=[f"{iid}: channels rx={ch_rx},tx={ch_tx}; sysfs queues rx={rx_q},tx={tx_q}"],
                            explanation="Channel and queue views disagree, which may indicate a driver reporting quirk or that combined channels are being counted differently.",
                            confidence="medium",
                            status="confirmed",
                            next_step="Inspect full `ethtool -l <interface>` output and verify queue directories under `/sys/class/net/<interface>/queues`.",
                            adapter_id=aid,
                            interface_id=iid,
                        )
                    )

        # Qdisc findings.
        qdisc = iface.get("qdisc", {})
        if qdisc.get("status") == STATUS_AVAILABLE:
            root_kind = qdisc.get("root_kind")
            root_handle = qdisc.get("root_handle")
            leaf_kind = qdisc.get("leaf_kind")
            leaf_count = qdisc.get("leaf_count")
            params = str(qdisc.get("leaf_parameters", ""))
            tokens = set(params.split())
            matches_desired = bool(qdisc.get("matches_desired"))
            matches_normal = bool(qdisc.get("matches_normal_boot"))
            matches_recoverable = bool(qdisc.get("matches_recoverable_mq1"))
            if not (matches_desired or matches_normal or matches_recoverable):
                evidence = [
                    f"{iid}: root={root_kind} {root_handle}; leaves={leaf_count}; leaf={leaf_kind} {qdisc.get('leaf_handle')} parent={qdisc.get('leaf_parent')}",
                    f"{iid}: leaf parameters={params or '(none)'}",
                ]
                if leaf_kind == "fq" and "maxrate" in tokens:
                    add(
                        _finding(
                            rule_id="qdisc.fq_maxrate",
                            title="fq qdisc has an explicit maxrate cap",
                            category="qdisc",
                            severity="warning",
                            evidence=evidence,
                            explanation="An fq maxrate setting can cap pacing/throughput below link capacity. It may be deliberate policy; it is not a driver defect.",
                            confidence="high",
                            status="confirmed",
                            next_step="Confirm whether maxrate is intentional (`tc qdisc show`); remove or adjust only as a controlled experiment if it conflicts with expected throughput.",
                            adapter_id=aid,
                            interface_id=iid,
                            bottleneck=True,
                        )
                    )
                if leaf_kind == "fq" and "nopacing" in tokens:
                    add(
                        _finding(
                            rule_id="qdisc.fq_pacing_disabled",
                            title="fq qdisc has pacing disabled",
                            category="qdisc",
                            severity="warning",
                            evidence=evidence,
                            explanation="With nopacing, fq does not use TCP pacing information as intended by the tested configuration.",
                            confidence="high",
                            status="confirmed",
                            next_step="Inspect the exact qdisc options with `tc -s -d qdisc show dev <interface>` before changing anything.",
                            adapter_id=aid,
                            interface_id=iid,
                            bottleneck=True,
                        )
                    )
                if root_kind == "mq" and root_handle == "1:":
                    add(
                        _finding(
                            rule_id="qdisc.unsupported_mq1_topology",
                            title="mq 1: qdisc hierarchy/parameters are outside tested states",
                            category="qdisc",
                            severity="warning",
                            evidence=evidence,
                            explanation="The root is mq 1:, but the leaf/topology or parameters do not match the exact validated fq, normal-boot, or recoverable fq_codel states. Custom qdiscs are not inherently broken, but automatic repair assumptions would not apply.",
                            confidence="high",
                            status="confirmed",
                            next_step="Inspect full `tc -s -d qdisc show dev <interface>` and decide whether this custom topology is intentional.",
                            adapter_id=aid,
                            interface_id=iid,
                            bottleneck=True,
                        )
                    )
                elif not matches_normal and leaf_kind in ("pfifo_fast", "pfifo", "bfifo", "sfq", "fq_codel"):
                    add(
                        _finding(
                            rule_id="qdisc.nonstandard_topology",
                            title="Qdisc topology differs from the tested boot/fix layouts",
                            category="qdisc",
                            severity="info",
                            evidence=evidence,
                            explanation="A different qdisc may be intentionally configured by the distribution or administrator; no problem is assumed from the difference alone.",
                            confidence="low",
                            status="suspected",
                            next_step="Document the intended qdisc policy and inspect `tc -s -d qdisc show dev <interface>` before changing it.",
                            adapter_id=aid,
                            interface_id=iid,
                            bottleneck=True,
                        )
                    )

        # Kernel log events attached to this interface.
        per_iface_log = report.get("kernel_log", {}).get("per_interface", {})
        counts = per_iface_log.get(iid, {})
        if counts:
            _add_log_findings(add, counts, adapter_id=aid, interface_id=iid)

    # Global kernel log events not attributable to a discovered interface.
    per_iface_log = report.get("kernel_log", {}).get("per_interface", {})
    totals = report.get("kernel_log", {}).get("events", {})
    attached = {key: 0 for key in totals}
    for counts in per_iface_log.values():
        for key, value in counts.items():
            attached[key] = attached.get(key, 0) + value
    remaining = {
        key: int(value) - attached.get(key, 0)
        for key, value in totals.items()
        if isinstance(value, int) and value - attached.get(key, 0) > 0
    }
    if remaining:
        _add_log_findings(add, remaining, adapter_id=None, interface_id=None)

    # TCP findings.
    tcp = report.get("tcp", {})
    current_cc = tcp.get("congestion_control")
    available = tcp.get("available_algorithms")
    if isinstance(available, list) and current_cc not in (None, STATUS_UNAVAILABLE):
        if current_cc not in available:
            add(
                _finding(
                    rule_id="tcp.congestion_control_inconsistent",
                    title="Active congestion-control algorithm is not in the kernel's available list",
                    category="tcp",
                    severity="warning",
                    evidence=[
                        f"current={current_cc}",
                        f"available={', '.join(available) if available else '(empty)'}",
                    ],
                    explanation="The runtime value and available-algorithm list disagree, which may indicate a transient kernel/module state or an incomplete sysctl read.",
                    confidence="medium",
                    status="confirmed",
                    next_step="Re-read `/proc/sys/net/ipv4/tcp_available_congestion_control` and `/proc/sys/net/ipv4/tcp_congestion_control` and inspect module loading.",
                )
            )
    bbr = tcp.get("bbr", {})
    bbr_status = bbr.get("status", STATUS_UNKNOWN)
    if current_cc == "bbr":
        if bbr_status == STATUS_UNAVAILABLE:
            add(
                _finding(
                    rule_id="tcp.bbr_selected_but_unavailable",
                    title="BBR is active but its module/support was not detected",
                    category="tcp",
                    severity="warning",
                    evidence=[
                        f"current={current_cc}; bbr_support={bbr_status}; loaded={bbr.get('loaded')}; listed={bbr.get('listed_in_available_algorithms')}"
                    ],
                    explanation="BBR is currently selected, so diagnostic visibility into tcp_bbr is incomplete or the algorithm is built into the kernel without modinfo metadata.",
                    confidence="medium",
                    status="suspected",
                    next_step="Check `lsmod`/sysfs `/sys/module/tcp_bbr` and `/proc/sys/net/ipv4/tcp_available_congestion_control` directly.",
                )
            )
        elif bbr_status == STATUS_UNKNOWN:
            add(
                _finding(
                    rule_id="tcp.bbr_status_unknown",
                    title="BBR is active but support metadata is inconclusive",
                    category="tcp",
                    severity="info",
                    evidence=[f"bbr_support={bbr_status}; reason={bbr.get('reason')}"],
                    explanation="The active algorithm is BBR, but module metadata and the available list were insufficient to verify its loading model.",
                    confidence="low",
                    status="suspected",
                    next_step="Inspect `modinfo tcp_bbr`, `lsmod`, and `/sys/module/tcp_bbr` if BBR persistence matters.",
                )
            )
    elif current_cc not in (None, STATUS_UNAVAILABLE):
        if bbr_status == STATUS_AVAILABLE:
            add(
                _finding(
                    rule_id="tcp.bbr_available_not_active",
                    title="BBR is available but another congestion-control algorithm is active",
                    category="tcp",
                    severity="info",
                    evidence=[
                        f"current={current_cc}; bbr_support={bbr_status}; loaded={bbr.get('loaded')}"
                    ],
                    explanation="BBR availability does not make it universally optimal. This is only a candidate experiment if measurements show congestion-window collapse or related symptoms; it is not a defect by itself.",
                    confidence="low",
                    status="suspected",
                    next_step="Do not change it blindly; establish a controlled baseline first and consider a reversible A/B comparison only if symptoms warrant it.",
                )
            )
        elif bbr_status == STATUS_UNAVAILABLE:
            add(
                _finding(
                    rule_id="tcp.bbr_unavailable",
                    title="BBR support is not available",
                    category="tcp",
                    severity="info",
                    evidence=[
                        f"current={current_cc}; bbr_support={bbr_status}; module={bbr.get('module', {}).get('status')}; listed={bbr.get('listed_in_available_algorithms')}; loaded={bbr.get('loaded')}"
                    ],
                    explanation="Missing BBR support means BBR cannot be selected, but it is not evidence of a fault unless BBR is an intended requirement or experiment.",
                    confidence="medium",
                    status="confirmed",
                    next_step="If BBR is explicitly desired, verify tcp_bbr module availability and sysctl support; otherwise no action is required.",
                )
            )

    # NetworkManager and routing findings.
    network = report.get("network", {})
    nm_devices = network.get("devices", {})
    rtl_interfaces = [item for item in interfaces if item.get("is_rtl8126")]
    if nm_devices.get("status") == STATUS_AVAILABLE:
        rows_by_iid: dict[str, list[dict]] = {}
        for row in nm_devices.get("devices", []):
            if row.get("interface_id"):
                rows_by_iid.setdefault(row["interface_id"], []).append(row)
        for iface in rtl_interfaces:
            iid = iface["id"]
            rows = rows_by_iid.get(iid, [])
            active_rows = [row for row in rows if str(row.get("state", "")).lower().startswith("connected")]
            if len(active_rows) > 1:
                add(
                    _finding(
                        rule_id="network.nm_profile_conflict",
                        title="Multiple active NetworkManager connections reported for one interface",
                        category="network",
                        severity="warning",
                        evidence=[
                            f"{iid}: active connection tokens="
                            + ", ".join(str(row.get("connection")) for row in active_rows)
                        ],
                        explanation="Multiple active connections on one interface can reflect a profile conflict or overlapping dispatcher state.",
                        confidence="medium",
                        status="confirmed",
                        next_step="Inspect `nmcli -f NAME,DEVICE,TYPE connection show --active` and device state without exposing credentials.",
                        interface_id=iid,
                        adapter_id=iface.get("adapter_id"),
                    )
                )
            carrier = iface.get("operational", {}).get("carrier")
            if carrier is True and rows:
                states = [str(row.get("state")) for row in rows]
                if not active_rows:
                    add(
                        _finding(
                            rule_id="network.manager_state_mismatch",
                            title="Carrier is up but NetworkManager does not report a connected state",
                            category="network",
                            severity="warning",
                            evidence=[f"{iid}: carrier=true; NetworkManager states={states}"],
                            explanation="A physical carrier with no NetworkManager connected state may indicate an unmanaged device, profile failure, or association/authentication problem rather than a driver fault.",
                            confidence="medium",
                            status="suspected",
                            next_step="Inspect `nmcli device status` and the relevant connection profile logs; verify the interface is meant to be managed by NetworkManager.",
                            interface_id=iid,
                            adapter_id=iface.get("adapter_id"),
                        )
                    )
    routes_info = network.get("default_routes", {})
    if routes_info.get("status") == STATUS_AVAILABLE:
        routes = routes_info.get("default_routes", [])
        rtl_up = [
            item for item in rtl_interfaces
            if item.get("operational", {}).get("carrier") is True
        ]
        rtl_ids = {item["id"] for item in rtl_up}
        if rtl_up and not routes:
            add(
                _finding(
                    rule_id="network.no_default_route",
                    title="No default route detected while an RTL8126 interface has carrier",
                    category="network",
                    severity="warning",
                    evidence=[
                        f"RTL8126 carrier-up interfaces={sorted(rtl_ids)}; default routes=(none)"
                    ],
                    explanation="Without a default route, traffic to arbitrary destinations cannot leave through the adapter even if the link is up.",
                    confidence="medium",
                    status="confirmed",
                    next_step="Inspect `ip route` (IPv4/IPv6) and the NetworkManager IPv4/IPv6 gateway configuration.",
                    interface_id=sorted(rtl_ids)[0],
                    bottleneck=True,
                )
            )
        elif rtl_up and routes:
            via_rtl = [route for route in routes if route.get("interface_id") in rtl_ids]
            if not via_rtl:
                add(
                    _finding(
                        rule_id="network.default_route_not_via_rtl8126",
                        title="Default route does not use the carrier-up RTL8126 interface",
                        category="network",
                        severity="warning",
                        evidence=[
                            f"RTL8126 carrier-up interfaces={sorted(rtl_ids)}",
                            "default routes=" + ", ".join(
                                f"{route.get('family')}:{route.get('interface')}:metric={route.get('metric')}"
                                for route in routes
                            ),
                        ],
                        explanation="A carrier-up RTL8126 adapter may be intentionally LAN-only or secondary, but if it is expected to carry WAN traffic this indicates a routing/metric/profile selection problem.",
                        confidence="medium",
                        status="suspected",
                        next_step="Confirm intended interface roles and inspect route metrics and NetworkManager connection priorities; do not change routing until intent is clear.",
                        interface_id=sorted(rtl_ids)[0],
                        bottleneck=True,
                    )
                )
            for family in ("ipv4", "ipv6"):
                fam_routes = [route for route in routes if route.get("family") == family]
                metrics: dict[int, set] = {}
                for route in fam_routes:
                    metric = route.get("metric")
                    if isinstance(metric, int):
                        metrics.setdefault(metric, set()).add(route.get("interface_id"))
                for metric, iface_set in sorted(metrics.items()):
                    if len(iface_set) > 1:
                        add(
                            _finding(
                                rule_id="network.equal_metric_default_routes",
                                title="Multiple default routes share the same metric",
                                category="network",
                                severity="warning",
                                evidence=[f"{family}: metric={metric}; interfaces={sorted(str(x) for x in iface_set)}"],
                                explanation="Equal-metric defaults can cause ECMP or nondeterministic interface selection depending on route installation order and policy rules.",
                                confidence="medium",
                                status="confirmed",
                                next_step="Inspect `ip -4 route show default` and `ip -6 route show default`; verify whether equal metrics are intentional.",
                                bottleneck=True,
                            )
                        )
            rtl_routes = [route for route in routes if route.get("interface_id") in rtl_ids]
            numeric_routes = [route for route in routes if isinstance(route.get("metric"), int)]
            rtl_numeric = [route for route in rtl_routes if isinstance(route.get("metric"), int)]
            if rtl_numeric and numeric_routes:
                min_all = min(route["metric"] for route in numeric_routes)
                min_rtl = min(route["metric"] for route in rtl_numeric)
                if min_rtl > min_all:
                    add(
                        _finding(
                            rule_id="network.rtl_route_higher_metric",
                            title="RTL8126 default route has a higher metric than another default route",
                            category="network",
                            severity="info",
                            evidence=[
                                f"lowest default metric={min_all}; lowest RTL8126 default metric={min_rtl}"
                            ],
                            explanation="The operating system prefers the lower-metric default route. This may be intentional policy or an interface-selection problem if RTL8126 is meant to be primary.",
                            confidence="medium",
                            status="suspected",
                            next_step="Verify intended default-interface selection and route metrics in NetworkManager and routing policy.",
                            interface_id=sorted(rtl_ids)[0],
                            bottleneck=True,
                        )
                    )

    # System findings.
    distro = report.get("system", {}).get("distribution", {})
    if distro.get("status") != STATUS_AVAILABLE or distro.get("support") == STATUS_UNKNOWN:
        add(
            _finding(
                rule_id="system.distribution_unknown",
                title="Linux distribution could not be identified",
                category="system",
                severity="info",
                evidence=[
                    f"os-release status={distro.get('status')}; support={distro.get('support')}; reason={distro.get('reason')}"
                ],
                explanation="Diagnostics still use kernel/sysfs/tool availability, but distribution-specific package/tool assumptions cannot be verified.",
                confidence="medium",
                status="confirmed",
                next_step="Confirm `/etc/os-release` exists and is readable; continue using available generic diagnostics otherwise.",
            )
        )

    findings.sort(
        key=lambda item: (
            _SEVERITY_ORDER.get(item["severity"], 99),
            item.get("category", ""),
            item.get("rule_id", ""),
            item.get("adapter_id") or "",
            item.get("interface_id") or "",
        )
    )
    severity_counts = {"critical": 0, "warning": 0, "info": 0}
    for item in findings:
        severity_counts[item["severity"]] += 1
    bottlenecks = [
        {
            "rule_id": item["rule_id"],
            "severity": item["severity"],
            "confidence": item["confidence"],
            "status": item["status"],
            "summary": item["title"],
        }
        for item in findings
        if item.get("suspected_bottleneck")
    ]
    next_steps = []
    for item in findings:
        step = item["next_step"]
        if step and step not in next_steps:
            next_steps.append(step)
    assessment = {
        "summary": {
            "rtl8126_adapters": len(adapters),
            "interfaces": len(interfaces),
            "findings_total": len(findings),
            "severity_counts": severity_counts,
            "confirmed_count": sum(1 for item in findings if item["status"] == "confirmed"),
            "suspected_count": sum(1 for item in findings if item["status"] == "suspected"),
        },
        "suspected_bottlenecks": bottlenecks,
        "recommended_next_steps": next_steps[:12],
        "measurements": report.get("measurements", {}),
    }
    return findings, assessment


def _add_log_findings(add, counts: dict, *, adapter_id, interface_id) -> None:
    suffix = f" on {interface_id}" if interface_id else ""
    if counts.get("netdev_watchdog", 0) or counts.get("tx_timeout", 0):
        add(
            _finding(
                rule_id="log.tx_timeout_or_watchdog",
                title=f"TX timeout / NETDEV watchdog events observed{suffix}",
                category="driver",
                severity="warning",
                evidence=[
                    f"netdev_watchdog={counts.get('netdev_watchdog', 0)}, tx_timeout={counts.get('tx_timeout', 0)}"
                ],
                explanation="Kernel TX timeout/watchdog events indicate transmit progress stalled. They can result from driver/queue handling, link/power issues, or offload interactions; the event itself does not identify the root cause.",
                confidence="medium",
                status="confirmed",
                next_step="Capture the surrounding kernel log window and correlate with link, qdisc, and a controlled traffic baseline before changing drivers or settings.",
                adapter_id=adapter_id,
                interface_id=interface_id,
                bottleneck=True,
            )
        )
    if counts.get("rtl_rxtx_empty_cond", 0):
        add(
            _finding(
                rule_id="log.rtl_rxtx_empty_cond",
                title=f"rtl_rxtx_empty_cond events observed{suffix}",
                category="driver",
                severity="warning",
                evidence=[f"rtl_rxtx_empty_cond={counts.get('rtl_rxtx_empty_cond', 0)}"],
                explanation="FIFO-empty timeout messages have been observed with r8169 TX handling on RTL8126 hardware in the documented case study, but correlation with driver version and symptoms is still required.",
                confidence="medium",
                status="confirmed",
                next_step="Correlate with the bound driver, firmware, link state, and a reproducible traffic workload; do not switch drivers based on the message alone.",
                adapter_id=adapter_id,
                interface_id=interface_id,
                bottleneck=True,
            )
        )
    if counts.get("driver_reset", 0):
        add(
            _finding(
                rule_id="log.driver_reset",
                title=f"Driver reset/reinitialization messages observed{suffix}",
                category="driver",
                severity="warning",
                evidence=[f"driver_reset={counts.get('driver_reset', 0)}"],
                explanation="Reset messages may reflect recovery from a previous timeout or link/power event; inspect surrounding context rather than treating each reset as an independent cause.",
                confidence="medium",
                status="confirmed",
                next_step="Review the full kernel-log window around the reset timestamps and check for preceding watchdog, PCIe, or link events.",
                adapter_id=adapter_id,
                interface_id=interface_id,
                bottleneck=True,
            )
        )
