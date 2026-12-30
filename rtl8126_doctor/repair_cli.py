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
        sys.stdout.write(_render_repair_human(report))


def _render_repair_human(report: dict) -> str:
    lines = [
        f"RTL8126 Doctor {__version__} — repair report (schema {report.get('schema_version', REPAIR_SCHEMA_VERSION)})",
        f"Mode/action: {report.get('action') or report.get('mode')}; status: {report.get('status')}",
    ]
    if report.get("error"):
        lines.append(f"Error: {report.get('error')}")
    if report.get("reasons"):
        lines.append("Reasons:")
        for reason in report.get("reasons", []):
            lines.append(f"  - {reason}")
    if report.get("awaiting_approval"):
        lines.append(f"Awaiting approval: {report.get('awaiting_approval')}")
    if report.get("plan"):
        plan = report["plan"]
        lines.append("== Repair plan (read-only) ==")
        lines.append(f"Remote session: {plan.get('remote_session')}; independent recovery path: {plan.get('independent_recovery_path')}")
        lines.append(f"Baseline validation: valid={plan.get('baseline_validation', {}).get('valid')} errors={plan.get('baseline_validation', {}).get('errors')}")
        if plan.get("baseline_requirement"):
            lines.append(f"Baseline requirement: {plan.get('baseline_requirement')}")
        lines.append("Candidates:")
        for entry in plan.get("candidates", []):
            cand = entry.get("candidate", {})
            lines.append(
                f"  - {cand.get('id')} risk={cand.get('risk')} eligible={entry.get('eligible')} "
                f"classification={entry.get('classification', 'INELIGIBLE')} "
                f"high_approval_required={entry.get('requires_individual_high_risk_approval')}"
            )
            lines.append(f"    description: {cand.get('description')}")
            lines.append(f"    expected benefit: {cand.get('expected_benefit')}")
            if entry.get("benchmark_requirement"):
                lines.append(f"    benchmark requirement: {entry.get('benchmark_requirement')}")
            if entry.get("reasons"):
                lines.append(f"    reasons: {entry.get('reasons')}")
        if plan.get("excluded_critical"):
            lines.append(f"Excluded CRITICAL candidates: {plan.get('excluded_critical')}")
        lines.append(f"Rule: {plan.get('rule')}")
    if report.get("session"):
        session = report["session"]
        lines.append("== Guided session ==")
        lines.append(f"Status: {session.get('status')}; stopped_reason: {session.get('stopped_reason')}")
        lines.append(f"Awaiting approval: {session.get('awaiting_approval')}")
        for exp in session.get("experiments", []):
            lines.append(
                f"  - {exp.get('candidate_id')} status={exp.get('status')} "
                f"evaluation={exp.get('evaluation', {}).get('classification') if exp.get('evaluation') else None} "
                f"error={exp.get('error')}"
            )
    if report.get("experiments"):
        lines.append("== Experiments ==")
        for exp in report.get("experiments", []):
            lines.append(
                f"  - {exp.get('experiment_id')} candidate={exp.get('candidate_id')} risk={exp.get('risk')} "
                f"status={exp.get('status')} change={exp.get('declared_change')}"
            )
            if exp.get("evaluation"):
                lines.append(f"    evaluation: {exp.get('evaluation')}")
            if exp.get("error"):
                lines.append(f"    error: {exp.get('error')}")
            if exp.get("rollback"):
                lines.append(f"    rollback: {exp.get('rollback')}")
            if exp.get("qdisc_restored") is not None:
                lines.append(f"    qdisc restored: {exp.get('qdisc_restored')}")
            if exp.get("environment_attention"):
                lines.append(f"    environment attention: {exp.get('environment_attention')}")
            if exp.get("manual_recovery"):
                lines.append(f"    manual recovery: {exp.get('manual_recovery')}")
            if exp.get("interface_attention"):
                lines.append(f"    interface attention: {exp.get('interface_attention')}")
    if report.get("live_configuration"):
        lines.append(f"Current live configuration: {report.get('live_configuration')}")
    if report.get("last_applied_repair"):
        lines.append(f"Last applied repair: {report.get('last_applied_repair')}")
    if report.get("newest_transaction"):
        lines.append(f"Newest transaction: {report.get('newest_transaction')}")
    if report.get("journal_errors"):
        lines.append(f"Journal errors: {report.get('journal_errors')}")
    if "available_rollback_snapshot" in report:
        lines.append(
            f"Available rollback snapshot: {report.get('available_rollback_snapshot')}; "
            f"rollback verified: {report.get('rollback_verified')}; "
            f"recovery required: {report.get('recovery_required')}"
        )
    if report.get("best_known"):
        lines.append(f"== Best-known configuration == {report.get('best_known')}")
    if report.get("pending_before"):
        lines.append("== Experiments requiring recovery before action ==")
        for item in report.get("pending_before", []):
            lines.append(
                f"  - {item.get('experiment_id')} candidate={item.get('candidate_id')} "
                f"status={item.get('status')} action={item.get('action')}"
            )
    if report.get("recovered"):
        lines.append(f"Recovered interrupted experiments: {report.get('recovered')}")
    if report.get("experiment"):
        exp = report["experiment"]
        lines.append("== Experiment result ==")
        lines.append(f"Experiment: {exp.get('experiment_id')} candidate={exp.get('candidate_id')} status={exp.get('status')}")
        lines.append(f"Declared change: {exp.get('declared_change')}")
        lines.append(f"Target: {exp.get('target')}")
        if exp.get("evaluation"):
            lines.append(f"Evaluation: {exp.get('evaluation')}")
        if exp.get("comparison"):
            comp = exp["comparison"]
            lines.append(f"Comparison compatible={comp.get('compatible')} verdict={comp.get('overall_verdict')} beneficial={comp.get('beneficial')}")
            lines.append(f"Metrics: {comp.get('metrics')}")
            lines.append(f"Incompatibilities: {comp.get('incompatibilities')}")
        if exp.get("rollback"):
            lines.append(f"Rollback: {exp.get('rollback')}")
        if exp.get("qdisc_restored") is not None:
            lines.append(f"Qdisc restored: {exp.get('qdisc_restored')}")
        if exp.get("environment_attention"):
            lines.append(f"Environment attention: {exp.get('environment_attention')}")
        if exp.get("manual_recovery"):
            lines.append(f"Manual recovery: {exp.get('manual_recovery')}")
        if exp.get("interface_attention"):
            lines.append(f"Interface attention: {exp.get('interface_attention')}")
        if exp.get("verification"):
            lines.append(f"Verification: {exp.get('verification')}")
        if exp.get("persistence"):
            lines.append(f"Persistence: {exp.get('persistence')}")
        lines.append(f"Backup snapshot: {exp.get('backup_dir')}")
    lines.append("No change is saved across reboots automatically. Repair commands do not install drivers or modules or run experiments in the background.")
    return "\n".join(lines) + "\n"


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
