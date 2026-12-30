"""Central registry of the repair candidates RTL8126 Doctor may offer.

Only candidates with explicit, allowlisted operations and recoverable state are
enabled. No shell strings are constructed from user/model text.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from enum import Enum


class Risk(str, Enum):
    LOW = "LOW"
    MODERATE = "MODERATE"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


@dataclass(frozen=True)
class RepairCandidate:
    id: str
    description: str
    problem_signatures: tuple[str, ...]
    required_evidence: tuple[str, ...]
    applicability: tuple[str, ...]
    compatibility_restrictions: tuple[str, ...]
    expected_benefit: str
    risk: Risk
    required_privileges: str
    may_interrupt_connectivity: bool
    reboot_required: bool
    preflight_checks: tuple[str, ...]
    snapshot_requirements: tuple[str, ...]
    apply_operation: str
    validation_procedure: tuple[str, ...]
    rollback_operation: str
    persistence_procedure: str
    success_criteria: tuple[str, ...]
    failure_criteria: tuple[str, ...]
    experimental_variable: str | None
    automatic_guided_allowed: bool
    critical_refused: bool = False
    testing_cost: str = "short controlled benchmark baseline + candidate comparison"
    disruptiveness: str = "none"
    implemented: bool = True

    def to_public_dict(self) -> dict:
        data = asdict(self)
        data["risk"] = self.risk.value
        return data


CANDIDATES: tuple[RepairCandidate, ...] = (
    RepairCandidate(
        id="tcp_congestion_bbr",
        description="Switch the runtime TCP congestion-control algorithm to BBR when tcp_bbr support is available.",
        problem_signatures=(
            "tcp.bbr_available_not_active",
            "adaptive.local_retransmissions_high",
            "adaptive.single_stream_low_vs_link",
        ),
        required_evidence=(
            "Diagnostic finding tcp.bbr_available_not_active with tcp_bbr available and current algorithm not BBR",
            "complete benchmark baseline with at least two samples and either a single-stream low-vs-link result or an elevated retransmission hypothesis",
        ),
        applicability=(
            "current runtime tcp_congestion_control is readable and not bbr",
            "tcp_bbr support is available (module/list/loaded diagnostic evidence)",
            "baseline benchmark is COMPLETE and repeatable",
        ),
        compatibility_restrictions=(
            "controlled experiment permits only tcp_congestion_control to differ between baseline and candidate",
            "interface/hardware/endpoint/direction/streams/duration/protocol/driver/kernel/qdisc/offloads/link must match",
        ),
        expected_benefit="May improve congestion-window stability on paths where loss causes collapse; not universally optimal.",
        risk=Risk.MODERATE,
        required_privileges="root (runtime /proc/sys write); no module load/unload",
        may_interrupt_connectivity=False,
        reboot_required=False,
        preflight_checks=(
            "diagnostic report is available for one selected RTL8126 interface",
            "Diagnostics report BBR available and runtime algorithm != bbr",
            "baseline benchmark complete, repeatable and contains at least two samples",
            "runtime congestion-control path is writable",
            "rollback path can write the exact original algorithm",
        ),
        snapshot_requirements=(
            "exact original runtime tcp_congestion_control value",
            "copies of related existing persistent sysctl files (not modified by runtime experiment)",
            "target interface/hardware/environment fingerprints",
        ),
        apply_operation="tcp_set_congestion_control",
        validation_procedure=(
            "after apply, read runtime tcp_congestion_control and require exact target value",
            "run a comparable candidate benchmark with the benchmark tool",
            "compare controlled experiment with only tcp_congestion_control allowed to differ",
        ),
        rollback_operation="tcp_restore_congestion_control",
        persistence_procedure="Not automatic. Explicit separate persistence approval is required before writing persistent boot/runtime files.",
        success_criteria=(
            "candidate benchmark COMPLETE and controlled comparison compatible",
            "median throughput improvement exceeds run-to-run variation with at least two samples per side",
            "no significant stability regression (errors/drops/retransmissions/latency/loss)",
        ),
        failure_criteria=(
            "apply/validation failure",
            "controlled comparison incompatible or rejected",
            "regression or stability regression",
            "inconclusive measurement variability",
        ),
        experimental_variable="tcp_congestion_control",
        automatic_guided_allowed=True,
        disruptiveness="runtime sysctl only; new TCP connections use selected algorithm",
    ),
    RepairCandidate(
        id="qdisc_mq_fq_pacing",
        description="Enable validated fq pacing on an existing mq 1: / fq_codel 8001: 1:1 layout while preserving exact root and leaf handles.",
        problem_signatures=(
            "qdisc recoverable_mq1_fq_codel with fixed handle 8001",
            "adaptive.single_stream_low_vs_link",
            "adaptive.local_retransmissions_high",
        ),
        required_evidence=(
            "Diagnostics show the exact supported recoverable mq 1: root and one fq_codel leaf handle 8001: parent 1:1 with tested/default parameters, or the exact desired target state",
            "exact RTL8126 interface ownership, driver binding, link/operational safety evidence and a verified runtime recovery snapshot",
            "A benchmark baseline is optional and is used only for measured performance comparison; it is not required for configuration eligibility",
        ),
        applicability=(
            "exact recoverable qdisc state: root mq 1:, one fq_codel leaf handle 8001: parent 1:1, parameters matching tested fq_codel state",
            "exact desired reference mq 1: + fq 8001: parent 1:1 pacing state is classified ALREADY_AT_TARGET and no experiment is applied",
            "normal boot mq 0:, custom fq/fq_codel parameters, maxrate and arbitrary/incorrect topologies remain excluded",
        ),
        compatibility_restrictions=(
            "controlled experiment permits only qdisc fingerprint/classification to differ",
            "interface/hardware/endpoint/direction/streams/duration/driver/kernel/TCP/offloads/link must match",
        ),
        expected_benefit="Tests whether fq pacing improves pacing-sensitive TCP behavior; not universally preferable.",
        risk=Risk.MODERATE,
        required_privileges="root (tc qdisc changes)",
        may_interrupt_connectivity=True,
        reboot_required=False,
        preflight_checks=(
            "Diagnostic report available for the selected RTL8126 interface",
            "exact supported recoverable qdisc state captured before apply",
            "tc executable available and qdisc probe succeeds",
            "benchmark baseline, when supplied, is complete and repeatable",
            "rollback command sequence can restore exact root/leaf handles and parameters",
        ),
        snapshot_requirements=(
            "exact original root kind/handle and leaf kind/handle/parent/parameters, preserving fq vs fq_codel",
            "target interface/hardware/environment fingerprints",
        ),
        apply_operation="qdisc_apply_fq_pacing",
        validation_procedure=(
            "after apply, shared qdisc probe must report desired mq 1: + fq 8001: parent 1:1 pacing state",
            "run a comparable candidate benchmark with the benchmark tool",
            "compare controlled experiment with only qdisc allowed to differ",
        ),
        rollback_operation="qdisc_restore_original",
        persistence_procedure="Not automatic. Runtime qdisc repair is never persisted by this candidate; boot/systemd/NetworkManager persistence is intentionally excluded and requires a separate explicit workflow.",
        success_criteria=(
            "resulting qdisc hierarchy matches the complete exact desired target including pacing and no maxrate",
            "interface/device/link/driver/route/NetworkManager and available kernel-log safety checks pass without evidence gaps",
            "runtime recovery journal and original snapshot remain verified",
            "if an optional benchmark baseline is supplied, it also requires a compatible COMPLETE comparison with stable telemetry and improvement exceeding run-to-run variation",
        ),
        failure_criteria=(
            "apply/validation failure or partial hierarchy",
            "missing required post-change safety evidence or degraded interface/link/driver/route/NetworkManager/kernel-log state",
            "snapshot verification failure",
            "incompatible, regressing, unstable or inconclusive optional benchmark comparison",
        ),
        experimental_variable="qdisc",
        automatic_guided_allowed=True,
        disruptiveness="runtime qdisc hierarchy/leaf replacement; may briefly affect traffic",
    ),
    RepairCandidate(
        id="link_autonegotiation_on",
        description="Re-enable Ethernet autonegotiation when the link was forced with autonegotiation disabled.",
        problem_signatures=("link.autonegotiation_disabled", "link.negotiated_speed_below_capability"),
        required_evidence=(
            "Diagnostic finding link.autonegotiation_disabled or negotiated mismatch with observed autoneg=off",
            "captured original speed/duplex/autoneg for exact rollback",
        ),
        applicability=(
            "target link reports Auto-negotiation: off and known numeric speed and Full/Half duplex",
            "ethtool supports reading and setting the target interface",
            "baseline benchmark complete and repeatable",
        ),
        compatibility_restrictions=(
            "controlled experiment permits only link_autoneg/link_speed_mbps/link_duplex to differ",
            "all other benchmark conditions and environment fields must match",
        ),
        expected_benefit="May restore higher negotiated link speed/capability; can interrupt connectivity and may be intentionally forced.",
        risk=Risk.HIGH,
        required_privileges="root (ethtool link negotiation change)",
        may_interrupt_connectivity=True,
        reboot_required=False,
        preflight_checks=(
            "Diagnostic finding requires autonegotiation investigation",
            "original speed/duplex/autoneg captured",
            "ethtool available",
            "baseline benchmark complete and repeatable",
            "independent recovery path or explicit local-console safety gate",
        ),
        snapshot_requirements=(
            "exact original speed_mbps, duplex, autoneg and carrier state",
            "target interface/hardware/environment fingerprints",
        ),
        apply_operation="ethtool_enable_autoneg",
        validation_procedure=(
            "after apply, ethtool reports auto-negotiation on and carrier/speed readable",
            "run comparable candidate benchmark",
            "controlled comparison only permits link negotiation fields to differ",
        ),
        rollback_operation="ethtool_restore_forced_link",
        persistence_procedure="Not automatic; forced-link restoration is runtime only. Persistent network configuration is not edited.",
        success_criteria=(
            "apply/validation succeeds and benchmark controlled comparison compatible",
            "improvement exceeds run-to-run variation without stability regression",
        ),
        failure_criteria=(
            "link/validation failure; rollback required",
            "comparison incompatible, regression, stability regression or inconclusive",
        ),
        experimental_variable="link_autonegotiation",
        automatic_guided_allowed=True,
        disruptiveness="link renegotiation; network connectivity may be interrupted",
    ),
    RepairCandidate(
        id="driver_r8126_binding",
        description="Bind the selected RTL8126 adapter to the available vendor r8126 driver using the existing validated helper/common transaction path.",
        problem_signatures=(
            "driver.bound_to_r8169",
            "log.tx_timeout_or_watchdog",
            "log.rtl_rxtx_empty_cond",
            "link.errors_or_drops",
            "adaptive.local_retransmissions_high",
        ),
        required_evidence=(
            "Diagnostics show RTL8126 bound to r8169 plus concrete symptom evidence (TX timeout/watchdog/FIFO-empty/driver reset/errors or retransmissions)",
            "r8126 module available and recovery r8169 available",
        ),
        applicability=(
            "current bound driver is r8169",
            "r8126 module is available and recovery module r8169 is available/loadable",
            "existing helper and shared common transaction infrastructure present",
            "explicit individual HIGH-risk approval required",
        ),
        compatibility_restrictions=(
            "controlled experiment permits only driver field to differ",
            "kernel/interface/hardware/endpoint/direction/streams/duration/protocol/qdisc/TCP/offloads/link must match",
        ),
        expected_benefit="May resolve r8169-specific TX timeout/FIFO-empty behavior on affected RTL8126; high risk and not assumed universally preferable.",
        risk=Risk.HIGH,
        required_privileges="root (PCI driver binding via existing helper)",
        may_interrupt_connectivity=True,
        reboot_required=False,
        preflight_checks=(
            "Diagnostic symptom evidence exists; r8169 binding alone is insufficient",
            "current driver r8169 and interface present",
            "exact RTL8126 10ec:8126 PCI identity and canonical sysfs ownership",
            "shared installer-equivalent r8126 version/DKMS build/flags/vermagic/loadability and r8169 recovery preflight",
            "existing helper/common files present and executable",
            "baseline benchmark complete and repeatable",
            "explicit individual HIGH-risk approval",
            "BDF-authoritative recovery remains available if the interface disappears or is renamed",
        ),
        snapshot_requirements=(
            "exact original driver/override binding state for selected PCI device",
            "original driver binding and recovery driver availability",
            "target interface/hardware/environment fingerprints",
        ),
        apply_operation="driver_bind_r8126",
        validation_procedure=(
            "after apply, selected PCI device driver link must be r8126",
            "recovery r8169 must remain available",
            "run comparable candidate benchmark",
            "controlled experiment permits only driver to differ",
        ),
        rollback_operation="driver_restore_r8169",
        persistence_procedure="Not automatic; the existing installer/service persistence is separate and requires explicit approval. The repair workflow does not persist this runtime binding.",
        success_criteria=(
            "r8126 binding validated and recovery path available",
            "controlled benchmark comparison compatible and improvement exceeds variation",
            "no stability regression",
        ),
        failure_criteria=(
            "driver preflight/apply validation failure",
            "benchmark incompatible/regression/stability regression/inconclusive",
            "rollback failure retains snapshot and requires manual recovery",
        ),
        experimental_variable="driver",
        automatic_guided_allowed=True,
        disruptiveness="PCI driver handoff; network interruption expected",
    ),
    RepairCandidate(
        id="critical_boot_driver_blacklist",
        description="Modify kernel boot/module blacklist or bootloader configuration for driver selection (excluded, critical risk).",
        problem_signatures=("driver.bound_to_r8169", "driver.unexpected"),
        required_evidence=("Never automatically eligible; requires manual bootloader/module configuration workflow outside this tool",),
        applicability=("Never automatically applicable",),
        compatibility_restrictions=("Not permitted as an experiment; would undermine recovery path",),
        expected_benefit="Not offered; critical boot changes can eliminate recovery access.",
        risk=Risk.CRITICAL,
        required_privileges="root + manual console recovery",
        may_interrupt_connectivity=True,
        reboot_required=True,
        preflight_checks=("refused always",),
        snapshot_requirements=("bootloader/kernel command line and initramfs (manual only)",),
        apply_operation="excluded_critical",
        validation_procedure=("not applicable",),
        rollback_operation="excluded_critical",
        persistence_procedure="Excluded; manual bootloader/initramfs workflow only.",
        success_criteria=("never executed by the repair workflow",),
        failure_criteria=("always refused",),
        experimental_variable=None,
        automatic_guided_allowed=False,
        critical_refused=True,
        testing_cost="not executable",
        disruptiveness="critical boot-time connectivity risk",
        implemented=False,
    ),
)

REGISTRY: dict[str, RepairCandidate] = {candidate.id: candidate for candidate in CANDIDATES}


def get_candidate(candidate_id: str) -> RepairCandidate:
    if candidate_id not in REGISTRY:
        raise KeyError(f"unknown repair candidate: {candidate_id}")
    return REGISTRY[candidate_id]


def list_candidates(include_critical: bool = False) -> list[RepairCandidate]:
    return [
        candidate for candidate in CANDIDATES
        if include_critical or candidate.risk is not Risk.CRITICAL
    ]
