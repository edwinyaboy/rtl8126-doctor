"""Opt-in local benchmark history storage and compatible-record comparison."""

from __future__ import annotations

import json
import os
from pathlib import Path
import uuid

from .benchmark_engine import BENCHMARK_REPORT_TYPE, BENCHMARK_SCHEMA_VERSION


class HistoryError(Exception):
    pass


def save_history_record(history_dir: str | Path, report: dict) -> Path:
    directory = Path(history_dir)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    name = f"benchmark-{report.get('generated_at', 'unknown')}-{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
    name = name.replace(":", "").replace("/", "").replace(" ", "_")
    target = directory / name
    tmp = directory / f".{name}.tmp"
    data = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        os.replace(tmp, target)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return target


def load_history_records(history_dir: str | Path) -> list[dict]:
    directory = Path(history_dir)
    if not directory.is_dir():
        raise HistoryError(f"history directory does not exist: {directory}")
    records = []
    for path in sorted(directory.glob("benchmark-*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HistoryError(f"cannot read history record {path.name}: {exc}") from exc
        if not isinstance(data, dict):
            raise HistoryError(f"history record {path.name} is not a JSON object")
        data["_history_path"] = str(path)
        records.append(data)
    records.sort(key=lambda item: (item.get("generated_at") or "", item.get("_history_path") or ""))
    return records


def load_report_file(path: str | Path) -> dict:
    file_path = Path(path)
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HistoryError(f"cannot read benchmark report {file_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise HistoryError(f"benchmark report {file_path} is not a JSON object")
    return data


def _as_float_equal(a, b) -> bool:
    try:
        return abs(float(a) - float(b)) < 1e-6
    except (TypeError, ValueError):
        return a == b


def _server_fingerprints(record: dict) -> list[str]:
    values = record.get("compatibility", {}).get("selected_server_fingerprints")
    if isinstance(values, list):
        return sorted(str(v) for v in values if v)
    values = record.get("aggregate", {}).get("selected_server_fingerprints")
    if isinstance(values, list):
        return sorted(str(v) for v in values if v)
    return []


def _condition_value(record: dict, key: str):
    compat = record.get("compatibility") or {}
    if key in compat:
        return compat.get(key)
    # Fallbacks for older/hand-constructed records.
    if key == "mode":
        return record.get("mode")
    if key == "interface_fingerprint":
        return record.get("interface_fingerprint")
    if key == "driver":
        return record.get("reference_kernel", {}).get("driver")
    if key == "kernel_release":
        return record.get("reference_kernel", {}).get("kernel_release")
    if key == "hardware_key":
        return record.get("hardware_key")
    return None


def _metric_comparison(base_stats: dict, cand_stats: dict) -> dict:
    b_median = base_stats.get("median_mbps") if isinstance(base_stats, dict) else None
    c_median = cand_stats.get("median_mbps") if isinstance(cand_stats, dict) else None
    b_count = base_stats.get("sample_count", 0) if isinstance(base_stats, dict) else 0
    c_count = cand_stats.get("sample_count", 0) if isinstance(cand_stats, dict) else 0
    result = {
        "baseline": {
            "sample_count": b_count,
            "median_mbps": b_median,
            "min_mbps": base_stats.get("min_mbps") if isinstance(base_stats, dict) else None,
            "max_mbps": base_stats.get("max_mbps") if isinstance(base_stats, dict) else None,
            "range_mbps": base_stats.get("range_mbps") if isinstance(base_stats, dict) else None,
            "relative_range_percent": base_stats.get("relative_range_percent") if isinstance(base_stats, dict) else None,
        },
        "candidate": {
            "sample_count": c_count,
            "median_mbps": c_median,
            "min_mbps": cand_stats.get("min_mbps") if isinstance(cand_stats, dict) else None,
            "max_mbps": cand_stats.get("max_mbps") if isinstance(cand_stats, dict) else None,
            "range_mbps": cand_stats.get("range_mbps") if isinstance(cand_stats, dict) else None,
            "relative_range_percent": cand_stats.get("relative_range_percent") if isinstance(cand_stats, dict) else None,
        },
        "delta_mbps": None,
        "delta_percent": None,
        "variation_threshold_mbps": None,
        "exceeds_run_to_run_variation": None,
        "verdict": "NO_COMPARABLE_DATA",
    }
    if not isinstance(b_median, (int, float)) or not isinstance(c_median, (int, float)):
        result["reason"] = "baseline or candidate has no numeric median for this metric"
        return result
    delta = float(c_median) - float(b_median)
    result["delta_mbps"] = round(delta, 6)
    result["delta_percent"] = round((delta / float(b_median)) * 100.0, 4) if b_median else None
    if b_count < 2 or c_count < 2:
        result["reason"] = "at least two measured runs are required on both sides to estimate run-to-run variation"
        result["verdict"] = "INSUFFICIENT_REPETITIONS"
        result["exceeds_run_to_run_variation"] = False
        return result
    b_range = base_stats.get("range_mbps") if isinstance(base_stats, dict) else None
    c_range = cand_stats.get("range_mbps") if isinstance(cand_stats, dict) else None
    if not isinstance(b_range, (int, float)) or not isinstance(c_range, (int, float)):
        result["reason"] = "run-to-run range unavailable for one side"
        result["verdict"] = "INSUFFICIENT_REPETITIONS"
        result["exceeds_run_to_run_variation"] = False
        return result
    threshold = max(float(b_range), float(c_range))
    result["variation_threshold_mbps"] = round(threshold, 6)
    exceeds = abs(delta) > threshold
    result["exceeds_run_to_run_variation"] = exceeds
    if not exceeds:
        result["verdict"] = "WITHIN_RUN_TO_RUN_VARIATION"
    elif delta > 0:
        result["verdict"] = "IMPROVEMENT_EXCEEDS_VARIATION"
    else:
        result["verdict"] = "REGRESSION_EXCEEDS_VARIATION"
    return result


def compare_benchmark_records(baseline: dict, candidate: dict) -> dict:
    incompatibilities: list[dict] = []
    warnings: list[str] = []

    def incompatible(field: str, reason: str, b_value=None, c_value=None):
        incompatibilities.append(
            {
                "field": field,
                "reason": reason,
                "baseline": b_value,
                "candidate": c_value,
            }
        )

    for label, record in (("baseline", baseline), ("candidate", candidate)):
        if record.get("report_type") not in (None, BENCHMARK_REPORT_TYPE):
            incompatible("report_type", f"{label} is not an rtl8126-doctor benchmark report", record.get("report_type"), None)
        if record.get("mode") not in ("lan", "wan"):
            incompatible("mode", f"{label} is not a completed LAN or WAN benchmark report (mode={record.get('mode')})", record.get("mode"), None)
        elif record.get("status") != "COMPLETE":
            incompatible("status", f"{label} overall status is {record.get('status')}, not COMPLETE; incomplete/failed runs are not compared as valid results", record.get("status"), None)

    exact_fields = (
        "mode", "transport", "protocol", "interface_fingerprint", "hardware_key",
        "endpoint_fingerprint", "direction", "streams", "duration_seconds",
        "warmup_seconds", "driver", "kernel_release", "server_selection",
        "qdisc_fingerprint", "qdisc_classification", "tcp_congestion_control",
        "offloads_fingerprint", "link_speed_mbps", "link_autoneg", "link_duplex",
    )
    for field in exact_fields:
        b_val = _condition_value(baseline, field)
        c_val = _condition_value(candidate, field)
        if field in ("duration_seconds", "warmup_seconds") and b_val is not None and c_val is not None:
            equal = _as_float_equal(b_val, c_val)
        else:
            equal = b_val == c_val
        if not equal:
            reason = f"{field} differs"
            if field == "driver":
                reason = "driver differs; results may reflect different driver behavior rather than the tested change"
            elif field == "kernel_release":
                reason = "kernel release differs; results are not from comparable kernels"
            elif field == "endpoint_fingerprint":
                reason = "benchmark endpoint/server differs"
            incompatible(field, reason, b_val, c_val)

    if _condition_value(baseline, "mode") == "wan" and _condition_value(candidate, "mode") == "wan":
        b_servers = _server_fingerprints(baseline)
        c_servers = _server_fingerprints(candidate)
        if b_servers != c_servers:
            incompatible(
                "selected_server_fingerprints",
                "Ookla selected-server fingerprints differ or are unavailable; server selection is not comparable",
                b_servers,
                c_servers,
            )
    b_comp = baseline.get("aggregate", {}).get("telemetry", {}).get("competing_activity", {})
    c_comp = candidate.get("aggregate", {}).get("telemetry", {}).get("competing_activity", {})
    if b_comp.get("any_detected") is True or c_comp.get("any_detected") is True:
        incompatible(
            "competing_network_activity",
            "competing network activity was detected during at least one side; network conditions are not comparable",
            b_comp.get("any_detected"),
            c_comp.get("any_detected"),
        )
    elif b_comp.get("any_detected") is None or c_comp.get("any_detected") is None:
        warnings.append("competing network activity could not be determined for one or both records")

    metrics: dict[str, dict] = {}
    mode = _condition_value(baseline, "mode") if _condition_value(baseline, "mode") == _condition_value(candidate, "mode") else None
    if mode == "lan":
        metrics["throughput"] = _metric_comparison(
            baseline.get("aggregate", {}).get("throughput", {}),
            candidate.get("aggregate", {}).get("throughput", {}),
        )
    elif mode == "wan":
        metrics["download"] = _metric_comparison(
            baseline.get("aggregate", {}).get("download", {}),
            candidate.get("aggregate", {}).get("download", {}),
        )
        metrics["upload"] = _metric_comparison(
            baseline.get("aggregate", {}).get("upload", {}),
            candidate.get("aggregate", {}).get("upload", {}),
        )

    compatible = not incompatibilities
    if not compatible:
        overall = "INCOMPATIBLE"
        beneficial = False
    else:
        verdicts = [metric["verdict"] for metric in metrics.values()]
        if not verdicts or any(v in ("NO_COMPARABLE_DATA", "INSUFFICIENT_REPETITIONS") for v in verdicts):
            overall = "INSUFFICIENT_REPETITIONS"
            beneficial = False
        elif any(v == "REGRESSION_EXCEEDS_VARIATION" for v in verdicts):
            overall = "REGRESSION_EXCEEDS_VARIATION"
            beneficial = False
        elif all(v in ("IMPROVEMENT_EXCEEDS_VARIATION", "WITHIN_RUN_TO_RUN_VARIATION") for v in verdicts) and any(
            v == "IMPROVEMENT_EXCEEDS_VARIATION" for v in verdicts
        ):
            overall = "IMPROVEMENT_EXCEEDS_VARIATION"
            beneficial = True
        else:
            overall = "WITHIN_RUN_TO_RUN_VARIATION"
            beneficial = False

    return {
        "comparison_type": "rtl8126-doctor-benchmark-comparison",
        "schema_version": BENCHMARK_SCHEMA_VERSION,
        "compatible": compatible,
        "overall_verdict": overall,
        "beneficial": beneficial,
        "incompatibilities": incompatibilities,
        "warnings": warnings,
        "metrics": metrics,
        "baseline": {
            "generated_at": baseline.get("generated_at"),
            "mode": baseline.get("mode"),
            "status": baseline.get("status"),
            "target": baseline.get("target"),
            "compatibility": baseline.get("compatibility"),
            "aggregate_status": baseline.get("aggregate", {}).get("status"),
        },
        "candidate": {
            "generated_at": candidate.get("generated_at"),
            "mode": candidate.get("mode"),
            "status": candidate.get("status"),
            "target": candidate.get("target"),
            "compatibility": candidate.get("compatibility"),
            "aggregate_status": candidate.get("aggregate", {}).get("status"),
        },
        "rule": "An improvement is declared only when records are compatible, both sides have at least two runs, and the median change exceeds the larger of the baseline/candidate run-to-run ranges.",
    }


_CONTROLLED_ALLOWED_FIELDS = {
    "tcp_congestion_control": ("tcp_congestion_control",),
    "qdisc": ("qdisc_fingerprint", "qdisc_classification"),
    "driver": ("driver",),
    "kernel": ("kernel_release",),
    "offloads": ("offloads_fingerprint",),
    "link_autonegotiation": ("link_autoneg", "link_speed_mbps", "link_duplex"),
}


def compare_controlled_experiment(baseline: dict, candidate: dict, declared_change: dict) -> dict:
    """Controlled-experiment comparison.

    Strict historical comparison still requires all environment fields to match.
    This function permits only the single declared experimental variable to differ
    and verifies baseline/candidate observed values match the declared from/to.
    """
    variable = declared_change.get("variable")
    expected_from = declared_change.get("from")
    expected_to = declared_change.get("to")
    rejections: list[dict] = []
    allowed = _CONTROLLED_ALLOWED_FIELDS.get(variable)
    if allowed is None:
        rejections.append(
            {
                "field": "declared_change.variable",
                "reason": f"unsupported controlled experiment variable: {variable!r}",
                "baseline": None,
                "candidate": None,
            }
        )
        allowed = ()
    b_compat = baseline.get("compatibility") or {}
    c_compat = candidate.get("compatibility") or {}

    def observed(record_compat: dict, field: str):
        return record_compat.get(field)

    if variable == "qdisc":
        observed_b = observed(b_compat, "qdisc_classification")
        observed_c = observed(c_compat, "qdisc_classification")
    elif variable == "offloads":
        observed_b = observed(b_compat, "offloads_fingerprint")
        observed_c = observed(c_compat, "offloads_fingerprint")
    else:
        field = allowed[0] if allowed else ""
        observed_b = observed(b_compat, field)
        observed_c = observed(c_compat, field)
    if not rejections:
        if expected_from is None or expected_to is None or str(expected_from) == str(expected_to):
            rejections.append(
                {
                    "field": "declared_change",
                    "reason": "controlled experiment must declare distinct non-null from/to values",
                    "baseline": expected_from,
                    "candidate": expected_to,
                }
            )
        else:
            if str(observed_b) != str(expected_from):
                rejections.append(
                    {
                        "field": f"declared_change.{variable}.baseline",
                        "reason": f"baseline observed value {observed_b!r} does not match declared from {expected_from!r}",
                        "baseline": observed_b,
                        "candidate": None,
                    }
                )
            if str(observed_c) != str(expected_to):
                rejections.append(
                    {
                        "field": f"declared_change.{variable}.candidate",
                        "reason": f"candidate observed value {observed_c!r} does not match declared to {expected_to!r}",
                        "baseline": None,
                        "candidate": observed_c,
                    }
                )
        if allowed and variable not in ("tcp_congestion_control", "driver", "kernel"):
            # Fingerprint variables must actually change; classification changes are
            # verified through their fingerprint/values.
            if variable == "qdisc":
                if b_compat.get("qdisc_fingerprint") == c_compat.get("qdisc_fingerprint") and expected_from != expected_to:
                    rejections.append(
                        {
                            "field": "qdisc_fingerprint",
                            "reason": "declared qdisc change was not observed in the qdisc fingerprint",
                            "baseline": b_compat.get("qdisc_fingerprint"),
                            "candidate": c_compat.get("qdisc_fingerprint"),
                        }
                    )
            elif variable == "offloads":
                if b_compat.get("offloads_fingerprint") == c_compat.get("offloads_fingerprint"):
                    rejections.append(
                        {
                            "field": "offloads_fingerprint",
                            "reason": "declared offloads change was not observed",
                            "baseline": b_compat.get("offloads_fingerprint"),
                            "candidate": c_compat.get("offloads_fingerprint"),
                        }
                    )
            elif variable == "link_autonegotiation":
                if b_compat.get("link_autoneg") == c_compat.get("link_autoneg"):
                    rejections.append(
                        {
                            "field": "link_autoneg",
                            "reason": "declared link autonegotiation change was not observed",
                            "baseline": b_compat.get("link_autoneg"),
                            "candidate": c_compat.get("link_autoneg"),
                        }
                    )

    normalized_candidate = json.loads(json.dumps(candidate))
    norm_compat = normalized_candidate.setdefault("compatibility", {})
    for field in allowed:
        if field in b_compat:
            norm_compat[field] = b_compat[field]
    strict = compare_benchmark_records(baseline, normalized_candidate)
    incompatibilities = strict.get("incompatibilities", []) + rejections
    # Also catch declared-variable correlation changes if strict had normalized them:
    # unrelated fields are exactly those remaining in strict incompatibilities.
    compatible = strict.get("compatible", False) and not rejections
    result = {
        "comparison_type": "rtl8126-doctor-controlled-experiment-comparison",
        "schema_version": BENCHMARK_SCHEMA_VERSION,
        "declared_change": declared_change,
        "compatible": compatible,
        "overall_verdict": strict.get("overall_verdict") if compatible else "INCOMPATIBLE",
        "beneficial": bool(strict.get("beneficial")) if compatible else False,
        "incompatibilities": incompatibilities if not compatible else [],
        "unrelated_environment_changes": [
            item for item in strict.get("incompatibilities", [])
            if item.get("field") not in allowed and item.get("field") not in ("status", "report_type")
        ],
        "warnings": strict.get("warnings", []),
        "metrics": strict.get("metrics", {}),
        "baseline": strict.get("baseline"),
        "candidate": strict.get("candidate"),
        "rule": "Only the declared experiment variable may differ; every other benchmark/condition/environment fingerprint must match, and the declared from/to values must be observed.",
    }
    return result
