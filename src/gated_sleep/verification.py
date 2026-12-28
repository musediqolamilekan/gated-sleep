"""Pure domain verification logic for memory admission decisions.

This module has no database or web-framework dependencies. It evaluates a
``VerificationRequest`` against an authoritative immutable ``MemorySnapshot``
and produces a ``VerificationResult`` with explicit check outcomes and reasons.
"""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from typing import Protocol

from gated_sleep.models import (
    AdmissionDecision,
    CheckResult,
    ContextCompleteness,
    VerificationRequest,
    VerificationResult,
)
from gated_sleep.state import MemorySnapshot
from gated_sleep.update_engine import MemoryUpdateError, apply_updates


class Verifier(Protocol):
    """Protocol for pluggable memory verification strategies."""

    def verify(
        self,
        request: VerificationRequest,
        snapshot: MemorySnapshot,
    ) -> VerificationResult:
        """Evaluate ``request`` against ``snapshot`` and return a decision."""


def _dry_run_version(current_version: str) -> str:
    return f"{current_version}__verification_dry_run"


class DefaultMemoryVerifier:
    """Conservative deterministic verifier built on existing domain rules.

    Decision rules:
    - Any hard check failure (``version_match``, ``evidence_presence``,
      ``update_applicability``) yields ``AdmissionDecision.REJECT``.
    - Partial or unknown context completeness (or ``omitted_memory_count > 0``)
      yields ``AdmissionDecision.QUARANTINE`` — never an automatic ``COMMIT``.
    - Only requests passing every check return ``AdmissionDecision.COMMIT``.
    """

    def verify(
        self,
        request: VerificationRequest,
        snapshot: MemorySnapshot,
        *,
        available_evidence_ids: AbstractSet[str] | None = None,
    ) -> VerificationResult:
        checks: list[CheckResult] = []
        reject_reasons: list[str] = []
        quarantine_reasons: list[str] = []

        # 1. Version match against the authoritative snapshot.
        version_ok = request.expected_memory_version == snapshot.version
        if version_ok:
            checks.append(
                CheckResult(
                    check_name="version_match",
                    passed=True,
                    explanation=(
                        f"Expected version {request.expected_memory_version!r} "
                        f"matches snapshot version {snapshot.version!r}."
                    ),
                )
            )
        else:
            reason = (
                f"Stale memory version: expected {request.expected_memory_version!r}, "
                f"but authoritative snapshot is {snapshot.version!r}."
            )
            checks.append(
                CheckResult(
                    check_name="version_match",
                    passed=False,
                    explanation=reason,
                )
            )
            reject_reasons.append(reason)

        # 2. Context completeness — incomplete/unknown context must never auto-COMMIT.
        completeness = request.context_manifest.completeness
        omitted_count = request.context_manifest.omitted_memory_count
        context_ok = (
            completeness == ContextCompleteness.COMPLETE
            and omitted_count == 0
        )
        if context_ok:
            checks.append(
                CheckResult(
                    check_name="context_completeness",
                    passed=True,
                    explanation="Context manifest is complete with no omitted memories.",
                )
            )
        else:
            reason = (
                f"Incomplete context prevents automatic commit "
                f"(completeness={completeness.value}, omitted_memory_count={omitted_count})."
            )
            checks.append(
                CheckResult(
                    check_name="context_completeness",
                    passed=False,
                    explanation=reason,
                )
            )
            quarantine_reasons.append(reason)

        # 3. Evidence presence for every update in the batch.
        effective_evidence = set(available_evidence_ids or ()) | {
            item.evidence_id for item in request.evidence
        }
        missing_evidence = sorted(
            {
                ev_id
                for upd in request.updates
                for ev_id in upd.evidence_ids
                if ev_id not in effective_evidence
            }
        )
        if not missing_evidence:
            checks.append(
                CheckResult(
                    check_name="evidence_presence",
                    passed=True,
                    explanation="All update evidence references are present.",
                )
            )
        else:
            reason = f"Missing evidence references: {missing_evidence}."
            checks.append(
                CheckResult(
                    check_name="evidence_presence",
                    passed=False,
                    explanation=reason,
                )
            )
            reject_reasons.append(reason)

        # 4. Dry-run update applicability using the unmodified update engine.
        if not version_ok:
            checks.append(
                CheckResult(
                    check_name="update_applicability",
                    passed=False,
                    explanation="Skipped applicability dry-run due to stale version mismatch.",
                )
            )
        else:
            try:
                apply_updates(
                    snapshot=snapshot,
                    updates=request.updates,
                    available_evidence_ids=effective_evidence,
                    new_version=_dry_run_version(snapshot.version),
                    expected_version=request.expected_memory_version,
                )
                checks.append(
                    CheckResult(
                        check_name="update_applicability",
                        passed=True,
                        explanation="All proposed updates apply cleanly to the current snapshot.",
                    )
                )
            except MemoryUpdateError as exc:
                reason = f"Update batch cannot be applied: {exc}"
                checks.append(
                    CheckResult(
                        check_name="update_applicability",
                        passed=False,
                        explanation=reason,
                    )
                )
                reject_reasons.append(reason)

        if reject_reasons:
            decision = AdmissionDecision.REJECT
            reasons = tuple(reject_reasons + quarantine_reasons)
        elif quarantine_reasons:
            decision = AdmissionDecision.QUARANTINE
            reasons = tuple(quarantine_reasons)
        else:
            decision = AdmissionDecision.COMMIT
            reasons = ()

        return VerificationResult(
            request_id=request.request_id,
            decision=decision,
            checks=tuple(checks),
            reasons=reasons,
            verified_memory_version=snapshot.version,
        )
