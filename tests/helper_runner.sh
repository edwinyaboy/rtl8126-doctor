#!/usr/bin/env bash
# Test shim: source the real helper/common against a fixture sysfs and stub sysfs writes.
set -u

CASE_DIR="${CASE_DIR:?}"
export RTL8126_SYSFS_ROOT="${CASE_DIR}/sys"
export RTL8126_TEST_BIN="${FAKE_BIN:?}"
export RTL8126_COMMON="${REPO_DIR:?}/files/usr/local/lib/rtl8126/common.sh"
export PATH="${RTL8126_TEST_BIN}:${PATH}"

# shellcheck source=/dev/null
. "$RTL8126_COMMON"
# shellcheck source=/dev/null
. "${REPO_DIR}/files/usr/local/libexec/rtl8126-bind"

OPLOG="${CASE_DIR}/ops.log"
: > "$OPLOG"
op() { printf '%s\n' "$*" >> "$OPLOG"; }

rtl8126_sleep() { :; }

rtl8126_modprobe() {
    op "modprobe $*"
    if [[ "${FAIL_MODPROBE_N:-}" == "r8169" && "${1:-}" == "-n" && "${2:-}" == "r8169" ]]; then
        return 1
    fi
    if [[ -n "${FAIL_MODPROBE:-}" && "${1:-}" == "${FAIL_MODPROBE}" ]]; then
        return 1
    fi
    return 0
}

rtl8126_write_override() {
    local dev_dir="$1" value="$2"
    op "override ${value}"
    [[ "${FAIL_OVERRIDE:-}" == "$value" ]] && return 1
    printf '%s\n' "$value" > "${dev_dir}/driver_override"
}

rtl8126_clear_override() {
    local dev_dir="$1"
    op "clear_override"
    [[ "${FAIL_CLEAR:-}" == "1" ]] && return 1
    printf '\n' > "${dev_dir}/driver_override"
}

rtl8126_unbind_driver() {
    local driver="$1" dev="$2" dir link_target
    dir="${CASE_DIR}/sys/bus/pci/devices/${dev}"
    op "unbind ${driver}"
    [[ "${FAIL_UNBIND:-}" == "$driver" ]] && return 1
    rm -f "${dir}/driver"
    link_target="$(cat "${dir}/driver_override" 2>/dev/null || true)"
    if [[ -n "${AUTO_AFTER_UNBIND:-}" ]]; then
        if [[ "${AUTO_AFTER_UNBIND}" != "match_override" ]]; then
            link_target="${AUTO_AFTER_UNBIND}"
        fi
        if [[ -n "$link_target" ]]; then
            ln -s "${CASE_DIR}/sys/bus/pci/drivers/${link_target}" "${dir}/driver"
        fi
    fi
    return 0
}

rtl8126_bind_driver() {
    local driver="$1" dev="$2" dir
    dir="${CASE_DIR}/sys/bus/pci/devices/${dev}"
    op "bind ${driver}"
    [[ "${FAIL_BIND:-}" == "$driver" ]] && return 1
    ln -s "${CASE_DIR}/sys/bus/pci/drivers/${driver}" "${dir}/driver"
    return 0
}

rc=0
if [[ "${RUN_MODE:-helper}" == "restore" ]]; then
    rtl8126_restore_r8169 "${TARGET_DEV:?}" || rc=$?
else
    ( main ) || rc=$?
fi
printf '%s\n' "$rc" > "${CASE_DIR}/result.rc"
true
