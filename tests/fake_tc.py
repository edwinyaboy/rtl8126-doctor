#!/usr/bin/env python3
"""Stateful fake tc for fixture tests. Qdisc state is stored in FAKE_TC_STATE."""
import os
import sys
from pathlib import Path

FQ_PARAMS = (
    "limit 10000p flow_limit 100p buckets 1024 orphan_mask 1023 bands 3 "
    "priomap 1 2 2 2 1 2 0 0 1 1 1 1 1 1 1 1 "
    "weights 589824 196608 65536 quantum 3028b initial_quantum 15140b "
    "low_rate_threshold 550Kbit refill_delay 40ms timer_slack 10us "
    "horizon 10s horizon_drop offload_horizon 0us"
)
FQ_CODEL_DEFAULT = (
    "limit 10240p flows 1024 quantum 1514 target 5ms interval 100ms "
    "memory_limit 32Mb ecn drop_batch 64"
)


def _normalize_packet_options(kind, params):
    """Mirror real iproute2 7.4 packet-count option syntax.

    tc qdisc show prints packet limits with a trailing "p" (for example
    "limit 10240p"), but tc qdisc add expects the integer ("limit 10240") and
    rejects the displayed suffix with Illegal "limit".  Convert accepted
    integer arguments to the display representation stored in the fake state.
    """
    packet_keys = {"limit"} if kind == "fq_codel" else {"limit", "flow_limit"}
    tokens = params.split()
    out = []
    index = 0
    while index < len(tokens):
        key = tokens[index]
        if key in packet_keys:
            if index + 1 >= len(tokens):
                print(f'Illegal "{key}"', file=sys.stderr)
                return None
            value = tokens[index + 1]
            if not value.isdigit():
                print(f'Illegal "{key}"', file=sys.stderr)
                return None
            out.extend([key, value + "p"])
            index += 2
            continue
        out.append(key)
        index += 1
    return " ".join(out)


def main():
    args = sys.argv[1:]
    log = os.environ.get("FAKE_TC_LOG")
    state_path = Path(os.environ.get("FAKE_TC_STATE", ""))
    while args and args[0] in ("-s", "-d"):
        args.pop(0)
    if args[:2] == ["qdisc", "show"]:
        if state_path.is_file():
            sys.stdout.write(state_path.read_text(encoding="utf-8"))
        return 0
    if args[:2] not in (["qdisc", "replace"], ["qdisc", "add"], ["qdisc", "del"]):
        return 0
    if len(args) < 4 or args[2] != "dev":
        return 0
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write("tc " + " ".join(args) + "\n")
    delay_match = os.environ.get("FAKE_TC_DELAY_MATCH", "")
    delay = os.environ.get("FAKE_TC_DELAY_SECONDS", "")
    if delay_match and delay and delay_match in " ".join(args):
        import time
        time.sleep(float(delay))
    fail = os.environ.get("FAKE_TC_FAIL", "")
    if fail and fail in " ".join(args):
        print("fake tc failure", file=sys.stderr)
        return 1
    rest = args[4:]
    lines = state_path.read_text(encoding="utf-8").splitlines() if state_path.is_file() else []
    root = next((x for x in lines if x.startswith("qdisc ") and x.split()[3:4] == ["root"]), "")
    leaf = next((x for x in lines if x.startswith("qdisc ") and x.split()[3:4] != ["root"]), None)
    if args[1] == "del":
        if rest[:2] == ["parent", "1:1"]:
            if leaf is None:
                print("RTNETLINK answers: No such file or directory", file=sys.stderr)
                return 1
            leaf = None
        else:
            print("Error: unsupported fake tc delete target", file=sys.stderr)
            return 1
        state_path.write_text(root + "\n" + (leaf + "\n" if leaf else ""), encoding="utf-8")
        return 0
    if rest[:1] == ["root"]:
        root = "qdisc mq 1: root "
        if leaf:
            parts = leaf.split()
            leaf = " ".join(["qdisc", parts[1], parts[2], "parent", "1:1"] + parts[5:])
    elif rest[:2] == ["parent", "1:1"]:
        j = 2
        handle_specified = False
        requested_handle = "8001:"
        if rest[j:j + 1] == ["handle"]:
            requested_handle = rest[j + 1]
            handle_specified = True
            j += 2
        kind = rest[j]
        j += 1
        if leaf:
            lp = leaf.split()
            if lp[2] == requested_handle and lp[1] != kind:
                if args[1] == "replace" and handle_specified:
                    print("Error: Invalid qdisc name: must match existing qdisc.", file=sys.stderr)
                    return 1
                if not handle_specified:
                    requested_handle = "8002:"
        if rest[j:j + 1] == ["pacing"]:
            j += 1
        params = " ".join(rest[j:])
        if kind == "fq":
            if params:
                params = _normalize_packet_options(kind, params)
                if params is None:
                    return 1
            if os.environ.get("FAKE_TC_FQ_OUTPUT"):
                params = os.environ["FAKE_TC_FQ_OUTPUT"]
            elif not params:
                params = FQ_PARAMS
        elif kind == "fq_codel":
            if params:
                params = _normalize_packet_options(kind, params)
                if params is None:
                    return 1
            else:
                params = FQ_CODEL_DEFAULT
        leaf = f"qdisc {kind} {requested_handle} parent 1:1 {params}".rstrip() + " "
    else:
        print("unsupported fake tc command: " + " ".join(args), file=sys.stderr)
        return 1
    out = root + "\n" + (leaf + "\n" if leaf else "")
    state_path.write_text(out, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
