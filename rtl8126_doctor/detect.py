"""Filesystem, command and shared-shell detection primitives.

The doctor reuses the repository's existing ``common.sh`` helpers for PCI
RTL8126 identification, interface ownership, driver lookup and qdisc
classification so the diagnostics cannot drift from the installer/helper.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess

from . import STATUS_AVAILABLE, STATUS_UNAVAILABLE


@dataclass
class CommandResult:
    available: bool
    returncode: int | None
    stdout: str
    stderr: str
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.available and self.returncode == 0


class DoctorRoot:
    """Root-prefix abstraction for read-only fixture testing."""

    def __init__(self, root: str | None = None):
        configured = root or os.environ.get("RTL8126_DOCTOR_ROOT") or "/"
        self.root = Path(os.path.abspath(configured))

    def path(self, *parts: str) -> Path:
        return self.root.joinpath(*parts)

    def read_text(self, *parts: str) -> str | None:
        try:
            return self.path(*parts).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def exists(self, *parts: str) -> bool:
        try:
            return self.path(*parts).exists()
        except OSError:
            return False

    def is_dir(self, *parts: str) -> bool:
        try:
            return self.path(*parts).is_dir()
        except OSError:
            return False

    @staticmethod
    def logical(*parts: str) -> str:
        return "/" + "/".join(p.strip("/") for p in parts if p)


def command_exists(name: str) -> bool:
    return shutil.which(name) is not None


def run_command(
    args: list[str],
    *,
    timeout: float = 5.0,
    env_extra: dict[str, str] | None = None,
) -> CommandResult:
    """Run one read-only diagnostic command, never through a shell."""
    executable = shutil.which(args[0])
    if executable is None:
        return CommandResult(False, None, "", "", f"{args[0]} command not found")
    env = os.environ.copy()
    env.setdefault("LC_ALL", "C")
    env.setdefault("LANG", "C")
    if env_extra:
        env.update(env_extra)
    try:
        proc = subprocess.run(
            [executable, *args[1:]],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return CommandResult(True, None, "", "", f"{args[0]} command timed out")
    except OSError as exc:
        return CommandResult(True, None, "", "", f"{args[0]} failed: {exc}")
    return CommandResult(
        True,
        proc.returncode,
        proc.stdout,
        proc.stderr,
        None if proc.returncode == 0 else f"{args[0]} exited {proc.returncode}",
    )


def find_common_sh() -> Path | None:
    """Locate the bundled shared detection library."""
    candidates: list[Path] = []
    env_path = os.environ.get("RTL8126_COMMON")
    if env_path:
        candidates.append(Path(env_path))
    repo_root = Path(__file__).resolve().parent.parent
    candidates.append(repo_root / "files" / "usr" / "local" / "lib" / "rtl8126" / "common.sh")
    candidates.append(Path("/usr/local/lib/rtl8126/common.sh"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


_DISCOVER_SCRIPT = r"""
set -u
common_path="$1"
. "$common_path" || { printf 'ERROR\tsource failed\n'; exit 1; }
printf 'BRIDGE\tOK\n'
while IFS= read -r dev; do
    [ -n "$dev" ] || continue
    ids="$(rtl8126_pci_ids "$dev" 2>/dev/null || true)"
    if driver="$(rtl8126_driver_of "$SYS_BUS_PCI_DEV/$dev" 2>/dev/null)"; then
        :
    else
        driver=""
    fi
    printf 'ADAPTER\t%s\t%s\t%s\n' "$dev" "$ids" "$driver"
    while IFS= read -r iface; do
        [ -n "$iface" ] || continue
        owner="$(rtl8126_iface_pci "$iface" 2>/dev/null || true)"
        printf 'ADAPTER_IFACE\t%s\t%s\t%s\n' "$dev" "$iface" "$owner"
    done < <(rtl8126_pci_interfaces "$dev" 2>/dev/null || true)
done < <(rtl8126_list_pci 2>/dev/null || true)
if [ -d "$SYS_CLASS_NET" ]; then
    for p in "$SYS_CLASS_NET"/*; do
        [ -e "$p" ] || [ -L "$p" ] || continue
        iface="${p##*/}"
        rtl8126_iface_name_valid "$iface" || continue
        owner="$(rtl8126_iface_pci "$iface" 2>/dev/null || true)"
        printf 'NET_IFACE\t%s\t%s\n' "$iface" "$owner"
    done
fi
"""

_QDISC_SCRIPT = r"""
set -u
common_path="$1"
iface="$2"
. "$common_path" || { printf 'ERR\tsource failed\n'; exit 1; }
if rtl8126_qdisc_refresh tc "$iface" 2>/dev/null; then
    desired=0
    rtl8126_qdisc_is_desired && desired=1
    normal=0
    rtl8126_qdisc_is_normal_boot && normal=1
    recoverable=0
    rtl8126_qdisc_is_recoverable_mq1 && recoverable=1
    printf 'QDISC\t1\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
        "$desired" "$normal" "$recoverable" \
        "$RTL8126_QDISC_ROOT_KIND" "$RTL8126_QDISC_ROOT_HANDLE" \
        "$RTL8126_QDISC_LEAF_COUNT" "$RTL8126_QDISC_LEAF_KIND" \
        "$RTL8126_QDISC_LEAF_HANDLE" "$RTL8126_QDISC_LEAF_PARENT"
    printf 'PARAMS\t%s\n' "$RTL8126_QDISC_LEAF_PARAMS"
else
    printf 'QDISC\t0\n'
fi
"""


_DRIVER_PREFLIGHT_SCRIPT = r"""
set -u
common="$1"; root_prefix="$2"; kver="$3"
. "$common" || { printf 'ERROR: shared common.sh source failed\n' >&2; exit 1; }
rc=0
if ! rtl8126_validate_r8126_build "$root_prefix" "$kver"; then
    printf 'ERROR: %s\n' "$RTL8126_PREFLIGHT_ERROR" >&2
    rc=1
fi
if ! rtl8126_module_vermagic_matches r8126 "$kver"; then
    printf 'ERROR: r8126 module vermagic does not match running kernel %s\n' "$kver" >&2
    rc=1
fi
if ! rtl8126_module_vermagic_matches r8169 "$kver"; then
    printf 'ERROR: r8169 recovery module vermagic does not match running kernel %s\n' "$kver" >&2
    rc=1
fi
if ! rtl8126_module_loadable_or_registered r8126 r8126; then
    printf 'ERROR: r8126 module is not loadable or its PCI driver is not registered\n' >&2
    rc=1
fi
if ! rtl8126_module_loadable_or_registered r8169 r8169; then
    printf 'ERROR: r8169 recovery module is not loadable or its PCI driver is not registered\n' >&2
    rc=1
fi
exit $rc
"""

_RECOVERY_MODULE_SCRIPT = r"""
set -u
common="$1"; kver="$2"
. "$common" || { printf 'ERROR: shared common.sh source failed\n' >&2; exit 1; }
rc=0
if ! rtl8126_module_vermagic_matches r8169 "$kver"; then
    printf 'ERROR: r8169 recovery module vermagic does not match running kernel %s\n' "$kver" >&2
    rc=1
fi
if ! rtl8126_module_loadable_or_registered r8169 r8169; then
    printf 'ERROR: r8169 recovery module is not loadable or its PCI driver is not registered\n' >&2
    rc=1
fi
exit $rc
"""


@dataclass
class BridgeDiscovery:
    status: str
    reason: str | None
    adapters: list[dict]
    all_interfaces: list[dict]


class CommonBridge:
    """Thin, read-only bridge to the shipped shell detection helpers."""

    def __init__(self, root: DoctorRoot, common_path: Path | None = None):
        self.root = root
        self.common_path = common_path or find_common_sh()

    def _run(self, script: str, *args: str) -> CommandResult:
        if self.common_path is None:
            return CommandResult(False, None, "", "", "bundled common.sh not found")
        bash = "bash"
        if shutil.which(bash) is None:
            return CommandResult(False, None, "", "", "bash command not found")
        return run_command(
            [bash, "-c", script, "rtl8126-doctor", str(self.common_path), *args],
            env_extra={"RTL8126_SYSFS_ROOT": str(self.root.path("sys"))},
        )

    def discover(self) -> BridgeDiscovery:
        res = self._run(_DISCOVER_SCRIPT)
        if not res.available:
            return BridgeDiscovery(STATUS_UNAVAILABLE, res.reason, [], [])
        if res.returncode != 0 or "BRIDGE\tOK" not in res.stdout.splitlines():
            reason = (res.reason or res.stderr.strip() or "shared detection failed")
            return BridgeDiscovery(STATUS_UNAVAILABLE, reason, [], [])
        adapters: dict[str, dict] = {}
        interfaces_by_adapter: dict[str, list[dict]] = {}
        all_interfaces: list[dict] = []
        for raw_line in res.stdout.splitlines():
            if not raw_line or raw_line.startswith("BRIDGE\t"):
                continue
            fields = raw_line.split("\t")
            kind = fields[0]
            if kind == "ADAPTER" and len(fields) >= 4:
                bdf, ids, driver = fields[1], fields[2], fields[3]
                vendor = ""
                device = ""
                if ids:
                    parts = ids.split()
                    if len(parts) == 2:
                        vendor, device = parts
                adapters[bdf] = {
                    "bdf": bdf,
                    "vendor_id": vendor,
                    "device_id": device,
                    "driver": driver or None,
                }
                interfaces_by_adapter.setdefault(bdf, [])
            elif kind == "ADAPTER_IFACE" and len(fields) >= 4:
                bdf, iface, owner = fields[1], fields[2], fields[3]
                interfaces_by_adapter.setdefault(bdf, []).append(
                    {"name": iface, "owner_bdf": owner or None}
                )
            elif kind == "NET_IFACE" and len(fields) >= 3:
                all_interfaces.append({"name": fields[1], "owner_bdf": fields[2] or None})
        adapter_list = []
        for bdf in sorted(adapters):
            item = adapters[bdf]
            item["interfaces"] = sorted(
                interfaces_by_adapter.get(bdf, []), key=lambda x: x["name"]
            )
            adapter_list.append(item)
        all_interfaces.sort(key=lambda x: x["name"])
        return BridgeDiscovery(STATUS_AVAILABLE, None, adapter_list, all_interfaces)

    def driver_preflight(self, root_prefix: str, kernel_release: str) -> CommandResult:
        return self._run(_DRIVER_PREFLIGHT_SCRIPT, root_prefix, kernel_release)

    def recovery_module_ready(self, kernel_release: str) -> CommandResult:
        return self._run(_RECOVERY_MODULE_SCRIPT, kernel_release)

    def qdisc_state(self, iface: str) -> dict:
        res = self._run(_QDISC_SCRIPT, iface)
        if not res.ok:
            return {
                "status": STATUS_UNAVAILABLE,
                "reason": res.reason or "qdisc probe failed",
            }
        lines = res.stdout.splitlines()
        if not lines or lines[0] == "QDISC\t0":
            return {
                "status": STATUS_UNAVAILABLE,
                "reason": "shared qdisc probe could not read tc output",
            }
        fields = lines[0].split("\t")
        if len(fields) < 11:
            return {
                "status": STATUS_UNAVAILABLE,
                "reason": "malformed shared qdisc probe output",
            }
        params = ""
        for line in lines[1:]:
            if line.startswith("PARAMS\t"):
                params = line.partition("\t")[2]
                break
        return {
            "status": STATUS_AVAILABLE,
            "reason": None,
            "matches_desired": fields[2] == "1",
            "matches_normal_boot": fields[3] == "1",
            "matches_recoverable_mq1": fields[4] == "1",
            "root_kind": fields[5],
            "root_handle": fields[6],
            "leaf_count": int(fields[7]) if fields[7].isdigit() else fields[7],
            "leaf_kind": fields[8],
            "leaf_handle": fields[9],
            "leaf_parent": fields[10],
            "leaf_parameters": params,
        }
