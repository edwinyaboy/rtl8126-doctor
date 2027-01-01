#!/usr/bin/env bash
# Install the tested RTL8126 / r8126 + fq + BBR configuration.
# The RTL8126 PCI device and interface are auto-detected.
# Internal test hooks: RTL8126_ROOT_PREFIX, RTL8126_SYSFS_ROOT, RTL8126_TEST_BIN.

set -euo pipefail

usage() {
    cat <<'EOF'
Usage: sudo ./install.sh

Installs the persistent r8126 binding helper/service, NetworkManager fq
dispatcher, and BBR module/sysctl drop-ins for one Realtek RTL8126 device.

Options:
  -h, --help   Show this help and exit.

Optional overrides:
  RTL8126_PCI_DEV  PCI BDF of the RTL8126 (validated against 10ec:8126)
  RTL8126_IFACE    RTL8126 interface name (must belong to the selected device)
EOF
}

for arg in "$@"; do
    case "$arg" in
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
KVER=$(uname -r)

die() { echo "ERROR: $*" >&2; exit 1; }
warn() { echo "WARNING: $*" >&2; }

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
declare -a MANAGED_MODES=(0644 0755 0644 0755 0644 0644)
declare -a MANAGED_SOURCES=(
    "$FILES/usr/local/lib/rtl8126/common.sh"
    "$FILES/usr/local/libexec/rtl8126-bind"
    "$FILES/etc/systemd/system/rtl8126-bind.service"
    "$FILES/etc/NetworkManager/dispatcher.d/90-rtl8126-fq"
    "$FILES/etc/modules-load.d/tcp_bbr.conf"
    "$FILES/etc/sysctl.d/99-tcp-bbr.conf"
)
MANIFEST_REL="/var/lib/rtl8126-fix/manifest.tsv"
MARKER_REL="/var/lib/rtl8126-fix/uninstalled"
SERVICE_STATE_REL="/var/lib/rtl8126-fix/service-state"
BACKUP_BASE_REL="/var/backups/rtl8126-fix"

actual() { printf '%s%s\n' "$ROOT_PREFIX" "$1"; }
manifest_actual="$(actual "$MANIFEST_REL")"
marker_actual="$(actual "$MARKER_REL")"
service_state_actual="$(actual "$SERVICE_STATE_REL")"
manifest_tmp="${manifest_actual}.tmp.$$"
service_state_tmp="${service_state_actual}.tmp.$$"

# --- argument-independent prerequisites -------------------------------------
[[ -f "$FILES/usr/local/lib/rtl8126/common.sh" ]] || die "Repository files missing: $FILES"
for cmd in modinfo modprobe install systemctl sysctl tc ethtool nmcli logger \
           sha256sum stat readlink grep awk sed cp mv rm mkdir date basename dirname \
           uname find tr chmod chown; do
    command -v "$cmd" >/dev/null 2>&1 || die "required command not found: $cmd"
done

# Recover any transaction interrupted before its commit marker was written.
rtl8126_recover_incomplete_transactions "$ROOT_PREFIX" "$MANIFEST_REL" \
    "$MARKER_REL" "$BACKUP_BASE_REL" "${MANAGED_PATHS[@]}" || \
    die "could not recover an interrupted transaction; resolve the snapshot under ${ROOT_PREFIX}${BACKUP_BASE_REL} and retry"

modinfo sch_fq >/dev/null 2>&1 || die "sch_fq module is not available."
modinfo tcp_bbr >/dev/null 2>&1 || die "tcp_bbr module is not available."
if ! rtl8126_validate_r8126_build "$ROOT_PREFIX" "$KVER"; then
    die "$RTL8126_PREFLIGHT_ERROR"
fi

# --- hardware selection (validated before any write) ------------------------
if ! rtl8126_select_device "${RTL8126_PCI_DEV:-}" "${RTL8126_IFACE:-}" 1; then
    die "$RTL8126_SELECTION_ERROR"
fi
PCI_DEV="$RTL8126_SELECTED_PCI"
IFACE="$RTL8126_SELECTED_IFACE"
DEV_DIR="$RTL8126_SELECTED_DEV_DIR"

# --- preflight: conflicting boot-time selection ------------------------------
check_sysctl_conflicts() {
    local d f value logical
    for d in "$ROOT_PREFIX/etc/sysctl.d" "$ROOT_PREFIX/run/sysctl.d" \
             "$ROOT_PREFIX/usr/local/lib/sysctl.d" "$ROOT_PREFIX/usr/lib/sysctl.d" \
             "$ROOT_PREFIX/lib/sysctl.d"; do
        [[ -d "$d" ]] || continue
        while IFS= read -r -d '' f; do
            logical="${f#"$ROOT_PREFIX"}"
            [[ "$logical" == "/etc/sysctl.d/99-tcp-bbr.conf" ]] && continue
            if grep -Eq '^[[:space:]]*net\.ipv4\.tcp_congestion_control[[:space:]]*=' "$f"; then
                while IFS= read -r value; do
                    value="${value%%#*}"
                    value="${value#*=}"
                    value="${value#"${value%%[![:space:]]*}"}"
                    value="${value%"${value##*[![:space:]]}"}"
                    if [[ "$value" != "bbr" ]]; then
                        die "conflicting sysctl in $logical sets net.ipv4.tcp_congestion_control=${value}"
                    fi
                done < <(grep -E '^[[:space:]]*net\.ipv4\.tcp_congestion_control[[:space:]]*=' "$f")
            fi
        done < <(find "$d" -maxdepth 1 -type f -name '*.conf' -print0 2>/dev/null)
    done
    f="$ROOT_PREFIX/etc/sysctl.conf"
    if [[ -f "$f" ]] && \
       grep -Eq '^[[:space:]]*net\.ipv4\.tcp_congestion_control[[:space:]]*=' "$f"; then
        while IFS= read -r value; do
            value="${value%%#*}"
            value="${value#*=}"
            value="${value#"${value%%[![:space:]]*}"}"
            value="${value%"${value##*[![:space:]]}"}"
            [[ "$value" == "bbr" ]] || die "conflicting sysctl in /etc/sysctl.conf sets net.ipv4.tcp_congestion_control=${value}"
        done < <(grep -E '^[[:space:]]*net\.ipv4\.tcp_congestion_control[[:space:]]*=' "$f")
    fi
}

check_modprobe_conflicts() {
    local d f
    for d in "$ROOT_PREFIX/etc/modprobe.d" "$ROOT_PREFIX/run/modprobe.d" \
             "$ROOT_PREFIX/usr/local/lib/modprobe.d" "$ROOT_PREFIX/usr/lib/modprobe.d" \
             "$ROOT_PREFIX/lib/modprobe.d"; do
        [[ -d "$d" ]] || continue
        while IFS= read -r -d '' f; do
            if grep -Eq '^[[:space:]]*(blacklist[[:space:]]+tcp_bbr|install[[:space:]]+tcp_bbr[[:space:]]+)' "$f"; then
                die "conflicting modprobe rule in ${f#"$ROOT_PREFIX"} blocks or overrides tcp_bbr"
            fi
        done < <(find "$d" -maxdepth 1 -type f -name '*.conf' -print0 2>/dev/null)
    done
    if [[ -f "$ROOT_PREFIX/etc/modprobe.conf" ]]; then
        if grep -Eq '^[[:space:]]*(blacklist[[:space:]]+tcp_bbr|install[[:space:]]+tcp_bbr[[:space:]]+)' "$ROOT_PREFIX/etc/modprobe.conf"; then
            die "conflicting modprobe rule in /etc/modprobe.conf blocks or overrides tcp_bbr"
        fi
    fi
    CMDLINE_FILE="${RTL8126_CMDLINE_FILE:-/proc/cmdline}"
    if [[ -n "${RTL8126_CMDLINE_FILE:-}" || -z "$ROOT_PREFIX" ]] && [[ -r "$CMDLINE_FILE" ]]; then
        if ! CMDLINE_MODULES="$(tr ' ' '\n' < "$CMDLINE_FILE" | \
            sed -n 's/^module_blacklist=//p' | tr ',' '\n')"; then
            die "failed to inspect kernel command line: $CMDLINE_FILE"
        fi
        if grep -qx -- 'tcp_bbr' <<< "$CMDLINE_MODULES"; then
            die "kernel command line blacklists tcp_bbr"
        fi
    fi
}

check_sysctl_conflicts
check_modprobe_conflicts

# --- manifest preflight ------------------------------------------------------
declare -A OLD_STATUS=() OLD_BACKUP=() OLD_SHA=() IS_MANAGED=()
for p in "${MANAGED_PATHS[@]}"; do IS_MANAGED["$p"]=1; done

SERVICE_STATE_PRESERVE=0
if [[ -f "$manifest_actual" ]]; then
    [[ -f "$service_state_actual" ]] || \
        die "service state record is missing: $SERVICE_STATE_REL; refusing to overwrite"
    SERVICE_STATE_PRESERVE=1
    while IFS=$'\t' read -r st dst bkp sha; do
        [[ -z "$st" && -z "$dst" && -z "$bkp" && -z "$sha" ]] && continue
        case "$st" in CREATED|REPLACED) ;; *) die "malformed manifest status for '$dst'" ;; esac
        [[ -n "${IS_MANAGED[$dst]:-}" ]] || die "manifest contains unmanaged path: $dst"
        [[ -n "$bkp" && -n "$sha" ]] || die "malformed manifest entry for $dst"
        rtl8126_sha_valid "$sha" || die "malformed manifest sha256 for $dst"
        [[ -z "${OLD_STATUS[$dst]:-}" ]] || die "duplicate manifest entry for $dst"
        if [[ "$st" == "REPLACED" ]]; then
            rtl8126_backup_path_valid "$bkp" "$BACKUP_BASE_REL" "$ROOT_PREFIX" || \
                die "manifest backup path is invalid or missing for $dst: $bkp"
        fi
        OLD_STATUS["$dst"]="$st"
        OLD_BACKUP["$dst"]="$bkp"
        OLD_SHA["$dst"]="$sha"
    done < "$manifest_actual"
    for p in "${MANAGED_PATHS[@]}"; do
        [[ -n "${OLD_STATUS[$p]:-}" ]] || \
            die "installation manifest is missing an entry for $p; refusing to overwrite"
    done
fi

STAMP="$(date +%Y%m%d-%H%M%S)-$$"
BACKUP_ROOT_REL="${BACKUP_BASE_REL}/${STAMP}"
declare -A NEW_STATUS=() NEW_BACKUP=() NEW_SHA=() NEED_BACKUP=()
for i in "${!MANAGED_PATHS[@]}"; do
    dst="${MANAGED_PATHS[$i]}"
    src="${MANAGED_SOURCES[$i]}"
    dst_actual="$(actual "$dst")"
    [[ -f "$src" ]] || die "missing source file: $src"
    src_sha="$(sha256sum "$src" | awk '{print $1}')"
    if [[ -n "${OLD_STATUS[$dst]:-}" ]]; then
        old_st="${OLD_STATUS[$dst]}"
        old_backup="${OLD_BACKUP[$dst]}"
        if [[ -e "$dst_actual" || -L "$dst_actual" ]]; then
            [[ -f "$dst_actual" && ! -L "$dst_actual" ]] || \
                die "managed path is not a regular file: $dst; refusing to overwrite"
            cur_sha="$(sha256sum "$dst_actual" | awk '{print $1}')"
            [[ "$cur_sha" == "${OLD_SHA[$dst]}" ]] || \
                die "managed file was modified after installation: $dst; refusing to overwrite"
        else
            if [[ "$old_st" == "REPLACED" ]]; then
                die "managed replaced file is missing: $dst; restore it or resolve ${manifest_actual} before reinstalling"
            fi
        fi
        NEW_STATUS["$dst"]="$old_st"
        NEW_BACKUP["$dst"]="$old_backup"
        NEW_SHA["$dst"]="$src_sha"
    elif [[ -e "$dst_actual" ]]; then
        NEW_STATUS["$dst"]="REPLACED"
        NEW_BACKUP["$dst"]="${BACKUP_ROOT_REL}/files${dst}"
        NEW_SHA["$dst"]="$src_sha"
        NEED_BACKUP["$dst"]=1
    else
        NEW_STATUS["$dst"]="CREATED"
        NEW_BACKUP["$dst"]="-"
        NEW_SHA["$dst"]="$src_sha"
    fi
done

# --- runtime/service pre-state ----------------------------------------------
OLD_CC="$(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null || true)"
SERVICE_WAS_ENABLED="$(systemctl is-enabled rtl8126-bind.service 2>/dev/null || true)"
SERVICE_WAS_ACTIVE="$(systemctl is-active rtl8126-bind.service 2>/dev/null || true)"
SERVICE_MAY_CHANGE=0
TXN_READY=0
INSTALL_SUCCEEDED=0
TX_DIR="$(actual "${BACKUP_BASE_REL}/tx-${STAMP}")"

cleanup() {
    local rc=$? rb=0 i dst_actual
    trap - EXIT INT TERM
    if [[ "$INSTALL_SUCCEEDED" -ne 1 && "$TXN_READY" -eq 1 ]]; then
        set +e
        echo "ERROR: installation failed; rolling back changes" >&2
        rm -f "$manifest_tmp" "$service_state_tmp" || rb=1
        if [[ "$SERVICE_MAY_CHANGE" -eq 1 ]]; then
            rtl8126_txn_restore_service "$TX_DIR" || rb=1
        fi
        for i in "${!MANAGED_PATHS[@]}"; do
            dst_actual="$(actual "${MANAGED_PATHS[$i]}")"
            if [[ -f "${TX_DIR}/old_${i}" || -L "${TX_DIR}/old_${i}" ]]; then
                rtl8126_restore_path_atomic "${TX_DIR}/old_${i}" "$dst_actual" || rb=1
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
        systemctl daemon-reload >/dev/null 2>&1 || true
        if [[ "$rb" -eq 0 ]]; then
            rm -rf -- "$TX_DIR"
            echo "Rollback complete. Backup copies under ${ROOT_PREFIX}${BACKUP_BASE_REL} remain." >&2
        else
            echo "ERROR: rollback incomplete; transaction snapshot retained at ${TX_DIR}" >&2
        fi
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

owner_args=()
if [[ -z "$ROOT_PREFIX" ]]; then
    owner_args=(-o root -g root)
fi

# --- transaction snapshot ----------------------------------------------------
backup_base_actual="$(actual "$BACKUP_BASE_REL")"
mkdir -p "$backup_base_actual"
if [[ -z "$ROOT_PREFIX" ]]; then
    chown root:root "$backup_base_actual" 2>/dev/null || true
fi
chmod 0700 "$backup_base_actual" 2>/dev/null || true

mkdir -p "$TX_DIR"
printf '%s\n' "$SERVICE_WAS_ENABLED" > "${TX_DIR}/meta-old-service-enabled"
printf '%s\n' "$SERVICE_WAS_ACTIVE" > "${TX_DIR}/meta-old-service-active"
printf '%s\n' "$OLD_CC" > "${TX_DIR}/meta-old-cc"
if [[ -f "$marker_actual" ]]; then
    cp -a "$marker_actual" "${TX_DIR}/old-marker"
fi
if [[ -f "$service_state_actual" ]]; then
    cp -a "$service_state_actual" "${TX_DIR}/old-service-state"
fi
if [[ -f "$manifest_actual" ]]; then
    cp -a "$manifest_actual" "${TX_DIR}/old-manifest"
fi
for i in "${!MANAGED_PATHS[@]}"; do
    dst_actual="$(actual "${MANAGED_PATHS[$i]}")"
    if [[ -e "$dst_actual" || -L "$dst_actual" ]]; then
        cp -a "$dst_actual" "${TX_DIR}/old_${i}"
    fi
done
: > "${TX_DIR}/snapshot-complete"
TXN_READY=1

# --- runtime BBR activation ------------------------------------------------
modprobe tcp_bbr || die "modprobe tcp_bbr failed"
if [[ "$OLD_CC" != "bbr" ]]; then
    sysctl -q -w net.ipv4.tcp_congestion_control=bbr || die "failed to activate BBR; no files were installed"
fi

# --- backups and file installation ------------------------------------------
echo "==> Installing persistent files"
for i in "${!MANAGED_PATHS[@]}"; do
    dst="${MANAGED_PATHS[$i]}"
    src="${MANAGED_SOURCES[$i]}"
    dst_actual="$(actual "$dst")"
    if [[ -n "${NEED_BACKUP[$dst]:-}" ]]; then
        backup_actual="$(actual "${NEW_BACKUP[$dst]}")"
        backup_root_actual="$(actual "$BACKUP_ROOT_REL")"
        mkdir -p "$(dirname -- "$backup_actual")"
        chmod 0700 "$backup_root_actual" 2>/dev/null || true
        cp -a "$dst_actual" "$backup_actual"
        echo "Backed up existing $dst -> ${NEW_BACKUP[$dst]}"
    fi
    install -D "${owner_args[@]}" -m "${MANAGED_MODES[$i]}" "$src" "$dst_actual"
done

# --- manifest (atomic replace) ---------------------------------------------
mkdir -p "$(dirname -- "$manifest_actual")"
[[ -z "$ROOT_PREFIX" ]] && chown root:root "$(dirname -- "$manifest_actual")" 2>/dev/null || true
chmod 0700 "$(dirname -- "$manifest_actual")" 2>/dev/null || true
: > "$manifest_tmp"
chmod 0600 "$manifest_tmp"
for dst in "${MANAGED_PATHS[@]}"; do
    printf '%s\t%s\t%s\t%s\n' \
        "${NEW_STATUS[$dst]}" "$dst" "${NEW_BACKUP[$dst]}" "${NEW_SHA[$dst]}" >> "$manifest_tmp"
done

# --- service/runtime validation --------------------------------------------
echo "==> Enabling boot-time driver binding service"
SERVICE_MAY_CHANGE=1
systemctl daemon-reload || die "systemctl daemon-reload failed"
systemctl enable rtl8126-bind.service || die "failed to enable rtl8126-bind.service"

CUR=""
if [[ -L "$DEV_DIR/driver" ]]; then
    CUR="$(rtl8126_driver_of "$DEV_DIR" 2>/dev/null || true)"
fi

if [[ "$CUR" == "r8126" ]]; then
    echo "==> $PCI_DEV already uses r8126; validating the boot service and qdisc dispatcher now"
    systemctl restart rtl8126-bind.service || die "rtl8126-bind.service failed validation"
    NMCLI_STATE=""
    if NMCLI_STATE="$(nmcli -t -f DEVICE,STATE device 2>/dev/null)"; then
        if grep -qx -- "${IFACE}:connected" <<< "$NMCLI_STATE"; then
            RTL8126_COMMON="$(actual "/usr/local/lib/rtl8126/common.sh")" \
                "$(actual "/etc/NetworkManager/dispatcher.d/90-rtl8126-fq")" "$IFACE" up || \
                warn "qdisc dispatcher returned nonzero; it will retry on the next interface up event"
        else
            echo "NOTE: $IFACE is not currently connected; the dispatcher will run on its next up event."
        fi
    else
        echo "NOTE: could not query NetworkManager device state; the dispatcher will run on $IFACE's next up event."
    fi
else
    echo "==> Current driver for $PCI_DEV is '${CUR:-none}'. The service is enabled for next boot."
    echo "    To perform the switch now (brief Ethernet interruption), ensure local/Wi-Fi access and run:"
    echo "    sudo systemctl start rtl8126-bind.service"
fi

if [[ "$SERVICE_STATE_PRESERVE" -eq 0 ]]; then
    : > "$service_state_tmp"
    chmod 0600 "$service_state_tmp"
    printf '%s\n%s\n' "$SERVICE_WAS_ENABLED" "$SERVICE_WAS_ACTIVE" > "$service_state_tmp"
    mv -f "$service_state_tmp" "$service_state_actual"
fi
mv -f "$manifest_tmp" "$manifest_actual"
rm -f "$marker_actual"
: > "${TX_DIR}/committed"
INSTALL_SUCCEEDED=1
rm -rf -- "$TX_DIR"

echo
echo "Installation complete. No reboot was performed."
echo "Selected device: $PCI_DEV ($IFACE)"
echo "Congestion control now: $(sysctl -n net.ipv4.tcp_congestion_control)"
echo "Service enabled: $(systemctl is-enabled rtl8126-bind.service 2>/dev/null || true)"
echo "Manifest: $manifest_actual"
echo "Review README.md for rollback and post-reboot verification."
