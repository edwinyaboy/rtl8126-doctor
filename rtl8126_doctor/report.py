"""Human-readable rendering for the RTL8126 diagnostic report."""

from __future__ import annotations

from . import STATUS_AVAILABLE, STATUS_NOT_APPLICABLE, STATUS_UNAVAILABLE


def _line(label: str, value) -> str:
    return f"  {label}: {value}"


def render_human(report: dict) -> str:
    lines: list[str] = []
    tool = report.get("tool", {})
    privacy = report.get("privacy", {})
    lines.append(
        f"RTL8126 Doctor {tool.get('version', '?')} — diagnose (read-only, schema {report.get('schema_version')})"
    )
    lines.append(
        "Privacy: "
        + ("unredacted (--include-sensitive requested; credentials are never collected)"
           if privacy.get("include_sensitive") else "redacted by default")
    )
    lines.append(f"Generated: {report.get('generated_at')}")
    lines.append("")

    assessment = report.get("assessment", {})
    summary = assessment.get("summary", {})
    lines.append("== Overall findings ==")
    counts = summary.get("severity_counts", {})
    lines.append(
        f"Adapters: {summary.get('rtl8126_adapters', 0)}; interfaces: {summary.get('interfaces', 0)}; "
        f"findings: {summary.get('findings_total', 0)} "
        f"(critical={counts.get('critical', 0)}, warning={counts.get('warning', 0)}, info={counts.get('info', 0)}; "
        f"confirmed={summary.get('confirmed_count', 0)}, suspected={summary.get('suspected_count', 0)})"
    )
    findings = report.get("findings", [])
    if not findings:
        lines.append("  No findings were reported from the available observations.")
    for finding in findings:
        scope = finding.get("adapter_id") or finding.get("interface_id") or "system"
        lines.append(
            f"  - [{finding['severity']}][{finding['status']}][confidence={finding['confidence']}] "
            f"{finding['title']} ({finding['rule_id']}; {finding['category']}; {scope})"
        )
        for evidence in finding.get("evidence", []):
            lines.append(f"      evidence: {evidence}")
        lines.append(f"      explanation: {finding['explanation']}")
        lines.append(f"      next step: {finding['next_step']}")
    lines.append("")

    lines.append("== Hardware ==")
    detection = report.get("detection", {})
    lines.append(
        f"Detection: {detection.get('status')}; RTL8126 adapters: {detection.get('rtl8126_adapter_count', 0)}"
        + (f"; reason: {detection.get('reason')}" if detection.get("reason") else "")
    )
    adapters = report.get("adapters", [])
    if not adapters:
        lines.append("  No supported RTL8126 adapter was enumerated.")
    for adapter in adapters:
        pci = adapter.get("pci", {})
        hw = adapter.get("hardware", {})
        lines.append(f"  [{adapter['id']}] {hw.get('device_name')} ({hw.get('vendor_name')}) status={adapter.get('status')}")
        lines.append(
            _line(
                "PCI",
                f"bdf={pci.get('bdf')} vendor={pci.get('vendor_id')} device={pci.get('device_id')} "
                f"subsystem={pci.get('subsystem_id')} revision={pci.get('revision')} class={pci.get('class')}",
            )
        )
        lines.append(
            _line(
                "Hardware",
                f"variant={hw.get('variant')} status={hw.get('status')}"
                + (f"; reason={hw.get('reason')}" if hw.get("reason") else ""),
            )
        )
        lines.append(_line("Interfaces", ", ".join(adapter.get("interface_ids", [])) or "(none)"))
    lines.append("")

    lines.append("== Driver and link ==")
    if not adapters:
        lines.append("  No RTL8126 adapter details available.")
    for adapter in adapters:
        aid = adapter["id"]
        driver = adapter.get("driver", {})
        module = driver.get("module", {})
        recovery = driver.get("recovery_module", {})
        lines.append(f"  [{aid}] current_driver={driver.get('current_driver')} status={driver.get('status')}")
        vendor_name = driver.get("vendor_driver") or "vendor"
        recovery_name = driver.get("recovery_driver") or "recovery"
        for label, mod in ((vendor_name, module), (recovery_name, recovery)):
            lines.append(
                _line(
                    label,
                    f"status={mod.get('status')} version={mod.get('version')} loaded={mod.get('loaded')} "
                    f"origin={mod.get('origin')} filename={mod.get('filename')} reason={mod.get('reason')}",
                )
            )
        firmware = driver.get("firmware", {})
        lines.append(_line("Firmware", f"status={firmware.get('status')} value={firmware.get('value')}"))
        for iid in adapter.get("interface_ids", []):
            iface = next((item for item in report.get("interfaces", []) if item["id"] == iid), None)
            if not iface:
                continue
            link = iface.get("link", {})
            oper = iface.get("operational", {})
            lines.append(f"  [{aid}/{iid}] interface={iface.get('name')} type={iface.get('type')} owner={iface.get('owner_status')}")
            lines.append(
                _line(
                    "Sysfs link",
                    f"operstate={oper.get('operstate')} carrier={oper.get('carrier')} mtu={link.get('mtu')}",
                )
            )
            if link.get("status") in (STATUS_UNAVAILABLE, STATUS_NOT_APPLICABLE):
                lines.append(_line("Link", f"status={link.get('status')} reason={link.get('reason')}"))
            else:
                lines.append(
                    _line(
                        "Link",
                        f"status={link.get('status')} ethtool={link.get('ethtool_status')} "
                        f"speed={link.get('speed_text')} duplex={link.get('duplex')} autoneg={link.get('autoneg')} "
                        f"port={link.get('port')} link_detected={link.get('link_detected')}",
                    )
                )
                partner = link.get("link_partner", {})
                if partner:
                    lines.append(
                        _line(
                            "Link partner",
                            f"advertised_modes={partner.get('advertised_link_modes')} "
                            f"pause={partner.get('advertised_pause_frame_use')} "
                            f"autoneg={partner.get('advertised_auto_negotiation')}",
                        )
                    )
                if link.get("ethtool_reason"):
                    lines.append(_line("ethtool reason", link.get("ethtool_reason")))
            stats = iface.get("statistics", {})
            values = stats.get("values", {})
            error_bits = [
                f"{key}={values.get(key)}"
                for key in (
                    "rx_errors", "tx_errors", "rx_dropped", "tx_dropped",
                    "rx_crc_errors", "rx_fifo_errors", "tx_fifo_errors",
                    "rx_missed_errors", "collisions",
                )
                if values.get(key) not in (None, 0)
            ]
            lines.append(
                _line(
                    "Interface counters",
                    f"status={stats.get('status')}; " + (", ".join(error_bits) if error_bits else "errors/drops all zero or unavailable"),
                )
            )
    lines.append("")

    lines.append("== Network configuration ==")
    network = report.get("network", {})
    nm_devices = network.get("devices", {})
    lines.append(
        f"NetworkManager device query: {nm_devices.get('status')}"
        + (f" ({nm_devices.get('reason')})" if nm_devices.get("reason") else "")
    )
    for row in nm_devices.get("devices", []):
        lines.append(
            f"  - device={row.get('interface')} ({row.get('interface_id')}) nm_type={row.get('nm_type')} "
            f"state={row.get('state')} connection={row.get('connection')} "
            f"ipv4_method={row.get('ipv4_method')} ipv4_config={row.get('ipv4_configuration')} "
            f"ipv6_method={row.get('ipv6_method')}"
        )
    routes = network.get("default_routes", {})
    lines.append(
        f"Default routes: {routes.get('status')}"
        + (f" ({routes.get('reason')})" if routes.get("reason") else "")
    )
    for route in routes.get("default_routes", []):
        lines.append(
            f"  - {route.get('family')}: interface={route.get('interface')} ({route.get('interface_id')}) "
            f"metric={route.get('metric')} protocol={route.get('protocol')} "
            f"gateway={route.get('gateway')} source={route.get('source_address')}"
        )
    coex = network.get("coexistence", {})
    lines.append(
        _line(
            "Wired/wireless coexistence",
            f"wired={coex.get('wired_interface_ids')} wireless={coex.get('wireless_interface_ids')} "
            f"coexistence={coex.get('coexistence')}",
        )
    )
    lines.append("")

    lines.append("== NIC configuration (RTL8126 interfaces) ==")
    rtl_ifaces = [item for item in report.get("interfaces", []) if item.get("is_rtl8126")]
    if not rtl_ifaces:
        lines.append("  No RTL8126 interface was available for NIC probing.")
    for iface in rtl_ifaces:
        nic = iface.get("nic", {})
        iid = iface["id"]
        queues = nic.get("queues", {})
        lines.append(
            f"  [{iid}] queues: status={queues.get('status')} rx={queues.get('rx')} tx={queues.get('tx')} "
            f"ids={queues.get('rx_queue_ids')}/{queues.get('tx_queue_ids')}"
        )
        channels = nic.get("channels", {})
        lines.append(
            f"    channels: status={channels.get('status')} current={channels.get('current')} "
            f"maximum={channels.get('maximum')} reason={channels.get('reason')}"
        )
        rss = nic.get("rss", {})
        lines.append(f"    RSS/RPS: status={rss.get('status')} entries={rss.get('rps')} reason={rss.get('reason')}")
        irq = nic.get("interrupts", {})
        lines.append(
            f"    Interrupts: status={irq.get('status')} device_irq={irq.get('device_irq')} "
            f"msi_irqs={irq.get('msi_irqs')} reason={irq.get('reason')}"
        )
        for label, key in (
            ("Offloads", "offloads"),
            ("Ring", "ring"),
            ("Coalescing", "coalesce"),
            ("Pause", "pause"),
            ("Driver statistics", "driver_statistics"),
        ):
            block = nic.get(key, {})
            detail = block.get("features", block.get("values", block.get("current", {})))
            if key == "ring":
                detail = {"current": block.get("current"), "maximum": block.get("maximum")}
            lines.append(
                f"    {label}: status={block.get('status')} reason={block.get('reason')} values={detail}"
            )
        driver_info = nic.get("driver_info", {})
        lines.append(
            f"    ethtool driver: status={driver_info.get('status')} reason={driver_info.get('reason')} "
            f"values={driver_info.get('values')}"
        )
    lines.append("")

    lines.append("== Qdisc and TCP ==")
    for iface in rtl_ifaces:
        qdisc = iface.get("qdisc", {})
        lines.append(
            f"  [{iface['id']}] qdisc status={qdisc.get('status')} reason={qdisc.get('reason')}"
        )
        if qdisc.get("status") == STATUS_AVAILABLE:
            lines.append(
                f"    root={qdisc.get('root_kind')} {qdisc.get('root_handle')}; "
                f"leaves={qdisc.get('leaf_count')}; "
                f"leaf={qdisc.get('leaf_kind')} {qdisc.get('leaf_handle')} parent={qdisc.get('leaf_parent')}"
            )
            lines.append(f"    parameters: {qdisc.get('leaf_parameters') or '(none)'}")
            lines.append(
                f"    tested-state matches: desired={qdisc.get('matches_desired')} "
                f"normal_boot={qdisc.get('matches_normal_boot')} "
                f"recoverable_mq1={qdisc.get('matches_recoverable_mq1')}"
            )
    tcp = report.get("tcp", {})
    lines.append(
        f"  TCP: status={tcp.get('status')} source={tcp.get('source')} "
        f"congestion_control={tcp.get('congestion_control')}"
    )
    lines.append(f"    available algorithms: {tcp.get('available_algorithms')}")
    bbr = tcp.get("bbr", {})
    bbr_mod = bbr.get("module", {})
    lines.append(
        f"    BBR: status={bbr.get('status')} listed={bbr.get('listed_in_available_algorithms')} "
        f"loaded={bbr.get('loaded')} module_status={bbr_mod.get('status')} "
        f"module_version={bbr_mod.get('version')}"
    )
    for key, value in tcp.get("settings", {}).items():
        lines.append(f"    {key}={value}")
    lines.append("")

    lines.append("== Kernel log observations ==")
    klog = report.get("kernel_log", {})
    lines.append(
        f"Source: {klog.get('source')} status={klog.get('status')} "
        f"lines_examined={klog.get('lines_examined')} reason={klog.get('reason')}"
    )
    lines.append(f"Events: {klog.get('events')}")
    if klog.get("per_interface"):
        lines.append(f"Per-interface events: {klog.get('per_interface')}")
    lines.append("")

    lines.append("== System environment ==")
    system = report.get("system", {})
    distro = system.get("distribution", {})
    lines.append(
        f"Distribution: status={distro.get('status')} support={distro.get('support')} "
        f"id={distro.get('id')} id_like={distro.get('id_like')} version={distro.get('version_id')} "
        f"pretty={distro.get('pretty_name')}"
    )
    kernel = system.get("kernel", {})
    lines.append(
        f"Kernel: status={kernel.get('status')} release={kernel.get('release')} "
        f"arch={kernel.get('architecture')} build={kernel.get('build')}"
    )
    hostname = system.get("hostname", {})
    lines.append(f"Hostname: status={hostname.get('status')} value={hostname.get('value')}")
    systemd = system.get("systemd", {})
    nm = system.get("network_manager", {})
    lines.append(
        f"systemd: available={systemd.get('available')} status={systemd.get('status')} "
        f"version={systemd.get('version')} reason={systemd.get('reason')}"
    )
    lines.append(
        f"NetworkManager: available={nm.get('available')} status={nm.get('status')} "
        f"version={nm.get('version')} reason={nm.get('reason')}"
    )
    dkms = system.get("dkms", {})
    headers = system.get("kernel_headers", {})
    lines.append(
        f"DKMS: available={dkms.get('available')} status={dkms.get('status')} "
        f"r8126_entries={dkms.get('r8126_entries')} reason={dkms.get('reason')}"
    )
    lines.append(
        f"Kernel headers: status={headers.get('status')} build={headers.get('build_path')} "
        f"headers_dir={headers.get('headers_dir')} reason={headers.get('reason')}"
    )
    utilities = system.get("utilities", {})
    lines.append("Utilities:")
    for name, info in utilities.items():
        lines.append(
            f"  - {name}: available={info.get('available')} required={info.get('required')} — {info.get('purpose')}"
        )
    lines.append("")

    lines.append("== Measurements ==")
    for name, info in report.get("measurements", {}).items():
        lines.append(f"  - {name}: status={info.get('status')} reason={info.get('reason')}")
    lines.append("")

    lines.append("== Suspected bottlenecks ==")
    bottlenecks = assessment.get("suspected_bottlenecks", [])
    if not bottlenecks:
        lines.append("  None asserted from diagnostic observations; no throughput/latency benchmark was performed.")
    for item in bottlenecks:
        lines.append(
            f"  - {item.get('summary')} ({item.get('rule_id')}; {item.get('severity')}; "
            f"confidence={item.get('confidence')}; {item.get('status')})"
        )
    lines.append("")

    lines.append("== Recommended diagnostic next steps ==")
    steps = assessment.get("recommended_next_steps", [])
    if not steps:
        lines.append("  No specific follow-up suggested by the available observations.")
    for index, step in enumerate(steps, 1):
        lines.append(f"  {index}. {step}")
    lines.append("")
    lines.append("Read-only diagnostic: no modules, drivers, settings, files or network traffic were changed or generated.")
    return "\n".join(lines) + "\n"
