/** Flat profile catalog: search, chip filters and one-render buttons. */

import type { ProfileSummary } from "./api";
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

export interface CatalogOptions {
  onOpen: (profile: ProfileSummary, trigger: HTMLButtonElement, keyboard: boolean) => void;
}

export interface CatalogView {
  render: (profiles: ProfileSummary[]) => void;
}

type FilterKey = "type" | "method" | "lang" | "theme";

type FilterState = Record<FilterKey, string>;

const FILTER_OPTIONS: Array<[FilterKey, Array<[string, string]>]> = [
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
  [
    "lang",
    [
      ["", "Все"],
      ["ru", "RU"],
      ["en", "EN"],
    ],
  ],
  [
    "theme",
    [
      ["", "Все"],
      ["psychology", "Психология"],
      ["dating", "Dating"],
    ],
  ],
];

/** Build the catalog view around the existing mockup shell. */
export function createCatalog(elements: CatalogElements, options: CatalogOptions): CatalogView {
  const filters: FilterState = { type: "", method: "", lang: "", theme: "" };
  const cards: HTMLButtonElement[] = [];
  let search = "";

  buildFilterChips();
  elements.search.addEventListener("input", () => {
    search = elements.search.value.trim().toLowerCase();
    applyFilters();
  });
  elements.filtersToggle.addEventListener("click", () => {
    elements.filtersPanel.hidden = !elements.filtersPanel.hidden;
  });

  function buildFilterChips(): void {
    for (const [group, optionsList] of FILTER_OPTIONS) {
      const row = elements.filtersPanel.querySelector<HTMLElement>(
        `.filter-row[data-group="${group}"]`,
      );
      const chips = row?.querySelector<HTMLElement>(".chips");
      if (!row || !chips) {
        continue;
      }
      chips.replaceChildren();
      for (const [value, label] of optionsList) {
        const button = el("button", value === "" ? "chip active" : "chip", label);
        button.type = "button";
        button.dataset.value = value;
        button.addEventListener("click", () => {
          for (const chip of row.querySelectorAll<HTMLButtonElement>(".chip")) {
            chip.classList.remove("active");
          }
          button.classList.add("active");
          filters[group] = button.dataset.value ?? "";
          applyFilters();
        });
        chips.append(button);
      }
      row.dataset.group = group;
    }
  }

  function render(profiles: ProfileSummary[]): void {
    cards.length = 0;
    const nodes = profiles.map((profile) => buildCard(profile));
    elements.list.replaceChildren(...nodes);
    applyFilters();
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
    );
    titleBlock.append(titleRow);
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
    appendSpec(factGrid, "Промпты", profile.promptSummary, "fact");
    appendSpec(factGrid, "Проверки", profile.checkSummary, "fact");
    appendSpec(factGrid, "Пайплайн", profile.pipelineSummary, "fact");

    main.append(head, specGrid, factGrid);
    card.append(main, el("span", "chev", "›"));
    card.addEventListener("click", (event) => {
      options.onOpen(profile, card, event.detail === 0);
    });
    cards.push(card);
    return card;
  }

  function applyFilters(): void {
    let visible = 0;
    for (const card of cards) {
      const okType = filters.type === "" || card.dataset.type === filters.type;
      const okMethod = filters.method === "" || card.dataset.method === filters.method;
      const okLang = filters.lang === "" || card.dataset.lang === filters.lang;
      const okTheme = filters.theme === "" || card.dataset.theme === filters.theme;
      const okSearch = search === "" || (card.dataset.search ?? "").includes(search);
      const show = okType && okMethod && okLang && okTheme && okSearch;
      card.classList.toggle("hidden", !show);
      if (show) {
        visible += 1;
      }
    }
    elements.count.textContent = `${visible} ${pluralProfiles(visible)}`;
    const activeCount = Object.values(filters).filter((value) => value !== "").length;
    elements.filtersCount.textContent = `· ${activeCount}`;
  }

  return { render };
}

function appendSpec(parent: HTMLElement, label: string, value: string, className = "spec"): void {
  const block = el("div", className);
  block.append(el("span", "spec-label", label), el("span", "spec-val", value));
  parent.append(block);
}
