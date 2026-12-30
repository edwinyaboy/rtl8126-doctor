"""Human-readable rendering for benchmark and comparison reports."""

from __future__ import annotations


def _render_stats(label: str, stats: dict) -> list[str]:
    if not isinstance(stats, dict):
        return [f"  {label}: UNAVAILABLE"]
    return [
        f"  {label}: median={stats.get('median_mbps')} Mbps, min={stats.get('min_mbps')}, "
        f"max={stats.get('max_mbps')}, range={stats.get('range_mbps')}, "
        f"relative_range={stats.get('relative_range_percent')}%, "
        f"mean={stats.get('mean_mbps')}, sample_count={stats.get('sample_count')}"
    ]


def _render_comparison(comparison: dict, lines: list[str]) -> None:
    lines.append("== Comparison ==")
    lines.append(
        f"Compatible: {comparison.get('compatible')}; overall verdict: {comparison.get('overall_verdict')}; "
        f"beneficial={comparison.get('beneficial')}"
    )
    if comparison.get("incompatibilities"):
        lines.append("Incompatibilities:")
        for item in comparison["incompatibilities"]:
            lines.append(
                f"  - {item.get('field')}: {item.get('reason')} "
                f"(baseline={item.get('baseline')!r}, candidate={item.get('candidate')!r})"
            )
    if comparison.get("warnings"):
        lines.append("Warnings:")
        for warning in comparison["warnings"]:
            lines.append(f"  - {warning}")
    for name, metric in comparison.get("metrics", {}).items():
        lines.append(f"Metric: {name}")
        lines.append(
            f"  baseline median={metric.get('baseline', {}).get('median_mbps')} "
            f"(n={metric.get('baseline', {}).get('sample_count')}, range={metric.get('baseline', {}).get('range_mbps')})"
        )
        lines.append(
            f"  candidate median={metric.get('candidate', {}).get('median_mbps')} "
            f"(n={metric.get('candidate', {}).get('sample_count')}, range={metric.get('candidate', {}).get('range_mbps')})"
        )
        lines.append(
            f"  delta={metric.get('delta_mbps')} Mbps ({metric.get('delta_percent')}%); "
            f"variation_threshold={metric.get('variation_threshold_mbps')} Mbps; "
            f"exceeds_run_to_run_variation={metric.get('exceeds_run_to_run_variation')}; "
            f"verdict={metric.get('verdict')}"
        )
        if metric.get("reason"):
            lines.append(f"  reason: {metric.get('reason')}")
    lines.append(f"Rule: {comparison.get('rule')}")
    lines.append("")


def render_benchmark_human(report: dict) -> str:
    lines: list[str] = []
    tool = report.get("tool", {})
    privacy = report.get("privacy", {})
    lines.append(
        f"RTL8126 Doctor {tool.get('version', '?')} — benchmark report (schema {report.get('schema_version')})"
    )
    lines.append(
        "Privacy: "
        + ("unredacted (--include-sensitive requested; credentials are never collected)"
           if privacy.get("include_sensitive") else "redacted by default")
    )
    lines.append(f"Generated: {report.get('generated_at')}")
    lines.append(f"Mode: {report.get('mode')}; status: {report.get('status')}")
    if report.get("error"):
        lines.append(f"Error: {report.get('error')}")
    lines.append("")

    if report.get("mode") == "compare":
        comparison = report.get("comparison", {})
        _render_comparison(comparison, lines)
        lines.append("== Limitations ==")
        for item in report.get("limitations", []):
            lines.append(f"  - {item}")
        return "\n".join(lines) + "\n"

    target = report.get("target", {})
    plan = report.get("plan", {})
    tool_info = report.get("tool_info", {})
    lines.append("== Target and tool ==")
    lines.append(
        f"Target: interface={target.get('interface')} bdf={target.get('bdf')} "
        f"pci={target.get('vendor_id')}:{target.get('device_id')} subsystem={target.get('subsystem_id')} "
        f"revision={target.get('revision')} driver={target.get('driver')} kernel={target.get('kernel_release')}"
    )
    lines.append(
        f"Tool: {tool_info.get('name')} status={tool_info.get('status')} version={tool_info.get('version')} "
        f"reason={tool_info.get('reason')}"
    )
    lines.append(
        "Plan: " + ", ".join(
            f"{key}={value}" for key, value in plan.items()
            if key not in ("history_dir", "server")
        )
    )
    diagnostic = report.get("diagnostic_context", {})
    lines.append(
        "Diagnostic finding rule IDs: "
        + (", ".join(diagnostic.get("phase1_finding_rule_ids", [])) or "(none)")
    )
    lines.append("")

    aggregate = report.get("aggregate", {})
    lines.append("== Aggregate ==")
    lines.append(
        f"Status={aggregate.get('status')} runs_requested={aggregate.get('runs_requested')} "
        f"executed={aggregate.get('runs_executed')} complete={aggregate.get('runs_complete')} "
        f"incomplete={aggregate.get('runs_incomplete')} failed={aggregate.get('runs_failed')} "
        f"cancelled={aggregate.get('runs_cancelled')} not_run={aggregate.get('runs_not_run', 0)}"
    )
    if aggregate.get("reason"):
        lines.append(f"Reason: {aggregate.get('reason')}")
    if report.get("mode") == "lan":
        lines.append(
            f"Direction={aggregate.get('direction')} protocol={aggregate.get('protocol')} "
            f"streams={aggregate.get('streams')} ({aggregate.get('stream_mode')})"
        )
        lines.extend(_render_stats("Throughput", aggregate.get("throughput", {})))
        lines.append(
            f"iperf3 retransmits: sample_count={aggregate.get('iperf3_retransmits', {}).get('sample_count')} "
            f"values={aggregate.get('iperf3_retransmits', {}).get('values')}"
        )
    else:
        lines.extend(_render_stats("Download", aggregate.get("download", {})))
        lines.extend(_render_stats("Upload", aggregate.get("upload", {})))
        provider = aggregate.get("provider_reported", {})
        lines.append(
            f"Provider-reported: latency={provider.get('latency_ms', {}).get('median_mbps')} ms, "
            f"jitter={provider.get('jitter_ms', {}).get('median_mbps')} ms, "
            f"packet_loss={provider.get('packet_loss_percent', {}).get('median_mbps')}%, source={provider.get('source')}"
        )
        lines.append(f"Locally measured latency/jitter/loss: {aggregate.get('local_latency')}")
        lines.append(f"Selected server fingerprints: {aggregate.get('selected_server_fingerprints')}")
    telemetry = aggregate.get("telemetry", {})
    tcp = telemetry.get("tcp_retransmissions", {})
    errors = telemetry.get("interface_errors_drops", {})
    cpu = telemetry.get("cpu", {})
    competing = telemetry.get("competing_activity", {})
    lines.append("Telemetry summary:")
    lines.append(
        f"  TCP retransmissions: status={tcp.get('status')} "
        f"ratio={tcp.get('retransmission_ratio')} "
        f"retrans_segments={tcp.get('retrans_segments_delta_total')}"
    )
    lines.append(
        f"  Interface errors/drops: status={errors.get('status')} "
        f"deltas={errors.get('deltas_total')}"
    )
    lines.append(
        f"  CPU: status={cpu.get('status')} median_busy={cpu.get('median_busy_percent')}% "
        f"max_per_core={cpu.get('max_per_core_busy_percent')}%"
    )
    lines.append(
        f"  Competing activity: status={competing.get('status')} "
        f"detected={competing.get('any_detected')}"
    )
    lines.append("")

    lines.append("== Runs ==")
    if not report.get("runs"):
        lines.append("  No benchmark runs executed.")
    for run in report.get("runs", []):
        measurement = run.get("measurement", {})
        lines.append(
            f"Run {run.get('run_index')}: status={run.get('status')} "
            f"started={run.get('started_at')} ended={run.get('ended_at')} "
            f"duration={run.get('duration_seconds')}s error={run.get('error')}"
        )
        lines.append(
            "  Measurement: " + ", ".join(
                f"{k}={v}" for k, v in measurement.items()
                if k not in ("error",)
            )
        )
        delta = run.get("telemetry_delta", {})
        io = delta.get("interface_io", {})
        lines.append(
            f"  Interface IO: status={io.get('status')} rx_bytes_delta={io.get('rx_bytes_delta')} "
            f"tx_bytes_delta={io.get('tx_bytes_delta')} errors_drops={io.get('errors_drops')}"
        )
        cpu = delta.get("cpu", {})
        lines.append(
            f"  CPU: status={cpu.get('status')} busy_percent={cpu.get('busy_percent')} "
            f"per_core={cpu.get('per_core_busy_percent')}"
        )
        tcp = delta.get("tcp", {})
        lines.append(
            f"  TCP: status={tcp.get('status')} retrans_delta={tcp.get('retrans_segs_delta')} "
            f"out_delta={tcp.get('out_segs_delta')} ratio={tcp.get('retransmission_ratio')} "
            f"cc={tcp.get('congestion_control')}"
        )
        comp = delta.get("competing_activity", {})
        lines.append(
            f"  Competing activity: status={comp.get('status')} detected={comp.get('detected')} "
            f"interfaces={comp.get('interfaces')}"
        )
        link = delta.get("link", {})
        lines.append(
            f"  Link: status={link.get('status')} carrier_before={link.get('carrier_before')} "
            f"carrier_after={link.get('carrier_after')} carrier_changes={link.get('carrier_changes_delta')} "
            f"driver_resets={link.get('driver_resets_delta')}"
        )
        lines.append("")

    lines.append("== Adaptive hypotheses (not automatic conclusions) ==")
    hypotheses = report.get("hypotheses", [])
    if not hypotheses:
        lines.append("  No adaptive hypotheses generated from the available observations.")
    for item in hypotheses:
        lines.append(
            f"  - [{item.get('severity')}][{item.get('status')}][confidence={item.get('confidence')}] "
            f"{item.get('title')} ({item.get('rule_id')})"
        )
        for evidence in item.get("evidence", []):
            lines.append(f"      evidence: {evidence}")
        lines.append(f"      explanation: {item.get('explanation')}")
        lines.append(f"      next step: {item.get('next_step')}")
    lines.append("")

    if report.get("history", {}).get("requested"):
        history = report.get("history", {})
        lines.append("== Local history ==")
        lines.append(f"Saved={history.get('saved')} path={history.get('record_path')} reason={history.get('reason')}")
        lines.append("")

    lines.append("== Limitations ==")
    for item in report.get("limitations", []):
        lines.append(f"  - {item}")
    lines.append("")
    lines.append("No configuration, driver, module, qdisc, sysctl, route or NetworkManager change was applied.")
    return "\n".join(lines) + "\n"
