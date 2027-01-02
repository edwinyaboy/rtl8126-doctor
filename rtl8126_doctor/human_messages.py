"""Plain-language wording for human-facing reports.

The JSON reports keep their existing technical fields for scripts and support
work. The default terminal reports use these short messages so an ordinary
user can understand what was found and what to do next.
"""

from __future__ import annotations

import re


FINDING_MESSAGES: dict[str, dict[str, str]] = {
    "detection.unavailable": {
        "title": "The adapter check could not run",
        "meaning": "The tool could not read the information it needs to find your RTL8126 adapter.",
        "action": "Reinstall the project files. If it still fails, share the full report.",
    },
    "hardware.no_rtl8126": {
        "title": "No RTL8126 adapter found",
        "meaning": "This computer does not appear to have a Realtek RTL8126 network adapter.",
        "action": "If you expected one, check that it is installed and recognised by the system.",
    },
    "hardware.multiple_adapters": {
        "title": "More than one RTL8126 adapter found",
        "meaning": "This computer has more than one RTL8126 network adapter, and all of them were checked.",
        "action": "When trying a repair, choose the adapter you actually want to fix.",
    },
    "driver.no_interface": {
        "title": "The adapter has no network interface",
        "meaning": "The RTL8126 adapter was found, but it has not created a normal network connection.",
        "action": "Restart the computer. If it still does not appear, share the full report.",
    },
    "driver.unbound": {
        "title": "The adapter has no driver",
        "meaning": "The RTL8126 adapter is present, but no Linux driver is controlling it yet.",
        "action": "Restart the computer. If it still fails, reinstall the network driver.",
    },
    "driver.bound_to_r8169": {
        "title": "Using the built-in r8169 driver",
        "meaning": "The adapter is using Linux's built-in r8169 driver. This is normal and not a fault by itself.",
        "action": "Only change the driver if you also see timeouts, resets or speed problems.",
    },
    "driver.unexpected": {
        "title": "An unexpected driver is in use",
        "meaning": "The adapter is controlled by a driver that is not the normal built-in or Realtek vendor driver.",
        "action": "If networking works, keep it. Otherwise ask for help before changing it.",
    },
    "pcie.link_below_max": {
        "title": "The PCIe connection is slower than the adapter supports",
        "meaning": "The adapter's connection to the motherboard is running at a lower speed or width than its maximum. This can sometimes limit performance.",
        "action": "Usually set by the motherboard or power settings. Ignore unless speed is poor.",
    },
    "link.carrier_unavailable": {
        "title": "No link to the network",
        "meaning": "The adapter is not detecting an active connection to a router or switch.",
        "action": "Check the cable, router port and that the network interface is enabled.",
    },
    "link.autonegotiation_disabled": {
        "title": "Automatic link negotiation is turned off",
        "meaning": "The link speed is fixed manually instead of being chosen automatically with the router or switch.",
        "action": "If not set on purpose, turn it back on. The repair option can do this.",
    },
    "link.negotiated_speed_below_capability": {
        "title": "Connected slower than the adapter and router support",
        "meaning": "The network link is running at a lower speed than both ends are capable of using.",
        "action": "Check the cable and router port, and turn automatic negotiation on.",
    },
    "link.low_negotiated_speed": {
        "title": "Link speed is below 1 Gbps",
        "meaning": "The adapter is connected at less than 1 gigabit per second.",
        "action": "Use a suitable cable and check that the router port supports 1 Gbps.",
    },
    "link.speed_unknown": {
        "title": "The link speed could not be read",
        "meaning": "The adapter has a connection, but the tool could not read its current speed.",
        "action": "If the connection works, ignore this. Otherwise share the full report.",
    },
    "link.errors_or_drops": {
        "title": "Errors or dropped packets were seen",
        "meaning": "The adapter has recorded some network errors or dropped packets.",
        "action": "If you notice slowdowns or disconnects, check the cable and router port.",
    },
    "nic.queue_configuration": {
        "title": "The adapter reports missing queues",
        "meaning": "The adapter is not reporting its normal receive or transmit queues, so network data may not flow correctly.",
        "action": "Restart the computer. If the problem continues, share the full report.",
    },
    "nic.rx_tx_queue_mismatch": {
        "title": "Receive and transmit queue counts differ",
        "meaning": "The adapter reports different numbers of receive and transmit queues.",
        "action": "This is usually harmless. Mention it if you ask for support.",
    },
    "nic.single_queue": {
        "title": "Only one transmit queue is in use",
        "meaning": "The adapter is using a single transmit queue. This can limit speed when several connections run at once.",
        "action": "Only investigate if you see slowdowns with several connections at once.",
    },
    "nic.channel_queue_mismatch": {
        "title": "Channel settings do not match the queues",
        "meaning": "The adapter's channel settings do not match the queues reported by the system.",
        "action": "This is usually a driver detail. Share the full report if performance is poor.",
    },
    "qdisc.fq_maxrate": {
        "title": "A speed cap is set on the network queue",
        "meaning": "A software speed limit (maxrate) is set on the adapter's queue rule and may be limiting throughput.",
        "action": "If you did not set this on purpose, it can be removed as a controlled change.",
    },
    "qdisc.fq_pacing_disabled": {
        "title": "Network pacing is disabled in the queue rule",
        "meaning": "The current queue rule has pacing turned off.",
        "action": "If not set on purpose, the tool can try the standard pacing option.",
    },
    "qdisc.unsupported_mq1_topology": {
        "title": "A custom queue layout is in use",
        "meaning": "The adapter's queue layout is not one of the standard layouts the repair tool knows how to change and restore safely.",
        "action": "If networking is fine, leave it. Otherwise share the full report first.",
    },
    "qdisc.nonstandard_topology": {
        "title": "A non-standard queue layout is in use",
        "meaning": "The adapter's queue setup differs from the standard Linux layouts.",
        "action": "If networking works, no action is needed.",
    },
    "tcp.congestion_control_inconsistent": {
        "title": "The TCP congestion setting does not match the kernel",
        "meaning": "The active TCP congestion-control setting is not listed as available by the kernel.",
        "action": "Restart the computer. If the problem continues, share the full report.",
    },
    "tcp.bbr_selected_but_unavailable": {
        "title": "BBR is selected but not available",
        "meaning": "The system is set to use the BBR congestion-control algorithm, but its support was not detected.",
        "action": "Switch back to the default or install the BBR module first.",
    },
    "tcp.bbr_status_unknown": {
        "title": "BBR support could not be confirmed",
        "meaning": "BBR is the active congestion-control algorithm, but the tool could not fully confirm that it is supported.",
        "action": "If the network works, this is usually harmless.",
    },
    "tcp.bbr_available_not_active": {
        "title": "BBR is available but not active",
        "meaning": "The BBR congestion-control option is available, but Linux is using a different algorithm. This is normal.",
        "action": "No action needed. Only try BBR as a test if you are troubleshooting speed.",
    },
    "tcp.bbr_unavailable": {
        "title": "BBR is not available",
        "meaning": "This kernel does not offer the BBR congestion-control option. This is only informational.",
        "action": "No action is needed unless you specifically need BBR.",
    },
    "network.nm_profile_conflict": {
        "title": "More than one network profile is active",
        "meaning": "NetworkManager reports more than one connection profile active on the same interface.",
        "action": "Open NetworkManager settings and keep only the profile you intend to use.",
    },
    "network.manager_state_mismatch": {
        "title": "NetworkManager does not see the connection",
        "meaning": "The cable link is up, but NetworkManager does not report the interface as connected.",
        "action": "Check or restart NetworkManager. If it still fails, share the full report.",
    },
    "network.no_default_route": {
        "title": "No default route to the internet or network",
        "meaning": "The adapter has a link, but the system has no default path for sending network traffic.",
        "action": "Check router and NetworkManager settings; the interface needs a gateway.",
    },
    "network.default_route_not_via_rtl8126": {
        "title": "Traffic is not using the RTL8126 adapter",
        "meaning": "The system's default network route goes through a different interface.",
        "action": "If intentional, ignore this. Otherwise check route priority in NetworkManager.",
    },
    "network.equal_metric_default_routes": {
        "title": "Several default routes have the same priority",
        "meaning": "More than one route can carry traffic with the same priority, so the path used may change unpredictably.",
        "action": "Check NetworkManager and route priorities, and keep one default route.",
    },
    "network.rtl_route_higher_metric": {
        "title": "The RTL8126 route has lower priority",
        "meaning": "The RTL8126 adapter's default route is ranked below another route, so another interface is preferred.",
        "action": "If this is intentional, no action is needed.",
    },
    "system.distribution_unknown": {
        "title": "Linux distribution not recognised",
        "meaning": "The tool could not identify which Linux distribution is running. Most checks still work.",
        "action": "No action is needed unless you need distribution-specific help.",
    },
    "log.tx_timeout_or_watchdog": {
        "title": "The adapter stopped sending data temporarily",
        "meaning": "The system log shows the adapter's transmit queue timing out (a watchdog event). This can be caused by the driver, cable/switch, or a power-management setting. One event does not prove the adapter is faulty.",
        "action": "Check the cable and router port, then test speed before changing drivers.",
    },
    "log.rtl_rxtx_empty_cond": {
        "title": "The Realtek driver logged a queue-empty warning",
        "meaning": "The system log contains a Realtek driver message that can be related to transmit problems.",
        "action": "Check if it happens again and test speed before changing drivers.",
    },
    "log.driver_reset": {
        "title": "The network driver reset itself",
        "meaning": "The system log shows the network driver resetting or reinitialising the adapter.",
        "action": "Look for other events at the same time. If it repeats, share the full report.",
    },
}


CANDIDATE_MESSAGES: dict[str, dict[str, str]] = {
    "tcp_congestion_bbr": {
        "name": "Try BBR congestion control",
        "description": "Use the BBR algorithm for TCP congestion control instead of the current one.",
        "benefit": "Can help on connections where packet loss slows transfers, but it is not always faster.",
    },
    "qdisc_mq_fq_pacing": {
        "name": "Improve packet pacing with the fq queue rule",
        "description": "Replace the current fq_codel queue rule with fq pacing while keeping the existing queue layout.",
        "benefit": "May smooth out traffic and improve pacing-sensitive connections. It is not always better.",
    },
    "driver_r8126_binding": {
        "name": "Switch to the Realtek vendor driver (r8126)",
        "description": "Move the adapter from the built-in r8169 driver to the installed Realtek r8126 driver.",
        "benefit": "May help if the built-in driver causes repeated timeouts or resets. This is a higher-risk change.",
    },
    "link_autonegotiation_on": {
        "name": "Turn automatic link negotiation back on",
        "description": "Let the adapter and router/switch choose the best supported link speed and duplex mode automatically.",
        "benefit": "May restore a faster or more stable connection if the link was fixed manually. The connection will drop briefly.",
    },
    "critical_boot_driver_blacklist": {
        "name": "Change the boot-time driver blacklist",
        "description": "Change kernel boot options or the driver blacklist so a different driver loads.",
        "benefit": "Not offered. This can stop the computer from booting or recovering.",
    },
}


BENCHMARK_HYPOTHESIS_MESSAGES: dict[str, dict[str, str]] = {
    "adaptive.link_investigation_first": {
        "title": "Fix the link first, then judge the speed result",
        "meaning": "A cable, negotiation or link-speed problem can limit or distort a speed test.",
        "action": "Fix or confirm the cable and router settings, then test speed again.",
    },
    "adaptive.interface_errors_during_run": {
        "title": "Network errors or drops happened during the test",
        "meaning": "These can come from the cable, the router/switch or the driver and may affect the result.",
        "action": "Check the cable and router/switch port, then repeat the test.",
    },
    "adaptive.local_retransmissions_high": {
        "title": "TCP retransmissions were high during the test",
        "meaning": "Data had to be resent, which can lower the measured speed. This can happen on the local network or beyond it.",
        "action": "Run a local LAN test to narrow down where the packet loss happens.",
    },
    "adaptive.cpu_or_interrupt_saturation": {
        "title": "The processor was busy during the test",
        "meaning": "High CPU use can slow down the test even when the network is fine.",
        "action": "Close other heavy programs and run the test again.",
    },
    "adaptive.measurement_interference": {
        "title": "Other network activity happened during the test",
        "meaning": "Background downloads or other apps can distort the result.",
        "action": "Stop other network activity and run the test again.",
    },
    "adaptive.single_stream_low_vs_link": {
        "title": "One connection is using less than half the link speed",
        "meaning": "A single connection may not use the full link. This is common and does not prove a fault.",
        "action": "Try a multi-connection test with --streams 4.",
    },
    "adaptive.single_stream_context": {
        "title": "Only one connection was tested",
        "meaning": "Speed with several connections at once may be different from one connection.",
        "action": "If slowdowns happen when many apps run at once, try --streams 4.",
    },
    "adaptive.wan_below_link_capacity": {
        "title": "Internet speed is below the local link speed",
        "meaning": "Internet speed is often lower than the LAN link speed because of the internet plan or provider path.",
        "action": "Run a LAN test to check the adapter, and check your internet plan speed.",
    },
    "adaptive.lan_healthy_wan_poor": {
        "title": "The local network was much faster than the internet test",
        "meaning": "This points to the internet provider or remote path rather than the adapter.",
        "action": "Check your internet plan or service before changing adapter settings.",
    },
}


BENCHMARK_VERDICTS: dict[str, dict[str, str]] = {
    "IMPROVEMENT_EXCEEDS_VARIATION": {
        "title": "Improvement confirmed",
        "meaning": "The change is larger than normal run-to-run variation.",
        "tone": "ok",
    },
    "REGRESSION_EXCEEDS_VARIATION": {
        "title": "Performance got worse",
        "meaning": "The change is worse than normal run-to-run variation.",
        "tone": "warning",
    },
    "WITHIN_RUN_TO_RUN_VARIATION": {
        "title": "No clear change",
        "meaning": "The difference is within normal run-to-run variation.",
        "tone": "info",
    },
    "INSUFFICIENT_REPETITIONS": {
        "title": "More runs are needed",
        "meaning": "At least two runs on each side are needed before a change can be confirmed.",
        "tone": "info",
    },
    "NO_COMPARABLE_DATA": {
        "title": "No comparable data",
        "meaning": "There was not enough data to compare the two tests.",
        "tone": "info",
    },
    "INCOMPATIBLE": {
        "title": "The tests cannot be compared",
        "meaning": "The two tests were run under different conditions.",
        "tone": "warning",
    },
}


STATUS_LABELS: dict[str, tuple[str, str, str]] = {
    "KEPT": (
        "Applied and kept",
        "The change passed testing and is active now. It is not saved after a reboot.",
        "ok",
    ),
    "VALIDATED": (
        "Applied and checked",
        "The change is active now and passed the safety checks. It is not saved after a reboot.",
        "ok",
    ),
    "ROLLED_BACK": (
        "Rolled back",
        "The original settings were restored.",
        "ok",
    ),
    "FAILED": (
        "Did not finish",
        "The repair attempt failed.",
        "warning",
    ),
    "ABORTED": (
        "Stopped before changing anything",
        "The repair was cancelled before it was applied.",
        "info",
    ),
    "ROLLBACK_FAILED": (
        "Needs attention: rollback did not finish",
        "Some changes may still be active. The tool kept a backup so recovery can be retried.",
        "critical",
    ),
    "ROLLBACK_BLOCKED_DRIFT": (
        "Needs attention: rollback was blocked",
        "Something else changed the settings, so the tool stopped instead of overwriting them.",
        "critical",
    ),
    "REBOOT_STALE": (
        "Needs attention: the computer restarted mid-repair",
        "An earlier repair was interrupted by a reboot and needs checking.",
        "critical",
    ),
    "PLANNED": (
        "Needs attention: interrupted before starting",
        "A repair was prepared but never finished. Recovery can tidy it up.",
        "warning",
    ),
    "APPLYING": (
        "Needs attention: repair was interrupted",
        "The repair started but did not finish. Run recovery before doing anything else.",
        "warning",
    ),
    "APPLIED": (
        "Needs attention: repair was interrupted",
        "The change was made but testing did not finish. Run recovery to roll it back safely.",
        "warning",
    ),
    "VALIDATING": (
        "Needs attention: repair was interrupted",
        "The change is being checked but the run did not finish.",
        "warning",
    ),
    "ROLLING_BACK": (
        "Needs attention: rollback was interrupted",
        "The tool was restoring the original settings when the run stopped.",
        "warning",
    ),
    "BENCHMARKING": (
        "Needs attention: repair was interrupted",
        "The repair was being benchmarked when the run stopped.",
        "warning",
    ),
    "EVALUATING": (
        "Needs attention: repair was interrupted",
        "The repair was being tested when the run stopped.",
        "warning",
    ),
}


def finding_message(finding: dict) -> tuple[str, str, str]:
    """Return a plain-language title, meaning and action for a finding."""
    rule_id = str(finding.get("rule_id") or "")
    item = FINDING_MESSAGES.get(rule_id)
    title = item.get("title") if item else None
    meaning = item.get("meaning") if item else None
    action = item.get("action") if item else None
    if not title:
        title = str(finding.get("title") or "Something needs attention")
    if not meaning:
        meaning = str(finding.get("explanation") or "")
    if not action:
        action = str(finding.get("next_step") or "")
    # Preserve event counts from the technical title, e.g. "(2 events)".
    count = re.search(r"\((\d+)\s+events?\)", str(finding.get("title") or ""))
    if count and rule_id.startswith("log.") and "times" not in title:
        title = f"{title} ({count.group(1)} time{'s' if count.group(1) != '1' else ''})"
    return title, meaning, action


def candidate_message(candidate_id: str, candidate: dict | None = None) -> tuple[str, str, str]:
    """Return a friendly name, description and expected benefit for a repair."""
    item = CANDIDATE_MESSAGES.get(str(candidate_id))
    name = item.get("name") if item else None
    description = item.get("description") if item else None
    benefit = item.get("benefit") if item else None
    data = candidate or {}
    if not name:
        name = str(data.get("id") or candidate_id or "Unknown repair").replace("_", " ")
    if not description:
        description = str(data.get("description") or "")
    if not benefit:
        benefit = str(data.get("expected_benefit") or "")
    return name, description, benefit


def plain_reason(reason) -> str:
    """Translate a technical planning or validation reason into plain wording."""
    text = str(reason or "").strip()
    lower = text.lower()
    if not text:
        return ""
    if "no baseline benchmark report supplied" in lower:
        return "A speed-test baseline is needed first, but none was provided."
    if "baseline" in lower and (
        "lacks" in lower
        or "not complete" in lower
        or "required" in lower
        or "is not" in lower
        or "does not match" in lower
        or "was not" in lower
    ):
        return "A speed-test baseline is needed first."
    if "r8169 binding alone" in lower:
        return "The built-in driver alone is not enough reason to switch; the log or speed test must show a problem."
    if "r8126 version is" in lower or "r8126 module metadata" in lower:
        return "The Realtek vendor driver (r8126) is not ready on this kernel."
    if "vermagic" in lower or "built for a different kernel" in lower:
        return "A driver module was built for a different kernel. Reboot or rebuild it first."
    if "missing diagnostic finding link.autonegotiation_disabled" in lower or "link autonegotiation is not currently off" in lower:
        return "Automatic link negotiation is not turned off, so there is nothing to fix."
    if "link autonegotiation safety evidence unavailable" in lower:
        return "The link settings could not be read safely."
    if "original forced speed/duplex" in lower or "original forced speed/duplex/autoneg cannot be captured" in lower:
        return "The current speed and duplex settings could not be saved for a safe rollback."
    if "missing diagnostic evidence tcp.bbr_available_not_active" in lower:
        return "BBR is not currently available to try."
    if "runtime congestion control is already bbr" in lower:
        return "BBR is already the active TCP congestion-control algorithm."
    if "bbr support is" in lower:
        return "BBR is not available on this kernel."
    if "already at the exact desired" in lower or "already_at_target" in lower:
        return "The queue rule is already in the recommended state."
    if "qdisc is not the exact recoverable" in lower:
        return "The current queue rule is not a layout the tool can safely change and restore."
    if "original qdisc" in lower or "exact recoverable qdisc" in lower:
        return "The current queue rule could not be read or saved safely for rollback."
    if "current rtl8126 is not bound to r8169" in lower or "current driver is not r8169" in lower:
        return "The adapter is not using the built-in r8169 driver."
    if "qdisc_is" in lower:
        return "The queue rule is not in a supported state."
    if "root permission" in lower:
        return "Administrator (sudo) permission is required."
    if "tc command unavailable" in lower:
        return "The 'tc' network tool is not installed."
    if "ethtool command unavailable" in lower or "ethtool link state unavailable" in lower:
        return "The 'ethtool' tool is needed to read the link settings."
    if "existing common.sh/rtl8126-bind helper unavailable" in lower or "helper unavailable" in lower:
        return "The installed driver helper is missing. Reinstall the tool first."
    if "driver_override is non-empty" in lower:
        return "A manual driver override is active, so changing drivers would be unsafe."
    if "selected adapter not found" in lower:
        return "The selected adapter could not be found."
    if "runtime tcp_congestion_control path missing" in lower:
        return "The system TCP setting could not be read."
    if "runtime tcp_congestion_control is not writable" in lower:
        return "The system TCP setting cannot be changed."
    if "link state cannot be read" in lower:
        return "The current link settings could not be read."
    if "driver rollback prerequisite" in lower:
        return "The built-in driver cannot be restored safely right now."
    if "remote session" in lower:
        return "This action is not available in a remote session."
    if "not supported" in lower or "unsupported" in lower:
        return "This repair is not supported on the current system."
    if "baseline" in lower:
        return "The speed-test baseline is not usable for this repair."
    # Already-readable reasons can be shown as a normal sentence.
    cleaned = text.replace(";", ",").strip()
    if cleaned:
        cleaned = cleaned[0].upper() + cleaned[1:]
    if cleaned and not cleaned.endswith((".", "!", "?")):
        cleaned += "."
    return cleaned


def dedupe_plain(items) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def plain_error(error) -> str:
    text = str(error or "").strip()
    lower = text.lower()
    if not text:
        return "The action did not complete."
    if "root permissions" in lower or "root privileges" in lower:
        return "This action needs administrator permission. Run it with sudo."
    if "benchmark baseline" in lower or "--baseline" in lower:
        return "This repair needs a speed-test baseline first. Run a benchmark and provide it with --baseline."
    if "approval" in lower or "approve-high" in lower:
        return "This is a higher-risk repair and needs explicit approval before it can run."
    if "critical" in lower:
        return "This change is never run automatically because it could stop the computer from working."
    if "already" in lower and "target" in lower:
        return "No change is needed: the setting is already at the recommended value."
    if "previously failed" in lower or "previously" in lower and "inconclusive" in lower:
        return "This repair failed or was inconclusive before. Use --retry-failed only if the conditions have changed."
    return text


def status_message(status: str) -> tuple[str, str, str]:
    return STATUS_LABELS.get(
        str(status or "").upper(),
        (
            str(status or "Unknown status").replace("_", " ").title(),
            "",
            "info",
        ),
    )
