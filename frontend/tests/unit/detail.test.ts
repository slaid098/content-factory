import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ProfileDetail, ProfilePromptsPayload } from "../../src/api";
import { createDetail, type DetailElements } from "../../src/detail";
import { flush, node, resetPage } from "./helpers";

function detail(overrides: Partial<ProfileDetail> = {}): ProfileDetail {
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
    summary: "Описание профиля",
    profileType: "shorts",
    method: "programmatic",
    audio: true,
    stock: 0,
    target: 10,
    number: 1,
    deliverable: true,
    audioLabel: "да",
    stockSummary: "0 / 10",
    promptSummary: "видео 10",
    checkSummary: "Clef · Jade",
    pipelineSummary: "Генерация → Сборка",
    facts: [
      { label: "Тип", value: "Шортсы · видео" },
      { label: "Способ", value: "Программная · script" },
    ],
    flow: ["Генерация", "Сборка"],
    formatOptions: null,
    defaultRole: "text",
    yt: null,
    stages: [],
    ...overrides,
  };
}

function prompts(overrides: Partial<ProfilePromptsPayload> = {}): ProfilePromptsPayload {
  return {
    roleOrder: ["text", "video", "qa"],
    roles: {
      text: {
        role: "text",
        count: 2,
        rotation: "round_robin",
        next: "text_1",
        message: null,
        label: "Текст (2)",
        note: "ротация по кругу · следующая 02",
        readonly: true,
        zero: false,
        cards: [
          { id: "text_1", title: "Первый", description: "Описание 1", body: "Текст 1" },
          { id: "text_2", title: "Второй", description: "Описание 2", body: "Текст 2" },
        ],
        emptyCard: null,
      },
      video: {
        role: "video",
        count: 0,
        rotation: "none",
        next: null,
        message: "нет видео",
        label: "Видео (0)",
        note: "источник берётся из sources",
        readonly: true,
        zero: true,
        cards: [],
        emptyCard: {
          id: "empty",
          title: "Видео-промпты не используются",
          description: "Видео приходит из очереди исходников",
          body: "Видео не задаётся.",
        },
      },
      qa: {
        role: "qa",
        count: 1,
        rotation: "fixed",
        next: "jade",
        message: null,
        label: "",
        note: "рубрика Jade",
        readonly: true,
        zero: false,
        cards: [{ id: "jade", title: "Рубрика Jade", description: "7 критериев", body: "Оцени" }],
        emptyCard: null,
      },
    },
    ...overrides,
  };
}

function setup() {
  const toast = { show: vi.fn() };
  const back = node<HTMLButtonElement>("back");
  const cf = node("cf");
  cf.scrollIntoView = vi.fn();
  const onBack = vi.fn();
  const elements: DetailElements = {
    cf,
    catalog: node("catalog"),
    detail: node("detail"),
    back,
    dNum: node("d-num"),
    dTitle: node("d-title"),
    dType: node("d-type"),
    dStock: node("d-stock"),
    tabButtons: Array.from(document.querySelectorAll<HTMLButtonElement>("#d-tabs button")),
    panes: {
      overview: node("pane-overview"),
      prompts: node("pane-prompts"),
      pipeline: node("pane-pipeline"),
    },
  };
  const view = createDetail(elements, { onBack, toast });
  return { elements, view, toast, onBack };
}

beforeEach(() => {
  resetPage();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("profile detail", () => {
  it("opens after data with header, overview, flow, facts and no Youtube binding", () => {
    const { elements, view } = setup();
    const backFocus = vi.spyOn(elements.back, "focus");

    expect(view.isOpen()).toBe(false);
    view.open(detail(), prompts(), { focusBack: false });

    expect(view.isOpen()).toBe(true);
    expect(elements.catalog.classList.contains("hidden")).toBe(true);
    expect(elements.detail.classList.contains("hidden")).toBe(false);
    expect(elements.dNum.textContent).toBe("Профиль 1");
    expect(elements.dTitle.textContent).toBe("Красные флаги");
    expect(elements.dType.textContent).toBe("Шортсы");
    expect(elements.dStock.textContent).toBe("0 / 10");
    expect(elements.cf.scrollIntoView).toHaveBeenCalledWith({ behavior: "smooth", block: "start" });
    expect(backFocus).not.toHaveBeenCalled();
    expect(elements.panes.overview?.querySelector(".desc")?.textContent).toBe("Описание профиля");
    expect(
      Array.from(elements.panes.overview?.querySelectorAll(".flow .step") ?? []).map(
        (n) => n.textContent,
      ),
    ).toEqual(["Генерация", "Сборка"]);
    expect(
      Array.from(elements.panes.overview?.querySelectorAll(".flow .arrow") ?? []).map(
        (n) => n.textContent,
      ),
    ).toEqual(["→"]);
    expect(
      Array.from(elements.panes.overview?.querySelectorAll(".kv dt") ?? []).map(
        (n) => n.textContent,
      ),
    ).toEqual(["Тип", "Способ"]);
    expect(
      Array.from(elements.panes.overview?.querySelectorAll(".kv dd") ?? []).map(
        (n) => n.textContent,
      ),
    ).toEqual(["Шортсы · видео", "Программная · script"]);
    expect(elements.panes.overview?.textContent).toContain("Привязок нет");
    expect(elements.panes.overview?.querySelector(".yt-row")).toBeNull();
    expect(elements.tabButtons[0]?.classList.contains("active")).toBe(true);
    expect(elements.panes.overview?.classList.contains("hidden")).toBe(false);
    expect(elements.panes.prompts?.classList.contains("hidden")).toBe(true);

    view.open(detail({ number: null }), prompts(), { focusBack: true });
    expect(elements.dNum.textContent).toBe("Профиль");
    expect(backFocus).toHaveBeenCalledWith({ preventScroll: true });

    view.close();
    expect(view.isOpen()).toBe(false);
    expect(elements.catalog.classList.contains("hidden")).toBe(false);
    expect(elements.detail.classList.contains("hidden")).toBe(true);
  });

  it("renders post format options and a real Youtube binding with copy and toast", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    const { view, toast, elements } = setup();
    const profile = detail({
      profileType: "posts",
      formatOptions: {
        active: "Обложка + подпись",
        plan: ["Только картинка", "Текст отдельно"],
        note: "Задел на будущее",
      },
      yt: {
        channel: "Психология заметки",
        binding: "Цитаты · RU",
        url: "https://example.test/?profile=profile_4",
      },
    });

    view.open(profile, prompts());
    const panel = elements.panes.overview?.querySelector<HTMLElement>(
      ".panel[style='margin-top:10px']",
    );
    expect(elements.panes.overview?.textContent).toContain("Формат поста");
    expect(
      Array.from(elements.panes.overview?.querySelectorAll(".chips .chip") ?? []).map(
        (n) => n.textContent,
      ),
    ).toEqual(["Обложка + подпись", "Только картинкаплан", "Текст отдельноплан"]);
    expect(panel).not.toBeNull();
    expect(
      elements.panes.overview?.querySelector(".sub[style='margin-top:8px']")?.textContent,
    ).toBe("Задел на будущее");

    const yt = elements.panes.overview?.querySelector<HTMLAnchorElement>("a.yt-binding");
    expect(yt?.dataset.yt).toBe("Цитаты · RU");
    expect(yt?.textContent).toBe("Цитаты · RU ↗");
    expect(yt?.href).toBe("http://localhost/#");
    expect(elements.panes.overview?.textContent).toContain("канал Психология заметки");
    expect(elements.panes.overview?.querySelector("code")?.textContent).toBe(
      "https://example.test/?profile=profile_4",
    );

    yt?.click();
    expect(toast.show).toHaveBeenCalledWith("В YouTube Kit эта привязка ведёт на карточку CF");

    elements.panes.overview?.querySelector<HTMLButtonElement>("[data-copy]")?.click();
    await flush();
    expect(writeText).toHaveBeenCalledWith("https://example.test/?profile=profile_4");
    expect(toast.show).toHaveBeenCalledWith("Ссылка скопирована");

    writeText.mockRejectedValueOnce(new Error("denied"));
    elements.panes.overview?.querySelector<HTMLButtonElement>("[data-copy]")?.click();
    await flush();
    expect(toast.show).toHaveBeenCalledWith(
      "Скопируйте вручную: https://example.test/?profile=profile_4",
    );
  });

  it("switches tabs and renders prompts with roles, cards and read-only copy", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    const { view, toast, elements } = setup();
    view.open(detail(), prompts());

    elements.tabButtons[1]?.click();
    expect(elements.panes.prompts?.classList.contains("hidden")).toBe(false);
    expect(elements.panes.overview?.classList.contains("hidden")).toBe(true);
    expect(elements.tabButtons[1]?.classList.contains("active")).toBe(true);

    expect(
      Array.from(elements.panes.prompts?.querySelectorAll(".chips .chip") ?? []).map(
        (n) => n.textContent,
      ),
    ).toEqual(["Текст (2)", "Видео (0)", "QA (1)"]);
    expect(elements.panes.prompts?.querySelector(".count")?.textContent).toBe(
      "ротация по кругу · следующая 02",
    );
    expect(
      Array.from(elements.panes.prompts?.querySelectorAll(".prompt-item .pt") ?? []).map(
        (n) => n.textContent,
      ),
    ).toEqual(["01 · Первый", "02 · Второй"]);
    expect(elements.panes.prompts?.querySelector(".mini-label")?.textContent).toBe(
      "Текст · карточка 01 из 2",
    );
    expect(elements.panes.prompts?.querySelector(".prompt-body-head h3")?.textContent).toBe(
      "01 · Первый",
    );
    expect(elements.panes.prompts?.querySelector(".prompt-body-head .badge")?.textContent).toBe(
      "read-only",
    );
    expect(elements.panes.prompts?.querySelector(".prompt-text")?.textContent).toBe("Текст 1");
    expect(elements.panes.prompts?.querySelector(".prompt-foot span")?.textContent).toBe(
      "Описание 1",
    );

    elements.panes.prompts
      ?.querySelector<HTMLButtonElement>(".prompt-item[data-prompt='1']")
      ?.click();
    expect(elements.panes.prompts?.querySelector(".mini-label")?.textContent).toBe(
      "Текст · карточка 02 из 2",
    );
    expect(elements.panes.prompts?.querySelector(".prompt-text")?.textContent).toBe("Текст 2");

    elements.panes.prompts?.querySelector<HTMLButtonElement>("[data-role='video']")?.click();
    expect(elements.panes.prompts?.querySelector(".count")?.textContent).toBe(
      "источник берётся из sources",
    );
    expect(elements.panes.prompts?.querySelector(".mini-label")?.textContent).toBe("Видео");
    expect(elements.panes.prompts?.querySelector(".prompt-body-head h3")?.textContent).toBe(
      "Видео-промпты не используются",
    );
    expect(Array.from(elements.panes.prompts?.querySelectorAll(".prompt-item") ?? [])).toHaveLength(
      1,
    );

    elements.panes.prompts?.querySelector<HTMLButtonElement>("[data-role='qa']")?.click();
    expect(elements.panes.prompts?.querySelector(".prompt-body-head h3")?.textContent).toBe(
      "01 · Рубрика Jade",
    );
    expect(elements.panes.prompts?.querySelector(".mini-label")?.textContent).toBe(
      "QA · карточка 01 из 1",
    );

    elements.panes.prompts?.querySelector<HTMLButtonElement>("[data-copy-prompt]")?.click();
    await flush();
    expect(writeText).toHaveBeenCalledWith("Оцени");
    expect(toast.show).toHaveBeenCalledWith("Текст промпта скопирован");
  });

  it("uses the role order and default role fallbacks", () => {
    const { view, elements } = setup();
    const custom = prompts({
      roleOrder: [],
      roles: {
        qa: {
          role: "qa",
          count: 1,
          rotation: "fixed",
          next: null,
          message: null,
          label: "",
          note: "",
          readonly: true,
          zero: false,
          cards: [{ id: "q", title: "QA карточка", description: "", body: "Текст" }],
          emptyCard: null,
        },
      },
    });
    view.open(detail({ defaultRole: "missing" }), custom);
    elements.tabButtons[1]?.click();
    expect(elements.panes.prompts?.querySelector("[data-role='qa']")?.textContent).toBe("QA (1)");
    expect(elements.panes.prompts?.querySelector(".mini-label")?.textContent).toBe(
      "QA · карточка 01 из 1",
    );

    view.open(
      detail({ defaultRole: "empty" }),
      prompts({
        roleOrder: ["empty"],
        roles: {
          empty: {
            role: "empty",
            count: 0,
            rotation: "none",
            next: null,
            message: "Пусто",
            label: "",
            note: "",
            readonly: true,
            zero: true,
            cards: [],
            emptyCard: null,
          },
        },
      }),
    );
    elements.tabButtons[1]?.click();
    expect(elements.panes.prompts?.querySelector(".prompt-body-head h3")?.textContent).toBe(
      "Нет карточек",
    );
  });

  it("renders pipeline stages with flow labels, subtitles and check fallbacks", () => {
    const { view, elements } = setup();
    const profile = detail({
      stages: [
        {
          id: "stage_1",
          block: "generation",
          name: "Генерация",
          description: "Описание этапа",
          flow: "script",
          producerFlow: "prod",
          mode: "manual",
          flowLabel: "",
          subtitle: "",
          displayChecks: [],
          checks: [
            {
              id: "script",
              name: "Скрипт",
              description: "",
              rules: ["тема", "структура"],
            },
            { id: "mp4", name: "", description: "Кодек", rules: [] },
          ],
        },
        {
          id: "stage_2",
          block: "text",
          name: "Текст",
          description: "Описание",
          flow: "text",
          producerFlow: "",
          mode: "auto",
          flowLabel: "text_batch",
          subtitle: "Tекстовая копия",
          displayChecks: [{ name: "Промпты", description: "3 карточки" }],
          checks: [],
        },
        {
          id: "stage_3",
          block: "assembly",
          name: "Сборка",
          description: "",
          flow: "assembly",
          producerFlow: "",
          mode: "auto",
          flowLabel: "assembly_batch",
          subtitle: "",
          displayChecks: [],
          checks: [],
        },
      ],
    });

    view.open(profile, prompts());
    elements.tabButtons[2]?.click();
    expect(elements.panes.pipeline?.classList.contains("hidden")).toBe(false);
    const stages = Array.from(elements.panes.pipeline?.querySelectorAll(".stage") ?? []);
    expect(stages).toHaveLength(3);
    expect(stages[0]?.querySelector(".stage-num")?.textContent).toBe("1");
    expect(stages[0]?.querySelector("h3")?.textContent).toBe("Генерация");
    expect(
      Array.from(stages[0]?.querySelectorAll(".badge") ?? []).map((n) => n.textContent),
    ).toEqual(["script", "manual"]);
    expect(stages[0]?.querySelector(".stage-sub")?.textContent).toBe("Описание этапа");
    expect(
      Array.from(stages[0]?.querySelectorAll(".check-line") ?? []).map((n) => n.textContent),
    ).toEqual(["Скрипттема; структура", "mp4Кодек"]);
    expect(stages[1]?.querySelector(".stage-head .badge")?.textContent).toBe("text_batch");
    expect(stages[1]?.querySelector(".stage-sub")?.textContent).toBe("Tекстовая копия");
    expect(
      Array.from(stages[1]?.querySelectorAll(".check-line") ?? []).map((n) => n.textContent),
    ).toEqual(["Промпты3 карточки"]);
    expect(stages[2]?.querySelector(".stage-sub")?.textContent).toBe("");
  });

  it("keeps missing panes harmless", () => {
    resetPage();
    const toast = { show: vi.fn() };
    const view = createDetail(
      {
        cf: node("cf"),
        catalog: node("catalog"),
        detail: node("detail"),
        back: node<HTMLButtonElement>("back"),
        dNum: node("d-num"),
        dTitle: node("d-title"),
        dType: node("d-type"),
        dStock: node("d-stock"),
        tabButtons: [],
        panes: {},
      },
      { onBack: vi.fn(), toast },
    );
    expect(() => view.open(detail(), prompts())).not.toThrow();
    expect(() => view.close()).not.toThrow();

    const elements = setup().elements;
    elements.back.click();
    expect(elements.detail.classList.contains("hidden")).toBe(true);
  });
});
