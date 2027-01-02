"""CLI for repair planning, experiments, status, rollback and best-known records."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from . import __version__
from .benchmark_history import HistoryError, load_report_file
from .detect import DoctorRoot
from .privacy import Redactor
from .human_messages import (
    candidate_message,
    dedupe_plain,
    plain_error,
    plain_reason,
    status_message,
)
from .human_style import HumanStyle, color_enabled, wrap_lines
from .repair_engine import (
    REPAIR_SCHEMA_VERSION,
    StateStore,
    _require_root_live,
    _safe_journal_summary,
    _utc_now,
    candidate_plan,
    build_repair_context,
    live_repair_state_snapshot,
    repair_rollback_summary,
    persist_experiment,
    pending_recovery_summary,
    recover_incomplete_experiments,
    restore_best_known,
    rollback_latest_or_id,
    run_experiment,
    run_guided_session,
    ApprovalRequired,
    CriticalRefused,
    RepairError,
    RepairRefused,
)
from .repair_registry import Risk, get_candidate

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_REFUSED = 4
EXIT_APPROVAL_REQUIRED = 5
EXIT_CRITICAL_REFUSED = 6
EXIT_NEEDS_ATTENTION = 7


def add_repair_parser(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "repair",
        help="plan, run, review and roll back controlled repairs",
        description=(
            "Plan and test one reversible repair at a time. Planning and status only "
            "read information. Applying or rolling back a repair needs administrator "
            "(root) privileges; recover, rollback or restore-best must be run explicitly "
            "after an interrupted repair or reboot. Most repairs need a benchmark report "
            "to compare against; the qdisc pacing repair can run without one. High-risk "
            "repairs need individual approval and critical boot changes are always refused. "
            "No change is made persistent automatically."
        ),
    )
    parser.add_argument(
        "action", nargs="?", default=None,
        choices=("plan", "status", "recover", "rollback", "restore-best", "persist", "experiment"),
        help="repair action (or use --guided for a guided session)",
    )
    parser.add_argument("--guided", action="store_true", help="try eligible repairs one at a time, up to --max-experiments")
    parser.add_argument("--candidate", help="repair ID to run with --candidate")
    parser.add_argument("--baseline", help="benchmark JSON report to compare the repair against")
    parser.add_argument("--interface", help="RTL8126 interface to use (checked before changing anything)")
    parser.add_argument("--benchmark-server", help="iperf3 server for the repair benchmark (must match the baseline)")
    parser.add_argument("--benchmark-server-id", help="Ookla speed-test server ID for the repair benchmark (must match the baseline)")
    parser.add_argument("--approve-high", action="append", default=[], metavar="CANDIDATE_ID",
                        help="explicitly approve one high-risk repair ID (repeatable)")
    parser.add_argument("--max-experiments", type=int, default=1,
                        help="maximum repairs to try in a guided session (default 1)")
    parser.add_argument("--save-best", action="store_true",
                        help="save a local best-known configuration after a successful repair")
    parser.add_argument(
        "--experiment",
        help="repair ID for rollback or persist; rollback defaults to the most recent successful repair",
    )
    parser.add_argument("--approve-persist", action="store_true",
                        help="explicitly approve saving a successful TCP repair across reboots")
    parser.add_argument("--retry-failed", action="store_true",
                        help="retry a failed or inconclusive repair even if conditions have not changed")
    parser.add_argument("--format", choices=("human", "json"), default="human")
    parser.add_argument("--json", action="store_true", help="shortcut for --format json")
    parser.add_argument("--include-sensitive", action="store_true",
                        help="opt in to unredacted identifiers in report output (never credentials)")
    return parser


def _output(report: dict, fmt: str) -> None:
    if fmt == "json":
        sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(_render_repair_human(report, color=color_enabled(sys.stdout)))


def _paint(style: HumanStyle, tone: str, text: str) -> str:
    if tone == "critical":
        return style.critical(text)
    if tone == "warning":
        return style.warning(text)
    if tone == "ok":
        return style.ok(text)
    if tone == "bold":
        return style.bold(text)
    return style.info(text)


def _wrap_label(text: str, label: str, *, indent: str = "      ") -> list[str]:
    initial = f"{indent}{label} "
    return wrap_lines(text, width=84, initial=initial, subsequent=" " * len(initial))


def _plain_change(change) -> str:
    if not isinstance(change, dict):
        return ""
    variable = str(change.get("variable") or "").strip()
    old = change.get("from")
    new = change.get("to")
    labels = {
        "qdisc": "Queue rule",
        "tcp_congestion_control": "TCP congestion control",
        "link_autonegotiation": "Automatic link negotiation",
        "driver": "Network driver",
        "kernel": "Kernel",
        "offloads": "Network offload settings",
    }
    value_labels = {
        "recoverable_mq1_fq_codel": "standard fq_codel layout",
        "desired_fq_pacing": "fq pacing layout",
        "fq_codel": "fq_codel",
        "fq": "fq",
        "cubic": "cubic",
        "bbr": "BBR",
        "r8169": "built-in r8169 driver",
        "r8126": "Realtek r8126 driver",
        "on": "on",
        "off": "off",
    }
    def value_text(value):
        if value is None:
            return "not available"
        key = str(value)
        return value_labels.get(key, key.replace("_", " "))
    label = labels.get(variable, variable.replace("_", " ").capitalize() or "Setting")
    if old is None and new is None:
        return label
    return f"{label}: {value_text(old)} -> {value_text(new)}"


def _evaluation_sentence(evaluation) -> str:
    if not isinstance(evaluation, dict):
        return ""
    classification = str(evaluation.get("classification") or "").upper()
    sentences = {
        "VALIDATED_CONFIGURATION": "The change passed its safety checks. No speed test was run.",
        "PERFORMANCE_IMPROVEMENT": "The speed test improved, so the change was kept.",
        "PERFORMANCE_REGRESSION": "The speed test got worse, so the change was undone.",
        "STABILITY_REGRESSION": "The connection became less stable during testing, so the change was undone.",
        "INCONCLUSIVE_EXCESSIVE_VARIABILITY": "The speed-test results varied too much to judge, so the change was not kept.",
        "INCONCLUSIVE_INSUFFICIENT_REPETITIONS": "There were not enough test runs to judge the change, so it was not kept.",
        "INCONCLUSIVE_STABILITY_UNAVAILABLE": "Stability could not be checked, so the change was not kept.",
        "INCONCLUSIVE_WITHIN_VARIATION": "The speed test showed no clear difference, so the change was not kept.",
        "POST_APPLY_VALIDATION_FAILED": "The safety check after the change failed, so it was undone.",
        "INTERRUPTED": "The test was interrupted before it could finish.",
        "APPLY_FAILED": "The change could not be applied.",
        "ALREADY_AT_TARGET": "The setting was already at the recommended value.",
        "ALREADY_AT_BEST_KNOWN": "The setting already matches the saved best-known configuration.",
        "RESTORED_BEST_KNOWN": "The saved best-known configuration was restored.",
        "INCOMPATIBLE": "The before and after tests were not comparable under the same conditions.",
    }
    return sentences.get(classification, "")


def _rollback_sentence(rollback) -> str:
    if not isinstance(rollback, dict):
        return ""
    reason = str(rollback.get("reason") or "").lower()
    if rollback.get("idempotent"):
        return "The original settings were already in place; no extra change was needed."
    if reason == "explicit rollback request":
        return "It was undone because a rollback was requested."
    if reason == "interrupted experiment recovery":
        return "It was undone because the earlier repair was interrupted."
    if reason == "post-apply validation failed":
        return "It was undone because the safety check after the change failed."
    if "regression" in reason:
        return "It was undone because the change did not test well."
    if reason:
        return "It was undone automatically."
    return ""


def _primary_reason(reasons) -> str:
    plain = dedupe_plain(plain_reason(reason) for reason in reasons or [])
    for reason in plain:
        if "baseline" not in reason.lower():
            return reason
    return plain[0] if plain else ""


def _render_plan_human(report: dict, style: HumanStyle) -> list[str]:
    lines: list[str] = []
    plan = report.get("plan") or {}
    candidates = list(plan.get("candidates") or [])
    eligible = [entry for entry in candidates if entry.get("eligible")]
    not_ready = [entry for entry in candidates if not entry.get("eligible")]
    excluded = list(plan.get("excluded_critical") or [])

    count = len(eligible)
    if count:
        lines.append(style.ok(f"Result: {count} repair{'s' if count != 1 else ''} can be tried now."))
    else:
        lines.append(style.warning("Result: No repair can be tried right now."))
    baseline = plan.get("baseline_validation") or {}
    if baseline.get("valid"):
        lines.append(style.dim("  Speed-test baseline: supplied."))
    else:
        errors = baseline.get("errors") or []
        if not errors or any("no baseline" in str(item).lower() for item in errors):
            lines.append(style.dim("  Speed-test baseline: not supplied."))
        else:
            lines.append(style.dim("  Speed-test baseline: supplied, but not usable for this plan."))
    lines.append("")

    if eligible:
        lines.append(style.heading("READY TO TRY"))
        for entry in eligible:
            cand = entry.get("candidate") or {}
            cid = str(cand.get("id") or "")
            name, description, _benefit = candidate_message(cid, cand)
            risk = str(cand.get("risk") or "").upper()
            risk_text = {
                "LOW": "low risk",
                "MODERATE": "moderate risk",
                "HIGH": "higher risk - needs explicit approval",
                "CRITICAL": "not allowed",
            }.get(risk, (risk.lower() + " risk") if risk else "risk unknown")
            requirement = str(entry.get("benchmark_requirement") or "").upper()
            baseline_text = {
                "REQUIRED": "needs a speed-test baseline first",
                "OPTIONAL": "speed-test baseline optional",
                "NOT_REQUIRED": "no speed-test baseline needed",
            }.get(requirement, "")
            lines.append(style.ok(f"  - {name}"))
            detail = risk_text + (f"; {baseline_text}" if baseline_text else "") + "."
            lines.append("    " + detail[0].upper() + detail[1:])
            if description:
                lines.extend(wrap_lines(description, width=84, initial="    ", subsequent="    "))
            lines.append(style.dim(f"    Command ID: {cid}"))
        lines.append("")

    if not_ready:
        lines.append(style.heading("NOT AVAILABLE NOW"))
        for entry in not_ready:
            cand = entry.get("candidate") or {}
            cid = str(cand.get("id") or "")
            name, _description, _benefit = candidate_message(cid, cand)
            reason = _primary_reason(entry.get("reasons"))
            if not reason:
                reason = "This repair is not recommended right now."
            lines.extend(wrap_lines(
                reason,
                width=84,
                initial=f"  - {name}: ",
                subsequent="    ",
            ))
        lines.append("")

    if excluded:
        lines.append(style.heading("NEVER RUN AUTOMATICALLY"))
        for item in excluded:
            cid = str(item.get("candidate_id") or item.get("id") or "")
            name, _description, benefit = candidate_message(cid, item)
            detail = benefit or "This could stop the computer from starting or recovering."
            lines.extend(wrap_lines(
                detail,
                width=84,
                initial=f"  - {name}: ",
                subsequent="    ",
            ))
        lines.append("")

    lines.append(style.dim("This was only a plan. Nothing on this computer was changed."))
    lines.append(style.dim("Full technical report: rerun the same command with --json."))
    return lines


def _render_experiment_human(exp: dict, style: HumanStyle) -> list[str]:
    lines: list[str] = []
    cid = str(exp.get("candidate_id") or "")
    name, _description, _benefit = candidate_message(cid)
    status = str(exp.get("status") or "UNKNOWN").upper()
    label, meaning, tone = status_message(status)
    if name and cid:
        lines.append(style.bold(f"  {name}"))
    elif cid:
        lines.append(style.bold(f"  {cid}"))
    lines.append(_paint(style, tone, f"  Result: {label}"))
    if meaning:
        lines.extend(wrap_lines(meaning, width=84, initial="    ", subsequent="    "))
    evaluation_sentence = _evaluation_sentence(exp.get("evaluation"))
    classification = str((exp.get("evaluation") or {}).get("classification") or "").upper()
    if evaluation_sentence and classification != "VALIDATED_CONFIGURATION":
        lines.extend(wrap_lines(
            evaluation_sentence,
            width=84,
            initial="    Test outcome: ",
            subsequent="                  ",
        ))
    if exp.get("error"):
        lines.extend(wrap_lines(plain_error(exp.get("error")), width=84, initial="    Problem: ", subsequent="             "))
    change = _plain_change(exp.get("declared_change"))
    if change:
        lines.extend(wrap_lines(change, width=84, initial="    Change: ", subsequent="            "))
    if exp.get("manual_recovery") or exp.get("qdisc_restored") is False:
        lines.append(style.warning("    Manual recovery may be needed. Do not delete the saved backup."))
        lines.append(style.dim("    The full technical report (--json) has the recovery details."))
    attention = []
    for item in exp.get("environment_attention") or []:
        if isinstance(item, dict):
            attention.append(str(item.get("reason") or item.get("message") or item))
        else:
            attention.append(str(item))
    interface_attention = exp.get("interface_attention")
    if isinstance(interface_attention, dict) and str(interface_attention.get("status") or "").upper() not in ("", "OK"):
        attention.append("The network interface needs attention.")
    if attention:
        lines.append("    Needs attention:")
        for item in attention[:3]:
            lines.extend(wrap_lines(item, width=84, initial="      - ", subsequent="        "))
    return lines


def _render_status_human(report: dict, style: HumanStyle) -> list[str]:
    lines: list[str] = []
    experiments = list(report.get("experiments") or [])
    pending = list(report.get("pending_recovery") or [])
    applied = [
        exp for exp in experiments
        if str(exp.get("status") or "").upper() in ("KEPT", "VALIDATED")
    ]
    if applied:
        lines.append(style.warning(
            f"Result: {len(applied)} repair change{'s' if len(applied) != 1 else ''} "
            f"from RTL8126 Doctor {'are' if len(applied) != 1 else 'is'} currently active."
        ))
        lines.append(style.dim("  Active until the next reboot or until you roll it back."))
    elif experiments:
        lines.append(style.ok("Result: No repair changes are currently active."))
        if report.get("rollback_verified") is True:
            lines.append(style.dim("  The most recent repair was rolled back and the original settings were restored."))
    else:
        lines.append(style.ok("Result: No repairs have been run yet."))
        lines.append(style.dim("  Nothing has been changed by RTL8126 Doctor."))
    if report.get("recovery_required"):
        lines.append(style.warning("  Attention needed: an earlier repair needs recovery."))
        lines.append(style.dim("  Run: sudo ./rtl8126-doctor repair recover"))
    if report.get("journal_errors"):
        lines.append(style.warning("  Some saved repair records could not be read. The full report has details."))
    lines.append("")

    if pending:
        lines.append(style.heading("NEEDS ATTENTION"))
        for item in pending:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("candidate_id") or "")
            name, _, _ = candidate_message(cid)
            title = name if cid else "Saved repair record"
            status_text = str(item.get("status") or "needs attention").replace("_", " ").lower()
            lines.append(style.warning(f"  - {title}: {status_text}"))
        lines.append("")

    if experiments:
        lines.append(style.heading("REPAIR HISTORY"))
        for exp in experiments:
            lines.extend(_render_experiment_human(exp, style))
            lines.append("")

    lines.append(style.dim("The status command changes nothing."))
    lines.append(style.dim("Full technical report: rerun the same command with --json."))
    return lines


def _render_recovery_human(report: dict, style: HumanStyle) -> list[str]:
    lines: list[str] = []
    recovered = list(report.get("recovered") or [])
    manual = [item for item in recovered if isinstance(item, dict) and item.get("action") == "manual_required"]
    if manual:
        lines.append(style.warning("Result: Some interrupted repairs still need attention."))
    elif recovered:
        lines.append(style.ok("Result: Interrupted repair records were cleaned up."))
    else:
        lines.append(style.ok("Result: Nothing needed recovery."))
    if report.get("changed_configuration"):
        lines.append(style.dim("  Any unfinished changes were rolled back to the original settings."))
    lines.append("")
    if recovered:
        lines.append(style.heading("WHAT WAS FOUND"))
        for item in recovered:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("candidate_id") or "")
            name, _, _ = candidate_message(cid)
            status = str(item.get("status") or "UNKNOWN").upper()
            label, _meaning, tone = status_message(status)
            title = name if cid else "Saved repair record"
            lines.append(_paint(style, tone, f"  - {title}: {label}"))
            if item.get("manual_recovery"):
                lines.append(style.warning("      Manual recovery is needed. Do not delete the saved backup."))
                lines.append(style.dim("      The full technical report (--json) has the recovery details."))
        lines.append("")
    lines.append(style.dim("Full technical report: rerun the same command with --json."))
    return lines


def _render_guided_human(report: dict, style: HumanStyle) -> list[str]:
    lines: list[str] = []
    session = report.get("session") or {}
    experiments = list(session.get("experiments") or [])
    status = str(session.get("status") or report.get("status") or "UNKNOWN").upper()
    if status == "COMPLETED":
        lines.append(style.ok("Result: The guided repair session finished."))
    elif status == "AWAITING_APPROVAL" or report.get("awaiting_approval"):
        lines.append(style.warning("Result: A repair is waiting for your approval."))
        if report.get("awaiting_approval"):
            approval_name, _, _ = candidate_message(str(report.get("awaiting_approval")))
            lines.append(style.dim(f"  Approval needed for: {approval_name}"))
    else:
        lines.append(style.warning(f"Result: {status.replace('_', ' ').title()}"))
    reason = session.get("stopped_reason")
    if reason:
        lines.append(style.dim(f"  Session note: {str(reason).replace('_', ' ')}"))
    lines.append("")
    if experiments:
        lines.append(style.heading("REPAIRS TRIED"))
        for exp in experiments:
            lines.extend(_render_experiment_human(exp, style))
            lines.append("")
    lines.append(style.dim("Full technical report: rerun the same command with --json."))
    return lines


def _render_repair_human(report: dict, color: bool = False) -> str:
    style = HumanStyle(color)
    action = str(report.get("action") or report.get("mode") or "").strip()
    titles = {
        "plan": "Repair plan (read-only)",
        "status": "Repair status (read-only)",
        "rollback": "Repair rollback",
        "recover": "Repair recovery",
        "experiment": "Repair result",
        "guided": "Guided repair",
        "persist": "Save repair for reboot",
        "restore-best": "Restore saved repair",
    }
    lines = [style.title(f"RTL8126 Doctor {__version__}")]
    lines.append(style.dim(titles.get(action, "Repair report")))
    lines.append("")

    status = str(report.get("status") or "").upper()
    error = report.get("error")
    if error or status in ("REFUSED", "AWAITING_APPROVAL", "AWAITING_HIGH_RISK_APPROVAL", "CRITICAL_REFUSED", "INCOMPATIBLE_HARDWARE", "INCOMPATIBLE_ENVIRONMENT", "DRIFT_REFUSED"):
        lines.append(style.warning("Result: Repair was not run."))
        if error:
            lines.extend(wrap_lines(plain_error(error), width=84, initial="  Reason: ", subsequent="          "))
        for reason in dedupe_plain(plain_reason(item) for item in report.get("reasons") or []):
            if reason and str(reason) not in str(error or ""):
                lines.extend(wrap_lines(reason, width=84, initial="  - ", subsequent="    "))
        if report.get("awaiting_approval"):
            approval_name, _, _ = candidate_message(str(report.get("awaiting_approval")))
            lines.append(style.dim(f"  Approval is needed for: {approval_name}"))
        lines.append("")
        lines.append(style.dim("Nothing on this computer was changed."))
        lines.append(style.dim("Full technical report: rerun the same command with --json."))
        return "\n".join(lines).rstrip() + "\n"

    if action == "plan" and report.get("plan"):
        lines.extend(_render_plan_human(report, style))
    elif action == "status":
        lines.extend(_render_status_human(report, style))
    elif action == "recover":
        lines.extend(_render_recovery_human(report, style))
    elif action == "guided" or report.get("session"):
        lines.extend(_render_guided_human(report, style))
    elif report.get("experiment") and isinstance(report["experiment"], dict):
        exp = report["experiment"]
        if action == "rollback":
            rollback_status = str(report.get("status") or "").upper()
            if rollback_status == "ROLLED_BACK":
                if report.get("changed_configuration"):
                    lines.append(style.ok("Result: The repair was rolled back. The original settings are back."))
                else:
                    lines.append(style.ok("Result: The original settings were already in place."))
            elif rollback_status in ("ROLLBACK_FAILED", "ROLLBACK_BLOCKED_DRIFT"):
                lines.append(style.critical("Result: Rollback did not finish. Some changes may still be active."))
            else:
                label, _, tone = status_message(rollback_status)
                lines.append(_paint(style, tone, f"Result: {label}"))
            change = _plain_change(exp.get("declared_change"))
            if change:
                lines.extend(wrap_lines(change, width=84, initial="  Change: ", subsequent="          "))
            if exp.get("manual_recovery"):
                lines.append(style.warning("  Manual recovery is needed. Do not delete the saved backup."))
                lines.append(style.dim("  The full technical report (--json) has the recovery details."))
            lines.append("")
        else:
            label, meaning, tone = status_message(str(exp.get("status") or status).upper())
            lines.append(_paint(style, tone, f"Result: {label}"))
            if meaning:
                lines.extend(wrap_lines(meaning, width=84, initial="  ", subsequent="  "))
            lines.append("")
            lines.extend(_render_experiment_human(exp, style))
            lines.append("")
        lines.append(style.dim("Nothing is made permanent across reboots unless you explicitly save it."))
        lines.append(style.dim("Full technical report: rerun the same command with --json."))
    elif report.get("experiments"):
        lines.extend(_render_status_human(report, style))
    else:
        label, meaning, tone = status_message(status)
        lines.append(_paint(style, tone, f"Result: {label}"))
        if meaning:
            lines.extend(wrap_lines(meaning, width=84, initial="  ", subsequent="  "))
        for reason in dedupe_plain(plain_reason(item) for item in report.get("reasons") or []):
            lines.extend(wrap_lines(reason, width=84, initial="  - ", subsequent="    "))
        lines.append("")
        lines.append(style.dim("Nothing is made permanent across reboots unless you explicitly save it."))
        lines.append(style.dim("Full technical report: rerun the same command with --json."))
    return "\n".join(lines).rstrip() + "\n"


def _redact_report(report: dict, redactor: Redactor) -> dict:
    return redactor.structure(report)


def _register_targets(redactor: Redactor, journals: list[dict], best: dict | None):
    for journal in journals:
        target = journal.get("target") or {}
        if target.get("interface"):
            redactor.token("iface", str(target["interface"]))
        if target.get("bdf"):
            redactor.token("pci", str(target["bdf"]))
        attention = journal.get("interface_attention") or {}
        for name in attention.get("observed_interfaces", []) or []:
            redactor.token("iface", str(name))
    if best:
        target = best.get("target") or {}
        if target.get("interface"):
            redactor.token("iface", str(target["interface"]))
        if target.get("bdf"):
            redactor.token("pci", str(target["bdf"]))


def _refusal_report(action: str, exc: RepairError, include_sensitive: bool = False) -> dict:
    return {
        "schema_version": REPAIR_SCHEMA_VERSION,
        "report_type": "rtl8126-doctor-repair-action",
        "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "repair"},
        "generated_at": _utc_now(),
        "action": action,
        "mode": action,
        "status": getattr(exc, "status", "REFUSED"),
        "error": str(exc),
        "reasons": getattr(exc, "reasons", [str(exc)]),
        "changed_configuration": False,
        "privacy": {"redacted": not include_sensitive, "include_sensitive": bool(include_sensitive), "credentials_collected": False},
        "candidate_id": getattr(exc, "candidate_id", None),
        "awaiting_approval": getattr(exc, "candidate_id", None) if isinstance(exc, ApprovalRequired) else None,
    }


def _exit_for_report(report: dict) -> int:
    status = report.get("status")
    if status in ("AWAITING_APPROVAL", "AWAITING_HIGH_RISK_APPROVAL"):
        return EXIT_APPROVAL_REQUIRED
    if status in ("CRITICAL_REFUSED", "CRITICAL"):
        return EXIT_CRITICAL_REFUSED
    if status in (
        "ROLLBACK_FAILED", "ROLLBACK_BLOCKED_DRIFT", "STOPPED_ROLLBACK_ATTENTION",
        "DRIFT_REFUSED", "FAILED", "ROLLING_BACK", "REBOOT_STALE",
    ):
        return EXIT_NEEDS_ATTENTION
    if status in ("REFUSED", "INCOMPATIBLE_HARDWARE", "INCOMPATIBLE_ENVIRONMENT"):
        return EXIT_REFUSED
    return EXIT_OK


def run_repair_cli(args) -> int:
    action = args.action
    if args.guided:
        if action not in (None, "experiment") or args.candidate:
            print("ERROR: --guided cannot be combined with a positional action or --candidate", file=sys.stderr)
            return EXIT_USAGE
        action = "guided"
    elif action is None:
        if args.candidate and args.baseline:
            action = "experiment"
        elif args.baseline and not args.candidate:
            action = "plan"
    if action is None:
        print("ERROR: choose plan, status, rollback, restore-best, persist, experiment or --guided", file=sys.stderr)
        return EXIT_USAGE
    fmt = "json" if args.json else args.format
    root = DoctorRoot()
    redactor = Redactor(root, include_sensitive=args.include_sensitive)
    store = StateStore(root)
    approve_high = set(args.approve_high or [])
    can_write = root.root != Path("/") or os.geteuid() == 0

    try:
        if action == "plan":
            ctx = build_repair_context(root, redactor, args.interface)
            baseline = load_report_file(args.baseline) if args.baseline else None
            plan = candidate_plan(ctx, baseline, store, retry_failed=args.retry_failed)
            report = {
                "schema_version": REPAIR_SCHEMA_VERSION,
                "report_type": "rtl8126-doctor-repair-action",
                "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "repair"},
                "generated_at": _utc_now(),
                "action": "plan",
                "status": "PLAN",
                "changed_configuration": False,
                "privacy": {"redacted": not args.include_sensitive, "include_sensitive": args.include_sensitive, "credentials_collected": False},
                "plan": plan,
            }
            report = _redact_report(report, redactor)
            _output(report, fmt)
            return EXIT_OK

        if action == "status":
            # Strictly read-only: never recover, rewrite journals, or touch
            # runtime configuration. Use explicit `repair recover` for that.
            journals = store.load_journals()
            best = store.load_best_known()
            _register_targets(redactor, journals, best)
            pending = pending_recovery_summary(store)
            live_configuration = live_repair_state_snapshot(root, redactor, args.interface)
            rollback_summary = repair_rollback_summary(journals, store)
            report = {
                "schema_version": REPAIR_SCHEMA_VERSION,
                "report_type": "rtl8126-doctor-repair-action",
                "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "repair"},
                "generated_at": _utc_now(),
                "action": "status",
                "status": "STATUS",
                "changed_configuration": False,
                "privacy": {"redacted": not args.include_sensitive, "include_sensitive": args.include_sensitive, "credentials_collected": False},
                "recovered": [],
                "pending_recovery": pending,
                "experiments": [_safe_journal_summary(item) for item in journals],
                "live_configuration": live_configuration,
                "best_known": best,
                **rollback_summary,
            }
            report = _redact_report(report, redactor)
            _output(report, fmt)
            return EXIT_OK

        if action == "recover":
            if not can_write:
                raise RepairRefused("recovery needs administrator (root) privileges; run the command with sudo")
            journals_before = store.load_journals()
            pending_before = pending_recovery_summary(store)
            _register_targets(redactor, journals_before, None)
            recovered = recover_incomplete_experiments(root, store, redactor)
            journals_after = store.load_journals()
            _register_targets(redactor, journals_after, None)
            report = {
                "schema_version": REPAIR_SCHEMA_VERSION,
                "report_type": "rtl8126-doctor-repair-action",
                "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "repair"},
                "generated_at": _utc_now(),
                "action": "recover",
                "status": "RECOVERED",
                "changed_configuration": any(item.get("status") == "ROLLED_BACK" for item in recovered),
                "privacy": {"redacted": not args.include_sensitive, "include_sensitive": args.include_sensitive, "credentials_collected": False},
                "pending_before": pending_before,
                "recovered": recovered,
                "journal_errors": list(store.journal_errors),
                "experiments": [_safe_journal_summary(item) for item in journals_after],
            }
            report = _redact_report(report, redactor)
            _output(report, fmt)
            if any(
                item.get("action") == "manual_required"
                or item.get("status") in ("ROLLBACK_FAILED", "ROLLBACK_BLOCKED_DRIFT")
                for item in recovered
            ):
                return EXIT_NEEDS_ATTENTION
            return EXIT_OK

        _require_root_live(root)

        if action in ("guided", "experiment"):
            if action == "experiment":
                if not args.candidate:
                    print("ERROR: experiment requires --candidate", file=sys.stderr)
                    return EXIT_USAGE
                try:
                    requested_candidate = get_candidate(args.candidate)
                except KeyError as exc:
                    raise RepairRefused(str(exc)) from exc
                if requested_candidate.risk == Risk.CRITICAL or requested_candidate.critical_refused:
                    raise CriticalRefused(requested_candidate.id)
                if requested_candidate.risk == Risk.HIGH and requested_candidate.id not in approve_high:
                    raise ApprovalRequired(requested_candidate.id)
                if not args.baseline and requested_candidate.id != "qdisc_mq_fq_pacing":
                    raise RepairRefused(
                        f"repair {requested_candidate.id} needs a benchmark baseline (--baseline REPORT.json); "
                        "only the qdisc pacing repair can run without one"
                    )
            baseline = load_report_file(args.baseline) if args.baseline else None
            if action == "experiment" and args.candidate:
                ctx = build_repair_context(root, redactor, args.interface)
                with store.transaction_lock():
                    if can_write:
                        recover_incomplete_experiments(root, store, redactor)
                    journal = run_experiment(
                        args.candidate, baseline, ctx, store,
                        approve_high=approve_high, save_best=args.save_best,
                        benchmark_server=args.benchmark_server,
                        benchmark_server_id=args.benchmark_server_id,
                        retry_failed=args.retry_failed,
                    )
                _register_targets(redactor, [journal], None)
                report = {
                    "schema_version": REPAIR_SCHEMA_VERSION,
                    "report_type": "rtl8126-doctor-repair-action",
                    "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "repair"},
                    "generated_at": _utc_now(),
                    "action": "experiment",
                    "status": journal.get("status"),
                    "changed_configuration": journal.get("status") in ("KEPT", "VALIDATED"),
                    "privacy": {"redacted": not args.include_sensitive, "include_sensitive": args.include_sensitive, "credentials_collected": False},
                    "experiment": _safe_journal_summary(journal),
                }
                report = _redact_report(report, redactor)
                _output(report, fmt)
                if journal.get("status") in (
                    "ROLLBACK_FAILED", "ROLLBACK_BLOCKED_DRIFT", "FAILED",
                    "ROLLING_BACK", "REBOOT_STALE",
                ):
                    return EXIT_NEEDS_ATTENTION
                return _exit_for_report(report)
            ctx = build_repair_context(root, redactor, args.interface)
            with store.transaction_lock():
                if can_write:
                    recover_incomplete_experiments(root, store, redactor)
                session = run_guided_session(
                    ctx, baseline, store, approve_high=approve_high,
                    max_experiments=args.max_experiments, save_best=args.save_best,
                    benchmark_server=args.benchmark_server,
                    benchmark_server_id=args.benchmark_server_id,
                    retry_failed=args.retry_failed,
                )
            journals = store.load_journals()
            _register_targets(redactor, journals, None)
            report = {
                "schema_version": REPAIR_SCHEMA_VERSION,
                "report_type": "rtl8126-doctor-repair-action",
                "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "repair"},
                "generated_at": _utc_now(),
                "action": "guided",
                "status": session.get("status"),
                "session": session,
                "awaiting_approval": session.get("awaiting_approval"),
                "changed_configuration": any(exp.get("status") in ("KEPT", "VALIDATED") for exp in session.get("experiments", [])),
                "privacy": {"redacted": not args.include_sensitive, "include_sensitive": args.include_sensitive, "credentials_collected": False},
            }
            report = _redact_report(report, redactor)
            _output(report, fmt)
            return _exit_for_report(report)

        if action == "rollback":
            journal = rollback_latest_or_id(root, redactor, store, args.experiment)
            _register_targets(redactor, [journal], None)
            rollback_summary = repair_rollback_summary(store.load_journals(), store)
            live_configuration = live_repair_state_snapshot(root, redactor, args.interface)
            rollback_info = journal.get("rollback") if isinstance(journal.get("rollback"), dict) else {}
            actually_restored = (
                journal.get("status") == "ROLLED_BACK"
                and not bool(rollback_info.get("idempotent"))
            )
            report = {
                "schema_version": REPAIR_SCHEMA_VERSION,
                "report_type": "rtl8126-doctor-repair-action",
                "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "repair"},
                "generated_at": _utc_now(),
                "action": "rollback",
                "status": journal.get("status"),
                "changed_configuration": actually_restored,
                "rollback_verified": bool(rollback_info.get("success")) if rollback_info else None,
                "recovery_required": journal.get("status") in ("ROLLBACK_FAILED", "ROLLBACK_BLOCKED_DRIFT"),
                "experiment": _safe_journal_summary(journal),
                "live_configuration": live_configuration,
                "privacy": {"redacted": not args.include_sensitive, "include_sensitive": args.include_sensitive, "credentials_collected": False},
            }
            report = _redact_report(report, redactor)
            _output(report, fmt)
            return _exit_for_report(report)

        if action == "restore-best":
            if not can_write:
                raise RepairRefused("restore-best needs administrator (root) privileges; run the command with sudo")
            journal = restore_best_known(root, redactor, store, approve_high=approve_high, requested_interface=args.interface)
            _register_targets(redactor, [journal], None)
            report = {
                "schema_version": REPAIR_SCHEMA_VERSION,
                "report_type": "rtl8126-doctor-repair-action",
                "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "repair"},
                "generated_at": _utc_now(),
                "action": "restore-best",
                "status": journal.get("status"),
                "changed_configuration": journal.get("status") == "KEPT",
                "experiment": _safe_journal_summary(journal),
                "privacy": {"redacted": not args.include_sensitive, "include_sensitive": args.include_sensitive, "credentials_collected": False},
            }
            report = _redact_report(report, redactor)
            _output(report, fmt)
            return _exit_for_report(report)

        if action == "persist":
            if not args.experiment:
                print("ERROR: persist requires --experiment ID", file=sys.stderr)
                return EXIT_USAGE
            journal = persist_experiment(args.experiment, root, store, approve_persist=args.approve_persist)
            _register_targets(redactor, [journal], None)
            report = {
                "schema_version": REPAIR_SCHEMA_VERSION,
                "report_type": "rtl8126-doctor-repair-action",
                "tool": {"name": "rtl8126-doctor", "version": __version__, "mode": "repair"},
                "generated_at": _utc_now(),
                "action": "persist",
                "status": journal.get("persistence", {}).get("status", "UNKNOWN"),
                "changed_configuration": journal.get("persistence", {}).get("status") == "PERSISTED",
                "experiment": _safe_journal_summary(journal),
                "privacy": {"redacted": not args.include_sensitive, "include_sensitive": args.include_sensitive, "credentials_collected": False},
            }
            report = _redact_report(report, redactor)
            _output(report, fmt)
            return EXIT_OK
    except (ApprovalRequired, CriticalRefused, RepairRefused) as exc:
        report = _refusal_report(action, exc, args.include_sensitive)
        report = _redact_report(report, redactor)
        _output(report, fmt)
        return _exit_for_report(report)
    except (RepairError, HistoryError) as exc:
        report = _refusal_report(action, RepairRefused(str(exc)), args.include_sensitive)
        report = _redact_report(report, redactor)
        _output(report, fmt)
        return EXIT_REFUSED
    print("ERROR: repair action failed", file=sys.stderr)
    return EXIT_USAGE
