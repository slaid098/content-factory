"""Adapters of declarative profile checks used by the uniq QC gate.

A profile may add Clef frame checks and LLM judges next to the mandatory
deterministic gate. The adapters reuse the existing Clef transport, frame
extractor, Jade verdict parser and deterministic QA functions; failures stay
fail-closed: a rejected artifact is a quality failure, while an unavailable
client, a timeout, a broken answer or a model without vision is a transient
check error that retries without creating an incident.
"""

from __future__ import annotations

import base64
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from content_factory.config.settings import GeneratorSettings, load_generator_settings
from content_factory.exceptions.generator import (
    GeneratorError,
    ProfileError,
    QaError,
    TextError,
)
from content_factory.schemas.generator.jade import (
    CRITERIA,
    FLOORS,
    PASS_SCORE,
    JadeSettings,
    JadeVerdict,
)
from content_factory.schemas.generator.text import TextWriter
from content_factory.schemas.profiles.checks import (
    EXECUTABLE_CHECK_STAGES,
    REASONING_EFFORTS,
    CheckContext,
    CheckResult,
    CheckRun,
    ProfileCheck,
    resolve_llm_artifact,
)
from content_factory.services.generator import clef as generator_clef
from content_factory.services.generator import jade as jade_service
from content_factory.services.generator import media
from content_factory.services.generator import qa as generator_qa
from content_factory.services.generator.clef import ClefClient
from content_factory.services.generator.safety import (
    _SAFETY_TIMEOUT,
    frame_points,
    verify_video,
)
from content_factory.services.generator.texts import TextClient, load_overlay

_CHECK_STAGES = frozenset(EXECUTABLE_CHECK_STAGES)
_DEFAULT_VISION_TIMEOUT = 120.0
_DEFAULT_TEXT_TIMEOUT = 120.0
_DEFAULT_VISION_MODEL = "deepseek-v4.1-flash"
_DEFAULT_TEXT_JUDGE_MODEL = "deepseek-v4.1-flash"
_PASSED = "passed"
_FAILED = "failed"
_ERROR = "error"


class _QualityFailure(Exception):
    """The artifact failed the check on its merits."""


class _PermanentFailure(Exception):
    """The check can never accept this artifact or profile."""


def selected_checks(
    checks: Sequence[ProfileCheck],
    *,
    stages: frozenset[str] = _CHECK_STAGES,
) -> tuple[ProfileCheck, ...]:
    """Return enabled checks of the requested stages in declaration order."""
    return tuple(check for check in checks if check.enabled and check.stage in stages)


@dataclass(frozen=True, slots=True)
class TextCheckVerdict:
    """Verdict of one LLM text check with its criteria, reasons and issues."""

    check_id: str
    name: str
    score: int
    failed: tuple[str, ...]
    scores: Mapping[str, int]
    reasons: Mapping[str, str]
    issues: tuple[str, ...]
    model: str
    reasoning_effort: str | None
    criteria: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        """Return whether the text passed this check."""
        return not self.failed

    @property
    def failed_criteria(self) -> tuple[str, ...]:
        """Return the failed criteria names, including ``total`` when rejected."""
        return self.failed

    @property
    def label(self) -> str:
        """Return a human-readable check label with both name and id."""
        return self.name if self.name == self.check_id else f"{self.name} ({self.check_id})"

    def summary(self) -> str:
        """Return a one-line verdict for logs and error messages."""
        if self.passed:
            return f"{self.label} {self.score}/100: принято"
        return f"{self.label} {self.score}/100: отклонено ({', '.join(self.failed)})"

    def feedback(self) -> str:
        """Return the rewrite instruction of this failed check for the writer."""
        lines = [f"Предыдущий текст отклонён гейтом {self.label}: {self.score}/100."]
        for name in self.criteria:
            lines.append(f"- {name} {self.scores[name]}/10: {self.reasons.get(name, '')}")
        if self.issues:
            lines.append("Замечания судьи:")
            lines.extend(f"- {issue}" for issue in self.issues)
        lines.append(
            "Перепиши карточку целиком по правилам профиля, исправив в первую "
            "очередь проваленные критерии. Верни ответ в том же формате."
        )
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class TextChecksResult:
    """Aggregate verdict of all text checks of one card."""

    verdicts: tuple[TextCheckVerdict, ...] = ()

    @property
    def passed(self) -> bool:
        """Return whether every check passed."""
        return all(verdict.passed for verdict in self.verdicts)

    def feedback(self) -> str:
        """Return rewrite feedback for every failed check; empty when passed."""
        failed = [verdict for verdict in self.verdicts if not verdict.passed]
        return "\n\n".join(verdict.feedback() for verdict in failed)


def run_text_checks(
    checks: Sequence[ProfileCheck],
    *,
    text: str,
    rules: str,
    judge_for: Callable[[str, str | None], TextWriter],
    default_effort: str | None = None,
    default_model: str | None = None,
) -> TextChecksResult:
    """Run the filtered LLM text checks in order; every check must pass.

    Args:
        checks: Enabled ``stage: text``, ``kind: llm`` checks in the order of
            the database ``position``.
        text: Text or card payload being judged.
        rules: Profile or text-card rules sent with the text.
        judge_for: Factory returning a text client for a model and effort.
        default_effort: Effort passed when a check does not override it.
        default_model: Judge model passed when a check does not override it;
            callers pass ``settings.judge_model`` here.

    Returns:
        Verdicts of every check and their aggregate decision.

    Raises:
        ProfileError: A check has empty criteria or an unknown effort.
        TextError: The judge is unavailable or returned an unusable answer.
    """
    verdicts = tuple(
        _run_text_check(
            check,
            text=text,
            rules=rules,
            judge_for=judge_for,
            default_effort=default_effort,
            default_model=default_model,
        )
        for check in checks
    )
    return TextChecksResult(verdicts=verdicts)


def _run_text_check(
    check: ProfileCheck,
    *,
    text: str,
    rules: str,
    judge_for: Callable[[str, str | None], TextWriter],
    default_effort: str | None,
    default_model: str | None,
) -> TextCheckVerdict:
    """Judge one text check and compute its score, floors and issues."""
    criteria = tuple(check.criteria)
    if not criteria:
        raise ProfileError(f"проверка {check.id}: criteria пуст")
    model = _text_check_model(check, default_model)
    effort = _text_check_effort(check, default_effort)
    judge = judge_for(model, effort)
    message = f"ПРАВИЛА ПРОФИЛЯ:\n{rules}\n\nТЕКСТ:\n{text}"
    raw = judge.write(_default_rubric(check), message)
    payload = jade_service.parse_judge_json(raw)
    scores = jade_service.parse_judge_scores(payload, criteria)
    reasons = jade_service.parse_judge_reasons(payload, criteria)
    issues = jade_service.parse_judge_issues(payload)
    total = round(sum(scores.values()) * 100 / (len(criteria) * 10))
    failed = tuple(name for name in criteria if scores[name] < check.floors.get(name, 0))
    if total < _text_check_pass_score(check):
        failed += ("total",)
    return TextCheckVerdict(
        check_id=check.id,
        name=check.name or check.id,
        score=total,
        failed=failed,
        scores=scores,
        reasons=reasons,
        issues=issues,
        model=model,
        reasoning_effort=effort,
        criteria=criteria,
    )


def _text_check_model(check: ProfileCheck, default_model: str | None) -> str:
    """Resolve the check model, then *default_model*, then the configured one."""
    raw: object = check.model
    if not isinstance(raw, str) or not raw.strip():
        raw = check.params.get("model")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(default_model, str) and default_model.strip():
        return default_model.strip()
    configured = load_generator_settings().judge_model.strip()
    return configured or _DEFAULT_TEXT_JUDGE_MODEL


def _text_check_effort(check: ProfileCheck, default_effort: str | None) -> str | None:
    """Resolve the check effort or fall back to *default_effort*."""
    raw = check.reasoning_effort
    effort = raw.strip() if isinstance(raw, str) and raw.strip() else None
    if effort is None and isinstance(default_effort, str) and default_effort.strip():
        effort = default_effort.strip()
    if effort is not None and effort not in REASONING_EFFORTS:
        allowed = ", ".join(REASONING_EFFORTS)
        raise ProfileError(f"проверка {check.id}: reasoning_effort должен быть одним из {allowed}")
    return effort


def _text_check_pass_score(check: ProfileCheck) -> int:
    """Resolve the check pass score, keeping the Jade default when unset."""
    if check.pass_score is not None:
        return check.pass_score
    raw = check.params.get("pass_score")
    if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= 100:
        return raw
    return PASS_SCORE


def run_profile_checks(
    checks: Sequence[ProfileCheck],
    context: CheckContext,
    *,
    settings: GeneratorSettings,
    vision_client: httpx.Client | None = None,
    text_client: TextClient | None = None,
) -> CheckRun:
    """Run selected profile checks in order; every check must pass."""
    results: list[CheckResult] = []
    for check in selected_checks(checks):
        try:
            _run_one(
                check,
                context,
                settings=settings,
                vision_client=vision_client,
                text_client=text_client,
            )
        except _PermanentFailure as ex:
            reason = f"проверка {check.id}: {ex}"
            results.append(CheckResult(check.id, check.kind, _FAILED, reason))
            return CheckRun(
                passed=False,
                permanent=True,
                reason=reason,
                results=tuple(results),
            )
        except _QualityFailure as ex:
            reason = f"проверка {check.id}: {ex}"
            results.append(CheckResult(check.id, check.kind, _FAILED, reason))
            return CheckRun(
                passed=False,
                reason=reason,
                results=tuple(results),
            )
        except Exception as ex:
            reason = f"проверка {check.id}: {_safe_error(ex)}"
            results.append(CheckResult(check.id, check.kind, _ERROR, reason))
            return CheckRun(
                passed=False,
                transient=True,
                reason=reason,
                results=tuple(results),
            )
        results.append(CheckResult(check.id, check.kind, _PASSED))
    return CheckRun(passed=True, results=tuple(results))


def _run_one(
    check: ProfileCheck,
    context: CheckContext,
    *,
    settings: GeneratorSettings,
    vision_client: httpx.Client | None,
    text_client: TextClient | None,
) -> None:
    """Dispatch one check to its adapter."""
    if check.kind == "deterministic" and check.id == "safety":
        _run_deterministic_safety(check, context, settings)
        return
    if check.kind == "deterministic":
        _run_deterministic(check, context)
        return
    if check.kind == "clef":
        _run_clef(check, context, settings)
        return
    if check.kind == "llm":
        _run_llm(
            check,
            context,
            settings,
            vision_client=vision_client,
            text_client=text_client,
        )
        return
    raise _PermanentFailure(f"неизвестный вид проверки {check.kind!r}")


_VIDEO_DETERMINISTIC_IDS = frozenset({"mp4", "check_video", "video", "check_declared"})
_IMAGE_DETERMINISTIC_IDS = frozenset({"image", "check_image", "photo"})


def _run_deterministic(check: ProfileCheck, context: CheckContext) -> None:
    """Reuse the deterministic QA functions for one copy."""
    output = context.output_path
    params = check.params
    if check.id == "uniq_qc":
        return
    if check.id in _VIDEO_DETERMINISTIC_IDS:
        _run_video_deterministic(check, context)
        return
    if check.id in _IMAGE_DETERMINISTIC_IDS:
        width = _optional_int(params.get("width"))
        height = _optional_int(params.get("height"))
        if width is None or height is None:
            width = width or int(getattr(context.profile, "width", 0) or 0)
            height = height or int(getattr(context.profile, "height", 0) or 0)
        if width <= 0 or height <= 0:
            raise _PermanentFailure("для проверки изображения не заданы width/height")
        reason = generator_qa.check_image(output, width, height)
        if reason is not None:
            raise _QualityFailure(reason)
        return
    if check.id == "source":
        if not context.source_path:
            raise _QualityFailure("у копии нет исходника")
        return
    raise _PermanentFailure(f"неизвестная детерминированная проверка {check.id!r}")


def _run_video_deterministic(check: ProfileCheck, context: CheckContext) -> None:
    """Run an mp4 check against explicit or derived profile/source expectations."""
    params = check.params
    try:
        expected, width, height, expect_audio = _video_expectations(check, context)
        if check.id == "check_declared":
            raw_names = params.get("checks", params.get("qa", ["mp4"]))
            if not isinstance(raw_names, list) or not raw_names:
                raise ProfileError("params.checks должен быть непустым списком")
            names = tuple(str(name) for name in raw_names)
            generator_qa.check_declared(
                names,
                context.output_path,
                expected,
                expect_audio,
                width=width,
                height=height,
            )
        else:
            generator_qa.check_video(
                context.output_path,
                expected,
                expect_audio,
                width=width,
                height=height,
            )
    except QaError as ex:
        raise _QualityFailure(str(ex)) from ex
    except (ProfileError, GeneratorError) as ex:
        raise _PermanentFailure(str(ex)) from ex


def _video_expectations(
    check: ProfileCheck,
    context: CheckContext,
) -> tuple[float, int, int, bool]:
    """Return duration, size and audio expectations that do not come from the copy."""
    params = check.params
    source = _source_media(context)
    expected = _expected_seconds(params, context, source)
    width = _optional_int(params.get("width"))
    height = _optional_int(params.get("height"))
    if width is None or height is None:
        prof_w, prof_h = _profile_size(context.profile)
        src_w = source.width if source is not None else 0
        src_h = source.height if source is not None else 0
        width = width or prof_w or src_w
        height = height or prof_h or src_h
    if width <= 0 or height <= 0:
        raise ProfileError("для видео-проверки не заданы ожидаемые width/height")
    return expected, width, height, _expected_audio(params, context, source)


def _expected_seconds(
    params: Mapping[str, object],
    context: CheckContext,
    source: media._MediaInfo | None,
) -> float:
    """Return an explicit or profile/source duration expectation."""
    raw = params.get("expected_seconds")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        number = float(raw)
        if math.isfinite(number) and number > 0:
            return number
    if source is not None and source.duration > 0:
        return source.duration
    fps = int(getattr(context.profile, "fps", 0) or 0)
    frames = int(getattr(context.profile, "frames", 0) or 0)
    if fps > 0 and frames > 0:
        return frames / fps
    raise ProfileError("для видео-проверки не задана ожидаемая длительность")


def _expected_audio(
    params: Mapping[str, object],
    context: CheckContext,
    source: media._MediaInfo | None,
) -> bool:
    """Return an explicit or profile/source audio expectation."""
    if "expect_audio" in params:
        return bool(params["expect_audio"])
    if "audio" in params:
        return bool(params["audio"])
    method = getattr(context.profile, "method", None)
    value = getattr(method, "value", method)
    if value == "uniqueization":
        if source is not None:
            return bool(source.has_audio)
        raise ProfileError("для uniq-копии не удалось определить ожидание аудио")
    if hasattr(context.profile, "audio_tracks"):
        return bool(context.profile.audio_tracks)
    if source is not None:
        return bool(source.has_audio)
    raise ProfileError("для видео-проверки не задано ожидание аудио")


def _profile_size(profile: object) -> tuple[int, int]:
    """Return positive profile geometry or zeros when it is absent."""
    width = int(getattr(profile, "width", 0) or 0)
    height = int(getattr(profile, "height", 0) or 0)
    return width, height


def _source_media(context: CheckContext) -> media._MediaInfo | None:
    """Probe the source of the claim inside the data directory, if available."""
    raw = (context.source_path or "").strip()
    if not raw:
        return None
    relative = Path(raw)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    root = context.data_dir.resolve()
    try:
        candidate = (context.data_dir / relative).resolve()
    except OSError:
        return None
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    return media.probe(candidate)


def _run_clef(
    check: ProfileCheck,
    context: CheckContext,
    settings: GeneratorSettings,
) -> None:
    """Run Clef with the profile questions and thresholds on the copy."""
    _verify_clef(check, context, settings, dict(check.questions))


def _run_deterministic_safety(
    check: ProfileCheck,
    context: CheckContext,
    settings: GeneratorSettings,
) -> None:
    """Check the copy frames with Clef; ``safety`` never passes without frames."""
    _verify_clef(check, context, settings, {})


def _verify_clef(
    check: ProfileCheck,
    context: CheckContext,
    settings: GeneratorSettings,
    configured: Mapping[str, str],
) -> None:
    """Build the Clef client and verify the copy frames fail-closed."""
    questions = configured or dict(generator_clef.QUESTIONS)
    thresholds = _clef_thresholds(check, settings, tuple(questions))
    state = check.params.get("state")
    state_text = (
        state if isinstance(state, str) and state.strip() else "Кадр из вертикального видео."
    )
    attempts = check.param_attempts or settings.safety_frame_attempts
    frames = check.param_frames or settings.safety_frames
    timeout = check.param_timeout or _SAFETY_TIMEOUT
    client = ClefClient(
        settings,
        questions=questions,
        state=state_text,
        model=check.model,
        timeout=timeout,
        attempts=attempts,
    )
    reason = verify_video(
        client,
        context.output_path,
        thresholds=thresholds,
        frames=frames,
        timeout=timeout,
        label=context.item,
        attempt=context.attempt,
    )
    if reason is not None:
        raise _QualityFailure(reason)


def _clef_thresholds(
    check: ProfileCheck,
    settings: GeneratorSettings,
    questions: tuple[str, ...],
) -> dict[str, float]:
    """Merge profile thresholds with the current safety defaults."""
    unknown = sorted(name for name in check.thresholds if name not in questions)
    if unknown:
        raise _PermanentFailure(f"порог задан для неизвестного вопроса Clef: {', '.join(unknown)}")
    defaults: dict[str, float] = {
        name: (settings.safety_nude_threshold if name == "nude" else settings.safety_threshold)
        for name in questions
    }
    result = dict(defaults)
    for name, value in check.thresholds.items():
        result[name] = value
    if not result:
        raise _PermanentFailure("у Clef-проверки нет вопросов для порогов")
    return result


def _llm_artifact(check: ProfileCheck, context: CheckContext) -> str:
    """Resolve an explicit LLM artifact or pick one from the profile pipeline."""
    return resolve_llm_artifact(check, context.profile)


def _run_llm(
    check: ProfileCheck,
    context: CheckContext,
    settings: GeneratorSettings,
    *,
    vision_client: httpx.Client | None,
    text_client: TextClient | None,
) -> None:
    """Judge a text/card artifact by text or a uniq video copy by frames."""
    artifact = _llm_artifact(check, context)
    verdict_settings = _jade_settings(check, settings)
    rubric = check.rubric or _default_rubric(check)
    if artifact in {"text", "card"}:
        text = _artifact_text(context)
        if not text:
            raise _QualityFailure("у копии нет текстового артефакта для LLM-проверки")
        rules = str(check.params.get("rules") or "")
        judge = text_client or TextClient(
            settings,
            model=verdict_settings.model,
            temperature=0.0,
            timeout=check.param_timeout or _DEFAULT_TEXT_TIMEOUT,
        )
        verdict = jade_service.judge_text(
            rules,
            text,
            judge,
            verdict_settings,
            rubric=rubric,
        )
    elif artifact == "video":
        _require_vision_copy(context)
        verdict = _vision_verdict(
            check,
            context,
            settings,
            verdict_settings=verdict_settings,
            rubric=rubric,
            client=vision_client,
        )
    else:
        raise _PermanentFailure(f"неизвестный артефакт LLM-проверки {artifact!r}")
    if not verdict.passed:
        reasons = "; ".join(
            f"{name} {verdict.scores.get(name, 0)}/10" for name in verdict.failed if name != "total"
        )
        detail = f"{verdict.summary()} ({reasons})" if reasons else verdict.summary()
        raise _QualityFailure(detail)


def _require_vision_copy(context: CheckContext) -> None:
    """Allow frame judging only for a uniq copy that has no text step."""
    method = getattr(context.profile, "method", None)
    value = getattr(method, "value", method)
    if value != "uniqueization":
        raise _QualityFailure("vision-проверка допустима только для uniq-копии")
    pipeline = getattr(context.profile, "pipeline", ()) or ()
    stages = {getattr(block, "value", block) for block in pipeline}
    if "text" in stages:
        raise _QualityFailure("у uniq-профиля с text-шагом LLM-проверка судит карточку, а не кадры")


def _artifact_text(context: CheckContext) -> str:
    """Return explicit artifact text or the saved card of the copy's run."""
    explicit = (context.artifact_text or "").strip()
    if explicit:
        return explicit
    output = context.output_path
    if output.parent.name != "source":
        return ""
    card = output.parent.parent / "text" / f"{output.stem}.json"
    overlay = load_overlay(card)
    if overlay is None:
        return ""
    return "\n".join(line for block in overlay.blocks for line in block.lines).strip()


def _jade_settings(check: ProfileCheck, settings: GeneratorSettings) -> JadeSettings:
    """Build explicit Jade settings of one LLM check."""
    criteria = check.criteria or CRITERIA
    if check.floors:
        floors = dict(check.floors)
    elif check.criteria and tuple(criteria) != CRITERIA:
        floors = {}
    else:
        floors = dict(FLOORS)
    pass_score = check.pass_score
    if pass_score is None:
        raw = check.params.get("pass_score")
        if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= 100:
            pass_score = raw
        else:
            pass_score = PASS_SCORE
    model = check.model
    if model is None:
        raw_model = check.params.get("model")
        model = raw_model if isinstance(raw_model, str) and raw_model.strip() else None
    return JadeSettings(
        rubric=check.rubric,
        pass_score=pass_score,
        floors=floors,
        model=model or settings.judge_model,
        criteria=tuple(criteria),
    )


def _default_rubric(check: ProfileCheck) -> str:
    """Return the profile rubric, criteria prompt or generated rubric."""
    if check.rubric:
        return check.rubric
    if check.prompt:
        return check.prompt
    criteria = check.criteria or CRITERIA
    if check.criteria_prompts:
        lines = ["Ты — независимый судья качества. Оцени артефакт по критериям:"]
        for name in criteria:
            description = check.criteria_prompts.get(name)
            lines.append(f"- {name}: {description}" if description else f"- {name}")
        score_keys = ", ".join(f'"{name}": 0' for name in criteria)
        reason_keys = ", ".join(f'"{name}": "..."' for name in criteria)
        lines.append(
            "Верни строго один JSON без пояснений вокруг:\n"
            f'{{"scores": {{{score_keys}}}, "reasons": {{{reason_keys}}}}}'
        )
        return "\n".join(lines)
    return jade_service.default_check_rubric(criteria)


def _vision_verdict(
    check: ProfileCheck,
    context: CheckContext,
    settings: GeneratorSettings,
    *,
    verdict_settings: JadeSettings,
    rubric: str,
    client: httpx.Client | None,
) -> JadeVerdict:
    """Extract frames of the copy and ask the vision judge for a verdict."""
    frames_count = check.param_frames or settings.safety_frames
    timeout = check.param_timeout or _DEFAULT_VISION_TIMEOUT
    info = media.probe(context.output_path, timeout=min(timeout, _SAFETY_TIMEOUT))
    if info is None:
        raise _QualityFailure("ffprobe не прочитал копию для LLM-проверки")
    points = frame_points(info.duration, frames_count)
    frames: list[bytes] = []
    for index, seconds in enumerate(points, start=1):
        try:
            frames.append(media.frame_png(context.output_path, seconds, timeout=timeout))
        except GeneratorError as ex:
            raise TextError(f"кадр {index}/{len(points)} не извлечён: {ex}") from ex
    model = verdict_settings.model or settings.judge_model or _DEFAULT_VISION_MODEL
    raw = _vision_request(
        model=model,
        rubric=rubric,
        frames=frames,
        settings=settings,
        timeout=timeout,
        client=client,
        context=context,
    )
    return jade_service.parse_verdict(raw, verdict_settings)


def _vision_request(
    *,
    model: str,
    rubric: str,
    frames: Sequence[bytes],
    settings: GeneratorSettings,
    timeout: float,
    client: httpx.Client | None,
    context: CheckContext,
) -> str:
    """Send frames to the OpenAI-compatible chat/completions endpoint."""
    content = _vision_content(context, frames)
    payload = {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": rubric},
            {"role": "user", "content": content},
        ],
    }
    headers = {"Content-Type": "application/json"}
    authorization = _authorization(settings)
    if authorization is not None:
        headers["Authorization"] = authorization
    url = f"{settings.api_url.rstrip('/')}/chat/completions"
    response = _vision_post(client, url, payload, headers, timeout)
    return _vision_text(response)


def _vision_content(context: CheckContext, frames: Sequence[bytes]) -> list[dict[str, Any]]:
    """Build the text and image parts of the vision request."""
    content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"Профиль: {context.profile_id}; копия {context.copy_index}; "
                f"исходник: {context.source_path}. Оцени приложенные кадры."
            ),
        }
    ]
    for frame in frames:
        encoded = base64.b64encode(frame).decode("ascii")
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{encoded}"},
            }
        )
    return content


def _vision_post(
    client: httpx.Client | None,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float,
) -> httpx.Response:
    """Post one vision request and translate transport failures."""
    try:
        if client is None:
            with httpx.Client(timeout=timeout) as http:
                response = http.post(url, json=payload, headers=headers)
        else:
            response = client.post(url, json=payload, headers=headers, timeout=timeout)
    except (httpx.TransportError, httpx.TimeoutException) as ex:
        raise TextError("vision-модель недоступна или не ответила вовремя") from ex
    except httpx.InvalidURL as ex:
        raise TextError("неверный адрес vision-модели") from ex
    if not response.is_success:
        raise TextError(f"vision-модель вернула ошибку (код {response.status_code})")
    return response


def _vision_text(response: httpx.Response) -> str:
    """Extract the assistant text from a chat/completions response."""
    try:
        body = response.json()
    except ValueError as ex:
        raise TextError("vision-модель вернула не JSON") from ex
    choices = body.get("choices") if isinstance(body, Mapping) else None
    if not isinstance(choices, list) or not choices:
        raise TextError("vision-модель не вернула choices")
    message = choices[0].get("message") if isinstance(choices[0], Mapping) else None
    text = message.get("content") if isinstance(message, Mapping) else None
    if isinstance(text, list):
        text = "".join(
            part.get("text", "") if isinstance(part, Mapping) else str(part) for part in text
        )
    if not isinstance(text, str) or not text.strip():
        raise TextError("vision-модель вернула пустой ответ")
    return text


def _authorization(settings: GeneratorSettings) -> str | None:
    """Build the Bearer header without exposing a malformed key."""
    if settings.api_key is None:
        return None
    key = settings.api_key.get_secret_value()
    if any(ord(char) not in range(33, 127) for char in key):
        raise TextError("ключ модели содержит недопустимые символы")
    return f"Bearer {key}"


def _optional_int(value: object) -> int | None:
    """Read one positive integer parameter."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _safe_error(ex: BaseException) -> str:
    """Return a short error message without leaking request secrets."""
    message = str(ex).strip()
    return message or type(ex).__name__


def check_context(
    *,
    profile: Any,
    profile_id: str,
    source_path: str,
    copy_index: int,
    claim: Any,
    output_path: Path,
    data_dir: Path,
    now: datetime,
    attempt: int = 0,
    artifact_text: str | None = None,
) -> CheckContext:
    """Build the runtime context of one copy from a claim row."""
    return CheckContext(
        profile=profile,
        profile_id=profile_id,
        source_path=source_path,
        copy_index=copy_index,
        run_id=str(getattr(claim, "run_id", "") or ""),
        item=str(getattr(claim, "item", "") or ""),
        published_path=str(getattr(claim, "published_path", "") or ""),
        output_sha256=str(getattr(claim, "output_sha256", "") or ""),
        source_sha256=str(getattr(claim, "source_sha256", "") or ""),
        output_path=output_path,
        data_dir=data_dir,
        now=now,
        attempt=attempt,
        artifact_text=artifact_text,
    )


__all__ = [
    "CheckContext",
    "CheckResult",
    "CheckRun",
    "TextChecksResult",
    "TextCheckVerdict",
    "check_context",
    "run_profile_checks",
    "run_text_checks",
    "selected_checks",
]
