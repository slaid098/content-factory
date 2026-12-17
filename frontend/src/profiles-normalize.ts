/** Normalizers that convert raw profile API bodies into display models. */

import type {
  ContentType,
  LegacyProductionStep,
  PipelineStage,
  ProductionMethod,
  ProfileCatalog,
  ProfileDetail,
  ProfileLastRun,
  ProfilePrompts,
  ProfileSummary,
  PromptCard,
  PromptCheck,
  PromptFile,
  PromptLibraryCard,
  PromptRole,
  PromptTextSettings,
  PromptTopic,
  StageCheck,
} from "./profiles-model";

/** Normalize the GET /content/profiles response. */
export function normalizeCatalog(value: unknown): ProfileCatalog {
  const body = asObject(value);
  const languages = list(body.languages)
    .filter(isObject)
    .map((item) => ({ code: text(item.code), label: text(item.label) }))
    .filter((item) => item.code !== "");
  const niches = list(body.niches).filter(
    (item): item is string => typeof item === "string" && item !== "",
  );
  return {
    profiles: list(body.profiles)
      .filter(isObject)
      .map(normalizeSummary)
      .filter((item) => item.id !== ""),
    languages,
    niches,
    total: numberValue(body.total),
  };
}

/** Normalize one profile list row. */
export function normalizeSummary(value: unknown): ProfileSummary {
  const body = asObject(value);
  const publicId = text(body.id);
  const canonicalId = text(body.canonical_id) || publicId;
  const id = canonicalId || publicId;
  const legacyId = text(body.legacy_id) || (id.includes("/") ? id : "");
  const slash = id.indexOf("/");
  const category = text(body.category) || (slash < 0 ? text(body.name) : id.slice(0, slash));
  const name = text(body.name) || (slash < 0 ? "" : id.slice(slash + 1));
  return {
    id,
    canonicalId: canonicalId || id,
    legacyId,
    category,
    name,
    language: text(body.language) || "ru",
    languageLabel: text(body.language_label),
    theme: text(body.theme) || text(body.niche),
    niche: text(body.niche) || text(body.theme),
    title: text(body.title),
    summary: text(body.summary),
    cards: optionalNumber(body.cards),
    profileType: body.profile_type === "posts" ? "posts" : "shorts",
    method: normalizeMethod(body.method),
    pipeline: stringList(body.pipeline),
    width: optionalNumber(body.width),
    height: optionalNumber(body.height),
    audio: Boolean(body.audio),
    outputs: normalizeOutputs(body.outputs),
    stock: numberValue(body.stock),
    target: numberValue(body.target),
    refillAt: numberValue(body.refill_at),
    mode: body.mode === "auto" ? "auto" : "manual",
    tripReason: text(body.trip_reason),
    previewUrl: text(body.preview_url),
    lastRun: normalizeLastRun(body.last_run),
  };
}

/** Normalize one profile detail response with stages, checks and settings. */
export function normalizeDetail(value: unknown): ProfileDetail {
  const body = asObject(value);
  const rawStages = Array.isArray(body.stages)
    ? body.stages
    : Array.isArray(body.pipeline_stages)
      ? body.pipeline_stages
      : [];
  const settings = asObject(body.settings);
  return {
    ...normalizeSummary(body),
    stages: rawStages.filter(isObject).map(normalizeStage),
    production: list(body.production).filter(isObject).map(normalizeProduction),
    settings: {
      video: asObject(settings.video),
      rent: asObject(settings.rent),
      text: asObject(settings.text),
      delivery: asObject(settings.delivery),
    },
    deepLink: extractDeepLink(body),
    raw: body,
  };
}

/** Normalize the prompts response: unified roles, modifiers and legacy files. */
export function normalizePrompts(value: unknown): ProfilePrompts {
  const body = asObject(value);
  const roles = Object.entries(asObject(body.roles))
    .filter(([, entry]) => isObject(entry))
    .map(([key, entry]) => normalizeRole(key, asObject(entry)));
  return {
    template: normalizePromptFile(body.template),
    cards: list(body.cards).filter(isObject).map(normalizePromptCard),
    photo: normalizePromptFile(body.photo),
    roles,
    modifiers: list(body.modifiers).filter(isObject).map(normalizeLibraryCard),
    checks: list(body.checks).filter(isObject).map(normalizePromptCheck),
    topics: list(body.topics).filter(isObject).map(normalizeTopic),
    textSettings: normalizeTextSettings(body.text_settings),
  };
}

function normalizeStage(value: Record<string, unknown>): PipelineStage {
  return {
    id: text(value.id) || text(value.block),
    block: text(value.block) || text(value.id),
    step: text(value.step),
    name: text(value.name) || text(value.id) || text(value.block),
    description: text(value.description),
    kind: text(value.kind),
    producer: text(value.producer),
    producers: stringList(value.producers),
    flow: text(value.flow),
    producerFlow: text(value.producer_flow),
    flows: stringList(value.flows),
    engine: text(value.engine),
    mode: text(value.mode),
    defaultMode: text(value.default_mode),
    schedule: text(value.schedule),
    cron: text(value.cron),
    tick: text(value.tick),
    timezone: text(value.timezone),
    scheduleStatus: text(value.schedule_status),
    active: optionalBoolean(value.active),
    entrypoint: text(value.entrypoint),
    prefectDeployment: text(value.prefect_deployment),
    rules: stringList(value.rules),
    thresholds: asObject(value.thresholds),
    prompts: stringList(value.prompts),
    promptLinks: stringList(value.prompt_links),
    rubricLinks: stringList(value.rubric_links),
    settings: asObject(value.settings),
    producerMetadata: isObject(value.producer_metadata) ? value.producer_metadata : null,
    checks: list(value.checks).filter(isObject).map(normalizeCheck),
    raw: value,
  };
}

function normalizeCheck(value: Record<string, unknown>): StageCheck {
  return {
    id: text(value.id),
    name: text(value.name) || text(value.id),
    description: text(value.description),
    kind: text(value.kind),
    stage: text(value.stage),
    engine: text(value.engine),
    implementation: text(value.implementation) || text(value.function),
    function: text(value.function),
    flow: text(value.flow),
    producer: text(value.producer),
    producers: stringList(value.producers),
    mode: text(value.mode),
    schedule: text(value.schedule),
    cron: text(value.cron),
    tick: text(value.tick),
    active: optionalBoolean(value.active),
    scheduleStatus: text(value.schedule_status),
    prefectDeployment: text(value.prefect_deployment),
    rules: stringList(value.rules),
    thresholds: asObject(value.thresholds),
    prompts: stringList(value.prompts),
    promptLinks: stringList(value.prompt_links),
    rubricLinks: stringList(value.rubric_links),
    reasoningEffort: text(value.reasoning_effort),
    raw: value,
  };
}

function normalizePromptCheck(value: Record<string, unknown>): PromptCheck {
  return {
    id: text(value.id),
    kind: text(value.kind),
    stage: text(value.stage),
    enabled: value.enabled !== false,
    name: text(value.name) || text(value.id),
    description: text(value.description),
    model: text(value.model),
    reasoningEffort: text(value.reasoning_effort),
    prompt: text(value.prompt),
    criteria: stringList(value.criteria),
    floors: numberRecord(value.floors),
    passScore: optionalNumber(value.pass_score),
    thresholds: numberRecord(value.thresholds),
    artifact: text(value.artifact),
    promptLinks: stringList(value.prompt_links),
    raw: value,
  };
}

function normalizeTopic(value: Record<string, unknown>): PromptTopic {
  return {
    id: numberValue(value.id),
    text: text(value.text),
    active: value.active !== false,
    useCount: numberValue(value.use_count),
    lastUsedAt: text(value.last_used_at),
  };
}

function normalizeTextSettings(value: unknown): PromptTextSettings {
  const body = asObject(value);
  return {
    writerModel: text(body.writer_model),
    writerReasoningEffort: text(body.writer_reasoning_effort),
    topicWindow: optionalNumber(body.topic_window) ?? 50,
    titleWindow: optionalNumber(body.title_window) ?? 50,
  };
}

function normalizeProduction(value: Record<string, unknown>): LegacyProductionStep {
  return {
    producer: text(value.producer),
    type: value.type === "photo" ? "photo" : "video",
    checks: list(value.checks)
      .filter(isObject)
      .map((check) => ({
        name: text(check.name),
        stage: text(check.stage) || "final",
      })),
  };
}

function normalizePromptCard(value: Record<string, unknown>): PromptCard {
  return {
    id: text(value.id),
    values: asObject(value.values),
    prompt: text(value.prompt),
    overridden: Boolean(value.overridden),
  };
}

function normalizeRole(key: string, value: Record<string, unknown>): PromptRole {
  const cards = list(value.cards)
    .filter(isObject)
    .map(normalizeLibraryCard)
    .filter((card) => card.id !== "" || card.body !== "");
  return {
    key,
    role: text(value.role) || key,
    count: optionalNumber(value.count) ?? cards.length,
    rotation: text(value.rotation) || "none",
    next: text(value.next),
    message: text(value.message),
    cards,
  };
}

function normalizeLibraryCard(value: Record<string, unknown>): PromptLibraryCard {
  return {
    id: text(value.id),
    title: text(value.title) || text(value.id),
    description: text(value.description),
    body: text(value.body),
  };
}

function normalizePromptFile(value: unknown): PromptFile | null {
  if (!isObject(value)) {
    return null;
  }
  const filename = text(value.filename);
  if (filename === "") {
    return null;
  }
  return { filename, text: text(value.text) };
}

function extractDeepLink(body: Record<string, unknown>): string {
  const directKeys = [
    "youtube_kit_url",
    "youtube_kit_link",
    "youtube_url",
    "card_url",
    "deep_link",
    "profile_url",
  ];
  for (const key of directKeys) {
    const value = body[key];
    if (typeof value === "string" && isLinkLike(value.trim())) {
      return value.trim();
    }
  }
  const containers = [
    "youtube_kit",
    "youtube_kit_binding",
    "youtube_kit_link",
    "kit",
    "bindings",
    "binding",
    "links",
    "link",
    "youtube",
    "card",
    "card_link",
  ];
  for (const key of containers) {
    const found = findLink(body[key], 0);
    if (found !== "") {
      return found;
    }
  }
  return "";
}

function findLink(value: unknown, depth: number): string {
  if (depth > 4) {
    return "";
  }
  if (typeof value === "string") {
    const candidate = value.trim();
    return isLinkLike(candidate) ? candidate : "";
  }
  if (Array.isArray(value)) {
    for (const item of value) {
      const found = findLink(item, depth + 1);
      if (found !== "") {
        return found;
      }
    }
    return "";
  }
  if (!isObject(value)) {
    return "";
  }
  for (const key of [
    "url",
    "link",
    "href",
    "value",
    "card_url",
    "youtube_kit",
    "youtube",
    "card",
  ]) {
    const found = findLink(value[key], depth + 1);
    if (found !== "") {
      return found;
    }
  }
  for (const entry of Object.values(value)) {
    const found = findLink(entry, depth + 1);
    if (found !== "") {
      return found;
    }
  }
  return "";
}

function isLinkLike(value: string): boolean {
  return (
    value !== "" && (value.startsWith("/") || value.includes("://") || value.includes("?profile="))
  );
}

function normalizeLastRun(value: unknown): ProfileLastRun | null {
  if (!isObject(value)) {
    return null;
  }
  return {
    status: text(value.status),
    finishedAt: text(value.finished_at),
    generated: numberValue(value.generated),
    failed: numberValue(value.failed),
    error: text(value.error),
  };
}

function normalizeMethod(value: unknown): ProductionMethod {
  return value === "programmatic" || value === "uniqueization" ? value : "generation";
}

function normalizeOutputs(value: unknown): ContentType[] {
  const items = new Set<ContentType>();
  for (const item of list(value)) {
    if (item === "video" || item === "photo") {
      items.add(item);
    }
  }
  return (["video", "photo"] as const).filter((type) => items.has(type));
}

function stringList(value: unknown): string[] {
  return list(value).filter((item): item is string => typeof item === "string");
}

function list(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function optionalBoolean(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null;
}

function numberValue(value: unknown): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : 0;
}

function optionalNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === "") {
    return null;
  }
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function numberRecord(value: unknown): Record<string, number> {
  const result: Record<string, number> = {};
  for (const [key, item] of Object.entries(asObject(value))) {
    const parsed = Number(item);
    if (Number.isFinite(parsed)) {
      result[key] = parsed;
    }
  }
  return result;
}

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function asObject(value: unknown): Record<string, unknown> {
  return isObject(value) ? value : {};
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
