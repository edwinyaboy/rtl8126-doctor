# shellcheck shell=bash
# Shared RTL8126 detection and PCI binding helpers.

RTL8126_SYSFS_ROOT="${RTL8126_SYSFS_ROOT:-/sys}"
RTL8126_SYSFS_ROOT="${RTL8126_SYSFS_ROOT%/}"
SYS_BUS_PCI_DEV="${RTL8126_SYSFS_ROOT}/bus/pci/devices"
SYS_BUS_PCI_DRV="${RTL8126_SYSFS_ROOT}/bus/pci/drivers"
SYS_CLASS_NET="${RTL8126_SYSFS_ROOT}/class/net"
RTL8126_MODPROBE="${RTL8126_TEST_BIN:+${RTL8126_TEST_BIN}/}modprobe"
if [ -z "${RTL8126_TEST_BIN:-}" ]; then
    RTL8126_MODPROBE="/sbin/modprobe"
    [ -x "$RTL8126_MODPROBE" ] || RTL8126_MODPROBE="/usr/sbin/modprobe"
    [ -x "$RTL8126_MODPROBE" ] || RTL8126_MODPROBE="/usr/bin/modprobe"
fi
RTL8126_POLL_TRIES="${RTL8126_POLL_TRIES:-40}"
RTL8126_SELECTION_ERROR=""
RTL8126_SELECTED_PCI=""
RTL8126_SELECTED_IFACE=""
RTL8126_SELECTED_DEV_DIR=""

RTL8126_PREFLIGHT_ERROR=""

# Validate the installed r8126 DKMS build/configuration against the tested
# driver contract. Shared by install.sh and rtl8126-doctor preflight so both
# enforce the same version, build flags and DKMS build-log evidence.
# shellcheck disable=SC2034  # RTL8126_PREFLIGHT_ERROR is consumed by callers.
rtl8126_validate_r8126_build() {
    local root_prefix="${1:-}" kver="${2:-}" build_log="" f ver
    root_prefix="${root_prefix%/}"
    [ "$root_prefix" = "/" ] && root_prefix=""
    RTL8126_PREFLIGHT_ERROR=""
    if ! modinfo r8126 >/dev/null 2>&1; then
        RTL8126_PREFLIGHT_ERROR="r8126 module is not installed."
        return 1
    fi
    if ! modinfo r8169 >/dev/null 2>&1; then
        RTL8126_PREFLIGHT_ERROR="r8169 recovery module is not installed."
        return 1
    fi
    ver="$(modinfo -F version r8126 2>/dev/null || true)"
    if [ "$ver" != "10.018.00" ]; then
        RTL8126_PREFLIGHT_ERROR="r8126 version is '${ver:-unknown}', tested version is 10.018.00."
        return 1
    fi
    if [ -z "$kver" ]; then
        RTL8126_PREFLIGHT_ERROR="running kernel release is unavailable."
        return 1
    fi
    for f in "$root_prefix/var/lib/dkms/r8126/10.018.00/$kver"/*/log/make.log; do
        if [ -f "$f" ]; then
            build_log="$f"
            break
        fi
    done
    if [ -z "$build_log" ]; then
        RTL8126_PREFLIGHT_ERROR="No DKMS build log found for r8126/10.018.00 on kernel $kver. Build r8126 for this kernel first."
        return 1
    fi
    if grep -Eq 'make(\[[0-9]+\])?: \*\*\*|(^|[[:space:]])Error [0-9]+' "$build_log"; then
        RTL8126_PREFLIGHT_ERROR="r8126 DKMS build for kernel $kver did not succeed (see $build_log)."
        return 1
    fi
    if ! grep -q -- '-DCONFIG_R8126_VLAN' "$build_log"; then
        RTL8126_PREFLIGHT_ERROR="r8126 build for $kver was not compiled with CONFIG_R8126_VLAN. See README Prerequisites and rebuild r8126 first."
        return 1
    fi
    if grep -q -- '-DENABLE_EEE' "$build_log"; then
        RTL8126_PREFLIGHT_ERROR="r8126 build for $kver includes ENABLE_EEE; the tested configuration omitted ENABLE_EEE. Use files/usr/src/r8126-10.018.00/dkms.conf and rebuild r8126 first."
        return 1
    fi
    return 0
}

rtl8126_module_vermagic_matches() {
    local module="$1" kver="$2" vermagic=""
    [ -n "$module" ] && [ -n "$kver" ] || return 1
    vermagic="$(modinfo -F vermagic "$module" 2>/dev/null | awk 'NR == 1 { print $1 }')"
    [ -n "$vermagic" ] && [ "$vermagic" = "$kver" ]
}

rtl8126_module_loadable_or_registered() {
    local module="$1" driver="$2"
    [ -n "$module" ] && [ -n "$driver" ] || return 1
    [ -e "${SYS_BUS_PCI_DRV}/${driver}/bind" ] && return 0
    rtl8126_modprobe -n "$module" >/dev/null 2>&1
}

rtl8126_sleep() {
    sleep "$1"
}

rtl8126_selection_fail() {
    RTL8126_SELECTION_ERROR="$*"
    return 1
}

rtl8126_path_in_sysfs() {
    local path="$1" root real_path
    [ -e "$path" ] || return 1
    real_path="$(readlink -f -- "$path" 2>/dev/null)" || return 1
    root="$(readlink -f -- "$RTL8126_SYSFS_ROOT" 2>/dev/null)" || return 1
    [ -n "$real_path" ] && [ -n "$root" ] || return 1
    [ "$real_path" = "$root" ] || [[ "$real_path" == "$root/"* ]]
}

rtl8126_bdf_valid() {
    [[ "$1" =~ ^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]$ ]]
}

rtl8126_iface_name_valid() {
    local name="$1"
    [ -n "$name" ] && [ "${#name}" -le 15 ] || return 1
    [ "$name" != "." ] && [ "$name" != ".." ] || return 1
    [[ "$name" =~ ^[A-Za-z0-9_.:-]+$ ]]
}

rtl8126_pci_ids() {
    local dev="$1" dir vendor device
    rtl8126_bdf_valid "$dev" || return 1
    dir="${SYS_BUS_PCI_DEV}/${dev}"
    rtl8126_path_in_sysfs "$dir" || return 1
    [ -r "${dir}/vendor" ] && [ -r "${dir}/device" ] || return 1
    vendor="$(tr '[:upper:]' '[:lower:]' < "${dir}/vendor" 2>/dev/null)" || return 1
    device="$(tr '[:upper:]' '[:lower:]' < "${dir}/device" 2>/dev/null)" || return 1
    printf '%s %s\n' "$vendor" "$device"
}

rtl8126_pci_matches() {
    local ids
    ids="$(rtl8126_pci_ids "$1" 2>/dev/null)" || return 1
    [ "$ids" = "0x10ec 0x8126" ]
}

rtl8126_list_pci() {
    local d dev
    [ -d "$SYS_BUS_PCI_DEV" ] || return 0
    for d in "${SYS_BUS_PCI_DEV}"/*; do
        [ -d "$d" ] || continue
        dev="${d##*/}"
        rtl8126_pci_matches "$dev" || continue
        printf '%s\n' "$dev"
    done
}

# Print the BDF owning an interface, using the canonical PCI device symlink.
rtl8126_iface_pci() {
    local iface="$1" net_dir net_real dev_link dev_real dev_dir dev
    rtl8126_iface_name_valid "$iface" || return 1
    net_dir="${SYS_CLASS_NET}/${iface}"
    rtl8126_path_in_sysfs "$net_dir" || return 1
    dev_link="${net_dir}/device"
    [ -e "$dev_link" ] || return 1
    net_real="$(readlink -f -- "$net_dir" 2>/dev/null)" || return 1
    dev_real="$(readlink -f -- "$dev_link" 2>/dev/null)" || return 1
    [ -n "$net_real" ] && [ -n "$dev_real" ] || return 1
    dev="$(basename -- "$dev_real")"
    rtl8126_bdf_valid "$dev" || return 1
    dev_dir="${SYS_BUS_PCI_DEV}/${dev}"
    rtl8126_path_in_sysfs "$dev_dir" || return 1
    [ "$(readlink -f -- "$dev_dir")" = "$dev_real" ] || return 1
    printf '%s\n' "$dev"
}

rtl8126_pci_interfaces() {
    local dev="$1" dir p iface owner
    rtl8126_pci_matches "$dev" || return 1
    dir="${SYS_BUS_PCI_DEV}/${dev}/net"
    [ -d "$dir" ] || return 0
    for p in "$dir"/*; do
        [ -e "$p" ] || continue
        iface="${p##*/}"
        rtl8126_iface_name_valid "$iface" || continue
        owner="$(rtl8126_iface_pci "$iface" 2>/dev/null)" || continue
        [ "$owner" = "$dev" ] || continue
        printf '%s\n' "$iface"
    done
}

# Select one RTL8126 PCI device and, when required, one interface.
# Arguments: pci_override iface_override require_interface(0|1)
# On success sets RTL8126_SELECTED_PCI, RTL8126_SELECTED_IFACE,
# RTL8126_SELECTED_DEV_DIR.
rtl8126_select_device() {
    local pci_override="${1:-}" iface_override="${2:-}" require_iface="${3:-1}"
    local -a devices=() ifaces=()
    local iface_pci_id="" iface=""

    RTL8126_SELECTION_ERROR=""
    RTL8126_SELECTED_PCI=""
    RTL8126_SELECTED_IFACE=""
    RTL8126_SELECTED_DEV_DIR=""

    [ -d "$SYS_BUS_PCI_DEV" ] || {
        rtl8126_selection_fail "PCI sysfs directory not found: $SYS_BUS_PCI_DEV"
        return 1
    }

    if [ -n "$pci_override" ]; then
        if ! rtl8126_bdf_valid "$pci_override"; then
            rtl8126_selection_fail "RTL8126_PCI_DEV is not a valid PCI BDF: $pci_override"
            return 1
        fi
        if ! rtl8126_pci_matches "$pci_override"; then
            rtl8126_selection_fail "RTL8126_PCI_DEV does not identify a Realtek RTL8126 (10ec:8126): $pci_override"
            return 1
        fi
        RTL8126_SELECTED_PCI="$pci_override"
    elif [ -n "$iface_override" ]; then
        if ! rtl8126_iface_name_valid "$iface_override"; then
            rtl8126_selection_fail "RTL8126_IFACE is not a valid interface name: $iface_override"
            return 1
        fi
        if ! iface_pci_id="$(rtl8126_iface_pci "$iface_override" 2>/dev/null)"; then
            rtl8126_selection_fail "RTL8126_IFACE does not resolve to a PCI network device: $iface_override"
            return 1
        fi
        if ! rtl8126_pci_matches "$iface_pci_id"; then
            rtl8126_selection_fail "RTL8126_IFACE belongs to a non-RTL8126 PCI device: $iface_override"
            return 1
        fi
        RTL8126_SELECTED_PCI="$iface_pci_id"
    else
        mapfile -t devices < <(rtl8126_list_pci)
        if [ "${#devices[@]}" -eq 0 ]; then
            rtl8126_selection_fail "No Realtek RTL8126 (10ec:8126) PCI device found"
            return 1
        fi
        if [ "${#devices[@]}" -gt 1 ]; then
            rtl8126_selection_fail "Multiple Realtek RTL8126 PCI devices found (${#devices[@]}); set RTL8126_PCI_DEV or RTL8126_IFACE"
            return 1
        fi
        RTL8126_SELECTED_PCI="${devices[0]}"
    fi

    if [ -n "$iface_override" ]; then
        iface_pci_id="$(rtl8126_iface_pci "$iface_override" 2>/dev/null)" || {
            rtl8126_selection_fail "RTL8126_IFACE does not resolve to a PCI network device: $iface_override"
            return 1
        }
        if [ "$iface_pci_id" != "$RTL8126_SELECTED_PCI" ]; then
            rtl8126_selection_fail "RTL8126_IFACE $iface_override belongs to $iface_pci_id, not selected device $RTL8126_SELECTED_PCI"
            return 1
        fi
        RTL8126_SELECTED_IFACE="$iface_override"
    else
        mapfile -t ifaces < <(rtl8126_pci_interfaces "$RTL8126_SELECTED_PCI")
        if [ "${#ifaces[@]}" -eq 1 ]; then
            # Public selector result consumed by install.sh, uninstall.sh, and rtl8126-bind.
            # shellcheck disable=SC2034
            RTL8126_SELECTED_IFACE="${ifaces[0]}"
        elif [ "${#ifaces[@]}" -gt 1 ]; then
            rtl8126_selection_fail "Multiple network interfaces found for $RTL8126_SELECTED_PCI; set RTL8126_IFACE"
            return 1
        elif [ "$require_iface" = "1" ]; then
            rtl8126_selection_fail "No network interface found for selected RTL8126 device $RTL8126_SELECTED_PCI"
            return 1
        fi
    fi

    # Public selector result consumed by install.sh, uninstall.sh, and rtl8126-bind.
    # shellcheck disable=SC2034
    RTL8126_SELECTED_DEV_DIR="${SYS_BUS_PCI_DEV}/${RTL8126_SELECTED_PCI}"
    return 0
}

rtl8126_driver_of() {
    local dev_dir="$1" link p drivers_real name
    link="${dev_dir}/driver"
    [ -L "$link" ] || return 1
    p="$(readlink -f -- "$link" 2>/dev/null)" || return 1
    rtl8126_path_in_sysfs "$p" || return 1
    drivers_real="$(readlink -f -- "$SYS_BUS_PCI_DRV" 2>/dev/null)" || return 1
    [ -n "$drivers_real" ] || return 1
    case "$p" in
        "${drivers_real}/"*) name="${p#"${drivers_real}/"}" ;;
        *) return 1 ;;
    esac
    [[ "$name" =~ ^[A-Za-z0-9_+-]+$ ]] || return 1
    printf '%s\n' "$name"
}

# Low-level mutation helpers are functions so fixture tests can intercept them.
rtl8126_modprobe() {
    "$RTL8126_MODPROBE" "$@"
}

rtl8126_test_hook() {
    [ -n "${RTL8126_TEST_MUTATION_HOOK:-}" ] || return 1
    "$RTL8126_TEST_MUTATION_HOOK" "$1" "$2" "$3"
}

# Test-only failure injection: op/target match makes the guarded operation fail.
rtl8126_test_fail_op() {
    local op="$1" target="${2:-}"
    [ -n "${RTL8126_TEST_FAIL_OP:-}" ] || return 0
    [ "$RTL8126_TEST_FAIL_OP" = "$op" ] || return 0
    [ -z "${RTL8126_TEST_FAIL_TARGET:-}" ] || [ "$RTL8126_TEST_FAIL_TARGET" = "$target" ] || return 0
    return 1
}

rtl8126_unbind_driver() {
    local driver="$1" dev="$2"
    if [ -n "${RTL8126_TEST_MUTATION_HOOK:-}" ]; then
        rtl8126_test_hook unbind "$driver" "$dev"
        return $?
    fi
    printf '%s\n' "$dev" > "${SYS_BUS_PCI_DRV}/${driver}/unbind"
}

rtl8126_bind_driver() {
    local driver="$1" dev="$2"
    if [ -n "${RTL8126_TEST_MUTATION_HOOK:-}" ]; then
        rtl8126_test_hook bind "$driver" "$dev"
        return $?
    fi
    printf '%s\n' "$dev" > "${SYS_BUS_PCI_DRV}/${driver}/bind"
}

rtl8126_write_override() {
    local dev_dir="$1" value="$2"
    if [ -n "${RTL8126_TEST_MUTATION_HOOK:-}" ]; then
        rtl8126_test_hook override "${dev_dir##*/}" "$value"
        return $?
    fi
    printf '%s\n' "$value" > "${dev_dir}/driver_override"
}

rtl8126_clear_override() {
    local dev_dir="$1"
    if [ -n "${RTL8126_TEST_MUTATION_HOOK:-}" ]; then
        rtl8126_test_hook clear "${dev_dir##*/}" ""
        return $?
    fi
    printf '\n' > "${dev_dir}/driver_override"
}

# Restore one existing saved path atomically, preserving mode/ownership.
rtl8126_restore_path_atomic() {
    local src="$1" dst="$2" tmp
    mkdir -p "$(dirname -- "$dst")" || return 1
    tmp="${dst}.rtl8126-restore.$$"
    rm -f -- "$tmp"
    cp -a -- "$src" "$tmp" || { rm -f -- "$tmp"; return 1; }
    mv -f -- "$tmp" "$dst"
}

# Validate a manifest backup path: inside the backup base, no traversal, and
# the canonical filesystem target remains inside the backup base.
rtl8126_backup_path_valid() {
    local rel="$1" base_rel="$2" root_prefix="$3" target base_real real
    case "$rel" in
        "$base_rel"/*) ;;
        *) return 1 ;;
    esac
    case "/$rel/" in
        *"/../"*|*"/./"*) return 1 ;;
    esac
    case "$rel" in
        *//*|*"/.."|*"/.") return 1 ;;
    esac
    target="${root_prefix}${rel}"
    [ -e "$target" ] || return 1
    base_real="$(readlink -f -- "${root_prefix}${base_rel}" 2>/dev/null)" || return 1
    real="$(readlink -f -- "$target" 2>/dev/null)" || return 1
    [ -n "$base_real" ] && [ -n "$real" ] || return 1
    [ "$real" = "$base_real" ] || [[ "$real" == "$base_real/"* ]]
}

rtl8126_sha_valid() {
    [[ "${1:-}" =~ ^[0-9a-f]{64}$ ]]
}

# Apply a recorded systemd unit enable/active state. Empty means unknown/skip.
rtl8126_apply_service_state() {
    local want_enabled="${1:-}" want_active="${2:-}" cur ok=0
    systemctl daemon-reload >/dev/null 2>&1 || true
    if [ -n "$want_enabled" ]; then
        cur="$(systemctl is-enabled rtl8126-bind.service 2>/dev/null || true)"
        if [ "$want_enabled" = "enabled" ]; then
            if [ "$cur" != "enabled" ]; then
                systemctl enable rtl8126-bind.service >/dev/null 2>&1 || ok=1
            fi
        else
            case "$cur" in
                enabled|enabled-runtime)
                    systemctl disable rtl8126-bind.service >/dev/null 2>&1 || ok=1
                    ;;
            esac
        fi
    fi
    if [ -n "$want_active" ]; then
        cur="$(systemctl is-active rtl8126-bind.service 2>/dev/null || true)"
        if [ "$want_active" = "active" ]; then
            if [ "$cur" != "active" ]; then
                systemctl start rtl8126-bind.service >/dev/null 2>&1 || ok=1
            fi
        else
            case "$cur" in
                active|activating|reloading)
                    systemctl stop rtl8126-bind.service >/dev/null 2>&1 || ok=1
                    ;;
            esac
        fi
    fi
    systemctl daemon-reload >/dev/null 2>&1 || true
    return "$ok"
}

rtl8126_txn_restore_service() {
    local tx="$1" want_enabled="" want_active=""
    [ -r "$tx/meta-old-service-enabled" ] && want_enabled="$(cat "$tx/meta-old-service-enabled" 2>/dev/null || true)"
    [ -r "$tx/meta-old-service-active" ] && want_active="$(cat "$tx/meta-old-service-active" 2>/dev/null || true)"
    [ -n "$want_enabled" ] || [ -n "$want_active" ] || return 0
    rtl8126_apply_service_state "$want_enabled" "$want_active"
}

rtl8126_txn_restore_cc() {
    local tx="$1" old_cc cur_cc
    [ -r "$tx/meta-old-cc" ] || return 0
    old_cc="$(cat "$tx/meta-old-cc" 2>/dev/null || true)"
    [ -n "$old_cc" ] || return 0
    cur_cc="$(sysctl -n net.ipv4.tcp_congestion_control 2>/dev/null || true)"
    [ "$cur_cc" = "$old_cc" ] && return 0
    sysctl -q -w "net.ipv4.tcp_congestion_control=${old_cc}" >/dev/null 2>&1
}

# Recover a transaction snapshot (install or uninstall) left incomplete.
rtl8126_recover_incomplete_transactions() {
    local root_prefix="$1" manifest_rel="$2" marker_rel="$3" backup_base_rel="$4"
    shift 4
    local -a managed=("$@")
    local backup_base="${root_prefix}${backup_base_rel}"
    local manifest="${root_prefix}${manifest_rel}"
    local marker="${root_prefix}${marker_rel}"
    local -a txdirs=()
    local d i dst ok tx_kind
    [ -d "$backup_base" ] || return 0
    shopt -s nullglob
    txdirs=("$backup_base"/tx-*)
    shopt -u nullglob
    for d in "${txdirs[@]}"; do
        [ -d "$d" ] && [ ! -L "$d" ] || continue
        if [ -e "$d/committed" ]; then
            rm -rf -- "$d" || return 1
            continue
        fi
        if [ ! -e "$d/snapshot-complete" ]; then
            # Interrupted during snapshot creation; no managed state changed.
            rm -rf -- "$d" || return 1
            continue
        fi
        tx_kind="install"
        if [ -e "$d/meta-tx-kind" ]; then
            tx_kind="$(cat "$d/meta-tx-kind" 2>/dev/null || true)"
            case "$tx_kind" in
                install|uninstall) ;;
                *)
                    printf 'ERROR: transaction %s has unknown kind; refusing to guess\n' "$d" >&2
                    return 1
                    ;;
            esac
        fi
        if [ "$tx_kind" = "uninstall" ]; then
            if [ ! -f "$d/old-manifest" ] || [ ! -f "$d/old-service-state" ]; then
                printf 'ERROR: interrupted uninstall transaction %s is missing required snapshot data; refusing to guess\n' "$d" >&2
                return 1
            fi
        fi
        printf 'Recovering interrupted %s transaction: %s\n' "$tx_kind" "$d" >&2
        ok=0
        # Install snapshots restore service state while the installed unit file
        # is still present. Uninstall snapshots restore files first so the
        # pre-uninstall unit file exists before its state is applied.
        if [ "$tx_kind" != "uninstall" ]; then
            rtl8126_txn_restore_service "$d" || ok=1
        fi
        if [ -f "$d/old-manifest" ]; then
            if rtl8126_test_fail_op recovery_restore "$manifest"; then
                rtl8126_restore_path_atomic "$d/old-manifest" "$manifest" || ok=1
            else
                ok=1
            fi
        else
            rm -f -- "$manifest" || ok=1
        fi
        if [ -f "$d/old-marker" ]; then
            if rtl8126_test_fail_op recovery_restore "$marker"; then
                rtl8126_restore_path_atomic "$d/old-marker" "$marker" || ok=1
            else
                ok=1
            fi
        else
            rm -f -- "$marker" || ok=1
        fi
        if [ -f "$d/old-service-state" ]; then
            if rtl8126_test_fail_op recovery_restore "${manifest%/*}/service-state"; then
                rtl8126_restore_path_atomic "$d/old-service-state" \
                    "${manifest%/*}/service-state" || ok=1
            else
                ok=1
            fi
        else
            rm -f -- "${manifest%/*}/service-state" || ok=1
        fi
        for i in "${!managed[@]}"; do
            dst="${root_prefix}${managed[$i]}"
            if [ -e "$d/old_$i" ] || [ -L "$d/old_$i" ]; then
                if rtl8126_test_fail_op recovery_restore "$dst"; then
                    rtl8126_restore_path_atomic "$d/old_$i" "$dst" || ok=1
                else
                    ok=1
                fi
            else
                rm -f -- "$dst" || ok=1
            fi
        done
        if [ "$tx_kind" = "uninstall" ]; then
            rtl8126_txn_restore_service "$d" || ok=1
        fi
        rtl8126_txn_restore_cc "$d" || ok=1
        if [ "$tx_kind" = "uninstall" ]; then
            rtl8126_txn_restore_uninstall_runtime "$d" || ok=1
        fi
        systemctl daemon-reload >/dev/null 2>&1 || true
        if [ "$ok" -eq 0 ]; then
            rm -rf -- "$d"
        else
            printf 'ERROR: could not fully recover transaction %s; snapshot retained\n' "$d" >&2
            return 1
        fi
    done
    return 0
}

# Parse `tc -s -d qdisc show dev <iface>` into RTL8126_QDISC_* variables.
# Returns nonzero only when tc itself fails.
rtl8126_qdisc_refresh() {
    local tc="$1" iface="$2" out parsed
    RTL8126_QDISC_ROOT_KIND="none"
    RTL8126_QDISC_ROOT_HANDLE="none"
    RTL8126_QDISC_LEAF_COUNT="0"
    RTL8126_QDISC_LEAF_KIND="none"
    RTL8126_QDISC_LEAF_HANDLE="none"
    RTL8126_QDISC_LEAF_PARENT="none"
    RTL8126_QDISC_LEAF_PARAMS=""
    if ! out="$("$tc" -s -d qdisc show dev "$iface" 2>/dev/null)"; then
        return 1
    fi
    parsed="$(
        printf '%s\n' "$out" | awk '
            $1 == "qdisc" && $4 == "root" {
                root_kind = $2
                root_handle = $3
            }
            $1 == "qdisc" && $4 != "root" {
                c++
                if (c == 1) {
                    kind = $2
                    handle = $3
                    parent = ""
                    start = 0
                    for (i = 4; i <= NF; i++) {
                        if ($i == "parent" && i + 1 <= NF) {
                            parent = $(i + 1)
                            start = i + 2
                            break
                        }
                    }
                    params = ""
                    for (j = start; j <= NF; j++) {
                        params = params (params == "" ? "" : " ") $j
                    }
                }
            }
            END {
                printf "%s|%s|%d|%s|%s|%s|%s\n", \
                    (root_kind ? root_kind : "none"), \
                    (root_handle ? root_handle : "none"), \
                    c + 0, \
                    (kind ? kind : "none"), \
                    (handle ? handle : "none"), \
                    (parent ? parent : "none"), \
                    params
            }
        '
    )" || return 1
    IFS='|' read -r RTL8126_QDISC_ROOT_KIND RTL8126_QDISC_ROOT_HANDLE \
        RTL8126_QDISC_LEAF_COUNT RTL8126_QDISC_LEAF_KIND \
        RTL8126_QDISC_LEAF_HANDLE RTL8126_QDISC_LEAF_PARENT \
        RTL8126_QDISC_LEAF_PARAMS <<< "$parsed"
    return 0
}

# Exact tested fq configuration. Reject maxrate, nopacing, ce_threshold,
# and any unknown/missing option.
rtl8126_fq_params_valid() {
    local params="$1" k i=0 j joined
    local -a t=()
    local -A kv=()
    read -r -a t <<< "$params"
    while [ "$i" -lt "${#t[@]}" ]; do
        k="${t[$i]}"
        case "$k" in
            limit|flow_limit|buckets|orphan_mask|bands|quantum|initial_quantum|low_rate_threshold|refill_delay|timer_slack|horizon|offload_horizon)
                [ $((i + 1)) -lt "${#t[@]}" ] || return 1
                kv["$k"]="${t[$((i + 1))]}"
                i=$((i + 2))
                ;;
            priomap)
                [ $((i + 16)) -lt "${#t[@]}" ] || return 1
                joined=""
                for ((j = i + 1; j <= i + 16; j++)); do
                    joined="${joined}${joined:+ }${t[$j]}"
                done
                kv["$k"]="$joined"
                i=$((i + 17))
                ;;
            weights)
                [ $((i + 3)) -lt "${#t[@]}" ] || return 1
                joined=""
                for ((j = i + 1; j <= i + 3; j++)); do
                    joined="${joined}${joined:+ }${t[$j]}"
                done
                kv["$k"]="$joined"
                i=$((i + 4))
                ;;
            horizon_drop)
                kv["$k"]=1
                i=$((i + 1))
                ;;
            *)
                return 1
                ;;
        esac
    done
    [ "${kv[priomap]:-}" = "1 2 2 2 1 2 0 0 1 1 1 1 1 1 1 1" ] || return 1
    [ "${kv[weights]:-}" = "589824 196608 65536" ] || return 1
    [ "${kv[limit]:-}" = "10000p" ] || return 1
    [ "${kv[flow_limit]:-}" = "100p" ] || return 1
    [ "${kv[buckets]:-}" = "1024" ] || return 1
    [ "${kv[orphan_mask]:-}" = "1023" ] || return 1
    [ "${kv[bands]:-}" = "3" ] || return 1
    [ "${kv[quantum]:-}" = "3028b" ] || return 1
    [ "${kv[initial_quantum]:-}" = "15140b" ] || return 1
    [ "${kv[low_rate_threshold]:-}" = "550Kbit" ] || return 1
    [ "${kv[refill_delay]:-}" = "40ms" ] || return 1
    [ "${kv[timer_slack]:-}" = "10us" ] || return 1
    [ "${kv[horizon]:-}" = "10s" ] || return 1
    [ "${kv[horizon_drop]:-}" = "1" ] || return 1
    [ "${kv[offload_horizon]:-}" = "0us" ] || return 1
    return 0
}

rtl8126_fq_codel_params_valid() {
    local params="$1" k i=0
    local -a t=()
    local -A kv=()
    read -r -a t <<< "$params"
    while [ "$i" -lt "${#t[@]}" ]; do
        k="${t[$i]}"
        case "$k" in
            limit|flows|quantum|target|interval|memory_limit|drop_batch)
                [ $((i + 1)) -lt "${#t[@]}" ] || return 1
                kv["$k"]="${t[$((i + 1))]}"
                i=$((i + 2))
                ;;
            ecn)
                kv["$k"]=1
                i=$((i + 1))
                ;;
            *)
                return 1
                ;;
        esac
    done
    [ "${kv[limit]:-}" = "10240p" ] || return 1
    [ "${kv[flows]:-}" = "1024" ] || return 1
    [ "${kv[quantum]:-}" = "1514" ] || return 1
    [ "${kv[target]:-}" = "5ms" ] || return 1
    [ "${kv[interval]:-}" = "100ms" ] || return 1
    [ "${kv[memory_limit]:-}" = "32Mb" ] || return 1
    [ "${kv[ecn]:-}" = "1" ] || return 1
    [ "${kv[drop_batch]:-}" = "64" ] || return 1
    return 0
}

# Convert validated captured fq_codel display parameters (from tc qdisc show/
# common.sh parsing) into tc qdisc add/replace arguments.  iproute2 displays
# packet limits with a trailing "p" (limit 10240p) but expects the integer
# argument form (limit 10240).  Only this parameter-aware conversion is done;
# all other validated parameters are preserved unchanged.
rtl8126_fq_codel_restore_params() {
    local params="$1" k i=0
    local -a t=() out=()
    local -A seen=()
    rtl8126_fq_codel_params_valid "$params" || return 1
    read -r -a t <<< "$params"
    while [ "$i" -lt "${#t[@]}" ]; do
        k="${t[$i]}"
        case "$k" in
            limit)
                [ "${t[$((i + 1))]:-}" = "10240p" ] || return 1
                [ -z "${seen[$k]:-}" ] || return 1
                seen["$k"]=1
                out+=("limit" "10240")
                i=$((i + 2))
                ;;
            flows|quantum|target|interval|memory_limit|drop_batch)
                [ $((i + 1)) -lt "${#t[@]}" ] || return 1
                [ -z "${seen[$k]:-}" ] || return 1
                seen["$k"]=1
                out+=("$k" "${t[$((i + 1))]}")
                i=$((i + 2))
                ;;
            ecn)
                [ -z "${seen[$k]:-}" ] || return 1
                seen["$k"]=1
                out+=("ecn")
                i=$((i + 1))
                ;;
            *)
                return 1
                ;;
        esac
    done
    for k in limit flows quantum target interval memory_limit ecn drop_batch; do
        [ -n "${seen[$k]:-}" ] || return 1
    done
    printf '%s\n' "${out[*]}"
    return 0
}

rtl8126_qdisc_is_desired() {
    [ "$RTL8126_QDISC_ROOT_KIND" = "mq" ] && [ "$RTL8126_QDISC_ROOT_HANDLE" = "1:" ] && \
    [ "$RTL8126_QDISC_LEAF_COUNT" = "1" ] && [ "$RTL8126_QDISC_LEAF_KIND" = "fq" ] && \
    [ "$RTL8126_QDISC_LEAF_HANDLE" = "8001:" ] && \
    [ "$RTL8126_QDISC_LEAF_PARENT" = "1:1" ] && \
    rtl8126_fq_params_valid "$RTL8126_QDISC_LEAF_PARAMS"
}

rtl8126_qdisc_is_normal_boot() {
    [ "$RTL8126_QDISC_ROOT_KIND" = "mq" ] && [ "$RTL8126_QDISC_ROOT_HANDLE" = "0:" ] && \
    [ "$RTL8126_QDISC_LEAF_COUNT" = "1" ] && \
    [ "$RTL8126_QDISC_LEAF_KIND" = "fq_codel" ] && \
    [ "$RTL8126_QDISC_LEAF_PARENT" = ":1" ] && \
    rtl8126_fq_codel_params_valid "$RTL8126_QDISC_LEAF_PARAMS"
}

rtl8126_qdisc_is_recoverable_mq1() {
    [ "$RTL8126_QDISC_ROOT_KIND" = "mq" ] && [ "$RTL8126_QDISC_ROOT_HANDLE" = "1:" ] && \
    [ "$RTL8126_QDISC_LEAF_COUNT" = "1" ] && \
    [ "$RTL8126_QDISC_LEAF_KIND" = "fq_codel" ] && \
    [ "$RTL8126_QDISC_LEAF_PARENT" = "1:1" ] && \
    rtl8126_fq_codel_params_valid "$RTL8126_QDISC_LEAF_PARAMS"
}

# Restore the exact desired mq 1: + fq 8001: pacing state from a validated
# mq 1: + fq_codel layout. Used for uninstall rollback/recovery only.
rtl8126_qdisc_restore_desired() {
    local iface="$1"
    rtl8126_iface_name_valid "$iface" || return 1
    rtl8126_qdisc_refresh tc "$iface" || return 1
    if rtl8126_qdisc_is_desired; then
        return 0
    fi
    rtl8126_qdisc_is_recoverable_mq1 || return 1
    if [ "$RTL8126_QDISC_LEAF_HANDLE" = "8001:" ]; then
        tc qdisc del dev "$iface" parent 1:1 >/dev/null 2>&1 || return 1
        tc qdisc add dev "$iface" parent 1:1 handle 8001: fq pacing >/dev/null 2>&1 || return 1
    else
        tc qdisc replace dev "$iface" parent 1:1 handle 8001: fq pacing >/dev/null 2>&1 || return 1
    fi
    rtl8126_qdisc_refresh tc "$iface" && rtl8126_qdisc_is_desired
}

# Restore preflight-only check: no module is loaded and no sysfs attribute is written.
rtl8126_check_restore_preconditions() {
    local dev="$1" dev_dir cur
    RTL8126_RESTORE_ERROR=""
    if ! rtl8126_bdf_valid "$dev" || ! rtl8126_pci_matches "$dev"; then
        rtl8126_selection_fail "not a valid RTL8126 PCI device: $dev"
        RTL8126_RESTORE_ERROR="$RTL8126_SELECTION_ERROR"
        return 1
    fi
    dev_dir="${SYS_BUS_PCI_DEV}/${dev}"
    cur="$(rtl8126_driver_of "$dev_dir" 2>/dev/null || true)"
    case "$cur" in
        r8126|r8169|"") ;;
        *)
            rtl8126_selection_fail "unexpected current driver '${cur}' on ${dev}"
            RTL8126_RESTORE_ERROR="$RTL8126_SELECTION_ERROR"
            return 1
            ;;
    esac
    if [ ! -e "${SYS_BUS_PCI_DRV}/r8169/bind" ]; then
        if ! rtl8126_modprobe -n r8169 >/dev/null 2>&1; then
            rtl8126_selection_fail "r8169 module is not available for recovery"
            RTL8126_RESTORE_ERROR="$RTL8126_SELECTION_ERROR"
            return 1
        fi
    fi
    return 0
}

# Restore one validated RTL8126 to r8169 without unloading modules.
# Order: validate -> check r8169 -> set override=r8169 -> unbind r8126 ->
# udev wait -> optional explicit bind -> verify -> clear override.
rtl8126_restore_r8169() {
    local dev="$1" dev_dir cur i
    RTL8126_RESTORE_ERROR=""
    rtl8126_check_restore_preconditions "$dev" || return 1
    dev_dir="${SYS_BUS_PCI_DEV}/${dev}"

    if ! rtl8126_modprobe r8169 >/dev/null 2>&1; then
        RTL8126_RESTORE_ERROR="could not load or verify the r8169 module"
        return 1
    fi
    if [ ! -e "${SYS_BUS_PCI_DRV}/r8169/bind" ]; then
        RTL8126_RESTORE_ERROR="r8169 driver is not registered after modprobe"
        return 1
    fi

    cur="$(rtl8126_driver_of "$dev_dir" 2>/dev/null || true)"
    case "$cur" in
        r8126|r8169|"") ;;
        *)
            RTL8126_RESTORE_ERROR="unexpected current driver '${cur}' on ${dev}"
            return 1
            ;;
    esac

    # Pin r8169 while r8126 still owns the device so an unbind cannot race
    # back to r8126 through udev.
    if ! rtl8126_write_override "$dev_dir" r8169; then
        RTL8126_RESTORE_ERROR="could not set driver_override=r8169"
        return 1
    fi

    if [ "$cur" = "r8126" ]; then
        if ! rtl8126_unbind_driver r8126 "$dev"; then
            RTL8126_RESTORE_ERROR="could not unbind ${dev} from r8126; driver_override left as r8169"
            return 1
        fi
        for ((i = 0; i < RTL8126_POLL_TRIES; i++)); do
            cur="$(rtl8126_driver_of "$dev_dir" 2>/dev/null || true)"
            [ -z "$cur" ] && break
            [ "$cur" = "r8169" ] && break
            rtl8126_sleep 0.25
        done
    fi

    cur="$(rtl8126_driver_of "$dev_dir" 2>/dev/null || true)"
    if [ -z "$cur" ]; then
        if ! rtl8126_bind_driver r8169 "$dev" >/dev/null 2>&1; then
            rtl8126_sleep 0.5
        fi
    elif [ "$cur" != "r8169" ]; then
        RTL8126_RESTORE_ERROR="unexpected driver '${cur}' replaced r8126; driver_override left as r8169"
        return 1
    fi

    for ((i = 0; i < RTL8126_POLL_TRIES; i++)); do
        cur="$(rtl8126_driver_of "$dev_dir" 2>/dev/null || true)"
        [ "$cur" = "r8169" ] && break
        rtl8126_sleep 0.25
    done
    if [ "$cur" != "r8169" ]; then
        RTL8126_RESTORE_ERROR="r8169 verification failed; driver_override left as r8169"
        return 1
    fi
    if ! rtl8126_clear_override "$dev_dir"; then
        RTL8126_RESTORE_ERROR="r8169 restored but driver_override could not be cleared"
        return 1
    fi
    return 0
}

# Restore a recorded pre-uninstall driver binding/override state.
# Refuses unsupported or unverifiable transitions rather than guessing.
rtl8126_restore_driver_state() {
    local dev="$1" want_driver="$2" want_override="$3"
    local dev_dir cur ov i
    RTL8126_RESTORE_ERROR=""
    if ! rtl8126_bdf_valid "$dev" || ! rtl8126_pci_matches "$dev"; then
        RTL8126_RESTORE_ERROR="not a valid RTL8126 PCI device: $dev"
        return 1
    fi
    dev_dir="${SYS_BUS_PCI_DEV}/${dev}"
    cur="$(rtl8126_driver_of "$dev_dir" 2>/dev/null || true)"
    ov="$(cat "${dev_dir}/driver_override" 2>/dev/null || true)"
    if [ "$cur" = "$want_driver" ] && [ "$ov" = "$want_override" ]; then
        return 0
    fi

    case "$want_driver" in
        r8126)
            case "$want_override" in
                ""|r8126) ;;
                *)
                    RTL8126_RESTORE_ERROR="unsupported pre-uninstall override for r8126"
                    return 1
                    ;;
            esac
            if [ ! -e "${SYS_BUS_PCI_DRV}/r8126/bind" ]; then
                if ! rtl8126_modprobe r8126 >/dev/null 2>&1; then
                    RTL8126_RESTORE_ERROR="could not load r8126 for binding rollback"
                    return 1
                fi
            fi
            if [ ! -e "${SYS_BUS_PCI_DRV}/r8126/bind" ]; then
                RTL8126_RESTORE_ERROR="r8126 driver is not registered for binding rollback"
                return 1
            fi
            cur="$(rtl8126_driver_of "$dev_dir" 2>/dev/null || true)"
            case "$cur" in
                r8126)
                    ;;
                r8169)
                    if ! rtl8126_write_override "$dev_dir" r8126; then
                        RTL8126_RESTORE_ERROR="could not set driver_override=r8126 for rollback"
                        return 1
                    fi
                    if ! rtl8126_unbind_driver r8169 "$dev"; then
                        RTL8126_RESTORE_ERROR="could not unbind r8169 during binding rollback"
                        return 1
                    fi
                    ;;
                "")
                    if ! rtl8126_write_override "$dev_dir" r8126; then
                        RTL8126_RESTORE_ERROR="could not set driver_override=r8126 for rollback"
                        return 1
                    fi
                    ;;
                *)
                    RTL8126_RESTORE_ERROR="unexpected driver '${cur}' during binding rollback"
                    return 1
                    ;;
            esac
            for ((i = 0; i < RTL8126_POLL_TRIES; i++)); do
                cur="$(rtl8126_driver_of "$dev_dir" 2>/dev/null || true)"
                [ -n "$cur" ] && break
                rtl8126_sleep 0.25
            done
            cur="$(rtl8126_driver_of "$dev_dir" 2>/dev/null || true)"
            if [ -z "$cur" ]; then
                if ! rtl8126_bind_driver r8126 "$dev" >/dev/null 2>&1; then
                    rtl8126_sleep 0.5
                fi
            elif [ "$cur" != "r8126" ]; then
                RTL8126_RESTORE_ERROR="unexpected driver '${cur}' during binding rollback"
                return 1
            fi
            for ((i = 0; i < RTL8126_POLL_TRIES; i++)); do
                cur="$(rtl8126_driver_of "$dev_dir" 2>/dev/null || true)"
                [ "$cur" = "r8126" ] && break
                rtl8126_sleep 0.25
            done
            if [ "$cur" != "r8126" ]; then
                RTL8126_RESTORE_ERROR="r8126 binding verification failed during rollback"
                return 1
            fi
            if [ "$want_override" = "r8126" ]; then
                if ! rtl8126_write_override "$dev_dir" r8126; then
                    RTL8126_RESTORE_ERROR="could not restore driver_override=r8126"
                    return 1
                fi
            else
                if ! rtl8126_clear_override "$dev_dir"; then
                    RTL8126_RESTORE_ERROR="could not restore cleared driver_override"
                    return 1
                fi
            fi
            ;;
        r8169)
            case "$want_override" in
                ""|r8169) ;;
                *)
                    RTL8126_RESTORE_ERROR="unsupported pre-uninstall override for r8169"
                    return 1
                    ;;
            esac
            if ! rtl8126_restore_r8169 "$dev"; then
                return 1
            fi
            if [ "$want_override" = "r8169" ]; then
                if ! rtl8126_write_override "$dev_dir" r8169; then
                    RTL8126_RESTORE_ERROR="could not restore driver_override=r8169"
                    return 1
                fi
            fi
            ;;
        "")
            if [ -n "$want_override" ]; then
                RTL8126_RESTORE_ERROR="unsupported pre-uninstall override for unbound device"
                return 1
            fi
            cur="$(rtl8126_driver_of "$dev_dir" 2>/dev/null || true)"
            if [ -n "$cur" ]; then
                case "$cur" in
                    r8126|r8169) ;;
                    *)
                        RTL8126_RESTORE_ERROR="unexpected driver '${cur}' during unbind rollback"
                        return 1
                        ;;
                esac
                if [ ! -e "${SYS_BUS_PCI_DRV}/${cur}/unbind" ]; then
                    RTL8126_RESTORE_ERROR="driver ${cur} cannot be unbound during rollback"
                    return 1
                fi
                if ! rtl8126_unbind_driver "$cur" "$dev"; then
                    RTL8126_RESTORE_ERROR="could not unbind ${cur} during rollback"
                    return 1
                fi
            fi
            if ! rtl8126_clear_override "$dev_dir"; then
                RTL8126_RESTORE_ERROR="could not restore cleared driver_override"
                return 1
            fi
            ;;
        *)
            RTL8126_RESTORE_ERROR="unsupported pre-uninstall driver '${want_driver}'"
            return 1
            ;;
    esac

    cur="$(rtl8126_driver_of "$dev_dir" 2>/dev/null || true)"
    ov="$(cat "${dev_dir}/driver_override" 2>/dev/null || true)"
    if [ "$cur" != "$want_driver" ] || [ "$ov" != "$want_override" ]; then
        # Public error consumed by uninstall.sh and rtl8126-bind.
        # shellcheck disable=SC2034
        RTL8126_RESTORE_ERROR="driver state verification failed for ${dev}"
        return 1
    fi
    return 0
}

# Restore uninstall-specific runtime state (validated qdisc/driver) from tx meta.
rtl8126_txn_restore_uninstall_runtime() {
    local tx="$1" qdisc_state="" iface="" dev="" iface_pci="" want_driver="" want_override=""
    local has_device=0
    if [ -e "$tx/meta-uninstall-device" ]; then
        has_device=1
        dev="$(cat "$tx/meta-uninstall-device" 2>/dev/null || true)"
    fi
    if [ -e "$tx/meta-uninstall-qdisc-state" ]; then
        qdisc_state="$(cat "$tx/meta-uninstall-qdisc-state" 2>/dev/null || true)"
        case "$qdisc_state" in
            desired)
                [ -r "$tx/meta-uninstall-qdisc-interface" ] || return 1
                iface="$(cat "$tx/meta-uninstall-qdisc-interface" 2>/dev/null || true)"
                rtl8126_iface_name_valid "$iface" || return 1
                if ! iface_pci="$(rtl8126_iface_pci "$iface" 2>/dev/null)" || \
                   ! rtl8126_pci_matches "$iface_pci"; then
                    return 1
                fi
                if [ "$has_device" -eq 1 ] && [ -n "$dev" ] && [ "$iface_pci" != "$dev" ]; then
                    return 1
                fi
                rtl8126_qdisc_restore_desired "$iface" || return 1
                ;;
            none)
                ;;
            *)
                return 1
                ;;
        esac
    fi
    if [ "$has_device" -eq 1 ] && [ -n "$dev" ]; then
        [ -r "$tx/meta-uninstall-driver" ] || return 1
        [ -r "$tx/meta-uninstall-override" ] || return 1
        want_driver="$(cat "$tx/meta-uninstall-driver" 2>/dev/null || true)"
        want_override="$(cat "$tx/meta-uninstall-override" 2>/dev/null || true)"
        rtl8126_restore_driver_state "$dev" "$want_driver" "$want_override" || return 1
    fi
    return 0
}
