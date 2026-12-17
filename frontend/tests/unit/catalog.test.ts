import { afterEach, beforeEach, describe, expect, it } from "vitest";

import type { ProfileSummary } from "../../src/api";
import { type CatalogElements, createCatalog } from "../../src/catalog";
import { node, resetPage } from "./helpers";

function profile(overrides: Partial<ProfileSummary> = {}): ProfileSummary {
  return {
    id: "profile_1",
    canonicalId: "profile_1",
    legacyId: "psychology/profile_1",
    category: "psychology",
    name: "profile_1",
    language: "ru",
    languageLabel: "Русский",
    niche: "psychology",
    theme: "psychology",
    title: "Красные флаги",
    summary: "Описание",
    profileType: "shorts",
    method: "programmatic",
    audio: true,
    stock: 0,
    target: 10,
    number: 1,
    deliverable: true,
    audioLabel: "да · audio_approved",
    stockSummary: "0 / 10",
    promptSummary: "видео 10 · текст 3 · QA 2",
    checkSummary: "Clef · Jade",
    pipelineSummary: "Генерация → Текст → Сборка",
    facts: [],
    flow: [],
    formatOptions: null,
    defaultRole: "video",
    yt: null,
    ...overrides,
  };
}

function setup(): { elements: CatalogElements; opened: Array<[ProfileSummary, boolean]> } {
  const opened: Array<[ProfileSummary, boolean]> = [];
  const catalog = createCatalog(
    {
      list: node("profile-list"),
      search: node<HTMLInputElement>("profile-search"),
      filtersToggle: node<HTMLButtonElement>("filters-toggle"),
      filtersCount: node("filters-count"),
      count: node("profile-count"),
      filtersPanel: node("filters-panel"),
    },
    { onOpen: (item, _trigger, keyboard) => opened.push([item, keyboard]) },
  );
  catalog.render([
    profile(),
    profile({
      id: "profile_2",
      canonicalId: "profile_2",
      legacyId: "dating/profile_2",
      title: "Давай знакомиться",
      profileType: "posts",
      method: "generation",
      language: "en",
      theme: "dating",
      niche: "dating",
      audio: false,
      audioLabel: "нет",
      number: 2,
      stockSummary: "5 / 10",
    }),
    profile({
      id: "profile_3",
      canonicalId: "profile_3",
      legacyId: "psychology/profile_3",
      title: "Без номера",
      profileType: "shorts",
      method: "uniqueization",
      theme: "custom",
      niche: "custom",
      language: "ru",
      number: 4,
      audio: false,
      audioLabel: "из исходника",
    }),
    profile({
      id: "profile_4",
      canonicalId: "profile_4",
      legacyId: "psychology/profile_4",
      title: "Цитаты",
      profileType: "posts",
      method: "programmatic",
      language: "ru",
      theme: "psychology",
      niche: "psychology",
      number: null,
      stockSummary: "4 / 20",
    }),
  ]);
  return {
    elements: {
      list: node("profile-list"),
      search: node<HTMLInputElement>("profile-search"),
      filtersToggle: node<HTMLButtonElement>("filters-toggle"),
      filtersCount: node("filters-count"),
      count: node("profile-count"),
      filtersPanel: node("filters-panel"),
    },
    opened,
  };
}

beforeEach(() => {
  resetPage();
});

afterEach(() => {
  resetPage();
});

describe("profile catalog", () => {
  it("renders the flat mockup cards in one pass", () => {
    setup();

    const cards = Array.from(document.querySelectorAll<HTMLButtonElement>("#profile-list .card"));
    expect(cards).toHaveLength(4);
    expect(cards[0]?.tagName).toBe("BUTTON");
    expect(cards[0]?.type).toBe("button");
    expect(cards[0]?.dataset).toMatchObject({
      key: "profile_1",
      type: "shorts",
      method: "programmatic",
      lang: "ru",
      theme: "psychology",
      search: "profile_1 красные флаги профиль 1",
    });
    expect(cards[0]?.querySelector(".profile-num")?.textContent).toBe("Профиль 1");
    expect(cards[0]?.querySelector(".card-title")?.textContent).toBe("Красные флаги");
    expect(cards[0]?.querySelector(".type-tag")?.textContent).toBe("Шортсы");
    expect(cards[0]?.querySelector(".stock")?.textContent).toBe("0 / 10");
    expect(
      Array.from(cards[0]?.querySelectorAll(".spec-grid .spec-label") ?? []).map(
        (n) => n.textContent,
      ),
    ).toEqual(["Способ", "Язык", "Тематика", "Аудио"]);
    expect(
      Array.from(cards[0]?.querySelectorAll(".spec-grid .spec-val") ?? []).map(
        (n) => n.textContent,
      ),
    ).toEqual(["Программная", "RU", "Психология", "да · audio_approved"]);
    expect(
      Array.from(cards[0]?.querySelectorAll(".fact-grid .spec-label") ?? []).map(
        (n) => n.textContent,
      ),
    ).toEqual(["Промпты", "Проверки", "Пайплайн"]);
    expect(
      Array.from(cards[0]?.querySelectorAll(".fact-grid .spec-val") ?? []).map(
        (n) => n.textContent,
      ),
    ).toEqual(["видео 10 · текст 3 · QA 2", "Clef · Jade", "Генерация → Текст → Сборка"]);
    expect(cards[0]?.querySelector(".chev")?.textContent).toBe("›");
    expect(cards[1]?.querySelector(".type-tag")?.textContent).toBe("Посты");
    expect(cards[1]?.querySelector(".spec-grid .spec-val")?.textContent).toBe("Генерация");
    expect(cards[1]?.querySelector(".spec-grid")?.textContent).toContain("Dating");
    expect(cards[2]?.querySelector(".spec-grid")?.textContent).toContain("Уникализация");
    expect(cards[2]?.querySelector(".spec-grid")?.textContent).toContain("custom");
    expect(cards[3]?.querySelector(".profile-num")?.textContent).toBe("Профиль");
    expect(node("profile-count").textContent).toBe("4 профиля");
  });

  it("builds the fixed filter chips and toggles the panel", () => {
    const { elements } = setup();

    expect(
      Array.from(
        elements.filtersPanel.querySelectorAll('.filter-row[data-group="type"] .chip'),
      ).map((chip) => [chip.textContent, (chip as HTMLElement).dataset.value, chip.className]),
    ).toEqual([
      ["Все", "", "chip active"],
      ["Шортсы", "shorts", "chip"],
      ["Посты", "posts", "chip"],
    ]);
    expect(
      elements.filtersPanel.querySelectorAll('.filter-row[data-group="method"] .chip'),
    ).toHaveLength(4);
    expect(
      elements.filtersPanel.querySelectorAll('.filter-row[data-group="lang"] .chip'),
    ).toHaveLength(3);
    expect(
      elements.filtersPanel.querySelectorAll('.filter-row[data-group="theme"] .chip'),
    ).toHaveLength(3);
    expect(elements.filtersPanel.hidden).toBe(true);

    elements.filtersToggle.click();
    expect(elements.filtersPanel.hidden).toBe(false);
    elements.filtersToggle.click();
    expect(elements.filtersPanel.hidden).toBe(true);
  });

  it("filters by type, method, language, theme and search", () => {
    const { elements } = setup();
    const visible = () =>
      Array.from(document.querySelectorAll<HTMLButtonElement>("#profile-list .card"))
        .filter((card) => !card.classList.contains("hidden"))
        .map((card) => card.dataset.key);

    const chip = (group: string, value: string) =>
      elements.filtersPanel.querySelector<HTMLButtonElement>(
        `.filter-row[data-group="${group}"] .chip[data-value="${value}"]`,
      );

    chip("type", "posts")?.click();
    expect(visible()).toEqual(["profile_2", "profile_4"]);
    expect(node("profile-count").textContent).toBe("2 профиля");
    expect(node("filters-count").textContent).toBe("· 1");

    chip("method", "programmatic")?.click();
    expect(visible()).toEqual(["profile_4"]);
    expect(node("profile-count").textContent).toBe("1 профиль");
    expect(node("filters-count").textContent).toBe("· 2");

    chip("type", "posts")?.click();
    chip("method", "generation")?.click();
    chip("lang", "en")?.click();
    chip("theme", "dating")?.click();
    expect(visible()).toEqual(["profile_2"]);
    expect(node("filters-count").textContent).toBe("· 4");

    chip("type", "")?.click();
    chip("method", "")?.click();
    chip("lang", "")?.click();
    chip("theme", "")?.click();
    expect(node("filters-count").textContent).toBe("· 0");
    expect(visible()).toHaveLength(4);

    elements.search.value = "  ЦИТАТЫ ";
    elements.search.dispatchEvent(new Event("input", { bubbles: true }));
    expect(visible()).toEqual(["profile_4"]);
    expect(node("profile-count").textContent).toBe("1 профиль");

    elements.search.value = "профиль 2";
    elements.search.dispatchEvent(new Event("input", { bubbles: true }));
    expect(visible()).toEqual(["profile_2"]);

    elements.search.value = "nothing";
    elements.search.dispatchEvent(new Event("input", { bubbles: true }));
    expect(visible()).toEqual([]);
    expect(node("profile-count").textContent).toBe("0 профилей");
  });

  it("opens a profile from any card body click and marks keyboard clicks", () => {
    const { elements, opened } = setup();
    const card = document.querySelector<HTMLButtonElement>("#profile-list .card");

    card
      ?.querySelector<HTMLElement>(".spec-grid")
      ?.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 1 }));
    expect(opened).toHaveLength(1);
    expect(opened[0]?.[0]?.id).toBe("profile_1");
    expect(opened[0]?.[1]).toBe(false);

    card?.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 0 }));
    expect(opened).toHaveLength(2);
    expect(opened[1]?.[1]).toBe(true);

    elements.search.dispatchEvent(new Event("input", { bubbles: true }));
    expect(elements.list.children).toHaveLength(4);
  });
});
