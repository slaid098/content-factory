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

export interface ProfileSupplier {
  id: string;
  variant: string | null;
}

export interface ProfileSummary {
  id: string;
  canonicalId: string;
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
  mode: string;
  refillAt: number;
  tripReason: string | null;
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
  supplier: ProfileSupplier | null;
  suppliers: ProfileSupplier[];
  yt: ProfileYouTubeBinding | null;
}

export interface StepStatus {
  step: string;
  mode: string;
  target: number;
  refillAt: number;
  limit: number;
  errorStreak: number;
  idleTicks: number;
  trippedAt: string | null;
  tripReason: string | null;
  lastSuccessAt: string | null;
}

export interface SupplierRecipeStep {
  id: string;
  cube: string;
  workType: string;
  config: Record<string, unknown>;
}

export interface SupplierRecipeVariant {
  id: string;
  type: string;
  steps: SupplierRecipeStep[];
}

export interface SupplierVariantStock {
  variantId: string;
  type: string;
  raw: number;
  claimed: number;
  pending: number;
}

export interface SupplierStatus {
  mode: string;
  tripReason: string | null;
  steps: StepStatus[];
  variants: SupplierVariantStock[];
}

export interface SupplierSummary {
  id: string;
  description: string;
  target: number;
  refillAt: number;
  variants: SupplierRecipeVariant[];
  status: SupplierStatus;
}

export interface SupplierPrompt {
  variantId: string;
  stepId: string;
  cube: string;
  lines: string[];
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

export interface RecipeStep {
  id: string;
  cube: string;
  workType: string;
}

export interface RecipeVariant {
  id: string;
  type: string;
  steps: RecipeStep[];
}

export interface RecipeCheck {
  id: string;
  name: string;
  kind: string;
  stage: string;
  enabled: boolean;
  description: string | null;
  params: Record<string, unknown>;
  thresholds: Record<string, number>;
  floors: Record<string, number>;
  passScore: number | null;
  artifact: string | null;
  model: string | null;
  reasoningEffort: string | null;
  frames: number | null;
  attempts: number | null;
  timeoutSeconds: number | null;
  criteria: string[];
  rules: string[];
}

export interface ProfileRecipe {
  variants: RecipeVariant[];
  checks: RecipeCheck[];
}

export interface ProfileDetail extends ProfileSummary {
  stages: PipelineStage[];
  recipe: ProfileRecipe | null;
}

export interface ProductionItem {
  profileId: string;
  variantId: string;
  itemKey: string;
  stepId: string;
  status: string;
  outputs: Record<string, unknown>;
  reason: string | null;
  error: string | null;
  createdAt: string;
  updatedAt: string;
}

export interface ProductionItemsPayload {
  profileId: string;
  items: ProductionItem[];
}

export interface ProductionJournalEntry {
  eventId: string;
  profileId: string;
  variantId: string;
  itemKey: string;
  stepId: string;
  event: string;
  reason: string | null;
  createdAt: string;
}

export interface ProductionJournalPayload {
  profileId: string;
  entries: ProductionJournalEntry[];
}

export interface StepRunResult {
  profileId: string;
  step: string;
  status: string;
  flowRunId: string | null;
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

/** Pick the ``category/name`` identifier accepted by production routes. */
export function profileRouteId(profile: { id: string; category: string; name: string }): string {
  if (profile.category !== "" && profile.name !== "") {
    return `${profile.category}/${profile.name}`;
  }
  return profile.id;
}

/** Encode a canonical or legacy profile id as production API path segments. */
function productionProfileUrl(id: string): string {
  const parts = id.split("/").map((part) => encodeURIComponent(part));
  return `/api/v1/production/profiles/${parts.join("/")}`;
}

/** URL of the read-only item queue of one profile. */
export function profileItemsUrl(id: string): string {
  return `${productionProfileUrl(id)}/items`;
}

/** URL of the read-only journal of one profile. */
export function profileJournalUrl(id: string): string {
  return `${productionProfileUrl(id)}/journal`;
}

/** URL of the manual run endpoint of one recipe step. */
export function stepRunUrl(profileId: string, stepId: string): string {
  const parts = profileId.split("/").map((part) => encodeURIComponent(part));
  return `/api/v1/production/steps/${parts.join("/")}/${encodeURIComponent(stepId)}/run`;
}

/** URL of the whole-profile mode endpoint. */
export function profileModeUrl(profileId: string): string {
  const parts = profileId.split("/").map((part) => encodeURIComponent(part));
  return `/api/v1/production/profiles/${parts.join("/")}/mode`;
}

/** URL of the whole-profile guard reset endpoint. */
export function profileResetUrl(profileId: string): string {
  const parts = profileId.split("/").map((part) => encodeURIComponent(part));
  return `/api/v1/production/profiles/${parts.join("/")}/reset`;
}

/** URL of the read-only supplier list. */
export const SUPPLIERS_URL = "/api/v1/production/suppliers";

/** URL of one supplier read-only detail. */
export function supplierUrl(supplierId: string): string {
  return `${SUPPLIERS_URL}/${encodeURIComponent(supplierId)}`;
}

/** URL of the mode endpoint of one supplier recipe step. */
export function supplierStepModeUrl(supplierId: string, stepId: string): string {
  return `${supplierUrl(supplierId)}/${encodeURIComponent(stepId)}/mode`;
}

/** URL of the guard reset endpoint of one supplier recipe step. */
export function supplierStepResetUrl(supplierId: string, stepId: string): string {
  return `${supplierUrl(supplierId)}/${encodeURIComponent(stepId)}/reset`;
}

/** URL of the manual run endpoint of one supplier recipe step. */
export function supplierStepRunUrl(supplierId: string, stepId: string): string {
  return `${supplierUrl(supplierId)}/${encodeURIComponent(stepId)}/run`;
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
  return {
    ...summary,
    stages: listOf(body.stages).map((item) => parseStage(objectOf(item))),
    recipe: parseRecipe(body.recipe),
  };
}

/** Fetch the newest item queue rows of one profile. */
export async function fetchProfileItems(
  id: string,
  limit?: number,
): Promise<ProductionItemsPayload> {
  const query = limit === undefined ? "" : `?limit=${encodeURIComponent(String(limit))}`;
  const body = objectOf(await requestJson(`${profileItemsUrl(id)}${query}`));
  return {
    profileId: textValue(body.profile_id),
    items: listOf(body.items).map((item) => parseProductionItem(objectOf(item))),
  };
}

/** Fetch the newest journal events of one profile. */
export async function fetchProfileJournal(
  id: string,
  limit?: number,
): Promise<ProductionJournalPayload> {
  const query = limit === undefined ? "" : `?limit=${encodeURIComponent(String(limit))}`;
  const body = objectOf(await requestJson(`${profileJournalUrl(id)}${query}`));
  return {
    profileId: textValue(body.profile_id),
    entries: listOf(body.entries).map((item) => parseJournalEntry(objectOf(item))),
  };
}

/** Ask the server to start one manual run of a recipe step. */
export async function runProfileStep(profileId: string, stepId: string): Promise<StepRunResult> {
  const body = objectOf(await requestJson(stepRunUrl(profileId, stepId), { method: "POST" }));
  return {
    profileId: textValue(body.profile_id) || profileId,
    step: textValue(body.step) || stepId,
    status: textValue(body.status) || "started",
    flowRunId: textValue(body.flow_run_id) || null,
  };
}

/** Switch every pipeline step of one profile and return their effective settings. */
export async function setProfileMode(profileId: string, mode: string): Promise<StepStatus[]> {
  const body = objectOf(
    await requestJson(profileModeUrl(profileId), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode }),
    }),
  );
  return listOf(body.steps).map((item) => parseStepStatus(objectOf(item)));
}

/** Clear every pipeline guard of one profile and return the restored settings. */
export async function resetProfile(profileId: string): Promise<StepStatus[]> {
  const body = objectOf(await requestJson(profileResetUrl(profileId), { method: "POST" }));
  return listOf(body.steps).map((item) => parseStepStatus(objectOf(item)));
}

/** Fetch every readable supplier with its variants, prompts and refill status. */
export async function fetchSuppliers(): Promise<SupplierSummary[]> {
  const body = objectOf(await requestJson(SUPPLIERS_URL));
  return listOf(body.suppliers).map((item) => parseSupplier(objectOf(item)));
}

/** Fetch one supplier by id. */
export async function fetchSupplier(id: string): Promise<SupplierSummary> {
  return parseSupplier(objectOf(await requestJson(supplierUrl(id))));
}

/** Switch one supplier recipe step mode. */
export async function setSupplierStepMode(
  supplierId: string,
  stepId: string,
  mode: string,
): Promise<StepStatus> {
  const body = objectOf(
    await requestJson(supplierStepModeUrl(supplierId, stepId), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode }),
    }),
  );
  return parseStepStatus(body);
}

/** Switch every listed supplier recipe step to one mode. */
export async function setSupplierMode(
  supplierId: string,
  stepIds: string[],
  mode: string,
): Promise<void> {
  await Promise.all(stepIds.map((stepId) => setSupplierStepMode(supplierId, stepId, mode)));
}

/** Clear the guard of every listed supplier recipe step. */
export async function resetSupplierSteps(supplierId: string, stepIds: string[]): Promise<void> {
  await Promise.all(
    stepIds.map((stepId) =>
      requestJson(supplierStepResetUrl(supplierId, stepId), { method: "POST" }),
    ),
  );
}

/** Ask the server to start one manual run of a supplier recipe step. */
export async function runSupplierStep(supplierId: string, stepId: string): Promise<StepRunResult> {
  const body = objectOf(
    await requestJson(supplierStepRunUrl(supplierId, stepId), { method: "POST" }),
  );
  return {
    profileId: textValue(body.profile_id) || `supplier/${supplierId}`,
    step: textValue(body.step) || stepId,
    status: textValue(body.status) || "started",
    flowRunId: textValue(body.flow_run_id) || null,
  };
}

/**
 * Prompts and rules declared by the recipe of one supplier.
 *
 * The read-only supplier API returns every step config as is. This helper only
 * picks the declared prompt keys and formats them for display; it computes no
 * rules of its own.
 */
export function supplierPrompts(supplier: SupplierSummary): SupplierPrompt[] {
  const prompts: SupplierPrompt[] = [];
  const seen = new Set<string>();
  for (const variant of supplier.variants) {
    for (const step of variant.steps) {
      const key = `${variant.id}\u0000${step.id}`;
      if (seen.has(key)) {
        continue;
      }
      const lines = stepPromptLines(step.config);
      if (lines.length === 0) {
        continue;
      }
      seen.add(key);
      prompts.push({ variantId: variant.id, stepId: step.id, cube: step.cube, lines });
    }
  }
  return prompts;
}

function stepPromptLines(config: Record<string, unknown>): string[] {
  const lines: string[] = [];
  for (const key of ["system", "prompt", "negative_prompt", "template"]) {
    const value = config[key];
    if (typeof value === "string" && value.trim() !== "") {
      lines.push(value);
    }
  }
  for (const key of ["rules", "questions"]) {
    const value = config[key];
    if (Array.isArray(value)) {
      for (const item of value) {
        const text = displayValue(item);
        if (text !== "") {
          lines.push(text);
        }
      }
      continue;
    }
    if (value === null || typeof value !== "object") {
      continue;
    }
    for (const [name, item] of Object.entries(objectOf(value))) {
      const body = objectOf(item);
      const type = textValue(body.type);
      const instructions = textValue(body.instructions);
      const text =
        instructions === ""
          ? [name, displayValue(item)].filter((part) => part !== "").join(" · ")
          : [name, type, instructions].filter((part) => part !== "").join(" · ");
      if (text !== "") {
        lines.push(text);
      }
    }
  }
  return lines;
}

function displayValue(value: unknown): string {
  if (typeof value === "string") {
    return value;
  }
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  if (value === null || value === undefined) {
    return "";
  }
  if (Array.isArray(value)) {
    return value
      .map((item) => displayValue(item))
      .filter((item) => item !== "")
      .join(" · ");
  }
  const body = objectOf(value);
  const path = rulePath(body.path);
  const op = textValue(body.op);
  if (path !== "" || op !== "") {
    return [path, op, rulePayload(body)].filter((part) => part !== "").join(" · ");
  }
  try {
    return JSON.stringify(value) ?? "";
  } catch {
    return "";
  }
}

function rulePath(raw: unknown): string {
  if (typeof raw === "string") {
    return raw;
  }
  if (!Array.isArray(raw)) {
    return "";
  }
  return raw
    .map((item) => textValue(item))
    .filter((item) => item !== "")
    .join(".");
}

function rulePayload(body: JsonObject): string {
  if ("value" in body) {
    return displayValue(body.value);
  }
  const template = textValue(body.template);
  if (template !== "") {
    return template;
  }
  if (Array.isArray(body.options)) {
    return body.options
      .map((item) => displayValue(item))
      .filter((item) => item !== "")
      .join(" | ");
  }
  const minimum = textValue(body.min);
  const maximum = textValue(body.max);
  if (minimum !== "" || maximum !== "") {
    const range = [minimum, maximum].filter((part) => part !== "").join("..");
    const step = textValue(body.step);
    return step === "" ? range : `${range} · step ${step}`;
  }
  return "";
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
  const number = numberValue(body.number) ?? numberFromId(id);
  const stock = numberValue(body.stock) ?? 0;
  const target = numberValue(body.target) ?? 0;
  const audio = body.audio === true;
  const title = textValue(body.title) || textValue(body.name) || id || "Без названия";
  return {
    id,
    canonicalId,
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
    mode: textValue(body.mode) === "manual" ? "manual" : "auto",
    refillAt: numberValue(body.refill_at) ?? 0,
    tripReason: textValue(body.trip_reason) || null,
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
    supplier: parseProfileSupplier(body.supplier),
    suppliers: listOf(body.suppliers)
      .map((item) => parseProfileSupplier(item))
      .filter((item): item is ProfileSupplier => item !== null),
    yt: parseYoutube(body.yt),
  };
}

function parseProfileSupplier(value: unknown): ProfileSupplier | null {
  if (value === null || value === undefined || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const body = objectOf(value);
  const id = textValue(body.id).trim();
  if (id === "") {
    return null;
  }
  return { id, variant: textValue(body.variant) || null };
}

function parseStepStatus(body: JsonObject): StepStatus {
  return {
    step: textValue(body.step),
    mode: textValue(body.mode) === "manual" ? "manual" : "auto",
    target: numberValue(body.target) ?? 0,
    refillAt: numberValue(body.refill_at) ?? 0,
    limit: numberValue(body.limit) ?? 1,
    errorStreak: numberValue(body.error_streak) ?? 0,
    idleTicks: numberValue(body.idle_ticks) ?? 0,
    trippedAt: textValue(body.tripped_at) || null,
    tripReason: textValue(body.trip_reason) || null,
    lastSuccessAt: textValue(body.last_success_at) || null,
  };
}

function parseSupplier(body: JsonObject): SupplierSummary {
  return {
    id: textValue(body.id),
    description: textValue(body.description),
    target: numberValue(body.target) ?? 0,
    refillAt: numberValue(body.refill_at) ?? 0,
    variants: listOf(body.variants).map((item) => parseSupplierVariant(objectOf(item))),
    status: parseSupplierStatus(objectOf(body.status)),
  };
}

function parseSupplierVariant(body: JsonObject): SupplierRecipeVariant {
  return {
    id: textValue(body.id),
    type: textValue(body.type),
    steps: listOf(body.steps).map((item) => {
      const step = objectOf(item);
      return {
        id: textValue(step.id),
        cube: textValue(step.cube),
        workType: textValue(step.work_type),
        config: objectOf(step.config),
      };
    }),
  };
}

function parseSupplierStatus(body: JsonObject): SupplierStatus {
  return {
    mode: textValue(body.mode) === "manual" ? "manual" : "auto",
    tripReason: textValue(body.trip_reason) || null,
    steps: listOf(body.steps).map((item) => parseStepStatus(objectOf(item))),
    variants: listOf(body.variants).map((item) => {
      const row = objectOf(item);
      return {
        variantId: textValue(row.variant_id),
        type: textValue(row.type),
        raw: numberValue(row.raw) ?? 0,
        claimed: numberValue(row.claimed) ?? 0,
        pending: numberValue(row.pending) ?? 0,
      };
    }),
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

function parseRecipe(value: unknown): ProfileRecipe | null {
  if (value === null || value === undefined || typeof value !== "object" || Array.isArray(value)) {
    return null;
  }
  const body = objectOf(value);
  return {
    variants: listOf(body.variants).map((item) => parseRecipeVariant(objectOf(item))),
    checks: listOf(body.checks).map((item) => parseRecipeCheck(objectOf(item))),
  };
}

function parseRecipeVariant(body: JsonObject): RecipeVariant {
  return {
    id: textValue(body.id),
    type: textValue(body.type),
    steps: listOf(body.steps).map((item) => {
      const step = objectOf(item);
      return {
        id: textValue(step.id),
        cube: textValue(step.cube),
        workType: textValue(step.work_type),
      };
    }),
  };
}

function parseNumberRecord(value: unknown): Record<string, number> {
  const result: Record<string, number> = {};
  for (const [key, item] of Object.entries(objectOf(value))) {
    const parsed = numberValue(item);
    if (parsed !== null) {
      result[key] = parsed;
    }
  }
  return result;
}

function parseRecipeCheck(body: JsonObject): RecipeCheck {
  const id = textValue(body.id);
  return {
    id,
    name: textValue(body.name) || id,
    kind: textValue(body.kind),
    stage: textValue(body.stage),
    enabled: body.enabled !== false,
    description: textValue(body.description) || null,
    params: objectOf(body.params),
    thresholds: parseNumberRecord(body.thresholds),
    floors: parseNumberRecord(body.floors),
    passScore: numberValue(body.pass_score),
    artifact: textValue(body.artifact) || null,
    model: textValue(body.model) || null,
    reasoningEffort: textValue(body.reasoning_effort) || null,
    frames: numberValue(body.frames),
    attempts: numberValue(body.attempts),
    timeoutSeconds: numberValue(body.timeout_seconds),
    criteria: listOf(body.criteria)
      .map((item) => textValue(item))
      .filter((item) => item !== ""),
    rules: listOf(body.rules)
      .map((item) => textValue(item))
      .filter((item) => item !== ""),
  };
}

function parseProductionItem(body: JsonObject): ProductionItem {
  return {
    profileId: textValue(body.profile_id),
    variantId: textValue(body.variant_id),
    itemKey: textValue(body.item_key),
    stepId: textValue(body.step_id),
    status: textValue(body.status),
    outputs: objectOf(body.outputs),
    reason: textValue(body.reason) || null,
    error: textValue(body.error) || null,
    createdAt: textValue(body.created_at),
    updatedAt: textValue(body.updated_at),
  };
}

function parseJournalEntry(body: JsonObject): ProductionJournalEntry {
  return {
    eventId: textValue(body.event_id),
    profileId: textValue(body.profile_id),
    variantId: textValue(body.variant_id),
    itemKey: textValue(body.item_key),
    stepId: textValue(body.step_id),
    event: textValue(body.event),
    reason: textValue(body.reason) || null,
    createdAt: textValue(body.created_at),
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
