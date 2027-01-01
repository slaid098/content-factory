"""Enqueue production items and run one pass of one recipe step with cubes.

The runner is the service layer between the generic item queue of
:mod:`content_factory.db.production_items` and the cube contract. Enqueueing
is idempotent and creates the first step row per item and variant; a pass
claims a bounded batch of one step, resolves ``$step`` markers against the
saved outputs of earlier steps of the same item, invokes the cube once and
commits each item outcome with its journal event in one transaction. The
next step is only enqueued as ``queued`` and never executed in the same pass.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from loguru import logger

from content_factory.db import production_items as queue
from content_factory.exceptions.cubes import CubePermanentError, CubeTransientError
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.cubes.contract import (
    Cube,
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
)
from content_factory.schemas.cubes.recipe import RecipePlan, RecipeStep, RecipeVariant
from content_factory.schemas.cubes.runner import (
    EnqueueItem,
    EnqueueReport,
    StepPassReport,
)
from content_factory.schemas.database.port import Connection
from content_factory.services.cubes.service import run_batch
from content_factory.utils.fields import require_text

_STALE_REASON = "захват шага просрочен: воркер не завершил работу"
_MARKER_KEYS = frozenset({"$step", "output"})


@dataclass(frozen=True, slots=True)
class _VariantSpec:
    """Validated variant id and ordered step ids."""

    variant_id: str
    step_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _NormalizedItem:
    """Validated item data ready to insert."""

    item_key: str
    inputs: dict[str, Any]
    state: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _ResolveContext:
    """Lookup scope of ``$step`` markers of one claimed item."""

    profile_id: str
    variant_id: str
    item_key: str
    prior_ids: frozenset[str]


class _ItemInputError(Exception):
    """One item cannot be executed because its inputs are not ready or broken."""

    def __init__(self, reason: str, *, pending: bool = False) -> None:
        """Store the failure reason and whether the item must only wait."""
        super().__init__(reason)
        self.reason = reason
        self.pending = pending


def enqueue_items(
    connection: Connection,
    profile_id: str,
    variants: Sequence[RecipeVariant | RecipePlan],
    items: Sequence[EnqueueItem | Mapping[str, Any]],
    now: datetime,
    *,
    selected_variants: Sequence[str] | None = None,
) -> EnqueueReport:
    """Enqueue every item for every selected variant's first step.

    Validation runs before the first write: an empty recipe variant, an
    unknown selected variant, a broken item key or a non-JSON input mapping
    aborts the call without a partial enqueue. A repeated call leaves the
    existing rows untouched and reports them as skipped.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier.
        variants: Loaded recipe variants or their dry-run plans.
        items: Items with a unique non-empty ``item_key`` and JSON mapping
            ``inputs`` (an optional JSON ``state`` mapping is accepted too).
        now: Moment of enqueue.
        selected_variants: Optional variant ids to enqueue; every passed
            variant when omitted. An unknown id is a recipe error.

    Returns:
        Counters of created and already existing rows.

    Raises:
        ProfileError: The recipe list is empty, a variant has no steps, a
            variant id repeats or a selected variant is unknown.
        ValueError: An item key is empty or repeated, or an inputs/state
            value is not a JSON mapping.
    """
    profile = require_text(profile_id, "profile_id")
    specs = _variant_specs(variants, selected_variants)
    normalized = _normalize_items(items)
    if not normalized:
        return EnqueueReport()
    created = 0
    skipped = 0
    try:
        for spec in specs:
            first_step = spec.step_ids[0]
            for item in normalized:
                inserted = queue.enqueue(
                    connection,
                    profile_id=profile,
                    variant_id=spec.variant_id,
                    item_key=item.item_key,
                    step_id=first_step,
                    inputs=item.inputs,
                    state=item.state,
                    now=now,
                )
                if inserted:
                    created += 1
                else:
                    skipped += 1
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return EnqueueReport(created=created, skipped=skipped)


def _step_position(
    variant: RecipeVariant,
    step: RecipeStep,
) -> tuple[_VariantSpec, int, RecipeStep | None]:
    """Validate the variant and locate *step* and its successor."""
    spec = _variant_specs((variant,), None)[0]
    try:
        index = spec.step_ids.index(step.id)
    except ValueError as ex:
        raise ProfileError(f"шаг {step.id!r} не найден в варианте {variant.id!r}") from ex
    next_step = variant.steps[index + 1] if index + 1 < len(variant.steps) else None
    return spec, index, next_step


def _claim_pass(
    connection: Connection,
    *,
    profile_id: str,
    variant: RecipeVariant,
    step: RecipeStep,
    lease_owner: str,
    limit: int,
    now: datetime,
    lease_ttl: timedelta,
    item_key: str | None = None,
) -> tuple[int, list[queue.ProductionItem]]:
    """Release stale leases and claim a bounded batch, committing the pass."""
    try:
        released = queue.release_stale(
            connection,
            now=now,
            reason=_STALE_REASON,
            profile_id=profile_id,
            variant_id=variant.id,
            step_id=step.id,
        )
        claimed = queue.claim(
            connection,
            profile_id=profile_id,
            owner=lease_owner,
            now=now,
            limit=limit,
            variant_id=variant.id,
            step_id=step.id,
            item_key=item_key,
            lease_ttl=lease_ttl,
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return released, claimed


def _prepare_items(
    connection: Connection,
    *,
    claimed: Sequence[queue.ProductionItem],
    step: RecipeStep,
    prior_ids: frozenset[str],
    lease_owner: str,
    now: datetime,
) -> tuple[list[CubeItem], dict[str, queue.ProductionItem], int, int]:
    """Build resolved cube inputs; wait for queued prior steps, fail broken ones."""
    failed = 0
    retried = 0
    cube_items: list[CubeItem] = []
    by_key: dict[str, queue.ProductionItem] = {}
    for row in claimed:
        resolve_ctx = _ResolveContext(
            profile_id=row.profile_id,
            variant_id=row.variant_id,
            item_key=row.item_key,
            prior_ids=prior_ids,
        )
        try:
            inputs = _build_item_inputs(connection, row, step, resolve_ctx)
        except _ItemInputError as ex:
            applied = _change_reason(
                connection,
                row,
                owner=lease_owner,
                now=now,
                action=queue.mark_retry if ex.pending else queue.mark_failed,
                reason=ex.reason,
            )
            if applied and ex.pending:
                retried += 1
            elif applied:
                failed += 1
            continue
        cube_items.append(CubeItem(key=row.item_key, inputs=inputs, state=row.state))
        by_key[row.item_key] = row
    return cube_items, by_key, failed, retried


def _handle_batch_error(
    connection: Connection,
    *,
    rows: Sequence[queue.ProductionItem],
    owner: str,
    now: datetime,
    step_id: str,
    error: BaseException,
    permanent: bool,
) -> int:
    """Map a whole-batch exception to retry or failed for every row."""
    transient = not permanent and isinstance(error, CubeTransientError)
    reason = _reason_text(error) if permanent or transient else f"{type(error).__name__}: {error}"
    action = queue.mark_failed if permanent else queue.mark_retry
    applied = _apply_batch(
        connection,
        rows=rows,
        owner=owner,
        now=now,
        reason=reason,
        action=action,
    )
    log = logger.bind(
        profile_id=rows[0].profile_id,
        variant_id=rows[0].variant_id,
        step_id=step_id,
        error=str(error),
        error_type=type(error).__name__,
    )
    if permanent:
        log.error("Постоянная ошибка кубика шага {}: {}", step_id, reason)
    elif transient:
        log.warning("Временная ошибка кубика шага {}: {}", step_id, reason)
    else:
        log.warning("Неожиданная ошибка кубика шага {}: {}", step_id, reason)
    return applied


def _apply_outcome(
    connection: Connection,
    *,
    outcome: CubeOutcome,
    row: queue.ProductionItem,
    lease_owner: str,
    now: datetime,
    step: RecipeStep,
    next_step: RecipeStep | None,
) -> str | None:
    """Apply one cube outcome and return its counter key when applied."""
    status = outcome.status
    if status is CubeOutcomeStatus.OK:
        try:
            applied = _apply_ok(
                connection,
                row=row,
                lease_owner=lease_owner,
                now=now,
                outputs=outcome.outputs,
                next_step=next_step,
            )
        except ValueError as ex:
            reason = f"некорректные outputs шага {step.id}: {ex}"
            changed = _change_reason(
                connection,
                row,
                owner=lease_owner,
                now=now,
                action=queue.mark_failed,
                reason=reason,
            )
            return "failed" if changed else None
        return "ok" if applied else None
    actions: dict[CubeOutcomeStatus, tuple[str, Callable[..., bool]]] = {
        CubeOutcomeStatus.REJECTED: ("rejected", queue.mark_rejected),
        CubeOutcomeStatus.RETRY: ("retry", queue.mark_retry),
    }
    counter, action = actions.get(status, ("failed", queue.mark_failed))
    changed = _change_reason(
        connection,
        row,
        owner=lease_owner,
        now=now,
        action=action,
        reason=_outcome_reason(outcome.reason),
    )
    return counter if changed else None


def _apply_outcomes(
    connection: Connection,
    *,
    outcomes: Sequence[CubeOutcome],
    by_key: Mapping[str, queue.ProductionItem],
    lease_owner: str,
    now: datetime,
    step: RecipeStep,
    next_step: RecipeStep | None,
) -> tuple[int, int, int, int]:
    """Apply each cube outcome and accumulate ok/rejected/retry/failed."""
    counters = {"ok": 0, "rejected": 0, "retry": 0, "failed": 0}
    for outcome in outcomes:
        kind = _apply_outcome(
            connection,
            outcome=outcome,
            row=by_key[outcome.key],
            lease_owner=lease_owner,
            now=now,
            step=step,
            next_step=next_step,
        )
        if kind is not None:
            counters[kind] += 1
    return counters["ok"], counters["rejected"], counters["retry"], counters["failed"]


def _execute_batch(
    connection: Connection,
    *,
    cube_items: Sequence[CubeItem],
    by_key: Mapping[str, queue.ProductionItem],
    cube: Cube,
    config: Mapping[str, Any],
    context: CubeContext,
    lease_owner: str,
    now: datetime,
    step: RecipeStep,
    next_step: RecipeStep | None,
) -> tuple[int, int, int, int]:
    """Invoke the cube once and map its result or exception to counters."""
    rows = [by_key[item.key] for item in cube_items]
    try:
        result = run_batch(cube, cube_items, config, context=context)
    except CubePermanentError as ex:
        failed = _handle_batch_error(
            connection,
            rows=rows,
            owner=lease_owner,
            now=now,
            step_id=step.id,
            error=ex,
            permanent=True,
        )
        return 0, 0, 0, failed
    except Exception as ex:
        retry = _handle_batch_error(
            connection,
            rows=rows,
            owner=lease_owner,
            now=now,
            step_id=step.id,
            error=ex,
            permanent=False,
        )
        return 0, 0, retry, 0
    return _apply_outcomes(
        connection,
        outcomes=result.outcomes,
        by_key=by_key,
        lease_owner=lease_owner,
        now=now,
        step=step,
        next_step=next_step,
    )


def run_step_pass(
    connection: Connection,
    profile_id: str,
    variant: RecipeVariant,
    step: RecipeStep,
    cube: Cube,
    config: Mapping[str, Any],
    context: CubeContext,
    limit: int,
    now: datetime,
    *,
    owner: str | None = None,
    item_key: str | None = None,
    lease_ttl: timedelta = queue.DEFAULT_LEASE_TTL,
) -> StepPassReport:
    """Run one bounded pass of one recipe step with *cube*.

    Stale leases of the step are released first, then at most ``limit`` rows
    are claimed. For each claimed row the effective inputs merge the carried
    item inputs with the step inputs and resolve ``$step`` markers against
    the saved outputs of earlier steps of the same item. The cube is invoked
    once with the whole batch; an empty claim never calls it. Every outcome
    is committed per item together with its journal event. The next step of a
    successful item is only enqueued as ``queued``.

    Args:
        connection: Open connection to the operational database.
        profile_id: Profile identifier.
        variant: Loaded recipe variant containing *step*.
        step: Recipe step to execute.
        cube: Cube instance to run.
        config: Shared static configuration passed to the cube.
        context: Directories available to the cube.
        limit: Maximum number of rows claimed in this pass.
        now: Moment of the pass.
        owner: Lease owner; a generated identifier when omitted.
        item_key: Optional item filter for a worker that already owns one item.
        lease_ttl: Lifetime of claimed leases.

    Returns:
        Counters, progressed flag and stable code of the pass.

    Raises:
        ProfileError: The variant has no steps or does not contain *step*.
    """
    spec, index, next_step = _step_position(variant, step)
    if limit <= 0:
        return StepPassReport()
    lease_owner = require_text(owner or f"cube-pass-{uuid4().hex}", "owner")
    released, claimed = _claim_pass(
        connection,
        profile_id=profile_id,
        variant=variant,
        step=step,
        lease_owner=lease_owner,
        limit=limit,
        now=now,
        lease_ttl=lease_ttl,
        item_key=item_key,
    )
    if not claimed:
        return StepPassReport(released=released)
    pass_context = _pass_context(
        context,
        profile_id=profile_id,
        variant=variant,
        step=step,
    )
    bound = _bind_state(pass_context, connection, claimed, owner=lease_owner, now=now)
    try:
        return _run_claimed(
            connection,
            claimed=claimed,
            spec=spec,
            index=index,
            step=step,
            next_step=next_step,
            cube=cube,
            config=config,
            context=pass_context,
            lease_owner=lease_owner,
            now=now,
            released=released,
        )
    finally:
        if bound:
            _release_state(pass_context)


def _pass_context(
    context: CubeContext,
    *,
    profile_id: str,
    variant: RecipeVariant,
    step: RecipeStep,
) -> CubeContext:
    """Return a copy of the cube context carrying the pass identity."""
    content_type = getattr(variant.type, "value", variant.type)
    return context.model_copy(
        update={
            "owner_id": profile_id,
            "variant_id": variant.id,
            "step_id": step.id,
            "content_type": str(content_type),
        }
    )


def _bind_state(
    context: CubeContext,
    connection: Connection,
    claimed: Sequence[queue.ProductionItem],
    *,
    owner: str,
    now: datetime,
) -> bool:
    """Bind the durable item-state port to the claimed rows of this pass."""
    bind = getattr(context.state, "bind", None)
    if not callable(bind):
        return False
    bind(connection, claimed, owner=owner, now=now)
    return True


def _release_state(context: CubeContext) -> None:
    """Release the durable item-state port after the cube batch finishes."""
    release = getattr(context.state, "release", None)
    if callable(release):
        release()


def _run_claimed(
    connection: Connection,
    *,
    claimed: Sequence[queue.ProductionItem],
    spec: _VariantSpec,
    index: int,
    step: RecipeStep,
    next_step: RecipeStep | None,
    cube: Cube,
    config: Mapping[str, Any],
    context: CubeContext,
    lease_owner: str,
    now: datetime,
    released: int,
) -> StepPassReport:
    """Prepare and execute one claimed batch, returning its counters."""
    cube_items, by_key, failed, retried = _prepare_items(
        connection,
        claimed=claimed,
        step=step,
        prior_ids=frozenset(spec.step_ids[:index]),
        lease_owner=lease_owner,
        now=now,
    )
    if not cube_items:
        return StepPassReport(
            claimed=len(claimed),
            retry=retried,
            failed=failed,
            released=released,
        )
    ok, rejected, retry, batch_failed = _execute_batch(
        connection,
        cube_items=cube_items,
        by_key=by_key,
        cube=cube,
        config=config,
        context=context,
        lease_owner=lease_owner,
        now=now,
        step=step,
        next_step=next_step,
    )
    return StepPassReport(
        claimed=len(claimed),
        ok=ok,
        rejected=rejected,
        retry=retry + retried,
        failed=failed + batch_failed,
        released=released,
    )


def _apply_ok(
    connection: Connection,
    *,
    row: queue.ProductionItem,
    lease_owner: str,
    now: datetime,
    outputs: Mapping[str, Any],
    next_step: RecipeStep | None,
) -> bool:
    """Commit an ok outcome: final done or advance to the next step."""
    if next_step is None:
        return _transition(
            connection,
            lambda: queue.mark_ok(
                connection,
                profile_id=row.profile_id,
                variant_id=row.variant_id,
                item_key=row.item_key,
                step_id=row.step_id,
                owner=lease_owner,
                now=now,
                outputs=outputs,
                final=True,
            ),
        )
    current = queue.get_item(
        connection,
        profile_id=row.profile_id,
        variant_id=row.variant_id,
        item_key=row.item_key,
        step_id=row.step_id,
    )
    carried_state = row.state if current is None else current.state
    return _transition(
        connection,
        lambda: queue.advance(
            connection,
            profile_id=row.profile_id,
            variant_id=row.variant_id,
            item_key=row.item_key,
            step_id=row.step_id,
            owner=lease_owner,
            now=now,
            outputs=outputs,
            next_step_id=next_step.id,
            next_inputs=row.inputs,
            next_state=carried_state,
        ),
    )


def _apply_batch(
    connection: Connection,
    *,
    rows: Sequence[queue.ProductionItem],
    owner: str,
    now: datetime,
    reason: str,
    action: Callable[..., bool],
) -> int:
    """Apply one batch-level failure or retry to every still running row."""
    applied = 0
    for row in rows:
        changed = _change_reason(
            connection,
            row,
            owner=owner,
            now=now,
            action=action,
            reason=reason,
        )
        if changed:
            applied += 1
    return applied


def _change_reason(
    connection: Connection,
    row: queue.ProductionItem,
    *,
    owner: str,
    now: datetime,
    action: Callable[..., bool],
    reason: str,
) -> bool:
    """Commit one reason-carrying conditional transition of *row*."""

    def apply() -> bool:
        changed = action(
            connection,
            profile_id=row.profile_id,
            variant_id=row.variant_id,
            item_key=row.item_key,
            step_id=row.step_id,
            owner=owner,
            now=now,
            reason=reason,
        )
        return bool(changed)

    return _transition(connection, apply)


def _transition(connection: Connection, action: Callable[[], bool]) -> bool:
    """Run one conditional transition and commit or roll it back."""
    try:
        changed = action()
        connection.commit()
        return changed
    except BaseException:
        connection.rollback()
        raise


def _outcome_reason(reason: str | None) -> str:
    """Return the validated non-ok reason or a safe fallback."""
    if reason is not None and reason.strip():
        return reason
    return "исход кубика без причины"


def _reason_text(ex: BaseException) -> str:
    """Return a non-empty description of a batch exception."""
    text = str(ex).strip()
    return text if text else type(ex).__name__


def _variant_specs(
    variants: Sequence[RecipeVariant | RecipePlan],
    selected_variants: Sequence[str] | None,
) -> tuple[_VariantSpec, ...]:
    """Validate variants and return the selected ones in order."""
    if not variants:
        raise ProfileError("нет вариантов рецепта")
    specs: list[_VariantSpec] = []
    seen: set[str] = set()
    for variant in variants:
        variant_id = variant.id if isinstance(variant, RecipeVariant) else variant.variant_id
        if not isinstance(variant_id, str) or not variant_id.strip():
            raise ProfileError("вариант без непустого id")
        if variant_id in seen:
            raise ProfileError(f"повтор варианта {variant_id!r}")
        seen.add(variant_id)
        if not variant.steps:
            raise ProfileError(f"вариант {variant_id!r}: steps пуст")
        step_ids: list[str] = []
        for step in variant.steps:
            step_id = step.id
            if not isinstance(step_id, str) or not step_id.strip():
                raise ProfileError(f"вариант {variant_id!r}: шаг без непустого id")
            step_ids.append(step_id)
        if len(set(step_ids)) != len(step_ids):
            raise ProfileError(f"вариант {variant_id!r}: повтор id шага")
        specs.append(_VariantSpec(variant_id=variant_id, step_ids=tuple(step_ids)))
    if selected_variants is None:
        return tuple(specs)
    selected_ids = list(selected_variants)
    if not selected_ids:
        raise ProfileError("не выбран ни один вариант")
    by_id = {spec.variant_id: spec for spec in specs}
    chosen: list[_VariantSpec] = []
    seen_chosen: set[str] = set()
    for variant_id in selected_ids:
        if not isinstance(variant_id, str) or not variant_id.strip():
            raise ProfileError("неизвестный вариант: пустой id")
        spec = by_id.get(variant_id)
        if spec is None:
            raise ProfileError(f"неизвестный вариант {variant_id!r}")
        if variant_id in seen_chosen:
            continue
        seen_chosen.add(variant_id)
        chosen.append(spec)
    return tuple(chosen)


def _normalize_items(
    items: Sequence[EnqueueItem | Mapping[str, Any]],
) -> tuple[_NormalizedItem, ...]:
    """Validate all item keys and JSON mappings before any write."""
    normalized: list[_NormalizedItem] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, EnqueueItem):
            key_value: object = item.item_key
            inputs_value: object = item.inputs
            state_value: object = item.state
        elif isinstance(item, Mapping):
            if "item_key" not in item:
                raise ValueError("элемент без item_key")
            key_value = item["item_key"]
            inputs_value = item.get("inputs", {})
            state_value = item.get("state", {})
        else:
            raise ValueError("элемент должен быть EnqueueItem или словарём")
        item_key = require_text(key_value, "item_key")
        if item_key in seen:
            raise ValueError(f"повтор item_key {item_key!r} в вызове")
        seen.add(item_key)
        inputs = queue.validate_json_mapping(inputs_value, f"inputs[{item_key}]")
        state = queue.validate_json_mapping(
            {} if state_value is None else state_value,
            f"state[{item_key}]",
        )
        normalized.append(_NormalizedItem(item_key=item_key, inputs=inputs, state=state))
    return tuple(normalized)


def _merge_node(base: object, overlay: object) -> object:
    """Merge step inputs over carried item inputs without mutating either.

    A ``$step`` marker is atomic and replaces a value of the same key rather
    than merging with it.
    """
    if isinstance(overlay, Mapping):
        if "$step" in overlay:
            return {str(key): value for key, value in overlay.items()}
        if isinstance(base, Mapping):
            merged: dict[str, Any] = {str(key): value for key, value in base.items()}
            for key, value in overlay.items():
                text_key = str(key)
                if text_key in merged:
                    merged[text_key] = _merge_node(merged[text_key], value)
                else:
                    merged[text_key] = value
            return merged
        return overlay
    return overlay


def _build_item_inputs(
    connection: Connection,
    row: queue.ProductionItem,
    step: RecipeStep,
    ctx: _ResolveContext,
) -> dict[str, Any]:
    """Build resolved cube inputs of one claimed item row."""
    merged = _merge_node(row.inputs, step.inputs)
    if not isinstance(merged, Mapping):
        raise _ItemInputError("входы шага должны остаться JSON-объектом")
    resolved = _resolve_node(connection, merged, ctx)
    if not isinstance(resolved, Mapping):
        raise _ItemInputError("входы шага должны остаться JSON-объектом")
    try:
        return queue.validate_json_mapping(resolved, "inputs")
    except ValueError as ex:
        raise _ItemInputError(str(ex)) from ex


def _resolve_node(
    connection: Connection,
    value: object,
    ctx: _ResolveContext,
) -> object:
    """Recursively resolve ``$step`` markers in one input tree."""
    if isinstance(value, Mapping):
        if "$step" in value:
            return _resolve_marker(connection, value, ctx)
        return {str(key): _resolve_node(connection, item, ctx) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_resolve_node(connection, item, ctx) for item in value]
    return value


def _resolve_marker(
    connection: Connection,
    marker: Mapping[Any, Any],
    ctx: _ResolveContext,
) -> object:
    """Resolve one ``$step`` marker against a prior step output."""
    extra = sorted(str(key) for key in marker if key not in _MARKER_KEYS)
    if extra:
        raise _ItemInputError(f"лишние ключи в маркере $step: {', '.join(extra)}")
    reference = marker.get("$step")
    if not isinstance(reference, str) or not reference.strip():
        raise _ItemInputError("$step должен ссылаться на id шага")
    if reference not in ctx.prior_ids:
        raise _ItemInputError(
            f"$step {reference!r} не ссылается на более ранний шаг варианта {ctx.variant_id!r}"
        )
    output: object = None
    if "output" in marker:
        output = marker["output"]
        if not isinstance(output, str) or not output.strip():
            raise _ItemInputError("$step.output должен быть непустой строкой")
    reference_row = queue.get_item(
        connection,
        profile_id=ctx.profile_id,
        variant_id=ctx.variant_id,
        item_key=ctx.item_key,
        step_id=reference,
    )
    if reference_row is None:
        raise _ItemInputError(f"нет строки шага {reference!r} для элемента {ctx.item_key!r}")
    if reference_row.status != queue.STATUS_DONE:
        pending = reference_row.status in (queue.STATUS_QUEUED, queue.STATUS_RUNNING)
        prefix = "ждёт завершения" if pending else "не завершён"
        raise _ItemInputError(
            f"шаг {reference!r} элемента {ctx.item_key!r} {prefix}: статус {reference_row.status}",
            pending=pending,
        )
    if output is None:
        return _clone_value(reference_row.outputs)
    if output not in reference_row.outputs:
        raise _ItemInputError(
            f"у шага {reference!r} элемента {ctx.item_key!r} нет выхода {output!r}"
        )
    return _clone_value(reference_row.outputs[output])


def _clone_value(value: object) -> object:
    """Return a detached copy of a JSON-compatible value."""
    if isinstance(value, Mapping):
        return {str(key): _clone_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clone_value(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise _ItemInputError("выход предыдущего шага не является JSON-значением")
    return value


__all__ = [
    "EnqueueItem",
    "EnqueueReport",
    "StepPassReport",
    "enqueue_items",
    "run_step_pass",
]
