"""LLM ``texts`` cube: rotating source bank, batched paraphrase, anti-repeat.

The cube reads a static bank from the step inputs (a profile ``$file``),
rotates its sources by a stored cursor, paraphrases a batch of sources in one
request and keeps validated paraphrases in the profile queue. Every item then
atomically claims one ready text, so a text is used once and never repeats
within the last ``history_window`` produced texts.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from content_factory.config.settings import GeneratorSettings
from content_factory.db import text_bank as text_bank_db
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubePassport,
    CubeResult,
    WorkType,
)
from content_factory.schemas.database.port import Connection
from content_factory.services.cubes._raw_pool_common import _connection_and_now
from content_factory.services.cubes._texts_bank import (
    BankSource,
    TextBank,
    parse_bank,
    pick_sources,
)
from content_factory.services.cubes._texts_checks import (
    TextChecks,
    _int_value,
    check_text,
    normalize_text,
    parse_checks,
)
from content_factory.services.cubes.cube_support import _outcome
from content_factory.services.cubes.llm import LlmCube
from content_factory.services.cubes.state import checkpoint, load_state
from content_factory.services.cubes.validation import validate_unique_items

_DEFAULT_SYSTEM = (
    "Ты редактор коротких текстов для роликов знакомств. Ты переписываешь "
    "чужие тексты своими словами на том же языке и сохраняешь разговорный тон. "
    "Ничего не объясняешь и не добавляешь от себя."
)
_DEFAULT_PROMPT = (
    "Перепиши каждый текст из списка {items} своими словами: смысл и язык те же, "
    "формулировки другие. Верни строго JSON-массив объектов, у каждого поля id "
    "(id источника) и text (новый текст), в том же порядке, что и во входе. "
    "В каждом новом тексте 4-6 строк, первое лицо (я, мне, меня), ровно один "
    "призыв «напиши» или «давай общаться» и не больше двух эмодзи. Запрещены "
    "встречи, замуж, дети, контакты, ссылки, юзернеймы и города."
)
_CONFIG_KEYS = frozenset(
    {"model", "temperature", "batch_size", "history_window", "checks", "system", "prompt"}
)
_BATCH_SIZE_MAX = 50
_HISTORY_WINDOW_MAX = 200
_TEMPERATURE_MAX = 2.0
_STATE_KEY = "texts"


@dataclass(frozen=True, slots=True)
class _Config:
    """Validated ``texts`` cube config."""

    model: str | None
    temperature: float
    batch_size: int
    history_window: int
    checks: TextChecks
    system: str
    prompt: str


@dataclass(frozen=True, slots=True)
class _Failure:
    """Batch-level failure handed to every item that got no text."""

    status: CubeOutcomeStatus
    reason: str


def _number(raw: object, *, default: float, label: str) -> float:
    """Validate a finite number inside the temperature range."""
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise CubePermanentError(f"{label} должен быть числом")
    value = float(raw)
    if not 0 <= value <= _TEMPERATURE_MAX:
        raise CubePermanentError(f"{label} должен быть в диапазоне 0..{_TEMPERATURE_MAX:g}")
    return value


def _text(raw: object, *, default: str, label: str) -> str:
    """Validate an optional non-empty prompt or system text."""
    if raw is None:
        return default
    if not isinstance(raw, str) or not raw.strip():
        raise CubePermanentError(f"{label} должен быть непустой строкой")
    return raw


def _parse_config(raw: object) -> _Config:
    """Validate the cube config before any request."""
    if not isinstance(raw, Mapping):
        raise CubePermanentError("config кубика texts должен быть словарём")
    unknown = sorted(str(key) for key in raw if key not in _CONFIG_KEYS)
    if unknown:
        raise CubePermanentError(f"config.texts: неизвестные ключи {', '.join(unknown)}")
    model: str | None = None
    raw_model = raw.get("model")
    if raw_model is not None:
        if not isinstance(raw_model, str) or not raw_model.strip():
            raise CubePermanentError("model кубика texts должен быть непустой строкой")
        model = raw_model.strip()
    return _Config(
        model=model,
        temperature=_number(
            raw.get("temperature"),
            default=0.9,
            label="config.temperature",
        ),
        batch_size=_int_value(
            raw.get("batch_size"),
            default=10,
            low=1,
            high=_BATCH_SIZE_MAX,
            label="config.batch_size",
        ),
        history_window=_int_value(
            raw.get("history_window"),
            default=30,
            low=1,
            high=_HISTORY_WINDOW_MAX,
            label="config.history_window",
        ),
        checks=parse_checks(raw.get("checks")),
        system=_text(raw.get("system"), default=_DEFAULT_SYSTEM, label="config.system"),
        prompt=_text(raw.get("prompt"), default=_DEFAULT_PROMPT, label="config.prompt"),
    )


def _canonical(value: object) -> str:
    """Serialize a bank input for the equality check between items."""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as ex:
        raise CubePermanentError(f"inputs.bank не сериализуется в JSON: {ex}") from ex


def _bank_input(items: Sequence[CubeItem], checks: TextChecks) -> TextBank:
    """Read the shared bank input and validate it once per batch."""
    raw = items[0].inputs.get("bank")
    if raw is None:
        raise CubePermanentError(
            "inputs.bank обязателен: передайте банк текстов через $file профиля"
        )
    canonical = _canonical(raw)
    for item in items[1:]:
        if _canonical(item.inputs.get("bank")) != canonical:
            raise CubePermanentError("inputs.bank различается между элементами пачки")
    return parse_bank(raw, checks)


def _saved_outputs(item: CubeItem) -> dict[str, Any] | None:
    """Return the checkpointed outputs of an already served item, if any."""
    saved = load_state(item).get(_STATE_KEY)
    if not isinstance(saved, Mapping):
        return None
    text = saved.get("text")
    data = saved.get("data")
    if not isinstance(text, str) or not text.strip() or not isinstance(data, Mapping):
        return None
    return {"text": text, "data": dict(data)}


def _text_data(row: text_bank_db.BankText) -> dict[str, Any]:
    """Build the ``data`` output of one handed-out text."""
    return {
        "bank_id": row.bank_id,
        "source_id": row.source_id,
        "text_key": row.text_key,
        "batch_id": row.batch_id,
        "retried": row.retried,
    }


def _owner_id(context: CubeContext) -> str:
    """Require the profile id that owns the bank state."""
    owner = context.owner_id
    if not isinstance(owner, str) or not owner:
        raise CubePermanentError("кубик texts требует context.owner_id")
    return owner


def _failure_outcome(item: CubeItem, failure: _Failure) -> CubeOutcome:
    """Build one outcome from a batch-level failure."""
    return _outcome(item, failure.status, reason=failure.reason)


_PASSPORT = CubePassport(
    name="texts",
    work_type=WorkType.LLM,
    description="Банк текстов: ротация источников, пачечный парафраз и анти-повтор.",
)


class TextsCube:
    """LLM cube that paraphrases a rotating bank and hands out single texts."""

    def __init__(
        self,
        settings: GeneratorSettings | None = None,
        *,
        transport: Any = None,
    ) -> None:
        """Store generator settings and an optional injected LLM transport."""
        self._settings = settings
        self._transport = transport

    @property
    def passport(self) -> CubePassport:
        """Passport of the texts cube."""
        return _PASSPORT

    def run(
        self,
        items: Sequence[CubeItem],
        config: Mapping[str, Any],
        *,
        context: CubeContext,
    ) -> CubeResult:
        """Refill the ready queue once, then hand one text to every item."""
        validate_unique_items(items)
        parsed = _parse_config(config)
        if not items:
            return CubeResult(outcomes=())
        bank = _bank_input(items, parsed.checks)
        connection, now = _connection_and_now(context)
        owner = _owner_id(context)
        outcomes: dict[str, CubeOutcome] = {}
        pending: list[CubeItem] = []
        for item in items:
            saved = _saved_outputs(item)
            if saved is None:
                pending.append(item)
            else:
                outcomes[item.key] = _outcome(item, CubeOutcomeStatus.OK, outputs=saved)
        self._serve_pending(
            connection,
            outcomes=outcomes,
            pending=pending,
            bank=bank,
            config=parsed,
            now=now,
            owner=owner,
            context=context,
        )
        return CubeResult(outcomes=tuple(outcomes[item.key] for item in items))

    def _serve_pending(
        self,
        connection: Connection,
        *,
        outcomes: dict[str, CubeOutcome],
        pending: Sequence[CubeItem],
        bank: TextBank,
        config: _Config,
        now: datetime,
        owner: str,
        context: CubeContext,
    ) -> None:
        """Fill the queue and claim a text per pending item, keeping DB errors retryable."""
        try:
            failure = self._fill_queue(
                connection,
                now=now,
                owner=owner,
                bank=bank,
                config=config,
                need=len(pending),
                context=context,
            )
            for item in pending:
                outcomes[item.key] = self._claim_item(
                    item,
                    connection,
                    now=now,
                    owner=owner,
                    failure=failure,
                    context=context,
                )
        except CubePermanentError:
            raise
        except Exception as ex:  # noqa: BLE001 - DB errors are retryable for the item
            with contextlib.suppress(Exception):
                connection.rollback()
            failure = _Failure(
                CubeOutcomeStatus.RETRY,
                f"не удалось выдать текст из банка: {ex}",
            )
            for item in pending:
                outcomes.setdefault(item.key, _failure_outcome(item, failure))

    def _fill_queue(
        self,
        connection: Connection,
        *,
        now: datetime,
        owner: str,
        bank: TextBank,
        config: _Config,
        need: int,
        context: CubeContext,
    ) -> _Failure | None:
        """Generate one paraphrase batch when the ready queue is too short."""
        if need <= 0 or text_bank_db.count_ready(connection, profile_id=owner) >= need:
            return None
        cursor = text_bank_db.get_cursor(connection, profile_id=owner, bank_id=bank.bank_id)
        count = min(config.batch_size, len(bank.sources))
        picked = pick_sources(bank, cursor=cursor, count=count)
        accepted, failure = self._paraphrase(picked, config, context)
        if not accepted:
            connection.rollback()
            reason = "модель не вернула ни одного текста"
            return failure or _Failure(CubeOutcomeStatus.RETRY, reason)
        history = text_bank_db.recent_texts(
            connection,
            profile_id=owner,
            window=config.history_window,
        )
        stored, rejected = self._store(
            connection,
            now=now,
            owner=owner,
            bank=bank,
            picked=picked,
            accepted=accepted,
            history=history,
            config=config,
        )
        text_bank_db.set_cursor(
            connection,
            profile_id=owner,
            bank_id=bank.bank_id,
            cursor=cursor + len(picked),
            now=now,
        )
        connection.commit()
        if stored == 0:
            return failure or _Failure(
                CubeOutcomeStatus.RETRY,
                rejected or "детерминированные проверки отклонили все тексты пачки",
            )
        return None

    def _paraphrase(
        self,
        picked: Sequence[tuple[int, BankSource]],
        config: _Config,
        context: CubeContext,
    ) -> tuple[list[tuple[BankSource, str]], _Failure | None]:
        """Send one paraphrase batch and map the answers to their sources."""
        llm_items = [
            CubeItem(key=source.source_id, inputs={"text": source.text})
            for _index, source in picked
        ]
        llm_config: dict[str, Any] = {
            "temperature": config.temperature,
            "system": config.system,
            "prompt": config.prompt,
            "batch": {"size": len(llm_items)},
            "schema": {
                "id": {"type": "string"},
                "text": {"type": "string"},
            },
        }
        if config.model is not None:
            llm_config["model"] = config.model
        result = LlmCube(settings=self._settings, transport=self._transport).run(
            llm_items,
            llm_config,
            context=context,
        )
        accepted: list[tuple[BankSource, str]] = []
        failure: _Failure | None = None
        for position, outcome in enumerate(result.outcomes):
            source = picked[position][1]
            if outcome.status is not CubeOutcomeStatus.OK:
                failure = failure or _Failure(
                    outcome.status,
                    outcome.reason or "модель не вернула текст",
                )
                continue
            text = _answer_text(outcome.outputs.get("data"), source)
            if text is None:
                failure = failure or _Failure(
                    CubeOutcomeStatus.RETRY,
                    "ответ модели не совпал с источником пачки",
                )
                continue
            accepted.append((source, text))
        return accepted, failure

    def _store(
        self,
        connection: Connection,
        *,
        now: datetime,
        owner: str,
        bank: TextBank,
        picked: Sequence[tuple[int, BankSource]],
        accepted: Sequence[tuple[BankSource, str]],
        history: Sequence[str],
        config: _Config,
    ) -> tuple[int, str | None]:
        """Run deterministic checks and enqueue every acceptable paraphrase.

        Returns the number of stored texts and the first rejection reason, so
        a batch without a single acceptable text leaves a visible cause. The
        ``retried`` flag marks texts of a batch that was not fully clean.
        """
        batch_id = f"{bank.bank_id}:{picked[0][0]}:{len(picked)}"
        bank_texts = {normalize_text(source.text) for source in bank.sources}
        seen = {normalize_text(text) for text in history}
        valid: list[tuple[str, str, str]] = []
        rejected: str | None = None
        for source, text in accepted:
            candidate = text.strip()
            reason = check_text(candidate, config.checks)
            if reason is not None:
                rejected = rejected or f"текст {source.source_id} отклонён: {reason}"
                continue
            key = normalize_text(candidate)
            if not key or key in bank_texts:
                rejected = rejected or f"текст {source.source_id} повторяет текст банка"
                continue
            if key in seen:
                rejected = rejected or f"текст {source.source_id} повторяет недавний текст"
                continue
            seen.add(key)
            valid.append((source.source_id, candidate, key))
        retried = bool(rejected) or len(accepted) < len(picked) or len(valid) < len(accepted)
        stored = 0
        for source_id, candidate, key in valid:
            row = text_bank_db.NewBankText(
                source_id=source_id,
                text=candidate,
                text_key=hashlib.sha256(key.encode("utf-8")).hexdigest(),
                batch_id=batch_id,
                retried=retried,
            )
            if text_bank_db.enqueue_text(
                connection,
                profile_id=owner,
                bank_id=bank.bank_id,
                row=row,
                now=now,
            ):
                stored += 1
        return stored, rejected

    def _claim_item(
        self,
        item: CubeItem,
        connection: Connection,
        *,
        now: datetime,
        owner: str,
        failure: _Failure | None,
        context: CubeContext,
    ) -> CubeOutcome:
        """Atomically take one ready text for the item and checkpoint it."""
        claimed = text_bank_db.claim_text(
            connection,
            profile_id=owner,
            item_key=item.key,
            now=now,
        )
        if claimed is None:
            connection.rollback()
            if failure is not None:
                return _failure_outcome(item, failure)
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason="в очереди нет готовых текстов",
            )
        connection.commit()
        outputs = {"text": claimed.text, "data": _text_data(claimed)}
        state = load_state(item)
        state[_STATE_KEY] = outputs
        if checkpoint(context, item.key, state, reason="готовый текст из банка") is False:
            return _outcome(
                item,
                CubeOutcomeStatus.RETRY,
                reason="не удалось сохранить состояние готового текста",
            )
        return _outcome(item, CubeOutcomeStatus.OK, outputs=outputs)


def _answer_text(data: object, source: BankSource) -> str | None:
    """Return the paraphrase of *source* from one LLM answer element."""
    if not isinstance(data, Mapping) or data.get("id") != source.source_id:
        return None
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        return None
    return text.strip()


__all__ = ["TextsCube"]
