"""Friendly human-readable rendering for the RTL8126 diagnostic report.

The JSON report remains the complete technical export. This renderer gives an
ordinary user a short answer and the practical things to check or do.
"""

from __future__ import annotations

from . import STATUS_AVAILABLE
from .human_messages import finding_message
from .human_style import HumanStyle, wrap_lines


SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}
SEVERITY_LABEL = {"critical": "CRITICAL", "warning": "WARNING", "info": "NOTE"}
SEVERITY_MARK = {"critical": "[x]", "warning": "[!]", "info": "[i]"}


def _display(value, fallback: str = "not available") -> str:
    if value is None or value == "" or value == "UNAVAILABLE":
        return fallback
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def _style_for_severity(style: HumanStyle, severity: str):
    if severity == "critical":
        return style.critical
    if severity == "warning":
        return style.warning
    return style.info


def _stylize_result(style: HumanStyle, text: str, tone: str) -> str:
    if tone == "critical":
        return style.critical(text)
    if tone == "warning":
        return style.warning(text)
    if tone == "ok":
        return style.ok(text)
    return style.info(text)


def _plain_interface(iface: dict, include_sensitive: bool) -> str:
    name = str(iface.get("name") or "")
    if not name or name.startswith("<redacted-"):
        return "hidden"
    return name if include_sensitive else "hidden"


def _render_adapter_details(report: dict, style: HumanStyle, include_sensitive: bool) -> list[str]:
    lines: list[str] = []
    adapters = report.get("adapters") or []
    interfaces = {item.get("id"): item for item in report.get("interfaces") or []}
    if not adapters:
        lines.append("  No Realtek RTL8126 adapter was found.")
        return lines
    for adapter in adapters:
        hw = adapter.get("hardware") or {}
        driver_info = adapter.get("driver") or {}
        device_name = str(hw.get("device_name") or "RTL8126")
        vendor_name = str(hw.get("vendor_name") or "Realtek")
        variant = str(hw.get("variant") or "").strip()
        if variant in ("", "UNKNOWN", "unknown", "UNAVAILABLE", "not available"):
            variant = ""
        model = variant or device_name
        if model.lower().startswith(vendor_name.lower()):
            name = model
        else:
            name = f"{vendor_name} {model}"
        adapter_status = str(adapter.get("status") or "").upper()
        if adapter_status == STATUS_AVAILABLE:
            lines.append(style.bold(f"  {name}"))
        else:
            phrase = _display(adapter.get("status"), "status unknown").lower()
            lines.append(style.bold(f"  {name} ({phrase})"))
        current_driver = driver_info.get("current_driver")
        if current_driver == "r8169":
            driver_phrase = "built-in Linux driver (r8169)"
        elif current_driver == "r8126":
            driver_phrase = "Realtek vendor driver (r8126)"
        elif current_driver:
            driver_phrase = str(current_driver)
        else:
            driver_phrase = "none detected"
        interface_ids = adapter.get("interface_ids") or []
        if not interface_ids:
            lines.append(f"  Driver: {driver_phrase}")
            lines.append("  Connection: no network interface found")
            continue
        for iid in interface_ids:
            iface = interfaces.get(iid) or {}
            if include_sensitive:
                shown = _plain_interface(iface, include_sensitive=True)
                if shown != "hidden":
                    lines.append(f"  Interface: {shown}")
            lines.append(f"  Driver: {driver_phrase}")
            link = iface.get("link") or {}
            oper = iface.get("operational") or {}
            link_status = str(link.get("status") or "").upper()
            carrier = oper.get("carrier")
            detected = link.get("link_detected")
            disconnected = carrier is False or carrier == "0" or detected is False
            if disconnected:
                lines.append("  Connection: not connected (no link detected)")
            elif link_status == STATUS_AVAILABLE:
                speed_mbps = link.get("speed_mbps")
                if isinstance(speed_mbps, int):
                    speed = f"{speed_mbps} Mb/s"
                else:
                    speed = _display(link.get("speed_text"), "unknown speed")
                duplex = _display(link.get("duplex"), "unknown").lower()
                autoneg = str(_display(link.get("autoneg"), "unknown")).lower()
                lines.append(f"  Connection: connected at {speed}, {duplex} duplex")
                lines.append(f"  Automatic negotiation: {autoneg}")
                if autoneg in ("off", "no", "false"):
                    lines.append("  (speed and duplex are fixed manually)")
            else:
                reason = str(link.get("reason") or "")
                if "ethtool" in reason.lower():
                    lines.append("  Connection: link details not available (install 'ethtool')")
                else:
                    lines.append("  Connection: link details not available")
            values = ((iface.get("statistics") or {}).get("values") or {})
            error_names = (
                ("rx_errors", "receive errors"),
                ("tx_errors", "transmit errors"),
                ("rx_dropped", "receive drops"),
                ("tx_dropped", "transmit drops"),
                ("rx_crc_errors", "CRC errors"),
            )
            found = [
                f"{label} {values[key]}"
                for key, label in error_names
                if isinstance(values.get(key), int) and values[key] > 0
            ]
            if found:
                lines.append("  Link errors: " + ", ".join(found))
    return lines


def _render_actions(style: HumanStyle, findings: list[dict]) -> list[str]:
    lines: list[str] = []
    ordered = sorted(
        enumerate(findings),
        key=lambda pair: (SEVERITY_ORDER.get(str(pair[1].get("severity") or "").lower(), 9), pair[0]),
    )
    action_findings = [
        item for _, item in ordered
        if str(item.get("severity") or "info").lower() in ("critical", "warning")
    ]
    note_findings = [
        item for _, item in ordered
        if str(item.get("severity") or "info").lower() not in ("critical", "warning")
    ]
    if action_findings:
        lines.append(style.heading("WHAT TO DO"))
        for finding in action_findings:
            severity = str(finding.get("severity") or "warning").lower()
            marker = SEVERITY_MARK.get(severity, "[!]")
            title, meaning, action = finding_message(finding)
            paint = _style_for_severity(style, severity)
            lines.append(paint(f"  {marker} {title}"))
            text = action or meaning
            if text:
                lines.extend(wrap_lines(text, width=84, initial="      ", subsequent="      "))
        lines.append("")
    if note_findings:
        lines.append(style.heading("NOTES"))
        for finding in note_findings:
            title, meaning, action = finding_message(finding)
            lines.append(style.info(f"  [i] {title}"))
            text = action or meaning
            if text:
                lines.extend(wrap_lines(text, width=84, initial="      ", subsequent="      "))
        lines.append("")
    return lines


def render_human(report: dict, color: bool = False) -> str:
    style = HumanStyle(color)
    lines: list[str] = []
    tool = report.get("tool") or {}
    privacy = report.get("privacy") or {}
    include_sensitive = bool(privacy.get("include_sensitive"))
    findings = list(report.get("findings") or [])
    summary = (report.get("assessment") or {}).get("summary") or {}
    counts = summary.get("severity_counts") or {}
    critical = int(counts.get("critical") or 0)
    warning = int(counts.get("warning") or 0)
    info = int(counts.get("info") or 0)
    if critical:
        result_tone = "critical"
        result_label = "ACTION NEEDED"
        result_detail = f"{critical} critical problem{'s' if critical != 1 else ''} found."
        if warning:
            result_detail += f" {warning} warning{'s' if warning != 1 else ''} also found."
    elif warning:
        result_tone = "warning"
        result_label = "NEEDS ATTENTION"
        result_detail = f"{warning} warning{'s' if warning != 1 else ''} found."
        if info:
            result_detail += f" {info} note{'s' if info != 1 else ''} for information."
    elif info:
        result_tone = "info"
        result_label = "NO WARNINGS"
        result_detail = f"{info} note{'s' if info != 1 else ''} only - no action needed."
    else:
        result_tone = "ok"
        result_label = "ALL CLEAR"
        result_detail = "No problems were found."

    lines.append(style.title(f"RTL8126 Doctor {tool.get('version', '?')}"))
    lines.append(style.dim("Network adapter check (read-only diagnostic)"))
    lines.append("")
    lines.append(_stylize_result(style, f"Result: {result_label}", result_tone))
    lines.append(style.dim(f"  {result_detail}"))
    lines.append("")

    lines.append(style.heading("YOUR ADAPTER"))
    lines.extend(_render_adapter_details(report, style, include_sensitive))
    lines.append("")

    if findings:
        lines.extend(_render_actions(style, findings))

    if include_sensitive:
        lines.append(style.dim("Nothing was changed. Identifiers are shown (--include-sensitive)."))
    else:
        lines.append(style.dim("Nothing was changed. Names and addresses are hidden."))
    lines.append(style.dim("Full technical report: ./rtl8126-doctor diagnose --json > rtl8126-report.json"))
    return "\n".join(lines).rstrip() + "\n"
