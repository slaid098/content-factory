/** Profile catalog: search, backend filters, labeled cards and mode toggle. */

import { el, setMessage, setText, toggle } from "./dom";
import { errorMessage } from "./lib/errors";
import { formatCount, languageName, methodLabel, profileTypeLabel } from "./lib/format";
import { requestJson } from "./lib/http";
import { icon } from "./profiles-icons";
import type {
  CatalogRequest,
  ProfileCatalog,
  ProfileDetail,
  ProfileSummary,
  StepMode,
} from "./profiles-model";
import {
  profileHeading,
  profileModeUrl,
  profilesListUrl,
  profileUrl,
  stageChecks,
  stagePrompts,
} from "./profiles-model";
import { normalizeCatalog, normalizeDetail } from "./profiles-normalize";

export interface CatalogElements {
  listView: HTMLElement;
  list: HTMLElement;
  shortsGroup: HTMLElement;
  postsGroup: HTMLElement;
  shorts: HTMLElement;
  posts: HTMLElement;
  empty: HTMLElement;
  message: HTMLElement;
  loading: HTMLElement;
  refresh: HTMLButtonElement;
  search: HTMLInputElement;
  typeFilter: HTMLSelectElement;
  methodFilter: HTMLSelectElement;
  languageFilter: HTMLSelectElement;
  nicheFilter: HTMLSelectElement;
  count: HTMLElement;
}

export interface CatalogOptions {
  onOpen: (id: string, trigger: HTMLButtonElement) => void;
  onModeChange?: (id: string, mode: StepMode, tripReason: string) => void;
}

export interface CatalogView {
  load: (force?: boolean) => Promise<void>;
  profiles: () => ProfileSummary[];
  resolve: (id: string) => ProfileSummary | null;
  syncMode: (id: string, mode: StepMode, tripReason: string) => void;
}

export interface RowController {
  node: HTMLLIElement;
  profile: ProfileSummary;
  applyDetail: (detail: ProfileDetail) => void;
  update: () => void;
  setBusy: (busy: boolean) => void;
  setStatus: (text: string, isError: boolean) => void;
}

interface FilterState extends CatalogRequest {}

const TYPE_OPTIONS: Array<[string, string]> = [
  ["", "Все типы"],
  ["shorts", "Шортсы"],
  ["posts", "Посты"],
];
const METHOD_OPTIONS: Array<[string, string]> = [
  ["", "Все способы"],
  ["generation", "Генерация"],
  ["programmatic", "Программная"],
  ["uniqueization", "Уникализация"],
];

/** Build the profiles catalog view once. */
export function createCatalog(elements: CatalogElements, options: CatalogOptions): CatalogView {
  const profiles: ProfileSummary[] = [];
  const rows = new Map<string, RowController>();
  const pending = new Set<string>();
  const details = new Map<string, ProfileDetail>();
  const filters: FilterState = { profileType: "", method: "", language: "", niche: "" };
  let total = 0;
  let loadingPromise: Promise<void> | null = null;
  let loaded = false;

  async function load(force = false): Promise<void> {
    if (loadingPromise !== null) {
      return loadingPromise;
    }
    if (loaded && !force) {
      return;
    }
    loadingPromise = runLoad().finally(() => {
      loadingPromise = null;
    });
    return loadingPromise;
  }

  async function runLoad(): Promise<void> {
    elements.refresh.disabled = true;
    setFiltersBusy(true);
    elements.shorts.setAttribute("aria-busy", "true");
    elements.posts.setAttribute("aria-busy", "true");
    setText(elements.loading, "Загружаем профили…");
    toggle(elements.loading, true);
    setMessage(elements.message, "");
    try {
      let catalog = normalizeCatalog(await requestJson(profilesListUrl(filters)));
      while (dropMissingFilters(catalog)) {
        catalog = normalizeCatalog(await requestJson(profilesListUrl(filters)));
      }
      fillCatalog(catalog);
      profiles.splice(0, profiles.length, ...catalog.profiles);
      total = catalog.total;
      details.clear();
      renderRows();
      await Promise.allSettled(profiles.map((profile) => enrich(profile)));
      loaded = true;
    } catch (error) {
      loaded = false;
      setMessage(elements.message, errorMessage(error));
      if (profiles.length === 0) {
        toggle(elements.shortsGroup, false);
        toggle(elements.postsGroup, false);
        toggle(elements.list, false);
        toggle(elements.empty, false);
      }
    } finally {
      elements.refresh.disabled = false;
      setFiltersBusy(false);
      elements.shorts.removeAttribute("aria-busy");
      elements.posts.removeAttribute("aria-busy");
      toggle(elements.loading, false);
    }
  }

  async function enrich(profile: ProfileSummary): Promise<void> {
    try {
      const detail = normalizeDetail(await requestJson(profileUrl(profile.id)));
      if (!isCurrent(profile.id)) {
        return;
      }
      details.set(profile.id, detail);
      rows.get(profile.id)?.applyDetail(detail);
    } catch {
      // A card still renders the list-level data when its detail is unavailable.
    }
  }

  function isCurrent(id: string): boolean {
    return profiles.some((item) => item.id === id);
  }

  function dropMissingFilters(catalog: ProfileCatalog): boolean {
    let changed = false;
    if (
      filters.language !== "" &&
      !catalog.languages.some((item) => item.code === filters.language)
    ) {
      filters.language = "";
      changed = true;
    }
    if (filters.niche !== "" && !catalog.niches.includes(filters.niche)) {
      filters.niche = "";
      changed = true;
    }
    return changed;
  }

  function fillCatalog(catalog: ProfileCatalog): void {
    fillSelect(elements.typeFilter, TYPE_OPTIONS, filters.profileType);
    fillSelect(elements.methodFilter, METHOD_OPTIONS, filters.method);
    fillSelect(
      elements.languageFilter,
      [
        ["", "Все языки"],
        ...catalog.languages.map<[string, string]>((item) => [item.code, item.label]),
      ],
      filters.language,
    );
    fillSelect(
      elements.nicheFilter,
      [["", "Все тематики"], ...catalog.niches.map<[string, string]>((niche) => [niche, niche])],
      filters.niche,
    );
  }

  function setFiltersBusy(busy: boolean): void {
    elements.search.disabled = busy;
    elements.typeFilter.disabled = busy;
    elements.methodFilter.disabled = busy;
    elements.languageFilter.disabled = busy;
    elements.nicheFilter.disabled = busy;
  }

  function visibleProfiles(): ProfileSummary[] {
    const needle = elements.search.value.trim().toLowerCase();
    if (needle === "") {
      return profiles;
    }
    return profiles.filter((profile) => matchesSearch(profile, needle));
  }

  function renderRows(): void {
    rows.clear();
    const groups: Record<"shorts" | "posts", HTMLLIElement[]> = { shorts: [], posts: [] };
    const visible = visibleProfiles();
    for (const profile of visible) {
      const controller = buildRow(profile);
      rows.set(profile.id, controller);
      const cached = details.get(profile.id);
      if (cached) {
        controller.applyDetail(cached);
      }
      groups[profile.profileType].push(controller.node);
    }
    elements.shorts.replaceChildren(...groups.shorts);
    elements.posts.replaceChildren(...groups.posts);
    toggle(elements.shortsGroup, groups.shorts.length > 0);
    toggle(elements.postsGroup, groups.posts.length > 0);
    const empty = visible.length === 0;
    toggle(elements.list, !empty);
    toggle(elements.empty, empty);
    setText(elements.count, `${formatCount(visible.length)} из ${formatCount(total)}`);
    if (empty) {
      setText(elements.empty, emptyText());
    }
  }

  function emptyText(): string {
    if (profiles.length > 0) {
      return "Ничего не найдено.";
    }
    return total === 0 ? "Профилей пока нет." : "Профилей по фильтру нет.";
  }

  function buildRow(profile: ProfileSummary): RowController {
    const node = el("li", "profile-row");
    node.dataset.profileId = profile.id;
    const main = el("div", "profile-row-main");
    const head = el("div", "profile-card-head");
    const kicker = el("p", "profile-card-kicker", profileHeading(profile));
    const title = el("h3", "profile-title", profile.title || "Без названия");
    const type = el("p", "profile-card-type", profileTypeLabel(profile.profileType));
    head.append(kicker, title, type);

    const fields = el("dl", "profile-fields");
    appendField(fields, "Способ", methodLabel(profile.method));
    appendField(fields, "Язык", profile.languageLabel || languageName(profile.language));
    appendField(fields, "Тематика", profile.theme || profile.niche || "—");
    appendField(fields, "Аудио", profile.audio ? "да" : "нет");

    const sections = el("div", "profile-card-sections");
    const prompts = sectionValue(sections, "Промпты", promptsText(profile));
    const checks = sectionValue(sections, "Проверки", "—");
    const pipeline = sectionValue(sections, "Пайплайн", pipelineText(profile.pipeline));

    const foot = el("div", "profile-row-foot");
    const counts = el("span", "profile-counts", stockText(profile));
    counts.title = profile.outputs.includes("photo") ? "Фото" : "Видео";
    const actions = el("div", "profile-actions");
    const refill = el("button", "button ghost icon-button profile-refill");
    const open = el("button", "button ghost icon-button profile-open");
    refill.type = "button";
    open.type = "button";
    open.append(icon("gear"));
    const status = el("p", "status profile-row-status");
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    toggle(status, false);
    actions.append(refill, open);
    foot.append(counts, actions);
    main.append(head, fields, sections, foot, status);
    node.append(main);

    function update(): void {
      refill.replaceChildren(icon(profile.mode === "auto" ? "pause" : "play"));
      refill.setAttribute("aria-label", modeAction(profile));
      refill.setAttribute("aria-pressed", String(profile.mode === "auto"));
      open.setAttribute("aria-label", `Открыть профиль ${profile.id}`);
      setText(counts, stockText(profile));
      counts.title = profile.outputs.includes("photo") ? "Фото" : "Видео";
    }

    const controller: RowController = {
      node,
      profile,
      update,
      applyDetail: (detail) => {
        setText(prompts, detailPromptsText(detail, profile));
        setText(checks, detailChecksText(detail));
        setText(pipeline, detailPipelineText(detail, profile));
      },
      setBusy: (busy) => {
        refill.disabled = busy;
      },
      setStatus: (text, isError) => {
        setStatusText(status, text, isError);
      },
    };
    refill.addEventListener("click", () => {
      void toggleMode(profile, controller);
    });
    open.addEventListener("click", () => options.onOpen(profile.id, open));
    update();
    return controller;
  }

  async function toggleMode(profile: ProfileSummary, row: RowController): Promise<void> {
    if (pending.has(profile.id)) {
      return;
    }
    pending.add(profile.id);
    row.setBusy(true);
    row.setStatus("Сохраняем…", false);
    try {
      const mode = await putProfileMode(profile.id, profile.mode === "auto" ? "manual" : "auto");
      profile.mode = mode;
      row.update();
      options.onModeChange?.(profile.id, mode, profile.tripReason);
      rows.get(profile.id)?.setStatus("Сохранено.", false);
    } catch (error) {
      row.setStatus(errorMessage(error), true);
    } finally {
      pending.delete(profile.id);
      row.setBusy(false);
    }
  }

  function resolve(id: string): ProfileSummary | null {
    return (
      profiles.find((item) => item.id === id || item.canonicalId === id || item.legacyId === id) ??
      null
    );
  }

  function syncMode(id: string, mode: StepMode, tripReason: string): void {
    const profile = resolve(id);
    if (profile) {
      profile.mode = mode;
      profile.tripReason = tripReason;
      rows.get(profile.id)?.update();
    }
  }

  elements.refresh.addEventListener("click", () => {
    void load(true);
  });
  elements.search.addEventListener("input", renderRows);
  elements.typeFilter.addEventListener("change", () => {
    filters.profileType = elements.typeFilter.value;
    void load(true);
  });
  elements.methodFilter.addEventListener("change", () => {
    filters.method = elements.methodFilter.value;
    void load(true);
  });
  elements.languageFilter.addEventListener("change", () => {
    filters.language = elements.languageFilter.value;
    void load(true);
  });
  elements.nicheFilter.addEventListener("change", () => {
    filters.niche = elements.nicheFilter.value;
    void load(true);
  });

  return {
    load,
    profiles: () => profiles,
    resolve,
    syncMode,
  };
}

function appendField(target: HTMLElement, label: string, value: string): void {
  const row = el("div", "profile-field");
  row.append(el("dt", "", label), el("dd", "", value));
  target.append(row);
}

function sectionValue(parent: HTMLElement, label: string, value: string): HTMLElement {
  const section = el("section", "profile-card-section");
  const heading = el("h4", "", label);
  const body = el("p", "profile-card-section-value", value);
  section.append(heading, body);
  parent.append(section);
  return body;
}

function promptsText(profile: ProfileSummary): string {
  return profile.cards === null ? "—" : `Карточек: ${formatCount(profile.cards)}`;
}

function detailPromptsText(detail: ProfileDetail, profile: ProfileSummary): string {
  const links = stagePrompts(detail.stages);
  return links.length > 0 ? links.join(", ") : promptsText(profile);
}

function detailChecksText(detail: ProfileDetail): string {
  const names = stageChecks(detail.stages)
    .map((check) => check.name || check.id)
    .filter((name) => name !== "");
  return names.length > 0 ? names.join(", ") : "—";
}

function detailPipelineText(detail: ProfileDetail, profile: ProfileSummary): string {
  const names = detail.stages.map((stage) => stage.name || stage.id).filter((name) => name !== "");
  return names.length > 0 ? names.join(" → ") : pipelineText(profile.pipeline);
}

function pipelineText(blocks: string[]): string {
  return blocks.length === 0 ? "—" : blocks.join(" → ");
}

function stockText(profile: ProfileSummary): string {
  return `${formatCount(profile.stock)} / ${formatCount(profile.target)}`;
}

function modeAction(profile: ProfileSummary): string {
  const action = profile.mode === "auto" ? "Поставить на паузу" : "Включить авто";
  return `${action} ${profile.id}`;
}

function matchesSearch(profile: ProfileSummary, needle: string): boolean {
  const haystack = [
    profile.title,
    profile.id,
    profile.legacyId,
    profile.canonicalId,
    profileHeading(profile),
  ]
    .join(" ")
    .toLowerCase();
  return haystack.includes(needle);
}

function setStatusText(node: HTMLElement, text: string, isError: boolean): void {
  setText(node, text);
  node.classList.toggle("is-error", isError);
  toggle(node, text !== "");
}

async function putProfileMode(id: string, mode: StepMode): Promise<StepMode> {
  const data = await requestJson(profileModeUrl(id), {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode }),
  });
  const record = asObject(data);
  const steps = Array.isArray(record.steps) ? record.steps.filter(isObject) : [];
  return steps.length > 0 && steps.every((step) => step.mode === "auto") ? "auto" : "manual";
}

function fillSelect(
  select: HTMLSelectElement,
  options: Array<[string, string]>,
  selected: string,
): void {
  const nodes = options.map(([value, label]) => {
    const option = el("option", "", label);
    option.value = value;
    return option;
  });
  select.replaceChildren(...nodes);
  select.value = selected;
}

function asObject(value: unknown): Record<string, unknown> {
  return isObject(value) ? value : {};
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
