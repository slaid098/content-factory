"""HTTP bodies of the profile endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from content_factory.constants import LANGUAGE_CODE_RE, NICHE_CODE_RE
from content_factory.schemas.content.delivery import ContentType
from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.generator.run import RunStatus
from content_factory.schemas.profiles.delivery import TitleMode
from content_factory.schemas.profiles.pipeline import (
    PipelineCheckContract,
    PipelineStageContract,
)
from content_factory.schemas.profiles.registry import PipelineBlock, ProductionMethod, ProfileType
from content_factory.schemas.steps.settings import StepMode

_LANGUAGE_CODE = Annotated[
    str,
    StringConstraints(strip_whitespace=True, pattern=LANGUAGE_CODE_RE.pattern),
]
_NICHE_CODE = Annotated[
    str,
    StringConstraints(strip_whitespace=True, pattern=NICHE_CODE_RE.pattern),
]
_ID_PART = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
_PROFILE_ID = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=201)]
_NON_EMPTY = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_ENGINE_PROFILE = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ProfileLastRun(BaseModel):
    """Outcome of the newest batch of one profile."""

    model_config = ConfigDict(frozen=True)

    status: RunStatus
    finished_at: datetime | None
    generated: int = Field(ge=0)
    failed: int = Field(ge=0)
    error: str | None = None


class LanguageOption(BaseModel):
    """One selectable language with its Russian label."""

    model_config = ConfigDict(frozen=True)

    code: str
    label: str


class ProfileCreateContentId(BaseModel):
    """Content ID thresholds of a uniqueization profile sent by the client."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_similarity: float | None = Field(default=None, ge=0, le=1)
    max_copy_similarity: float | None = Field(default=None, ge=0, le=1)

    @field_validator("max_similarity", "max_copy_similarity", mode="before")
    @classmethod
    def _reject_bool_threshold(cls, value: object) -> object:
        """Reject booleans instead of coercing them to ``0`` or ``1``."""
        if isinstance(value, bool):
            raise ValueError("порог content_id должен быть числом 0..1")
        return value


class ProfileContentIdSettings(BaseModel):
    """Read-only Content ID thresholds of one profile."""

    model_config = ConfigDict(frozen=True)

    max_similarity: float | None = None
    max_copy_similarity: float | None = None


class ProfileFact(BaseModel):
    """One labelled parameter row of the profile overview."""

    model_config = ConfigDict(frozen=True)

    label: str
    value: str


class ProfileFormatOptions(BaseModel):
    """Post format choices shown in the overview of a photo profile."""

    model_config = ConfigDict(frozen=True)

    active: str
    plan: tuple[str, ...]
    note: str


class ProfileYouTubeBinding(BaseModel):
    """YouTube Kit binding of one profile when a real source provides it."""

    model_config = ConfigDict(frozen=True)

    channel: str
    binding: str
    url: str


class ProfileBaseResponse(BaseModel):
    """Shared safe fields of a profile list row and a profile detail."""

    model_config = ConfigDict(frozen=True)

    id: str
    canonical_id: str = ""
    legacy_id: str = ""
    category: str
    name: str
    language: str
    language_label: str
    niche: str
    theme: str
    title: str | None = None
    summary: str | None = None
    cards: int | None = Field(default=None, ge=0)
    profile_type: ProfileType
    method: ProductionMethod
    width: int | None = Field(default=None, ge=0)
    height: int | None = Field(default=None, ge=0)
    audio: bool
    multi_channel: bool = False
    content_id: ProfileContentIdSettings = Field(default_factory=ProfileContentIdSettings)
    outputs: tuple[Literal["video", "photo"], ...]
    stock: int = Field(ge=0)
    target: int = Field(ge=0)
    refill_at: int = Field(ge=0)
    mode: StepMode
    trip_reason: str | None = None
    preview_url: str
    last_run: ProfileLastRun | None
    number: int | None = None
    deliverable: bool = True
    audio_label: str = ""
    stock_summary: str = ""
    prompt_summary: str = ""
    check_summary: str = ""
    pipeline_summary: str = ""
    facts: tuple[ProfileFact, ...] = ()
    flow: tuple[str, ...] = ()
    format_options: ProfileFormatOptions | None = None
    default_role: str | None = None
    yt: ProfileYouTubeBinding | None = None


class ProfileResponse(ProfileBaseResponse):
    """One profile with its type, method, pipeline blocks, stock and settings."""

    pipeline: tuple[PipelineBlock, ...]


class ProfilesResponse(BaseModel):
    """Every readable profile of the registry and the filters of its list."""

    model_config = ConfigDict(frozen=True)

    profiles: tuple[ProfileResponse, ...]
    languages: tuple[LanguageOption, ...]
    niches: tuple[str, ...]
    total: int = Field(ge=0)


class ProductionCheck(BaseModel):
    """One QA check of a production step and the stage that runs it."""

    model_config = ConfigDict(frozen=True)

    name: str
    stage: Literal["source", "final"]


class ProductionStep(BaseModel):
    """One step of the profile production recipe in declaration order."""

    model_config = ConfigDict(frozen=True)

    producer: str
    type: Literal["video", "photo"]
    checks: tuple[ProductionCheck, ...]


class ProfileOverlayStyle(BaseModel):
    """Every text card geometry and colour field of a profile."""

    model_config = ConfigDict(frozen=True)

    font_size: float
    block1_y: float
    block2_y: float | None
    gap: float
    hug_text: bool
    keep_lines: bool
    max_text_width: float
    card_width: float | None
    text_pad_x: float
    cta_scale: float
    cta_divider: bool
    merge_blocks: bool
    text_color: str
    text_bg_color: str
    text_bg_alpha: int
    block2_bg: str | None
    block2_text: str | None
    block2_alpha: int | None
    footer_text: str | None
    footer_note: str | None
    footer_size: float
    footer_color: str
    footer_alpha: int
    footer_gap: float
    footer_accent: str | None


class ProfileVideoSettings(BaseModel):
    """Read-only video parameters of one profile."""

    model_config = ConfigDict(frozen=True)

    width: int | None
    height: int | None
    frames: int
    frames_jitter: int
    fps: int
    renderer: str
    image: str
    audio_tracks: int


class ProfileRentSettings(BaseModel):
    """Read-only server rent filters of one profile."""

    model_config = ConfigDict(frozen=True)

    gpu: str
    max_cost: float
    disk_space: int
    gpu_ram: int
    inet_down: int
    inet_up_cost: float
    inet_down_cost: float


class ProfileTextSettings(BaseModel):
    """Read-only text card parameters; the font is a file name, not a path."""

    model_config = ConfigDict(frozen=True)

    font: str | None
    footer_font: str | None
    negative_prompt: str | None
    cfg: float | None
    style: ProfileOverlayStyle


class ProfileDeliverySettings(BaseModel):
    """Read-only delivery policy of one profile."""

    model_config = ConfigDict(frozen=True)

    title_mode: Literal["none", "generated", "fixed"]
    title: str | None
    hashtags: tuple[str, ...]


class ProfileSettings(BaseModel):
    """Safe read-only settings groups of one profile."""

    model_config = ConfigDict(frozen=True)

    video: ProfileVideoSettings
    rent: ProfileRentSettings
    text: ProfileTextSettings
    delivery: ProfileDeliverySettings


class ProfileRecipeStep(BaseModel):
    """One cube step of a recipe variant in declaration order."""

    model_config = ConfigDict(frozen=True)

    id: str
    cube: str
    work_type: WorkType


class ProfileRecipeVariant(BaseModel):
    """One named content variant of a recipe profile with its ordered steps."""

    model_config = ConfigDict(frozen=True)

    id: str
    type: ContentType
    steps: tuple[ProfileRecipeStep, ...]


class ProfileRecipeCheck(BaseModel):
    """Read-only metadata of one declarative recipe check.

    Prompt texts, rubrics, questions and criteria prompts stay out of this
    view: ``rules`` carries the safe human explanation of why a check rejects
    an item and ``params``/``thresholds``/``floors`` carry its numbers.
    """

    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    kind: str
    stage: str
    enabled: bool = True
    description: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    thresholds: dict[str, float] = Field(default_factory=dict)
    floors: dict[str, int] = Field(default_factory=dict)
    pass_score: int | None = None
    artifact: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    frames: int | None = None
    attempts: int | None = None
    timeout_seconds: float | None = None
    criteria: tuple[str, ...] = ()
    rules: tuple[str, ...] = ()


class ProfileRecipe(BaseModel):
    """Read-only variant plan and checks of a recipe profile."""

    model_config = ConfigDict(frozen=True)

    variants: tuple[ProfileRecipeVariant, ...]
    checks: tuple[ProfileRecipeCheck, ...] = ()


class ProfileDetailResponse(ProfileBaseResponse):
    """One profile with its pipeline blocks, stage metadata and safe settings.

    ``pipeline`` keeps the string block list expected by the existing frontend;
    ``pipeline_blocks`` mirrors it for clients that name the blocks explicitly.
    Ordered stage contracts with checks stay available in ``stages`` and the
    ``pipeline_stages`` alias. ``recipe`` is filled only for recipe profiles;
    legacy profiles keep their ``production`` layers and ``recipe`` stays null.
    """

    pipeline: tuple[PipelineBlock, ...]
    pipeline_blocks: tuple[PipelineBlock, ...] = ()
    stages: tuple[PipelineStageContract, ...]
    pipeline_stages: tuple[PipelineStageContract, ...] = ()
    production: tuple[ProductionStep, ...]
    recipe: ProfileRecipe | None = None
    settings: ProfileSettings


class PromptFile(BaseModel):
    """Text of one prompt file with the name the profile uses."""

    model_config = ConfigDict(frozen=True)

    filename: str
    text: str


class PromptCard(BaseModel):
    """One appearance card with its stable prompt and override flag."""

    model_config = ConfigDict(frozen=True)

    id: str
    values: dict[str, object]
    prompt: str
    overridden: bool


class PromptLibraryCard(BaseModel):
    """One card of a prompt role with stable identity and display text."""

    model_config = ConfigDict(frozen=True)

    id: str
    title: str
    description: str
    body: str


class PromptLibraryRole(BaseModel):
    """Cards, count, rotation policy and next pointer of one prompt role."""

    model_config = ConfigDict(frozen=True)

    role: Literal["text", "video", "image", "qa"]
    count: int = Field(ge=0)
    rotation: Literal["round_robin", "fixed", "none"]
    next: str | None = None
    cards: tuple[PromptLibraryCard, ...]
    message: str | None = None
    label: str = ""
    note: str = ""
    readonly: bool = True
    zero: bool = False
    empty_card: PromptLibraryCard | None = None


class PromptModifier(BaseModel):
    """A profile modifier prompt kept outside the role cards."""

    model_config = ConfigDict(frozen=True)

    id: str
    title: str
    description: str
    body: str


class ProfileCheckPrompt(BaseModel):
    """Read-only prompts, questions and criteria of one declarative check."""

    model_config = ConfigDict(frozen=True)

    id: str
    kind: str
    stage: str
    enabled: bool = True
    name: str | None = None
    description: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    prompt: str | None = None
    questions: dict[str, str] = Field(default_factory=dict)
    rubric: str | None = None
    criteria: tuple[str, ...] = ()
    criteria_link: str | None = None
    criteria_prompts: dict[str, str] = Field(default_factory=dict)
    floors: dict[str, int] = Field(default_factory=dict)
    pass_score: int | None = None
    thresholds: dict[str, float] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    artifact: str | None = None
    frames: int | None = None
    attempts: int | None = None
    timeout_seconds: float | None = None
    prompt_links: tuple[str, ...] = ()


class PromptTopic(BaseModel):
    """One topic of the anti-repeat pool of a profile."""

    model_config = ConfigDict(frozen=True)

    id: int
    text: str
    active: bool = True
    use_count: int = Field(default=0, ge=0)
    last_used_at: str | None = None


class PromptTextSettings(BaseModel):
    """Writer model and anti-repeat windows stored for a profile."""

    model_config = ConfigDict(frozen=True)

    writer_model: str | None = None
    writer_reasoning_effort: str | None = None
    topic_window: int = Field(default=50, ge=0)
    title_window: int = Field(default=50, ge=0)


class ProfilePrompts(BaseModel):
    """Legacy prompt files and the unified role-card library of one profile."""

    model_config = ConfigDict(frozen=True)

    template: PromptFile | None
    cards: tuple[PromptCard, ...]
    photo: PromptFile | None
    roles: dict[str, PromptLibraryRole] = Field(default_factory=dict)
    modifiers: tuple[PromptModifier, ...] = ()
    checks: tuple[ProfileCheckPrompt, ...] = ()
    role_order: tuple[str, ...] = ()
    readonly: bool = True
    topics: tuple[PromptTopic, ...] = ()
    text_settings: PromptTextSettings = Field(default_factory=PromptTextSettings)


class PromptTextRequest(BaseModel):
    """New text of a template, a card override or a photo prompt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


class PromptCardResponse(BaseModel):
    """Rebuilt prompt of one card after an override change."""

    model_config = ConfigDict(frozen=True)

    id: str
    prompt: str
    overridden: bool


class ProfileCreateTitle(BaseModel):
    """Title policy of a profile sent by the creation client.

    ``mode`` is mandatory inside an explicit block. The fields of another
    mode are rejected by the shared delivery validator, not by this model.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: TitleMode
    value: str | None = None
    model: str | None = None
    rules: str | None = None


class ProfileCreateDelivery(BaseModel):
    """Delivery policy of a profile sent by the creation client."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: ProfileCreateTitle | None = None
    hashtags: tuple[str, ...] | None = None


class ProfileCreateRequest(BaseModel):
    """Body of ``POST /content/profiles``.

    The client names the profile either by ``profile_id`` (``category/name``)
    or by a separate ``category`` and ``name``. ``theme`` is the product topic
    and is stored in the existing ``niche`` field of ``profile.yaml``; it is
    never derived from the identifier.

    The method parameters stay flat on purpose: a nested ``params`` block is
    the recipe language of the external uniq engine and is rejected together
    with ``production``, ``producer`` and every other unknown field.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_id: _PROFILE_ID | None = None
    category: _ID_PART | None = None
    name: _ID_PART | None = None
    profile_type: ProfileType
    method: ProductionMethod
    pipeline: tuple[PipelineBlock, ...]
    language: _LANGUAGE_CODE
    theme: _NICHE_CODE
    engine_profile: _ENGINE_PROFILE | None = None
    content_id: ProfileCreateContentId | None = None
    title: str | None = None
    summary: str | None = None
    delivery: ProfileCreateDelivery | None = None
    count: int | None = Field(default=None, ge=1)
    width: int | None = Field(default=None, ge=1)
    height: int | None = Field(default=None, ge=1)
    frames: int | None = Field(default=None, ge=1)
    frames_jitter: int | None = Field(default=None, ge=0)
    fps: int | None = Field(default=None, ge=1)
    image: _NON_EMPTY | None = None
    gpu: _NON_EMPTY | None = None
    max_cost: float | None = Field(default=None, gt=0)
    audio: bool | None = None
    multi_channel: bool = False
    font: _NON_EMPTY | None = None
    footer_font: _NON_EMPTY | None = None
    prompt_template: str | None = None
    text_prompt: str | None = None
    negative_prompt: str | None = None
    looks: tuple[dict[str, Any], ...] | None = None
    look_overrides: dict[str, str] | None = None
    workflow: dict[str, Any] | None = None
    checks: tuple[dict[str, Any], ...] | None = None

    @model_validator(mode="after")
    def _check_identifier(self) -> ProfileCreateRequest:
        """Require exactly one form of the profile identifier."""
        if self.profile_id is not None:
            if self.category is not None or self.name is not None:
                raise ValueError("profile_id и category/name взаимоисключающие")
            return self
        if self.category is None or self.name is None:
            raise ValueError("нужен profile_id или пара category и name")
        return self

    @property
    def target_id(self) -> str:
        """Return the requested ``category/name`` identifier."""
        if self.profile_id is not None:
            return self.profile_id
        if self.category is None or self.name is None:  # pragma: no cover - validator guards it
            raise ValueError("нужен profile_id или пара category и name")
        return f"{self.category}/{self.name}"


class ProfileUpdateRequest(BaseModel):
    """Partial update of the per-profile generation step settings.

    A missing field keeps its value; an explicit ``null`` is rejected because
    every stored value is concrete. ``target = 0`` turns the refill off and
    requires ``refill_at = 0``; otherwise the threshold stays below the goal.
    The mode switches the step between ``manual`` and ``auto``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: StepMode | None = None
    target: int | None = Field(default=None, ge=0, le=1000)
    refill_at: int | None = Field(default=None, ge=0, le=999)

    @model_validator(mode="after")
    def _check_explicit_values(self) -> ProfileUpdateRequest:
        """Reject an explicit ``null`` for fields that always hold a value."""
        for name in ("mode", "target", "refill_at"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} должен быть задан")
        return self


__all__ = [
    "LanguageOption",
    "PipelineCheckContract",
    "PipelineStageContract",
    "ProductionCheck",
    "ProductionStep",
    "ProfileCheckPrompt",
    "ProfileContentIdSettings",
    "ProfileRecipe",
    "ProfileRecipeCheck",
    "ProfileRecipeStep",
    "ProfileRecipeVariant",
    "ProfileCreateContentId",
    "ProfileCreateDelivery",
    "ProfileCreateRequest",
    "ProfileCreateTitle",
    "ProfileDeliverySettings",
    "ProfileBaseResponse",
    "ProfileDetailResponse",
    "ProfileFact",
    "ProfileFormatOptions",
    "ProfileLastRun",
    "ProfileOverlayStyle",
    "ProfilePrompts",
    "ProfileRentSettings",
    "ProfileResponse",
    "ProfileSettings",
    "ProfileTextSettings",
    "ProfileUpdateRequest",
    "ProfileVideoSettings",
    "ProfileYouTubeBinding",
    "ProfilesResponse",
    "PromptCard",
    "PromptCardResponse",
    "PromptFile",
    "PromptLibraryCard",
    "PromptLibraryRole",
    "PromptModifier",
    "PromptTextRequest",
    "PromptTextSettings",
    "PromptTopic",
]
