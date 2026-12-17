/** Normalized profile contracts, URL builders and shared display helpers. */

export type ContentType = "video" | "photo";
export type ProfileType = "shorts" | "posts";
export type ProductionMethod = "generation" | "programmatic" | "uniqueization";
export type StepMode = "manual" | "auto";

export interface ProfileLastRun {
  status: string;
  finishedAt: string;
  generated: number;
  failed: number;
  error: string;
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
  cards: number | null;
  profileType: ProfileType;
  method: ProductionMethod;
  pipeline: string[];
  width: number | null;
  height: number | null;
  audio: boolean;
  outputs: ContentType[];
  stock: number;
  target: number;
  refillAt: number;
  mode: StepMode;
  tripReason: string;
  previewUrl: string;
  lastRun: ProfileLastRun | null;
}

export interface StageCheck {
  id: string;
  name: string;
  description: string;
  kind: string;
  stage: string;
  engine: string;
  implementation: string;
  function: string;
  flow: string;
  producer: string;
  producers: string[];
  mode: string;
  schedule: string;
  cron: string;
  tick: string;
  active: boolean | null;
  scheduleStatus: string;
  prefectDeployment: string;
  rules: string[];
  thresholds: Record<string, unknown>;
  prompts: string[];
  promptLinks: string[];
  rubricLinks: string[];
  reasoningEffort: string;
  raw: Record<string, unknown>;
}

export interface PipelineStage {
  id: string;
  block: string;
  step: string;
  name: string;
  description: string;
  kind: string;
  producer: string;
  producers: string[];
  flow: string;
  producerFlow: string;
  flows: string[];
  engine: string;
  mode: string;
  defaultMode: string;
  schedule: string;
  cron: string;
  tick: string;
  timezone: string;
  scheduleStatus: string;
  active: boolean | null;
  entrypoint: string;
  prefectDeployment: string;
  rules: string[];
  thresholds: Record<string, unknown>;
  prompts: string[];
  promptLinks: string[];
  rubricLinks: string[];
  settings: Record<string, unknown>;
  producerMetadata: Record<string, unknown> | null;
  checks: StageCheck[];
  raw: Record<string, unknown>;
}

export interface LegacyProductionCheck {
  name: string;
  stage: string;
}

export interface LegacyProductionStep {
  producer: string;
  type: ContentType;
  checks: LegacyProductionCheck[];
}

export interface PromptFile {
  filename: string;
  text: string;
}

export interface PromptCard {
  id: string;
  values: Record<string, unknown>;
  prompt: string;
  overridden: boolean;
}

export interface PromptLibraryCard {
  id: string;
  title: string;
  description: string;
  body: string;
}

export interface PromptRole {
  key: string;
  role: string;
  count: number;
  rotation: string;
  next: string;
  message: string;
  cards: PromptLibraryCard[];
}

export interface PromptModifier extends PromptLibraryCard {}

export interface PromptCheck {
  id: string;
  kind: string;
  stage: string;
  enabled: boolean;
  name: string;
  description: string;
  model: string;
  reasoningEffort: string;
  prompt: string;
  criteria: string[];
  floors: Record<string, number>;
  passScore: number | null;
  thresholds: Record<string, number>;
  artifact: string;
  promptLinks: string[];
  raw: Record<string, unknown>;
}

export interface PromptTopic {
  id: number;
  text: string;
  active: boolean;
  useCount: number;
  lastUsedAt: string;
}

export interface PromptTextSettings {
  writerModel: string;
  writerReasoningEffort: string;
  topicWindow: number;
  titleWindow: number;
}

export interface ProfilePrompts {
  template: PromptFile | null;
  cards: PromptCard[];
  photo: PromptFile | null;
  roles: PromptRole[];
  modifiers: PromptModifier[];
  checks: PromptCheck[];
  topics: PromptTopic[];
  textSettings: PromptTextSettings;
}

export interface ProfileSettings {
  video: Record<string, unknown>;
  rent: Record<string, unknown>;
  text: Record<string, unknown>;
  delivery: Record<string, unknown>;
}

export interface ProfileDetail extends ProfileSummary {
  stages: PipelineStage[];
  production: LegacyProductionStep[];
  settings: ProfileSettings;
  deepLink: string;
  raw: Record<string, unknown>;
}

export interface ProfileCatalog {
  profiles: ProfileSummary[];
  languages: Array<{ code: string; label: string }>;
  niches: string[];
  total: number;
}

export interface CatalogRequest {
  profileType: string;
  method: string;
  language: string;
  niche: string;
}

const API = "/api/v1/content/profiles";

/** Build the canonical or legacy detail URL of one profile. */
export function profileUrl(id: string): string {
  const slash = id.indexOf("/");
  if (slash < 0) {
    return `${API}/${encodeURIComponent(id)}`;
  }
  const category = id.slice(0, slash);
  const name = id.slice(slash + 1);
  return `${API}/${encodeURIComponent(category)}/${encodeURIComponent(name)}`;
}

/** Build the prompts URL of one profile. */
export function profilePromptsUrl(id: string): string {
  return `${profileUrl(id)}/prompts`;
}

/** Build the production mode URL of one profile. */
export function profileModeUrl(id: string): string {
  return `${profileProductionUrl(id)}/mode`;
}

/** Build the production guard reset URL of one profile. */
export function profileResetUrl(id: string): string {
  return `${profileProductionUrl(id)}/reset`;
}

function profileProductionUrl(id: string): string {
  const slash = id.indexOf("/");
  if (slash < 0) {
    return `/api/v1/production/profiles/${encodeURIComponent(id)}`;
  }
  const category = id.slice(0, slash);
  const name = id.slice(slash + 1);
  return `/api/v1/production/profiles/${encodeURIComponent(category)}/${encodeURIComponent(name)}`;
}

/** Build the list URL with every active backend filter. */
export function profilesListUrl(request: CatalogRequest): string {
  const params = new URLSearchParams();
  if (request.language !== "") {
    params.set("language", request.language);
  }
  if (request.niche !== "") {
    params.set("niche", request.niche);
  }
  if (request.profileType !== "") {
    params.set("profile_type", request.profileType);
  }
  if (request.method !== "") {
    params.set("method", request.method);
  }
  const query = params.toString();
  return query === "" ? API : `${API}?${query}`;
}

/** Return the display number of a profile id, if it has a profile_<N> part. */
export function profileNumber(id: string): string {
  const match = /(?:^|\/)profile_(\d+)$/.exec(id);
  return match?.[1] ?? "";
}

/** Return the short heading of a profile: «Профиль N» or its id. */
export function profileHeading(profile: ProfileSummary): string {
  const number = profileNumber(profile.canonicalId) || profileNumber(profile.id);
  return number === "" ? profile.id || profile.canonicalId : `Профиль ${number}`;
}

/** Return the deep link of a profile card. */
export function profileDeepLink(id: string): string {
  const url = new URL(window.location.href);
  url.search = "";
  url.hash = "";
  url.searchParams.set("profile", id);
  return `${url.pathname}?${url.searchParams.toString()}`;
}

/** Collect unique prompt links of every stage in order. */
export function stagePrompts(stages: PipelineStage[]): string[] {
  const all = stages.flatMap((stage) => [...stage.promptLinks, ...stage.prompts]);
  return uniqueStrings(all);
}

/** Collect checks of every stage in order. */
export function stageChecks(stages: PipelineStage[]): StageCheck[] {
  return stages.flatMap((stage) => stage.checks);
}

/** Deduplicate and drop empty strings while preserving order. */
export function uniqueStrings(items: string[]): string[] {
  return [...new Set(items.filter((item) => item !== ""))];
}
