#!/usr/bin/env bash
# Test-only sysfs mutation hook used by install.sh/uninstall.sh fixture tests.
set -u
action="${1:-}"
arg2="${2:-}"
arg3="${3:-}"
CASE_DIR="${CASE_DIR:?}"
sys="$CASE_DIR/sys"
dev_dir=""
ops="${CASE_DIR}/hook.log"

case "$action" in
    override|clear)
        dev_dir="$sys/bus/pci/devices/$arg2"
        ;;
    unbind|bind)
        dev_dir="$sys/bus/pci/devices/$arg3"
        ;;
esac
[[ -n "$dev_dir" && -d "$dev_dir" ]] || exit 1
printf '%s %s %s\n' "$action" "$arg2" "$arg3" >> "$ops"

case "$action" in
    override)
        [[ "${FAIL_OVERRIDE:-}" == "$arg3" ]] && exit 1
        printf '%s\n' "$arg3" > "$dev_dir/driver_override"
        ;;
    clear)
        [[ "${FAIL_CLEAR:-}" == "1" ]] && exit 1
        printf '\n' > "$dev_dir/driver_override"
        ;;
    unbind)
        driver="$arg2"
        [[ "${FAIL_UNBIND:-}" == "$driver" ]] && exit 1
        rm -f "$dev_dir/driver"
        target="$(cat "$dev_dir/driver_override" 2>/dev/null || true)"
        if [[ -n "${AUTO_AFTER_UNBIND:-}" ]]; then
            [[ "${AUTO_AFTER_UNBIND}" == "match_override" ]] || target="$AUTO_AFTER_UNBIND"
            if [[ -n "$target" ]]; then
                ln -s "$sys/bus/pci/drivers/$target" "$dev_dir/driver"
            fi
        fi
        ;;
    bind)
        driver="$arg2"
        [[ "${FAIL_BIND:-}" == "$driver" ]] && exit 1
        ln -s "$sys/bus/pci/drivers/$driver" "$dev_dir/driver"
        ;;
    *) exit 1 ;;
esac
exit 0
