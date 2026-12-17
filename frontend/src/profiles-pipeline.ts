/** Read-only pipeline tab: stages with flow, producer, mode, rules and checks. */

import { el, setText, toggle } from "./dom";
import { formatSetting, modeWithRaw } from "./lib/format";
import type { PipelineStage, ProfileDetail, StageCheck } from "./profiles-model";
import { uniqueStrings } from "./profiles-model";

export interface PipelineElements {
  container: HTMLElement;
  message: HTMLElement;
}

const BASE_CHECK_KEYS = new Set([
  "id",
  "name",
  "description",
  "kind",
  "stage",
  "engine",
  "implementation",
  "function",
  "flow",
  "producer",
  "producers",
  "mode",
  "schedule",
  "cron",
  "tick",
  "active",
  "schedule_active",
  "schedule_status",
  "prefect_deployment",
  "rules",
  "thresholds",
  "prompts",
  "prompt_links",
  "rubric_links",
  "reasoning_effort",
]);

/** Render the pipeline and checks tab from the API detail contract. */
export function renderPipeline(elements: PipelineElements, profile: ProfileDetail): void {
  setPipelineMessage(elements.message, "");
  if (profile.stages.length > 0) {
    elements.container.replaceChildren(...profile.stages.map(buildStage));
    return;
  }
  if (profile.production.length > 0) {
    elements.container.replaceChildren(...profile.production.map(buildLegacyStep));
    return;
  }
  const text =
    profile.pipeline.length > 0
      ? `Этапы: ${profile.pipeline.join(" → ")}. Проверки не описаны.`
      : "Пайплайн не описан.";
  elements.container.replaceChildren(el("p", "empty", text));
}

/** Show a pipeline loading error and clear stale stage cards. */
export function renderPipelineMessage(elements: PipelineElements, text: string): void {
  setPipelineMessage(elements.message, text);
  if (text !== "") {
    elements.container.replaceChildren();
  }
}

function setPipelineMessage(node: HTMLElement, text: string): void {
  setText(node, text);
  node.classList.toggle("is-error", text !== "");
  toggle(node, text !== "");
}

function buildStage(stage: PipelineStage): HTMLElement {
  const article = el("article", "pipeline-stage");
  article.dataset.stageId = stage.id;
  const head = el("div", "pipeline-stage-head");
  head.append(el("h3", "", stage.name || stage.id || stage.block));
  if (stage.id !== "" && stage.id !== stage.name) {
    head.append(el("code", "mono", stage.id));
  }
  article.append(head);
  if (stage.description !== "") {
    article.append(el("p", "muted", stage.description));
  }
  const fields = el("dl", "settings-list pipeline-fields");
  appendRows(fields, [
    ["Блок (block)", stage.block],
    ["Этап (step)", stage.step],
    ["Вид (kind)", stage.kind],
    ["Режим (mode)", modeWithRaw(stage.mode)],
    ["Режим по умолчанию (default_mode)", modeWithRaw(stage.defaultMode)],
    ["Flow", stage.flow || stage.producerFlow || stage.flows.join(", ")],
    ["Producer", stage.producer || stage.producers.join(", ")],
    ["Движок (engine)", stage.engine],
    ["Расписание (schedule)", stage.schedule || stage.cron || stage.tick],
    ["Часовой пояс (timezone)", stage.timezone],
    ["Статус расписания (schedule_status)", stage.scheduleStatus],
    ["Активно (active)", stage.active],
    ["Deployment", stage.prefectDeployment],
    ["Точка входа (entrypoint)", stage.entrypoint],
  ]);
  article.append(fields);
  appendListBlock(article, "Правила этапа", stage.rules);
  appendListBlock(
    article,
    "Промпты этапа",
    uniqueStrings([...stage.promptLinks, ...stage.prompts]),
  );
  appendListBlock(article, "Рубрики", stage.rubricLinks);
  appendKeyValues(article, "Пороги этапа", stage.thresholds);
  appendKeyValues(article, "Параметры этапа", stage.settings);
  appendProducerMeta(article, stage.producerMetadata);
  article.append(buildChecks(stage.checks));
  return article;
}

function appendProducerMeta(stage: HTMLElement, meta: Record<string, unknown> | null): void {
  if (meta === null) {
    return;
  }
  const name = text(meta.name) || text(meta.id);
  const description = text(meta.description);
  const rules = stringArray(meta.rules);
  const prompts = stringArray(meta.prompts);
  if (name === "" && description === "" && rules.length === 0 && prompts.length === 0) {
    return;
  }
  const block = el("section", "producer-meta");
  block.append(el("h4", "", "Producer"));
  if (name !== "" || description !== "") {
    block.append(el("p", "", [name, description].filter((part) => part !== "").join(" — ")));
  }
  appendListBlock(block, "Правила producer", rules);
  appendListBlock(block, "Промпты producer", prompts);
  stage.append(block);
}

function buildChecks(checks: StageCheck[]): HTMLElement {
  const section = el("section", "pipeline-checks");
  section.append(el("h4", "", `Проверки (${checks.length})`));
  if (checks.length === 0) {
    section.append(el("p", "muted", "Проверок нет."));
    return section;
  }
  section.append(...checks.map(buildCheck));
  return section;
}

function buildCheck(check: StageCheck): HTMLElement {
  const article = el("details", "pipeline-check");
  article.open = true;
  if (check.id !== "") {
    article.dataset.checkId = check.id;
  }
  const summary = el("summary", "pipeline-check-summary");
  summary.append(el("span", "pipeline-check-name", check.name || check.id || "Проверка"));
  if (check.id !== "" && check.id !== check.name) {
    summary.append(el("code", "mono", check.id));
  }
  article.append(summary);
  if (check.description !== "") {
    article.append(el("p", "muted", check.description));
  }
  const fields = el("dl", "settings-list pipeline-fields");
  appendRows(fields, [
    ["Вид (kind)", check.kind],
    ["Стадия (stage)", check.stage],
    ["Flow", check.flow],
    ["Producer", check.producer || check.producers.join(", ")],
    ["Режим (mode)", modeWithRaw(check.mode)],
    ["Расписание (schedule)", check.schedule || check.cron || check.tick],
    ["Движок (engine)", check.engine],
    ["Реализация", check.implementation || check.function],
    ["Активно (active)", check.active],
    ["Статус расписания", check.scheduleStatus],
    ["Deployment", check.prefectDeployment],
    ["Reasoning effort", check.reasoningEffort],
  ]);
  article.append(fields);
  appendListBlock(article, "Правила", check.rules);
  appendKeyValues(article, "Пороги", check.thresholds);
  appendListBlock(article, "Промпты", uniqueStrings([...check.promptLinks, ...check.prompts]));
  appendListBlock(article, "Рубрики", check.rubricLinks);
  appendCheckExtras(article, check);
  return article;
}

function appendCheckExtras(article: HTMLElement, check: StageCheck): void {
  const extra: Array<[string, unknown]> = [];
  for (const [key, value] of Object.entries(check.raw)) {
    if (BASE_CHECK_KEYS.has(key) || isEmptyExtra(value)) {
      continue;
    }
    extra.push([key, value]);
  }
  if (extra.length === 0) {
    return;
  }
  const list = el("dl", "settings-list pipeline-fields");
  appendRows(list, extra, false);
  const block = el("section", "check-extra");
  block.append(el("h5", "", "Параметры проверки"), list);
  article.append(block);
}

function buildLegacyStep(step: ProfileDetail["production"][number]): HTMLElement {
  const article = el("article", "pipeline-stage");
  const head = el("div", "pipeline-stage-head");
  head.append(el("h3", "", step.producer || "Этап"), el("code", "mono", step.type));
  article.append(head);
  const checks = el("section", "pipeline-checks");
  checks.append(el("h4", "", `Проверки (${step.checks.length})`));
  if (step.checks.length === 0) {
    checks.append(el("p", "muted", "Проверок нет."));
  }
  for (const check of step.checks) {
    checks.append(el("p", "pipeline-legacy-check", `${check.name} · ${check.stage}`));
  }
  article.append(checks);
  return article;
}

function appendRows(target: HTMLElement, rows: Array<[string, unknown]>, skipEmpty = true): void {
  for (const [label, value] of rows) {
    if (skipEmpty && (value === null || value === undefined || value === "")) {
      continue;
    }
    if (skipEmpty && Array.isArray(value) && value.length === 0) {
      continue;
    }
    const row = el("div", "settings-row");
    row.append(el("dt", "", label), el("dd", "", formatSetting(value)));
    target.append(row);
  }
}

function appendListBlock(parent: HTMLElement, title: string, items: string[]): void {
  if (items.length === 0) {
    return;
  }
  const block = el("div", "pipeline-list-block");
  block.append(el("h4", "", title));
  const list = el("ul", "pipeline-rules");
  for (const item of items) {
    list.append(el("li", "", item));
  }
  block.append(list);
  parent.append(block);
}

function appendKeyValues(
  parent: HTMLElement,
  title: string,
  values: Record<string, unknown>,
): void {
  const entries = Object.entries(values);
  if (entries.length === 0) {
    return;
  }
  const block = el("div", "pipeline-list-block");
  block.append(el("h4", "", title));
  const list = el("dl", "settings-list pipeline-fields");
  appendRows(list, entries, false);
  block.append(list);
  parent.append(block);
}

function isEmptyExtra(value: unknown): boolean {
  if (value === null || value === undefined || value === "" || value === false) {
    return true;
  }
  if (Array.isArray(value)) {
    return value.length === 0;
  }
  if (isRecord(value)) {
    return Object.keys(value).length === 0;
  }
  return false;
}

function stringArray(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === "string")
    : [];
}

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
