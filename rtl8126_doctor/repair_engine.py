"""Transactional repair experiments, crash-safe journal and rollback engine."""

from __future__ import annotations

from contextlib import contextmanager
import datetime as _dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import time
import uuid

from . import (
    STATUS_AVAILABLE,
    STATUS_UNAVAILABLE,
    STATUS_UNKNOWN,
)
from .benchmark_engine import (
    BENCHMARK_REPORT_TYPE,
    BenchmarkConfig,
    BenchmarkError,
    _hash_text,
    resolve_target,
    run_benchmark,
)
from .benchmark_history import compare_controlled_experiment
from .collect import Collector, _parse_ethtool_link
from .detect import CommonBridge, DoctorRoot, find_common_sh, run_command
from .interpret import interpret
from .privacy import Redactor
from .repair_registry import RepairCandidate, Risk, get_candidate, list_candidates

REPAIR_RECORD_TYPE = "rtl8126-doctor-repair-experiment"
REPAIR_SCHEMA_VERSION = "1.0"

BASELINE_MAX_RELATIVE_RANGE_PERCENT = 25.0
EXPERIMENT_MAX_RELATIVE_RANGE_PERCENT = 25.0
RETRANSMISSION_HIGH_RATIO = 0.01

RISK_ORDER = {Risk.LOW: 0, Risk.MODERATE: 1, Risk.HIGH: 2, Risk.CRITICAL: 3}

PERSISTENT_TARGETS = {
    "tcp_congestion_bbr": [
        "/etc/modules-load.d/rtl8126-doctor-bbr.conf",
        "/etc/sysctl.d/99-rtl8126-doctor-bbr.conf",
    ],
    "qdisc_mq_fq_pacing": [],
    "link_autonegotiation_on": [],
    "driver_r8126_binding": [],
    "critical_boot_driver_blacklist": [],
}

PERSISTENCE_CONTENT = {
    "/etc/modules-load.d/rtl8126-doctor-bbr.conf": "tcp_bbr\n",
    "/etc/sysctl.d/99-rtl8126-doctor-bbr.conf": "net.ipv4.tcp_congestion_control = bbr\n",
}

BEST_KNOWN_SUPPORTED = ("tcp_congestion_bbr", "qdisc_mq_fq_pacing")

Q_DISC_CORE_KEYS = (
    "status", "matches_desired", "matches_normal_boot", "matches_recoverable_mq1",
    "root_kind", "root_handle", "leaf_count", "leaf_kind", "leaf_handle",
    "leaf_parent", "leaf_parameters",
)
ALLOWED_JOURNAL_STATUSES = {
    "PLANNED", "APPLYING", "APPLIED", "VALIDATING", "VALIDATED", "ROLLING_BACK",
    "ROLLBACK_FAILED", "ROLLBACK_BLOCKED_DRIFT", "REBOOT_STALE", "ROLLED_BACK",
    "BENCHMARKING", "EVALUATING", "KEPT", "FAILED", "ABORTED",
}
TRANSACTION_PHASES = ALLOWED_JOURNAL_STATUSES
_PENDING_SIGNAL: int | None = None
_SIGNAL_GUARD_DEPTH = 0
_SAVED_SIGNAL_HANDLERS: dict = {}


class RepairError(Exception):
    pass


class RepairRefused(RepairError):
    def __init__(self, message: str, *, reasons=None, status="REFUSED"):
        super().__init__(message)
        self.reasons = reasons or [message]
        self.status = status


class ApprovalRequired(RepairRefused):
    def __init__(self, candidate_id: str, message: str | None = None):
        super().__init__(
            message or f"HIGH-risk candidate '{candidate_id}' requires explicit individual approval (--approve-high {candidate_id})",
            status="AWAITING_APPROVAL",
        )
        self.candidate_id = candidate_id


class CriticalRefused(RepairRefused):
    def __init__(self, candidate_id: str):
        super().__init__(
            f"CRITICAL-risk candidate '{candidate_id}' is never executed automatically or interactively by the repair workflow",
            status="CRITICAL_REFUSED",
        )
        self.candidate_id = candidate_id


class DriftError(RepairError):
    pass


class ApplyError(RepairError):
    pass


class TransactionInterrupted(RepairError):
    def __init__(self, signum: int | None = None):
        self.signum = signum
        super().__init__(
            f"repair transaction interrupted by signal {signum}" if signum else "repair transaction interrupted"
        )


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _test_hook_matches(env_name: str, path: Path) -> bool:
    value = os.environ.get(env_name)
    if not value:
        return False
    return value == "1" or str(path).endswith(value)


def _fsync_directory(path: Path):
    if _test_hook_matches("RTL8126_DOCTOR_TEST_FAIL_DIR_FSYNC", path):
        raise OSError(f"injected directory fsync failure for {path}")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir_durable(path: Path, mode: int = 0o700):
    missing: list[Path] = []
    cursor = path
    while not cursor.exists():
        missing.append(cursor)
        parent = cursor.parent
        if parent == cursor:
            break
        cursor = parent
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=mode)
        except FileExistsError:
            if not directory.is_dir():
                raise
        else:
            try:
                os.chmod(directory, mode)
            except OSError:
                pass
        _fsync_directory(directory.parent)
    return path


def _atomic_write_text(path: Path, text: str, mode: int = 0o600):
    if _test_hook_matches("RTL8126_DOCTOR_TEST_FAIL_WRITE_PATH", path):
        raise OSError(f"injected write failure for {path}")
    _mkdir_durable(path.parent, mode=0o755)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            if _test_hook_matches("RTL8126_DOCTOR_TEST_FAIL_FILE_FSYNC", path):
                raise OSError(f"injected file fsync failure for {path}")
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        _fsync_directory(path.parent)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _atomic_write_json(path: Path, data: dict, mode: int = 0o600):
    _atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", mode)


def _repair_signal_handler(signum, _frame):
    global _PENDING_SIGNAL
    if _PENDING_SIGNAL is None:
        _PENDING_SIGNAL = signum


@contextmanager
def _transaction_signal_guard():
    global _SIGNAL_GUARD_DEPTH, _PENDING_SIGNAL
    if _SIGNAL_GUARD_DEPTH == 0:
        _PENDING_SIGNAL = None
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            try:
                old = signal.getsignal(sig)
                signal.signal(sig, _repair_signal_handler)
                _SAVED_SIGNAL_HANDLERS[sig] = old
            except (ValueError, OSError):
                pass
    _SIGNAL_GUARD_DEPTH += 1
    try:
        yield
    finally:
        _SIGNAL_GUARD_DEPTH -= 1
        if _SIGNAL_GUARD_DEPTH == 0:
            for sig, old in list(_SAVED_SIGNAL_HANDLERS.items()):
                try:
                    signal.signal(sig, old)
                except (ValueError, OSError):
                    pass
            _SAVED_SIGNAL_HANDLERS.clear()
            _PENDING_SIGNAL = None


def _consume_pending_signal() -> int | None:
    global _PENDING_SIGNAL
    sig = _PENDING_SIGNAL
    _PENDING_SIGNAL = None
    return sig


def _raise_if_interrupted():
    sig = _consume_pending_signal()
    if sig is not None:
        raise TransactionInterrupted(sig)


def _terminate_process_group(proc: subprocess.Popen):
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass


def _run_qdisc_mutation(args: list[str], *, timeout: float = 10.0):
    _raise_if_interrupted()
    try:
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError as exc:
        raise ApplyError(f"{args[0]} failed to start: {exc}") from exc
    started = time.monotonic()
    out = err = ""
    try:
        while True:
            if _PENDING_SIGNAL is not None:
                _terminate_process_group(proc)
                _raise_if_interrupted()
            try:
                out, err = proc.communicate(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() - started > timeout:
                    _terminate_process_group(proc)
                    raise ApplyError(f"{args[0]} timed out after {timeout}s")
                continue
    except KeyboardInterrupt:
        _terminate_process_group(proc)
        raise TransactionInterrupted(signal.SIGINT) from None
    _raise_if_interrupted()
    if proc.returncode != 0:
        detail = (err or out or "").strip()
        raise ApplyError(f"{args[0]} failed: {detail or f'exit {proc.returncode}'}")
    return out, err


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str | None:
    try:
        return _sha256_bytes(path.read_bytes())
    except OSError:
        return None


def _safe_target_path(root: DoctorRoot, logical: str) -> Path:
    parts = [part for part in logical.split("/") if part]
    if not logical.startswith("/") or any(part in (".", "..") for part in parts):
        raise RepairError(f"unsafe logical path in journal/snapshot: {logical!r}")
    return root.path(*parts)


def snapshot_paths(root: DoctorRoot, backup_exp_dir: Path, logical_paths: list[str]) -> dict:
    """Capture exact file existence/content metadata; copies live outside repo."""
    result = {}
    files_root = backup_exp_dir / "files"
    for logical in logical_paths:
        actual = _safe_target_path(root, logical)
        meta = {
            "logical_path": logical,
            "exists": actual.is_file(),
            "mode": None,
            "uid": None,
            "gid": None,
            "size": None,
            "sha256": None,
            "backup_file": None,
        }
        if actual.is_file():
            try:
                st = actual.stat()
                data = actual.read_bytes()
                backup = files_root / logical.lstrip("/")
                backup.parent.mkdir(parents=True, exist_ok=True)
                with open(backup, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.chmod(backup, stat.S_IMODE(st.st_mode))
                except OSError:
                    pass
                _fsync_directory(backup.parent)
                meta.update(
                    {
                        "mode": stat.S_IMODE(st.st_mode),
                        "uid": st.st_uid,
                        "gid": st.st_gid,
                        "size": len(data),
                        "sha256": _sha256_bytes(data),
                        "backup_file": str(backup.relative_to(backup_exp_dir)),
                    }
                )
            except OSError as exc:
                meta["error"] = str(exc)
        result[logical] = meta
    return result


def _safe_backup_file(backup_exp_dir: Path, relative: str) -> Path:
    if not isinstance(relative, str) or not relative or relative.startswith("/"):
        raise RepairError("invalid backup file reference in snapshot")
    relative_path = Path(relative)
    if ".." in relative_path.parts or "." in relative_path.parts:
        raise RepairError("unsafe backup file reference in snapshot")
    base = backup_exp_dir.resolve()
    candidate = (backup_exp_dir / relative_path).resolve()
    if base not in candidate.parents:
        raise RepairError("backup file reference escapes experiment backup directory")
    return candidate


def restore_snapshot_files(root: DoctorRoot, backup_exp_dir: Path, snapshot: dict) -> list[str]:
    """Restore snapshot files after validating every backup reference/hash first."""
    errors: list[str] = []
    validated: dict[str, tuple[Path, dict, bytes | None]] = {}
    for logical, meta in snapshot.items():
        try:
            actual = _safe_target_path(root, logical)
            data: bytes | None = None
            if meta.get("exists"):
                backup = _safe_backup_file(backup_exp_dir, meta.get("backup_file"))
                data = backup.read_bytes()
                expected_sha = meta.get("sha256")
                if not isinstance(expected_sha, str) or not expected_sha:
                    raise RepairError("missing recorded SHA-256 for backup")
                if _sha256_bytes(data) != expected_sha:
                    raise RepairError("backup SHA-256 mismatch; refusing restore")
            validated[logical] = (actual, meta, data)
        except (OSError, RepairError, ValueError) as exc:
            errors.append(f"{logical}: {exc}")
    if errors:
        return errors
    for logical, (actual, meta, data) in validated.items():
        tmp: Path | None = None
        try:
            if data is not None:
                actual.parent.mkdir(parents=True, exist_ok=True)
                tmp = actual.with_name(f".{actual.name}.restore.{os.getpid()}")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                uid = meta.get("uid")
                gid = meta.get("gid")
                if isinstance(uid, int) and isinstance(gid, int):
                    st = tmp.stat()
                    if st.st_uid != uid or st.st_gid != gid:
                        os.chown(tmp, uid, gid)
                if isinstance(meta.get("mode"), int):
                    os.chmod(tmp, meta["mode"])
                os.replace(tmp, actual)
                tmp = None
                _fsync_directory(actual.parent)
            else:
                if actual.exists() or actual.is_symlink():
                    actual.unlink()
                    _fsync_directory(actual.parent)
        except (OSError, RepairError, ValueError) as exc:
            errors.append(f"{logical}: {exc}")
        finally:
            if tmp is not None:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
    return errors


def files_match_snapshot(root: DoctorRoot, snapshot: dict) -> tuple[bool, list[str]]:
    mismatches = []
    for logical, meta in snapshot.items():
        actual = _safe_target_path(root, logical)
        expected_present = bool(meta.get("exists"))
        actual_present = actual.exists() or actual.is_symlink()
        if expected_present != actual_present:
            mismatches.append(f"{logical}: existence differs")
            continue
        if not expected_present:
            continue
        if not actual.is_file() or actual.is_symlink():
            mismatches.append(f"{logical}: not a regular file")
            continue
        try:
            st = actual.stat()
        except OSError as exc:
            mismatches.append(f"{logical}: cannot stat: {exc}")
            continue
        if _sha256_file(actual) != meta.get("sha256"):
            mismatches.append(f"{logical}: content differs")
        if isinstance(meta.get("mode"), int) and stat.S_IMODE(st.st_mode) != meta["mode"]:
            mismatches.append(f"{logical}: mode differs")
        if isinstance(meta.get("uid"), int) and st.st_uid != meta["uid"]:
            mismatches.append(f"{logical}: ownership uid differs")
        if isinstance(meta.get("gid"), int) and st.st_gid != meta["gid"]:
            mismatches.append(f"{logical}: ownership gid differs")
    return (not mismatches), mismatches


def _validate_journal_record(data: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["journal is not a JSON object"]
    required = (
        "schema_version", "record_type", "experiment_id", "created_at", "updated_at",
        "candidate_id", "risk", "status", "target", "declared_change",
        "original_state", "backup_dir", "events", "persistence",
        "boot_id", "snapshot_sha256", "transaction",
    )
    for key in required:
        if key not in data:
            errors.append(f"missing required field {key}")
    if data.get("schema_version") != REPAIR_SCHEMA_VERSION:
        errors.append(f"unsupported schema_version {data.get('schema_version')!r}")
    if data.get("record_type") != REPAIR_RECORD_TYPE:
        errors.append("wrong record_type")
    exp_id = data.get("experiment_id")
    if not isinstance(exp_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", exp_id or ""):
        errors.append("invalid experiment_id")
    for key in ("created_at", "updated_at"):
        if not isinstance(data.get(key), str) or not data.get(key):
            errors.append(f"{key} is not a non-empty string")
    candidate_id = data.get("candidate_id")
    if not isinstance(candidate_id, str):
        errors.append("candidate_id is not a string")
    else:
        try:
            get_candidate(candidate_id)
        except Exception:
            errors.append(f"unknown candidate_id {candidate_id!r}")
    if data.get("risk") not in ("LOW", "MODERATE", "HIGH", "CRITICAL"):
        errors.append(f"invalid risk {data.get('risk')!r}")
    if data.get("status") not in ALLOWED_JOURNAL_STATUSES:
        errors.append(f"invalid status {data.get('status')!r}")
    if not isinstance(data.get("target"), dict):
        errors.append("target is not an object")
    if not isinstance(data.get("declared_change"), dict):
        errors.append("declared_change is not an object")
    original_state = data.get("original_state")
    if not isinstance(original_state, dict):
        errors.append("original_state is not an object")
    else:
        try:
            digest = _snapshot_digest(original_state)
        except (TypeError, ValueError) as exc:
            errors.append(f"original_state is not serializable: {exc}")
        else:
            if data.get("snapshot_sha256") != digest:
                errors.append("snapshot_sha256 does not match original_state")
    for key in ("applied_state", "rollback_failed_state"):
        if data.get(key) is not None and not isinstance(data.get(key), dict):
            errors.append(f"{key} is not an object or null")
    for key in ("rollback", "evaluation"):
        if data.get(key) is not None and not isinstance(data.get(key), dict):
            errors.append(f"{key} is not an object or null")
    backup_dir = data.get("backup_dir")
    if not isinstance(backup_dir, str) or not backup_dir:
        errors.append("backup_dir is missing")
    events = data.get("events")
    if not isinstance(events, list) or any(not isinstance(item, dict) for item in events):
        errors.append("events is not a list of objects")
    persistence = data.get("persistence")
    if not isinstance(persistence, dict):
        errors.append("persistence is not an object")
    elif "status" not in persistence or "automatic" not in persistence:
        errors.append("persistence lacks status/automatic")
    if not isinstance(data.get("boot_id"), str) or not data.get("boot_id"):
        errors.append("boot_id is missing")
    snapshot_sha = data.get("snapshot_sha256")
    if not isinstance(snapshot_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", snapshot_sha):
        errors.append("snapshot_sha256 is not a valid SHA-256")
    transaction = data.get("transaction")
    if not isinstance(transaction, dict):
        errors.append("transaction is not an object")
    else:
        if transaction.get("phase") not in TRANSACTION_PHASES:
            errors.append(f"invalid transaction phase {transaction.get('phase')!r}")
        elif transaction.get("phase") != data.get("status"):
            errors.append(
                f"transaction phase {transaction.get('phase')!r} does not match journal status {data.get('status')!r}"
            )
        active = transaction.get("active_step")
        if active is not None:
            if not isinstance(active, dict):
                errors.append("transaction.active_step is not an object or null")
            else:
                if not isinstance(active.get("operation"), str) or not active.get("operation"):
                    errors.append("transaction.active_step.operation is invalid")
                if not isinstance(active.get("expected_before"), dict):
                    errors.append("transaction.active_step.expected_before is invalid")
                if not isinstance(active.get("expected_after"), dict):
                    errors.append("transaction.active_step.expected_after is invalid")
                if not isinstance(active.get("started_at"), str) or not active.get("started_at"):
                    errors.append("transaction.active_step.started_at is invalid")
        completed = transaction.get("completed_operations", [])
        if not isinstance(completed, list):
            errors.append("transaction.completed_operations is not a list")
        elif any(not isinstance(item, dict) for item in completed):
            errors.append("transaction.completed_operations contains a non-object")
        tx_boot = transaction.get("boot_id")
        if tx_boot is not None and tx_boot != data.get("boot_id"):
            errors.append("transaction.boot_id does not match journal boot_id")
    if isinstance(data.get("target"), dict):
        target = data["target"]
        for key in ("interface", "bdf"):
            if target.get(key) is not None and not isinstance(target.get(key), str):
                errors.append(f"target.{key} is not a string or null")
    return errors


def _current_boot_id(root: DoctorRoot) -> str:
    raw = root.read_text("proc", "sys", "kernel", "random", "boot_id")
    if raw and raw.strip():
        return raw.strip()
    if root.root == Path("/"):
        try:
            return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        except OSError:
            pass
    return "UNAVAILABLE"


def _qdisc_boot_status(root: DoctorRoot, journal: dict) -> tuple[str, str | None, str | None]:
    if journal.get("candidate_id") != "qdisc_mq_fq_pacing":
        return "OK", None, None
    current_boot = _current_boot_id(root)
    recorded_boot = journal.get("boot_id")
    if not isinstance(recorded_boot, str) or not recorded_boot or recorded_boot == "UNAVAILABLE":
        return (
            "STALE",
            current_boot,
            "qdisc transaction boot identifier is unavailable; refusing to replay a runtime qdisc "
            "snapshot without verifying the current boot",
        )
    if not current_boot or current_boot == "UNAVAILABLE":
        return (
            "STALE",
            current_boot,
            f"current boot identifier is unavailable; refusing to replay qdisc transaction from boot {recorded_boot}",
        )
    if recorded_boot != current_boot:
        return (
            "STALE",
            current_boot,
            f"qdisc transaction belongs to boot {recorded_boot}, current boot is {current_boot}; "
            "runtime qdisc state belongs to the new boot and the old snapshot will not be replayed automatically",
        )
    return "OK", current_boot, None


def _mark_reboot_stale(journal: dict, reason: str, backup_dir: str) -> dict:
    journal["status"] = "REBOOT_STALE"
    transaction = journal.setdefault("transaction", {})
    transaction["phase"] = "REBOOT_STALE"
    transaction["active_step"] = None
    journal["rollback"] = {
        "success": False,
        "qdisc_restored": False,
        "reason": reason,
        "manual_recovery": (
            f"Snapshot retained at {backup_dir}; inspect the current boot qdisc configuration manually. "
            "Do not replay the old runtime qdisc snapshot on a different boot."
        ),
    }
    journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
    journal["qdisc_restored"] = False
    journal["environment_attention"] = ["transaction belongs to a previous or unverifiable boot"]
    return journal


class StateStore:
    def __init__(self, root: DoctorRoot):
        self.root = root
        self.state_dir = root.path("var", "lib", "rtl8126-doctor")
        self.experiments_dir = self.state_dir / "experiments"
        self.backup_root = root.path("var", "backups", "rtl8126-doctor")
        self.backup_dir = self.backup_root / "experiments"
        self.best_known_path = self.state_dir / "best-known.json"
        self.lock_path = self.state_dir / "repair.lock"
        self.journal_errors: list[dict] = []
        self._lock_depth = 0
        self._lock_fd: int | None = None

    def ensure(self):
        try:
            for directory in (self.state_dir, self.experiments_dir, self.backup_root, self.backup_dir):
                _mkdir_durable(directory, mode=0o700)
                try:
                    os.chmod(directory, 0o700)
                except OSError:
                    pass
        except OSError as exc:
            raise RepairError(f"cannot prepare durable repair state directories: {exc}") from exc

    @contextmanager
    def transaction_lock(self):
        if self._lock_depth > 0:
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return
        self.ensure()
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RepairRefused(
                    "another rtl8126-doctor repair operation is already in progress (transaction lock held)"
                ) from exc
            _fsync_directory(self.state_dir)
            self._lock_fd = fd
            self._lock_depth = 1
            yield
        finally:
            self._lock_depth = 0
            self._lock_fd = None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def journal_path(self, experiment_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", experiment_id):
            raise RepairError("invalid experiment id")
        return self.experiments_dir / f"{experiment_id}.json"

    def backup_exp_dir(self, experiment_id: str) -> Path:
        return self.backup_dir / experiment_id

    def save_journal(self, journal: dict):
        journal["updated_at"] = _utc_now()
        injected = os.environ.get("RTL8126_DOCTOR_TEST_FAIL_JOURNAL_WRITE", "")
        if injected and injected in ("1", journal.get("status")):
            raise RepairError(f"injected journal write failure for status {journal.get('status')}")
        try:
            _atomic_write_json(self.journal_path(journal["experiment_id"]), journal)
        except OSError as exc:
            raise RepairError(f"cannot durably write journal: {exc}") from exc

    def load_journals(self) -> list[dict]:
        records = []
        self.journal_errors = []
        if not self.experiments_dir.is_dir():
            return records
        for path in sorted(self.experiments_dir.glob("exp-*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                self.journal_errors.append(
                    {"file": path.name, "path": str(path), "reason": f"unreadable/corrupt journal: {exc}"}
                )
                continue
            try:
                errors = _validate_journal_record(data)
            except Exception as exc:
                errors = [f"journal validation error: {exc}"]
            if errors:
                self.journal_errors.append(
                    {"file": path.name, "path": str(path), "reason": "; ".join(errors)}
                )
                continue
            if path.stem != data.get("experiment_id"):
                self.journal_errors.append(
                    {
                        "file": path.name,
                        "path": str(path),
                        "reason": f"journal filename does not match experiment_id {data.get('experiment_id')!r}",
                    }
                )
                continue
            records.append(data)
        records.sort(key=lambda item: (item.get("created_at") or "", item.get("experiment_id") or ""))
        return records

    def load_journal(self, experiment_id: str) -> dict:
        path = self.journal_path(experiment_id)
        if not path.is_file():
            raise RepairError(f"experiment not found: {experiment_id}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RepairError(f"cannot read experiment journal: {exc}") from exc
        try:
            errors = _validate_journal_record(data)
        except Exception as exc:
            errors = [f"journal validation error: {exc}"]
        if errors:
            raise RepairError(f"invalid experiment journal {experiment_id}: {'; '.join(errors)}")
        if data.get("experiment_id") != experiment_id:
            raise RepairError(
                f"invalid experiment journal {experiment_id}: experiment_id mismatch {data.get('experiment_id')!r}"
            )
        return data

    def load_best_known(self) -> dict | None:
        if not self.best_known_path.is_file():
            return None
        try:
            data = json.loads(self.best_known_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RepairError(f"cannot read best-known record: {exc}") from exc
        return data if isinstance(data, dict) else None

    def save_best_known(self, record: dict):
        self.ensure()
        try:
            _atomic_write_json(self.best_known_path, record, mode=0o600)
        except OSError as exc:
            raise RepairError(f"cannot durably write best-known record: {exc}") from exc


class RepairContext:
    def __init__(self, root: DoctorRoot, redactor: Redactor, target: dict,
                 diagnostic_report: dict, diagnostic_findings: list[dict], bridge: CommonBridge,
                 *, raw_iface: str | None = None, raw_bdf: str | None = None):
        self.root = root
        self.redactor = redactor
        self.target = target or {}
        self.diagnostic_report = diagnostic_report or {}
        self.diagnostic_findings = diagnostic_findings or []
        self.bridge = bridge
        self.raw_iface = raw_iface if raw_iface is not None else self.target.get("raw_interface")
        self.raw_bdf = raw_bdf if raw_bdf is not None else self.target.get("raw_bdf")

    def finding_rules(self) -> set[str]:
        return {item.get("rule_id") for item in self.diagnostic_findings if item.get("rule_id")}

    def target_interface_report(self) -> dict | None:
        token = (self.target.get("target") or {}).get("interface")
        if not token:
            return None
        interfaces = self.diagnostic_report.get("interfaces", [])
        iface = next((item for item in interfaces if item.get("name") == token), None)
        if iface is None:
            iface = next((item for item in interfaces if item.get("is_rtl8126")), None)
        return iface


def build_repair_context(root: DoctorRoot, redactor: Redactor,
                         requested_interface: str | None) -> RepairContext:
    try:
        target = resolve_target(root, redactor, requested_interface)
    except BenchmarkError as exc:
        raise RepairRefused(str(exc)) from exc
    collector = Collector(root, redactor, include_sensitive=redactor.include_sensitive)
    report = collector.collect()
    findings, _assessment = interpret(report)
    bridge = CommonBridge(root)
    return RepairContext(root, redactor, target, report, findings, bridge)


def _require_root_live(root: DoctorRoot):
    if root.root == Path("/") and os.geteuid() != 0:
        raise RepairRefused("this repair needs administrator (root) privileges; run the command with sudo")


def _detect_kernel_release(root: DoctorRoot) -> str | None:
    res = run_command(["uname", "-r"], timeout=3.0)
    if res.ok and res.stdout.strip():
        return res.stdout.strip()
    raw = root.read_text("proc", "sys", "kernel", "osrelease")
    return raw.strip() if raw and raw.strip() else None


def _ctx_kernel_release(ctx: RepairContext) -> str | None:
    target = getattr(ctx, "target", {}) or {}
    value = target.get("kernel_release")
    if isinstance(value, str) and value and value != "UNKNOWN":
        return value
    return _detect_kernel_release(ctx.root)


def _validated_driver_pci_adapter(root: DoctorRoot, bridge: CommonBridge, raw_bdf: str) -> tuple[dict | None, str | None]:
    if not isinstance(raw_bdf, str) or not re.fullmatch(
        r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]", raw_bdf
    ):
        return None, f"invalid PCI BDF for driver recovery: {raw_bdf!r}"
    device_path = root.path("sys", "bus", "pci", "devices", raw_bdf)
    try:
        sys_root = root.path("sys").resolve()
        resolved = device_path.resolve(strict=True)
    except OSError as exc:
        return None, f"PCI sysfs path unavailable for {raw_bdf}: {exc}"
    if resolved != sys_root and sys_root not in resolved.parents:
        return None, f"PCI sysfs path for {raw_bdf} escapes the configured sysfs root"
    if not device_path.is_dir():
        return None, f"PCI device path is not a directory: {raw_bdf}"
    vendor = (root.read_text("sys", "bus", "pci", "devices", raw_bdf, "vendor") or "").strip().lower()
    device = (root.read_text("sys", "bus", "pci", "devices", raw_bdf, "device") or "").strip().lower()
    if vendor != "0x10ec" or device != "0x8126":
        return None, f"PCI identity {vendor or 'UNKNOWN'}:{device or 'UNKNOWN'} for {raw_bdf} is not RTL8126 0x10ec:0x8126"
    discovery = bridge.discover()
    if discovery.status != STATUS_AVAILABLE:
        return None, f"shared PCI discovery unavailable: {discovery.reason or 'unknown reason'}"
    adapter = next((item for item in discovery.adapters if item.get("bdf") == raw_bdf), None)
    if adapter is None:
        return None, f"PCI BDF {raw_bdf} is not present in canonical RTL8126 discovery"
    if adapter.get("vendor_id") != "0x10ec" or adapter.get("device_id") != "0x8126":
        return None, f"canonical PCI discovery identity for {raw_bdf} is not RTL8126 0x10ec:0x8126"
    return adapter, None


def _driver_apply_preflight_reasons(ctx: RepairContext) -> list[str]:
    reasons: list[str] = []
    adapter, identity_error = _validated_driver_pci_adapter(ctx.root, ctx.bridge, ctx.raw_bdf)
    if identity_error:
        return [identity_error]
    kver = _ctx_kernel_release(ctx)
    if not kver:
        reasons.append("running kernel release unavailable; driver preflight refused")
    else:
        res = ctx.bridge.driver_preflight(str(ctx.root.root), kver)
        if not res.available:
            reasons.append(f"shared driver preflight unavailable: {res.reason or 'unknown reason'}")
        elif not res.ok:
            detail = (res.stderr or res.stdout or "").strip()
            lines = []
            for raw_line in detail.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("ERROR:"):
                    line = line[len("ERROR:"):].strip()
                lines.append(line)
            reasons.extend(lines or ["driver module preflight failed"])
    common, helper = _driver_helper_paths()
    if common is None or helper is None:
        reasons.append("existing common.sh/rtl8126-bind helper unavailable")
    if shutil.which("bash") is None:
        reasons.append("bash unavailable for existing driver helper recovery")
    driver_state = _driver_state(ctx)
    if driver_state.get("driver") != "r8169":
        reasons.append("current driver is not r8169")
    if driver_state.get("override", "") not in ("",):
        reasons.append("driver_override is non-empty; refusing driver experiment without exact override rollback")
    return reasons


def _driver_recovery_module_ready(ctx: RepairContext) -> tuple[bool, str | None]:
    kver = _ctx_kernel_release(ctx)
    if not kver:
        return False, "running kernel release unavailable for recovery-module verification"
    res = ctx.bridge.recovery_module_ready(kver)
    if not res.available:
        return False, res.reason or "shared recovery-module verification unavailable"
    if not res.ok:
        detail = (res.stderr or res.stdout or "").strip()
        return False, detail or "r8169 recovery module verification failed"
    return True, None


def build_driver_recovery_context(root: DoctorRoot, redactor: Redactor, raw_bdf: str | None,
                                  interface_hint: str | None = None) -> RepairContext:
    """Build a hardware/device-only context for BDF-based driver recovery.

    Driver restoration must not depend on the original interface still existing
    or keeping its name. The PCI BDF is validated against canonical RTL8126
    discovery before any rollback helper is invoked.
    """
    if not isinstance(raw_bdf, str) or not raw_bdf:
        raise RepairRefused("driver recovery refused: experiment journal has no recorded PCI BDF")
    bridge = CommonBridge(root)
    adapter, identity_error = _validated_driver_pci_adapter(root, bridge, raw_bdf)
    if identity_error:
        raise RepairRefused(f"driver recovery refused: {identity_error}")
    current = (adapter.get("driver") or "").strip()
    if current not in ("r8126", "r8169", ""):
        raise RepairRefused(
            f"driver recovery refused: unexpected current driver '{current}' for {raw_bdf}; refusing to target unrelated hardware"
        )
    kver = _detect_kernel_release(root) or "UNKNOWN"
    target = {
        "kernel_release": kver,
        "raw_bdf": raw_bdf,
        "raw_interface": interface_hint,
    }
    return RepairContext(
        root, redactor, target, {}, [], bridge,
        raw_iface=interface_hint, raw_bdf=raw_bdf,
    )


def build_qdisc_recovery_context(root: DoctorRoot, redactor: Redactor, raw_bdf: str | None,
                                 original_iface: str | None = None) -> RepairContext:
    """Build a hardware/device recovery context for qdisc rollback.

    The recorded PCI BDF is authoritative. If the original interface name is
    absent, a single canonical interface owned by that exact RTL8126 device may
    be resolved; ambiguous or absent interfaces refuse recovery rather than
    guessing or targeting unrelated hardware.
    """
    if not isinstance(raw_bdf, str) or not raw_bdf:
        raise RepairRefused("qdisc recovery refused: experiment journal has no recorded PCI BDF")
    bridge = CommonBridge(root)
    adapter, identity_error = _validated_driver_pci_adapter(root, bridge, raw_bdf)
    if identity_error:
        raise RepairRefused(f"qdisc recovery refused: {identity_error}")
    interfaces = sorted(
        str(item.get("name"))
        for item in adapter.get("interfaces", [])
        if item.get("name")
    )
    resolved_iface = None
    if original_iface and original_iface in interfaces:
        resolved_iface = original_iface
    elif len(interfaces) == 1:
        resolved_iface = interfaces[0]
    elif not interfaces:
        raise RepairRefused(
            f"qdisc recovery refused: no canonical interface found for RTL8126 device {raw_bdf}"
        )
    else:
        raise RepairRefused(
            f"qdisc recovery refused: multiple interfaces found for RTL8126 device {raw_bdf}; refusing to guess"
        )
    kver = _detect_kernel_release(root) or "UNKNOWN"
    target = {
        "kernel_release": kver,
        "raw_bdf": raw_bdf,
        "raw_interface": resolved_iface,
    }
    return RepairContext(
        root, redactor, target, {}, [], bridge,
        raw_iface=resolved_iface, raw_bdf=raw_bdf,
    )


def _driver_interface_attention(root: DoctorRoot, raw_bdf: str, original_iface: str | None,
                                subject: str = "driver") -> dict:
    bridge = CommonBridge(root)
    discovery = bridge.discover()
    observed: list[str] = []
    if discovery.status == STATUS_AVAILABLE:
        adapter = next((item for item in discovery.adapters if item.get("bdf") == raw_bdf), None)
        if adapter:
            observed = sorted(
                str(item["name"]) for item in adapter.get("interfaces", []) if item.get("name")
            )
        if original_iface and original_iface in observed:
            return {
                "status": "OK",
                "original_interface": original_iface,
                "present": True,
                "observed_interfaces": observed,
                "reason": None,
            }
        reason = (
            f"{subject} restored by PCI BDF {raw_bdf}, but original interface "
            f"{original_iface or '(not recorded)'} is not present for the target device"
        )
        if observed:
            reason += f"; observed target interfaces: {', '.join(observed)}"
        reason += ". Verify udev/NetworkManager interface naming and network configuration manually."
        return {
            "status": "ATTENTION_REQUIRED",
            "original_interface": original_iface,
            "present": False,
            "observed_interfaces": observed,
            "reason": reason,
        }
    return {
        "status": "ATTENTION_REQUIRED",
        "original_interface": original_iface,
        "present": False,
        "observed_interfaces": observed,
        "reason": (
            f"{subject} restored by PCI BDF, but interface discovery failed: "
            f"{discovery.reason or 'unknown reason'}. Verify network interface state manually."
        ),
    }


def _set_driver_interface_attention(candidate: RepairCandidate, ctx: RepairContext, journal: dict):
    if candidate.id not in ("driver_r8126_binding", "qdisc_mq_fq_pacing"):
        return
    target = journal.get("target") or {}
    raw_bdf = target.get("bdf") or ctx.raw_bdf
    original_iface = target.get("interface")
    subject = "qdisc" if candidate.id == "qdisc_mq_fq_pacing" else "driver"
    journal["interface_attention"] = _driver_interface_attention(ctx.root, raw_bdf, original_iface, subject)


def _current_tcp_value(root: DoctorRoot) -> str | None:
    raw = root.read_text("proc", "sys", "net", "ipv4", "tcp_congestion_control")
    if raw is not None and raw.strip():
        return raw.strip()
    res = run_command(["sysctl", "-n", "net.ipv4.tcp_congestion_control"], timeout=3.0)
    return res.stdout.strip() if res.ok and res.stdout.strip() else None


def _read_ethtool_link(root: DoctorRoot, raw_iface: str) -> dict:
    res = run_command(["ethtool", raw_iface], timeout=4.0)
    state = {
        "kind": "link_autonegotiation",
        "interface": raw_iface,
        "status": STATUS_UNAVAILABLE,
        "reason": None,
        "speed_mbps": "UNAVAILABLE",
        "speed_text": "UNAVAILABLE",
        "duplex": "UNAVAILABLE",
        "autoneg": "UNAVAILABLE",
        "link_detected": "UNAVAILABLE",
    }
    if not res.available:
        state["reason"] = res.reason
        return state
    if not res.ok:
        state["reason"] = res.reason
        return state
    parsed = _parse_ethtool_link(res.stdout)
    state.update(
        {
            "status": STATUS_AVAILABLE,
            "speed_mbps": parsed.get("speed_mbps", "UNAVAILABLE"),
            "speed_text": parsed.get("speed_text", "UNAVAILABLE"),
            "duplex": parsed.get("duplex", "UNAVAILABLE"),
            "autoneg": parsed.get("autoneg", "UNAVAILABLE"),
            "link_detected": parsed.get("link_detected", "UNAVAILABLE"),
        }
    )
    carrier = root.read_text("sys", "class", "net", raw_iface, "carrier")
    state["carrier"] = True if carrier and carrier.strip() == "1" else (
        False if carrier and carrier.strip() == "0" else STATUS_UNKNOWN
    )
    return state


def _driver_state(ctx: RepairContext) -> dict:
    discovery = ctx.bridge.discover()
    current = None
    for adapter in discovery.adapters:
        if adapter["bdf"] == ctx.raw_bdf:
            current = adapter.get("driver")
            break
    override = ctx.root.read_text("sys", "bus", "pci", "devices", ctx.raw_bdf, "driver_override")
    return {
        "kind": "driver",
        "interface": ctx.raw_iface,
        "bdf": ctx.raw_bdf,
        "status": discovery.status,
        "driver": current or "none",
        "override": override.strip() if override is not None else "",
        "reason": discovery.reason,
    }


def _qdisc_original_supported(state: dict) -> bool:
    return (
        state.get("status") == STATUS_AVAILABLE
        and state.get("matches_recoverable_mq1") is True
        and state.get("root_kind") == "mq"
        and state.get("root_handle") == "1:"
        and state.get("leaf_count") == 1
        and state.get("leaf_kind") == "fq_codel"
        and state.get("leaf_handle") == "8001:"
        and state.get("leaf_parent") == "1:1"
        and bool(state.get("leaf_parameters"))
    )


def _qdisc_desired_supported(state: dict) -> bool:
    return (
        state.get("status") == STATUS_AVAILABLE
        and state.get("matches_desired") is True
        and state.get("root_kind") == "mq"
        and state.get("root_handle") == "1:"
        and state.get("leaf_count") == 1
        and state.get("leaf_kind") == "fq"
        and state.get("leaf_handle") == "8001:"
        and state.get("leaf_parent") == "1:1"
        and bool(state.get("leaf_parameters"))
    )


# tc qdisc show renders packet-count options with a trailing "p" (for example
# fq_codel "limit 10240p" and fq "flow_limit 100p"), while iproute2 7.4 expects
# the corresponding tc qdisc add argument without that display suffix.  Keep
# the captured display string intact for snapshots/state matching and convert
# only the known packet-count options at command construction time.
_QDISC_RESTORE_SPECS = {
    "fq_codel": {
        "limit": ("scalar", ("10240p", "10240")),
        "flows": ("scalar", ("1024", "1024")),
        "quantum": ("scalar", ("1514", "1514")),
        "target": ("scalar", ("5ms", "5ms")),
        "interval": ("scalar", ("100ms", "100ms")),
        "memory_limit": ("scalar", ("32Mb", "32Mb")),
        "ecn": ("flag", None),
        "drop_batch": ("scalar", ("64", "64")),
    },
    "fq": {
        "limit": ("scalar", ("10000p", "10000")),
        "flow_limit": ("scalar", ("100p", "100")),
        "buckets": ("scalar", ("1024", "1024")),
        "orphan_mask": ("scalar", ("1023", "1023")),
        "bands": ("scalar", ("3", "3")),
        "priomap": ("tuple", ("1", "2", "2", "2", "1", "2", "0", "0",
                             "1", "1", "1", "1", "1", "1", "1", "1")),
        "weights": ("tuple", ("589824", "196608", "65536")),
        "quantum": ("scalar", ("3028b", "3028b")),
        "initial_quantum": ("scalar", ("15140b", "15140b")),
        "low_rate_threshold": ("scalar", ("550Kbit", "550Kbit")),
        "refill_delay": ("scalar", ("40ms", "40ms")),
        "timer_slack": ("scalar", ("10us", "10us")),
        "horizon": ("scalar", ("10s", "10s")),
        "horizon_drop": ("flag", None),
        "offload_horizon": ("scalar", ("0us", "0us")),
    },
}


def _qdisc_restore_parameters(leaf_kind: str, leaf_parameters: object) -> list[str]:
    """Validate captured display parameters and return safe tc add arguments.

    This is deliberately parameter-aware: only the exact supported display
    representations are accepted, and only known packet-count display values
    are converted to command input (``10240p`` -> ``10240``).  Every other
    parameter is preserved unchanged in its original order.
    """
    if leaf_kind not in _QDISC_RESTORE_SPECS:
        raise ApplyError(f"unsupported qdisc leaf kind for restoration: {leaf_kind!r}")
    if not isinstance(leaf_parameters, str) or not leaf_parameters.strip():
        raise ApplyError("captured qdisc parameters unavailable for restoration")
    tokens = leaf_parameters.split()
    if any(not re.fullmatch(r"[A-Za-z0-9_.:+-]+", token) for token in tokens):
        raise ApplyError("refusing unsafe qdisc parameter tokens for recovery")
    spec = _QDISC_RESTORE_SPECS[leaf_kind]
    output: list[str] = []
    seen: set[str] = set()
    index = 0
    while index < len(tokens):
        key = tokens[index]
        index += 1
        if key in seen:
            raise ApplyError(f"duplicate {leaf_kind} restoration parameter: {key}")
        seen.add(key)
        entry = spec.get(key)
        if entry is None:
            raise ApplyError(f"unsupported {leaf_kind} restoration parameter: {key}")
        mode, values = entry
        if mode == "flag":
            output.append(key)
            continue
        if mode == "scalar":
            if index >= len(tokens):
                raise ApplyError(f"missing value for {leaf_kind} restoration parameter: {key}")
            value = tokens[index]
            index += 1
            expected_display, command_value = values
            if value != expected_display:
                raise ApplyError(
                    f"unsupported captured {leaf_kind} parameter {key}={value!r}; "
                    f"expected supported display value {expected_display!r}"
                )
            output.extend([key, command_value])
            continue
        if mode == "tuple":
            expected_values = values
            count = len(expected_values)
            if index + count > len(tokens):
                raise ApplyError(f"incomplete tuple for {leaf_kind} restoration parameter: {key}")
            actual_values = tuple(tokens[index:index + count])
            index += count
            if actual_values != expected_values:
                raise ApplyError(
                    f"unsupported captured {leaf_kind} parameter {key}={actual_values!r}; "
                    f"expected {expected_values!r}"
                )
            output.extend([key, *actual_values])
            continue
        raise ApplyError(f"invalid restoration parameter mode for {leaf_kind}: {key}")
    missing = sorted(set(spec) - seen)
    if missing:
        raise ApplyError(
            f"missing {leaf_kind} restoration parameter(s): {', '.join(missing)}"
        )
    return output


def _qdisc_core(state: dict) -> dict:
    return {key: state.get(key) for key in Q_DISC_CORE_KEYS}


def _qdisc_expectation_original(original_state: dict) -> dict:
    return {"classification": "ORIGINAL", "core": _qdisc_core(original_state)}


def _qdisc_expectation_target() -> dict:
    return {"classification": "TARGET"}


def _qdisc_expectation_root_only() -> dict:
    return {"classification": "ROOT_ONLY_MQ1", "root_kind": "mq", "root_handle": "1:"}


def _qdisc_root_matches_original(state: dict, original_state: dict) -> bool:
    return (
        state.get("status") == STATUS_AVAILABLE
        and state.get("root_kind") == original_state.get("root_kind") == "mq"
        and state.get("root_handle") == original_state.get("root_handle") == "1:"
    )


def _qdisc_root_only_mq1(state: dict, original_state: dict) -> bool:
    return (
        _qdisc_root_matches_original(state, original_state)
        and state.get("leaf_count") == 0
        and state.get("leaf_kind") in ("none", None, "")
        and state.get("leaf_handle") in ("none", None, "")
        and state.get("leaf_parent") in ("none", None, "")
        and not state.get("leaf_parameters")
        and state.get("matches_desired") is not True
        and state.get("matches_normal_boot") is not True
        and state.get("matches_recoverable_mq1") is not True
    )


def _qdisc_classify_state(state: dict, original_state: dict) -> str:
    if _qdisc_core(state) == _qdisc_core(original_state):
        return "ORIGINAL"
    if _qdisc_desired_supported(state):
        return "TARGET"
    if _qdisc_root_only_mq1(state, original_state):
        return "ROOT_ONLY_MQ1"
    return "UNRELATED"


def _qdisc_expectation_matches(state: dict, expectation: dict, original_state: dict) -> bool:
    classification = expectation.get("classification")
    if classification == "ORIGINAL":
        return _qdisc_core(state) == expectation.get("core")
    if classification == "TARGET":
        return _qdisc_desired_supported(state)
    if classification == "ROOT_ONLY_MQ1":
        return _qdisc_root_only_mq1(state, original_state)
    return False


def _record_qdisc_step_start(store: StateStore, journal: dict, operation: str,
                             expected_before: dict, expected_after: dict):
    transaction = journal.setdefault("transaction", {})
    transaction.setdefault("completed_operations", [])
    transaction["active_step"] = {
        "operation": operation,
        "expected_before": expected_before,
        "expected_after": expected_after,
        "started_at": _utc_now(),
    }
    store.save_journal(journal)


def _record_qdisc_step_complete(store: StateStore, journal: dict, operation: str,
                                observed_state: dict, expected_after: dict):
    transaction = journal.setdefault("transaction", {})
    transaction.setdefault("completed_operations", []).append(
        {
            "operation": operation,
            "completed_at": _utc_now(),
            "observed_qdisc": _qdisc_core(observed_state),
            "expected_after": expected_after,
        }
    )
    transaction["active_step"] = None
    store.save_journal(journal)


def _run_qdisc_step(ctx: RepairContext, original_state: dict, journal: dict, store: StateStore,
                    operation: str, args: list[str], expected_before: dict,
                    expected_after: dict):
    _raise_if_interrupted()
    before = ctx.bridge.qdisc_state(ctx.raw_iface)
    if not _qdisc_expectation_matches(before, expected_before, original_state):
        raise DriftError(
            f"qdisc state does not match expected pre-state for {operation}; "
            f"observed classification {_qdisc_classify_state(before, original_state)}"
        )
    _record_qdisc_step_start(store, journal, operation, expected_before, expected_after)
    crash_before = os.environ.get("RTL8126_DOCTOR_TEST_CRASH_BEFORE_QDISC_MUTATION", "")
    if crash_before in ("1", operation, "all"):
        os._exit(99)
    if os.environ.get("RTL8126_DOCTOR_TEST_RAISE_KEYBOARD_INTERRUPT", "") in ("1", operation, "all"):
        raise KeyboardInterrupt(f"injected KeyboardInterrupt before {operation}")
    _raise_if_interrupted()
    immediate_before = ctx.bridge.qdisc_state(ctx.raw_iface)
    if not _qdisc_expectation_matches(immediate_before, expected_before, original_state):
        raise DriftError(
            f"qdisc state changed before {operation}; "
            f"observed classification {_qdisc_classify_state(immediate_before, original_state)}"
        )
    mutation_error = None
    try:
        _run_qdisc_mutation(args)
    except ApplyError as exc:
        mutation_error = exc
    crash_after = os.environ.get("RTL8126_DOCTOR_TEST_CRASH_AFTER_QDISC_MUTATION", "")
    if crash_after in ("1", operation, "all"):
        os._exit(99)
    _raise_if_interrupted()
    after = ctx.bridge.qdisc_state(ctx.raw_iface)
    if not _qdisc_expectation_matches(after, expected_after, original_state):
        if mutation_error is not None:
            raise mutation_error
        raise ApplyError(
            f"qdisc state after {operation} does not match expected resulting state; "
            f"observed classification {_qdisc_classify_state(after, original_state)}"
        )
    _record_qdisc_step_complete(store, journal, operation, after, expected_after)
    crash_recorded = os.environ.get("RTL8126_DOCTOR_TEST_CRASH_AFTER_QDISC_TRANSITION", "")
    if crash_recorded in ("1", operation, "all"):
        os._exit(99)
    return after


def _snapshot_digest(state: dict) -> str:
    encoded = json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _verify_snapshot_integrity(backup_dir: Path, journal: dict) -> dict:
    snapshot_path = backup_dir / "original_state.json"
    try:
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RepairError(f"original recovery snapshot unreadable: {exc}") from exc
    expected_state = journal.get("original_state")
    if not isinstance(expected_state, dict) or snapshot != expected_state:
        raise RepairError("original recovery snapshot does not match journal state")
    expected_sha = journal.get("snapshot_sha256")
    if not isinstance(expected_sha, str) or not expected_sha:
        raise RepairError("journal has no recorded snapshot SHA-256")
    if _snapshot_digest(snapshot) != expected_sha:
        raise RepairError("original recovery snapshot SHA-256 mismatch")
    persistent = snapshot.get("persistent_files")
    if isinstance(persistent, dict):
        for logical, meta in persistent.items():
            if not isinstance(meta, dict) or not meta.get("exists"):
                continue
            backup = _safe_backup_file(backup_dir, meta.get("backup_file"))
            if not backup.is_file():
                raise RepairError(f"snapshot backup file missing for {logical}")
            if _sha256_file(backup) != meta.get("sha256"):
                raise RepairError(f"snapshot backup checksum mismatch for {logical}")
    return snapshot


def _qdisc_interface_state(ctx: RepairContext, iface: str | None = None) -> dict:
    target_iface = iface if iface is not None else ctx.raw_iface
    adapter, identity_error = _validated_driver_pci_adapter(ctx.root, ctx.bridge, ctx.raw_bdf)
    bdf_interfaces: list[str] = []
    if adapter:
        bdf_interfaces = sorted(
            str(item.get("name"))
            for item in adapter.get("interfaces", [])
            if item.get("name")
        )
    driver = "UNAVAILABLE"
    if adapter is not None:
        driver = (adapter.get("driver") or "none").strip() or "none"
    link = _read_ethtool_link(ctx.root, target_iface) if target_iface else {
        "status": STATUS_UNAVAILABLE,
        "reason": "interface name unavailable",
    }
    operstate = (ctx.root.read_text("sys", "class", "net", str(target_iface), "operstate") or "UNAVAILABLE").strip()
    mtu_raw = ctx.root.read_text("sys", "class", "net", str(target_iface), "mtu")
    return {
        "kind": "qdisc_interface",
        "bdf": ctx.raw_bdf,
        "interface": target_iface or "UNAVAILABLE",
        "identity_error": identity_error,
        "adapter_driver": driver,
        "bdf_interfaces": bdf_interfaces,
        "interface_present": bool(target_iface and target_iface in bdf_interfaces),
        "operstate": operstate,
        "mtu": mtu_raw.strip() if mtu_raw is not None and mtu_raw.strip() else "UNAVAILABLE",
        "link": link,
    }


def _qdisc_environment_snapshot(report: dict | None) -> dict:
    if not isinstance(report, dict):
        return {"network": None, "kernel_log": None}
    network = report.get("network")
    network_snapshot = None
    if isinstance(network, dict):
        network_snapshot = json.loads(json.dumps(network, sort_keys=True, ensure_ascii=False))
    kernel_log = report.get("kernel_log")
    kernel_snapshot = None
    if isinstance(kernel_log, dict):
        kernel_snapshot = {
            "status": kernel_log.get("status"),
            "source": kernel_log.get("source"),
            "events": json.loads(
                json.dumps(kernel_log.get("events") or {}, sort_keys=True, ensure_ascii=False)
            ),
        }
    return {"network": network_snapshot, "kernel_log": kernel_snapshot}


def _qdisc_preflight_reasons(ctx: RepairContext) -> list[str]:
    reasons: list[str] = []
    device = _qdisc_interface_state(ctx)
    if device.get("identity_error"):
        reasons.append(f"device identity safety evidence unavailable: {device.get('identity_error')}")
    if device.get("adapter_driver") in ("UNAVAILABLE", "none", ""):
        reasons.append("RTL8126 driver binding unavailable for qdisc safety snapshot")
    if not device.get("interface_present"):
        reasons.append("target interface is not canonically owned by the recorded RTL8126 PCI device")
    link = device.get("link") or {}
    if link.get("status") != STATUS_AVAILABLE:
        reasons.append(
            "required link safety evidence unavailable: "
            + str(link.get("reason") or "ethtool link state unavailable")
        )
    else:
        if link.get("carrier") is not True:
            reasons.append("interface carrier is not up; operational safety evidence unavailable")
        if link.get("link_detected") is not True:
            reasons.append("link detected is not yes; operational safety evidence unavailable")
        if not isinstance(link.get("speed_mbps"), int):
            reasons.append("link speed safety evidence unavailable")
        if link.get("duplex") not in ("Full", "Half"):
            reasons.append("link duplex safety evidence unavailable")
        if link.get("autoneg") not in ("on", "off"):
            reasons.append("link autonegotiation safety evidence unavailable")
    if device.get("operstate") != "up":
        reasons.append(f"interface operstate is {device.get('operstate')!r}, expected up for operational safety evidence")
    return reasons


def _qdisc_environment_failures(original_state: dict, current_state: dict) -> tuple[list[str], dict]:
    issues: list[str] = []
    verification = {
        "interface_operational": False,
        "driver_binding_unchanged": False,
        "link_state_unchanged": False,
        "route_network_manager_unchanged": False,
        "kernel_log_checked": False,
    }
    original_device = original_state.get("device_state") or {}
    current_device = current_state.get("device_state") or {}
    if current_device.get("identity_error"):
        issues.append(
            "required device identity safety evidence unavailable after apply: "
            + str(current_device.get("identity_error"))
        )
    if not current_device.get("interface_present"):
        issues.append("target interface is no longer present/canonically owned by the recorded RTL8126 device")
    if current_device.get("adapter_driver") in ("UNAVAILABLE", "none", ""):
        issues.append("RTL8126 driver binding safety evidence unavailable after apply")
    elif current_device.get("adapter_driver") != original_device.get("adapter_driver"):
        issues.append(
            f"RTL8126 driver binding changed after repair "
            f"({original_device.get('adapter_driver')} -> {current_device.get('adapter_driver')})"
        )
    else:
        verification["driver_binding_unchanged"] = True
    if current_device.get("operstate") != "up" or not current_device.get("interface_present"):
        issues.append("interface is not present and operational after apply")
    else:
        verification["interface_operational"] = True

    original_link = original_device.get("link") or {}
    current_link = current_device.get("link") or {}
    if original_link.get("status") != STATUS_AVAILABLE:
        issues.append("original required link safety evidence was unavailable")
    elif current_link.get("status") != STATUS_AVAILABLE:
        issues.append(
            "required link safety evidence unavailable after apply: "
            + str(current_link.get("reason") or "ethtool link state unavailable")
        )
    else:
        link_ok = True
        for field in ("carrier", "link_detected", "speed_mbps", "duplex", "autoneg"):
            before_val = original_link.get(field)
            after_val = current_link.get(field)
            if field == "carrier":
                if before_val is not True or after_val is not True:
                    link_ok = False
                    issues.append(f"carrier state degraded after apply ({before_val!r} -> {after_val!r})")
            elif field == "link_detected":
                if before_val is not True or after_val is not True:
                    link_ok = False
                    issues.append(f"link detected state degraded after apply ({before_val!r} -> {after_val!r})")
            elif before_val != after_val:
                link_ok = False
                issues.append(f"link {field} changed after apply ({before_val!r} -> {after_val!r})")
        verification["link_state_unchanged"] = link_ok

    original_env = original_state.get("environment_state") or {}
    current_env = current_state.get("environment_state") or {}
    original_network = original_env.get("network")
    current_network = current_env.get("network")
    if original_network != current_network:
        issues.append("route or NetworkManager state changed unexpectedly during qdisc repair")
    else:
        verification["route_network_manager_unchanged"] = True

    original_klog = original_env.get("kernel_log")
    current_klog = current_env.get("kernel_log")
    if isinstance(original_klog, dict) and original_klog.get("status") == STATUS_AVAILABLE:
        if not isinstance(current_klog, dict) or current_klog.get("status") != STATUS_AVAILABLE:
            issues.append("required kernel-log safety evidence became unavailable after apply")
        else:
            original_events = original_klog.get("events") or {}
            current_events = current_klog.get("events") or {}
            for name in sorted(set(original_events) | set(current_events)):
                before_val = original_events.get(name)
                after_val = current_events.get(name)
                if isinstance(before_val, int) and isinstance(after_val, int) and after_val > before_val:
                    issues.append(f"new kernel/driver event count detected after apply: {name} {before_val} -> {after_val}")
            verification["kernel_log_checked"] = True
    else:
        verification["kernel_log_checked"] = False
    return issues, verification


def _qdisc_validation_failures(original_state: dict, current_state: dict) -> tuple[list[str], dict]:
    verification = {
        "qdisc_target_valid": False,
        "interface_operational": False,
        "driver_binding_unchanged": False,
        "link_state_unchanged": False,
        "route_network_manager_unchanged": False,
        "kernel_log_checked": False,
        "snapshot_valid": False,
    }
    issues: list[str] = []
    if not _qdisc_desired_supported(current_state):
        issues.append("resulting qdisc hierarchy does not match the complete desired mq 1: / fq 8001: parent 1:1 pacing target")
    else:
        verification["qdisc_target_valid"] = True
    env_issues, env_verification = _qdisc_environment_failures(original_state, current_state)
    issues.extend(env_issues)
    verification.update(env_verification)
    return issues, verification


def capture_state(candidate: RepairCandidate, ctx: RepairContext,
                  backup_exp_dir: Path | None = None) -> dict:
    state: dict
    if candidate.id == "tcp_congestion_bbr":
        value = _current_tcp_value(ctx.root)
        state = {
            "kind": "tcp_congestion_control",
            "interface": ctx.raw_iface,
            "bdf": ctx.raw_bdf,
            "value": value if value is not None else "UNAVAILABLE",
        }
    elif candidate.id == "qdisc_mq_fq_pacing":
        qdisc = ctx.bridge.qdisc_state(ctx.raw_iface)
        state = {"kind": "qdisc", "interface": ctx.raw_iface, "bdf": ctx.raw_bdf}
        state.update(qdisc)
        state["device_state"] = _qdisc_interface_state(ctx)
        state["environment_state"] = _qdisc_environment_snapshot(ctx.diagnostic_report)
    elif candidate.id == "link_autonegotiation_on":
        state = _read_ethtool_link(ctx.root, ctx.raw_iface)
        state["bdf"] = ctx.raw_bdf
    elif candidate.id == "driver_r8126_binding":
        state = _driver_state(ctx)
    else:
        raise RepairError(f"candidate is not executable: {candidate.id}")
    if backup_exp_dir is not None:
        state["persistent_files"] = snapshot_paths(
            ctx.root, backup_exp_dir, PERSISTENT_TARGETS.get(candidate.id, [])
        )
    return state


def state_matches(candidate: RepairCandidate, state: dict, other: dict) -> bool:
    if not isinstance(state, dict) or not isinstance(other, dict):
        return False
    if candidate.id == "tcp_congestion_bbr":
        return state.get("value") == other.get("value")
    if candidate.id == "qdisc_mq_fq_pacing":
        keys = (
            "status", "matches_desired", "matches_normal_boot", "matches_recoverable_mq1",
            "root_kind", "root_handle", "leaf_count", "leaf_kind", "leaf_handle",
            "leaf_parent", "leaf_parameters",
        )
        return all(state.get(key) == other.get(key) for key in keys)
    if candidate.id == "link_autonegotiation_on":
        return (
            state.get("autoneg") == other.get("autoneg")
            and state.get("speed_mbps") == other.get("speed_mbps")
            and state.get("duplex") == other.get("duplex")
        )
    if candidate.id == "driver_r8126_binding":
        return (
            state.get("driver") == other.get("driver")
            and state.get("override") == other.get("override")
        )
    return False


def _run_checked(args: list[str], *, timeout: float = 10.0, env_extra: dict | None = None):
    res = run_command(args, timeout=timeout, env_extra=env_extra)
    if not res.available:
        raise ApplyError(res.reason or f"{args[0]} unavailable")
    if not res.ok:
        detail = (res.stderr or res.stdout or "").strip()
        raise ApplyError(f"{args[0]} failed: {detail or res.reason}")
    return res


def _write_tcp_runtime(root: DoctorRoot, target: str):
    path = root.path("proc", "sys", "net", "ipv4", "tcp_congestion_control")
    try:
        if not path.parent.is_dir():
            raise ApplyError("runtime tcp_congestion_control path unavailable")
        # Runtime procfs/sysctl attributes cannot be replaced with rename(2);
        # direct write is the allowlisted runtime operation.
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(target + "\n")
    except OSError as exc:
        raise ApplyError(f"could not set runtime tcp_congestion_control: {exc}") from exc


def _run_qdisc_restore(candidate: RepairCandidate, ctx: RepairContext, original: dict,
                       *, journal: dict | None = None, store: StateStore | None = None):
    if _qdisc_original_supported(original):
        leaf_kind = "fq_codel"
    elif _qdisc_desired_supported(original):
        leaf_kind = "fq"
    else:
        raise ApplyError("original qdisc state is not an exact supported recovery state")
    params = _qdisc_restore_parameters(leaf_kind, original.get("leaf_parameters"))
    use_journal = journal is not None and store is not None
    current = ctx.bridge.qdisc_state(ctx.raw_iface)
    if current.get("status") != STATUS_AVAILABLE:
        raise ApplyError("current qdisc state unavailable for restoration")
    if not _qdisc_root_matches_original(current, original):
        raise DriftError(
            "current qdisc root hierarchy does not match the recorded original root; "
            "refusing to modify an unknown or changed root"
        )
    if _qdisc_core(current) == _qdisc_core(original):
        return
    current_classification = _qdisc_classify_state(current, original)
    if current_classification == "UNRELATED":
        direct_supported = (
            not use_journal
            and (_qdisc_original_supported(current) or _qdisc_desired_supported(current))
        )
        if not direct_supported:
            raise DriftError(
                "current qdisc topology is neither the recorded original, the intended target, "
                "nor a recognized root-only intermediate state"
            )
    if current.get("leaf_count") != 0:
        if use_journal:
            if current_classification != "TARGET":
                raise DriftError(
                    "current qdisc contains an unexpected leaf; refusing rollback delete"
                )
            expected_before = _qdisc_expectation_target()
        else:
            expected_before = {"classification": "DIRECT_SUPPORTED"}
        expected_after = _qdisc_expectation_root_only()
        args_del = ["tc", "qdisc", "del", "dev", ctx.raw_iface, "parent", "1:1"]
        if use_journal:
            _run_qdisc_step(
                ctx, original, journal, store,
                "rollback_delete_current_leaf", args_del,
                expected_before, expected_after,
            )
        else:
            _run_qdisc_mutation(args_del)
            after_del = ctx.bridge.qdisc_state(ctx.raw_iface)
            if after_del.get("status") != STATUS_AVAILABLE or after_del.get("leaf_count") != 0:
                raise ApplyError("qdisc leaf deletion did not produce a root-only hierarchy")
            if not _qdisc_root_matches_original(after_del, original):
                raise ApplyError("qdisc root changed unexpectedly during leaf deletion")
    else:
        if not _qdisc_root_only_mq1(current, original):
            raise DriftError("current qdisc leaf is absent but root-only state is not valid")
    current = ctx.bridge.qdisc_state(ctx.raw_iface)
    if current.get("status") != STATUS_AVAILABLE or not _qdisc_root_only_mq1(current, original):
        raise ApplyError("qdisc hierarchy is not in the expected root-only intermediate state before restore add")
    args_add = [
        "tc", "qdisc", "add", "dev", ctx.raw_iface, "parent", "1:1",
        "handle", "8001:", leaf_kind, *params,
    ]
    if use_journal:
        _run_qdisc_step(
            ctx, original, journal, store,
            "rollback_add_original_leaf", args_add,
            _qdisc_expectation_root_only(), _qdisc_expectation_original(original),
        )
    else:
        _run_qdisc_mutation(args_add)
    restored = ctx.bridge.qdisc_state(ctx.raw_iface)
    if _qdisc_core(restored) != _qdisc_core(original):
        raise ApplyError("restored qdisc does not match the exact recorded original configuration")


def apply_candidate(candidate: RepairCandidate, ctx: RepairContext, original: dict,
                    *, journal: dict | None = None, store: StateStore | None = None) -> dict:
    current = capture_state(candidate, ctx)
    if not state_matches(candidate, current, original):
        raise DriftError("configuration changed before apply; original snapshot no longer matches current state")
    if candidate.id == "tcp_congestion_bbr":
        if original.get("value") == "bbr":
            raise RepairRefused("runtime congestion control is already bbr")
        _write_tcp_runtime(ctx.root, "bbr")
        if os.environ.get("RTL8126_DOCTOR_TEST_CRASH_AFTER_TCP_WRITE") == "1":
            os._exit(99)
    elif candidate.id == "qdisc_mq_fq_pacing":
        if _qdisc_desired_supported(original):
            raise RepairRefused("qdisc is already at the exact desired mq 1: / fq 8001: parent 1:1 pacing state (ALREADY_AT_TARGET)")
        if not _qdisc_original_supported(original):
            raise RepairRefused("qdisc state is not the exact supported recoverable mq 1: / fq_codel 8001: state")
        if journal is not None and store is not None:
            probe = ctx.bridge.qdisc_state(ctx.raw_iface)
            if _qdisc_core(probe) != _qdisc_core(original):
                raise DriftError("qdisc topology changed before apply; original snapshot no longer matches observed state")
            _run_qdisc_step(
                ctx, original, journal, store,
                "apply_delete_original_leaf",
                ["tc", "qdisc", "del", "dev", ctx.raw_iface, "parent", "1:1"],
                _qdisc_expectation_original(original),
                _qdisc_expectation_root_only(),
            )
            _run_qdisc_step(
                ctx, original, journal, store,
                "apply_add_target_leaf",
                ["tc", "qdisc", "add", "dev", ctx.raw_iface, "parent", "1:1",
                 "handle", "8001:", "fq", "pacing"],
                _qdisc_expectation_root_only(),
                _qdisc_expectation_target(),
            )
        else:
            _run_checked(["tc", "qdisc", "del", "dev", ctx.raw_iface, "parent", "1:1"])
            _run_checked([
                "tc", "qdisc", "add", "dev", ctx.raw_iface, "parent", "1:1",
                "handle", "8001:", "fq", "pacing",
            ])
    elif candidate.id == "link_autonegotiation_on":
        if original.get("autoneg") != "off":
            raise RepairRefused("original link autonegotiation is not off")
        if not isinstance(original.get("speed_mbps"), int):
            raise RepairRefused("original forced link speed is not a known numeric speed")
        if str(original.get("duplex")) not in ("Full", "Half"):
            raise RepairRefused("original forced duplex is not Full/Half")
        _run_checked(["ethtool", "-s", ctx.raw_iface, "autoneg", "on"])
    elif candidate.id == "driver_r8126_binding":
        if original.get("driver") != "r8169":
            raise RepairRefused("original driver is not r8169")
        if original.get("override", "") not in ("",):
            raise RepairRefused("driver_override is not empty; refusing driver experiment without exact override rollback")
        preflight_reasons = _driver_apply_preflight_reasons(ctx)
        if preflight_reasons:
            raise RepairRefused(
                "driver preflight refused: " + "; ".join(preflight_reasons),
                reasons=preflight_reasons,
            )
        _run_driver_helper(ctx, "bind")
    else:
        raise RepairError(f"candidate apply operation not allowlisted: {candidate.id}")
    applied = capture_state(candidate, ctx)
    if not validate_applied_state(candidate, applied, original, ctx=ctx):
        raise ApplyError("post-apply validation failed")
    return applied


def validate_applied_state(candidate: RepairCandidate, state: dict, original: dict,
                          ctx: RepairContext | None = None) -> bool:
    if candidate.id == "tcp_congestion_bbr":
        return state.get("value") == "bbr"
    if candidate.id == "qdisc_mq_fq_pacing":
        return _qdisc_desired_supported(state)
    if candidate.id == "link_autonegotiation_on":
        return state.get("status") == STATUS_AVAILABLE and state.get("autoneg") == "on"
    if candidate.id == "driver_r8126_binding":
        if state.get("status") != STATUS_AVAILABLE or state.get("driver") != "r8126":
            return False
        if ctx is not None:
            ready, _reason = _driver_recovery_module_ready(ctx)
            if not ready:
                return False
        return True
    return False


def _rollback_state(candidate: RepairCandidate, ctx: RepairContext, original: dict,
                    *, journal: dict | None = None, store: StateStore | None = None) -> dict:
    current = capture_state(candidate, ctx)
    if state_matches(candidate, current, original):
        return current
    if candidate.id == "tcp_congestion_bbr":
        old = original.get("value")
        if not isinstance(old, str) or not old or old == "UNAVAILABLE":
            raise ApplyError("original congestion control value unavailable for rollback")
        _write_tcp_runtime(ctx.root, old)
    elif candidate.id == "qdisc_mq_fq_pacing":
        _run_qdisc_restore(candidate, ctx, original, journal=journal, store=store)
    elif candidate.id == "link_autonegotiation_on":
        speed = original.get("speed_mbps")
        duplex = original.get("duplex")
        if not isinstance(speed, int) or duplex not in ("Full", "Half"):
            raise ApplyError("original forced link settings unavailable for rollback")
        _run_checked([
            "ethtool", "-s", ctx.raw_iface, "autoneg", "off",
            "speed", str(speed), "duplex", str(duplex),
        ])
    elif candidate.id == "driver_r8126_binding":
        if original.get("driver") != "r8169" or original.get("override", "") != "":
            raise ApplyError("original driver snapshot is not the supported r8169/empty-override state")
        _run_driver_helper(ctx, "restore")
    else:
        raise RepairError(f"candidate rollback operation not allowlisted: {candidate.id}")
    restored = capture_state(candidate, ctx)
    if not state_matches(candidate, restored, original):
        raise ApplyError("rollback verification failed")
    return restored


def _driver_helper_paths() -> tuple[Path | None, Path | None]:
    root = Path(__file__).resolve().parent.parent
    common = find_common_sh()
    helpers = [
        root / "files" / "usr" / "local" / "libexec" / "rtl8126-bind",
        Path("/usr/local/libexec/rtl8126-bind"),
    ]
    helper = next((p for p in helpers if p.is_file()), None)
    return common, helper


def _run_driver_helper(ctx: RepairContext, mode: str):
    common, helper = _driver_helper_paths()
    if common is None or helper is None:
        raise ApplyError("existing common.sh or rtl8126-bind helper unavailable for driver operation")
    if mode == "bind":
        script = r"""
set -u
common="$1"; helper="$2"; bdf="$3"
export RTL8126_COMMON="$common"
export RTL8126_PCI_DEV="$bdf"
. "$common" || exit 1
. "$helper" || exit 1
main
"""
        args = ["bash", "-c", script, "rtl8126-doctor", str(common), str(helper), ctx.raw_bdf]
    else:
        script = r"""
set -u
common="$1"; bdf="$2"
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${PATH}"
export PATH
. "$common" || exit 1
rtl8126_restore_r8169 "$bdf"
"""
        args = ["bash", "-c", script, "rtl8126-doctor", str(common), ctx.raw_bdf]
    _run_checked(
        args,
        timeout=20.0,
        env_extra={"RTL8126_SYSFS_ROOT": str(ctx.root.path("sys"))},
    )


# ---------------------------------------------------------------------------
# Baseline, gates and ranking


def _validate_baseline_report(baseline: dict, target: dict) -> dict:
    errors = []
    if not isinstance(baseline, dict):
        return {"valid": False, "errors": ["baseline is not a JSON object"]}
    if baseline.get("report_type") not in (None, BENCHMARK_REPORT_TYPE):
        errors.append("baseline is not an rtl8126-doctor benchmark report")
    if baseline.get("mode") not in ("lan", "wan"):
        errors.append(f"baseline mode is not lan/wan: {baseline.get('mode')!r}")
    if baseline.get("status") != "COMPLETE":
        errors.append(f"baseline status is {baseline.get('status')!r}, not COMPLETE")
    tool_info = baseline.get("tool_info", {})
    if tool_info.get("status") != STATUS_AVAILABLE:
        errors.append("baseline benchmark tool was not AVAILABLE")
    compat = baseline.get("compatibility", {})
    if compat.get("interface_fingerprint") != target.get("interface_fingerprint"):
        errors.append("baseline interface fingerprint does not match selected current interface")
    if compat.get("hardware_key") != target.get("hardware_key"):
        errors.append("baseline hardware key does not match selected current hardware")
    aggregate = baseline.get("aggregate", {})
    if aggregate.get("status") != "COMPLETE":
        errors.append(f"baseline aggregate status is {aggregate.get('status')!r}")
    if int(aggregate.get("runs_complete", 0) or 0) < 2:
        errors.append("baseline needs at least two complete measured runs")
    metric_stats = []
    if baseline.get("mode") == "lan":
        metric_stats.append(("throughput", aggregate.get("throughput", {})))
    elif baseline.get("mode") == "wan":
        metric_stats.append(("download", aggregate.get("download", {})))
        metric_stats.append(("upload", aggregate.get("upload", {})))
    for name, stats in metric_stats:
        count = stats.get("sample_count", 0) if isinstance(stats, dict) else 0
        rel = stats.get("relative_range_percent") if isinstance(stats, dict) else None
        if not isinstance(count, int) or count < 2:
            errors.append(f"baseline {name} has fewer than two numeric samples")
        if not isinstance(rel, (int, float)):
            errors.append(f"baseline {name} run-to-run variability unavailable")
        elif rel > BASELINE_MAX_RELATIVE_RANGE_PERCENT:
            errors.append(
                f"baseline {name} relative range {rel}% exceeds repeatability threshold {BASELINE_MAX_RELATIVE_RANGE_PERCENT}%"
            )
    return {"valid": not errors, "errors": errors}


def detect_remote_session() -> bool:
    return any(os.environ.get(name) for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))


def independent_recovery_path(ctx: RepairContext) -> tuple[bool, list[str]]:
    target_token = ctx.target["target"]["interface"]
    candidates = []
    for iface in ctx.diagnostic_report.get("interfaces", []):
        if iface.get("name") == target_token:
            continue
        carrier = iface.get("operational", {}).get("carrier")
        if carrier is True:
            candidates.append(str(iface.get("id")))
    return bool(candidates), candidates


def _baseline_config_from_report(baseline: dict, server: str | None,
                                 server_id: str | None) -> BenchmarkConfig:
    compat = baseline.get("compatibility", {})
    plan = baseline.get("plan", {})
    mode = compat.get("mode") or baseline.get("mode")
    aggregate = baseline.get("aggregate", {})
    runs = aggregate.get("runs_requested")
    if not isinstance(runs, int) or runs < 2:
        runs = 3 if mode == "lan" else 2
    if mode == "lan":
        if not server:
            raise RepairRefused("LAN experiment requires --benchmark-server matching the baseline endpoint")
        if any(ch.isspace() for ch in server):
            raise RepairRefused("--benchmark-server must not contain whitespace")
        port = plan.get("port") if isinstance(plan.get("port"), int) else 5201
        if not (1 <= port <= 65535):
            raise RepairRefused("baseline LAN port is outside 1..65535")
        protocol = compat.get("protocol") or "tcp"
        expected_fp = _hash_text(f"iperf3|{server}|{port}|{protocol}")
        if expected_fp != compat.get("endpoint_fingerprint"):
            raise RepairRefused("--benchmark-server/port/protocol does not match baseline endpoint fingerprint")
        direction = compat.get("direction")
        streams = compat.get("streams")
        duration = compat.get("duration_seconds")
        warmup = compat.get("warmup_seconds")
        if (
            not isinstance(streams, int)
            or isinstance(streams, bool)
            or not (1 <= streams <= 1024)
        ):
            raise RepairRefused("baseline LAN compatibility lacks valid streams (1..1024)")
        if (
            not isinstance(duration, (int, float))
            or isinstance(duration, bool)
            or not (0 < float(duration) <= 86400)
        ):
            raise RepairRefused("baseline LAN compatibility lacks valid duration (0..86400 seconds)")
        if warmup is None:
            warmup = 0.0
        if (
            not isinstance(warmup, (int, float))
            or isinstance(warmup, bool)
            or not (0 <= float(warmup) < float(duration))
        ):
            raise RepairRefused("baseline LAN compatibility lacks valid warmup smaller than duration")
        if not isinstance(runs, int) or isinstance(runs, bool) or not (2 <= runs <= 100):
            raise RepairRefused("baseline LAN runs_requested must be between 2 and 100")
        bind = plan.get("bind_address")
        if bind and str(bind).startswith("<redacted"):
            raise RepairRefused("baseline used a redacted bind address; rerun baseline with --include-sensitive or use a baseline without address binding")
        udp = protocol == "udp"
        return BenchmarkConfig(
            mode="lan", server=server, port=port, reverse=(direction == "download"),
            streams=streams, duration=float(duration), warmup=float(warmup), runs=int(runs),
            udp=udp, udp_bandwidth=(plan.get("udp_bandwidth") if udp else None),
            bind_address=(bind if isinstance(bind, str) and bind and not bind.startswith("<redacted") else None),
        )
    if mode == "wan":
        selection = compat.get("server_selection")
        if selection == "explicit" and not server_id:
            raise RepairRefused("WAN baseline used an explicit server; provide --benchmark-server-id")
        if server_id:
            expected_fp = _hash_text(f"speedtest|{server_id}")
            if expected_fp != compat.get("endpoint_fingerprint"):
                raise RepairRefused("--benchmark-server-id does not match baseline server fingerprint")
        if not isinstance(runs, int) or isinstance(runs, bool) or not (2 <= runs <= 10):
            raise RepairRefused("baseline WAN runs_requested must be between 2 and 10")
        return BenchmarkConfig(mode="wan", server_id=server_id, runs=int(runs))
    raise RepairRefused(f"unsupported baseline mode: {mode!r}")


def _candidate_evidence(candidate: RepairCandidate, ctx: RepairContext,
                        baseline: dict | None) -> tuple[bool, list[str], int]:
    reasons: list[str] = []
    evidence_count = 0
    rules = ctx.finding_rules()
    baseline = baseline or {}
    hypotheses = {item.get("rule_id") for item in baseline.get("hypotheses", [])}
    baseline_complete = baseline.get("status") == "COMPLETE"
    iface = ctx.target_interface_report()
    tcp = ctx.diagnostic_report.get("tcp", {})
    current_cc = tcp.get("congestion_control")
    baseline_quality_hyp = hypotheses & {
        "adaptive.single_stream_low_vs_link", "adaptive.local_retransmissions_high",
        "adaptive.single_stream_context",
    }
    if candidate.id == "tcp_congestion_bbr":
        if current_cc == "bbr":
            reasons.append("runtime congestion control is already bbr")
        bbr_status = tcp.get("bbr", {}).get("status")
        if bbr_status != STATUS_AVAILABLE:
            reasons.append(f"BBR support is {bbr_status}, not AVAILABLE")
        if "tcp.bbr_available_not_active" in rules:
            evidence_count += 1
        else:
            reasons.append("missing diagnostic evidence tcp.bbr_available_not_active")
        if baseline_quality_hyp:
            evidence_count += 1
        else:
            reasons.append("baseline lacks a throughput/retransmission hypothesis supporting BBR test")
        if not baseline_complete:
            reasons.append("baseline benchmark is not complete")
    elif candidate.id == "qdisc_mq_fq_pacing":
        qdisc = iface.get("qdisc", {}) if iface else {}
        if _qdisc_desired_supported(qdisc):
            reasons.append("qdisc is already at the exact desired mq 1: / fq 8001: parent 1:1 pacing state (ALREADY_AT_TARGET)")
        elif _qdisc_original_supported(qdisc):
            evidence_count += 1
        else:
            reasons.append("qdisc is not the exact recoverable mq 1: / fq_codel 8001: parent 1:1 state or exact desired target state")
        # A benchmark baseline is optional for this configuration repair.
        # Eligibility is governed by the exact supported starting topology,
        # runtime snapshot/rollback prerequisites and post-apply safety checks.
    elif candidate.id == "link_autonegotiation_on":
        if "link.autonegotiation_disabled" in rules:
            evidence_count += 1
        else:
            reasons.append("missing diagnostic finding link.autonegotiation_disabled")
        link = _read_ethtool_link(ctx.root, ctx.raw_iface)
        if link.get("status") != STATUS_AVAILABLE:
            reasons.append(f"ethtool link state unavailable: {link.get('reason')}")
        elif link.get("autoneg") != "off":
            reasons.append("link autonegotiation is not currently off")
        if not isinstance(link.get("speed_mbps"), int) or link.get("duplex") not in ("Full", "Half"):
            reasons.append("original forced speed/duplex unavailable for rollback")
        if not baseline_complete:
            reasons.append("baseline benchmark is not complete")
    elif candidate.id == "driver_r8126_binding":
        if "driver.bound_to_r8169" in rules:
            evidence_count += 1
        else:
            reasons.append("current RTL8126 is not bound to r8169")
        symptoms = rules & {"log.tx_timeout_or_watchdog", "log.rtl_rxtx_empty_cond", "link.errors_or_drops"}
        if symptoms or "adaptive.local_retransmissions_high" in hypotheses:
            evidence_count += len(symptoms) + (1 if "adaptive.local_retransmissions_high" in hypotheses else 0)
        else:
            reasons.append("r8169 binding alone is not enough; missing timeout/FIFO/error/retransmission evidence")
        adapters = ctx.diagnostic_report.get("adapters", [])
        adapter = next((a for a in adapters if a.get("id") == (
            iface.get("adapter_id") if iface else None
        )), None)
        if not adapter:
            reasons.append("selected adapter not found for driver preflight")
        else:
            module = adapter.get("driver", {}).get("module", {})
            if module.get("status") != STATUS_AVAILABLE:
                reasons.append("r8126 module metadata not AVAILABLE")
            elif module.get("origin") != "dkms":
                reasons.append(f"r8126 module origin is {module.get('origin')}, expected dkms")
            if adapter.get("driver", {}).get("recovery_module", {}).get("status") != STATUS_AVAILABLE:
                reasons.append("r8169 recovery module metadata not AVAILABLE")
            if adapter.get("driver", {}).get("current_driver") != "r8169":
                reasons.append("current driver is not r8169")
        reasons.extend(_driver_apply_preflight_reasons(ctx))
        if not baseline_complete:
            reasons.append("baseline benchmark is not complete")
    elif candidate.critical_refused:
        reasons.append("CRITICAL candidates are always excluded from execution and guided selection")
    else:
        reasons.append("this repair cannot be run by the repair workflow")
    return (not reasons), reasons, evidence_count


def _baseline_current_drift(ctx: RepairContext, baseline: dict) -> list[str]:
    compat = baseline.get("compatibility", {})
    if not compat:
        return []
    from .benchmark_engine import _environment_compatibility
    current_env = _environment_compatibility(ctx.diagnostic_report, ctx.target)
    drift = []
    for field, value in current_env.items():
        if compat.get(field) != value:
            drift.append(f"current {field}={value!r} differs from baseline {compat.get(field)!r}")
    for field in ("driver", "kernel_release"):
        current = ctx.target["driver"] if field == "driver" else ctx.target["kernel_release"]
        if compat.get(field) != current:
            drift.append(f"current {field}={current!r} differs from baseline {compat.get(field)!r}")
    if compat.get("interface_fingerprint") != ctx.target["interface_fingerprint"]:
        drift.append("interface fingerprint drift")
    if compat.get("hardware_key") != ctx.target["hardware_key"]:
        drift.append("hardware key drift")
    return drift


def _stability_evidence_availability(telemetry: dict) -> tuple[bool, bool]:
    errors = telemetry.get("interface_errors_drops", {}) or {}
    deltas = errors.get("deltas_total")
    errors_available = (
        errors.get("status") == STATUS_AVAILABLE
        and isinstance(deltas, dict)
        and bool(deltas)
    )
    tcp = telemetry.get("tcp_retransmissions", {}) or {}
    ratio = tcp.get("retransmission_ratio")
    tcp_available = (
        tcp.get("status") == STATUS_AVAILABLE
        and isinstance(ratio, (int, float))
        and not isinstance(ratio, bool)
    )
    return errors_available, tcp_available


def evaluate_experiment(baseline: dict, candidate: dict, declared_change: dict,
                        comparison: dict | None = None) -> dict:
    comparison = comparison or compare_controlled_experiment(baseline, candidate, declared_change)
    stability: list[str] = []
    base_agg = baseline.get("aggregate", {})
    cand_agg = candidate.get("aggregate", {})
    base_tel = base_agg.get("telemetry", {})
    cand_tel = cand_agg.get("telemetry", {})
    base_errors_ok, base_tcp_ok = _stability_evidence_availability(base_tel)
    cand_errors_ok, cand_tcp_ok = _stability_evidence_availability(cand_tel)
    stability_evidence = {
        "baseline": {
            "interface_errors_drops_available": base_errors_ok,
            "tcp_retransmissions_available": base_tcp_ok,
        },
        "candidate": {
            "interface_errors_drops_available": cand_errors_ok,
            "tcp_retransmissions_available": cand_tcp_ok,
        },
    }
    missing_stability: list[str] = []
    if not base_errors_ok:
        missing_stability.append("baseline interface error/drop telemetry unavailable")
    if not cand_errors_ok:
        missing_stability.append("candidate interface error/drop telemetry unavailable")
    if not base_tcp_ok:
        missing_stability.append("baseline TCP retransmission telemetry unavailable")
    if not cand_tcp_ok:
        missing_stability.append("candidate TCP retransmission telemetry unavailable")
    if base_errors_ok and cand_errors_ok:
        base_errors = sum(
            v for v in (base_tel.get("interface_errors_drops", {}).get("deltas_total", {}) or {}).values()
            if isinstance(v, int) and not isinstance(v, bool)
        )
        cand_errors = sum(
            v for v in (cand_tel.get("interface_errors_drops", {}).get("deltas_total", {}) or {}).values()
            if isinstance(v, int) and not isinstance(v, bool)
        )
        if cand_errors > base_errors:
            stability.append(f"interface errors/drops increased ({base_errors} -> {cand_errors})")
    if base_tcp_ok and cand_tcp_ok:
        base_tcp = base_tel.get("tcp_retransmissions", {})
        cand_tcp = cand_tel.get("tcp_retransmissions", {})
        base_ratio = base_tcp.get("retransmission_ratio")
        cand_ratio = cand_tcp.get("retransmission_ratio")
        if cand_ratio > base_ratio and cand_ratio > RETRANSMISSION_HIGH_RATIO:
            stability.append(
                f"TCP retransmission ratio increased ({base_ratio} -> {cand_ratio}) above {RETRANSMISSION_HIGH_RATIO}"
            )
    if baseline.get("mode") == "wan" and candidate.get("mode") == "wan":
        for metric in ("latency_ms", "packet_loss_percent"):
            b = base_agg.get("provider_reported", {}).get(metric, {})
            c = cand_agg.get("provider_reported", {}).get(metric, {})
            b_med, c_med = b.get("median_mbps"), c.get("median_mbps")
            if isinstance(b_med, (int, float)) and isinstance(c_med, (int, float)):
                threshold = max(b.get("range_mbps") or 0.0, c.get("range_mbps") or 0.0)
                if c_med > b_med and (c_med - b_med) > threshold:
                    stability.append(f"provider-reported {metric} regressed ({b_med} -> {c_med})")
    metrics = comparison.get("metrics", {})
    max_rel_range = 0.0
    rel_known = True
    for metric in metrics.values():
        for side in ("baseline", "candidate"):
            rel = metric.get(side, {}).get("relative_range_percent")
            if isinstance(rel, (int, float)):
                max_rel_range = max(max_rel_range, float(rel))
            else:
                rel_known = False
    verdict = "ROLLBACK"
    classification = comparison.get("overall_verdict", "INCOMPATIBLE")
    if not comparison.get("compatible"):
        classification = "INCOMPATIBLE"
        verdict = "ROLLBACK"
        reasons = ["controlled comparison rejected: " + "; ".join(
            item.get("reason", item.get("field", "incompatible"))
            for item in comparison.get("incompatibilities", [])
        )]
    elif missing_stability:
        classification = "INCONCLUSIVE_STABILITY_UNAVAILABLE"
        verdict = "INCONCLUSIVE"
        reasons = missing_stability
    elif stability:
        classification = "STABILITY_REGRESSION"
        verdict = "ROLLBACK"
        reasons = stability
    elif not rel_known or max_rel_range > EXPERIMENT_MAX_RELATIVE_RANGE_PERCENT:
        classification = "INCONCLUSIVE_EXCESSIVE_VARIABILITY"
        verdict = "INCONCLUSIVE"
        reasons = [f"relative run-to-run range {max_rel_range}% exceeds {EXPERIMENT_MAX_RELATIVE_RANGE_PERCENT}%"]
    elif comparison.get("overall_verdict") == "IMPROVEMENT_EXCEEDS_VARIATION":
        classification = "PERFORMANCE_IMPROVEMENT"
        verdict = "KEEP"
        reasons = ["median improvement exceeds run-to-run variation with stable available telemetry"]
    elif comparison.get("overall_verdict") == "REGRESSION_EXCEEDS_VARIATION":
        classification = "PERFORMANCE_REGRESSION"
        verdict = "ROLLBACK"
        reasons = ["median regression exceeds run-to-run variation"]
    elif comparison.get("overall_verdict") == "INSUFFICIENT_REPETITIONS":
        classification = "INCONCLUSIVE_INSUFFICIENT_REPETITIONS"
        verdict = "INCONCLUSIVE"
        reasons = ["insufficient repeated samples to establish improvement"]
    else:
        classification = "INCONCLUSIVE_WITHIN_VARIATION"
        verdict = "INCONCLUSIVE"
        reasons = ["median change is within run-to-run variation"]
    return {
        "verdict": verdict,
        "classification": classification,
        "reasons": reasons,
        "stability_regressions": stability,
        "stability_evidence": stability_evidence,
        "comparison": comparison,
        "max_relative_range_percent": round(max_rel_range, 4) if rel_known else None,
        "rule": "KEEP only for compatible repeated data with available interface-error and TCP-retransmission telemetry where median improvement exceeds variation and no stability regression is observed; otherwise roll back or mark inconclusive.",
    }


def _declared_change_for(candidate: RepairCandidate, original: dict,
                         baseline: dict | None = None) -> dict:
    if candidate.id == "tcp_congestion_bbr":
        return {"variable": "tcp_congestion_control", "from": original.get("value"), "to": "bbr"}
    if candidate.id == "qdisc_mq_fq_pacing":
        return {"variable": "qdisc", "from": "recoverable_mq1_fq_codel", "to": "desired_fq_pacing"}
    if candidate.id == "link_autonegotiation_on":
        return {"variable": "link_autonegotiation", "from": "off", "to": "on"}
    if candidate.id == "driver_r8126_binding":
        return {"variable": "driver", "from": "r8169", "to": "r8126"}
    raise RepairError(f"no declared change for candidate {candidate.id}")


def _safe_journal_summary(journal: dict) -> dict:
    return {
        "experiment_id": journal.get("experiment_id"),
        "candidate_id": journal.get("candidate_id"),
        "risk": journal.get("risk"),
        "status": journal.get("status"),
        "created_at": journal.get("created_at"),
        "updated_at": journal.get("updated_at"),
        "target": journal.get("target"),
        "declared_change": journal.get("declared_change"),
        "evaluation": {
            k: v for k, v in (journal.get("evaluation") or {}).items()
            if k != "comparison"
        } if journal.get("evaluation") else None,
        "comparison": journal.get("comparison"),
        "error": journal.get("error"),
        "manual_recovery": journal.get("manual_recovery"),
        "interface_attention": journal.get("interface_attention"),
        "qdisc_restored": journal.get("qdisc_restored"),
        "environment_attention": journal.get("environment_attention"),
        "environment_verification": journal.get("environment_verification"),
        "rollback": journal.get("rollback"),
        "backup_dir": journal.get("backup_dir"),
        "baseline_provided": journal.get("baseline_provided"),
        "benchmark_mode": journal.get("benchmark_mode"),
        "boot_id": journal.get("boot_id"),
        "transaction": journal.get("transaction"),
        "verification": journal.get("verification"),
        "best_known_saved": journal.get("best_known_saved", False),
        "persistence": journal.get("persistence"),
    }


def _rollback_environment_attention(ctx: RepairContext, original_state: dict, journal: dict) -> dict:
    original_device = original_state.get("device_state") or {}
    issues: list[str] = []
    verification = {
        "interface_identified": False,
        "driver_binding_healthy": False,
        "link_state_healthy": False,
        "route_network_manager_consistent": False,
        "kernel_log_checked": False,
    }
    current_state = None
    fresh_iface = ctx.raw_iface
    try:
        fresh_ctx = build_repair_context(ctx.root, ctx.redactor, fresh_iface)
        fresh_iface = fresh_ctx.raw_iface
        current_state = capture_state(get_candidate("qdisc_mq_fq_pacing"), fresh_ctx)
    except Exception as exc:
        issues.append(f"fresh environment verification unavailable after rollback: {exc}")
        try:
            fallback = capture_state(get_candidate("qdisc_mq_fq_pacing"), ctx)
            current_state = fallback
        except Exception:
            current_state = None
    if current_state is None:
        issues.append("current device/environment state could not be observed after rollback")
        verification["environment_attention"] = issues
        return verification
    current_device = current_state.get("device_state") or {}
    if current_device.get("identity_error"):
        issues.append(f"device identity unavailable after rollback: {current_device.get('identity_error')}")
    elif current_device.get("interface_present"):
        verification["interface_identified"] = True
    else:
        issues.append("original target interface is not present/canonically owned after rollback")
    if current_device.get("adapter_driver") in ("UNAVAILABLE", "none", ""):
        issues.append("driver binding unavailable after rollback")
    elif current_device.get("adapter_driver") != original_device.get("adapter_driver"):
        issues.append(
            "driver binding differs after rollback "
            f"({original_device.get('adapter_driver')} -> {current_device.get('adapter_driver')})"
        )
    else:
        verification["driver_binding_healthy"] = True
    current_link = current_device.get("link") or {}
    original_link = original_device.get("link") or {}
    if current_link.get("status") != STATUS_AVAILABLE:
        issues.append("link state unavailable after rollback")
    elif (
        current_link.get("carrier") is not True
        or current_link.get("link_detected") is not True
        or current_link.get("speed_mbps") != original_link.get("speed_mbps")
        or current_link.get("duplex") != original_link.get("duplex")
        or current_link.get("autoneg") != original_link.get("autoneg")
    ):
        issues.append("carrier/link state still differs from the original healthy state after rollback")
    else:
        verification["link_state_healthy"] = True
    original_network = (original_state.get("environment_state") or {}).get("network")
    current_network = (current_state.get("environment_state") or {}).get("network")
    if original_network != current_network:
        issues.append("route or NetworkManager state differs from the original snapshot after rollback")
    else:
        verification["route_network_manager_consistent"] = True
    env_issues, env_verification = _qdisc_environment_failures(original_state, current_state)
    # Keep only kernel-log evidence from the shared helper for this separate summary.
    for issue in env_issues:
        if issue.startswith("new kernel/driver event") or issue.startswith("required kernel-log"):
            issues.append(issue)
    verification["kernel_log_checked"] = env_verification.get("kernel_log_checked", False)
    verification["environment_attention"] = issues
    return verification


def _qdisc_state_classification(state: dict) -> str:
    if state.get("status") != STATUS_AVAILABLE:
        return "UNAVAILABLE"
    if _qdisc_desired_supported(state):
        return "ALREADY_AT_TARGET"
    if _qdisc_original_supported(state):
        return "RECOVERABLE_MQ1_FQ_CODEL"
    if state.get("matches_normal_boot") is True:
        return "NORMAL_BOOT_MQ0_FQ_CODEL"
    return "UNSUPPORTED_OR_CUSTOM"


def live_repair_state_snapshot(root: DoctorRoot, redactor: Redactor,
                               requested_interface: str | None = None) -> dict:
    """Read-only live qdisc/device snapshot for status and rollback reports."""
    try:
        ctx = build_repair_context(root, redactor, requested_interface)
        qdisc = ctx.bridge.qdisc_state(ctx.raw_iface)
        return {
            "status": STATUS_AVAILABLE,
            "target": ctx.target.get("target"),
            "driver": ctx.target.get("driver"),
            "kernel_release": ctx.target.get("kernel_release"),
            "qdisc": qdisc,
            "qdisc_classification": _qdisc_state_classification(qdisc),
            "device": _qdisc_interface_state(ctx),
        }
    except Exception as exc:
        return {"status": STATUS_UNAVAILABLE, "reason": str(exc)}


def repair_rollback_summary(journals: list[dict], store: StateStore) -> dict:
    pending = pending_recovery_summary(store)
    successful = [
        item for item in journals
        if item.get("status") in ("VALIDATED", "KEPT")
    ]
    last_success = successful[-1] if successful else None
    newest = journals[-1] if journals else None
    backup_dir = last_success.get("backup_dir") if last_success else None
    snapshot_available = bool(
        isinstance(backup_dir, str) and (Path(backup_dir) / "original_state.json").is_file()
    )
    rollback = newest.get("rollback") if newest and isinstance(newest.get("rollback"), dict) else None
    rollback_verified = rollback.get("success") if rollback is not None else None
    newest_status = newest.get("status") if newest else None
    active_unresolved = RECOVERY_ACTIVE_STATUSES | {"PLANNED"}
    recovery_required = (
        newest_status in ("ROLLBACK_FAILED", "ROLLBACK_BLOCKED_DRIFT", "REBOOT_STALE", "FAILED")
        or newest_status in active_unresolved
        or any(
            item.get("action") in ("recover", "manual_required") or item.get("journal_error")
            for item in pending
        )
        or bool(store.journal_errors)
    )
    return {
        "last_applied_repair": _safe_journal_summary(last_success) if last_success else None,
        "newest_transaction": _safe_journal_summary(newest) if newest else None,
        "available_rollback_snapshot": backup_dir if snapshot_available else None,
        "rollback_verified": rollback_verified,
        "recovery_required": bool(recovery_required),
        "journal_errors": list(store.journal_errors),
    }


def _manual_recovery_text(experiment_id: str, backup_dir: str) -> str:
    return (
        f"Manual recovery may be required. Original state snapshot is preserved at {backup_dir}. "
        "Inspect original_state.json and the captured files there; do not delete the snapshot. "
        f"After fixing the blocking issue, retry `rtl8126-doctor repair rollback --experiment {experiment_id}`."
    )


def _non_qdisc_target_matches(candidate: RepairCandidate, state: dict) -> bool:
    if candidate.id == "tcp_congestion_bbr":
        return state.get("value") == "bbr"
    if candidate.id == "link_autonegotiation_on":
        return (
            state.get("status") == STATUS_AVAILABLE
            and state.get("autoneg") == "on"
            and isinstance(state.get("speed_mbps"), int)
            and state.get("duplex") in ("Full", "Half")
        )
    if candidate.id == "driver_r8126_binding":
        # The shared bind helper may leave driver_override pinned to r8126 as
        # the intended post-bind target; the empty override is the exact target
        # when no pin remains. Any other driver/override combination is drift.
        return state.get("driver") == "r8126" and state.get("override") in ("", "r8126")
    return False


def rollback_experiment(journal: dict, ctx: RepairContext, store: StateStore,
                        *, reason: str | None = None, allow_retry: bool = True) -> dict:
    with _transaction_signal_guard(), store.transaction_lock():
        try:
            return _rollback_experiment_impl(journal, ctx, store, reason=reason, allow_retry=allow_retry)
        except (TransactionInterrupted, KeyboardInterrupt) as exc:
            journal["status"] = "ROLLING_BACK"
            journal.setdefault("transaction", {})["phase"] = "ROLLING_BACK"
            journal["rollback"] = {
                "success": False,
                "qdisc_restored": False if journal.get("candidate_id") == "qdisc_mq_fq_pacing" else None,
                "reason": str(exc) if str(exc) else "rollback interrupted",
                "manual_recovery": (
                    f"Rollback was interrupted before completion. Retry `rtl8126-doctor repair rollback "
                    f"--experiment {journal.get('experiment_id')}` or run `rtl8126-doctor repair recover`."
                ),
            }
            journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
            try:
                store.save_journal(journal)
            except RepairError:
                pass
            return journal
        except (RepairError, OSError) as exc:
            journal["status"] = "ROLLBACK_FAILED"
            journal.setdefault("transaction", {})["phase"] = "ROLLBACK_FAILED"
            journal["rollback"] = {
                "success": False,
                "qdisc_restored": False if journal.get("candidate_id") == "qdisc_mq_fq_pacing" else None,
                "reason": f"rollback could not be completed/persisted: {exc}",
                "manual_recovery": _manual_recovery_text(
                    str(journal.get("experiment_id")), str(journal.get("backup_dir", ""))
                ),
            }
            journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
            try:
                store.save_journal(journal)
            except (RepairError, OSError):
                pass
            return journal


def _rollback_experiment_impl(journal: dict, ctx: RepairContext, store: StateStore,
                              *, reason: str | None = None, allow_retry: bool = True) -> dict:
    candidate = get_candidate(journal["candidate_id"])
    backup_dir = Path(journal["backup_dir"])
    original = journal.get("original_state", {})
    applied = journal.get("applied_state")
    event = {"at": _utc_now(), "event": "rollback_requested", "reason": reason}
    journal.setdefault("events", []).append(event)
    boot_status, _current_boot, boot_reason = _qdisc_boot_status(ctx.root, journal)
    if boot_status != "OK":
        _mark_reboot_stale(journal, boot_reason or "stale or unverifiable boot identifier", str(backup_dir))
        store.save_journal(journal)
        return journal
    if journal.get("snapshot_sha256"):
        try:
            _verify_snapshot_integrity(backup_dir, journal)
        except RepairError as exc:
            journal["status"] = "ROLLBACK_FAILED"
            journal.setdefault("transaction", {})["phase"] = "ROLLBACK_FAILED"
            journal["rollback"] = {
                "success": False,
                "qdisc_restored": False,
                "reason": f"recovery snapshot verification failed: {exc}",
                "manual_recovery": _manual_recovery_text(journal["experiment_id"], str(backup_dir)),
            }
            journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
            journal["qdisc_restored"] = False
            store.save_journal(journal)
            return journal
    rollback_ctx = ctx
    if candidate.id == "qdisc_mq_fq_pacing":
        target = journal.get("target", {})
        try:
            rollback_ctx = build_qdisc_recovery_context(
                ctx.root, ctx.redactor, target.get("bdf") or ctx.raw_bdf,
                target.get("interface"),
            )
        except Exception as exc:
            journal["status"] = "ROLLBACK_FAILED"
            journal.setdefault("transaction", {})["phase"] = "ROLLBACK_FAILED"
            journal["rollback"] = {
                "success": False,
                "qdisc_restored": False,
                "reason": f"qdisc recovery context unavailable: {exc}",
                "manual_recovery": _manual_recovery_text(journal["experiment_id"], str(backup_dir)),
            }
            journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
            journal["qdisc_restored"] = False
            store.save_journal(journal)
            return journal
    try:
        current = capture_state(candidate, rollback_ctx)
    except Exception as exc:
        journal["status"] = "ROLLBACK_FAILED"
        journal.setdefault("transaction", {})["phase"] = "ROLLBACK_FAILED"
        journal["rollback"] = {
            "success": False,
            "qdisc_restored": False if candidate.id == "qdisc_mq_fq_pacing" else None,
            "reason": f"cannot read current state for rollback: {exc}",
            "manual_recovery": _manual_recovery_text(journal["experiment_id"], str(backup_dir)),
        }
        journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
        store.save_journal(journal)
        return journal
    if state_matches(candidate, current, original):
        journal["status"] = "ROLLED_BACK"
        journal["transaction"] = journal.get("transaction") if isinstance(journal.get("transaction"), dict) else {}
        journal["transaction"]["phase"] = "ROLLED_BACK"
        journal["transaction"]["active_step"] = None
        journal["rollback"] = {
            "success": True,
            "qdisc_restored": True if candidate.id == "qdisc_mq_fq_pacing" else None,
            "reason": reason or "already in original state",
            "idempotent": True,
            "manual_recovery": None,
        }
        if candidate.id == "qdisc_mq_fq_pacing":
            environment = _rollback_environment_attention(rollback_ctx, original, journal)
            journal["qdisc_restored"] = True
            journal["environment_attention"] = environment.get("environment_attention", [])
            journal["environment_verification"] = environment
            journal["rollback"]["environment_attention"] = journal["environment_attention"]
            journal["rollback"]["environment_verification"] = environment
        journal["manual_recovery"] = None
        _set_driver_interface_attention(candidate, rollback_ctx, journal)
        store.save_journal(journal)
        return journal
    if candidate.id == "qdisc_mq_fq_pacing":
        classification = _qdisc_classify_state(current, original)
        if classification == "UNRELATED":
            journal["status"] = "ROLLBACK_BLOCKED_DRIFT"
            journal["transaction"] = journal.get("transaction") if isinstance(journal.get("transaction"), dict) else {}
            journal["transaction"]["phase"] = "ROLLBACK_BLOCKED_DRIFT"
            journal["rollback"] = {
                "success": False,
                "qdisc_restored": False,
                "reason": (
                    "current qdisc configuration differs from the recorded original, intended target, "
                    "and known root-only intermediate state; refusing to overwrite an unrelated change"
                ),
                "manual_recovery": _manual_recovery_text(journal["experiment_id"], str(backup_dir)),
            }
            journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
            journal["qdisc_restored"] = False
            store.save_journal(journal)
            return journal
        journal["status"] = "ROLLING_BACK"
        transaction = journal.setdefault("transaction", {})
        transaction["phase"] = "ROLLING_BACK"
        transaction["active_step"] = None
        transaction["rollback_intent"] = {
            "started_at": _utc_now(),
            "reason": reason,
            "original_expectation": _qdisc_expectation_original(original),
            "accepted_intermediate_states": ["ORIGINAL", "TARGET", "ROOT_ONLY_MQ1"],
            "observed_classification": classification,
        }
        journal["events"].append({"at": _utc_now(), "event": "rollback_started", "classification": classification})
        store.save_journal(journal)
        try:
            _rollback_state(candidate, rollback_ctx, original, journal=journal, store=store)
        except (TransactionInterrupted, KeyboardInterrupt) as exc:
            journal["status"] = "ROLLING_BACK"
            transaction["phase"] = "ROLLING_BACK"
            journal["rollback"] = {
                "success": False,
                "qdisc_restored": False,
                "reason": str(exc),
                "manual_recovery": (
                    f"Rollback interrupted with recoverable state. Run `rtl8126-doctor repair recover` "
                    f"or retry `rtl8126-doctor repair rollback --experiment {journal['experiment_id']}`."
                ),
            }
            journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
            journal["qdisc_restored"] = False
            store.save_journal(journal)
            return journal
        except DriftError as exc:
            journal["status"] = "ROLLBACK_BLOCKED_DRIFT"
            transaction["phase"] = "ROLLBACK_BLOCKED_DRIFT"
            journal["rollback"] = {
                "success": False,
                "qdisc_restored": False,
                "reason": str(exc),
                "manual_recovery": _manual_recovery_text(journal["experiment_id"], str(backup_dir)),
            }
            journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
            journal["qdisc_restored"] = False
            store.save_journal(journal)
            return journal
        except Exception as exc:
            journal["status"] = "ROLLBACK_FAILED"
            transaction["phase"] = "ROLLBACK_FAILED"
            try:
                journal["rollback_failed_state"] = capture_state(candidate, rollback_ctx)
            except Exception:
                journal["rollback_failed_state"] = None
            journal["rollback"] = {
                "success": False,
                "qdisc_restored": False,
                "reason": str(exc),
                "manual_recovery": _manual_recovery_text(journal["experiment_id"], str(backup_dir)),
            }
            journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
            journal["qdisc_restored"] = False
            store.save_journal(journal)
            return journal
        transaction["active_step"] = None
        transaction["phase"] = "ROLLED_BACK"
        journal.pop("rollback_failed_state", None)
        environment = _rollback_environment_attention(rollback_ctx, original, journal)
        journal["qdisc_restored"] = True
        journal["environment_attention"] = environment.get("environment_attention", [])
        journal["environment_verification"] = environment
        journal["status"] = "ROLLED_BACK"
        journal["rollback"] = {
            "success": True,
            "qdisc_restored": True,
            "environment_attention": journal["environment_attention"],
            "environment_verification": environment,
            "reason": reason or "rollback completed",
            "idempotent": False,
            "manual_recovery": None,
        }
        journal["manual_recovery"] = None
        _set_driver_interface_attention(candidate, rollback_ctx, journal)
        journal["updated_at"] = _utc_now()
        store.save_journal(journal)
        return journal
    allowed_references = []
    if applied is not None:
        allowed_references.append(applied)
    failed_state = journal.get("rollback_failed_state")
    if isinstance(failed_state, dict):
        allowed_references.append(failed_state)
    if allowed_references:
        allowed_match = any(
            state_matches(candidate, current, reference) for reference in allowed_references
        )
    else:
        # No applied/partial snapshot exists (for example a crash during apply):
        # only an exact recognized target state may be rolled back. Anything
        # else is treated as unrelated drift and must not be overwritten.
        allowed_match = _non_qdisc_target_matches(candidate, current)
    if not allowed_match:
        journal["status"] = "ROLLBACK_BLOCKED_DRIFT"
        journal.setdefault("transaction", {})["phase"] = "ROLLBACK_BLOCKED_DRIFT"
        journal["rollback"] = {
            "success": False,
            "reason": "configuration changed after experiment; refusing to overwrite later user/drift changes",
            "manual_recovery": _manual_recovery_text(journal["experiment_id"], str(backup_dir)),
        }
        journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
        store.save_journal(journal)
        return journal
    journal["status"] = "ROLLING_BACK"
    journal["transaction"] = journal.get("transaction") if isinstance(journal.get("transaction"), dict) else {}
    journal["transaction"]["phase"] = "ROLLING_BACK"
    journal["events"].append({"at": _utc_now(), "event": "rollback_started", "classification": "NON_QDISC"})
    store.save_journal(journal)
    try:
        _rollback_state(candidate, rollback_ctx, original, journal=journal, store=store)
    except (TransactionInterrupted, KeyboardInterrupt) as exc:
        journal["status"] = "ROLLING_BACK"
        journal["transaction"]["phase"] = "ROLLING_BACK"
        journal["rollback"] = {
            "success": False,
            "reason": str(exc) if str(exc) else "rollback interrupted",
            "manual_recovery": (
                f"Rollback interrupted; run `rtl8126-doctor repair recover` or retry "
                f"`rtl8126-doctor repair rollback --experiment {journal['experiment_id']}`."
            ),
        }
        journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
        store.save_journal(journal)
        return journal
    except Exception as exc:
        journal["status"] = "ROLLBACK_FAILED"
        journal["transaction"]["phase"] = "ROLLBACK_FAILED"
        try:
            journal["rollback_failed_state"] = capture_state(candidate, rollback_ctx)
        except Exception:
            journal["rollback_failed_state"] = None
        journal["rollback"] = {
            "success": False,
            "reason": str(exc),
            "manual_recovery": _manual_recovery_text(journal["experiment_id"], str(backup_dir)),
        }
        journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
        store.save_journal(journal)
        return journal
    journal.pop("rollback_failed_state", None)
    journal["status"] = "ROLLED_BACK"
    journal["transaction"]["phase"] = "ROLLED_BACK"
    journal["rollback"] = {
        "success": True,
        "reason": reason or "rollback completed",
        "idempotent": False,
        "manual_recovery": None,
    }
    journal["manual_recovery"] = None
    _set_driver_interface_attention(candidate, rollback_ctx, journal)
    journal["updated_at"] = _utc_now()
    store.save_journal(journal)
    return journal


def _save_best_known(store: StateStore, journal: dict, baseline: dict, candidate_report: dict,
                     evaluation: dict, ctx: RepairContext):
    applied = journal.get("applied_state", {})
    config = {}
    if journal["candidate_id"] == "tcp_congestion_bbr":
        config["tcp_congestion_control"] = applied.get("value")
    elif journal["candidate_id"] == "qdisc_mq_fq_pacing":
        config["qdisc"] = {
            "root_kind": applied.get("root_kind"),
            "root_handle": applied.get("root_handle"),
            "leaf_kind": applied.get("leaf_kind"),
            "leaf_handle": applied.get("leaf_handle"),
            "leaf_parent": applied.get("leaf_parent"),
            "leaf_parameters": applied.get("leaf_parameters"),
        }
    elif journal["candidate_id"] == "link_autonegotiation_on":
        config["link"] = {
            "autoneg": applied.get("autoneg"),
            "speed_mbps": applied.get("speed_mbps"),
            "duplex": applied.get("duplex"),
        }
    elif journal["candidate_id"] == "driver_r8126_binding":
        config["driver"] = applied.get("driver")
    record = {
        "record_type": "rtl8126-doctor-best-known",
        "schema_version": REPAIR_SCHEMA_VERSION,
        "saved_at": _utc_now(),
        "experiment_id": journal["experiment_id"],
        "candidate_id": journal["candidate_id"],
        "hardware_fingerprint": ctx.target["hardware_key"],
        "interface_fingerprint": ctx.target["interface_fingerprint"],
        "kernel_release": ctx.target["kernel_release"],
        "driver_fingerprint": ctx.target["driver"],
        "target": {
            "interface": ctx.raw_iface,
            "bdf": ctx.raw_bdf,
            "vendor_id": ctx.target["target"].get("vendor_id"),
            "device_id": ctx.target["target"].get("device_id"),
            "subsystem_id": ctx.target["target"].get("subsystem_id"),
            "revision": ctx.target["target"].get("revision"),
        },
        "network_environment": {
            "endpoint_fingerprint": baseline.get("compatibility", {}).get("endpoint_fingerprint"),
            "mode": baseline.get("mode"),
            "direction": baseline.get("compatibility", {}).get("direction"),
            "streams": baseline.get("compatibility", {}).get("streams"),
            "duration_seconds": baseline.get("compatibility", {}).get("duration_seconds"),
        },
        "driver_binding": {"current_driver": ctx.target["driver"]},
        "link_configuration": {
            "speed_mbps": applied.get("speed_mbps", candidate_report.get("compatibility", {}).get("link_speed_mbps")),
            "autoneg": applied.get("autoneg", candidate_report.get("compatibility", {}).get("link_autoneg")),
            "duplex": applied.get("duplex", candidate_report.get("compatibility", {}).get("link_duplex")),
        },
        "offload_configuration_fingerprint": candidate_report.get("compatibility", {}).get("offloads_fingerprint"),
        "queues_and_qdisc": candidate_report.get("compatibility", {}).get("qdisc_classification"),
        "tcp_settings": {"congestion_control": applied.get("value", candidate_report.get("compatibility", {}).get("tcp_congestion_control"))},
        "runtime_config": config,
        "benchmark_evidence": {
            "baseline_aggregate": {
                "throughput": baseline.get("aggregate", {}).get("throughput"),
                "download": baseline.get("aggregate", {}).get("download"),
                "upload": baseline.get("aggregate", {}).get("upload"),
            },
            "candidate_aggregate": {
                "throughput": candidate_report.get("aggregate", {}).get("throughput"),
                "download": candidate_report.get("aggregate", {}).get("download"),
                "upload": candidate_report.get("aggregate", {}).get("upload"),
            },
            "comparison_verdict": evaluation.get("classification"),
            "evaluation_reasons": evaluation.get("reasons"),
        },
        "stability_observations": {
            "stability_regressions": evaluation.get("stability_regressions", []),
            "max_relative_range_percent": evaluation.get("max_relative_range_percent"),
        },
        "known_limitations": [
            "Best-known is specific to this hardware/environment and is not universally optimal.",
            "It was validated by a controlled experiment on one endpoint and benchmark configuration; changed network conditions require re-validation.",
            "The repair workflow does not persist runtime changes automatically; persistence requires explicit separate approval.",
        ],
    }
    store.save_best_known(record)
    return record


def candidate_rollback_ready(candidate: RepairCandidate, ctx: RepairContext) -> list[str]:
    reasons = []
    if candidate.id == "tcp_congestion_bbr":
        path = ctx.root.path("proc", "sys", "net", "ipv4", "tcp_congestion_control")
        if not path.is_file():
            reasons.append("runtime tcp_congestion_control path missing; rollback prerequisite unavailable")
        elif not os.access(path, os.W_OK):
            reasons.append("runtime tcp_congestion_control is not writable; apply/rollback prerequisite unavailable")
    elif candidate.id == "qdisc_mq_fq_pacing":
        if ctx.root.root == Path("/") and os.geteuid() != 0:
            reasons.append("qdisc apply/rollback requires root permissions")
        if shutil.which("tc") is None:
            reasons.append("tc command unavailable; qdisc apply/rollback prerequisite unavailable")
        else:
            state = ctx.bridge.qdisc_state(ctx.raw_iface)
            if _qdisc_desired_supported(state):
                reasons.append("qdisc is already at the exact desired mq 1: / fq 8001: parent 1:1 pacing state; no qdisc experiment is needed (ALREADY_AT_TARGET)")
            elif not _qdisc_original_supported(state):
                reasons.append("exact recoverable qdisc state cannot be captured; rollback prerequisite unavailable")
            else:
                reasons.extend(_qdisc_preflight_reasons(ctx))
    elif candidate.id == "link_autonegotiation_on":
        if shutil.which("ethtool") is None:
            reasons.append("ethtool command unavailable; link apply/rollback prerequisite unavailable")
        else:
            link = _read_ethtool_link(ctx.root, ctx.raw_iface)
            if link.get("status") != STATUS_AVAILABLE:
                reasons.append("link state cannot be read for exact rollback snapshot")
            elif link.get("autoneg") != "off" or not isinstance(link.get("speed_mbps"), int) or link.get("duplex") not in ("Full", "Half"):
                reasons.append("original forced speed/duplex/autoneg cannot be captured for rollback")
    elif candidate.id == "driver_r8126_binding":
        _adapter, identity_error = _validated_driver_pci_adapter(ctx.root, ctx.bridge, ctx.raw_bdf)
        if identity_error:
            reasons.append(identity_error)
        common, helper = _driver_helper_paths()
        if common is None or helper is None:
            reasons.append("existing common.sh/rtl8126-bind helper unavailable for driver recovery")
        if shutil.which("bash") is None:
            reasons.append("bash unavailable for existing driver helper recovery")
        driver_state = _driver_state(ctx)
        if driver_state.get("driver") != "r8169":
            reasons.append("current driver is not r8169; driver rollback prerequisite unavailable")
        if driver_state.get("override", "") not in ("",):
            reasons.append("driver_override is non-empty; exact driver_override rollback not available through existing helper")
    return reasons


def _session_gate(ctx: RepairContext, baseline: dict, baseline_check: dict,
                  candidate: RepairCandidate | None, remote: bool,
                  recovery_path: bool, store: StateStore,
                  *, baseline_required: bool = True) -> list[str]:
    reasons = []
    if ctx.diagnostic_report.get("detection", {}).get("status") != STATUS_AVAILABLE:
        reasons.append("the diagnostic report is not available")
    if not ctx.diagnostic_report.get("adapters"):
        reasons.append("the diagnostic report found no RTL8126 adapter")
    if baseline_required and not baseline_check.get("valid"):
        reasons.extend(baseline_check.get("errors", ["baseline invalid"]))
    if baseline:
        reasons.extend(_baseline_current_drift(ctx, baseline))
    if candidate is not None:
        if candidate.risk == Risk.CRITICAL or candidate.critical_refused:
            reasons.append("CRITICAL operation is never permitted")
        if remote and not recovery_path and (
            candidate.risk == Risk.HIGH or candidate.may_interrupt_connectivity
        ):
            reasons.append(
                "remote session without an independent network recovery path cannot run "
                "a high-risk or connectivity-interrupting repair"
            )
        reasons.extend(candidate_rollback_ready(candidate, ctx))
    if reasons:
        return reasons
    if candidate is not None:
        # Verify state store and backup directory availability only after all
        # read-only gates pass, so refusals do not create state directories.
        try:
            store.ensure()
            test_dir = store.backup_dir
            if not os.access(test_dir, os.W_OK):
                reasons.append("backup/state directory is not writable for rollback snapshots")
        except OSError as exc:
            reasons.append(f"cannot prepare state/backup directory: {exc}")
    return reasons


def _new_experiment_id() -> str:
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"exp-{stamp}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def run_experiment(candidate_id: str, baseline: dict | None, ctx: RepairContext, store: StateStore,
                   *, approve_high: set[str] | None = None, save_best: bool = False,
                   benchmark_server: str | None = None,
                   benchmark_server_id: str | None = None,
                   session_note: str | None = None,
                   retry_failed: bool = False) -> dict:
    with _transaction_signal_guard(), store.transaction_lock():
        return _run_experiment_impl(
            candidate_id, baseline, ctx, store,
            approve_high=approve_high, save_best=save_best,
            benchmark_server=benchmark_server,
            benchmark_server_id=benchmark_server_id,
            session_note=session_note, retry_failed=retry_failed,
        )


def _run_experiment_impl(candidate_id: str, baseline: dict | None, ctx: RepairContext, store: StateStore,
                         *, approve_high: set[str] | None = None, save_best: bool = False,
                         benchmark_server: str | None = None,
                         benchmark_server_id: str | None = None,
                         session_note: str | None = None,
                         retry_failed: bool = False) -> dict:
    _require_root_live(ctx.root)
    try:
        candidate = get_candidate(candidate_id)
    except KeyError as exc:
        raise RepairRefused(str(exc)) from exc
    if candidate.risk == Risk.CRITICAL or candidate.critical_refused:
        raise CriticalRefused(candidate.id)
    if not retry_failed:
        for prior in store.load_journals():
            if (
                prior.get("candidate_id") == candidate.id
                and prior.get("status") in ("ROLLED_BACK", "FAILED", "ROLLBACK_FAILED", "ROLLBACK_BLOCKED_DRIFT")
                and prior.get("target", {}).get("interface_fingerprint") == ctx.target["interface_fingerprint"]
                and prior.get("target", {}).get("hardware_key") == ctx.target["hardware_key"]
            ):
                raise RepairRefused(
                    f"repair {candidate.id} previously failed or was inconclusive for this "
                    "hardware/interface; pass --retry-failed to try it again"
                )
    approve_high = approve_high or set()
    if candidate.risk == Risk.HIGH and candidate.id not in approve_high:
        raise ApprovalRequired(candidate.id)
    baseline_supplied = baseline is not None
    qdisc_configuration_candidate = candidate.id == "qdisc_mq_fq_pacing"
    benchmark_required = not qdisc_configuration_candidate
    if benchmark_required and not baseline_supplied:
        raise RepairRefused(
            f"repair {candidate.id} needs a benchmark baseline (--baseline REPORT.json); "
            "only the qdisc pacing repair can run without one"
        )
    if save_best and not baseline_supplied:
        raise RepairRefused(
            "--save-best requires a valid benchmark baseline; configuration-only repairs cannot claim a best-known performance result"
        )
    if save_best and candidate.id not in BEST_KNOWN_SUPPORTED:
        raise RepairRefused(
            f"--save-best is not supported for candidate {candidate.id}; supported: {', '.join(BEST_KNOWN_SUPPORTED)}"
        )
    baseline_data = baseline if isinstance(baseline, dict) else {}
    baseline_check = _validate_baseline_report(baseline_data, ctx.target) if baseline_supplied else {
        "valid": False, "errors": ["no baseline benchmark report supplied (optional for qdisc configuration repair)"],
    }
    remote = detect_remote_session()
    recovery_path, recovery_ifaces = independent_recovery_path(ctx)
    gate_reasons = _session_gate(
        ctx, baseline_data, baseline_check, candidate, remote, recovery_path, store,
        baseline_required=baseline_supplied,
    )
    if gate_reasons:
        raise RepairRefused("repair safety gate refused: " + "; ".join(gate_reasons), reasons=gate_reasons)
    eligible, eligibility_reasons, evidence_count = _candidate_evidence(candidate, ctx, baseline if baseline_supplied else None)
    if not eligible:
        raise RepairRefused("candidate not eligible: " + "; ".join(eligibility_reasons), reasons=eligibility_reasons)
    bench_config = None
    if baseline_supplied:
        bench_config = _baseline_config_from_report(baseline_data, benchmark_server, benchmark_server_id)
        if baseline_data.get("tool_info", {}).get("status") != STATUS_AVAILABLE:
            raise RepairRefused("baseline benchmark tool is not available")
    store.ensure()

    experiment_id = _new_experiment_id()
    backup_dir = store.backup_exp_dir(experiment_id)
    try:
        _mkdir_durable(backup_dir, mode=0o700)
    except OSError as exc:
        raise RepairError(f"cannot create durable backup directory before apply: {exc}") from exc
    original_state = capture_state(candidate, ctx, backup_dir)
    if candidate.id == "qdisc_mq_fq_pacing" and not _qdisc_original_supported(original_state):
        raise RepairRefused(
            "qdisc starting state is not the exact supported recoverable mq 1: / fq_codel 8001: parent 1:1 state"
        )
    declared_change = _declared_change_for(candidate, original_state, baseline if baseline_supplied else None)
    now = _utc_now()
    boot_id = _current_boot_id(ctx.root)
    transaction = {
        "phase": "PLANNED",
        "boot_id": boot_id,
        "active_step": None,
        "completed_operations": [],
        "original_expectation": _qdisc_expectation_original(original_state) if candidate.id == "qdisc_mq_fq_pacing" else None,
        "target_expectation": _qdisc_expectation_target() if candidate.id == "qdisc_mq_fq_pacing" else None,
    }
    journal = {
        "schema_version": REPAIR_SCHEMA_VERSION,
        "record_type": REPAIR_RECORD_TYPE,
        "experiment_id": experiment_id,
        "created_at": now,
        "updated_at": now,
        "candidate_id": candidate.id,
        "candidate_description": candidate.description,
        "risk": candidate.risk.value,
        "status": "PLANNED",
        "reason": session_note,
        "target": {
            "interface": ctx.raw_iface,
            "bdf": ctx.raw_bdf,
            "vendor_id": ctx.target["target"].get("vendor_id"),
            "device_id": ctx.target["target"].get("device_id"),
            "subsystem_id": ctx.target["target"].get("subsystem_id"),
            "revision": ctx.target["target"].get("revision"),
            "driver": ctx.target["driver"],
            "kernel_release": ctx.target["kernel_release"],
            "interface_fingerprint": ctx.target["interface_fingerprint"],
            "hardware_key": ctx.target["hardware_key"],
        },
        "declared_change": declared_change,
        "eligible_evidence_count": evidence_count,
        "approval": {
            "high_risk_approved": candidate.risk != Risk.HIGH or candidate.id in approve_high,
            "save_best_requested": bool(save_best),
        },
        "baseline_provided": baseline_supplied,
        "benchmark_mode": "CONTROLLED_COMPARISON" if baseline_supplied else "CONFIGURATION_ONLY",
        "baseline_validation": baseline_check,
        "remote_session": remote,
        "independent_recovery_path": {"available": recovery_path, "interface_ids": recovery_ifaces},
        "original_state": original_state,
        "snapshot_sha256": _snapshot_digest(original_state),
        "boot_id": boot_id,
        "transaction": transaction,
        "backup_dir": str(backup_dir),
        "events": [{"at": now, "event": "planned", "candidate_id": candidate.id}],
        "manual_recovery": None,
        "verification": None,
        "persistence": {"status": "NOT_PERSISTED", "automatic": False},
    }
    try:
        _atomic_write_json(backup_dir / "original_state.json", original_state)
        if baseline_supplied:
            _atomic_write_json(backup_dir / "baseline.json", baseline_data)
        store.save_journal(journal)
    except (OSError, RepairError) as exc:
        journal["error"] = f"cannot durably write initial snapshot/journal before apply: {exc}"
        journal["status"] = "FAILED"
        journal["transaction"]["phase"] = "FAILED"
        journal["events"].append({"at": _utc_now(), "event": "initial_durability_failure", "reason": str(exc)})
        try:
            store.save_journal(journal)
        except RepairError:
            pass
        return journal
    if os.environ.get("RTL8126_DOCTOR_TEST_CORRUPT_ORIGINAL_SNAPSHOT_BEFORE_VERIFY") in ("1", experiment_id):
        _atomic_write_text(backup_dir / "original_state.json", "{\"corrupted\": true}\n")
    try:
        _verify_snapshot_integrity(backup_dir, journal)
    except RepairError as exc:
        journal["error"] = f"snapshot verification failed before apply: {exc}"
        journal["status"] = "FAILED"
        journal["transaction"]["phase"] = "FAILED"
        journal["events"].append({"at": _utc_now(), "event": "snapshot_verification_failed", "reason": str(exc)})
        store.save_journal(journal)
        return journal

    def mark(status: str, event: str, **extra):
        _raise_if_interrupted()
        journal["status"] = status
        journal.setdefault("transaction", {})["phase"] = status
        journal["events"].append({"at": _utc_now(), "event": event, **extra})
        store.save_journal(journal)

    journal["applied_state"] = None
    try:
        mark("APPLYING", "applying")
        applied_state = apply_candidate(candidate, ctx, original_state, journal=journal, store=store)
        _raise_if_interrupted()
        journal["applied_state"] = applied_state
        try:
            _atomic_write_json(backup_dir / "applied_state.json", applied_state)
        except OSError as exc:
            raise RepairError(f"cannot durably write applied state snapshot: {exc}") from exc
        mark("APPLIED", "applied")
        if (
            candidate.id == "qdisc_mq_fq_pacing"
            and os.environ.get("RTL8126_DOCTOR_TEST_CRASH_AFTER_APPLY") in ("1", experiment_id)
        ):
            os._exit(99)
        if not validate_applied_state(candidate, applied_state, original_state, ctx=ctx):
            raise ApplyError("post-apply validation failed")
        if candidate.id == "qdisc_mq_fq_pacing":
            mark("VALIDATING", "validating")
            if os.environ.get("RTL8126_DOCTOR_TEST_CRASH_DURING_VALIDATION", "") in ("1", experiment_id):
                os._exit(99)
            verification = {
                "qdisc_target_valid": False,
                "interface_operational": False,
                "driver_binding_unchanged": False,
                "link_state_unchanged": False,
                "route_network_manager_unchanged": False,
                "kernel_log_checked": False,
                "snapshot_valid": False,
            }
            validation_issues: list[str] = []
            try:
                post_ctx = build_repair_context(ctx.root, ctx.redactor, ctx.raw_iface)
                current_state = capture_state(candidate, post_ctx)
                validation_issues, verification = _qdisc_validation_failures(original_state, current_state)
            except Exception as exc:
                validation_issues = [f"required post-apply safety evidence unavailable: {exc}"]
            try:
                _verify_snapshot_integrity(backup_dir, journal)
                verification["snapshot_valid"] = True
            except RepairError as exc:
                validation_issues.append(f"recovery snapshot invalid after apply: {exc}")
                verification["snapshot_valid"] = False
            journal["verification"] = verification
            _raise_if_interrupted()
            if validation_issues:
                journal["evaluation"] = {
                    "verdict": "ROLLBACK",
                    "classification": "POST_APPLY_VALIDATION_FAILED",
                    "reasons": validation_issues,
                    "stability_regressions": [],
                    "stability_evidence": {
                        "benchmark": "NOT_RUN_POST_APPLY_VALIDATION_FAILED",
                        "configuration_safety": verification,
                    },
                    "max_relative_range_percent": None,
                    "rollback_required": True,
                    "rule": "Qdisc repair is kept only when the exact target hierarchy and all required post-apply safety evidence validate; otherwise the exact original configuration is restored.",
                }
                store.save_journal(journal)
                return rollback_experiment(
                    journal, ctx, store,
                    reason="post-apply validation failed",
                )
            if not baseline_supplied:
                journal["evaluation"] = {
                    "verdict": "VALIDATED",
                    "classification": "VALIDATED_CONFIGURATION",
                    "reasons": [
                        "qdisc target hierarchy and post-change safety checks validated",
                        "no benchmark baseline was supplied, so no measurable throughput improvement is claimed",
                    ],
                    "stability_regressions": [],
                    "stability_evidence": {
                        "benchmark": "OPTIONAL_NOT_PROVIDED",
                        "configuration_safety": verification,
                    },
                    "max_relative_range_percent": None,
                    "rule": "Configuration-only repair validates the exact target hierarchy and required device/interface/link/route/kernel-log safety evidence; it does not claim a measured performance gain.",
                }
                _raise_if_interrupted()
                journal["status"] = "VALIDATED"
                journal.setdefault("transaction", {})["phase"] = "VALIDATED"
                journal["events"].append(
                    {"at": _utc_now(), "event": "validated", "classification": "VALIDATED_CONFIGURATION"}
                )
                store.save_journal(journal)
                return journal
        mark("BENCHMARKING", "benchmarking")
        if os.environ.get("RTL8126_DOCTOR_TEST_CRASH_AFTER_APPLY") in ("1", experiment_id):
            os._exit(99)
        candidate_report = run_benchmark(bench_config, notice_stream=None, history_records=None)
        _raise_if_interrupted()
        _atomic_write_json(backup_dir / "candidate.json", candidate_report)
        comparison = compare_controlled_experiment(baseline_data, candidate_report, declared_change)
        evaluation = evaluate_experiment(baseline_data, candidate_report, declared_change, comparison)
        journal["comparison"] = {
            "compatible": comparison.get("compatible"),
            "overall_verdict": comparison.get("overall_verdict"),
            "beneficial": comparison.get("beneficial"),
            "declared_change": declared_change,
            "incompatibilities": comparison.get("incompatibilities"),
            "metrics": comparison.get("metrics"),
            "rule": comparison.get("rule"),
        }
        journal["evaluation"] = {
            "verdict": evaluation["verdict"],
            "classification": evaluation["classification"],
            "reasons": evaluation["reasons"],
            "stability_regressions": evaluation["stability_regressions"],
            "stability_evidence": evaluation.get("stability_evidence"),
            "max_relative_range_percent": evaluation["max_relative_range_percent"],
            "rule": evaluation["rule"],
        }
        journal["candidate_aggregate_summary"] = {
            "status": candidate_report.get("status"),
            "throughput": candidate_report.get("aggregate", {}).get("throughput"),
            "download": candidate_report.get("aggregate", {}).get("download"),
            "upload": candidate_report.get("aggregate", {}).get("upload"),
            "runs_complete": candidate_report.get("aggregate", {}).get("runs_complete"),
            "runs_incomplete": candidate_report.get("aggregate", {}).get("runs_incomplete"),
            "runs_failed": candidate_report.get("aggregate", {}).get("runs_failed"),
        }
        mark("EVALUATING", "evaluated", classification=evaluation["classification"])
        if evaluation["verdict"] == "KEEP":
            _raise_if_interrupted()
            journal["status"] = "KEPT"
            journal.setdefault("transaction", {})["phase"] = "KEPT"
            journal["events"].append({"at": _utc_now(), "event": "kept", "classification": evaluation["classification"]})
            if save_best:
                best = _save_best_known(store, journal, baseline_data, candidate_report, evaluation, ctx)
                journal["best_known_saved"] = True
                journal["best_known_id"] = best.get("experiment_id")
            store.save_journal(journal)
            return journal
        journal["evaluation"]["rollback_required"] = True
        store.save_journal(journal)
        return rollback_experiment(
            journal, ctx, store,
            reason=f"experiment {evaluation['classification'].lower()}",
        )
    except (TransactionInterrupted, KeyboardInterrupt) as exc:
        signum = getattr(exc, "signum", None) or (signal.SIGINT if isinstance(exc, KeyboardInterrupt) else None)
        journal["error"] = str(exc) if str(exc) else f"interrupted by signal {signum}"
        journal["events"].append(
            {"at": _utc_now(), "event": "interrupted", "signal": signum}
        )
        if journal.get("evaluation") is None:
            journal["evaluation"] = {
                "verdict": "ROLLBACK",
                "classification": "INTERRUPTED",
                "reasons": [journal["error"]],
                "stability_regressions": [],
                "stability_evidence": {"benchmark": "NOT_COMPLETED_INTERRUPTED"},
                "max_relative_range_percent": None,
                "rollback_required": True,
            }
        try:
            return rollback_experiment(journal, ctx, store, reason=f"interrupted by signal {signum}")
        except Exception as rb_exc:
            journal["error"] = journal["error"] + f"; rollback initiation failed: {rb_exc}"
            journal["status"] = "ROLLBACK_FAILED"
            journal.setdefault("transaction", {})["phase"] = "ROLLBACK_FAILED"
            journal["rollback"] = {
                "success": False,
                "qdisc_restored": False if candidate.id == "qdisc_mq_fq_pacing" else None,
                "reason": str(rb_exc),
                "manual_recovery": _manual_recovery_text(experiment_id, str(backup_dir)),
            }
            journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
            try:
                store.save_journal(journal)
            except RepairError:
                pass
            return journal
    except (ApplyError, DriftError, BenchmarkError, RepairError, OSError) as exc:
        journal["error"] = str(exc)
        if journal.get("evaluation") is None and journal.get("applied_state") is None:
            journal["evaluation"] = {
                "verdict": "ROLLBACK",
                "classification": "APPLY_FAILED",
                "reasons": [str(exc)],
                "stability_regressions": [],
                "stability_evidence": {"benchmark": "NOT_RUN_APPLY_FAILED"},
                "max_relative_range_percent": None,
                "rollback_required": True,
            }
        if candidate.id == "qdisc_mq_fq_pacing":
            try:
                return rollback_experiment(journal, ctx, store, reason=f"experiment error: {exc}")
            except Exception as rb_exc:
                journal["error"] = journal["error"] + f"; rollback initiation failed: {rb_exc}"
                try:
                    journal["status"] = "ROLLBACK_FAILED"
                    journal.setdefault("transaction", {})["phase"] = "ROLLBACK_FAILED"
                    journal["rollback"] = {
                        "success": False,
                        "qdisc_restored": False,
                        "reason": str(rb_exc),
                        "manual_recovery": _manual_recovery_text(experiment_id, str(backup_dir)),
                    }
                    journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
                    store.save_journal(journal)
                except Exception:
                    pass
                return journal
        return rollback_experiment(journal, ctx, store, reason=f"experiment error: {exc}")
    except Exception as exc:
        journal["error"] = f"unexpected error: {exc}"
        if candidate.id == "qdisc_mq_fq_pacing" or journal.get("applied_state") is not None:
            try:
                return rollback_experiment(journal, ctx, store, reason="unexpected experiment error")
            except Exception as rb_exc:
                journal["error"] = journal["error"] + f"; rollback initiation failed: {rb_exc}"
                journal["status"] = "ROLLBACK_FAILED"
                journal.setdefault("transaction", {})["phase"] = "ROLLBACK_FAILED"
                try:
                    store.save_journal(journal)
                except RepairError:
                    pass
                return journal
        journal["status"] = "FAILED"
        journal["transaction"]["phase"] = "FAILED"
        store.save_journal(journal)
        return journal


RECOVERY_ACTIVE_STATUSES = {
    "APPLYING", "APPLIED", "VALIDATING", "ROLLING_BACK", "BENCHMARKING", "EVALUATING",
}


def pending_recovery_summary(store: StateStore) -> list[dict]:
    """Read-only list of journal entries or invalid journal files needing attention."""
    journals = store.load_journals()
    pending = []
    for journal in journals:
        status = journal.get("status")
        reason = None
        if status in RECOVERY_ACTIVE_STATUSES:
            boot_status, _current_boot, boot_reason = _qdisc_boot_status(store.root, journal)
            if boot_status != "OK":
                status = "REBOOT_STALE"
                action = "manual_required"
                reason = boot_reason
            else:
                action = "recover"
        elif status == "PLANNED":
            action = "mark_aborted"
        elif status in ("ROLLBACK_FAILED", "ROLLBACK_BLOCKED_DRIFT", "REBOOT_STALE"):
            action = "manual_required"
        else:
            continue
        entry = {
            "experiment_id": journal.get("experiment_id"),
            "candidate_id": journal.get("candidate_id"),
            "status": status,
            "action": action,
            "boot_id": journal.get("boot_id"),
            "target": journal.get("target"),
            "backup_dir": journal.get("backup_dir"),
        }
        if reason:
            entry["reason"] = reason
        pending.append(entry)
    for issue in store.journal_errors:
        pending.append(
            {
                "file": issue.get("file"),
                "status": "INVALID_JOURNAL",
                "action": "manual_required",
                "journal_error": True,
                "reason": issue.get("reason"),
            }
        )
    return pending


def recover_incomplete_experiments(root: DoctorRoot, store: StateStore,
                                   redactor: Redactor | None = None) -> list[dict]:
    with _transaction_signal_guard(), store.transaction_lock():
        return _recover_incomplete_experiments_impl(root, store, redactor)


def _recover_incomplete_experiments_impl(root: DoctorRoot, store: StateStore,
                                         redactor: Redactor | None = None) -> list[dict]:
    """Recover interrupted experiments or report snapshots retained for manual recovery."""
    redactor = redactor or Redactor(root)
    recovered = []
    journals = store.load_journals()
    for issue in store.journal_errors:
        recovered.append(
            {
                "file": issue.get("file"),
                "status": "INVALID_JOURNAL",
                "action": "manual_required",
                "reason": issue.get("reason"),
            }
        )
    for journal in journals:
        status = journal.get("status")
        if status in ("ROLLBACK_FAILED", "ROLLBACK_BLOCKED_DRIFT", "REBOOT_STALE"):
            recovered.append({"experiment_id": journal["experiment_id"], "status": status, "action": "manual_required"})
            continue
        if status == "PLANNED":
            try:
                journal["status"] = "ABORTED"
                journal.setdefault("transaction", {})["phase"] = "ABORTED"
                journal["transaction"]["active_step"] = None
                journal["events"].append({"at": _utc_now(), "event": "aborted_before_apply"})
                store.save_journal(journal)
            except RepairError as exc:
                recovered.append(
                    {
                        "experiment_id": journal.get("experiment_id"),
                        "status": "PLANNED",
                        "action": "manual_required",
                        "reason": f"cannot persist aborted state: {exc}",
                    }
                )
                continue
            recovered.append({"experiment_id": journal["experiment_id"], "status": "ABORTED", "action": "marked_aborted"})
            continue
        if status not in RECOVERY_ACTIVE_STATUSES:
            continue
        if not os.access(store.state_dir, os.W_OK):
            recovered.append({"experiment_id": journal["experiment_id"], "status": status, "action": "no_write_access"})
            continue
        if journal.get("candidate_id") == "qdisc_mq_fq_pacing":
            boot_status, _current_boot, boot_reason = _qdisc_boot_status(root, journal)
            if boot_status != "OK":
                _mark_reboot_stale(journal, boot_reason or "stale or unverifiable boot identifier", str(journal.get("backup_dir", "")))
                reason = boot_reason
                try:
                    store.save_journal(journal)
                except RepairError as exc:
                    reason = f"{boot_reason}; could not persist REBOOT_STALE journal state: {exc}"
                recovered.append(
                    {
                        "experiment_id": journal["experiment_id"],
                        "status": "REBOOT_STALE",
                        "action": "manual_required",
                        "reason": reason,
                    }
                )
                continue
        target = journal.get("target", {})
        try:
            if journal.get("candidate_id") == "driver_r8126_binding":
                ctx = build_driver_recovery_context(
                    root, redactor, target.get("bdf"), target.get("interface")
                )
            elif journal.get("candidate_id") == "qdisc_mq_fq_pacing":
                ctx = build_qdisc_recovery_context(
                    root, redactor, target.get("bdf"), target.get("interface")
                )
            else:
                ctx = build_repair_context(root, redactor, target.get("interface"))
        except Exception as exc:
            journal["status"] = "ROLLBACK_FAILED"
            journal.setdefault("transaction", {})["phase"] = "ROLLBACK_FAILED"
            journal["rollback"] = {
                "success": False,
                "qdisc_restored": False if journal.get("candidate_id") == "qdisc_mq_fq_pacing" else None,
                "reason": f"recovery context unavailable: {exc}",
                "manual_recovery": _manual_recovery_text(journal["experiment_id"], journal.get("backup_dir", "")),
            }
            journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
            save_reason = f"recovery context unavailable: {exc}"
            try:
                store.save_journal(journal)
            except RepairError as save_exc:
                save_reason += f"; could not persist ROLLBACK_FAILED journal state: {save_exc}"
            recovered.append(
                {
                    "experiment_id": journal["experiment_id"],
                    "status": "ROLLBACK_FAILED",
                    "action": "manual_required",
                    "reason": save_reason,
                }
            )
            continue
        try:
            journal = rollback_experiment(journal, ctx, store, reason="interrupted experiment recovery")
        except Exception as exc:
            recovered.append(
                {
                    "experiment_id": journal.get("experiment_id"),
                    "status": journal.get("status", status),
                    "action": "manual_required",
                    "reason": str(exc),
                }
            )
            continue
        recovered.append(
            {
                "experiment_id": journal["experiment_id"],
                "status": journal["status"],
                "action": "recovered" if journal["status"] == "ROLLED_BACK" else "manual_required",
            }
        )
    return recovered


def _suppression_key(journal: dict) -> tuple | None:
    return (
        journal.get("candidate_id"),
        journal.get("target", {}).get("interface_fingerprint"),
        journal.get("target", {}).get("hardware_key"),
    )


def candidate_plan(ctx: RepairContext, baseline: dict | None, store: StateStore,
                   *, include_critical: bool = True,
                   retry_failed: bool = False) -> dict:
    baseline = baseline or {}
    baseline_supplied = bool(baseline)
    baseline_check = _validate_baseline_report(baseline, ctx.target) if baseline_supplied else {
        "valid": False, "errors": ["no baseline benchmark report supplied"],
    }
    remote = detect_remote_session()
    recovery_path, recovery_ifaces = independent_recovery_path(ctx)
    prior_failed = set()
    for journal in store.load_journals():
        if journal.get("status") in ("ROLLED_BACK", "FAILED", "ROLLBACK_FAILED", "ROLLBACK_BLOCKED_DRIFT") and journal.get("candidate_id"):
            key = _suppression_key(journal)
            if key and key[1] == ctx.target["interface_fingerprint"] and key[2] == ctx.target["hardware_key"]:
                prior_failed.add(journal["candidate_id"])
    entries = []
    excluded_critical = []
    for candidate in list_candidates(include_critical=True):
        if candidate.risk == Risk.CRITICAL or candidate.critical_refused:
            excluded_critical.append(
                {
                    "candidate_id": candidate.id,
                    "risk": candidate.risk.value,
                    "reason": "CRITICAL operations are never executed automatically",
                    "description": candidate.description,
                }
            )
            continue
        eligible, reasons, evidence_count = _candidate_evidence(candidate, ctx, baseline)
        baseline_required = candidate.id != "qdisc_mq_fq_pacing"
        if not baseline_supplied and baseline_required:
            eligible = False
            reasons = list(reasons) + ["baseline benchmark report required for execution planning"]
        if baseline_supplied and not baseline_check.get("valid"):
            eligible = False
            reasons = list(reasons) + baseline_check.get("errors", [])
        rollback_prereqs = candidate_rollback_ready(candidate, ctx)
        if rollback_prereqs:
            eligible = False
            reasons = list(reasons) + rollback_prereqs
        if candidate.may_interrupt_connectivity and remote and not recovery_path:
            eligible = False
            reasons = list(reasons) + ["remote session without independent recovery path"]
        if candidate.id in prior_failed and not retry_failed:
            eligible = False
            reasons = list(reasons) + [
                "previously failed or was inconclusive for the same hardware/interface; pass --retry-failed to try again"
            ]
        needs_high_approval = candidate.risk == Risk.HIGH and eligible
        already_at_target = False
        if candidate.id == "qdisc_mq_fq_pacing":
            target_iface = ctx.target_interface_report()
            target_qdisc = target_iface.get("qdisc", {}) if target_iface else {}
            already_at_target = _qdisc_desired_supported(target_qdisc)
        classification = "ALREADY_AT_TARGET" if already_at_target else (
            "ELIGIBLE" if eligible else "INELIGIBLE"
        )
        entries.append(
            {
                "candidate": candidate.to_public_dict(),
                "eligible": bool(eligible),
                "classification": classification,
                "already_at_target": already_at_target,
                "reasons": reasons,
                "evidence_count": evidence_count,
                "requires_individual_high_risk_approval": needs_high_approval,
                "approval_command": f"--approve-high {candidate.id}" if needs_high_approval else None,
                "benchmark_requirement": "OPTIONAL" if candidate.id == "qdisc_mq_fq_pacing" else "REQUIRED",
                "_risk_order": RISK_ORDER[candidate.risk],
            }
        )
    entries.sort(key=lambda item: (
        item["_risk_order"],
        -item["evidence_count"],
        0 if not item["candidate"]["may_interrupt_connectivity"] else 1,
        item["candidate"]["id"],
    ))
    for entry in entries:
        entry.pop("_risk_order", None)
    return {
        "schema_version": REPAIR_SCHEMA_VERSION,
        "target": ctx.target["target"],
        "baseline_validation": baseline_check,
        "baseline_requirement": {
            "required_for": ["tcp_congestion_bbr", "driver_r8126_binding", "link_autonegotiation_on"],
            "optional_for": ["qdisc_mq_fq_pacing"],
            "provided": baseline_supplied,
        },
        "remote_session": remote,
        "independent_recovery_path": {"available": recovery_path, "interface_ids": recovery_ifaces},
        "diagnostic_context": {
            # Keep the legacy field name for schema compatibility.
            "phase1_finding_rule_ids": sorted(ctx.finding_rules()),
            "baseline_hypothesis_rule_ids": sorted(
                item.get("rule_id") for item in baseline.get("hypotheses", []) if item.get("rule_id")
            ) if baseline else [],
        },
        "candidates": entries,
        "excluded_critical": excluded_critical,
        "privacy_note": "Default output redacts target/interface identifiers; internal experiment journal stores exact recovery state locally.",
        "rule": "Plan only; no configuration was changed by this command.",
    }


def run_guided_session(ctx: RepairContext, baseline: dict | None, store: StateStore,
                       *, approve_high: set[str] | None = None, max_experiments: int = 1,
                       save_best: bool = False, benchmark_server: str | None = None,
                       benchmark_server_id: str | None = None,
                       retry_failed: bool = False) -> dict:
    with _transaction_signal_guard(), store.transaction_lock():
        return _run_guided_session_impl(
            ctx, baseline, store, approve_high=approve_high,
            max_experiments=max_experiments, save_best=save_best,
            benchmark_server=benchmark_server,
            benchmark_server_id=benchmark_server_id,
            retry_failed=retry_failed,
        )


def _run_guided_session_impl(ctx: RepairContext, baseline: dict | None, store: StateStore,
                             *, approve_high: set[str] | None = None, max_experiments: int = 1,
                             save_best: bool = False, benchmark_server: str | None = None,
                             benchmark_server_id: str | None = None,
                             retry_failed: bool = False) -> dict:
    _require_root_live(ctx.root)
    store.ensure()
    approve_high = approve_high or set()
    session = {
        "schema_version": REPAIR_SCHEMA_VERSION,
        "record_type": "rtl8126-doctor-repair-session",
        "started_at": _utc_now(),
        "finished_at": None,
        "status": "RUNNING",
        "baseline": baseline,
        "experiments": [],
        "stopped_reason": None,
        "awaiting_approval": None,
        "approved_high_risk_ids": sorted(approve_high),
    }
    current_baseline = baseline
    current_ctx = ctx
    attempted: set[str] = set()
    stop_reason = None
    total_budget = max(0, int(max_experiments))
    while len(session["experiments"]) < total_budget:
        plan = candidate_plan(current_ctx, current_baseline, store, retry_failed=retry_failed)
        ranked = [
            entry for entry in plan["candidates"]
            if entry["eligible"] and entry["candidate"]["id"] not in attempted
        ]
        if not ranked:
            stop_reason = "no_remaining_eligible_candidates"
            session["status"] = "COMPLETED_NO_MORE_CANDIDATES"
            break
        next_entry = ranked[0]
        cand_id = next_entry["candidate"]["id"]
        risk = next_entry["candidate"]["risk"]
        if risk == "HIGH" and cand_id not in approve_high:
            stop_reason = f"high_risk_approval_required:{cand_id}"
            session["awaiting_approval"] = {
                "candidate_id": cand_id,
                "risk": risk,
                "command": f"--approve-high {cand_id}",
            }
            session["status"] = "AWAITING_HIGH_RISK_APPROVAL"
            break
        attempted.add(cand_id)
        try:
            journal = run_experiment(
                cand_id, current_baseline, current_ctx, store,
                approve_high=approve_high, save_best=save_best,
                benchmark_server=benchmark_server,
                benchmark_server_id=benchmark_server_id,
                session_note="guided session",
            )
        except (ApprovalRequired, CriticalRefused, RepairRefused) as exc:
            status = getattr(exc, "status", "REFUSED")
            session["experiments"].append(
                {
                    "candidate_id": cand_id,
                    "status": status,
                    "error": str(exc),
                    "reasons": getattr(exc, "reasons", [str(exc)]),
                }
            )
            if isinstance(exc, ApprovalRequired):
                session["awaiting_approval"] = {
                    "candidate_id": cand_id,
                    "risk": risk,
                    "command": f"--approve-high {cand_id}",
                }
                session["status"] = "AWAITING_HIGH_RISK_APPROVAL"
                stop_reason = f"high_risk_approval_required:{cand_id}"
                break
            if isinstance(exc, CriticalRefused):
                session["status"] = "CRITICAL_REFUSED"
                stop_reason = "critical_operation_refused"
                break
            session["status"] = "REFUSED"
            stop_reason = f"refused:{cand_id}:{exc}"
            break
        session["experiments"].append(_safe_journal_summary(journal))
        if journal.get("status") in ("KEPT", "VALIDATED"):
            if journal.get("status") == "KEPT":
                candidate_report_path = Path(journal["backup_dir"]) / "candidate.json"
                try:
                    current_baseline = json.loads(candidate_report_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    pass
            # Re-read current diagnostic state after a kept/validated change.
            try:
                current_ctx = build_repair_context(current_ctx.root, current_ctx.redactor, current_ctx.raw_iface)
            except Exception:
                pass
            if len(session["experiments"]) >= total_budget:
                stop_reason = "max_experiments_reached"
                session["status"] = "STOPPED"
                break
            continue
        if journal.get("status") in ("ROLLED_BACK", "ROLLBACK_FAILED", "ROLLBACK_BLOCKED_DRIFT"):
            # Continue to next evidence-supported candidate only when the failed
            # candidate was cleanly rolled back; stopped if rollback needs manual action.
            if journal.get("status") == "ROLLED_BACK":
                if len(session["experiments"]) >= total_budget:
                    stop_reason = "max_experiments_reached"
                    session["status"] = "STOPPED"
                    break
                continue
            stop_reason = f"rollback_requires_attention:{journal.get('status')}"
            session["status"] = "STOPPED_ROLLBACK_ATTENTION"
            break
        stop_reason = f"experiment_stopped:{journal.get('status')}"
        session["status"] = "STOPPED"
        break
    if session["status"] == "RUNNING":
        stop_reason = stop_reason or "max_experiments_reached"
        session["status"] = "STOPPED"
    session["finished_at"] = _utc_now()
    session["stopped_reason"] = stop_reason
    session.pop("baseline", None)
    return session


# ---------------------------------------------------------------------------
# Persistence / best-known restore


def persist_experiment(experiment_id: str, root: DoctorRoot, store: StateStore,
                       *, approve_persist: bool = False) -> dict:
    with _transaction_signal_guard(), store.transaction_lock():
        return _persist_experiment_impl(
            experiment_id, root, store, approve_persist=approve_persist
        )


def _persist_experiment_impl(experiment_id: str, root: DoctorRoot, store: StateStore,
                             *, approve_persist: bool = False) -> dict:
    _require_root_live(root)
    journal = store.load_journal(experiment_id)
    candidate = get_candidate(journal["candidate_id"])
    if candidate.id != "tcp_congestion_bbr":
        raise RepairRefused(f"explicit persistence is not implemented/safe for candidate {candidate.id}; manual workflow required")
    if not approve_persist:
        raise ApprovalRequired(candidate.id, "persistence requires explicit --approve-persist")
    if journal.get("status") != "KEPT":
        raise RepairRefused("only a successfully kept experiment can be persisted")
    if journal.get("persistence", {}).get("status") == "PERSISTED":
        return journal
    applied_value = journal.get("applied_state", {}).get("value")
    if applied_value != "bbr" or _current_tcp_value(root) != applied_value:
        raise RepairRefused(
            "runtime congestion control no longer matches the kept experiment; refusing persistence",
            status="DRIFT_REFUSED",
        )
    original_files = journal.get("original_state", {}).get("persistent_files")
    if not isinstance(original_files, dict):
        raise RepairRefused("original persistent-file snapshot missing; refusing persistence")
    ok, mismatches = files_match_snapshot(root, original_files)
    if not ok:
        raise RepairRefused(
            "user-modified persistent configuration differs from experiment-start snapshot; refusing to overwrite: "
            + "; ".join(mismatches),
            status="DRIFT_REFUSED",
        )
    backup_dir = Path(journal["backup_dir"])
    persist_dir = backup_dir / "persist"
    persist_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    pre_snapshot = snapshot_paths(root, persist_dir, list(PERSISTENCE_CONTENT))
    written = {}
    written_files = {}
    try:
        for logical, content in PERSISTENCE_CONTENT.items():
            actual = _safe_target_path(root, logical)
            actual.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(actual, content, mode=0o644)
            st = actual.stat()
            written[logical] = _sha256_file(actual)
            written_files[logical] = {
                "exists": True,
                "sha256": written[logical],
                "mode": stat.S_IMODE(st.st_mode),
                "uid": st.st_uid,
                "gid": st.st_gid,
            }
    except (OSError, RepairError) as exc:
        restore_errors = restore_snapshot_files(root, persist_dir, pre_snapshot)
        status = "ROLLBACK_INCOMPLETE" if restore_errors else "FAILED"
        journal["persistence"] = {
            "status": status,
            "automatic": False,
            "approved": True,
            "error": str(exc),
            "restore_errors": restore_errors,
            "snapshot_retained": True,
            "backup_dir": str(persist_dir),
        }
        store.save_journal(journal)
        detail = f"persistence write failed: {exc}"
        if restore_errors:
            detail += "; rollback incomplete: " + "; ".join(restore_errors)
        else:
            detail += " and was rolled back"
        raise RepairError(detail) from exc
    journal["persistence"] = {
        "status": "PERSISTED",
        "automatic": False,
        "approved": True,
        "persisted_at": _utc_now(),
        "files": list(PERSISTENCE_CONTENT),
        "written_sha256": written,
        "written_files": written_files,
        "backup_dir": str(persist_dir),
        "original_files": pre_snapshot,
    }
    store.save_journal(journal)
    return journal


def rollback_persisted_files(journal: dict, root: DoctorRoot) -> tuple[bool, str | None]:
    persistence = journal.get("persistence") or {}
    if persistence.get("status") != "PERSISTED":
        return True, None
    backup_dir = Path(journal["backup_dir"])
    persist_dir = backup_dir / "persist"
    mismatches = []
    written_files = persistence.get("written_files")
    if isinstance(written_files, dict) and written_files:
        for logical, meta in written_files.items():
            actual = _safe_target_path(root, logical)
            if not actual.is_file() or actual.is_symlink():
                mismatches.append(f"{logical}: missing or replaced by non-regular file after persistence")
                continue
            if _sha256_file(actual) != meta.get("sha256"):
                mismatches.append(f"{logical}: content changed after persistence")
            try:
                st = actual.stat()
            except OSError as exc:
                mismatches.append(f"{logical}: cannot stat after persistence: {exc}")
                continue
            if isinstance(meta.get("mode"), int) and stat.S_IMODE(st.st_mode) != meta["mode"]:
                mismatches.append(f"{logical}: mode changed after persistence")
            if isinstance(meta.get("uid"), int) and st.st_uid != meta["uid"]:
                mismatches.append(f"{logical}: ownership uid changed after persistence")
            if isinstance(meta.get("gid"), int) and st.st_gid != meta["gid"]:
                mismatches.append(f"{logical}: ownership gid changed after persistence")
    else:
        written = persistence.get("written_sha256", {})
        for logical, expected in written.items():
            actual = _safe_target_path(root, logical)
            if not actual.is_file() or _sha256_file(actual) != expected:
                mismatches.append(f"{logical}: content changed after persistence")
    if mismatches:
        return False, "user-modified persistent configuration detected: " + "; ".join(mismatches)
    errors = restore_snapshot_files(root, persist_dir, persistence.get("original_files", {}))
    if errors:
        return False, "persistent file restore errors: " + "; ".join(errors)
    return True, None


def restore_best_known(root: DoctorRoot, redactor: Redactor, store: StateStore,
                       *, approve_high: set[str] | None = None,
                       requested_interface: str | None = None) -> dict:
    with _transaction_signal_guard(), store.transaction_lock():
        return _restore_best_known_impl(
            root, redactor, store, approve_high=approve_high,
            requested_interface=requested_interface,
        )


def _restore_best_known_impl(root: DoctorRoot, redactor: Redactor, store: StateStore,
                             *, approve_high: set[str] | None = None,
                             requested_interface: str | None = None) -> dict:
    _require_root_live(root)
    store.ensure()
    best = store.load_best_known()
    if not best:
        raise RepairRefused("no best-known configuration record exists; run a successful experiment with --save-best first")
    ctx = build_repair_context(root, redactor, requested_interface)
    best_hw = best.get("hardware_fingerprint")
    best_iface = best.get("interface_fingerprint")
    if best_hw != ctx.target["hardware_key"] or best_iface != ctx.target["interface_fingerprint"]:
        raise RepairRefused(
            "best-known hardware/interface fingerprint is incompatible with current adapter; refusing restore",
            status="INCOMPATIBLE_HARDWARE",
        )
    if (
        best.get("kernel_release") != ctx.target["kernel_release"]
        or best.get("driver_fingerprint") != ctx.target["driver"]
    ):
        raise RepairRefused(
            "best-known kernel/driver environment is incompatible with current target; refusing restore",
            status="INCOMPATIBLE_ENVIRONMENT",
        )
    candidate_id = best.get("candidate_id")
    try:
        candidate = get_candidate(candidate_id)
    except KeyError as exc:
        raise RepairRefused(str(exc)) from exc
    if candidate.risk == Risk.HIGH and candidate_id not in (approve_high or set()):
        raise ApprovalRequired(candidate_id)
    if candidate.risk == Risk.CRITICAL:
        raise CriticalRefused(candidate_id)
    runtime = best.get("runtime_config", {})
    target_value = None
    qdisc_best = None
    if candidate.id == "tcp_congestion_bbr":
        target_value = runtime.get("tcp_congestion_control")
        if target_value != "bbr":
            raise RepairRefused("best-known TCP congestion-control value is invalid")
    elif candidate.id == "qdisc_mq_fq_pacing":
        qdisc_best = runtime.get("qdisc") if isinstance(runtime.get("qdisc"), dict) else {}
        if (
            qdisc_best.get("root_kind") != "mq"
            or qdisc_best.get("root_handle") != "1:"
            or qdisc_best.get("leaf_kind") != "fq"
            or qdisc_best.get("leaf_handle") != "8001:"
            or qdisc_best.get("leaf_parent") != "1:1"
            or not isinstance(qdisc_best.get("leaf_parameters"), str)
            or not qdisc_best.get("leaf_parameters")
        ):
            raise RepairRefused("best-known qdisc configuration is invalid")
        current_probe = capture_state(candidate, ctx)
        already = (
            _qdisc_desired_supported(current_probe)
            and all(
                current_probe.get(key) == qdisc_best.get(key)
                for key in (
                    "root_kind", "root_handle", "leaf_kind", "leaf_handle",
                    "leaf_parent", "leaf_parameters",
                )
            )
        )
        if not already and not _qdisc_original_supported(current_probe):
            raise RepairRefused(
                "current qdisc topology is not the supported recoverable layout or the best-known desired layout; "
                "manual restore required",
                status="REFUSED",
            )
    else:
        raise RepairRefused(f"restore-best is not implemented for candidate {candidate.id}; manual restore required")
    experiment_id = _new_experiment_id()
    backup_dir = store.backup_exp_dir(experiment_id)
    try:
        _mkdir_durable(backup_dir, mode=0o700)
    except OSError as exc:
        raise RepairError(f"cannot create durable backup directory before apply: {exc}") from exc
    original_state = capture_state(candidate, ctx, backup_dir)
    now = _utc_now()
    boot_id = _current_boot_id(root)
    journal = {
        "schema_version": REPAIR_SCHEMA_VERSION,
        "record_type": REPAIR_RECORD_TYPE,
        "experiment_id": experiment_id,
        "created_at": now,
        "updated_at": now,
        "candidate_id": candidate.id,
        "candidate_description": f"restore best-known configuration from {best.get('experiment_id')}",
        "risk": candidate.risk.value,
        "status": "PLANNED",
        "reason": "restore_best_known",
        "target": {
            "interface": ctx.raw_iface,
            "bdf": ctx.raw_bdf,
            "interface_fingerprint": ctx.target["interface_fingerprint"],
            "hardware_key": ctx.target["hardware_key"],
            "driver": ctx.target["driver"],
            "kernel_release": ctx.target["kernel_release"],
        },
        "declared_change": _declared_change_for(candidate, original_state),
        "original_state": original_state,
        "snapshot_sha256": _snapshot_digest(original_state),
        "boot_id": boot_id,
        "transaction": {
            "phase": "PLANNED", "boot_id": boot_id, "active_step": None,
            "completed_operations": [],
        },
        "backup_dir": str(backup_dir),
        "events": [{"at": now, "event": "restore_best_planned", "best_experiment_id": best.get("experiment_id")}],
        "persistence": {"status": "NOT_PERSISTED", "automatic": False},
        "manual_recovery": None,
    }
    try:
        _atomic_write_json(backup_dir / "original_state.json", original_state)
        store.save_journal(journal)
    except (OSError, RepairError) as exc:
        journal["error"] = f"cannot durably write initial snapshot/journal before apply: {exc}"
        journal["status"] = "FAILED"
        journal["transaction"]["phase"] = "FAILED"
        journal["events"].append({"at": _utc_now(), "event": "initial_durability_failure", "reason": str(exc)})
        try:
            store.save_journal(journal)
        except RepairError:
            pass
        return journal
    try:
        _verify_snapshot_integrity(backup_dir, journal)
    except RepairError as exc:
        journal["error"] = f"snapshot verification failed before apply: {exc}"
        journal["status"] = "FAILED"
        journal["transaction"]["phase"] = "FAILED"
        store.save_journal(journal)
        return journal
    try:
        if candidate.id == "tcp_congestion_bbr":
            if original_state.get("value") == target_value:
                journal["status"] = "KEPT"
                journal["transaction"]["phase"] = "KEPT"
                journal["evaluation"] = {"classification": "ALREADY_AT_BEST_KNOWN", "verdict": "KEEP", "reasons": ["runtime already matches best-known value"]}
                store.save_journal(journal)
                return journal
            journal["status"] = "APPLYING"
            journal["transaction"]["phase"] = "APPLYING"
            store.save_journal(journal)
            _write_tcp_runtime(root, target_value)
            applied = capture_state(candidate, ctx)
            journal["applied_state"] = applied
            if not validate_applied_state(candidate, applied, original_state):
                raise ApplyError("best-known restore validation failed")
            journal["status"] = "KEPT"
            journal["transaction"]["phase"] = "KEPT"
            journal["evaluation"] = {"classification": "RESTORED_BEST_KNOWN", "verdict": "KEEP", "reasons": ["runtime restored from validated best-known record"]}
            store.save_journal(journal)
            return journal
        if candidate.id == "qdisc_mq_fq_pacing":
            current = capture_state(candidate, ctx)
            already = (
                _qdisc_desired_supported(current)
                and all(
                    current.get(key) == qdisc_best.get(key)
                    for key in (
                        "root_kind", "root_handle", "leaf_kind", "leaf_handle",
                        "leaf_parent", "leaf_parameters",
                    )
                )
            )
            if already:
                journal["applied_state"] = current
                journal["status"] = "KEPT"
                journal["transaction"]["phase"] = "KEPT"
                journal["evaluation"] = {
                    "classification": "ALREADY_AT_BEST_KNOWN",
                    "verdict": "KEEP",
                    "reasons": ["runtime qdisc already matches best-known desired layout"],
                }
                store.save_journal(journal)
                return journal
            journal["status"] = "APPLYING"
            journal["transaction"]["phase"] = "APPLYING"
            journal["events"].append({"at": _utc_now(), "event": "restore_best_applying"})
            store.save_journal(journal)
            applied = apply_candidate(candidate, ctx, original_state, journal=journal, store=store)
            journal["applied_state"] = applied
            journal["status"] = "KEPT"
            journal["transaction"]["phase"] = "KEPT"
            journal["evaluation"] = {
                "classification": "RESTORED_BEST_KNOWN",
                "verdict": "KEEP",
                "reasons": ["runtime qdisc restored from validated best-known record"],
            }
            store.save_journal(journal)
            return journal
        raise RepairRefused("best-known restore branch missing")
    except (TransactionInterrupted, KeyboardInterrupt) as exc:
        journal["error"] = str(exc) if str(exc) else "restore-best interrupted"
        return rollback_experiment(journal, ctx, store, reason="restore-best interrupted")
    except Exception as exc:
        journal["error"] = str(exc)
        return rollback_experiment(journal, ctx, store, reason=f"restore-best failed: {exc}")


def rollback_latest_or_id(root: DoctorRoot, redactor: Redactor, store: StateStore,
                          experiment_id: str | None = None) -> dict:
    with _transaction_signal_guard(), store.transaction_lock():
        return _rollback_latest_or_id_impl(root, redactor, store, experiment_id)


def _rollback_latest_or_id_impl(root: DoctorRoot, redactor: Redactor, store: StateStore,
                                experiment_id: str | None = None) -> dict:
    _require_root_live(root)
    if experiment_id:
        journal = store.load_journal(experiment_id)
    else:
        journals = store.load_journals()
        if store.journal_errors:
            raise RepairRefused(
                "cannot automatically select a rollback target while invalid/corrupt journals exist: "
                + "; ".join(f"{e.get('file')}: {e.get('reason')}" for e in store.journal_errors)
            )
        successful = [item for item in journals if item.get("status") in ("VALIDATED", "KEPT")]
        if not successful:
            raise RepairRefused(
                "no successful applied repair journal found; use `repair recover` for interrupted transactions "
                "or specify `--experiment ID` explicitly"
            )
        journal = successful[-1]
    candidate = get_candidate(journal["candidate_id"])
    target = journal.get("target", {})
    if candidate.id == "qdisc_mq_fq_pacing":
        boot_status, _current_boot, boot_reason = _qdisc_boot_status(root, journal)
        if boot_status != "OK":
            journal.setdefault("events", []).append(
                {"at": _utc_now(), "event": "rollback_requested", "reason": "explicit rollback request"}
            )
            _mark_reboot_stale(
                journal,
                boot_reason or "stale or unverifiable boot identifier",
                str(journal.get("backup_dir", "")),
            )
            store.save_journal(journal)
            return journal
    if candidate.id == "driver_r8126_binding":
        ctx = build_driver_recovery_context(
            root, redactor, target.get("bdf"), target.get("interface")
        )
    elif candidate.id == "qdisc_mq_fq_pacing":
        ctx = build_qdisc_recovery_context(
            root, redactor, target.get("bdf"), target.get("interface")
        )
    else:
        ctx = build_repair_context(root, redactor, target.get("interface"))
    persistence = journal.get("persistence") or {}
    if persistence.get("status") == "PERSISTED":
        ok, err = rollback_persisted_files(journal, root)
        if not ok:
            journal["status"] = "ROLLBACK_BLOCKED_DRIFT"
            journal.setdefault("transaction", {})["phase"] = "ROLLBACK_BLOCKED_DRIFT"
            journal["rollback"] = {
                "success": False,
                "qdisc_restored": False if candidate.id == "qdisc_mq_fq_pacing" else None,
                "reason": err,
                "manual_recovery": _manual_recovery_text(journal["experiment_id"], str(journal.get("backup_dir", ""))),
            }
            journal["manual_recovery"] = journal["rollback"]["manual_recovery"]
            store.save_journal(journal)
            return journal
        persistence["status"] = "ROLLED_BACK"
        persistence["rolled_back_at"] = _utc_now()
    if journal.get("status") == "ROLLED_BACK":
        store.save_journal(journal)
        return journal
    journal = rollback_experiment(journal, ctx, store, reason="explicit rollback request")
    return journal
