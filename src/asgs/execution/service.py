"""Execute one committed TestBinding into committed TestEvidence (Task 4).

``execute_test_binding`` is the closed execution-evidence action of the Phase
3A slice: it takes only a ``binding_id`` (plus the request identity and the
explicit evidence id) and exposes no raw path, mutation, or record editing
surface.  The fixed order is "run outside the lock, attest inside the lock":

1. outside the lock, the committed TestBinding is read and resolved through
   :func:`asgs.execution.catalog.resolve_binding`.  A manual/hybrid binding
   (``manual_only``), missing paths (``paths_missing``), or an unresolvable
   binding (``binding_missing``) raises a stable ``INVALID_RECORD`` diagnostic
   and never produces evidence;
2. the binding's definition digest and the catalog digest (the execution path
   fingerprint that becomes ``TestEvidence.tested_paths_digest``) are computed
   from the same pre-run snapshot;
3. the runner is dispatched by ``test_method`` (pytest/playwright for
   ``framework_test``, script/binary subprocess otherwise); artifacts land
   under ``{state_root}/local/test_runs/{run_id}/`` with ``run_id`` derived
   from the request identity.  When the request already has durable evidence
   (a replay or an interrupted commit), the runner is skipped entirely;
4. under the shared workspace write lock the sequence mirrors
   :func:`asgs.transactions.bundle_writer.commit_mcp_semantic_bundle_action`:
   durable replay wins first (an idempotent replay returns the original
   transaction without re-running or re-writing), then a fresh
   :class:`asgs.application.AsgsApplication` is opened and the stale check
   runs: the binding must still exist, still carry ``expected_revision``, and
   still hash to the pre-run definition digest — any mismatch raises a
   ``binding_changed`` conflict diagnostic and commits no evidence;
5. one TestEvidence create is committed through the same single-create bundle
   shape as :func:`asgs.core_records.completion_service.record_test_evidence`
   (test case / binding identity, definition digests, tested commit and tree
   digest computed under the lock) plus ``tested_paths_digest`` and the
   primary run artifact (coverage.json before junit.xml for pytest-family
   runs, out.log for script/binary runs).

The evidence bundle keeps the Phase 2 ``record_test_evidence`` command name
(the only bundle the mutation policy authorizes for a system-only TestEvidence
create) while its durable request fingerprint is this execution action's own
closed identity (workspace/request/binding/revision/evidence/observed-at,
never runner output), so a replay can prove the original evidence from
immutable v3 history without opening workspace state or re-running the tests.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Sequence
import math
from typing import cast
from uuid import UUID

from asgs.application import AsgsApplication
from asgs.audit.inventory import git_head, git_tree_digest
from asgs.commands import CreateRecordCommand, JsonValue, RecordBundleCommand
from asgs.commands.bundle import RecordBundleIntent, plan_record_bundle
from asgs.core_records.evidence_digest import (
    test_binding_definition_digest,
    test_case_definition_digest,
)
from asgs.core_records.models import TEST_CASE_RECORD_TYPES
from asgs.errors import AsgsError, ErrorCode
from asgs.execution.catalog import ResolvedBinding, catalog_digest, resolve_binding
from asgs.execution.classification import (
    BINDING_CHANGED_FAILURE_CLASS,
    BINDING_MISSING_FAILURE_CLASS,
)
from asgs.execution.runners import (
    RunArtifact,
    RunResult,
    binary_runner,
    pytest_runner,
    script_runner,
)
from asgs.project import ProjectContext
from asgs.records import LoadedRecord
from asgs.records.meta import thaw_json
from asgs.transactions.bundle_evidence import (
    durable_change_from_intent_data,
    inspect_mcp_semantic_bundle_action_evidence,
)
from asgs.transactions.bundle_writer import (
    McpBundleCommitResult,
    build_bundle_plan_from_workspace,
    resolve_requested_bundle_evidence,
)
from asgs.transactions.durable_apply import (
    DurableApplyBoundary,
    apply_durable_plan_locked,
)
from asgs.transactions.evidence import decode_historical_record
from asgs.transactions.hashing import semantic_hash
from asgs.transactions.journal import TransactionJournal
from asgs.transactions.locking import WorkspaceWriteLock, record_revision
from asgs.transactions.mcp_models import McpTransactionPlanV3, derive_mcp_transaction_id
from asgs.transactions.mcp_writer import require_catalog_workspace
from asgs.transactions.preflight import preflight_durable_topology
from asgs.transactions.recovery import _recover_locked
from asgs.transactions.writer import _ensure_quarantined_transactions_do_not_overlap
from asgs.workspaces import WorkspaceCatalog

# The evidence create is the one system-only TestEvidence bundle of Phase 2,
# authorized only under its own command name (mutation_policy); the request
# fingerprint remains this execution action's closed identity.
_EVIDENCE_COMMAND_NAME = "record_test_evidence"
_FINGERPRINT_SCHEMA = "asgs-execute-test-binding-action/v1"
_IDENTITY_FIELDS = frozenset({"id", "type", "_meta"})


def _refuse(binding_id: str, reason: str) -> AsgsError:
    """One stable preflight refusal: never produces evidence."""
    details: dict[str, object] = {"binding_id": binding_id, "reason": reason}
    if reason == "binding_missing":
        details["failure_class"] = BINDING_MISSING_FAILURE_CLASS
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "TestBinding cannot be executed.",
        details=details,
    )


def _binding_changed(
    binding_id: str,
    *,
    expected_revision: int,
    extra: object = None,
) -> AsgsError:
    """One stable stale-check conflict: no evidence is committed."""
    details: dict[str, object] = {
        "binding_id": binding_id,
        "reason": "binding_changed",
        "failure_class": BINDING_CHANGED_FAILURE_CLASS,
        "expected_revision": expected_revision,
    }
    if extra is not None:
        details["detail"] = extra
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "TestBinding changed during execution.",
        details=details,
    )


def _invalid_evidence(evidence_id: str, reason: str) -> AsgsError:
    return AsgsError(
        ErrorCode.INVALID_RECORD,
        "TestEvidence target is invalid.",
        details={"record_id": evidence_id, "reason": reason},
    )


def _validate_call(
    *,
    workspace_id: UUID,
    request_id: str,
    binding_id: str,
    expected_revision: int,
    evidence_id: str,
    observed_at: str,
    timeout_s: float,
    lock_timeout: float,
) -> None:
    if type(workspace_id) is not UUID:
        raise TypeError("workspace_id must be an exact UUID")
    if type(request_id) is not str or not request_id or len(request_id) > 128:
        raise ValueError("request_id must be a non-empty string of at most 128 characters")
    if type(binding_id) is not str or not binding_id:
        raise TypeError("binding_id must be a non-empty string")
    if type(expected_revision) is not int or expected_revision < 1:
        raise ValueError("expected_revision must be a positive integer")
    if type(evidence_id) is not str or not evidence_id:
        raise TypeError("evidence_id must be a non-empty string")
    if type(observed_at) is not str or not observed_at:
        raise TypeError("observed_at must be a non-empty string")
    if type(timeout_s) not in (int, float):
        raise TypeError("timeout_s must be a number")
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("timeout_s must be finite and positive")
    if type(lock_timeout) not in (int, float):
        raise TypeError("lock_timeout must be a number")
    if not math.isfinite(lock_timeout) or lock_timeout < 0:
        raise ValueError("lock_timeout must be finite and non-negative")


def _resolve_execution_target(
    opened: AsgsApplication,
    context: ProjectContext,
    binding_id: str,
) -> tuple[LoadedRecord, ResolvedBinding, str]:
    """Resolve one committed binding and pin its pre-run digests (no writes)."""
    binding = opened.records.by_id.get(binding_id)
    if binding is None or binding.type != "TestBinding":
        raise _refuse(binding_id, "binding_missing")
    resolved = resolve_binding(binding, context)
    if not resolved.executable:
        raise _refuse(binding_id, resolved.reason or "not_executable")
    try:
        binding_digest = test_binding_definition_digest(binding, opened.registry)
    except (TypeError, ValueError) as error:
        raise _refuse(binding_id, "definition_invalid") from error
    return binding, resolved, binding_digest


def _execution_fingerprint(
    *,
    workspace_id: UUID,
    request_id: str,
    binding_id: str,
    expected_revision: int,
    evidence_id: str,
    observed_at: str,
) -> str:
    """Bind durable idempotency to the closed request identity, not runner output."""
    return semantic_hash(
        {
            "schema": _FINGERPRINT_SCHEMA,
            "action": "execute_test_binding",
            "workspace_id": str(workspace_id),
            "request_id": request_id,
            "binding_id": binding_id,
            "expected_revision": expected_revision,
            "evidence_id": evidence_id,
            "observed_at": observed_at,
        }
    )


def _run_binding(
    context: ProjectContext,
    resolved: ResolvedBinding,
    *,
    run_id: str,
    timeout_s: float,
) -> RunResult:
    """Dispatch one resolved binding to its runner (never manual/hybrid)."""
    if resolved.test_method == "framework_test":
        return pytest_runner(
            context,
            run_id=run_id,
            paths=resolved.paths,
            selector=resolved.selector,
            native_test_id=resolved.native_test_id,
            runner_id=resolved.runner_id or "pytest",
            timeout_s=timeout_s,
        )
    if resolved.test_method == "script":
        return script_runner(
            context,
            run_id=run_id,
            paths=resolved.paths,
            build_command_id=resolved.build_command_id,
            native_test_id=resolved.native_test_id,
            timeout_s=timeout_s,
        )
    if resolved.test_method == "binary":
        return binary_runner(
            context,
            run_id=run_id,
            paths=resolved.paths,
            native_test_id=resolved.native_test_id,
            timeout_s=timeout_s,
        )
    raise _refuse(resolved.binding_id, "unknown_test_method")


def _durable_group_present(context: ProjectContext, transaction_id: str) -> bool:
    """Return True when this request already has any durable transaction artifacts.

    A read-only probe used to skip the runner on replay: a committed or
    prepared transaction must never re-run the tests.
    """
    try:
        TransactionJournal(context.state_root).load(transaction_id)
    except (OSError, ValueError):
        return False
    return True


def _primary_artifact(result: RunResult, *, framework: bool) -> RunArtifact | None:
    """Select the evidence artifact by the fixed per-runner-type priority.

    pytest-family runs attest coverage.json before junit.xml (and fall back to
    the out.log); script/binary runs attest out.log before exit_code.txt.
    """
    preferred = ("coverage", "junitxml", "log") if framework else ("log", "exit_code")
    for kind in preferred:
        for artifact in result.artifacts:
            if artifact.kind == kind:
                return artifact
    return result.artifacts[0] if result.artifacts else None


def _stale_check(
    opened: AsgsApplication,
    *,
    binding_id: str,
    expected_revision: int,
    binding_digest_before: str,
) -> None:
    """Reject evidence when the binding changed between the run and the commit."""
    binding = opened.records.by_id.get(binding_id)
    if binding is None or binding.type != "TestBinding":
        raise _binding_changed(
            binding_id, expected_revision=expected_revision, extra="binding_missing"
        )
    actual_revision = record_revision(binding.data)
    if actual_revision != expected_revision:
        raise _binding_changed(
            binding_id,
            expected_revision=expected_revision,
            extra=f"revision={actual_revision}",
        )
    try:
        current_digest = test_binding_definition_digest(binding, opened.registry)
    except (TypeError, ValueError) as error:
        raise _binding_changed(
            binding_id,
            expected_revision=expected_revision,
            extra="definition_unavailable",
        ) from error
    if current_digest != binding_digest_before:
        raise _binding_changed(
            binding_id,
            expected_revision=expected_revision,
            extra="definition_changed",
        )


def _resolved_evidence_bundle(
    opened: AsgsApplication,
    *,
    workspace_id: UUID,
    request_id: str,
    evidence_id: str,
    test_case_id: str,
    test_binding_id: str,
    outcome: str,
    evidence_kind: str,
    observed_at: str,
    tested_paths_digest: str,
    artifact_location: str | None,
    artifact_digest: str | None,
    failure_class: str | None,
) -> RecordBundleCommand:
    """Resolve the one system-only TestEvidence create under lock.

    The bundle mirrors :func:`asgs.core_records.completion_service.record_test_evidence`
    preflight semantics (test case exists, binding exists and matches the test
    case, definition digests computable) and adds ``tested_paths_digest``.
    """
    test_case = opened.records.by_id.get(test_case_id)
    if test_case is None or test_case.type not in TEST_CASE_RECORD_TYPES:
        raise _invalid_evidence(evidence_id, "test_case_missing")
    binding = opened.records.by_id.get(test_binding_id)
    if binding is None or binding.type != "TestBinding":
        raise _invalid_evidence(evidence_id, "test_binding_missing")
    if binding.data.get("test_case_id") != test_case_id:
        raise _invalid_evidence(evidence_id, "binding_test_case_mismatch")
    try:
        case_digest = test_case_definition_digest(test_case, opened.registry)
        binding_digest = test_binding_definition_digest(binding, opened.registry)
    except (TypeError, ValueError) as error:
        raise _invalid_evidence(evidence_id, "definition_digest_unavailable") from error
    fields: dict[str, JsonValue] = {
        "test_case_id": test_case_id,
        "test_binding_id": test_binding_id,
        "test_case_definition_digest": case_digest,
        "test_binding_definition_digest": binding_digest,
        "tested_commit": git_head(opened.context),
        "tested_tree_digest": git_tree_digest(opened.context),
        "outcome": outcome,
        "evidence_kind": evidence_kind,
        "observed_at": observed_at,
        "tested_paths_digest": tested_paths_digest,
    }
    if artifact_location is not None:
        fields["artifact_location"] = artifact_location
    if artifact_digest is not None:
        fields["artifact_digest"] = artifact_digest
    if failure_class is not None:
        fields["failure_class"] = failure_class
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=_EVIDENCE_COMMAND_NAME,
        commands=(
            CreateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type="TestEvidence",
                record_id=evidence_id,
                expected_revision=0,
                fields=fields,
            ),
        ),
    )


def _reconstruct_execution_historical_bundle(
    plan: McpTransactionPlanV3,
    *,
    workspace_id: UUID,
    request_id: str,
    evidence_id: str,
) -> RecordBundleCommand:
    """Reconstruct the one evidence create proven by immutable v3 history."""
    if type(plan) is not McpTransactionPlanV3 or len(plan.mutations) != 1:
        raise ValueError("execution evidence history must be one v3 create mutation")
    mutation = plan.mutations[0]
    if mutation.before_bytes_b64 is not None or mutation.after_bytes_b64 is None:
        raise ValueError("execution evidence history must contain one create mutation")
    try:
        raw_bytes = base64.b64decode(mutation.after_bytes_b64.encode("ascii"), validate=True)
    except (UnicodeError, binascii.Error, ValueError) as error:
        raise ValueError("execution evidence history contains invalid record bytes") from error
    record = decode_historical_record(raw_bytes, mutation.repo_path, state="present")
    if record.record_id != evidence_id or record.record_type != "TestEvidence":
        raise ValueError("execution evidence history create does not match the evidence")
    thawed = thaw_json(record.data)
    if type(thawed) is not dict:
        raise ValueError("execution evidence history create data must be a mapping")
    fields = cast(
        dict[str, JsonValue],
        {key: value for key, value in thawed.items() if key not in _IDENTITY_FIELDS},
    )
    return RecordBundleCommand(
        workspace_id=workspace_id,
        request_id=request_id,
        command_name=_EVIDENCE_COMMAND_NAME,
        commands=(
            CreateRecordCommand(
                workspace_id=workspace_id,
                request_id=request_id,
                record_type="TestEvidence",
                record_id=evidence_id,
                expected_revision=0,
                fields=fields,
            ),
        ),
    )


def _execution_checkpoint(boundary: DurableApplyBoundary) -> None:
    """Test seam for process termination at durable v3 boundaries."""
    del boundary


def _apply_execution_plan(
    context: ProjectContext,
    journal: TransactionJournal,
    plan: McpTransactionPlanV3,
    intent: RecordBundleIntent,
    recovered_transactions: Sequence[str],
) -> McpBundleCommitResult:
    """Apply one already-planned evidence create while the lock is held."""
    transaction_hash = apply_durable_plan_locked(
        context,
        journal,
        plan,
        _execution_checkpoint,
    )
    return McpBundleCommitResult(
        plan.transaction_id,
        transaction_hash,
        recovered_transactions,
        False,
        tuple(
            durable_change_from_intent_data(
                item.operation,
                item.record_id,
                item.record_type,
                item.durable_revision,
                item.durable_state,
                item.durable_data,
            )
            for item in intent.intents
        ),
    )


def execute_test_binding(
    context: ProjectContext,
    catalog: WorkspaceCatalog,
    workspace_id: UUID,
    *,
    request_id: str,
    binding_id: str,
    expected_revision: int,
    evidence_id: str,
    observed_at: str,
    timeout_s: float = 120.0,
    lock_timeout: float = 5.0,
) -> McpBundleCommitResult:
    """Run one committed TestBinding and commit its evidence under the lock.

    The closed action accepts only a ``binding_id``: no raw paths, mutations,
    or record editing.  See the module docstring for the fixed run-then-attest
    order and the stale-check contract.
    """
    _validate_call(
        workspace_id=workspace_id,
        request_id=request_id,
        binding_id=binding_id,
        expected_revision=expected_revision,
        evidence_id=evidence_id,
        observed_at=observed_at,
        timeout_s=timeout_s,
        lock_timeout=lock_timeout,
    )
    transaction_id = derive_mcp_transaction_id(workspace_id, request_id)
    request_fingerprint = _execution_fingerprint(
        workspace_id=workspace_id,
        request_id=request_id,
        binding_id=binding_id,
        expected_revision=expected_revision,
        evidence_id=evidence_id,
        observed_at=observed_at,
    )

    # Phase 1 (no lock, no writes): resolve the committed binding and pin the
    # pre-run digests.  manual/hybrid, missing paths, and unresolvable bindings
    # are refused here and never produce evidence.
    opened = AsgsApplication.open(context.root)
    _binding, resolved, binding_digest_before = _resolve_execution_target(
        opened, context, binding_id
    )
    paths_digest = catalog_digest(resolved)

    # Phase 2 (no lock): run the tests outside the lock.  A request that
    # already has durable artifacts (replay or interrupted commit) skips the
    # runner entirely.
    run_result: RunResult | None = None
    if not _durable_group_present(context, transaction_id):
        run_result = _run_binding(context, resolved, run_id=transaction_id, timeout_s=timeout_s)

    # Phase 3 (lock held): durable replay first, then the stale check and the
    # single evidence create, mirroring commit_mcp_semantic_bundle_action.
    workspace = require_catalog_workspace(context, catalog, workspace_id)
    lock_path = context.state_root / "tmp" / "locks" / "write.lock"
    with WorkspaceWriteLock(lock_path, timeout=lock_timeout):
        journal = TransactionJournal(context.state_root)
        preflight_durable_topology(context)
        recovery = _recover_locked(context, journal, excluded_transaction_id=transaction_id)
        topology = preflight_durable_topology(context)
        historical_matcher = lambda plan: _reconstruct_execution_historical_bundle(  # noqa: E731
            plan,
            workspace_id=workspace_id,
            request_id=request_id,
            evidence_id=evidence_id,
        )
        decision = inspect_mcp_semantic_bundle_action_evidence(
            context,
            topology.groups.get(transaction_id),
            workspace_id=workspace_id,
            request_id=request_id,
            command_name=_EVIDENCE_COMMAND_NAME,
            request_fingerprint=request_fingerprint,
            transaction_id=transaction_id,
            historical_matcher=historical_matcher,
        )
        replay = resolve_requested_bundle_evidence(decision, recovery.committed_transactions)
        if replay is not None:
            return replay

        opened = AsgsApplication.open(context.root)
        _stale_check(
            opened,
            binding_id=binding_id,
            expected_revision=expected_revision,
            binding_digest_before=binding_digest_before,
        )
        if run_result is None:
            # The read-only probe saw durable artifacts but the replay check
            # found none: an impossible state, never commit without a run.
            raise ValueError(
                "execute_test_binding invariant violated: no run result for a new transaction"
            )
        outcome = run_result.outcomes[0]
        artifact = _primary_artifact(
            run_result, framework=(resolved.test_method == "framework_test")
        )
        command = _resolved_evidence_bundle(
            opened,
            workspace_id=workspace_id,
            request_id=request_id,
            evidence_id=evidence_id,
            test_case_id=resolved.test_case_id,
            test_binding_id=resolved.binding_id,
            outcome=outcome.outcome,
            evidence_kind=outcome.evidence_kind,
            observed_at=observed_at,
            tested_paths_digest=paths_digest,
            artifact_location=artifact.path if artifact is not None else None,
            artifact_digest=artifact.digest if artifact is not None else None,
            failure_class=outcome.failure_class,
        )
        intent = plan_record_bundle(opened, command)
        plan = build_bundle_plan_from_workspace(
            workspace,
            opened.context,
            opened.registry,
            command,
            intent,
            request_fingerprint=request_fingerprint,
        )
        _ensure_quarantined_transactions_do_not_overlap(
            context,
            journal,
            plan,
            recovery.quarantined_transactions,
        )
        final_topology = preflight_durable_topology(context)
        final_decision = inspect_mcp_semantic_bundle_action_evidence(
            context,
            final_topology.groups.get(transaction_id),
            workspace_id=workspace_id,
            request_id=request_id,
            command_name=_EVIDENCE_COMMAND_NAME,
            request_fingerprint=request_fingerprint,
            transaction_id=transaction_id,
            historical_matcher=historical_matcher,
        )
        replayed = resolve_requested_bundle_evidence(
            final_decision, recovery.committed_transactions
        )
        if replayed is not None:
            return replayed
        return _apply_execution_plan(
            context,
            journal,
            plan,
            intent,
            recovery.committed_transactions,
        )


__all__ = ["execute_test_binding"]
