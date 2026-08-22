"""Command-line entry point for ASGS."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, TypeVar
from uuid import UUID

import typer
from pydantic import BaseModel, ConfigDict, ValidationError

from asgs import __version__
from asgs.application import (
    AdoptionAuditApplication,
    AsgsApplication,
    attach_workspace,
    bind_workspace,
    scan_workspaces,
    workspace_catalog_path,
)
from asgs.codegraph import cli_runner, evaluate_tiers, read_provider_status
from asgs.commands.init import InitResult, init_project, render_init_summary
from asgs.errors import AsgsError, ErrorCode
from asgs.mcp.models import MigratePlanReply
from asgs.migration.planner import MigratePlanCommand, migrate_plan
import asgs.platform as platform
from asgs.platform import configure_human_stdio
from asgs.project import load_project_context
from asgs.query import Operator, QueryRequest, WhereClause
from asgs.report_output import write_report_bytes
from asgs.schema.models import FieldSpec, FieldType, Registry
from asgs.workspaces import WorkspaceCatalog

app = typer.Typer(no_args_is_help=True)
audit_app = typer.Typer(no_args_is_help=True)
codegraph_app = typer.Typer(no_args_is_help=True)
workspace_app = typer.Typer(no_args_is_help=True)
feedback_app = typer.Typer(no_args_is_help=True)
app.add_typer(audit_app, name="audit")
app.add_typer(codegraph_app, name="codegraph")
app.add_typer(workspace_app, name="workspace")
app.add_typer(feedback_app, name="feedback")

_INTEGER = re.compile(r"^-?(?:0|[1-9]\d*)$")
_ModelT = TypeVar("_ModelT", bound=BaseModel)


class _ErrorEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    ok: bool = False
    error: str
    message: str
    details: object = None


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"asgs {__version__}")
        raise typer.Exit()


@app.callback()
def callback(
    context: typer.Context,
    version: Annotated[
        bool | None,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show the ASGS version and exit.",
        ),
    ] = None,
    project_root: Annotated[
        Path | None,
        typer.Option(
            "--project-root",
            help="ASGS project root or a descendant path (defaults to cwd).",
        ),
    ] = None,
) -> None:
    """Repository-native governance records."""
    context.ensure_object(dict)
    context.obj["project_root"] = project_root if project_root is not None else Path.cwd()


def _project_root(context: typer.Context) -> Path:
    value = context.find_root().obj["project_root"]
    if not isinstance(value, Path):
        raise TypeError("project_root must be a Path")
    return value


def _json_bytes(model: BaseModel) -> bytes:
    serialized = json.dumps(
        model.model_dump(mode="json"),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return serialized.encode("utf-8") + b"\n"


def _write_error(error: AsgsError) -> None:
    envelope = _ErrorEnvelope(
        error=error.code.name,
        message=str(error),
        details=error.details,
    )
    platform.write_json_bytes(_json_bytes(envelope))


def _as_feedback_error(error: Exception) -> AsgsError | None:
    """Map a lazy-imported ``asgs_feedback`` error to a stable ASGS error."""
    try:
        from asgs_feedback.domain.errors import FeedbackError
    except ImportError:
        return None
    if not isinstance(error, FeedbackError):
        return None
    code = {
        "project_unavailable": ErrorCode.INVALID_PROJECT,
        "storage_error": ErrorCode.FILE_IO_ERROR,
    }.get(error.code, ErrorCode.INVALID_PROJECT)
    return AsgsError(code, error.message, details=dict(error.details))


def _run(
    *,
    json_output: bool,
    operation: Callable[[], _ModelT],
    on_success: Callable[[_ModelT, bytes], None] | None = None,
) -> None:
    try:
        result = operation()
        payload = _json_bytes(result)
        if on_success is not None:
            on_success(result, payload)
        if json_output:
            platform.write_json_bytes(payload)
        else:
            typer.echo(json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2))
    except AsgsError as error:
        if json_output:
            _write_error(error)
        else:
            typer.echo(f"{error.code.value}: {error}", err=True)
        raise typer.Exit(code=2) from None


def _application(context: typer.Context) -> AsgsApplication:
    return AsgsApplication.open(_project_root(context))


def _invalid_where(
    raw: str,
    operation: str,
    *,
    record_type_name: str | None = None,
    field_name: str | None = None,
    operator_text: str | None = None,
) -> AsgsError:
    details = {"where": raw, "operation": operation}
    if record_type_name is not None:
        details["type"] = record_type_name
    if field_name is not None:
        details["field"] = field_name
    if operator_text is not None:
        details["operator"] = operator_text
    return AsgsError(
        ErrorCode.INVALID_QUERY,
        "Invalid ASGS query predicate.",
        details=details,
    )


def _query_field(
    raw: str,
    registry: Registry,
    record_type_name: str | None,
    field_name: str,
    operator_text: str,
) -> FieldSpec:
    field = registry.fields.get(field_name)
    if type(field) is not FieldSpec:
        raise _invalid_where(
            raw,
            "unknown_field",
            record_type_name=record_type_name,
            field_name=field_name,
            operator_text=operator_text,
        )
    if record_type_name is None:
        return field
    record_type = registry.record_types.get(record_type_name)
    if record_type is None:
        raise _invalid_where(
            raw,
            "unknown_record_type",
            record_type_name=record_type_name,
            field_name=field_name,
            operator_text=operator_text,
        )
    stored_fields = set(record_type.required) | set(record_type.optional)
    for legacy_shape in record_type.legacy_read.values():
        stored_fields.update(legacy_shape.required)
        stored_fields.update(legacy_shape.optional)
    stored_fields.difference_update(record_type.computed)
    if field_name not in stored_fields:
        raise _invalid_where(
            raw,
            "field_not_declared",
            record_type_name=record_type_name,
            field_name=field_name,
            operator_text=operator_text,
        )
    return field


def _typed_query_value(
    predicate: str,
    raw_value: str,
    field: FieldSpec,
    registry: Registry,
    operator: Operator,
    record_type_name: str | None,
) -> object:
    error_context = {
        "record_type_name": record_type_name,
        "field_name": field.name,
        "operator_text": operator.value,
    }
    if (
        operator is Operator.CONTAINS
        and field.kind != "list"
        and field.kind
        in {
            "object",
            "tagged_union",
        }
    ):
        raise _invalid_where(predicate, "unsupported_operator", **error_context)
    value_kind: str | None
    if field.kind == "list" and operator is Operator.CONTAINS:
        if field.item_type is not None:
            item_type = registry.field_types.get(field.item_type)
            if type(item_type) is not FieldType:
                raise _invalid_where(predicate, "unsupported_field", **error_context)
            value_kind = item_type.kind
        else:
            value_kind = field.item_kind
    else:
        value_kind = field.kind
    if value_kind in {"string", "enum", "reference"}:
        return raw_value
    if operator is Operator.CONTAINS and field.kind != "list":
        raise _invalid_where(predicate, "unsupported_operator", **error_context)
    if value_kind == "boolean":
        if raw_value.casefold() not in {"true", "false"}:
            raise _invalid_where(predicate, "parse_boolean", **error_context)
        return raw_value.casefold() == "true"
    if value_kind == "integer" and _INTEGER.fullmatch(raw_value):
        try:
            return int(raw_value)
        except ValueError:
            pass
    if value_kind == "integer":
        raise _invalid_where(predicate, "parse_integer", **error_context)
    if value_kind in {"float", "number"}:
        if value_kind == "number" and _INTEGER.fullmatch(raw_value):
            try:
                return int(raw_value)
            except ValueError:
                raise _invalid_where(predicate, "parse_number", **error_context) from None
        try:
            numeric_value = float(raw_value)
        except ValueError:
            raise _invalid_where(predicate, f"parse_{value_kind}", **error_context) from None
        if math.isfinite(numeric_value):
            return numeric_value
        raise _invalid_where(predicate, f"parse_{value_kind}", **error_context)
    raise _invalid_where(predicate, "unsupported_field", **error_context)


def _parse_where(raw: str, registry: Registry, record_type_name: str | None) -> WhereClause:
    parts = raw.split(":", 2)
    if len(parts) != 3 or not parts[0] or not parts[1]:
        raise _invalid_where(raw, "split_where")
    field, operator_text, raw_value = parts
    try:
        operator = Operator(operator_text)
    except ValueError:
        raise _invalid_where(
            raw,
            "parse_operator",
            record_type_name=record_type_name,
            field_name=field,
            operator_text=operator_text,
        ) from None
    field_spec = _query_field(raw, registry, record_type_name, field, operator_text)
    if operator is Operator.EXISTS:
        if raw_value.casefold() not in {"true", "false"}:
            raise _invalid_where(
                raw,
                "parse_exists",
                record_type_name=record_type_name,
                field_name=field,
                operator_text=operator_text,
            )
        value: object = raw_value.casefold() == "true"
    else:
        value = _typed_query_value(
            raw,
            raw_value,
            field_spec,
            registry,
            operator,
            record_type_name,
        )
    try:
        return WhereClause(field=field, operator=operator, value=value)
    except ValidationError:
        raise _invalid_where(
            raw,
            "validate_where",
            record_type_name=record_type_name,
            field_name=field,
            operator_text=operator_text,
        ) from None


@app.command("status")
def status_command(
    context: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON bytes.")] = False,
) -> None:
    """Show the loaded project and record counts."""
    _run(json_output=json_output, operation=lambda: _application(context).status())


@app.command("init")
def init_command(
    context: typer.Context,
    project_name: Annotated[
        str | None,
        typer.Option("--name", help="Project name (defaults to the directory name)."),
    ] = None,
    index_file: Annotated[
        str,
        typer.Option(
            "--index-file",
            help="Repository-relative index file receiving the ASGS index block.",
        ),
    ] = "AGENTS.md",
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON bytes.")] = False,
) -> None:
    """Bootstrap or refresh the ASGS managed repository layout at the project root."""
    root = _project_root(context)
    try:
        summary = init_project(root, project_name=project_name, index_file=index_file)
    except AsgsError as error:
        if json_output:
            _write_error(error)
        else:
            typer.echo(f"{error.code.value}: {error}", err=True)
            details = error.details if isinstance(error.details, dict) else {}
            guidance = details.get("guidance")
            if guidance:
                typer.echo(str(guidance), err=True)
        raise typer.Exit(code=2) from None
    if json_output:
        platform.write_json_bytes(_json_bytes(InitResult.from_summary(summary)))
    else:
        typer.echo(render_init_summary(root, summary), nl=False)


@app.command("query")
def query_command(
    context: typer.Context,
    record_type: Annotated[str | None, typer.Option("--type")] = None,
    where: Annotated[list[str], typer.Option("--where")] = [],
    select: Annotated[list[str], typer.Option("--select")] = [],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON bytes.")] = False,
) -> None:
    """Query loaded records with strict predicates."""

    def operation() -> BaseModel:
        opened = _application(context)
        try:
            request = QueryRequest(
                record_type=record_type,
                where=tuple(_parse_where(value, opened.registry, record_type) for value in where),
                select=tuple(select),
            )
        except AsgsError:
            raise
        except ValidationError:
            raise _invalid_where("", "validate_query", record_type_name=record_type) from None
        return opened.query(request)

    _run(json_output=json_output, operation=operation)


@app.command("node")
def node_command(
    context: typer.Context,
    record_id: Annotated[str, typer.Argument(help="Record ID to inspect.")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON bytes.")] = False,
) -> None:
    """Show the deterministic reference graph rooted at one record."""
    _run(
        json_output=json_output,
        operation=lambda: _application(context).node(record_id),
    )


@app.command("explore")
def explore_command(
    context: typer.Context,
    text: Annotated[str, typer.Argument(help="Text to search for.")],
    limit: Annotated[int, typer.Option("--limit", min=1, max=1000)] = 20,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON bytes.")] = False,
) -> None:
    """Explore records using deterministic local scoring."""
    _run(
        json_output=json_output,
        operation=lambda: _application(context).explore(text, limit=limit),
    )


@audit_app.command("adoption")
def audit_adoption_command(
    context: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON bytes.")] = False,
    output: Annotated[Path | None, typer.Option("--output", help="Atomically write JSON.")] = None,
) -> None:
    """Build the read-only legacy adoption report."""
    opened: AdoptionAuditApplication | None = None

    def operation() -> BaseModel:
        nonlocal opened
        opened = AdoptionAuditApplication.open(_project_root(context))
        return opened.report

    def write_output(_result: BaseModel, payload: bytes) -> None:
        if output is not None:
            if opened is None:  # pragma: no cover - operation always assigns before callback.
                raise TypeError("application was not opened")
            write_report_bytes(opened.context, output, payload)

    _run(
        json_output=json_output or output is not None,
        operation=operation,
        on_success=write_output,
    )


@codegraph_app.command("status")
def codegraph_status_command(
    context: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON bytes.")] = False,
) -> None:
    """Report CodeGraph index diagnostics for this checkout."""
    _run(
        json_output=json_output,
        operation=lambda: read_provider_status(runner=cli_runner(_project_root(context))),
    )


@codegraph_app.command("tiers")
def codegraph_tiers_command(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON bytes.")] = False,
) -> None:
    """Report the capability tier assessment of the pinned CodeGraph provider."""
    _run(json_output=json_output, operation=evaluate_tiers)


@workspace_app.command("attach")
def workspace_attach_command(
    context: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON bytes.")] = False,
) -> None:
    """Attach this Git checkout to the machine-local workspace catalog."""
    _run(
        json_output=json_output,
        operation=lambda: attach_workspace(_project_root(context)),
    )


@workspace_app.command("scan")
def workspace_scan_command(
    context: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON bytes.")] = False,
) -> None:
    """Reconcile the catalog against real Git worktrees (read-only)."""
    _run(
        json_output=json_output,
        operation=lambda: scan_workspaces(_project_root(context)),
    )


@workspace_app.command("bind")
def workspace_bind_command(
    context: typer.Context,
    branch: Annotated[str, typer.Argument(help="Branch to bind to the business face.")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON bytes.")] = False,
) -> None:
    """Bind a branch without creating a worktree (zero Git writes)."""
    _run(
        json_output=json_output,
        operation=lambda: bind_workspace(branch, _project_root(context)),
    )


@app.command("migrate")
def migrate_command(
    context: typer.Context,
    plan_id: Annotated[str, typer.Argument(help="Legacy plan record ID to migrate.")],
    request_id: Annotated[str, typer.Option("--request-id", help="Idempotent request ID.")],
    workspace_id: Annotated[str, typer.Option("--workspace-id", help="Attached workspace UUID.")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON bytes.")] = False,
) -> None:
    """Migrate one legacy Plan and its staged tasks into core records atomically."""

    def operation() -> BaseModel:
        root = _project_root(context)
        try:
            workspace_uuid = UUID(workspace_id)
        except ValueError as error:
            raise AsgsError(
                ErrorCode.INVALID_WORKSPACE,
                "Invalid ASGS workspace identity.",
                details={"operation": "migrate", "workspace_id": workspace_id},
            ) from error
        project_context = load_project_context(root)
        catalog = WorkspaceCatalog(workspace_catalog_path())
        command = MigratePlanCommand(
            workspace_id=workspace_uuid,
            request_id=request_id,
            plan_id=plan_id,
        )
        result = migrate_plan(project_context, catalog, command)
        return MigratePlanReply.from_domain(
            {
                "action": "migrate_plan",
                "transaction_id": result.transaction_id,
                "transaction_hash": result.transaction_hash,
                "recovered_transactions": result.recovered_transactions,
                "idempotent": result.idempotent,
                "changes": result.changes,
            }
        )

    _run(json_output=json_output, operation=operation)


@feedback_app.command("scan")
def feedback_scan_command(
    context: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON bytes.")] = False,
) -> None:
    """Scan the docs/feedback and state fallback inboxes and import them."""

    def operation() -> BaseModel:
        from asgs.feedback_scan import scan_feedback_inbox

        try:
            return scan_feedback_inbox(_project_root(context))
        except Exception as error:  # noqa: BLE001 - mapped to a stable ASGS error below.
            converted = _as_feedback_error(error)
            if converted is not None:
                raise converted from None
            raise

    _run(json_output=json_output, operation=operation)


def main() -> None:
    """Run the ASGS command-line application."""
    configure_human_stdio()
    try:
        app()
    except platform.ClosedPipeError:
        platform.silence_stdout_after_closed_pipe()
