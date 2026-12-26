/** Flat profile catalog: search, chip filters and one-render buttons. */

import type { ProfileLanguageOption, ProfileSummary } from "./api";
import { el } from "./dom";
import {
  languageName,
  methodLabel,
  pluralProfiles,
  profileTypeLabel,
  themeLabel,
} from "./lib/format";

export interface CatalogElements {
  list: HTMLElement;
  search: HTMLInputElement;
  filtersToggle: HTMLButtonElement;
  filtersCount: HTMLElement;
  count: HTMLElement;
  filtersPanel: HTMLElement;
}

export interface CatalogFilters {
  type: string;
  method: string;
  lang: string;
  theme: string;
}

export interface CatalogOptions {
  onOpen: (profile: ProfileSummary, trigger: HTMLButtonElement, keyboard: boolean) => void;
  onFiltersChange?: (filters: CatalogFilters) => void;
}

export interface CatalogView {
  render: (profiles: ProfileSummary[]) => void;
  setOptions: (languages: ProfileLanguageOption[], niches: string[]) => void;
  setVisibleIds: (ids: ReadonlySet<string> | null) => void;
  getFilters: () => CatalogFilters;
}

type FilterKey = keyof CatalogFilters;

const REFERENCE_LANGUAGES = ["ru", "en"] as const;
const REFERENCE_THEMES = ["psychology", "dating"] as const;

/** Build the catalog view around the existing mockup shell. */
export function createCatalog(elements: CatalogElements, options: CatalogOptions): CatalogView {
  const filters: CatalogFilters = { type: "", method: "", lang: "", theme: "" };
  const cards = new Map<string, HTMLButtonElement>();
  let search = "";
  let visibleIds: ReadonlySet<string> | null = null;
  let filterOptions = new Map<FilterKey, Array<[string, string]>>([
    [
      "type",
      [
        ["", "Все"],
        ["shorts", "Шортсы"],
        ["posts", "Посты"],
      ],
    ],
    [
      "method",
      [
        ["", "Все"],
        ["generation", "Генерация"],
        ["programmatic", "Программная"],
        ["uniqueization", "Уникализация"],
      ],
    ],
    ["lang", languageChipOptions([])],
    ["theme", themeChipOptions([])],
  ]);

  buildFilterChips();
  elements.search.addEventListener("input", () => {
    search = elements.search.value.trim().toLowerCase();
    applyFilters();
  });
  elements.filtersToggle.addEventListener("click", () => {
    elements.filtersPanel.hidden = !elements.filtersPanel.hidden;
  });

  function buildFilterChips(): void {
    for (const [group, optionsList] of filterOptions) {
      const row = elements.filtersPanel.querySelector<HTMLElement>(
        `.filter-row[data-group="${group}"]`,
      );
      const chips = row?.querySelector<HTMLElement>(".chips");
      if (!row || !chips) {
        continue;
      }
      chips.replaceChildren();
      for (const [value, label] of optionsList) {
        const button = el("button", value === filters[group] ? "chip active" : "chip", label);
        button.type = "button";
        button.dataset.value = value;
        button.addEventListener("click", () => {
          for (const chip of row.querySelectorAll<HTMLButtonElement>(".chip")) {
            chip.classList.remove("active");
          }
          button.classList.add("active");
          const next = button.dataset.value ?? "";
          if (filters[group] === next) {
            return;
          }
          filters[group] = next;
          applyFilters();
          options.onFiltersChange?.({ ...filters });
        });
        chips.append(button);
      }
      row.dataset.group = group;
    }
  }

  function setOptions(languages: ProfileLanguageOption[], niches: string[]): void {
    filterOptions = new Map<FilterKey, Array<[string, string]>>([
      ["type", filterOptions.get("type") ?? []],
      ["method", filterOptions.get("method") ?? []],
      ["lang", languageChipOptions(languages)],
      ["theme", themeChipOptions(niches)],
    ]);
    buildFilterChips();
  }

  function render(profiles: ProfileSummary[]): void {
    cards.clear();
    if (profiles.length === 0) {
      elements.list.replaceChildren(el("div", "empty", "Профилей нет"));
      applyFilters();
      return;
    }
    const nodes = profiles.map((profile) => buildCard(profile));
    elements.list.replaceChildren(...nodes);
    applyFilters();
  }

  function setVisibleIds(ids: ReadonlySet<string> | null): void {
    visibleIds = ids;
    applyFilters();
  }

  function getFilters(): CatalogFilters {
    return { ...filters };
  }

  function buildCard(profile: ProfileSummary): HTMLButtonElement {
    const card = el("button", "card");
    card.type = "button";
    card.dataset.key = profile.id;
    card.dataset.type = profile.profileType;
    card.dataset.method = profile.method;
    card.dataset.lang = profile.language;
    card.dataset.theme = profile.theme || profile.niche;
    const number = profile.number === null ? "" : String(profile.number);
    card.dataset.search = `${profile.id} ${profile.title} профиль ${number}`.toLowerCase();

    const main = el("div", "card-main");
    const head = el("div", "card-head");
    const titleBlock = el("div");
    titleBlock.append(el("div", "profile-num", number === "" ? "Профиль" : `Профиль ${number}`));
    const titleRow = el("div", "title-row");
    titleRow.append(
      el("span", "card-title", profile.title),
      el("span", "type-tag", profileTypeLabel(profile.profileType)),
      el("span", profile.mode === "manual" ? "mode-tag manual" : "mode-tag auto", profile.mode),
    );
    titleBlock.append(titleRow);
    if (profile.tripReason !== null) {
      titleBlock.append(el("div", "trip-line", `предохранитель: ${profile.tripReason}`));
    }
    const stockBlock = el("div", "card-stock");
    stockBlock.append(
      el("span", "spec-label", "Готово"),
      el("span", "stock", profile.stockSummary),
    );
    head.append(titleBlock, stockBlock);

    const specGrid = el("div", "spec-grid");
    appendSpec(specGrid, "Способ", methodLabel(profile.method));
    appendSpec(specGrid, "Язык", languageName(profile.language));
    appendSpec(specGrid, "Тематика", themeLabel(profile.theme || profile.niche));
    appendSpec(specGrid, "Аудио", profile.audioLabel);

    const factGrid = el("div", "fact-grid");
    appendSpec(factGrid, "Поставщик", supplierLabel(profile), "fact");
    appendSpec(factGrid, "Промпты", profile.promptSummary, "fact");
    appendSpec(factGrid, "Проверки", profile.checkSummary, "fact");
    appendSpec(factGrid, "Пайплайн", profile.pipelineSummary, "fact");

    main.append(head, specGrid, factGrid);
    card.append(main, el("span", "chev", "›"));
    card.addEventListener("click", (event) => {
      options.onOpen(profile, card, event.detail === 0);
    });
    cards.set(profile.id, card);
    return card;
  }

  function applyFilters(): void {
    let visible = 0;
    for (const [id, card] of cards) {
      const okBackend = visibleIds === null || visibleIds.has(id);
      const okSearch = search === "" || (card.dataset.search ?? "").includes(search);
      const show = okBackend && okSearch;
      card.classList.toggle("hidden", !show);
      if (show) {
        visible += 1;
      }
    }
    elements.count.textContent = `${visible} ${pluralProfiles(visible)}`;
    const activeCount = Object.values(filters).filter((value) => value !== "").length;
    elements.filtersCount.textContent = `· ${activeCount}`;
  }

  return { render, setOptions, setVisibleIds, getFilters };
}

function languageChipOptions(languages: ProfileLanguageOption[]): Array<[string, string]> {
  const codes: string[] = [...REFERENCE_LANGUAGES];
  for (const item of languages) {
    const code = item.code.trim();
    if (code !== "" && !codes.includes(code)) {
      codes.push(code);
    }
  }
  return [["", "Все"], ...codes.map((code): [string, string] => [code, languageName(code)])];
}

function themeChipOptions(niches: string[]): Array<[string, string]> {
  const themes: string[] = [...REFERENCE_THEMES];
  for (const niche of niches) {
    const code = niche.trim();
    if (code !== "" && !themes.includes(code)) {
      themes.push(code);
    }
  }
  return [["", "Все"], ...themes.map((code): [string, string] => [code, themeLabel(code)])];
}

function appendSpec(parent: HTMLElement, label: string, value: string, className = "spec"): void {
  const block = el("div", className);
  block.append(el("span", "spec-label", label), el("span", "spec-val", value));
  parent.append(block);
}

/** Supplier line of one profile card: ids and variants as the API reports them. */
function supplierLabel(profile: ProfileSummary): string {
  const suppliers = profile.suppliers.length > 0 ? profile.suppliers : [];
  const single = profile.supplier;
  if (suppliers.length === 0 && single === null) {
    return "";
  }
  const items = suppliers.length > 0 ? suppliers : single === null ? [] : [single];
  return items
    .map((item) => (item.variant === null ? item.id : `${item.id} · ${item.variant}`))
    .join(", ");
}
