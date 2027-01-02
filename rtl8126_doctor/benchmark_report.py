"""Friendly human-readable rendering for benchmark and comparison reports.

The JSON reports remain the complete technical export.
"""

from __future__ import annotations

from .human_messages import BENCHMARK_HYPOTHESIS_MESSAGES, BENCHMARK_VERDICTS, dedupe_plain
from .human_style import HumanStyle, wrap_lines


DIRECTION_TEXT = {
    "upload": "upload (from this computer to the server)",
    "download": "download (from the server to this computer)",
}
METRIC_LABELS = {
    "throughput": "Speed",
    "download": "Download speed",
    "upload": "Upload speed",
}
METRIC_VERDICTS = {
    "IMPROVEMENT_EXCEEDS_VARIATION": "improved",
    "REGRESSION_EXCEEDS_VARIATION": "got worse",
    "WITHIN_RUN_TO_RUN_VARIATION": "no clear change",
    "INSUFFICIENT_REPETITIONS": "not enough runs to judge",
    "NO_COMPARABLE_DATA": "not enough data",
}
INCOMPATIBILITY_TEXT = {
    "report_type": "One file is not a benchmark report.",
    "mode": "The tests were not the same kind of test.",
    "status": "One of the tests did not finish completely.",
    "endpoint_fingerprint": "The tests used different servers.",
    "driver": "The tests used different drivers.",
    "kernel_release": "The tests ran on different kernels.",
    "interface_fingerprint": "The tests used different network interfaces.",
    "direction": "The tests used different directions (upload versus download).",
    "streams": "The tests used different numbers of connections.",
    "duration_seconds": "The tests used different run lengths.",
    "warmup_seconds": "The tests used different warm-up times.",
    "competing_network_activity": "Other network activity happened during at least one test.",
    "selected_server_fingerprints": "The tests used different speed-test servers.",
    "protocol": "The tests used different network protocols.",
    "transport": "The tests used different transport settings.",
    "qdisc_fingerprint": "The network queue rule differed between tests.",
    "qdisc_classification": "The network queue rule differed between tests.",
    "tcp_congestion_control": "The TCP congestion setting differed between tests.",
    "offloads_fingerprint": "The network offload settings differed between tests.",
    "link_speed_mbps": "The link speed differed between tests.",
    "link_autoneg": "The link negotiation setting differed between tests.",
    "link_duplex": "The link duplex setting differed between tests.",
    "hardware_key": "The tests ran on different network hardware.",
    "server_selection": "The speed-test server was selected differently.",
}


def _num(value, *, digits: int = 1) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.{digits}f}".rstrip("0").rstrip(".")


def _mbps(value) -> str:
    text = _num(value)
    return f"{text} Mbps" if text is not None else "not available"


def _style_for_tone(style: HumanStyle, tone: str):
    if tone == "critical":
        return style.critical
    if tone == "warning":
        return style.warning
    if tone == "ok":
        return style.ok
    return style.info


def _hidden(value) -> bool:
    return not value or str(value).startswith("<redacted-")


def _status_result(report: dict, style: HumanStyle) -> list[str]:
    lines: list[str] = []
    status = str(report.get("status") or "UNKNOWN").upper()
    aggregate = report.get("aggregate") or {}
    detail = ""
    if status == "COMPLETE":
        tone = "ok"
        label = "Test finished"
        requested = aggregate.get("runs_requested")
        complete = aggregate.get("runs_complete")
        if requested is not None:
            detail = f"{complete if complete is not None else requested} of {requested} runs finished."
    elif status == "CANCELLED":
        tone = "warning"
        label = "Test cancelled"
        detail = "The test was stopped before all runs finished."
    elif status == "UNAVAILABLE":
        tone = "warning"
        label = "Test could not run"
        reasons = " ".join(
            str(item) for item in (
                report.get("error"),
                (report.get("tool_info") or {}).get("reason"),
                aggregate.get("reason"),
            ) if item
        ).lower()
        if "iperf3" in reasons:
            detail = "The iperf3 speed-test tool is not installed."
        elif "native ookla" in reasons or "speedtest by ookla" in reasons:
            detail = "The installed speedtest command is not the official Ookla tool."
        elif "speedtest" in reasons or "ookla" in reasons:
            detail = "The Ookla Speedtest command-line tool is not installed."
        else:
            detail = "A required speed-test tool or setting is unavailable."
    elif status in ("FAILED", "INCOMPLETE", "TIMED_OUT"):
        tone = "warning"
        label = "Test did not finish"
        if status == "TIMED_OUT":
            detail = "The test took too long and was stopped."
        elif status == "INCOMPLETE":
            detail = "Some runs did not produce complete results."
        else:
            detail = "One or more runs failed."
    else:
        tone = "warning"
        label = status.replace("_", " ").title()
        detail = ""
    lines.append(_style_for_tone(style, tone)(f"Result: {label}"))
    if detail:
        lines.append(style.dim(f"  {detail}"))
    return lines


def _render_comparison(report: dict, style: HumanStyle) -> list[str]:
    lines: list[str] = []
    comparison = report.get("comparison") or {}
    verdict = str(comparison.get("overall_verdict") or "UNKNOWN").upper()
    info = BENCHMARK_VERDICTS.get(verdict, {
        "title": verdict.replace("_", " ").title(),
        "meaning": "",
        "tone": "info",
    })
    if not comparison.get("compatible", False):
        info = BENCHMARK_VERDICTS["INCOMPATIBLE"]
    paint = _style_for_tone(style, info.get("tone", "info"))
    lines.append(paint(f"Result: {info.get('title', 'Comparison complete')}"))
    if info.get("meaning"):
        lines.append(style.dim(f"  {info['meaning']}"))
    lines.append("")

    metrics = comparison.get("metrics") or {}
    if metrics:
        lines.append(style.heading("SPEED COMPARISON"))
        for name, metric in metrics.items():
            label = METRIC_LABELS.get(name, str(name).replace("_", " ").capitalize())
            verdict_text = METRIC_VERDICTS.get(
                str(metric.get("verdict") or "").upper(),
                str(metric.get("verdict") or "no verdict").replace("_", " ").lower(),
            )
            lines.append(style.bold(f"  {label}: {verdict_text}"))
            baseline = metric.get("baseline") or {}
            candidate = metric.get("candidate") or {}
            lines.append(
                f"    Before: {_mbps(baseline.get('median_mbps'))} "
                f"({baseline.get('sample_count', '?')} runs)"
            )
            lines.append(
                f"    After:  {_mbps(candidate.get('median_mbps'))} "
                f"({candidate.get('sample_count', '?')} runs)"
            )
            delta = _num(metric.get("delta_mbps"))
            delta_percent = _num(metric.get("delta_percent"))
            if delta is not None:
                change = f"{delta} Mbps"
                if delta_percent is not None:
                    change += f" ({delta_percent}%)"
                if delta[0] not in "+-":
                    change = "+" + change
                lines.append(f"    Change: {change}")
        lines.append("")

    incompatibilities = dedupe_plain(
        INCOMPATIBILITY_TEXT.get(
            str((item.get("field") if isinstance(item, dict) else "") or ""),
            str(item.get("reason") if isinstance(item, dict) else item).capitalize(),
        )
        for item in comparison.get("incompatibilities") or []
    )
    if incompatibilities:
        lines.append(style.heading("WHY THEY ARE NOT COMPARABLE"))
        for reason in incompatibilities:
            lines.extend(wrap_lines(reason, width=84, initial="  - ", subsequent="    "))
        lines.append("")

    warnings = dedupe_plain(
        str(item) for item in comparison.get("warnings") or []
    )
    if warnings:
        lines.append(style.heading("NOTES"))
        for warning in warnings:
            lines.extend(wrap_lines(warning, width=84, initial="  - ", subsequent="    "))
        lines.append("")

    lines.append(style.dim("Nothing was changed by this comparison."))
    lines.append(style.dim("Full technical report: add --json to the same command."))
    return lines


def _render_hypotheses(report: dict, style: HumanStyle) -> list[str]:
    lines: list[str] = []
    hypotheses = report.get("hypotheses") or []
    action_items: list[tuple[str, str, str]] = []
    note_items: list[tuple[str, str, str]] = []
    for item in hypotheses:
        rule_id = str(item.get("rule_id") or "")
        plain = BENCHMARK_HYPOTHESIS_MESSAGES.get(rule_id)
        severity = str(item.get("severity") or "info").lower()
        title = str(plain.get("title") if plain else (item.get("title") or "Note"))
        meaning = str(plain.get("meaning") if plain else (item.get("explanation") or ""))
        action = str(plain.get("action") if plain else (item.get("next_step") or ""))
        entry = (title, action or meaning, severity)
        if severity in ("warning", "critical"):
            action_items.append(entry)
        else:
            note_items.append(entry)
    if action_items:
        lines.append(style.heading("WHAT TO DO"))
        for title, text, severity in action_items:
            marker = "[x]" if severity == "critical" else "[!]"
            lines.append(_style_for_tone(style, severity)(f"  {marker} {title}"))
            if text:
                lines.extend(wrap_lines(text, width=84, initial="      ", subsequent="      "))
        lines.append("")
    if note_items:
        lines.append(style.heading("NOTES"))
        for title, text, _severity in note_items:
            lines.append(style.info(f"  [i] {title}"))
            if text:
                lines.extend(wrap_lines(text, width=84, initial="      ", subsequent="      "))
        lines.append("")
    return lines


def render_benchmark_human(report: dict, color: bool = False) -> str:
    style = HumanStyle(color)
    lines: list[str] = []
    tool = report.get("tool") or {}
    privacy = report.get("privacy") or {}
    mode = report.get("mode")
    if mode == "compare":
        lines.append(style.title(f"RTL8126 Doctor {tool.get('version', '?')}"))
        lines.append(style.dim("Benchmark comparison (read-only)"))
        lines.append("")
        lines.extend(_render_comparison(report, style))
        return "\n".join(lines).rstrip() + "\n"

    mode_title = "Internet speed test" if mode == "wan" else "LAN speed test"
    lines.append(style.title(f"RTL8126 Doctor {tool.get('version', '?')}"))
    lines.append(style.dim(f"{mode_title} (read-only)"))
    lines.append("")
    lines.extend(_status_result(report, style))
    lines.append("")
    if str(report.get("status") or "").upper() == "UNAVAILABLE" and not report.get("runs"):
        lines.append(style.dim("No network or system settings were changed by this test."))
        lines.append(style.dim("Full technical report: rerun the same command with --json."))
        return "\n".join(lines).rstrip() + "\n"

    aggregate = report.get("aggregate") or {}
    target = report.get("target") or {}
    plan = report.get("plan") or {}
    tool_info = report.get("tool_info") or {}

    lines.append(style.heading("SPEED"))
    if mode == "lan":
        stats = aggregate.get("throughput") or {}
        if stats.get("median_mbps") is not None:
            lines.append(style.bold(f"  Median speed: {_mbps(stats.get('median_mbps'))}"))
            samples = stats.get("sample_count")
            if samples is not None:
                lines.append(
                    f"  Range: {_mbps(stats.get('min_mbps'))} to {_mbps(stats.get('max_mbps'))} "
                    f"over {samples} run{'s' if samples != 1 else ''}"
                )
        else:
            lines.append("  Speed result: not available")
        direction = aggregate.get("direction") or plan.get("direction")
        if direction:
            direction_phrase = DIRECTION_TEXT.get(str(direction), str(direction))
            lines.append(f"  Direction: {direction_phrase}")
        streams = aggregate.get("streams")
        if streams is not None:
            protocol = str(aggregate.get("protocol") or plan.get("protocol") or "TCP").upper()
            lines.append(f"  Connections: {streams} {protocol} stream{'s' if streams != 1 else ''}")
    else:
        download = aggregate.get("download") or {}
        upload = aggregate.get("upload") or {}
        lines.append(style.bold(f"  Download: {_mbps(download.get('median_mbps'))}"))
        lines.append(style.bold(f"  Upload: {_mbps(upload.get('median_mbps'))}"))
        provider = aggregate.get("provider_reported") or {}
        latency = _num((provider.get("latency_ms") or {}).get("median_mbps"))
        jitter = _num((provider.get("jitter_ms") or {}).get("median_mbps"))
        loss = _num((provider.get("packet_loss_percent") or {}).get("median_mbps"))
        if any(value is not None for value in (latency, jitter, loss)):
            parts = []
            if latency is not None:
                parts.append(f"latency {latency} ms")
            if jitter is not None:
                parts.append(f"jitter {jitter} ms")
            if loss is not None:
                parts.append(f"packet loss {loss}%")
            lines.append("  Reported by the test service: " + ", ".join(parts))
    lines.append("")

    lines.append(style.heading("THE TEST"))
    if mode == "lan":
        tool_name = "iperf3" if not _hidden((tool_info or {}).get("name")) else "iperf3"
        summary = f"  {tool_name} LAN test"
    else:
        summary = "  Ookla internet speed test"
    endpoint = plan.get("endpoint")
    if not _hidden(endpoint):
        summary += f" to {endpoint}"
    elif mode == "lan":
        summary += " to a server (name hidden)"
    lines.append(summary)
    run_parts: list[str] = []
    if aggregate.get("runs_requested") is not None:
        count = aggregate.get("runs_requested")
        run_parts.append(f"{count} run{'s' if count != 1 else ''}")
    duration = _num(plan.get("duration_seconds"))
    if duration is not None:
        run_parts.append(f"{duration} seconds each")
    streams = aggregate.get("streams")
    if streams is not None:
        run_parts.append(f"{streams} connection{'s' if streams != 1 else ''}")
    if run_parts:
        lines.append("  " + ", ".join(run_parts))
    if target.get("driver"):
        lines.append(f"  Driver: {target.get('driver')}")
    lines.append("")

    lines.extend(_render_hypotheses(report, style))

    lines.append(style.dim("No network or system settings were changed by this test."))
    lines.append(style.dim("Full technical report: rerun the same command with --json."))
    return "\n".join(lines).rstrip() + "\n"
