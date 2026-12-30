#!/usr/bin/env bash
# Remove the persistent RTL8126 / fq / BBR configuration.
# Usage: sudo ./uninstall.sh [--restore-r8169]

set -euo pipefail

usage() {
    cat <<'EOF'
Usage: sudo ./uninstall.sh [--restore-r8169]

Restores replaced configuration files, removes files created by install.sh,
disables the custom service/dispatcher, restores fq_codel, and sets CUBIC.
No kernel module is unloaded. A failed or interrupted uninstall is rolled back
to the pre-uninstall installed state before files are committed as removed.

Options:
  --restore-r8169  Also restore the RTL8126 PCI device to r8169 before removing
                   installed files. Everything is preflighted first.
  -h, --help       Show this help and exit.

Optional overrides (validated):
  RTL8126_PCI_DEV  PCI BDF of the RTL8126 (10ec:8126)
  RTL8126_IFACE    RTL8126 interface name belonging to that device
EOF
}

RESTORE_R8169=0
for arg in "$@"; do
    case "$arg" in
        --restore-r8169) RESTORE_R8169=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "ERROR: unknown argument: $arg" >&2; usage >&2; exit 2 ;;
    esac
done

ROOT_PREFIX="${RTL8126_ROOT_PREFIX:-}"
ROOT_PREFIX="${ROOT_PREFIX%/}"
if [[ -z "$ROOT_PREFIX" && ${EUID:-$(id -u)} -ne 0 ]]; then
    echo "ERROR: run as root (sudo $0)" >&2
    exit 1
fi
if [[ -n "${RTL8126_TEST_BIN:-}" ]]; then
    PATH="${RTL8126_TEST_BIN}:${PATH}"
    export PATH
fi

REPO_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
FILES="$REPO_DIR/files"

die() { echo "ERROR: $*" >&2; exit 1; }

# shellcheck source=files/usr/local/lib/rtl8126/common.sh
. "$FILES/usr/local/lib/rtl8126/common.sh"

declare -a MANAGED_PATHS=(
    "/usr/local/lib/rtl8126/common.sh"
    "/usr/local/libexec/rtl8126-bind"
    "/etc/systemd/system/rtl8126-bind.service"
    "/etc/NetworkManager/dispatcher.d/90-rtl8126-fq"
    "/etc/modules-load.d/tcp_bbr.conf"
    "/etc/sysctl.d/99-tcp-bbr.conf"
)
declare -A IS_MANAGED=()
for p in "${MANAGED_PATHS[@]}"; do IS_MANAGED["$p"]=1; done

MANIFEST_REL="/var/lib/rtl8126-fix/manifest.tsv"
MARKER_REL="/var/lib/rtl8126-fix/uninstalled"
SERVICE_STATE_REL="/var/lib/rtl8126-fix/service-state"
BACKUP_BASE_REL="/var/backups/rtl8126-fix"
manifest_actual="$(printf '%s%s' "$ROOT_PREFIX" "$MANIFEST_REL")"
marker_actual="$(printf '%s%s' "$ROOT_PREFIX" "$MARKER_REL")"
service_state_actual="$(printf '%s%s' "$ROOT_PREFIX" "$SERVICE_STATE_REL")"

actual() { printf '%s%s\n' "$ROOT_PREFIX" "$1"; }

for cmd in modinfo modprobe systemctl sysctl tc ethtool sha256sum cp mv rm mkdir \
           dirname readlink basename grep awk sed cat tr chmod chown; do
    command -v "$cmd" >/dev/null 2>&1 || die "required command not found: $cmd"
done

# Recover any installation or uninstallation transaction interrupted before commit.
rtl8126_recover_incomplete_transactions "$ROOT_PREFIX" "$MANIFEST_REL" \
    "$MARKER_REL" "$BACKUP_BASE_REL" "${MANAGED_PATHS[@]}" || \
    die "could not recover an interrupted transaction; resolve the snapshot under ${ROOT_PREFIX}${BACKUP_BASE_REL} and retry"

# --- idempotent already-uninstalled check -----------------------------------
if [[ ! -f "$manifest_actual" ]]; then
    if [[ -f "$marker_actual" ]]; then
        echo "Nothing to uninstall: no active installation manifest is present."
        exit 0
    fi
    any_managed=0
    for p in "${MANAGED_PATHS[@]}"; do
        [[ -e "$(actual "$p")" ]] && any_managed=1
    done
    if [[ "$any_managed" -eq 0 ]]; then
        echo "Nothing to uninstall: no installation manifest and no managed files are present."
        exit 0
    fi
    die "installation manifest $MANIFEST_REL is missing but managed files exist; refusing to guess ownership"
fi

# --- manifest preflight (no writes) -----------------------------------------
[[ -f "$service_state_actual" ]] || \
    die "service state record is missing: $SERVICE_STATE_REL; refusing to uninstall"
declare -a M_STATUS=() M_DEST=() M_BACKUP=() M_SHA=()
declare -A M_SEEN=()
while IFS=$'\t' read -r st dst bkp sha; do
    [[ -z "$st" && -z "$dst" && -z "$bkp" && -z "$sha" ]] && continue
    case "$st" in CREATED|REPLACED) ;; *) die "malformed manifest status for '$dst'" ;; esac
    [[ -n "${IS_MANAGED[$dst]:-}" ]] || die "manifest contains unmanaged path: $dst"
    [[ -n "$bkp" && -n "$sha" ]] || die "malformed manifest entry for $dst"
    rtl8126_sha_valid "$sha" || die "malformed manifest sha256 for $dst"
    [[ -z "${M_SEEN[$dst]:-}" ]] || die "duplicate manifest entry for $dst"
    M_SEEN["$dst"]=1
    if [[ "$st" == "REPLACED" ]]; then
        rtl8126_backup_path_valid "$bkp" "$BACKUP_BASE_REL" "$ROOT_PREFIX" || \
            die "backup path is invalid or missing for replaced file $dst: $bkp"
    fi
    M_STATUS+=("$st")
    M_DEST+=("$dst")
    M_BACKUP+=("$bkp")
    M_SHA+=("$sha")
done < "$manifest_actual"

[[ "${#M_DEST[@]}" -gt 0 ]] || die "installation manifest is empty; refusing to continue"
for p in "${MANAGED_PATHS[@]}"; do
    [[ -n "${M_SEEN[$p]:-}" ]] || \
        die "installation manifest is missing an entry for $p; refusing to uninstall"
done

# Detect user modifications before changing anything.
for i in "${!M_DEST[@]}"; do
    dst="${M_DEST[$i]}"
    dst_actual="$(actual "$dst")"
    if [[ -e "$dst_actual" || -L "$dst_actual" ]]; then
        [[ -f "$dst_actual" && ! -L "$dst_actual" ]] || \
            die "installed path is not a regular file: $dst; refusing to remove or overwrite it"
        cur_sha="$(sha256sum "$dst_actual" | awk '{print $1}')"
        if [[ "$cur_sha" != "${M_SHA[$i]}" ]]; then
            die "installed file was modified after installation: $dst; refusing to remove or overwrite it"
        fi
    elif [[ "${M_STATUS[$i]}" == "REPLACED" ]]; then
        die "installed replaced file is missing: $dst; refusing to overwrite user changes"
    fi
done

# --- hardware selection preflight (no writes) --------------------------------
HAVE_DEVICE=0
PCI_DEV=""
IFACE=""
DEV_DIR=""
if rtl8126_select_device "${RTL8126_PCI_DEV:-}" "${RTL8126_IFACE:-}" 0; then
    HAVE_DEVICE=1
    PCI_DEV="$RTL8126_SELECTED_PCI"
    IFACE="$RTL8126_SELECTED_IFACE"
    DEV_DIR="$RTL8126_SELECTED_DEV_DIR"
else
    if [[ -n "${RTL8126_PCI_DEV:-}" || -n "${RTL8126_IFACE:-}" || "$RESTORE_R8169" -eq 1 || \
          "$RTL8126_SELECTION_ERROR" != No\ Realtek\ RTL8126* ]]; then
        die "$RTL8126_SELECTION_ERROR"
    fi
    echo "NOTE: no RTL8126 PCI device found; installed files will be removed without changing hardware."
fi

if [[ "$RESTORE_R8169" -eq 1 ]]; then
    if [[ "$HAVE_DEVICE" -ne 1 ]]; then
        die "cannot restore r8169: no uniquely selected RTL8126 device"
    fi
    if ! rtl8126_check_restore_preconditions "$PCI_DEV"; then
        die "cannot restore r8169: $RTL8126_RESTORE_ERROR"
    fi
fi

# --- qdisc preflight (validation only; mutation occurs inside transaction) ---
QDISC_ACTION="none"
if [[ "$HAVE_DEVICE" -eq 1 && -n "$IFACE" ]]; then
    if ! rtl8126_qdisc_refresh tc "$IFACE"; then
        die "could not read qdisc state on $IFACE; no installed files were removed"
    fi
    if rtl8126_qdisc_is_desired; then
        QDISC_ACTION="restore"
    elif rtl8126_qdisc_is_recoverable_mq1; then
        echo "==> fq_codel is already restored under the current mq 1: root"
    elif [[ "$RTL8126_QDISC_ROOT_KIND" == "mq" && "$RTL8126_QDISC_ROOT_HANDLE" == "1:" ]]; then
        die "unexpected qdisc topology on $IFACE (root=${RTL8126_QDISC_ROOT_KIND} ${RTL8126_QDISC_ROOT_HANDLE} leaves=${RTL8126_QDISC_LEAF_COUNT} kind=${RTL8126_QDISC_LEAF_KIND} handle=${RTL8126_QDISC_LEAF_HANDLE} parent=${RTL8126_QDISC_LEAF_PARENT}); refusing to replace arbitrary leaf; no installed files were removed"
    elif rtl8126_qdisc_is_normal_boot; then
        echo "==> Normal boot qdisc already uses fq_codel; no qdisc change needed"
    elif [[ "$RTL8126_QDISC_ROOT_KIND" == "none" && "$RTL8126_QDISC_LEAF_COUNT" == "0" ]]; then
        echo "NOTE: no active qdisc reported for $IFACE; skipping qdisc restoration."
    else
        echo "NOTE: qdisc root on $IFACE is ${RTL8126_QDISC_ROOT_KIND} ${RTL8126_QDISC_ROOT_HANDLE}, not our mq 1: layout; leaving it unchanged."
    fi
elif [[ "$RESTORE_R8169" -ne 1 ]]; then
    echo "NOTE: RTL8126 interface is not present; skipping runtime qdisc restoration."
fi

# --- pre-uninstall snapshot and transaction cleanup --------------------------
OLD_CC="$(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null || true)"
SERVICE_WAS_ENABLED="$(systemctl is-enabled rtl8126-bind.service 2>/dev/null || true)"
SERVICE_WAS_ACTIVE="$(systemctl is-active rtl8126-bind.service 2>/dev/null || true)"
PRE_DRIVER=""
PRE_OVERRIDE=""
if [[ "$HAVE_DEVICE" -eq 1 ]]; then
    PRE_DRIVER="$(rtl8126_driver_of "$DEV_DIR" 2>/dev/null || true)"
    PRE_OVERRIDE="$(cat "${DEV_DIR}/driver_override" 2>/dev/null || true)"
fi

STAMP="$(date +%Y%m%d-%H%M%S)-$$"
TX_DIR="$(actual "${BACKUP_BASE_REL}/tx-uninstall-${STAMP}")"
TXN_READY=0
UNINSTALL_SUCCEEDED=0

restore_uninstall_transaction() {
    local rb=0 i dst_actual
    for i in "${!MANAGED_PATHS[@]}"; do
        dst_actual="$(actual "${MANAGED_PATHS[$i]}")"
        if [[ -f "${TX_DIR}/old_${i}" || -L "${TX_DIR}/old_${i}" ]]; then
            if rtl8126_test_fail_op rollback_restore "$dst_actual"; then
                rtl8126_restore_path_atomic "${TX_DIR}/old_${i}" "$dst_actual" || rb=1
            else
                rb=1
            fi
        else
            rm -f -- "$dst_actual" || rb=1
        fi
    done
    if [[ -f "${TX_DIR}/old-manifest" ]]; then
        rtl8126_restore_path_atomic "${TX_DIR}/old-manifest" "$manifest_actual" || rb=1
    else
        rm -f -- "$manifest_actual" || rb=1
    fi
    if [[ -f "${TX_DIR}/old-service-state" ]]; then
        rtl8126_restore_path_atomic "${TX_DIR}/old-service-state" "$service_state_actual" || rb=1
    else
        rm -f -- "$service_state_actual" || rb=1
    fi
    if [[ -f "${TX_DIR}/old-marker" ]]; then
        rtl8126_restore_path_atomic "${TX_DIR}/old-marker" "$marker_actual" || rb=1
    else
        rm -f -- "$marker_actual" || rb=1
    fi
    rtl8126_txn_restore_cc "$TX_DIR" || rb=1
    rtl8126_txn_restore_uninstall_runtime "$TX_DIR" || rb=1
    # Restore service state after the installed unit file has been restored.
    rtl8126_txn_restore_service "$TX_DIR" || rb=1
    systemctl daemon-reload >/dev/null 2>&1 || true
    return "$rb"
}

cleanup() {
    local rc=$?
    trap - EXIT INT TERM
    if [[ "$UNINSTALL_SUCCEEDED" -ne 1 ]]; then
        if [[ "$TXN_READY" -eq 1 ]]; then
            set +e
            echo "ERROR: uninstallation failed; rolling back changes" >&2
            if restore_uninstall_transaction; then
                echo "Rollback complete; pre-uninstall state restored." >&2
                rm -rf -- "$TX_DIR"
            else
                echo "ERROR: rollback incomplete; transaction snapshot retained at ${TX_DIR}" >&2
            fi
        elif [[ -n "${TX_DIR:-}" && -d "$TX_DIR" ]]; then
            # Snapshot creation failed before any pre-uninstall state changed.
            rm -rf -- "$TX_DIR" 2>/dev/null || true
        fi
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

backup_base_actual="$(actual "$BACKUP_BASE_REL")"
mkdir -p "$backup_base_actual"
if [[ -z "$ROOT_PREFIX" ]]; then
    chown root:root "$backup_base_actual" 2>/dev/null || true
fi
chmod 0700 "$backup_base_actual" 2>/dev/null || true

mkdir -p "$TX_DIR"
printf 'uninstall\n' > "${TX_DIR}/meta-tx-kind"
printf '%s\n' "$SERVICE_WAS_ENABLED" > "${TX_DIR}/meta-old-service-enabled"
printf '%s\n' "$SERVICE_WAS_ACTIVE" > "${TX_DIR}/meta-old-service-active"
printf '%s\n' "$OLD_CC" > "${TX_DIR}/meta-old-cc"
if [[ -f "$marker_actual" ]]; then
    cp -a "$marker_actual" "${TX_DIR}/old-marker"
fi
cp -a "$manifest_actual" "${TX_DIR}/old-manifest"
cp -a "$service_state_actual" "${TX_DIR}/old-service-state"
for i in "${!MANAGED_PATHS[@]}"; do
    dst_actual="$(actual "${MANAGED_PATHS[$i]}")"
    if [[ -e "$dst_actual" || -L "$dst_actual" ]]; then
        cp -a "$dst_actual" "${TX_DIR}/old_${i}"
    fi
done
if [[ "$HAVE_DEVICE" -eq 1 ]]; then
    printf '%s\n' "$PCI_DEV" > "${TX_DIR}/meta-uninstall-device"
    printf '%s\n' "$PRE_DRIVER" > "${TX_DIR}/meta-uninstall-driver"
    printf '%s\n' "$PRE_OVERRIDE" > "${TX_DIR}/meta-uninstall-override"
fi
if [[ "$QDISC_ACTION" == "restore" ]]; then
    printf '%s\n' "$IFACE" > "${TX_DIR}/meta-uninstall-qdisc-interface"
    printf 'desired\n' > "${TX_DIR}/meta-uninstall-qdisc-state"
fi
: > "${TX_DIR}/snapshot-complete"
TXN_READY=1

# --- destructive uninstall operations (transaction-protected) ----------------
if [[ "$QDISC_ACTION" == "restore" ]]; then
    if ! tc qdisc replace dev "$IFACE" parent 1:1 fq_codel \
        limit 10240 flows 1024 quantum 1514 target 5ms interval 100ms \
        memory_limit 32Mb ecn drop_batch 64 >/dev/null 2>&1; then
        die "could not restore default fq_codel on $IFACE; no installed files were removed"
    fi
    if ! rtl8126_qdisc_refresh tc "$IFACE" || ! rtl8126_qdisc_is_recoverable_mq1; then
        die "could not verify restored default fq_codel on $IFACE; no installed files were removed"
    fi
    echo "==> Restored fq_codel under the current mq 1: root"
fi

# Driver restoration preflight already passed; perform before file removal.
if [[ "$RESTORE_R8169" -eq 1 ]]; then
    echo "==> Restoring $PCI_DEV binding to r8169"
    if ! rtl8126_restore_r8169 "$PCI_DEV"; then
        die "could not restore r8169: $RTL8126_RESTORE_ERROR; no installed files were removed"
    fi
    echo "r8169 restored and driver_override cleared."
fi

# --- disable service before changing its files -------------------------------
echo "==> Disabling driver-bind service"
if ! systemctl disable --now rtl8126-bind.service >/dev/null 2>&1; then
    die "could not disable rtl8126-bind.service; no installed files were removed"
fi

# --- remove created files / restore replaced files ---------------------------
echo "==> Removing or restoring managed files"
SERVICE_STATUS=""
for i in "${!M_DEST[@]}"; do
    dst="${M_DEST[$i]}"
    dst_actual="$(actual "$dst")"
    [[ "$dst" == "/etc/systemd/system/rtl8126-bind.service" ]] && SERVICE_STATUS="${M_STATUS[$i]}"
    if [[ "${M_STATUS[$i]}" == "CREATED" ]]; then
        if ! rtl8126_test_fail_op uninstall_remove "$dst"; then
            die "could not remove $dst"
        fi
        if ! rm -f -- "$dst_actual"; then
            die "could not remove $dst"
        fi
    else
        backup_actual="$(actual "${M_BACKUP[$i]}")"
        if ! rtl8126_test_fail_op uninstall_restore "$dst"; then
            die "failed to restore $dst from ${M_BACKUP[$i]}"
        fi
        if ! rtl8126_restore_path_atomic "$backup_actual" "$dst_actual"; then
            die "failed to restore $dst from ${M_BACKUP[$i]}"
        fi
        echo "Restored $dst from ${M_BACKUP[$i]}"
    fi
done

systemctl daemon-reload >/dev/null 2>&1 || true

# Restore the pre-existing unit's recorded systemd state when the unit file
# was REPLACED. Created units were disabled/stopped above and are now gone.
if [[ "$SERVICE_STATUS" == "REPLACED" ]]; then
    mapfile -t SVC_STATE < "$service_state_actual"
    OLD_SVC_ENABLED="${SVC_STATE[0]:-}"
    OLD_SVC_ACTIVE="${SVC_STATE[1]:-}"
    echo "==> Restoring pre-existing unit enable/active state"
    if ! rtl8126_apply_service_state "$OLD_SVC_ENABLED" "$OLD_SVC_ACTIVE"; then
        die "could not restore pre-existing rtl8126-bind.service state"
    fi
fi

# --- restore CUBIC runtime ---------------------------------------------------
echo "==> Restoring CUBIC congestion control at runtime"
if [[ "$(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null || true)" != "cubic" ]]; then
    if ! sysctl -q -w net.ipv4.tcp_congestion_control=cubic; then
        die "failed to restore CUBIC"
    fi
fi

# --- commit completion marker ------------------------------------------------
mkdir -p "$(dirname -- "$manifest_actual")"
rm -f -- "$manifest_actual" "$service_state_actual"
: > "$marker_actual"
chmod 0600 "$marker_actual" 2>/dev/null || true
: > "${TX_DIR}/committed"
UNINSTALL_SUCCEEDED=1
rm -rf -- "$TX_DIR" || true

echo
echo "Uninstall complete. No modules were unloaded."
echo "Current congestion control: $(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null || true)"
echo "Backup copies remain under ${ROOT_PREFIX}${BACKUP_BASE_REL}."
echo "A reboot returns any remaining qdisc state to the normal default."
