"""Rotating ``texts`` cube: bank file, batch paraphrase, checks and queue."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from content_factory.config.settings import GeneratorSettings
from content_factory.db import text_bank as text_bank_db
from content_factory.db.connection import connect
from content_factory.exceptions.cubes import CubePermanentError
from content_factory.schemas.cubes.contract import (
    CubeContext,
    CubeItem,
    CubeOutcome,
    CubeOutcomeStatus,
    CubeResult,
    WorkType,
)
from content_factory.services.cubes import resolve
from content_factory.services.cubes._texts_bank import parse_bank
from content_factory.services.cubes._texts_checks import parse_checks
from content_factory.services.cubes.texts import TextsCube, _parse_config

_NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
_OWNER = "dating/profile_1"
_FIXTURE = Path(__file__).parents[2] / "fixtures" / "texts_bank_ru.json"

_BAD_FORBIDDEN = (
    "Я люблю гулять по вечерам\n"
    "Мне нравится тишина\n"
    "Приходи на встречу завтра\n"
    "Напиши, если интересно"
)
_BAD_NO_CALL = (
    "Я люблю гулять по вечерам\nМне нравится тишина\nОбожаю хорошую музыку\nЛюблю долгие прогулки"
)
_BAD_TWO_CALLS = (
    "Я люблю гулять по вечерам\nМне нравится тишина\nНапиши мне вечером\nДавай общаться завтра"
)
_BAD_THREE_LINES = "Я люблю гулять по вечерам\nМне нравится тишина\nНапиши, если интересно"
_BAD_SEVEN_LINES = "Я\nЛюблю\nГулять\nПо\nВечерам\nНапиши\nМне"
_BAD_EMOJI = (
    "Я люблю гулять по вечерам 🌙\nМне нравится тишина ✨\nОбожаю музыку 💫\nНапиши, если интересно"
)
_BAD_NO_PERSON = (
    "Утро начинается с кофе\nТишина и хорошая музыка\nВечером хочется тепла\nНапиши, если скучно"
)
_BAD_MEETING = (
    "Я люблю гулять по вечерам\n"
    "Мне нравится тишина\n"
    "Давай встретимся завтра\n"
    "Напиши, если интересно"
)
_BAD_SEE_YOU = (
    "Я люблю гулять по вечерам\nМне нравится тишина\nХочу увидеться с тобой\nНапиши, если интересно"
)
_BAD_CITY = (
    "Я из Москвы и люблю прогулки\n"
    "Мне нравится тишина\n"
    "Обожаю вечерние разговоры\n"
    "Напиши, если интересно"
)
_BAD_OUTSIDE_CITY = (
    "Я из Тулы и люблю прогулки\n"
    "Мне нравится тишина\n"
    "Обожаю вечерние разговоры\n"
    "Напиши, если интересно"
)
_BAD_MESSENGER = (
    "Я люблю гулять по вечерам\nМне нравится тишина\nНапиши в телеграм\nОбожаю долгие разговоры"
)


class _FakeTransport:
    """LLM transport returning scripted answers and recording payloads."""

    def __init__(self, answers: list[Any]) -> None:
        self._answers = answers
        self.payloads: list[dict[str, Any]] = []

    def complete(self, payload: dict[str, Any]) -> str:
        self.payloads.append(payload)
        index = min(len(self.payloads) - 1, len(self._answers) - 1)
        answer = self._answers[index]
        if isinstance(answer, Exception):
            raise answer
        return str(answer)


class _FakePort:
    """State port bound to a DB connection for direct cube tests."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection
        self.text_bank = text_bank_db.TextBankStore(connection)
        self.now = _NOW
        self.checkpoints: list[tuple[str, dict[str, Any]]] = []

    def checkpoint(self, item_key: str, state: dict[str, Any], **_: Any) -> bool:
        self.checkpoints.append((item_key, dict(state)))
        return True


def _settings(**overrides: Any) -> GeneratorSettings:
    values: dict[str, Any] = {
        "OPENAI_BASE_URL": "http://llm.test/v1",
        "OPENAI_API_KEY": "super-secret-key",
        "model": "writer-model",
    }
    values.update(overrides)
    return GeneratorSettings(**values)


def _connection(tmp_path: Path) -> Any:
    return connect(tmp_path / "data" / "db" / "db.sqlite3")


def _context(connection: Any) -> CubeContext:
    return CubeContext(
        data_dir=Path("/data"),
        work_dir=Path("/work"),
        owner_id=_OWNER,
        variant_id="main",
        state=_FakePort(connection),
    )


def _fixture_bank() -> dict[str, Any]:
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))


def _valid_text(index: int) -> str:
    return _fixture_bank()["texts"][index]["text"]


def _paraphrase(index: int) -> str:
    """Return a valid paraphrase that differs from every fixture bank text."""
    return f"Мой вариант. {_valid_text(index)}"


def _bank(*texts: str, bank_id: str = "bank-1") -> dict[str, Any]:
    return {
        "id": bank_id,
        "texts": [{"id": f"s{index + 1}", "text": text} for index, text in enumerate(texts)],
    }


def _answer(*pairs: tuple[str, str]) -> str:
    return json.dumps(
        [{"id": source, "text": text} for source, text in pairs],
        ensure_ascii=False,
    )


def _elements(payload: dict[str, Any]) -> list[dict[str, Any]]:
    content = payload["messages"][-1]["content"]
    assert isinstance(content, str)
    return json.loads(content)


def _items(count: int, bank: dict[str, Any], *, prefix: str = "item") -> list[CubeItem]:
    return [
        CubeItem(key=f"{prefix}-{index}", inputs={"bank": bank}) for index in range(1, count + 1)
    ]


def _run(
    transport: _FakeTransport,
    items: list[CubeItem],
    context: CubeContext,
    config: dict[str, Any] | None = None,
) -> CubeResult:
    cube = TextsCube(settings=_settings(), transport=transport)
    return cube.run(items, config or {}, context=context)


def _single(result: CubeResult) -> CubeOutcome:
    assert len(result.outcomes) == 1
    return result.outcomes[0]


def test_passport_and_registry_builtin() -> None:
    cube = resolve("texts")
    assert cube.passport.name == "texts"
    assert cube.passport.work_type is WorkType.LLM


def test_config_defaults_follow_the_contract() -> None:
    config = _parse_config({})
    assert config.batch_size == 10
    assert config.history_window == 30
    assert config.temperature == pytest.approx(0.9)
    assert config.checks.min_lines == 4
    assert config.checks.max_lines == 6
    assert config.checks.max_emoji == 2


def test_fixture_bank_has_thirty_valid_sources() -> None:
    bank = parse_bank(_fixture_bank(), parse_checks(None))
    assert len(bank.sources) == 30
    assert bank.rejected == ()
    assert len({source.source_id for source in bank.sources}) == 30


def test_bank_from_profile_file_is_used(tmp_path: Path) -> None:
    path = tmp_path / "texts_bank.json"
    bank = _bank(_valid_text(0), _valid_text(1), bank_id="file-bank")
    path.write_text(json.dumps(bank, ensure_ascii=False), encoding="utf-8")
    loaded = json.loads(path.read_text(encoding="utf-8"))
    connection = _connection(tmp_path)
    try:
        transport = _FakeTransport([_answer(("s1", _paraphrase(2)))])
        outcome = _single(
            _run(
                transport,
                _items(1, loaded),
                _context(connection),
                {"batch_size": 1},
            )
        )
        assert outcome.status is CubeOutcomeStatus.OK
        assert outcome.outputs["data"]["bank_id"] == "file-bank"
        assert outcome.outputs["text"] == _paraphrase(2)
    finally:
        connection.close()


def test_sources_rotate_in_a_circle_and_the_cursor_persists(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        context = _context(connection)
        bank = _bank(_valid_text(0), _valid_text(1), _valid_text(2))
        transport = _FakeTransport(
            [
                _answer(("s1", _paraphrase(10)), ("s2", _paraphrase(11))),
                _answer(("s3", _paraphrase(12)), ("s1", _paraphrase(13))),
            ]
        )
        config = {"batch_size": 2, "prompt": "{items}"}
        first = _run(transport, _items(2, bank), context, config)
        assert [item.status for item in first.outcomes] == [CubeOutcomeStatus.OK] * 2
        assert [item.outputs["data"]["source_id"] for item in first.outcomes] == [
            "s1",
            "s2",
        ]
        assert [element["id"] for element in _elements(transport.payloads[0])] == [
            "s1",
            "s2",
        ]

        second = _run(transport, _items(2, bank, prefix="next"), context, config)
        assert [item.outputs["data"]["source_id"] for item in second.outcomes] == [
            "s3",
            "s1",
        ]
        assert [element["id"] for element in _elements(transport.payloads[1])] == [
            "s3",
            "s1",
        ]
        cursor = text_bank_db.get_cursor(connection, profile_id=_OWNER, bank_id="bank-1")
        assert cursor == 4
    finally:
        connection.close()


def test_default_batch_has_ten_sources_and_claims_one(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        bank = _bank(*[_valid_text(index) for index in range(30)])
        answer = _answer(*[(f"s{index + 1}", _paraphrase(index + 20)) for index in range(10)])
        transport = _FakeTransport([answer])
        outcome = _single(
            _run(transport, _items(1, bank), _context(connection), {"prompt": "{items}"})
        )
        assert outcome.status is CubeOutcomeStatus.OK
        assert len(transport.payloads) == 1
        assert len(_elements(transport.payloads[0])) == 10
        assert text_bank_db.count_ready(connection, profile_id=_OWNER) == 9
    finally:
        connection.close()


def test_history_window_compares_only_the_last_texts(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        old = [_valid_text(20), _valid_text(21), _valid_text(22)]
        for index, text in enumerate(old, 1):
            text_bank_db.enqueue_text(
                connection,
                profile_id=_OWNER,
                bank_id="old",
                row=text_bank_db.NewBankText(
                    source_id=f"o{index}",
                    text=text,
                    text_key=f"old-{index}",
                    batch_id="seed",
                    retried=False,
                ),
                now=_NOW,
            )
        connection.commit()
        bank = _bank(_valid_text(0), _valid_text(1))
        transport = _FakeTransport([_answer(("s1", old[0]), ("s2", old[2]))])
        result = _run(
            transport,
            _items(4, bank),
            _context(connection),
            {"batch_size": 2, "history_window": 2, "prompt": "{items}"},
        )
        assert [item.status for item in result.outcomes] == [CubeOutcomeStatus.OK] * 4
        rows = text_bank_db.list_texts(connection, profile_id=_OWNER)
        assert [row.source_id for row in rows].count("s2") == 0
        assert [row.source_id for row in rows].count("s1") == 1
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        (_BAD_FORBIDDEN, "запрещённая тема"),
        (_BAD_NO_CALL, "призывов 0"),
        (_BAD_TWO_CALLS, "призывов 2"),
        (_BAD_THREE_LINES, "строк 3"),
        (_BAD_SEVEN_LINES, "строк 7"),
        (_BAD_EMOJI, "эмодзи 3"),
        (_BAD_NO_PERSON, "нет первого лица"),
        (_BAD_MEETING, "запрещённая тема"),
        (_BAD_SEE_YOU, "запрещённая тема"),
        (_BAD_CITY, "запрещённая тема"),
        (_BAD_OUTSIDE_CITY, "упоминание города"),
        (_BAD_MESSENGER, "запрещённая тема"),
    ],
)
def test_deterministic_checks_reject_bad_paraphrases(
    tmp_path: Path,
    text: str,
    needle: str,
) -> None:
    connection = _connection(tmp_path)
    try:
        transport = _FakeTransport([_answer(("s1", text))])
        outcome = _single(
            _run(
                transport,
                _items(1, _bank(_valid_text(0))),
                _context(connection),
                {"batch_size": 1, "prompt": "{items}"},
            )
        )
        assert outcome.status is CubeOutcomeStatus.RETRY
        assert needle in (outcome.reason or "")
        assert text_bank_db.list_texts(connection, profile_id=_OWNER) == []
    finally:
        connection.close()


def test_repeat_of_a_recent_text_is_rejected(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        recent = _valid_text(20)
        text_bank_db.enqueue_text(
            connection,
            profile_id=_OWNER,
            bank_id="old",
            row=text_bank_db.NewBankText(
                source_id="o1",
                text=recent,
                text_key="old-1",
                batch_id="seed",
                retried=False,
            ),
            now=_NOW,
        )
        connection.commit()
        transport = _FakeTransport([_answer(("s1", recent.upper()))])
        result = _run(
            transport,
            _items(2, _bank(_valid_text(0))),
            _context(connection),
            {"batch_size": 1, "prompt": "{items}"},
        )
        assert result.outcomes[0].status is CubeOutcomeStatus.OK
        assert result.outcomes[0].outputs["text"] == recent
        assert result.outcomes[1].status is CubeOutcomeStatus.RETRY
        assert "повторяет недавний" in (result.outcomes[1].reason or "")
    finally:
        connection.close()


def test_rejected_candidate_marks_the_batch_retried(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        bank = _bank(_valid_text(0), _valid_text(1))
        transport = _FakeTransport([_answer(("s1", _paraphrase(10)), ("s2", _BAD_FORBIDDEN))])
        outcome = _single(
            _run(
                transport,
                _items(1, bank),
                _context(connection),
                {"batch_size": 2, "prompt": "{items}"},
            )
        )
        assert outcome.status is CubeOutcomeStatus.OK
        assert outcome.outputs["text"] == _paraphrase(10)
        assert outcome.outputs["data"]["retried"] is True
        rows = text_bank_db.list_texts(connection, profile_id=_OWNER)
        assert [row.source_id for row in rows] == ["s1"]
        assert rows[0].retried is True
    finally:
        connection.close()


def test_source_repeat_is_rejected(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        source = _valid_text(0)
        transport = _FakeTransport([_answer(("s1", source))])
        outcome = _single(
            _run(
                transport,
                _items(1, _bank(source)),
                _context(connection),
                {"batch_size": 1, "prompt": "{items}"},
            )
        )
        assert outcome.status is CubeOutcomeStatus.RETRY
        assert "повторяет текст банка" in (outcome.reason or "")
    finally:
        connection.close()


def test_outputs_carry_text_and_bank_provenance(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        bank = _bank(_valid_text(0), _valid_text(1))
        transport = _FakeTransport([_answer(("s1", _paraphrase(10)), ("s2", _paraphrase(11)))])
        result = _run(
            transport,
            _items(2, bank),
            _context(connection),
            {"batch_size": 2, "prompt": "{items}"},
        )
        assert [item.status for item in result.outcomes] == [CubeOutcomeStatus.OK] * 2
        assert result.outcomes[0].outputs["text"] == _paraphrase(10)
        data = result.outcomes[0].outputs["data"]
        assert data["bank_id"] == "bank-1"
        assert data["source_id"] == "s1"
        assert data["batch_id"] == "bank-1:0:2"
        assert data["retried"] is False
        assert data["text_key"]
        rows = text_bank_db.list_texts(connection, profile_id=_OWNER)
        assert [row.status for row in rows] == [text_bank_db.USED] * 2
        assert [row.item_key for row in rows] == ["item-1", "item-2"]
    finally:
        connection.close()


def test_partial_batch_failure_retries_only_the_failed_element(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        bank = _bank(_valid_text(0), _valid_text(1))
        first = json.dumps(
            [{"id": "s1", "text": _paraphrase(10)}, {"id": "s2", "text": 5}],
            ensure_ascii=False,
        )
        second = _answer(("s2", _paraphrase(11)))
        transport = _FakeTransport([first, second])
        result = _run(
            transport,
            _items(2, bank),
            _context(connection),
            {"batch_size": 2, "prompt": "{items}"},
        )
        assert [item.status for item in result.outcomes] == [CubeOutcomeStatus.OK] * 2
        assert len(transport.payloads) == 2
        assert _elements(transport.payloads[1]) == [{"id": "s2", "text": _valid_text(1)}]
        rows = text_bank_db.list_texts(connection, profile_id=_OWNER)
        assert len(rows) == 2
        assert not any(row.retried for row in rows)
        assert result.outcomes[0].outputs["data"]["retried"] is False
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("answer", "needle"),
    [
        ("not json", "невалидный JSON"),
        ("", "пустой ответ"),
        (httpx.ConnectError("no route"), "no route"),
    ],
)
def test_transient_llm_failures_are_retry(
    tmp_path: Path,
    answer: Any,
    needle: str,
) -> None:
    connection = _connection(tmp_path)
    try:
        transport = _FakeTransport([answer])
        outcome = _single(
            _run(
                transport,
                _items(1, _bank(_valid_text(0))),
                _context(connection),
                {"batch_size": 1, "prompt": "{items}"},
            )
        )
        assert outcome.status is CubeOutcomeStatus.RETRY
        assert needle in (outcome.reason or "")
        assert text_bank_db.count_ready(connection, profile_id=_OWNER) == 0
        cursor = text_bank_db.get_cursor(connection, profile_id=_OWNER, bank_id="bank-1")
        assert cursor == 0
    finally:
        connection.close()


def test_permanent_llm_failure_is_failed(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        transport = _FakeTransport([httpx.InvalidURL("bad url")])
        outcome = _single(
            _run(
                transport,
                _items(1, _bank(_valid_text(0))),
                _context(connection),
                {"batch_size": 1, "prompt": "{items}"},
            )
        )
        assert outcome.status is CubeOutcomeStatus.FAILED
        assert "адрес" in (outcome.reason or "")
        assert text_bank_db.count_ready(connection, profile_id=_OWNER) == 0
    finally:
        connection.close()


def test_checkpointed_item_reuses_its_text_without_a_request(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        saved = {
            "text": _valid_text(5),
            "data": {
                "bank_id": "bank-1",
                "source_id": "s1",
                "text_key": "key",
                "batch_id": "bank-1:0:1",
                "retried": False,
            },
        }
        item = CubeItem(
            key="item-1",
            inputs={"bank": _bank(_valid_text(0))},
            state={"texts": saved},
        )
        transport = _FakeTransport([_answer(("s1", _paraphrase(1)))])
        outcome = _single(_run(transport, [item], _context(connection), {"prompt": "{items}"}))
        assert outcome.status is CubeOutcomeStatus.OK
        assert outcome.outputs == saved
        assert transport.payloads == []
        assert text_bank_db.list_texts(connection, profile_id=_OWNER) == []
    finally:
        connection.close()


def test_texts_cube_uses_no_legacy_text_tables(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        transport = _FakeTransport([_answer(("s1", _paraphrase(10)))])
        outcome = _single(
            _run(
                transport,
                _items(1, _bank(_valid_text(0))),
                _context(connection),
                {"batch_size": 1, "prompt": "{items}"},
            )
        )
        assert outcome.status is CubeOutcomeStatus.OK
        for table in ("generator_texts", "profile_prompts", "profile_topics"):
            row = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            assert row is not None
            assert int(row[0]) == 0
        assert len(text_bank_db.list_texts(connection, profile_id=_OWNER)) == 1
    finally:
        connection.close()


def test_bank_without_valid_sources_is_a_permanent_error(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        bank = _bank(_BAD_FORBIDDEN)
        with pytest.raises(CubePermanentError, match="валидных"):
            _run(
                _FakeTransport([_answer(("s1", _valid_text(0)))]),
                _items(1, bank),
                _context(connection),
                {"prompt": "{items}"},
            )
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("config", "match"),
    [
        ({"unknown": 1}, "неизвестные ключи"),
        ({"batch_size": 0}, "batch_size"),
        ({"batch_size": True}, "batch_size"),
        ({"history_window": 0}, "history_window"),
        ({"temperature": 3}, "temperature"),
        ({"system": ""}, "system"),
        ({"checks": {"forbidden": []}}, "forbidden"),
        ({"checks": {"min_lines": 7, "max_lines": 6}}, "min_lines"),
        ({"checks": {"first_person": "yes"}}, "first_person"),
    ],
)
def test_invalid_config_is_a_permanent_error(
    tmp_path: Path,
    config: dict[str, Any],
    match: str,
) -> None:
    connection = _connection(tmp_path)
    try:
        with pytest.raises(CubePermanentError, match=match):
            _run(
                _FakeTransport([_answer(("s1", _valid_text(0)))]),
                _items(1, _bank(_valid_text(0))),
                _context(connection),
                config,
            )
    finally:
        connection.close()


def test_missing_or_differing_bank_is_a_permanent_error(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        transport = _FakeTransport([_answer(("s1", _valid_text(0)))])
        with pytest.raises(CubePermanentError, match="bank"):
            _run(
                transport,
                [CubeItem(key="item-1", inputs={})],
                _context(connection),
                {},
            )
        first = _bank(_valid_text(0))
        second = _bank(_valid_text(1), bank_id="bank-2")
        with pytest.raises(CubePermanentError, match="различается"):
            _run(
                transport,
                _items(1, first) + _items(1, second, prefix="other"),
                _context(connection),
                {},
            )
    finally:
        connection.close()


def test_owner_id_is_required(tmp_path: Path) -> None:
    connection = _connection(tmp_path)
    try:
        context = _context(connection).model_copy(update={"owner_id": None})
        with pytest.raises(CubePermanentError, match="owner_id"):
            _run(
                _FakeTransport([_answer(("s1", _valid_text(0)))]),
                _items(1, _bank(_valid_text(0))),
                context,
                {},
            )
    finally:
        connection.close()
