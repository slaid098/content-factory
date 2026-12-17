/** API types and same-origin requests used by the mockup UI. */

import { languageName } from "./lib/format";
import { ApiError, MESSAGES, requestJson } from "./lib/http";

type JsonObject = Record<string, unknown>;

export interface StockRow {
  language: string;
  label: string;
  stock: number;
  target: number;
}

export interface StockPayload {
  generatedAt: string;
  languages: StockRow[];
  general: StockRow[];
}

export interface ProfileFact {
  label: string;
  value: string;
}

export interface ProfileFormatOptions {
  active: string;
  plan: string[];
  note: string;
}

export interface ProfileYouTubeBinding {
  channel: string;
  binding: string;
  url: string;
}

export interface ProfileSummary {
  id: string;
  canonicalId: string;
  legacyId: string;
  category: string;
  name: string;
  language: string;
  languageLabel: string;
  niche: string;
  theme: string;
  title: string;
  summary: string;
  profileType: string;
  method: string;
  audio: boolean;
  stock: number;
  target: number;
  number: number | null;
  deliverable: boolean;
  audioLabel: string;
  stockSummary: string;
  promptSummary: string;
  checkSummary: string;
  pipelineSummary: string;
  facts: ProfileFact[];
  flow: string[];
  formatOptions: ProfileFormatOptions | null;
  defaultRole: string | null;
  yt: ProfileYouTubeBinding | null;
}

export interface PipelineCheckLine {
  name: string;
  description: string;
}

export interface PipelineStageCheck {
  id: string;
  name: string;
  description: string;
  rules: string[];
}

export interface PipelineStage {
  id: string;
  block: string;
  name: string;
  description: string;
  flow: string;
  producerFlow: string;
  mode: string;
  flowLabel: string;
  subtitle: string;
  displayChecks: PipelineCheckLine[];
  checks: PipelineStageCheck[];
}

export interface ProfileDetail extends ProfileSummary {
  stages: PipelineStage[];
}

export interface PromptLibraryCard {
  id: string;
  title: string;
  description: string;
  body: string;
}

export interface PromptRole {
  role: string;
  count: number;
  rotation: string;
  next: string | null;
  message: string | null;
  label: string;
  note: string;
  readonly: boolean;
  zero: boolean;
  cards: PromptLibraryCard[];
  emptyCard: PromptLibraryCard | null;
}

export interface ProfilePromptsPayload {
  roles: Record<string, PromptRole>;
  roleOrder: string[];
}

export interface SettingRow {
  key: string;
  description: string;
  value: string;
  src: string;
}

export interface SettingGroup {
  key: string;
  title: string;
  source: string;
  open: boolean;
  rows: SettingRow[];
}

export interface SettingsPayload {
  groups: SettingGroup[];
  maxCount: number | null;
  retentionHours: number | null;
}

export interface ArchiveItem {
  language: string;
  languageLabel: string;
  requestId: string;
  size: number;
  createdAt: string;
  expiresAt: string;
  storage: string;
  url: string | null;
  files: number | null;
  profile: string | null;
  type: string | null;
}

export interface DeliveryJob {
  requestId: string;
  language: string;
  status: string;
  createdAt: string;
  expiresAt: string;
  size: number;
  files: number;
  url: string | null;
  error: string | null;
  profile: string | null;
  type: string | null;
}

export interface DeliveryJobRequest {
  address: { language: string } | { profile: string };
  count: number;
  requestId: string;
}

export interface ProfileLanguageOption {
  code: string;
  label: string;
}

export interface ProfileFilters {
  profileType?: string;
  method?: string;
  language?: string;
  niche?: string;
}

export interface ProfilesPayload {
  profiles: ProfileSummary[];
  total: number;
  languages: ProfileLanguageOption[];
  niches: string[];
}

/** Encode a canonical or legacy profile id as API path segments. */
export function profileUrl(id: string): string {
  const parts = id.split("/").map((part) => encodeURIComponent(part));
  return `/api/v1/content/profiles/${parts.join("/")}`;
}

/** URL of the prompt library of one profile. */
export function profilePromptsUrl(id: string): string {
  return `${profileUrl(id)}/prompts`;
}

/** Fetch the flat profile list with additive card summaries and filter catalog. */
export async function fetchProfiles(filters: ProfileFilters = {}): Promise<ProfilesPayload> {
  const params = new URLSearchParams();
  if (filters.profileType) {
    params.set("profile_type", filters.profileType);
  }
  if (filters.method) {
    params.set("method", filters.method);
  }
  if (filters.language) {
    params.set("language", filters.language);
  }
  if (filters.niche) {
    params.set("niche", filters.niche);
  }
  const query = params.toString();
  const url = query === "" ? "/api/v1/content/profiles" : `/api/v1/content/profiles?${query}`;
  const body = objectOf(await requestJson(url));
  const profiles = listOf(body.profiles)
    .map((item) => parseProfileSummary(objectOf(item)))
    .filter((item) => item.id !== "");
  const total = numberValue(body.total);
  const languages = listOf(body.languages)
    .map((item) => {
      const row = objectOf(item);
      const code = textValue(row.code).trim();
      return { code, label: textValue(row.label) || languageName(code) };
    })
    .filter((item) => item.code !== "");
  const niches = listOf(body.niches)
    .map((item) => textValue(item).trim())
    .filter((item) => item !== "");
  return {
    profiles,
    total: total === null ? profiles.length : total,
    languages,
    niches,
  };
}

/** Fetch one profile detail by canonical or legacy id. */
export async function fetchProfileDetail(id: string): Promise<ProfileDetail> {
  const body = objectOf(await requestJson(profileUrl(id)));
  const summary = parseProfileSummary(body);
  if (summary.id === "") {
    throw new ApiError(MESSAGES.badResponse, 0);
  }
  return { ...summary, stages: listOf(body.stages).map((item) => parseStage(objectOf(item))) };
}

/** Fetch the read-only prompt library of one profile. */
export async function fetchProfilePrompts(id: string): Promise<ProfilePromptsPayload> {
  const body = objectOf(await requestJson(profilePromptsUrl(id)));
  const roles: Record<string, PromptRole> = {};
  for (const [key, value] of Object.entries(objectOf(body.roles))) {
    const role = parseRole(key, objectOf(value));
    roles[key] = role;
  }
  const order = listOf(body.role_order)
    .map((item) => textValue(item))
    .filter((item) => item !== "" && item in roles);
  return {
    roles,
    roleOrder: order.length > 0 ? order : Object.keys(roles),
  };
}

/** Fetch stock, loop state and snapshot time. */
export async function fetchStock(): Promise<StockPayload> {
  const body = objectOf(await requestJson("/api/v1/stock"));
  const languages = listOf(body.languages).map((item) => parseStockRow(objectOf(item)));
  const general = listOf(body.general).map((item) => parseStockRow(objectOf(item)));
  return {
    generatedAt: textValue(body.generated_at),
    languages,
    general,
  };
}

/** Fetch live delivery archives. */
export async function fetchArchives(): Promise<ArchiveItem[]> {
  const data = await requestJson("/api/v1/content/archives");
  if (!Array.isArray(data)) {
    throw new ApiError(MESSAGES.badResponse, 0);
  }
  return data.map((item) => parseArchive(objectOf(item)));
}

/** Fetch the read-only settings overview with ordered masked groups. */
export async function fetchSettingsOverview(): Promise<SettingsPayload> {
  const body = objectOf(await requestJson("/api/v1/content/settings/overview"));
  const delivery = objectOf(body.delivery);
  const runtime = objectOf(body.runtime);
  const config = objectOf(body.config);
  const maxCount = firstNumber([
    delivery.max_count,
    objectOf(config.delivery).max_count,
    objectOf(runtime.delivery).max_count,
  ]);
  const retentionHours = firstNumber([body.delivery_retention_hours, delivery.retention_hours]);
  const groups = listOf(body.groups)
    .map((item) => parseSettingGroup(objectOf(item)))
    .filter((group) => group.key !== "" || group.title !== "");
  return { groups, maxCount, retentionHours };
}

/** Start an asynchronous archive build and return its initial job state. */
export async function startDeliveryJob(request: DeliveryJobRequest): Promise<DeliveryJob> {
  const address =
    "language" in request.address
      ? { language: request.address.language }
      : { profile: request.address.profile };
  const data = await requestJson(
    "/api/v1/content/deliveries/link",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        ...address,
        count: request.count,
        request_id: request.requestId,
      }),
    },
    300000,
  );
  return parseJob(objectOf(data));
}

/** Poll one delivery job. */
export async function fetchDeliveryJob(language: string, requestId: string): Promise<DeliveryJob> {
  const url = `/api/v1/content/deliveries/${encodeURIComponent(language)}/${encodeURIComponent(requestId)}`;
  return parseJob(objectOf(await requestJson(url)));
}

function parseStockRow(body: JsonObject): StockRow {
  const language = textValue(body.language);
  return {
    language,
    label: textValue(body.label) || language.toUpperCase(),
    stock: numberValue(body.stock) ?? 0,
    target: numberValue(body.target) ?? 0,
  };
}

function parseProfileSummary(body: JsonObject): ProfileSummary {
  const id = textValue(body.id) || textValue(body.canonical_id);
  const canonicalId = textValue(body.canonical_id) || id;
  const legacyId = textValue(body.legacy_id);
  const number = numberValue(body.number) ?? numberFromId(id);
  const stock = numberValue(body.stock) ?? 0;
  const target = numberValue(body.target) ?? 0;
  const audio = body.audio === true;
  const title = textValue(body.title) || textValue(body.name) || id || "Без названия";
  return {
    id,
    canonicalId,
    legacyId,
    category: textValue(body.category),
    name: textValue(body.name),
    language: textValue(body.language),
    languageLabel: textValue(body.language_label),
    niche: textValue(body.niche) || textValue(body.theme),
    theme: textValue(body.theme) || textValue(body.niche),
    title,
    summary: textValue(body.summary),
    profileType: body.profile_type === "posts" ? "posts" : "shorts",
    method: textValue(body.method) || "generation",
    audio,
    stock,
    target,
    number,
    deliverable: body.deliverable !== false,
    audioLabel: textValue(body.audio_label) || (audio ? "да" : "нет"),
    stockSummary: textValue(body.stock_summary) || `${stock} / ${target}`,
    promptSummary: textValue(body.prompt_summary) || "—",
    checkSummary: textValue(body.check_summary) || "—",
    pipelineSummary: textValue(body.pipeline_summary) || "—",
    facts: listOf(body.facts)
      .map((item) => {
        const row = objectOf(item);
        return { label: textValue(row.label), value: textValue(row.value) };
      })
      .filter((item) => item.label !== ""),
    flow: listOf(body.flow)
      .map((item) => textValue(item))
      .filter((item) => item !== ""),
    formatOptions: parseFormatOptions(body.format_options),
    defaultRole: textValue(body.default_role) || null,
    yt: parseYoutube(body.yt),
  };
}

function parseFormatOptions(value: unknown): ProfileFormatOptions | null {
  if (value === null || value === undefined || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const body = objectOf(value);
  const active = textValue(body.active);
  if (active === "") {
    return null;
  }
  return {
    active,
    plan: listOf(body.plan)
      .map((item) => textValue(item))
      .filter((item) => item !== ""),
    note: textValue(body.note),
  };
}

function parseYoutube(value: unknown): ProfileYouTubeBinding | null {
  if (value === null || value === undefined || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const body = objectOf(value);
  const channel = textValue(body.channel);
  const binding = textValue(body.binding);
  const url = textValue(body.url);
  if (channel === "" || binding === "" || url === "") {
    return null;
  }
  return { channel, binding, url };
}

function parseStage(body: JsonObject): PipelineStage {
  const id = textValue(body.id) || textValue(body.block);
  return {
    id,
    block: textValue(body.block) || id,
    name: textValue(body.name) || id || textValue(body.block),
    description: textValue(body.description),
    flow: textValue(body.flow),
    producerFlow: textValue(body.producer_flow),
    mode: textValue(body.mode),
    flowLabel: textValue(body.flow_label),
    subtitle: textValue(body.subtitle),
    displayChecks: listOf(body.display_checks).map((item) => {
      const check = objectOf(item);
      return { name: textValue(check.name), description: textValue(check.description) };
    }),
    checks: listOf(body.checks).map((item) => {
      const check = objectOf(item);
      return {
        id: textValue(check.id),
        name: textValue(check.name) || textValue(check.id),
        description: textValue(check.description),
        rules: listOf(check.rules)
          .map((rule) => textValue(rule))
          .filter((rule) => rule !== ""),
      };
    }),
  };
}

function parseRole(key: string, body: JsonObject): PromptRole {
  const role = textValue(body.role) || key;
  const count = numberValue(body.count) ?? 0;
  const zero = body.zero === true || count === 0;
  return {
    role,
    count,
    rotation: textValue(body.rotation) || "none",
    next: textValue(body.next) || null,
    message: textValue(body.message) || null,
    label: textValue(body.label),
    note: textValue(body.note),
    readonly: body.readonly !== false,
    zero,
    cards: listOf(body.cards).map((item) => parsePromptCard(objectOf(item))),
    emptyCard: parseNullablePromptCard(body.empty_card),
  };
}

function parseNullablePromptCard(value: unknown): PromptLibraryCard | null {
  if (value === null || value === undefined || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  return parsePromptCard(objectOf(value));
}

function parsePromptCard(body: JsonObject): PromptLibraryCard {
  return {
    id: textValue(body.id),
    title: textValue(body.title),
    description: textValue(body.description),
    body: textValue(body.body),
  };
}

function parseSettingGroup(body: JsonObject): SettingGroup {
  return {
    key: textValue(body.key),
    title: textValue(body.title),
    source: textValue(body.source),
    open: body.open === true,
    rows: listOf(body.rows).map((item) => {
      const row = objectOf(item);
      return {
        key: textValue(row.key),
        description: textValue(row.description),
        value: textValue(row.value),
        src: textValue(row.src),
      };
    }),
  };
}

function parseArchive(body: JsonObject): ArchiveItem {
  return {
    language: textValue(body.language),
    languageLabel: textValue(body.language_label),
    requestId: textValue(body.request_id),
    size: numberValue(body.size) ?? 0,
    createdAt: textValue(body.created_at),
    expiresAt: textValue(body.expires_at),
    storage: textValue(body.storage) || "local",
    url: textValue(body.url) || null,
    files: numberValue(body.files),
    profile: textValue(body.profile) || null,
    type: textValue(body.type) || null,
  };
}

function parseJob(body: JsonObject): DeliveryJob {
  return {
    requestId: textValue(body.request_id),
    language: textValue(body.language),
    status: textValue(body.status),
    createdAt: textValue(body.created_at),
    expiresAt: textValue(body.expires_at),
    size: numberValue(body.size) ?? 0,
    files: numberValue(body.files) ?? 0,
    url: textValue(body.url) || null,
    error: textValue(body.error) || null,
    profile: textValue(body.profile) || null,
    type: textValue(body.type) || null,
  };
}

function numberFromId(id: string): number | null {
  const match = /profile_([1-9]\d*)$/.exec(id);
  return match?.[1] ? Number.parseInt(match[1], 10) : null;
}

function objectOf(value: unknown): JsonObject {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return {};
  }
  return value as JsonObject;
}

function listOf(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function textValue(value: unknown): string {
  if (typeof value === "string") {
    return value;
  }
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  return "";
}

function numberValue(value: unknown): number | null {
  if (value === null || value === undefined || value === "") {
    return null;
  }
  const parsed = typeof value === "number" ? value : Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function firstNumber(values: unknown[]): number | null {
  for (const value of values) {
    const parsed = numberValue(value);
    if (parsed !== null) {
      return parsed;
    }
  }
  return null;
}
