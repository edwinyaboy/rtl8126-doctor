#!/usr/bin/env bash
# Fixture-only regression suite. Never touches the live system's /sys or /etc.
set -uo pipefail

REPO_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
COMMON="$REPO_DIR/files/usr/local/lib/rtl8126/common.sh"
DISPATCHER="$REPO_DIR/files/etc/NetworkManager/dispatcher.d/90-rtl8126-fq"
BASE=$(mktemp -d "${TMPDIR:-/tmp}/rtl8126-tests.XXXXXX")
BIN="$BASE/fakebin"
PASS=0
FAIL=0
FAILED_NAMES=()

cleanup_base() { rm -rf "$BASE"; }
trap cleanup_base EXIT

# ---------------------------------------------------------------------------
# fake command stubs
# ---------------------------------------------------------------------------
mkdir -p "$BIN"
cat > "$BIN/modinfo" <<'EOF'
#!/usr/bin/env bash
printf 'modinfo %s\n' "$*" >> "${FAKE_LOG:-/dev/null}"
case "$*" in
    "-F version r8126") echo "10.018.00"; exit 0 ;;
    "-F filename r8169") echo "/lib/modules/fake/r8169.ko"; exit 0 ;;
    "-F filename r8126") echo "/lib/modules/fake/r8126.ko"; exit 0 ;;
esac
exit 0
EOF
cat > "$BIN/modprobe" <<'EOF'
#!/usr/bin/env bash
printf 'modprobe %s\n' "$*" >> "${FAKE_LOG:-/dev/null}"
if [[ "${1:-}" == "-n" ]]; then
    [[ "${FAKE_MODPROBE_N_FAIL:-}" == "${2:-}" ]] && exit 1
    exit 0
fi
[[ -n "${FAKE_MODPROBE_FAIL:-}" && "${1:-}" == "$FAKE_MODPROBE_FAIL" ]] && exit 1
exit 0
EOF
cat > "$BIN/systemctl" <<'EOF'
#!/usr/bin/env bash
printf 'systemctl %s\n' "$*" >> "${FAKE_LOG:-/dev/null}"
if [[ -n "${FAKE_SYSTEMCTL_FAIL:-}" && "${1:-}" == "$FAKE_SYSTEMCTL_FAIL" ]]; then
    exit 1
fi
case "${1:-}" in
    is-enabled)
        if [[ -f "${FAKE_STATE:?}/systemd_enabled" ]]; then
            echo enabled
            exit 0
        fi
        echo disabled
        exit 1
        ;;
    is-active)
        if [[ -f "${FAKE_STATE:?}/systemd_active" ]]; then
            echo active
            exit 0
        fi
        echo inactive
        exit 3
        ;;
    enable) touch "${FAKE_STATE:?}/systemd_enabled" ;;
    disable)
        rm -f "${FAKE_STATE:?}/systemd_enabled"
        if [[ " $* " == *" --now "* ]]; then
            rm -f "${FAKE_STATE:?}/systemd_active"
        fi
        ;;
    start|restart|reload-or-restart) touch "${FAKE_STATE:?}/systemd_active" ;;
    stop|disable-now) rm -f "${FAKE_STATE:?}/systemd_active" ;;
esac
exit 0
EOF
cat > "$BIN/sysctl" <<'EOF'
#!/usr/bin/env bash
printf 'sysctl %s\n' "$*" >> "${FAKE_LOG:-/dev/null}"
quiet=0
assignment=""
while (($#)); do
    case "$1" in
        -q) quiet=1 ;;
        -w) ;;
        -n) ;;
        -*) ;;
        *) assignment="$1" ;;
    esac
    shift
done
key="${assignment%%=*}"
if [[ -n "$assignment" && "$assignment" == *=* ]]; then
    value="${assignment#*=}"
    if [[ "$key" == "net.ipv4.tcp_congestion_control" ]]; then
        [[ "${FAKE_SYSCTL_FAIL:-}" == "$value" ]] && exit 1
        printf '%s\n' "$value" > "${FAKE_STATE:?}/cc"
    fi
elif [[ "$key" == "net.ipv4.tcp_congestion_control" ]]; then
    cat "${FAKE_STATE:?}/cc" 2>/dev/null || echo cubic
fi
exit 0
EOF
cat > "$BIN/nmcli" <<'EOF'
#!/usr/bin/env bash
if [[ -n "${FAKE_NMCLI_FAIL:-}" ]]; then
    echo "fake nmcli failure" >&2
    exit 1
fi
if [[ "${FAKE_NM_CONNECTED:-0}" == "1" ]]; then
    printf '%s:connected\n' "${FAKE_IFACE:-iface}"
    if [[ "${FAKE_NMCLI_FLOOD:-0}" == "1" ]]; then
        for ((i = 0; i < 6000; i++)); do
            printf 'other%d:disconnected\n' "$i"
        done
    fi
else
    printf '%s:disconnected\n' "${FAKE_IFACE:-iface}"
fi
exit 0
EOF
cat > "$BIN/tr" <<'EOF'
#!/usr/bin/env bash
if [[ "${FAKE_TR_FAIL:-}" == "comma" && "${1:-}" == "," ]]; then
    echo "fake tr failure" >&2
    exit 1
fi
exec /usr/bin/tr "$@"
EOF
cat > "$BIN/logger" <<'EOF'
#!/usr/bin/env bash
printf 'logger %s\n' "$*" >> "${FAKE_LOG:-/dev/null}"
exit 0
EOF
cat > "$BIN/ethtool" <<'EOF'
#!/usr/bin/env bash
printf 'ethtool %s\n' "$*" >> "${FAKE_LOG:-/dev/null}"
if [[ "${1:-}" == "-l" ]]; then
    cat <<EOT
Channel parameters for ${FAKE_IFACE:-iface}:
Current hardware settings:
RX:             1
TX:             ${FAKE_TX_QUEUES:-1}
Other:          n/a
Combined:       n/a
EOT
fi
exit 0
EOF
cat > "$BIN/tc" <<EOF
#!/usr/bin/env bash
exec python3 "$REPO_DIR/tests/fake_tc.py" "\$@"
EOF
chmod 0755 "$BIN"/*

# ---------------------------------------------------------------------------
# assertions / fixtures
# ---------------------------------------------------------------------------
fail() { echo "ASSERTION FAILED: $*" >&2; return 1; }
assert_eq() { [[ "$1" == "$2" ]] || { fail "expected '$2', got '$1' ($3)"; return 1; }; }
assert_contains() { [[ "$1" == *"$2"* ]] || { fail "missing '$2' in $3: $1"; return 1; }; }
assert_not_contains() { [[ "$1" != *"$2"* ]] || { fail "unexpected '$2' in $3: $1"; return 1; }; }
assert_file() { [[ -e "$1" ]] || { fail "missing file $1"; return 1; }; }
assert_no_file() { [[ ! -e "$1" ]] || { fail "unexpected file $1"; return 1; }; }
assert_no_grep() { ! grep -qF -- "$2" "$1" 2>/dev/null || { fail "unexpected '$2' in $1"; return 1; }; }

new_case() {
    CASE="$BASE/case"
    rm -rf "$CASE"
    mkdir -p "$CASE/root" "$CASE/state" "$CASE/sys/bus/pci/devices" \
        "$CASE/sys/bus/pci/drivers/r8126" "$CASE/sys/bus/pci/drivers/r8169" \
        "$CASE/sys/class/net" "$CASE/root/etc/sysctl.d" \
        "$CASE/root/etc/modules-load.d"
    : > "$CASE/sys/bus/pci/drivers/r8126/bind"
    : > "$CASE/sys/bus/pci/drivers/r8169/bind"
    : > "$CASE/log"
    : > "$CASE/tc.log"
    : > "$CASE/qdisc"
    echo cubic > "$CASE/state/cc"
    mkdir -p "$CASE/root/var/lib/dkms/r8126/10.018.00/$(uname -r)/x86_64/log"
    printf '%s\n' \
        "make EXTRA_CFLAGS='-DCONFIG_SOC_LAN -DCONFIG_R8126_VLAN -DENABLE_FIBER_SUPPORT'" \
        > "$CASE/root/var/lib/dkms/r8126/10.018.00/$(uname -r)/x86_64/log/make.log"
    CASE_IFACE="renamed0"
    TEST_PCI_DEV=""
    TEST_IFACE=""
    : > "$CASE/ops.log"
}

add_pci() {
    local dev="$1" vendor="$2" device="$3" driver="${4:-}" iface="${5:-}"
    local dir="$CASE/sys/bus/pci/devices/$dev"
    mkdir -p "$dir/net"
    printf '%s\n' "$vendor" > "$dir/vendor"
    printf '%s\n' "$device" > "$dir/device"
    : > "$dir/driver_override"
    if [[ -n "$iface" ]]; then
        mkdir -p "$dir/net/$iface" "$CASE/sys/class/net/$iface"
        ln -sfn "$dir" "$CASE/sys/class/net/$iface/device"
    fi
    if [[ -n "$driver" ]]; then
        mkdir -p "$CASE/sys/bus/pci/drivers/$driver"
        ln -sfn "$CASE/sys/bus/pci/drivers/$driver" "$dir/driver"
    fi
}
add_rtl() { add_pci "$1" 0x10ec 0x8126 "${2:-}" "${3:-}"; }
set_driver() {
    local dir="$CASE/sys/bus/pci/devices/$1"
    rm -f "$dir/driver"
    [[ -n "${2:-}" ]] && ln -s "$CASE/sys/bus/pci/drivers/$2" "$dir/driver"
    return 0
}
driver_of() {
    if [[ -L "$CASE/sys/bus/pci/devices/$1/driver" ]]; then
        basename "$(readlink -f "$CASE/sys/bus/pci/devices/$1/driver")"
    else
        echo none
    fi
}
override_of() { cat "$CASE/sys/bus/pci/devices/$1/driver_override" 2>/dev/null || true; }
manifest_path() { echo "$CASE/root/var/lib/rtl8126-fix/manifest.tsv"; }
manifest_status() { awk -F'\t' -v p="$1" '$2==p {print $1}' "$(manifest_path)" 2>/dev/null || true; }
manifest_backup() { awk -F'\t' -v p="$1" '$2==p {print $3}' "$(manifest_path)" 2>/dev/null || true; }

install_cmd() {
    env PATH="$BIN:$PATH" \
        RTL8126_ROOT_PREFIX="$CASE/root" RTL8126_SYSFS_ROOT="$CASE/sys" \
        RTL8126_TEST_BIN="$BIN" RTL8126_PCI_DEV="${TEST_PCI_DEV:-}" \
        RTL8126_IFACE="${TEST_IFACE:-}" \
        FAKE_STATE="$CASE/state" FAKE_LOG="$CASE/log" \
        FAKE_SYSTEMCTL_FAIL="${FAKE_SYSTEMCTL_FAIL:-}" \
        FAKE_SYSCTL_FAIL="${FAKE_SYSCTL_FAIL:-}" \
        FAKE_MODPROBE_FAIL="${FAKE_MODPROBE_FAIL:-}" \
        FAKE_TC_STATE="$CASE/qdisc" FAKE_TC_LOG="$CASE/tc.log" \
        FAKE_TC_FAIL="${FAKE_TC_FAIL:-}" FAKE_IFACE="$CASE_IFACE" \
        FAKE_NM_CONNECTED="${FAKE_NM_CONNECTED:-0}" \
        FAKE_NMCLI_FAIL="${FAKE_NMCLI_FAIL:-}" \
        FAKE_NMCLI_FLOOD="${FAKE_NMCLI_FLOOD:-0}" \
        FAKE_TR_FAIL="${FAKE_TR_FAIL:-}" \
        RTL8126_CMDLINE_FILE="${RTL8126_CMDLINE_FILE:-}" \
        RTL8126_TEST_FAIL_OP="${RTL8126_TEST_FAIL_OP:-}" \
        RTL8126_TEST_FAIL_TARGET="${RTL8126_TEST_FAIL_TARGET:-}" \
        "$REPO_DIR/install.sh"
}
uninstall_cmd() {
    env PATH="$BIN:$PATH" \
        RTL8126_ROOT_PREFIX="$CASE/root" RTL8126_SYSFS_ROOT="$CASE/sys" \
        RTL8126_TEST_BIN="$BIN" RTL8126_PCI_DEV="${TEST_PCI_DEV:-}" \
        RTL8126_IFACE="${TEST_IFACE:-}" \
        FAKE_STATE="$CASE/state" FAKE_LOG="$CASE/log" \
        FAKE_SYSTEMCTL_FAIL="${FAKE_SYSTEMCTL_FAIL:-}" \
        FAKE_SYSCTL_FAIL="${FAKE_SYSCTL_FAIL:-}" \
        FAKE_MODPROBE_FAIL="${FAKE_MODPROBE_FAIL:-}" \
        FAKE_MODPROBE_N_FAIL="${FAKE_MODPROBE_N_FAIL:-}" \
        FAKE_TC_STATE="$CASE/qdisc" FAKE_TC_LOG="$CASE/tc.log" \
        FAKE_TC_FAIL="${FAKE_TC_FAIL:-}" FAKE_IFACE="$CASE_IFACE" \
        FAKE_NM_CONNECTED="${FAKE_NM_CONNECTED:-0}" \
        CASE_DIR="$CASE" RTL8126_TEST_MUTATION_HOOK="$REPO_DIR/tests/mutation_hook.sh" \
        AUTO_AFTER_UNBIND="${AUTO_AFTER_UNBIND:-}" \
        FAIL_UNBIND="${FAIL_UNBIND:-}" FAIL_BIND="${FAIL_BIND:-}" \
        FAIL_OVERRIDE="${FAIL_OVERRIDE:-}" FAIL_CLEAR="${FAIL_CLEAR:-}" \
        RTL8126_TEST_FAIL_OP="${RTL8126_TEST_FAIL_OP:-}" \
        RTL8126_TEST_FAIL_TARGET="${RTL8126_TEST_FAIL_TARGET:-}" \
        "$REPO_DIR/uninstall.sh" "$@"
}

run_helper() {
    local out rcfile rc
    local -a envs=(
        "CASE_DIR=$CASE" "FAKE_BIN=$BIN" "REPO_DIR=$REPO_DIR"
        "RTL8126_PCI_DEV=${TEST_PCI_DEV:-}" "RTL8126_IFACE=${TEST_IFACE:-}"
        "FAIL_MODPROBE=${FAIL_MODPROBE:-}" "FAIL_MODPROBE_N=${FAIL_MODPROBE_N:-}"
        "FAIL_UNBIND=${FAIL_UNBIND:-}" "FAIL_BIND=${FAIL_BIND:-}"
        "AUTO_AFTER_UNBIND=${AUTO_AFTER_UNBIND:-}" "FAIL_OVERRIDE=${FAIL_OVERRIDE:-}"
        "FAIL_CLEAR=${FAIL_CLEAR:-}" "RUN_MODE=${RUN_MODE:-helper}"
        "TARGET_DEV=${TARGET_DEV:-}"
    )
    env "${envs[@]}" bash "$REPO_DIR/tests/helper_runner.sh" >"$CASE/helper.out" 2>"$CASE/helper.err" || {
        echo "helper runner crashed: $(cat "$CASE/helper.err")" >&2
        return 99
    }
    rcfile="$CASE/result.rc"
    [[ -f "$rcfile" ]] || { echo "helper runner produced no rc" >&2; return 98; }
    rc="$(cat "$rcfile")"
    HELPER_RC="$rc"
    HELPER_OUT="$(cat "$CASE/helper.out")"
    return 0
}

dispatcher_cmd() {
    # Single quotes are intentional: "$1", "$2" and "$3" must be expanded
    # inside the child bash process after it sources the dispatcher script.
    # shellcheck disable=SC2016
    env PATH="$BIN:$PATH" \
        RTL8126_SYSFS_ROOT="$CASE/sys" RTL8126_TEST_BIN="$BIN" \
        RTL8126_COMMON="$COMMON" RTL8126_PCI_DEV="${TEST_PCI_DEV:-}" \
        RTL8126_IFACE="${TEST_IFACE:-}" \
        FAKE_STATE="$CASE/state" FAKE_LOG="$CASE/log" \
        FAKE_TC_STATE="$CASE/qdisc" FAKE_TC_LOG="$CASE/tc.log" \
        FAKE_TC_FAIL="${FAKE_TC_FAIL:-}" FAKE_TC_FQ_OUTPUT="${FAKE_TC_FQ_OUTPUT:-}" \
        FAKE_IFACE="${DISP_IFACE:-$CASE_IFACE}" FAKE_TX_QUEUES="${FAKE_TX_QUEUES:-1}" \
        bash -c 'set -u; . "$1"; main "${2:-}" "${3:-}"' _ \
        "$DISPATCHER" "${DISPATCH_IFACE:-$CASE_IFACE}" "${DISPATCH_ACTION:-up}"
}

run_test() {
    local name="$1" fn="$2" rc=0
    set +e
    ( set -euo pipefail; "$fn" )
    rc=$?
    if [ "$rc" -eq 0 ]; then
        printf 'PASS %s\n' "$name"
        PASS=$((PASS + 1))
    else
        printf 'FAIL %s\n' "$name"
        FAIL=$((FAIL + 1))
        FAILED_NAMES+=("$name")
    fi
}

FQ_PARAMS="limit 10000p flow_limit 100p buckets 1024 orphan_mask 1023 bands 3 priomap 1 2 2 2 1 2 0 0 1 1 1 1 1 1 1 1 weights 589824 196608 65536 quantum 3028b initial_quantum 15140b low_rate_threshold 550Kbit refill_delay 40ms timer_slack 10us horizon 10s horizon_drop offload_horizon 0us"
FQ_CODEL_PARAMS="limit 10240p flows 1024 quantum 1514 target 5ms interval 100ms memory_limit 32Mb ecn drop_batch 64"
write_qdisc_desired() {
    printf 'qdisc mq 1: root \nqdisc fq 8001: parent 1:1 %s \n' "$FQ_PARAMS" > "$CASE/qdisc"
}
write_qdisc_normal() {
    printf 'qdisc mq 0: root \nqdisc fq_codel 0: parent :1 %s \n' "$FQ_CODEL_PARAMS" > "$CASE/qdisc"
}

# ---------------------------------------------------------------------------
# install / uninstall tests
# ---------------------------------------------------------------------------
test_install_clean_and_uninstall() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    install_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    for p in usr/local/lib/rtl8126/common.sh usr/local/libexec/rtl8126-bind \
             etc/systemd/system/rtl8126-bind.service \
             etc/NetworkManager/dispatcher.d/90-rtl8126-fq \
             etc/modules-load.d/tcp_bbr.conf etc/sysctl.d/99-tcp-bbr.conf; do
        assert_file "$CASE/root/$p"
        assert_eq "$(manifest_status "/$p")" "CREATED" "manifest status /$p"
    done
    assert_file "$CASE/state/systemd_enabled"
    assert_eq "$(cat "$CASE/state/cc")" "bbr" "runtime BBR"
    assert_no_file "$CASE/root/var/lib/rtl8126-fix/uninstalled"
    uninstall_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    for p in usr/local/lib/rtl8126/common.sh usr/local/libexec/rtl8126-bind \
             etc/systemd/system/rtl8126-bind.service \
             etc/NetworkManager/dispatcher.d/90-rtl8126-fq \
             etc/modules-load.d/tcp_bbr.conf etc/sysctl.d/99-tcp-bbr.conf; do
        assert_no_file "$CASE/root/$p"
    done
    assert_no_file "$(manifest_path)"
    assert_file "$CASE/root/var/lib/rtl8126-fix/uninstalled"
    assert_eq "$(cat "$CASE/state/cc")" "cubic" "runtime CUBIC"
    uninstall_cmd >"$CASE/out2" 2>"$CASE/err2" || return 1
    assert_contains "$(cat "$CASE/out2")" "Nothing to uninstall" "second uninstall"
}

test_install_replace_restore_and_reinstall() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    local old="$CASE/root/etc/sysctl.d/99-tcp-bbr.conf" oldmod="$CASE/root/etc/modules-load.d/tcp_bbr.conf"
    printf 'net.ipv4.tcp_congestion_control = cubic\n' > "$old"
    chmod 0600 "$old"
    printf '# user original\n' > "$oldmod"
    chmod 0640 "$oldmod"
    install_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_eq "$(manifest_status /etc/sysctl.d/99-tcp-bbr.conf)" "REPLACED" "sysctl replaced"
    assert_eq "$(manifest_status /etc/modules-load.d/tcp_bbr.conf)" "REPLACED" "modules replaced"
    local bkp; bkp="$(manifest_backup /etc/sysctl.d/99-tcp-bbr.conf)"
    assert_file "$CASE/root$bkp"
    assert_eq "$(cat "$CASE/root$bkp")" "net.ipv4.tcp_congestion_control = cubic" "backup content"
    assert_eq "$(stat -c %a "$CASE/root$bkp")" "600" "backup mode"
    # Reinstall is idempotent and keeps original backup/status.
    install_cmd >"$CASE/out2" 2>"$CASE/err2" || { cat "$CASE/err2" >&2; return 1; }
    assert_eq "$(manifest_status /etc/sysctl.d/99-tcp-bbr.conf)" "REPLACED" "reinstall status"
    assert_eq "$(manifest_backup /etc/sysctl.d/99-tcp-bbr.conf)" "$bkp" "reinstall backup kept"
    uninstall_cmd >"$CASE/out3" 2>"$CASE/err3" || { cat "$CASE/err3" >&2; return 1; }
    assert_eq "$(cat "$old")" "net.ipv4.tcp_congestion_control = cubic" "restored sysctl content"
    assert_eq "$(stat -c %a "$old")" "600" "restored sysctl mode"
    assert_eq "$(cat "$oldmod")" "# user original" "restored modules content"
    assert_eq "$(stat -c %a "$oldmod")" "640" "restored modules mode"
    assert_file "$CASE/root$bkp"
    assert_no_file "$(manifest_path)"
}

test_install_failure_rolls_back_replaced_file() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    local old="$CASE/root/etc/sysctl.d/99-tcp-bbr.conf"
    printf 'net.ipv4.tcp_congestion_control = cubic\n' > "$old"
    chmod 0600 "$old"
    if FAKE_SYSTEMCTL_FAIL="enable" install_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "install unexpectedly succeeded"
    fi
    assert_eq "$(cat "$old")" "net.ipv4.tcp_congestion_control = cubic" "original restored after failed install"
    assert_eq "$(stat -c %a "$old")" "600" "original mode after failed install"
    for p in usr/local/lib/rtl8126/common.sh usr/local/libexec/rtl8126-bind \
             etc/NetworkManager/dispatcher.d/90-rtl8126-fq \
             etc/modules-load.d/tcp_bbr.conf; do
        assert_no_file "$CASE/root/$p"
    done
    assert_no_file "$(manifest_path)"
    assert_eq "$(cat "$CASE/state/cc")" "cubic" "congestion control rolled back"
    assert_no_file "$CASE/state/systemd_enabled"
    assert_no_file "$CASE/state/systemd_active"
}

test_install_modified_managed_file_refused() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    install_cmd >/dev/null 2>&1 || return 1
    printf '# user edit\n' >> "$CASE/root/etc/sysctl.d/99-tcp-bbr.conf"
    if install_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "reinstall overwrote a modified managed file"
    fi
    assert_contains "$(cat "$CASE/err")" "modified after installation" "modified reinstall error"
    assert_contains "$(cat "$CASE/root/etc/sysctl.d/99-tcp-bbr.conf")" "# user edit" "modification preserved"
}

test_uninstall_modified_installed_file_refused() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    install_cmd >/dev/null 2>&1 || return 1
    printf '# local edit\n' >> "$CASE/root/etc/sysctl.d/99-tcp-bbr.conf"
    if uninstall_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "uninstall accepted a modified installed file"
    fi
    assert_contains "$(cat "$CASE/err")" "modified after installation" "modified uninstall error"
    assert_contains "$(cat "$CASE/root/etc/sysctl.d/99-tcp-bbr.conf")" "# local edit" "modification preserved"
    assert_file "$(manifest_path)"
    assert_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    assert_eq "$(cat "$CASE/state/cc")" "bbr" "no runtime changes on refused uninstall"
}

test_install_invalid_overrides_zero_writes() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    add_pci 0000:00:1f.6 0x8086 0x15bc r8169 other0
    add_rtl 0000:02:00.0 r8169 renamed1
    TEST_PCI_DEV="0000:00:1f.6"
    if install_cmd >"$CASE/out" 2>"$CASE/err"; then fail "unrelated PCI override accepted"; fi
    assert_contains "$(cat "$CASE/err")" "does not identify a Realtek RTL8126" "unrelated PCI error"
    assert_no_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    assert_no_grep "$CASE/log" "systemctl"
    assert_eq "$(cat "$CASE/state/cc")" "cubic" "no BBR write on failed override"
    TEST_PCI_DEV=""; TEST_IFACE="other0"
    if install_cmd >"$CASE/out" 2>"$CASE/err"; then fail "unrelated interface override accepted"; fi
    assert_contains "$(cat "$CASE/err")" "non-RTL8126" "unrelated interface error"
    TEST_IFACE="renamed0"; TEST_PCI_DEV="0000:02:00.0"
    if install_cmd >"$CASE/out" 2>"$CASE/err"; then fail "mismatched PCI/interface override accepted"; fi
    assert_contains "$(cat "$CASE/err")" "not selected device 0000:02:00.0" "mismatch error"
    TEST_PCI_DEV="../../etc/passwd"; TEST_IFACE=""
    if install_cmd >"$CASE/out" 2>"$CASE/err"; then fail "path traversal override accepted"; fi
    assert_contains "$(cat "$CASE/err")" "not a valid PCI BDF" "malformed override error"
    assert_no_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
}

test_install_nmcli_pipeline_states() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    write_qdisc_desired
    local before; before="$(cat "$CASE/qdisc")"
    # Matching line followed by enough output to exceed a pipe buffer.
    FAKE_NM_CONNECTED=1 FAKE_NMCLI_FLOOD=1 install_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_contains "$(cat "$CASE/out")" "already configured: renamed0 qdisc is mq 1: + fq 8001" "connected dispatcher path ran"
    assert_eq "$(cat "$CASE/qdisc")" "$before" "desired qdisc untouched"
    assert_file "$CASE/state/systemd_active"
    # Non-matching state skips dispatcher validation.
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    write_qdisc_desired
    FAKE_NM_CONNECTED=0 install_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_contains "$(cat "$CASE/out")" "is not currently connected" "disconnected note"
    assert_not_contains "$(cat "$CASE/out")" "already configured: renamed0 qdisc" "dispatcher skipped when disconnected"
    assert_eq "$(cat "$CASE/tc.log")" "" "no tc writes when disconnected"
    # Producer failure is detected and does not run dispatcher validation.
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    write_qdisc_desired
    FAKE_NMCLI_FAIL=1 install_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_contains "$(cat "$CASE/out")" "could not query NetworkManager device state" "nmcli failure note"
    assert_eq "$(cat "$CASE/tc.log")" "" "no tc writes on nmcli failure"
    assert_file "$CASE/state/systemd_enabled"
    assert_file "$CASE/state/systemd_active"
}

test_install_cmdline_pipeline_blacklist() {
    # Matching token across comma list.
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    printf 'quiet module_blacklist=foo,tcp_bbr splash\n' > "$CASE/cmdline"
    if RTL8126_CMDLINE_FILE="$CASE/cmdline" install_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "matching cmdline blacklist accepted"
    fi
    assert_contains "$(cat "$CASE/err")" "kernel command line blacklists tcp_bbr" "matching cmdline error"
    assert_no_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    assert_eq "$(cat "$CASE/state/cc")" "cubic" "no BBR write on matching cmdline"
    assert_no_grep "$CASE/log" "systemctl"
    # Non-matching token with similar prefix installs normally.
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    printf 'quiet module_blacklist=foo,tcp_bbrx module_blacklist=bar\n' > "$CASE/cmdline"
    RTL8126_CMDLINE_FILE="$CASE/cmdline" install_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_file "$CASE/root/etc/sysctl.d/99-tcp-bbr.conf"
    assert_eq "$(cat "$CASE/state/cc")" "bbr" "non-matching cmdline installs"
    assert_file "$CASE/state/systemd_enabled"
    # Upstream parser failure fails closed instead of accepting cmdline.
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    printf 'quiet module_blacklist=foo,bar\n' > "$CASE/cmdline"
    if RTL8126_CMDLINE_FILE="$CASE/cmdline" FAKE_TR_FAIL="comma" \
        install_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "cmdline parser failure accepted"
    fi
    assert_contains "$(cat "$CASE/err")" "failed to inspect kernel command line" "cmdline producer failure error"
    assert_no_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    assert_eq "$(cat "$CASE/state/cc")" "cubic" "no BBR write on cmdline parser failure"
    assert_no_grep "$CASE/log" "systemctl"
}

test_install_matching_overrides_and_renamed_interface() {
    new_case
    add_rtl 0000:01:00.0 r8169 myport0
    add_pci 0000:00:1f.6 0x8086 0x15bc r8169 other0
    CASE_IFACE="myport0"
    TEST_PCI_DEV="0000:01:00.0"; TEST_IFACE="myport0"
    install_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_file "$CASE/root/etc/sysctl.d/99-tcp-bbr.conf"
    assert_contains "$(cat "$CASE/out")" "Selected device: 0000:01:00.0 (myport0)" "selected renamed interface"
    # Interface-only override resolves the same PCI device.
    new_case
    add_rtl 0000:01:00.0 r8169 myport0
    add_rtl 0000:02:00.0 r8169 myport1
    CASE_IFACE="myport0"; TEST_IFACE="myport0"; TEST_PCI_DEV=""
    install_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_contains "$(cat "$CASE/out")" "Selected device: 0000:01:00.0 (myport0)" "interface-only selection"
}

test_install_already_r8126_connected_validation() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    write_qdisc_desired
    local before; before="$(cat "$CASE/qdisc")"
    FAKE_NM_CONNECTED=1 install_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_contains "$(cat "$CASE/out")" "already uses r8126; validating the boot service and qdisc dispatcher now" "already-bound path"
    assert_contains "$(cat "$CASE/out")" "already configured: renamed0 qdisc is mq 1: + fq 8001" "dispatcher validation ran"
    assert_contains "$(cat "$CASE/out")" "Installation complete" "install complete"
    assert_file "$CASE/state/systemd_enabled"
    assert_file "$CASE/state/systemd_active"
    assert_eq "$(cat "$CASE/tc.log")" "" "desired qdisc untouched"
    assert_eq "$(cat "$CASE/qdisc")" "$before" "qdisc state preserved"
    assert_eq "$(manifest_status /etc/sysctl.d/99-tcp-bbr.conf)" "CREATED" "manifest written"
}

test_install_uninstall_restores_preexisting_unit_state() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    local unit="$CASE/root/etc/systemd/system/rtl8126-bind.service"
    mkdir -p "$(dirname "$unit")"
    printf '# custom pre-existing unit\n' > "$unit"
    chmod 0640 "$unit"
    touch "$CASE/state/systemd_enabled" "$CASE/state/systemd_active"
    install_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_eq "$(manifest_status /etc/systemd/system/rtl8126-bind.service)" "REPLACED" "unit replaced"
    assert_contains "$(cat "$unit")" "Bind a Realtek RTL8126" "new unit installed"
    assert_file "$CASE/root/var/lib/rtl8126-fix/service-state"
    uninstall_cmd >"$CASE/out2" 2>"$CASE/err2" || { cat "$CASE/err2" >&2; return 1; }
    assert_eq "$(cat "$unit")" "# custom pre-existing unit" "pre-existing unit restored"
    assert_eq "$(stat -c %a "$unit")" "640" "pre-existing unit mode restored"
    assert_file "$CASE/state/systemd_enabled"
    assert_file "$CASE/state/systemd_active"
    assert_no_file "$CASE/root/var/lib/rtl8126-fix/service-state"
    assert_file "$CASE/root/var/lib/rtl8126-fix/uninstalled"
}

test_install_failure_preserves_preexisting_service_state() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    local unit="$CASE/root/etc/systemd/system/rtl8126-bind.service"
    mkdir -p "$(dirname "$unit")"
    printf '# custom pre-existing unit\n' > "$unit"
    chmod 0640 "$unit"
    touch "$CASE/state/systemd_enabled" "$CASE/state/systemd_active"
    if FAKE_SYSTEMCTL_FAIL="enable" install_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "install unexpectedly succeeded"
    fi
    assert_eq "$(cat "$unit")" "# custom pre-existing unit" "custom unit restored after failed install"
    assert_eq "$(stat -c %a "$unit")" "640" "custom unit mode restored"
    assert_file "$CASE/state/systemd_enabled"
    assert_file "$CASE/state/systemd_active"
    assert_no_file "$CASE/root/usr/local/lib/rtl8126/common.sh"
    assert_no_file "$CASE/root/var/lib/rtl8126-fix/manifest.tsv"
    assert_no_file "$CASE/root/var/lib/rtl8126-fix/service-state"
    assert_eq "$(cat "$CASE/state/cc")" "cubic" "CC restored"
}

test_manifest_integrity_refused() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    local old="$CASE/root/etc/sysctl.d/99-tcp-bbr.conf" mf orig
    printf 'net.ipv4.tcp_congestion_control = cubic\n' > "$old"
    chmod 0600 "$old"
    install_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    mf="$(manifest_path)"
    orig="$CASE/manifest.orig"
    cp -a "$mf" "$orig"
    awk -F'\t' -v OFS='\t' '$2 != "/etc/modules-load.d/tcp_bbr.conf"' "$orig" > "$mf"
    if uninstall_cmd >"$CASE/out" 2>"$CASE/err"; then fail "uninstall accepted truncated manifest"; fi
    assert_contains "$(cat "$CASE/err")" "missing an entry for /etc/modules-load.d/tcp_bbr.conf" "truncated manifest uninstall"
    assert_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    if install_cmd >"$CASE/out" 2>"$CASE/err"; then fail "reinstall accepted truncated manifest"; fi
    assert_contains "$(cat "$CASE/err")" "missing an entry for /etc/modules-load.d/tcp_bbr.conf" "truncated manifest install"
    assert_file "$CASE/state/systemd_enabled"
    # Malformed SHA.
    cp -a "$orig" "$mf"
    awk -F'\t' -v OFS='\t' '$2 == "/etc/sysctl.d/99-tcp-bbr.conf" { $4 = "deadbeef" } { print }' "$orig" > "$mf"
    if uninstall_cmd >"$CASE/out" 2>"$CASE/err"; then fail "uninstall accepted malformed sha"; fi
    assert_contains "$(cat "$CASE/err")" "malformed manifest sha256" "malformed sha refused"
    # Path traversal in backup path.
    cp -a "$orig" "$mf"
    awk -F'\t' -v OFS='\t' '$2 == "/etc/sysctl.d/99-tcp-bbr.conf" { $3 = "/var/backups/rtl8126-fix/../etc/passwd" } { print }' "$orig" > "$mf"
    if uninstall_cmd >"$CASE/out" 2>"$CASE/err"; then fail "uninstall accepted traversal backup path"; fi
    assert_contains "$(cat "$CASE/err")" "backup path is invalid or missing" "traversal backup path refused"
    assert_file "$mf"
    assert_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    # Missing service-state record.
    cp -a "$orig" "$mf"
    rm -f "$CASE/root/var/lib/rtl8126-fix/service-state"
    if uninstall_cmd >"$CASE/out" 2>"$CASE/err"; then fail "uninstall accepted missing service state"; fi
    assert_contains "$(cat "$CASE/err")" "service state record is missing" "missing service-state refused"
    assert_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
}

test_interrupted_install_recovery() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    local mod="$CASE/root/etc/modules-load.d/tcp_bbr.conf"
    local sys="$CASE/root/etc/sysctl.d/99-tcp-bbr.conf"
    local tx="$CASE/root/var/backups/rtl8126-fix/tx-20200101-000000-1"
    printf '# original modules\n' > "$mod"
    chmod 0640 "$mod"
    printf 'net.ipv4.tcp_congestion_control = cubic\n' > "$sys"
    chmod 0600 "$sys"
    mkdir -p "$tx"
    cp -a "$mod" "$tx/old_4"
    cp -a "$sys" "$tx/old_5"
    printf 'disabled\n' > "$tx/meta-old-service-enabled"
    printf 'inactive\n' > "$tx/meta-old-service-active"
    printf 'cubic\n' > "$tx/meta-old-cc"
    : > "$tx/snapshot-complete"
    # Leftovers from a crashed install of all files, before manifest commit.
    install -D -m 0644 "$REPO_DIR/files/usr/local/lib/rtl8126/common.sh" \
        "$CASE/root/usr/local/lib/rtl8126/common.sh"
    install -D -m 0755 "$REPO_DIR/files/usr/local/libexec/rtl8126-bind" \
        "$CASE/root/usr/local/libexec/rtl8126-bind"
    install -D -m 0644 "$REPO_DIR/files/etc/systemd/system/rtl8126-bind.service" \
        "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    install -D -m 0755 "$REPO_DIR/files/etc/NetworkManager/dispatcher.d/90-rtl8126-fq" \
        "$CASE/root/etc/NetworkManager/dispatcher.d/90-rtl8126-fq"
    printf 'partial\n' > "$mod"
    printf 'partial\n' > "$sys"
    echo bbr > "$CASE/state/cc"
    touch "$CASE/state/systemd_enabled" "$CASE/state/systemd_active"
    # Recovery restores originals; this install then fails and rolls itself back.
    if FAKE_SYSTEMCTL_FAIL="enable" install_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "install unexpectedly succeeded"
    fi
    assert_eq "$(cat "$mod")" "# original modules" "modules original recovered"
    assert_eq "$(stat -c %a "$mod")" "640" "modules mode recovered"
    assert_eq "$(cat "$sys")" "net.ipv4.tcp_congestion_control = cubic" "sysctl original recovered"
    assert_eq "$(stat -c %a "$sys")" "600" "sysctl mode recovered"
    assert_no_file "$CASE/root/usr/local/lib/rtl8126/common.sh"
    assert_no_file "$CASE/root/usr/local/libexec/rtl8126-bind"
    assert_no_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    assert_no_file "$CASE/root/etc/NetworkManager/dispatcher.d/90-rtl8126-fq"
    assert_no_file "$(manifest_path)"
    assert_no_file "$CASE/root/var/lib/rtl8126-fix/service-state"
    assert_no_file "$CASE/state/systemd_enabled"
    assert_no_file "$CASE/state/systemd_active"
    assert_eq "$(cat "$CASE/state/cc")" "cubic" "CC recovered then rolled back"
    assert_eq "$(find "$CASE/root/var/backups/rtl8126-fix" -maxdepth 1 -type d -name 'tx-*' | wc -l)" "0" "transaction snapshots cleaned"
    # Now a clean install must back up the recovered originals, not partial files.
    install_cmd >"$CASE/out2" 2>"$CASE/err2" || { cat "$CASE/err2" >&2; return 1; }
    assert_eq "$(manifest_status /etc/modules-load.d/tcp_bbr.conf)" "REPLACED" "modules replaced"
    assert_eq "$(manifest_status /etc/sysctl.d/99-tcp-bbr.conf)" "REPLACED" "sysctl replaced"
    local bm bs
    bm="$(manifest_backup /etc/modules-load.d/tcp_bbr.conf)"
    bs="$(manifest_backup /etc/sysctl.d/99-tcp-bbr.conf)"
    assert_eq "$(cat "$CASE/root$bm")" "# original modules" "modules backup content"
    assert_eq "$(stat -c %a "$CASE/root$bm")" "640" "modules backup mode"
    assert_eq "$(cat "$CASE/root$bs")" "net.ipv4.tcp_congestion_control = cubic" "sysctl backup content"
    assert_eq "$(stat -c %a "$CASE/root$bs")" "600" "sysctl backup mode"
    # A stale committed transaction snapshot must be discarded, not applied.
    local ctx="$CASE/root/var/backups/rtl8126-fix/tx-29990101-000000-1"
    mkdir -p "$ctx"
    printf 'stale-do-not-restore\n' > "$ctx/old_0"
    : > "$ctx/snapshot-complete"
    : > "$ctx/committed"
    uninstall_cmd >"$CASE/out3" 2>"$CASE/err3" || { cat "$CASE/err3" >&2; return 1; }
    assert_no_file "$ctx"
    assert_no_file "$CASE/root/usr/local/lib/rtl8126/common.sh"
    assert_eq "$(cat "$mod")" "# original modules" "modules restored after uninstall"
    assert_eq "$(cat "$sys")" "net.ipv4.tcp_congestion_control = cubic" "sysctl restored after uninstall"
    assert_file "$CASE/root/var/lib/rtl8126-fix/uninstalled"
}

test_install_no_or_multiple_devices_refused() {
    new_case
    if install_cmd >"$CASE/out" 2>"$CASE/err"; then fail "install without RTL8126 succeeded"; fi
    assert_contains "$(cat "$CASE/err")" "No Realtek RTL8126" "no-device error"
    assert_no_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    assert_no_grep "$CASE/log" "systemctl"
    add_rtl 0000:01:00.0 r8169 renamed0
    add_rtl 0000:02:00.0 r8169 renamed1
    if install_cmd >"$CASE/out" 2>"$CASE/err"; then fail "install with ambiguous RTL8126 succeeded"; fi
    assert_contains "$(cat "$CASE/err")" "Multiple Realtek RTL8126" "ambiguity error"
    assert_no_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    assert_eq "$(cat "$CASE/state/cc")" "cubic" "no BBR write on ambiguity"
}

test_install_help_unknown_and_conflicts() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    local out rc
    out="$(env RTL8126_SYSFS_ROOT="$CASE/sys" "$REPO_DIR/install.sh" --help 2>&1)" || return 1
    assert_contains "$out" "Usage:" "install --help"
    rc=0; env RTL8126_SYSFS_ROOT="$CASE/sys" "$REPO_DIR/install.sh" --bogus >"$CASE/out" 2>"$CASE/err" || rc=$?
    assert_eq "$rc" "2" "install unknown arg rc"
    out="$(env RTL8126_SYSFS_ROOT="$CASE/sys" "$REPO_DIR/uninstall.sh" --help 2>&1)" || return 1
    assert_contains "$out" "Usage:" "uninstall --help without root"
    rc=0; env RTL8126_SYSFS_ROOT="$CASE/sys" "$REPO_DIR/uninstall.sh" --bogus >"$CASE/out" 2>"$CASE/err" || rc=$?
    assert_eq "$rc" "2" "uninstall unknown arg rc"
    printf 'net.ipv4.tcp_congestion_control = cubic\n' > "$CASE/root/etc/sysctl.d/99-zz-conflict.conf"
    if install_cmd >"$CASE/out" 2>"$CASE/err"; then fail "conflicting sysctl accepted"; fi
    assert_contains "$(cat "$CASE/err")" "conflicting sysctl" "sysctl conflict"
    rm -f "$CASE/root/etc/sysctl.d/99-zz-conflict.conf"
    mkdir -p "$CASE/root/etc/modprobe.d"
    printf 'blacklist tcp_bbr\n' > "$CASE/root/etc/modprobe.d/blacklist-bbr.conf"
    if install_cmd >"$CASE/out" 2>"$CASE/err"; then fail "modprobe blacklist accepted"; fi
    assert_contains "$(cat "$CASE/err")" "conflicting modprobe rule" "modprobe conflict"
    rm -f "$CASE/root/etc/modprobe.d/blacklist-bbr.conf"
    printf 'quiet module_blacklist=foo,tcp_bbr splash\n' > "$CASE/cmdline"
    if RTL8126_CMDLINE_FILE="$CASE/cmdline" install_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "kernel command-line module blacklist accepted"
    fi
    assert_contains "$(cat "$CASE/err")" "kernel command line blacklists tcp_bbr" "cmdline blacklist conflict"
    assert_no_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
}

test_uninstall_restore_preflight_no_partial_removal() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    install_cmd >/dev/null 2>&1 || return 1
    # With no recoverable r8169 module, --restore-r8169 must fail before file removal.
    rm -f "$CASE/sys/bus/pci/drivers/r8169/bind"
    if FAKE_MODPROBE_N_FAIL="r8169" uninstall_cmd --restore-r8169 >"$CASE/out" 2>"$CASE/err"; then
        fail "uninstall should fail preflight"
    fi
    assert_contains "$(cat "$CASE/err")" "cannot restore r8169" "restore preflight error"
    assert_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    assert_file "$(manifest_path)"
    assert_eq "$(driver_of 0000:01:00.0)" "r8126" "driver unchanged"
    # Ambiguous device selection also stops before removing files.
    add_rtl 0000:02:00.0 r8169 renamed1
    if uninstall_cmd --restore-r8169 >"$CASE/out" 2>"$CASE/err"; then
        fail "ambiguous uninstall should fail"
    fi
    assert_contains "$(cat "$CASE/err")" "Multiple Realtek RTL8126" "ambiguity error"
    assert_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    assert_file "$(manifest_path)"
}

test_uninstall_restore_r8169_success() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    install_cmd >/dev/null 2>&1 || return 1
    AUTO_AFTER_UNBIND="match_override" uninstall_cmd --restore-r8169 >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_eq "$(driver_of 0000:01:00.0)" "r8169" "driver restored by uninstaller"
    assert_eq "$(override_of 0000:01:00.0)" "" "override cleared after uninstall restore"
    assert_no_file "$(manifest_path)"
    assert_no_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
}

test_uninstall_runtime_qdisc_restore_and_preflight() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    install_cmd >/dev/null 2>&1 || return 1
    write_qdisc_desired
    # Failure to restore qdisc must stop before removing any installed file.
    if FAKE_TC_FAIL="fq_codel" uninstall_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "uninstall should fail when qdisc restoration fails"
    fi
    assert_contains "$(cat "$CASE/err")" "could not restore default fq_codel" "qdisc restore error"
    assert_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    assert_file "$(manifest_path)"
    # Successful uninstall restores default fq_codel under the current mq 1: root.
    : > "$CASE/tc.log"
    uninstall_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_contains "$(cat "$CASE/qdisc")" "qdisc fq_codel " "default fq_codel restored"
    assert_contains "$(cat "$CASE/qdisc")" "parent 1:1 $FQ_CODEL_PARAMS" "default fq_codel params restored"
    assert_contains "$(cat "$CASE/tc.log")" "qdisc replace dev renamed0 parent 1:1 fq_codel" "tc qdisc restore called"
    assert_no_file "$(manifest_path)"
}

test_uninstall_unexpected_qdisc_refused() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    install_cmd >/dev/null 2>&1 || return 1
    printf 'qdisc mq 1: root \nqdisc fq 8001: parent 1:1 %s maxrate 100Mbit \n' "$FQ_PARAMS" > "$CASE/qdisc"
    : > "$CASE/tc.log"
    if uninstall_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "uninstall replaced an unexpected qdisc leaf"
    fi
    assert_contains "$(cat "$CASE/err")" "refusing to replace arbitrary leaf" "unexpected qdisc refusal"
    assert_eq "$(cat "$CASE/tc.log")" "" "no tc writes on unexpected qdisc"
    assert_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    assert_file "$(manifest_path)"
    assert_eq "$(cat "$CASE/state/cc")" "bbr" "no runtime changes on refused uninstall"
}

test_uninstall_failed_mid_removal_rolls_back() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    install_cmd >/dev/null 2>&1 || return 1
    write_qdisc_desired
    local before; before="$(cat "$CASE/qdisc")"
    if AUTO_AFTER_UNBIND="match_override" \
       RTL8126_TEST_FAIL_OP="uninstall_remove" \
       RTL8126_TEST_FAIL_TARGET="/usr/local/libexec/rtl8126-bind" \
       uninstall_cmd --restore-r8169 >"$CASE/out" 2>"$CASE/err"; then
        fail "uninstall unexpectedly survived failed file removal"
    fi
    assert_contains "$(cat "$CASE/err")" "could not remove /usr/local/libexec/rtl8126-bind" "injected mid-removal error"
    assert_contains "$(cat "$CASE/err")" "Rollback complete" "rollback logged"
    for p in usr/local/lib/rtl8126/common.sh usr/local/libexec/rtl8126-bind \
             etc/systemd/system/rtl8126-bind.service \
             etc/NetworkManager/dispatcher.d/90-rtl8126-fq \
             etc/modules-load.d/tcp_bbr.conf etc/sysctl.d/99-tcp-bbr.conf; do
        assert_file "$CASE/root/$p"
        assert_eq "$(manifest_status "/$p")" "CREATED" "manifest restored for /$p"
    done
    assert_file "$(manifest_path)"
    assert_file "$CASE/root/var/lib/rtl8126-fix/service-state"
    assert_no_file "$CASE/root/var/lib/rtl8126-fix/uninstalled"
    assert_eq "$(driver_of 0000:01:00.0)" "r8126" "driver restored to r8126"
    assert_eq "$(override_of 0000:01:00.0)" "" "driver override restored"
    assert_eq "$(cat "$CASE/qdisc")" "$before" "desired qdisc restored"
    assert_eq "$(cat "$CASE/state/cc")" "bbr" "BBR restored"
    assert_file "$CASE/state/systemd_enabled"
    assert_file "$CASE/state/systemd_active"
    assert_eq "$(find "$CASE/root/var/backups/rtl8126-fix" -maxdepth 1 -type d -name 'tx-*' | wc -l)" "0" "transaction snapshot removed"
}

test_uninstall_failed_backup_restore_rolls_back() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    local mod="$CASE/root/etc/modules-load.d/tcp_bbr.conf"
    local sys="$CASE/root/etc/sysctl.d/99-tcp-bbr.conf"
    printf '# user original modules\n' > "$mod"
    chmod 0640 "$mod"
    printf 'net.ipv4.tcp_congestion_control = cubic\n' > "$sys"
    chmod 0600 "$sys"
    install_cmd >/dev/null 2>&1 || return 1
    local bkp_sys bkp_mod
    bkp_sys="$(manifest_backup /etc/sysctl.d/99-tcp-bbr.conf)"
    bkp_mod="$(manifest_backup /etc/modules-load.d/tcp_bbr.conf)"
    if RTL8126_TEST_FAIL_OP="uninstall_restore" \
       RTL8126_TEST_FAIL_TARGET="/etc/sysctl.d/99-tcp-bbr.conf" \
       uninstall_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "uninstall unexpectedly survived failed backup restoration"
    fi
    assert_contains "$(cat "$CASE/err")" "failed to restore /etc/sysctl.d/99-tcp-bbr.conf" "injected restore error"
    assert_contains "$(cat "$CASE/err")" "Rollback complete" "rollback logged"
    for p in usr/local/lib/rtl8126/common.sh usr/local/libexec/rtl8126-bind \
             etc/systemd/system/rtl8126-bind.service \
             etc/NetworkManager/dispatcher.d/90-rtl8126-fq \
             etc/modules-load.d/tcp_bbr.conf etc/sysctl.d/99-tcp-bbr.conf; do
        assert_file "$CASE/root/$p"
    done
    assert_contains "$(cat "$mod")" "tcp_bbr" "installed modules file restored"
    assert_contains "$(cat "$sys")" "net.ipv4.tcp_congestion_control = bbr" "installed sysctl file restored"
    assert_contains "$(cat "$CASE/root/etc/systemd/system/rtl8126-bind.service")" "Bind a Realtek RTL8126" "installed unit restored"
    assert_eq "$(manifest_backup /etc/sysctl.d/99-tcp-bbr.conf)" "$bkp_sys" "sysctl backup path preserved"
    assert_eq "$(manifest_backup /etc/modules-load.d/tcp_bbr.conf)" "$bkp_mod" "modules backup path preserved"
    assert_eq "$(manifest_status /etc/sysctl.d/99-tcp-bbr.conf)" "REPLACED" "replaced status preserved"
    assert_eq "$(manifest_status /etc/modules-load.d/tcp_bbr.conf)" "REPLACED" "replaced modules status preserved"
    assert_eq "$(cat "$CASE/root$bkp_sys")" "net.ipv4.tcp_congestion_control = cubic" "sysctl backup intact"
    assert_eq "$(stat -c %a "$CASE/root$bkp_sys")" "600" "sysctl backup mode intact"
    assert_eq "$(cat "$CASE/root$bkp_mod")" "# user original modules" "modules backup intact"
    assert_file "$CASE/root/var/lib/rtl8126-fix/service-state"
    assert_no_file "$CASE/root/var/lib/rtl8126-fix/uninstalled"
    assert_file "$CASE/state/systemd_enabled"
    assert_no_file "$CASE/state/systemd_active"
    assert_eq "$(cat "$CASE/state/cc")" "bbr" "BBR preserved"
    assert_eq "$(find "$CASE/root/var/backups/rtl8126-fix" -maxdepth 1 -type d -name 'tx-*' | wc -l)" "0" "transaction snapshot removed"
}

test_uninstall_failed_sysctl_restore_rolls_back() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    install_cmd >/dev/null 2>&1 || return 1
    if FAKE_SYSCTL_FAIL="cubic" uninstall_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "uninstall unexpectedly survived failed sysctl restoration"
    fi
    assert_contains "$(cat "$CASE/err")" "failed to restore CUBIC" "injected sysctl error"
    assert_contains "$(cat "$CASE/err")" "Rollback complete" "rollback logged"
    for p in usr/local/lib/rtl8126/common.sh usr/local/libexec/rtl8126-bind \
             etc/systemd/system/rtl8126-bind.service \
             etc/NetworkManager/dispatcher.d/90-rtl8126-fq \
             etc/modules-load.d/tcp_bbr.conf etc/sysctl.d/99-tcp-bbr.conf; do
        assert_file "$CASE/root/$p"
        assert_eq "$(manifest_status "/$p")" "CREATED" "manifest restored for /$p"
    done
    assert_file "$(manifest_path)"
    assert_file "$CASE/root/var/lib/rtl8126-fix/service-state"
    assert_no_file "$CASE/root/var/lib/rtl8126-fix/uninstalled"
    assert_file "$CASE/state/systemd_enabled"
    assert_no_file "$CASE/state/systemd_active"
    assert_eq "$(cat "$CASE/state/cc")" "bbr" "BBR preserved after failed CUBIC restore"
    assert_eq "$(find "$CASE/root/var/backups/rtl8126-fix" -maxdepth 1 -type d -name 'tx-*' | wc -l)" "0" "transaction snapshot removed"
}

test_uninstall_failed_systemd_restore_rolls_back() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    local unit="$CASE/root/etc/systemd/system/rtl8126-bind.service"
    mkdir -p "$(dirname "$unit")"
    printf '# custom pre-existing unit\n' > "$unit"
    chmod 0640 "$unit"
    touch "$CASE/state/systemd_enabled" "$CASE/state/systemd_active"
    install_cmd >/dev/null 2>&1 || return 1
    # Installed unit is enabled/inactive before uninstall; custom state is active.
    rm -f "$CASE/state/systemd_active"
    if FAKE_SYSTEMCTL_FAIL="start" uninstall_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "uninstall unexpectedly survived failed systemd state restoration"
    fi
    assert_contains "$(cat "$CASE/err")" "could not restore pre-existing rtl8126-bind.service state" "injected systemd error"
    assert_contains "$(cat "$CASE/err")" "Rollback complete" "rollback logged"
    assert_contains "$(cat "$unit")" "Bind a Realtek RTL8126" "installed unit restored"
    assert_eq "$(stat -c %a "$unit")" "644" "installed unit mode restored"
    assert_file "$(manifest_path)"
    assert_eq "$(manifest_status /etc/systemd/system/rtl8126-bind.service)" "REPLACED" "unit manifest restored"
    assert_eq "$(sed -n '1p' "$CASE/root/var/lib/rtl8126-fix/service-state")" "enabled" "service-state first line preserved"
    assert_eq "$(sed -n '2p' "$CASE/root/var/lib/rtl8126-fix/service-state")" "active" "service-state second line preserved"
    assert_no_file "$CASE/root/var/lib/rtl8126-fix/uninstalled"
    assert_file "$CASE/state/systemd_enabled"
    assert_no_file "$CASE/state/systemd_active"
    assert_eq "$(cat "$CASE/state/cc")" "bbr" "BBR preserved"
    assert_eq "$(find "$CASE/root/var/backups/rtl8126-fix" -maxdepth 1 -type d -name 'tx-*' | wc -l)" "0" "transaction snapshot removed"
}

test_uninstall_interrupted_recovery_failure_retains_snapshot() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    local mod="$CASE/root/etc/modules-load.d/tcp_bbr.conf"
    local sys="$CASE/root/etc/sysctl.d/99-tcp-bbr.conf"
    printf '# original modules\n' > "$mod"
    chmod 0640 "$mod"
    printf 'net.ipv4.tcp_congestion_control = cubic\n' > "$sys"
    chmod 0600 "$sys"
    install_cmd >/dev/null 2>&1 || return 1
    write_qdisc_desired
    local bkp_sys
    bkp_sys="$(manifest_backup /etc/sysctl.d/99-tcp-bbr.conf)"
    local tx="$CASE/root/var/backups/rtl8126-fix/tx-uninstall-audit-1"
    mkdir -p "$tx"
    printf 'uninstall\n' > "$tx/meta-tx-kind"
    printf 'enabled\n' > "$tx/meta-old-service-enabled"
    printf 'active\n' > "$tx/meta-old-service-active"
    printf 'bbr\n' > "$tx/meta-old-cc"
    printf '0000:01:00.0\n' > "$tx/meta-uninstall-device"
    printf 'r8126\n' > "$tx/meta-uninstall-driver"
    printf '\n' > "$tx/meta-uninstall-override"
    printf 'renamed0\n' > "$tx/meta-uninstall-qdisc-interface"
    printf 'desired\n' > "$tx/meta-uninstall-qdisc-state"
    cp -a "$(manifest_path)" "$tx/old-manifest"
    cp -a "$CASE/root/var/lib/rtl8126-fix/service-state" "$tx/old-service-state"
    local -a managed=(
        "/usr/local/lib/rtl8126/common.sh"
        "/usr/local/libexec/rtl8126-bind"
        "/etc/systemd/system/rtl8126-bind.service"
        "/etc/NetworkManager/dispatcher.d/90-rtl8126-fq"
        "/etc/modules-load.d/tcp_bbr.conf"
        "/etc/sysctl.d/99-tcp-bbr.conf"
    )
    local i
    for i in "${!managed[@]}"; do
        cp -a "$CASE/root${managed[$i]}" "$tx/old_${i}"
    done
    : > "$tx/snapshot-complete"
    local pre_manifest
    pre_manifest="$(cat "$(manifest_path)")"
    # Simulate an uninstall interrupted midway through file/state changes.
    rm -f "$CASE/root/usr/local/lib/rtl8126/common.sh" "$CASE/root/usr/local/libexec/rtl8126-bind"
    printf 'qdisc mq 1: root \nqdisc fq_codel 8002: parent 1:1 %s \n' "$FQ_CODEL_PARAMS" > "$CASE/qdisc"
    echo cubic > "$CASE/state/cc"
    rm -f "$CASE/state/systemd_enabled" "$CASE/state/systemd_active"
    cp -a "$CASE/root$bkp_sys" "$sys"
    # Fail during recovery of the interrupted uninstall; snapshot must be retained.
    if RTL8126_TEST_FAIL_OP="recovery_restore" \
       RTL8126_TEST_FAIL_TARGET="$CASE/root/usr/local/libexec/rtl8126-bind" \
       uninstall_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "failed interrupted-uninstall recovery unexpectedly succeeded"
    fi
    assert_contains "$(cat "$CASE/err")" "could not recover an interrupted transaction" "recovery failure error"
    assert_file "$tx"
    assert_file "$tx/old_1"
    assert_file "$tx/old-manifest"
    assert_file "$tx/snapshot-complete"
    assert_no_file "$tx/committed"
    assert_file "$(manifest_path)"
    assert_eq "$(cat "$(manifest_path)")" "$pre_manifest" "pre-uninstall manifest retained"
    assert_file "$CASE/root/var/lib/rtl8126-fix/service-state"
    assert_no_file "$CASE/root/var/lib/rtl8126-fix/uninstalled"
    assert_no_file "$CASE/root/usr/local/libexec/rtl8126-bind" "failed recovery target remains for retry"
    # Next invocation recovers the retained snapshot and completes uninstall.
    uninstall_cmd >"$CASE/out2" 2>"$CASE/err2" || { cat "$CASE/err2" >&2; return 1; }
    assert_no_file "$tx"
    assert_no_file "$(manifest_path)"
    assert_no_file "$CASE/root/var/lib/rtl8126-fix/service-state"
    assert_file "$CASE/root/var/lib/rtl8126-fix/uninstalled"
    assert_eq "$(cat "$mod")" "# original modules" "modules restored"
    assert_eq "$(stat -c %a "$mod")" "640" "modules mode restored"
    assert_eq "$(cat "$sys")" "net.ipv4.tcp_congestion_control = cubic" "sysctl restored"
    assert_no_file "$CASE/root/etc/systemd/system/rtl8126-bind.service"
    assert_no_file "$CASE/root/usr/local/lib/rtl8126/common.sh"
    assert_contains "$(cat "$CASE/qdisc")" "qdisc fq_codel" "qdisc restored to fq_codel"
    assert_eq "$(cat "$CASE/state/cc")" "cubic" "CUBIC restored"
    assert_file "$CASE/root$bkp_sys"
    assert_eq "$(cat "$CASE/root$bkp_sys")" "net.ipv4.tcp_congestion_control = cubic" "backup retained"
}

# ---------------------------------------------------------------------------
# helper / restore tests
# ---------------------------------------------------------------------------
test_helper_invalid_override_zero_writes() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    add_pci 0000:00:1f.6 0x8086 0x15bc r8169 other0
    TEST_PCI_DEV="0000:00:1f.6"
    run_helper
    assert_eq "$HELPER_RC" "1" "helper rc"
    assert_contains "$HELPER_OUT" "does not identify a Realtek RTL8126" "helper bad override"
    assert_eq "$(cat "$CASE/ops.log")" "" "no sysfs writes on bad override"
    TEST_PCI_DEV=""; TEST_IFACE="other0"
    run_helper
    assert_eq "$HELPER_RC" "1" "helper iface rc"
    assert_eq "$(cat "$CASE/ops.log")" "" "no sysfs writes on unrelated iface"
}

test_helper_already_r8126() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    printf 'r8126\n' > "$CASE/sys/bus/pci/devices/0000:01:00.0/driver_override"
    run_helper
    assert_eq "$HELPER_RC" "0" "already bound rc"
    assert_contains "$HELPER_OUT" "already configured" "already bound log"
    assert_not_contains "$(cat "$CASE/ops.log")" "unbind" "no unbind already bound"
    assert_not_contains "$(cat "$CASE/ops.log")" "bind r8126" "no explicit bind already bound"
}

test_helper_r8169_to_r8126_udev_autobind() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    AUTO_AFTER_UNBIND="match_override"
    run_helper
    assert_eq "$HELPER_RC" "0" "handoff rc"
    assert_eq "$(driver_of 0000:01:00.0)" "r8126" "bound r8126"
    assert_eq "$(override_of 0000:01:00.0)" "r8126" "override r8126"
    local ops; ops="$(cat "$CASE/ops.log")"
    assert_contains "$ops" "override r8126" "override written"
    assert_contains "$ops" "unbind r8169" "unbound r8169"
    local o u; o=$(grep -n '^override r8126$' "$CASE/ops.log" | head -n1 | cut -d: -f1)
    u=$(grep -n '^unbind r8169$' "$CASE/ops.log" | head -n1 | cut -d: -f1)
    [[ "$o" -lt "$u" ]] || fail "override must precede unbind"
    assert_not_contains "$ops" "bind r8126" "udev bind avoided explicit bind"
}

test_helper_unbound_explicit_bind() {
    new_case
    add_rtl 0000:01:00.0 "" renamed0
    run_helper
    assert_eq "$HELPER_RC" "0" "unbound rc"
    assert_eq "$(driver_of 0000:01:00.0)" "r8126" "unbound bound r8126"
    assert_contains "$(cat "$CASE/ops.log")" "bind r8126" "explicit bind used"
}

test_helper_unexpected_driver_zero_writes() {
    new_case
    add_rtl 0000:01:00.0 e1000e renamed0
    run_helper
    assert_eq "$HELPER_RC" "1" "unexpected rc"
    assert_contains "$HELPER_OUT" "unexpected current driver 'e1000e'" "unexpected log"
    assert_eq "$(cat "$CASE/ops.log")" "" "no writes on unexpected driver"
    assert_eq "$(driver_of 0000:01:00.0)" "e1000e" "unexpected driver untouched"
}

test_helper_failed_modprobe_no_writes() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    rm -f "$CASE/sys/bus/pci/drivers/r8126/bind"
    FAIL_MODPROBE="r8126"
    run_helper
    assert_eq "$HELPER_RC" "1" "modprobe fail rc"
    assert_contains "$(cat "$CASE/ops.log")" "modprobe r8126" "modprobe attempted"
    assert_not_contains "$(cat "$CASE/ops.log")" "override" "no override write after modprobe fail"
    assert_eq "$(driver_of 0000:01:00.0)" "r8169" "driver unchanged after modprobe fail"
}

test_helper_failed_unbind_rolls_back_r8169() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    FAIL_UNBIND="r8169"
    run_helper
    assert_eq "$HELPER_RC" "1" "unbind fail rc"
    assert_eq "$(driver_of 0000:01:00.0)" "r8169" "r8169 after failed unbind"
    assert_eq "$(override_of 0000:01:00.0)" "" "override cleared after rollback"
    assert_contains "$HELPER_OUT" "ROLLBACK: r8169 restored" "rollback log"
    assert_not_contains "$(cat "$CASE/ops.log")" "unbind r8126" "did not unbind r8126"
}

test_helper_failed_bind_rolls_back_r8169() {
    new_case
    add_rtl 0000:01:00.0 "" renamed0
    FAIL_BIND="r8126"
    run_helper
    assert_eq "$HELPER_RC" "1" "bind fail rc"
    assert_eq "$(driver_of 0000:01:00.0)" "r8169" "rollback bound r8169"
    assert_eq "$(override_of 0000:01:00.0)" "" "override cleared after bind rollback"
    local ops; ops="$(cat "$CASE/ops.log")"
    assert_contains "$ops" "bind r8126" "failed r8126 bind attempted"
    assert_contains "$ops" "override r8169" "rollback override r8169"
    assert_contains "$ops" "bind r8169" "rollback explicit bind r8169"
}

test_helper_udev_wrong_rebind_rolls_back() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    AUTO_AFTER_UNBIND="r8169"
    run_helper
    assert_eq "$HELPER_RC" "1" "wrong udev rebind rc"
    assert_contains "$HELPER_OUT" "unexpected driver 'r8169' after unbind" "unexpected rebind log"
    assert_eq "$(driver_of 0000:01:00.0)" "r8169" "final r8169"
    assert_eq "$(override_of 0000:01:00.0)" "" "override cleared"
}

test_restore_r8126_to_r8169_order_and_udev() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    AUTO_AFTER_UNBIND="match_override"
    RUN_MODE="restore"; TARGET_DEV="0000:01:00.0"
    run_helper
    assert_eq "$HELPER_RC" "0" "restore rc"
    assert_eq "$(driver_of 0000:01:00.0)" "r8169" "restored r8169"
    assert_eq "$(override_of 0000:01:00.0)" "" "restore override clear"
    local o u; o=$(grep -n '^override r8169$' "$CASE/ops.log" | head -n1 | cut -d: -f1)
    u=$(grep -n '^unbind r8126$' "$CASE/ops.log" | head -n1 | cut -d: -f1)
    [[ -n "$o" && -n "$u" && "$o" -lt "$u" ]] || fail "restore must set r8169 override before unbind"
    assert_not_contains "$(cat "$CASE/ops.log")" "bind r8169" "udev r8169 bind used"
}

test_restore_already_r8169_and_unbound() {
    new_case
    add_rtl 0000:01:00.0 r8169 renamed0
    RUN_MODE="restore"; TARGET_DEV="0000:01:00.0"
    printf 'r8126\n' > "$CASE/sys/bus/pci/devices/0000:01:00.0/driver_override"
    run_helper
    assert_eq "$HELPER_RC" "0" "already r8169 restore rc"
    assert_eq "$(driver_of 0000:01:00.0)" "r8169" "already r8169 stays"
    assert_eq "$(override_of 0000:01:00.0)" "" "already r8169 override cleared"
    assert_not_contains "$(cat "$CASE/ops.log")" "unbind" "no unbind when already r8169"
    new_case
    add_rtl 0000:01:00.0 "" renamed0
    RUN_MODE="restore"; TARGET_DEV="0000:01:00.0"
    run_helper
    assert_eq "$HELPER_RC" "0" "unbound restore rc"
    assert_eq "$(driver_of 0000:01:00.0)" "r8169" "unbound bound r8169"
    assert_eq "$(override_of 0000:01:00.0)" "" "unbound override cleared"
}

test_restore_unsupported_states_fail_without_writes() {
    new_case
    add_rtl 0000:01:00.0 e1000e renamed0
    RUN_MODE="restore"; TARGET_DEV="0000:01:00.0"
    run_helper
    assert_eq "$HELPER_RC" "1" "unexpected restore rc"
    assert_eq "$(cat "$CASE/ops.log")" "" "unexpected restore no writes"
    assert_eq "$(driver_of 0000:01:00.0)" "e1000e" "unexpected restore untouched"
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    rm -f "$CASE/sys/bus/pci/drivers/r8169/bind"
    FAKE_MODPROBE_N_FAIL="r8169"; RUN_MODE="restore"; TARGET_DEV="0000:01:00.0"
    run_helper
    assert_eq "$HELPER_RC" "1" "missing r8169 rc"
    assert_not_contains "$(cat "$CASE/ops.log")" "override" "no override when r8169 unavailable"
    assert_eq "$(driver_of 0000:01:00.0)" "r8126" "r8126 untouched when r8169 missing"
}

test_restore_udev_race_failure() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    AUTO_AFTER_UNBIND="r8126"; RUN_MODE="restore"; TARGET_DEV="0000:01:00.0"
    run_helper
    assert_eq "$HELPER_RC" "1" "udev race restore rc"
    assert_eq "$(driver_of 0000:01:00.0)" "r8126" "rogue rebind observed"
    assert_eq "$(override_of 0000:01:00.0)" "r8169" "r8169 override left pinned"
    local o u; o=$(grep -n '^override r8169$' "$CASE/ops.log" | head -n1 | cut -d: -f1)
    u=$(grep -n '^unbind r8126$' "$CASE/ops.log" | head -n1 | cut -d: -f1)
    [[ -n "$o" && -n "$u" && "$o" -lt "$u" ]] || fail "override must precede unbind"
}

test_restore_failed_bind_reports_error() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    FAIL_BIND="r8169"; RUN_MODE="restore"; TARGET_DEV="0000:01:00.0"
    run_helper
    assert_eq "$HELPER_RC" "1" "failed restore bind rc"
    assert_eq "$(driver_of 0000:01:00.0)" "none" "device left unbound after failed bind"
    assert_eq "$(override_of 0000:01:00.0)" "r8169" "override left r8169"
}

# ---------------------------------------------------------------------------
# dispatcher / qdisc tests
# ---------------------------------------------------------------------------
setup_qdisc_fixture() {
    new_case
    add_rtl 0000:01:00.0 r8126 renamed0
    add_pci 0000:00:1f.6 0x8086 0x15bc r8169 other0
}

test_qdisc_desired_noop() {
    setup_qdisc_fixture
    write_qdisc_desired
    local before; before="$(cat "$CASE/qdisc")"
    dispatcher_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_contains "$(cat "$CASE/out")" "already configured" "desired noop"
    assert_eq "$(cat "$CASE/tc.log")" "" "no tc replace on desired"
    assert_eq "$(cat "$CASE/qdisc")" "$before" "desired state unchanged"
}

test_qdisc_normal_boot_transition() {
    setup_qdisc_fixture
    write_qdisc_normal
    dispatcher_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_contains "$(cat "$CASE/out")" "normal boot hierarchy detected" "normal boot log"
    assert_contains "$(cat "$CASE/out")" "SUCCESS" "normal boot success"
    assert_contains "$(cat "$CASE/qdisc")" "qdisc mq 1: root" "mq1 root"
    assert_contains "$(cat "$CASE/qdisc")" "qdisc fq 8001: parent 1:1" "fq handle/parent"
    assert_eq "$(grep -c 'qdisc replace' "$CASE/tc.log")" "2" "two tc replacements"
    assert_eq "$(grep -c 'handle 8001: fq pacing' "$CASE/tc.log")" "1" "explicit fq handle"
}

test_qdisc_recoverable_mq1_fqcodel() {
    setup_qdisc_fixture
    printf 'qdisc mq 1: root \nqdisc fq_codel 8001: parent 1:1 %s \n' "$FQ_CODEL_PARAMS" > "$CASE/qdisc"
    dispatcher_cmd >"$CASE/out" 2>"$CASE/err" || { cat "$CASE/err" >&2; return 1; }
    assert_contains "$(cat "$CASE/out")" "applying fq pacing" "mq1 fqcodel transition"
    assert_contains "$(cat "$CASE/qdisc")" "qdisc fq 8001: parent 1:1" "fq attached"
}

test_qdisc_rejects_unexpected_states() {
    setup_qdisc_fixture
    # Unexpected root handle.
    printf 'qdisc mq 2: root \nqdisc fq_codel 8001: parent 2:1 %s \n' "$FQ_CODEL_PARAMS" > "$CASE/qdisc"
    if dispatcher_cmd >"$CASE/out" 2>"$CASE/err"; then fail "unexpected root accepted"; fi
    assert_contains "$(cat "$CASE/out")" "unexpected qdisc topology" "unexpected root error"
    assert_eq "$(cat "$CASE/tc.log")" "" "no writes unexpected root"
    # Unexpected leaf kind.
    : > "$CASE/tc.log"
    printf 'qdisc mq 1: root \nqdisc pfifo_fast 8001: parent 1:1 \n' > "$CASE/qdisc"
    if dispatcher_cmd >"$CASE/out" 2>"$CASE/err"; then fail "unexpected leaf accepted"; fi
    assert_eq "$(cat "$CASE/tc.log")" "" "no writes unexpected leaf"
    # Incorrect fq parameters with otherwise-desired handles.
    : > "$CASE/tc.log"
    printf 'qdisc mq 1: root \nqdisc fq 8001: parent 1:1 %s maxrate 100Mbit \n' "$FQ_PARAMS" > "$CASE/qdisc"
    if dispatcher_cmd >"$CASE/out" 2>"$CASE/err"; then fail "fq maxrate accepted"; fi
    assert_eq "$(cat "$CASE/tc.log")" "" "no writes custom fq"
    # Non-default fq_codel parameters.
    : > "$CASE/tc.log"
    printf 'qdisc mq 1: root \nqdisc fq_codel 8001: parent 1:1 limit 500p flows 1024 quantum 1514 target 5ms interval 100ms memory_limit 32Mb ecn drop_batch 64 \n' > "$CASE/qdisc"
    if dispatcher_cmd >"$CASE/out" 2>"$CASE/err"; then fail "custom fqcodel accepted"; fi
    assert_eq "$(cat "$CASE/tc.log")" "" "no writes custom fqcodel"
    # Wrong fq handle.
    : > "$CASE/tc.log"
    printf 'qdisc mq 1: root \nqdisc fq 9001: parent 1:1 %s \n' "$FQ_PARAMS" > "$CASE/qdisc"
    if dispatcher_cmd >"$CASE/out" 2>"$CASE/err"; then fail "wrong fq handle accepted"; fi
    assert_eq "$(cat "$CASE/tc.log")" "" "no writes wrong handle"
}

test_qdisc_missing_wifi_and_multi_queue() {
    setup_qdisc_fixture
    write_qdisc_desired
    local before; before="$(cat "$CASE/qdisc")"
    # Missing interface is ignored.
    DISPATCH_IFACE="doesnotexist0" dispatcher_cmd >"$CASE/out" 2>"$CASE/err" || return 1
    assert_eq "$(cat "$CASE/tc.log")" "" "no writes missing iface"
    # Wi-Fi/unrelated PCI interface is ignored.
    DISPATCH_IFACE="other0" dispatcher_cmd >"$CASE/out" 2>"$CASE/err" || return 1
    assert_eq "$(cat "$CASE/tc.log")" "" "no writes wifi"
    assert_eq "$(cat "$CASE/qdisc")" "$before" "state unchanged missing/wifi"
    # Multiple TX queues are refused without writes.
    if FAKE_TX_QUEUES=2 dispatcher_cmd >"$CASE/out" 2>"$CASE/err"; then fail "TX=2 accepted"; fi
    assert_contains "$(cat "$CASE/out")" "TX queue count is '2'" "TX2 error"
    assert_eq "$(cat "$CASE/tc.log")" "" "no writes on TX2"
    # Down/other action is ignored.
    DISPATCH_ACTION="down" dispatcher_cmd >"$CASE/out" 2>"$CASE/err" || return 1
    assert_eq "$(cat "$CASE/tc.log")" "" "no writes on down"
}

test_qdisc_attach_failure_restores_original() {
    setup_qdisc_fixture
    write_qdisc_normal
    if FAKE_TC_FAIL="fq pacing" dispatcher_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "attach failure unexpectedly succeeded"
    fi
    assert_contains "$(cat "$CASE/out")" "attaching fq pacing" "attach failure log"
    assert_contains "$(cat "$CASE/out")" "restored original fq_codel" "restore log"
    assert_contains "$(cat "$CASE/qdisc")" "qdisc mq 1: root" "root remains mq1"
    assert_contains "$(cat "$CASE/qdisc")" "qdisc fq_codel 8001: parent 1:1 $FQ_CODEL_PARAMS" "original params restored"
}

test_qdisc_postattach_bad_config_restores_original() {
    setup_qdisc_fixture
    write_qdisc_normal
    if FAKE_TC_FQ_OUTPUT="$FQ_CODEL_PARAMS" dispatcher_cmd >"$CASE/out" 2>"$CASE/err"; then
        fail "post-attach config mismatch unexpectedly succeeded"
    fi
    assert_contains "$(cat "$CASE/out")" "post-attach hierarchy/config mismatch" "postcondition log"
    assert_contains "$(cat "$CASE/qdisc")" "qdisc fq_codel 8001: parent 1:1 $FQ_CODEL_PARAMS" "recovery after bad attach config"
}

# ---------------------------------------------------------------------------
# runner
# ---------------------------------------------------------------------------
run_test "install: clean install + uninstall + second uninstall" test_install_clean_and_uninstall
run_test "install: replace/restore pre-existing config + idempotent reinstall" test_install_replace_restore_and_reinstall
run_test "install: failed install rolls back files and runtime BBR" test_install_failure_rolls_back_replaced_file
run_test "install: modified managed file refused on reinstall" test_install_modified_managed_file_refused
run_test "uninstall: modified installed file refused with no changes" test_uninstall_modified_installed_file_refused
run_test "install: invalid/mismatched overrides cause zero writes" test_install_invalid_overrides_zero_writes
run_test "install: matching overrides + renamed interface" test_install_matching_overrides_and_renamed_interface
run_test "install: nmcli pipeline connected/disconnected/failure" test_install_nmcli_pipeline_states
run_test "install: cmdline blacklist matching/non-matching/parser failure" test_install_cmdline_pipeline_blacklist
run_test "install: already r8126 connected validates service/dispatcher" test_install_already_r8126_connected_validation
run_test "install/uninstall: restores pre-existing unit file/state" test_install_uninstall_restores_preexisting_unit_state
run_test "install: failed install preserves pre-existing service state" test_install_failure_preserves_preexisting_service_state
run_test "manifest: truncated/malformed/traversal/missing state refused" test_manifest_integrity_refused
run_test "install: interrupted transaction recovery + committed snapshot" test_interrupted_install_recovery
run_test "install: no device / multiple devices refused without writes" test_install_no_or_multiple_devices_refused
run_test "cli: --help, unknown args, conflict preflight" test_install_help_unknown_and_conflicts
run_test "uninstall: restore preflight prevents partial removal" test_uninstall_restore_preflight_no_partial_removal
run_test "uninstall: --restore-r8169 success" test_uninstall_restore_r8169_success
run_test "uninstall: runtime qdisc restoration and preflight" test_uninstall_runtime_qdisc_restore_and_preflight
run_test "uninstall: unexpected qdisc topology refused before removal" test_uninstall_unexpected_qdisc_refused
run_test "uninstall: failed mid-file removal rolls back pre-uninstall state" test_uninstall_failed_mid_removal_rolls_back
run_test "uninstall: failed backup restoration rolls back pre-uninstall state" test_uninstall_failed_backup_restore_rolls_back
run_test "uninstall: failed sysctl restoration rolls back pre-uninstall state" test_uninstall_failed_sysctl_restore_rolls_back
run_test "uninstall: failed systemd state restoration rolls back pre-uninstall state" test_uninstall_failed_systemd_restore_rolls_back
run_test "uninstall: failed interrupted recovery retains snapshot, next run recovers" test_uninstall_interrupted_recovery_failure_retains_snapshot
run_test "helper: invalid overrides cause zero writes" test_helper_invalid_override_zero_writes
run_test "helper: already bound r8126 idempotent" test_helper_already_r8126
run_test "helper: r8169 -> r8126 via udev auto-bind, override before unbind" test_helper_r8169_to_r8126_udev_autobind
run_test "helper: unbound device explicit bind" test_helper_unbound_explicit_bind
run_test "helper: unexpected driver zero writes" test_helper_unexpected_driver_zero_writes
run_test "helper: failed modprobe zero writes" test_helper_failed_modprobe_no_writes
run_test "helper: failed unbind rolls back r8169" test_helper_failed_unbind_rolls_back_r8169
run_test "helper: failed r8126 bind rolls back r8169" test_helper_failed_bind_rolls_back_r8169
run_test "helper: wrong udev rebind rolls back r8169" test_helper_udev_wrong_rebind_rolls_back
run_test "restore: r8126 -> r8169 override-before-unbind + udev" test_restore_r8126_to_r8169_order_and_udev
run_test "restore: already r8169 and unbound device" test_restore_already_r8169_and_unbound
run_test "restore: unexpected driver / missing r8169 no writes" test_restore_unsupported_states_fail_without_writes
run_test "restore: simulated udev race fails safely" test_restore_udev_race_failure
run_test "restore: failed bind reports and pins override" test_restore_failed_bind_reports_error
run_test "qdisc: desired state no-op" test_qdisc_desired_noop
run_test "qdisc: normal mq0/fq_codel transition" test_qdisc_normal_boot_transition
run_test "qdisc: recoverable mq1/fq_codel transition" test_qdisc_recoverable_mq1_fqcodel
run_test "qdisc: rejects unexpected handles/leaves/params" test_qdisc_rejects_unexpected_states
run_test "qdisc: missing, Wi-Fi, down, multi-queue handling" test_qdisc_missing_wifi_and_multi_queue
run_test "qdisc: attach failure restores original fq_codel" test_qdisc_attach_failure_restores_original
run_test "qdisc: post-attach bad config restores original fq_codel" test_qdisc_postattach_bad_config_restores_original

printf '\nSUMMARY: %d passed, %d failed\n' "$PASS" "$FAIL"
if ((FAIL > 0)); then
    printf 'Failed: %s\n' "${FAILED_NAMES[*]}"
    false
else
    true
fi
