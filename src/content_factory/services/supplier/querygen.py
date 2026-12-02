"""Generate and validate new supplier search queries.

Both steps are one LLM call: generation with a high temperature, validation
with a low one. The model response is never trusted blindly: the validator
drops a wrong language, duplicates, empty or overlong strings, children,
teenagers, nudity and recent repeats. There is no fallback translation: a
broken response is an error and the session continues on the seed journal.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from content_factory.config.settings import QueryGeneratorSettings
from content_factory.constants import language_label
from content_factory.exceptions.supplier import LlmResponseError
from content_factory.schemas.supplier.query import (
    QueryBatch,
    QueryPerformance,
    QueryRun,
    QueryStat,
)
from content_factory.services.supplier.llm import chat_json
from content_factory.services.supplier.query_language import (
    _has_forbidden_topic,
    _matches_language,
    _valid_length,
)

_RECENT_LIMIT = 50
_RANK_LIMIT = 5
_PROMPT_QUERIES = 10


def generate_queries(
    language: str,
    count: int,
    recent: Sequence[str],
    stats: Sequence[QueryStat],
    settings: QueryGeneratorSettings,
) -> list[str]:
    """Ask the model for new search queries of one language.

    Args:
        language: Language code of the queries.
        count: How many queries to request.
        recent: Recently known queries; the last 50 reach the prompt.
        stats: Journal statistics used for the best and worst query blocks.
        settings: Query generator settings with the endpoint fields.

    Returns:
        Raw query strings returned by the model.

    Raises:
        LlmError: The model failed or returned an unusable shape.
    """
    messages = [
        {"role": "system", "content": _generate_system(language)},
        {"role": "user", "content": _generate_user(count, recent, stats)},
    ]
    payload = chat_json(
        settings,
        messages,
        temperature=1.0,
    )
    return _query_list(payload)


def generate_cycle_queries(
    language: str,
    count: int,
    recent: Sequence[str],
    stats: Sequence[QueryPerformance],
    settings: QueryGeneratorSettings,
    *,
    starter: bool = False,
) -> QueryBatch:
    """Ask the model for a cycle batch with the funnel of previous queries.

    The prompt carries a table of the active queries: attempts, the last two
    runs with links, duplicates, stored and downloaded videos, browser seconds
    and stop reason, plus the aggregate reward and rejection reasons. The
    answer is ``{"queries": [...], "analysis": "..."}``; the analysis explains
    the choice and is logged by the caller, never stored as an error.

    Args:
        language: Language code of the queries.
        count: How many queries to request.
        recent: Recently known queries; the last 50 reach the prompt.
        stats: Cycle statistics of the language; empty for a starter batch.
        settings: Query generator settings with the endpoint fields.
        starter: Ask for a first batch of different topics without funnel
            history.

    Returns:
        The queries and the short model analysis.

    Raises:
        LlmError: The model failed or returned an unusable shape.
    """
    messages = [
        {"role": "system", "content": _cycle_system(language, starter=starter)},
        {
            "role": "user",
            "content": _cycle_user(count, recent, stats, starter=starter),
        },
    ]
    payload = chat_json(
        settings,
        messages,
        temperature=1.0,
        reasoning_effort=settings.reasoning_effort,
        max_tokens=settings.max_tokens,
    )
    return QueryBatch(queries=tuple(_query_list(payload)), analysis=_analysis(payload))


def validate_queries(
    language: str,
    candidates: Sequence[str],
    recent: Sequence[str],
    settings: QueryGeneratorSettings,
) -> list[str]:
    """Validate candidates and keep only usable queries of the language.

    Args:
        language: Language code of the queries.
        candidates: Queries returned by the generator.
        recent: Recently known queries that must not repeat.
        settings: Query generator settings with the endpoint fields.

    Returns:
        Accepted queries in their original order, without repeats.

    Raises:
        LlmError: The model failed or returned an unusable shape.
    """
    checked = [item for item in candidates if isinstance(item, str)]
    if not checked:
        return []
    messages = [
        {"role": "system", "content": _validate_system(language)},
        {"role": "user", "content": _validate_user(checked, recent)},
    ]
    payload = chat_json(settings, messages, temperature=0.0)
    accepted = _accepted(payload)
    recent_keys = {item.casefold() for item in recent if item.strip()}
    seen: set[str] = set()
    result: list[str] = []
    for raw in accepted:
        query = _normalize(raw)
        key = query.casefold()
        if not _valid_length(query) or key in seen or key in recent_keys:
            continue
        if not _matches_language(language, query) or _has_forbidden_topic(query):
            continue
        seen.add(key)
        result.append(query)
    return result


def _query_list(payload: object) -> list[str]:
    """Read the query list from an array or a ``{"queries": [...]}`` object."""
    value = payload.get("queries") if isinstance(payload, dict) else payload
    if not isinstance(value, list):
        raise LlmResponseError("модель не вернула список запросов")
    return [_normalize(item) for item in value if isinstance(item, str) and item.strip()]


def _accepted(payload: object) -> list[str]:
    """Read accepted queries from the validator response."""
    if isinstance(payload, dict):
        value = payload.get("accepted", payload.get("queries"))
    elif isinstance(payload, list):
        value = payload
    else:
        value = None
    if not isinstance(value, list):
        raise LlmResponseError("модель не вернула accepted")
    return [item for item in value if isinstance(item, str)]


def _normalize(query: str) -> str:
    """Collapse runs of whitespace and trim the query."""
    return " ".join(query.split())


def _recent_block(recent: Sequence[str]) -> str:
    """Render the last known queries for the generation prompt."""
    values = [item for item in recent if item.strip()][-_RECENT_LIMIT:]
    return "\n".join(f"- {item}" for item in values) or "- none"


def _ranked_block(stats: Sequence[QueryStat], *, best: bool) -> str:
    """Render the best or worst queries by score for the prompt."""
    ordered = sorted(stats, key=lambda item: item.score, reverse=best)[:_RANK_LIMIT]
    return "\n".join(f"- {item.query} ({item.score:.3f})" for item in ordered) or "- none"


def _analysis(payload: object) -> str:
    """Read the optional analysis of a cycle batch answer."""
    if not isinstance(payload, dict):
        return ""
    value = payload.get("analysis")
    return value.strip() if isinstance(value, str) else ""


def _funnel_table(stats: Sequence[QueryPerformance]) -> str:
    """Render the active queries and their last two attempts as a table."""
    header = (
        "| query | attempt | links | dups | stored | downloaded | browser_s | "
        "stop_reason | reward | rejections |\n"
        "|---|---|---:|---:|---:|---:|---:|---|---:|---|"
    )
    active = [item for item in stats if item.status == "active"]
    ordered = sorted(
        active,
        key=lambda item: (-item.recent_reward, -item.approved, -item.stored, item.query),
    )[:_PROMPT_QUERIES]
    rows = [row for item in ordered for row in _funnel_rows(item)]
    return "\n".join([header, *rows])


def _funnel_rows(item: QueryPerformance) -> list[str]:
    """Render one query: each of the last two attempts and its total."""
    rows = [_run_row(item.query, position, run) for position, run in enumerate(item.recent_runs, 1)]
    rows.append(_total_row(item))
    return rows


def _run_row(query: str, position: int, run: QueryRun) -> str:
    """Render one finished attempt of a query."""
    cells = (
        _cell(query),
        str(position),
        str(run.links),
        str(run.dups),
        str(run.stored),
        str(run.downloaded),
        f"{run.browser_seconds:.1f}",
        _cell(run.stop_reason or "-"),
        f"{_reward(run.downloaded, run.browser_seconds):.2f}",
        "-",
    )
    return "| " + " | ".join(cells) + " |"


def _total_row(item: QueryPerformance) -> str:
    """Render the aggregate row of one query with its rejection reasons."""
    cells = (
        _cell(item.query),
        "total",
        str(item.links),
        str(item.dups),
        str(item.stored),
        str(item.downloaded),
        f"{item.browser_seconds:.1f}",
        "-",
        f"{item.reward:.2f}",
        _rejection_cell(item.rejections),
    )
    return "| " + " | ".join(cells) + " |"


def _reward(downloaded: int, browser_seconds: float) -> float:
    """Return downloads per browser minute, never counting less than a minute."""
    return downloaded / max(max(float(browser_seconds), 0.0) / 60.0, 1.0)


def _rejection_cell(rejections: Sequence[tuple[str, int]]) -> str:
    """Render rejection reasons of one query for a table cell."""
    if not rejections:
        return "-"
    return _cell("; ".join(f"{reason}: {count}" for reason, count in rejections))


def _cell(value: str) -> str:
    """Keep one table cell on one line and out of the column separator."""
    return " ".join(value.split()).replace("|", "/") or "-"


def _topic_policy(language: str) -> str:
    """Build the shared topic and language policy of both generators."""
    name = language_label(language)
    return f"""Goal: the most downloaded videos that pass every filter per minute of
browser time.
Topics: any topic is allowed, for example people, animals, nature, food,
transport, sport, street, everyday life and holidays. One-word queries are
allowed.
Rules:
- Write every query in {language} ({name}); never use another language.
- Never mention children, kids, school, kindergarten or minors.
- Never mention teenagers or adolescents.
- Never mention nudity, naked people or sexual content.
- Never use brand names, product names, celebrity names, hashtags or links.
- Every query must be 2 to 80 characters long."""


def _cycle_system(language: str, *, starter: bool) -> str:
    """Build the system prompt of the cycle batch generator."""
    intro = (
        "Start the first search cycle for TikTok search. There is no history "
        "yet, so cover different topics."
        if starter
        else "Plan one search cycle for TikTok search from the performance table."
    )
    return f"""{intro}
Return a JSON object:
{{"queries": ["..."], "analysis": "..."}}.
{_topic_policy(language)}
- Do not repeat or paraphrase the recent queries below.
- Fill free slots with fresh variants of the surviving queries and with new
  topics.
- The analysis is one or two sentences about the table: it shows active
  queries only, so describe which active themes still work and why the new
  queries differ.
Return JSON only, with no explanation."""


def _cycle_user(
    count: int,
    recent: Sequence[str],
    stats: Sequence[QueryPerformance],
    *,
    starter: bool,
) -> str:
    """Build the user prompt of the cycle generator with the funnel table."""
    history = "No previous queries: this is the starter batch." if starter else _funnel_table(stats)
    return (
        f"Generate {max(1, count)} new queries.\n"
        f"Last 50 queries:\n{_recent_block(recent)}\n"
        f"Performance table:\n{history}\n"
        "Do not repeat any query from these lists."
    )


def _generate_system(language: str) -> str:
    """Build the generation system prompt."""
    return f"""You generate search queries for TikTok search.
Return a JSON array of strings, for example: ["query one", "query two"].
{_topic_policy(language)}
- Do not repeat or paraphrase the recent, best or worst queries below.
Return JSON only, with no explanation."""


def _generate_user(count: int, recent: Sequence[str], stats: Sequence[QueryStat]) -> str:
    """Build the generation user prompt with the journal context."""
    return (
        f"Generate {max(1, count)} new queries.\n"
        f"Last 50 queries:\n{_recent_block(recent)}\n"
        f"Best queries by score:\n{_ranked_block(stats, best=True)}\n"
        f"Worst queries by score:\n{_ranked_block(stats, best=False)}\n"
        "Do not repeat any query from these lists."
    )


def _validate_system(language: str) -> str:
    """Build the validation system prompt."""
    name = language_label(language)
    return f"""You validate search queries for TikTok search in {language} ({name}).
Return a JSON object:
{{"accepted": ["..."], "rejected": [{{"query": "...", "reason": "..."}}]}}.
Reject a query when it:
- is not written in {language} ({name});
- duplicates another accepted query ignoring case;
- is empty, shorter than 2 or longer than 80 characters;
- mentions children, kids, school, kindergarten or minors;
- mentions teenagers or adolescents;
- mentions nudity, naked people or sexual content;
- repeats a recent query from the user message.
Return JSON only, with no explanation."""


def _validate_user(candidates: Sequence[str], recent: Sequence[str]) -> str:
    """Build the validation user prompt with candidates and recent queries."""
    return (
        "Candidates:\n"
        f"{json.dumps(list(candidates), ensure_ascii=False)}\n"
        "Recent queries:\n"
        f"{json.dumps(list(recent[-_RECENT_LIMIT:]), ensure_ascii=False)}"
    )


__all__ = ["generate_cycle_queries", "generate_queries", "validate_queries"]
