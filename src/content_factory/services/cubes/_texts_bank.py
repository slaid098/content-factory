"""Source text bank of the ``texts`` cube and its circular rotation.

The bank is a JSON file of the profile directory loaded through the recipe
``$file`` marker. Every source is checked with the same deterministic rules
as a paraphrase: an invalid source is dropped from the rotation, and a bank
without a single valid source is a permanent recipe error.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from content_factory.exceptions.cubes import CubePermanentError
from content_factory.services.cubes._texts_checks import TextChecks, check_text

_BANK_KEYS = frozenset({"id", "texts"})
_SOURCE_KEYS = frozenset({"id", "text"})


@dataclass(frozen=True, slots=True)
class BankSource:
    """One valid source text of the bank."""

    source_id: str
    text: str


@dataclass(frozen=True, slots=True)
class TextBank:
    """Parsed bank ready for the circular rotation."""

    bank_id: str
    sources: tuple[BankSource, ...]
    rejected: tuple[str, ...]


def _bank_id(raw: object) -> str:
    """Validate the non-empty bank id."""
    if not isinstance(raw, str) or not raw.strip():
        raise CubePermanentError("inputs.bank.id должен быть непустой строкой")
    return raw.strip()


def _parse_source(entry: object, index: int) -> BankSource:
    """Validate one bank entry: a plain string or an ``id``/``text`` object."""
    if isinstance(entry, str):
        text = entry.strip()
        source_id = f"t{index:02d}"
    elif isinstance(entry, Mapping):
        unknown = sorted(str(key) for key in entry if key not in _SOURCE_KEYS)
        if unknown:
            raise CubePermanentError(
                f"inputs.bank.texts[{index}]: неизвестные ключи {', '.join(unknown)}"
            )
        raw_id = entry.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise CubePermanentError(f"inputs.bank.texts[{index}].id должен быть непустой строкой")
        raw_text = entry.get("text")
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise CubePermanentError(
                f"inputs.bank.texts[{index}].text должен быть непустой строкой"
            )
        text = raw_text.strip()
        source_id = raw_id.strip()
    else:
        raise CubePermanentError(f"inputs.bank.texts[{index}] должен быть строкой или объектом")
    if not text:
        raise CubePermanentError(f"inputs.bank.texts[{index}] пуст")
    return BankSource(source_id=source_id, text=text)


def parse_bank(raw: object, checks: TextChecks) -> TextBank:
    """Validate the bank JSON and keep only sources that pass the checks."""
    if not isinstance(raw, Mapping):
        raise CubePermanentError("inputs.bank должен быть объектом с id и texts")
    unknown = sorted(str(key) for key in raw if key not in _BANK_KEYS)
    if unknown:
        raise CubePermanentError(f"inputs.bank: неизвестные ключи {', '.join(unknown)}")
    bank_id = _bank_id(raw.get("id"))
    entries = raw.get("texts")
    if not isinstance(entries, list | tuple) or not entries:
        raise CubePermanentError("inputs.bank.texts должен быть непустым списком")
    sources: list[BankSource] = []
    rejected: list[str] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        source = _parse_source(entry, index)
        if source.source_id in seen:
            raise CubePermanentError(f"inputs.bank: повтор id источника {source.source_id!r}")
        seen.add(source.source_id)
        if check_text(source.text, checks) is not None:
            rejected.append(source.source_id)
            continue
        sources.append(source)
    if not sources:
        raise CubePermanentError("inputs.bank не содержит валидных текстов: " + ", ".join(rejected))
    return TextBank(bank_id=bank_id, sources=tuple(sources), rejected=tuple(rejected))


def pick_sources(
    bank: TextBank,
    *,
    cursor: int,
    count: int,
) -> tuple[tuple[int, BankSource], ...]:
    """Return the next *count* sources of the circular rotation.

    Every element carries its bank index in the whole source list, so the
    caller can advance the stored cursor past exactly these sources.
    """
    total = len(bank.sources)
    start = cursor % total
    picked: list[tuple[int, BankSource]] = []
    for step in range(count):
        index = (start + step) % total
        picked.append((index, bank.sources[index]))
    return tuple(picked)


__all__ = ["BankSource", "TextBank", "parse_bank", "pick_sources"]
