import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type {
  ProductionItemsPayload,
  ProductionJournalPayload,
  ProfileDetail,
  ProfilePromptsPayload,
  ProfileRecipe,
  RecipeCheck,
  StepRunResult,
  StepStatus,
  SupplierSummary,
} from "../../src/api";
import { createDetail, type DetailElements } from "../../src/detail";
import { ApiError, MESSAGES } from "../../src/lib/http";
import { createSupplierView } from "../../src/suppliers";
import { flush, node, resetPage } from "./helpers";

function recipeCheck(overrides: Partial<RecipeCheck> = {}): RecipeCheck {
  return {
    id: "check_video",
    name: "Видео",
    kind: "deterministic",
    stage: "final",
    enabled: true,
    description: "Проверка финального файла",
    params: { width: 1080, height: 1920, expect_audio: true },
    thresholds: {},
    floors: {},
    passScore: null,
    artifact: null,
    model: null,
    reasoningEffort: null,
    frames: null,
    attempts: null,
    timeoutSeconds: null,
    criteria: [],
    rules: ["размер ≥ 10 KiB", "видео/аудио"],
    ...overrides,
  };
}

function recipePayload(overrides: Partial<ProfileRecipe> = {}): ProfileRecipe {
  return {
    variants: [
      {
        id: "main",
        type: "video",
        steps: [
          { id: "llm_step", cube: "llm", workType: "llm" },
          { id: "local_step", cube: "prompts", workType: "local" },
        ],
      },
      {
        id: "photo",
        type: "photo",
        steps: [{ id: "gen_step", cube: "comfy", workType: "generate" }],
      },
    ],
    checks: [
      recipeCheck(),
      recipeCheck({
        id: "judge",
        name: "Судья текста",
        kind: "llm",
        stage: "text",
        enabled: false,
        description: "Оценивает хук и панч",
        params: { attempts: 2 },
        thresholds: { hook: 0.7 },
        floors: { hook: 6 },
        passScore: 80,
        artifact: "video/mp4",
        model: "judge-model",
        reasoningEffort: "low",
        frames: 12,
        attempts: 2,
        timeoutSeconds: 30,
        criteria: ["hook", "punch"],
        rules: ["критерии: hook, punch", "проходной балл ≥ 80"],
      }),
    ],
    ...overrides,
  };
}

function itemsPayload(): ProductionItemsPayload {
  return {
    profileId: "profile_1",
    items: [
      {
        profileId: "profile_1",
        variantId: "main",
        itemKey: "second",
        stepId: "llm_step",
        status: "rejected",
        outputs: {},
        reason: "Плохой кадр: проверка не прошла",
        error: null,
        createdAt: "2026-12-15T19:30:05Z",
        updatedAt: "2026-12-15T19:32:00Z",
      },
      {
        profileId: "profile_1",
        variantId: "main",
        itemKey: "first",
        stepId: "local_step",
        status: "done",
        outputs: { nested: { tags: ["готово"] } },
        reason: null,
        error: null,
        createdAt: "2026-12-15T19:30:00Z",
        updatedAt: "2026-12-15T19:31:00Z",
      },
    ],
  };
}

function journalPayload(): ProductionJournalPayload {
  return {
    profileId: "profile_1",
    entries: [
      {
        eventId: "evt-2",
        profileId: "profile_1",
        variantId: "main",
        itemKey: "second",
        stepId: "llm_step",
        event: "rejected",
        reason: "Плохой кадр: проверка не прошла",
        createdAt: "2026-12-15T19:32:00Z",
      },
      {
        eventId: "evt-1",
        profileId: "profile_1",
        variantId: "main",
        itemKey: "first",
        stepId: "local_step",
        event: "ok",
        reason: null,
        createdAt: "2026-12-15T19:31:00Z",
      },
    ],
  };
}

function detail(overrides: Partial<ProfileDetail> = {}): ProfileDetail {
  return {
    id: "profile_1",
    canonicalId: "profile_1",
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
    mode: "auto",
    refillAt: 1,
    tripReason: null,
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
    supplier: null,
    suppliers: [],
    yt: null,
    stages: [],
    recipe: null,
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

function stepStatus(overrides: Partial<StepStatus> = {}): StepStatus {
  return {
    step: "server",
    mode: "auto",
    target: 0,
    refillAt: 0,
    limit: 1,
    errorStreak: 0,
    idleTicks: 0,
    trippedAt: null,
    tripReason: null,
    lastSuccessAt: null,
    ...overrides,
  };
}

function supplier(overrides: Partial<SupplierSummary> = {}): SupplierSummary {
  return {
    id: "dating_video",
    description: "Dating video supplier",
    target: 3,
    refillAt: 1,
    variants: [
      {
        id: "main",
        type: "video",
        steps: [
          {
            id: "patch",
            cube: "patch",
            workType: "local",
            config: {
              rules: [
                {
                  path: ["@prompt", "inputs", "text"],
                  op: "fixed",
                  value: "Сцена для ролика о знакомствах",
                },
              ],
            },
          },
          {
            id: "llm",
            cube: "llm",
            workType: "llm",
            config: {
              system: "Ты пишешь короткий текст для видео-знакомства.",
              prompt: "Сгенерируй текст с вопросом зрителю в конце.",
            },
          },
        ],
      },
    ],
    status: {
      mode: "auto",
      tripReason: null,
      steps: [
        stepStatus({ step: "patch", mode: "auto", limit: 1 }),
        stepStatus({ step: "llm", mode: "auto", limit: 2 }),
      ],
      variants: [{ variantId: "main", type: "video", raw: 2, claimed: 1, pending: 0 }],
    },
    ...overrides,
  };
}

function setupSupplier(): {
  toast: { show: ReturnType<typeof vi.fn> };
  onToggle: ReturnType<typeof vi.fn<(item: SupplierSummary) => Promise<void>>>;
  onReset: ReturnType<typeof vi.fn<(item: SupplierSummary) => Promise<void>>>;
  onRun: ReturnType<
    typeof vi.fn<(item: SupplierSummary, stepId: string) => Promise<StepRunResult>>
  >;
  view: ReturnType<typeof createSupplierView>;
} {
  const toast = { show: vi.fn() };
  const onToggle = vi.fn<(item: SupplierSummary) => Promise<void>>().mockResolvedValue(undefined);
  const onReset = vi.fn<(item: SupplierSummary) => Promise<void>>().mockResolvedValue(undefined);
  const onRun = vi
    .fn<(item: SupplierSummary, stepId: string) => Promise<StepRunResult>>()
    .mockResolvedValue({
      profileId: "supplier/dating_video",
      step: "llm",
      status: "started",
      flowRunId: "flow-run-1",
    });
  const view = createSupplierView(
    { list: node("supplier-list") },
    { toast, onToggle, onReset, onRun },
  );
  return { toast, onToggle, onReset, onRun, view };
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
    dMode: node<HTMLButtonElement>("d-mode"),
    dModeLabel: node("d-mode-label"),
    dTrip: node("d-trip"),
    dTripText: node("d-trip-text"),
    dReset: node<HTMLButtonElement>("d-reset"),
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

  it("renders read-only recipe variants, checks and journal for a recipe profile", () => {
    const { view, elements } = setup();
    view.open(detail({ recipe: recipePayload() }), prompts(), {
      items: itemsPayload(),
      journal: journalPayload(),
      onRunStep: vi.fn(),
    });

    const overview = elements.panes.overview;
    expect(overview?.textContent).toContain("Рецепт");
    expect(
      Array.from(overview?.querySelectorAll(".panel .mini-label") ?? [])
        .map((n) => n.textContent)
        .filter((text) => text?.includes(" · ")),
    ).toEqual(["main · video", "photo · photo"]);
    expect(
      Array.from(overview?.querySelectorAll('[data-section="recipe"] .flow .step') ?? []).map(
        (n) => n.textContent,
      ),
    ).toEqual([
      "llm_step · llm · llm",
      "local_step · prompts · local",
      "gen_step · comfy · generate",
    ]);
    expect(
      overview?.querySelector<HTMLButtonElement>('[data-run-step="local_step"]')?.textContent,
    ).toBe("Выполнить");
    expect(overview?.querySelectorAll("[data-run-step]")).toHaveLength(3);

    const journalPanel = Array.from(overview?.querySelectorAll(".panel") ?? []).find(
      (panel) => panel.querySelector("h3")?.textContent === "Журнал",
    );
    expect(journalPanel?.textContent).toContain("Журнал");
    expect(journalPanel?.textContent).toContain("llm_step · rejected");
    expect(journalPanel?.textContent).toContain("Плохой кадр: проверка не прошла");
    expect(journalPanel?.textContent).toContain("local_step · done");
    expect(journalPanel?.textContent).toContain("local_step · ok");
    expect(journalPanel?.querySelectorAll("input, select, textarea")).toHaveLength(0);

    elements.tabButtons[2]?.click();
    const pipeline = elements.panes.pipeline;
    expect(pipeline?.textContent).toContain("Проверки");
    const checks = Array.from(pipeline?.querySelectorAll(".stage") ?? []);
    expect(checks).toHaveLength(2);
    expect(checks[0]?.querySelector("h3")?.textContent).toBe("Видео");
    expect(
      Array.from(checks[0]?.querySelectorAll(".stage-head .badge") ?? []).map((n) => n.textContent),
    ).toEqual(["final", "deterministic"]);
    expect(checks[0]?.textContent).toContain(
      "параметры: width=1080, height=1920, expect_audio=true",
    );
    expect(checks[0]?.textContent).toContain("размер ≥ 10 KiB");
    expect(checks[1]?.querySelector("h3")?.textContent).toBe("Судья текста");
    expect(
      Array.from(checks[1]?.querySelectorAll(".stage-head .badge") ?? []).map((n) => n.textContent),
    ).toEqual(["text", "llm", "выключена"]);
    for (const expected of [
      "Оценивает хук и панч",
      "параметры: attempts=2",
      "пороги: hook ≥ 0.7",
      "минимумы: hook ≥ 6",
      "проходной балл ≥ 80",
      "критерии: hook, punch",
      "артефакт: video/mp4",
      "модель: judge-model",
      "reasoning: low",
      "кадры: 12",
      "попытки: 2",
      "таймаут: 30",
      "критерии: hook, punch",
    ]) {
      expect(checks[1]?.textContent).toContain(expected);
    }
    expect(pipeline?.querySelectorAll("input, select, textarea")).toHaveLength(0);
  });

  it("renders step-declared check parameters and refusal reasons without top-level checks", () => {
    const { view, elements } = setup();
    view.open(
      detail({
        recipe: recipePayload({
          checks: [
            recipeCheck({
              id: "image_check",
              name: "image_check",
              params: { width: 1080, height: 1080, formats: ["png", "jpeg"], min_bytes: 1000 },
              rules: [
                "формат изображения не входит в png, jpeg",
                "файл меньше 1000 байт",
                "ширина изображения не совпадает с 1080",
                "высота изображения не совпадает с 1080",
              ],
            }),
          ],
        }),
      }),
      prompts(),
    );
    elements.tabButtons[2]?.click();
    const pipeline = elements.panes.pipeline;
    expect(pipeline?.textContent).toContain("Проверки");
    expect(pipeline?.textContent).toContain("image_check");
    expect(pipeline?.textContent).toContain(
      "параметры: width=1080, height=1080, formats=png, jpeg, min_bytes=1000",
    );
    expect(pipeline?.textContent).toContain("ширина изображения не совпадает с 1080");
    expect(pipeline?.textContent).toContain("высота изображения не совпадает с 1080");
    expect(pipeline?.textContent).toContain("формат изображения не входит в png, jpeg");
    expect(pipeline?.textContent).not.toContain("Проверок нет");
  });

  it("keeps legacy detail free of recipe sections and shows recipe empty states", () => {
    const { view, elements, toast } = setup();
    view.open(detail(), prompts());
    expect(elements.panes.overview?.textContent).not.toContain("Рецепт");
    expect(elements.panes.overview?.textContent).not.toContain("Журнал");
    expect(elements.panes.overview?.querySelector("[data-run-step]")).toBeNull();
    elements.tabButtons[2]?.click();
    expect(elements.panes.pipeline?.textContent).not.toContain("Проверки");
    expect(elements.panes.pipeline?.querySelectorAll(".panel")).toHaveLength(0);

    view.open(detail({ recipe: recipePayload({ variants: [], checks: [] }) }), prompts(), {
      items: { profileId: "profile_1", items: [] },
      journal: { profileId: "profile_1", entries: [] },
    });
    expect(elements.panes.overview?.textContent).toContain("Вариантов нет");
    expect(elements.panes.overview?.textContent).toContain("Журнал пуст");
    expect(elements.panes.overview?.querySelector("[data-run-step]")).toBeNull();
    elements.tabButtons[2]?.click();
    expect(elements.panes.pipeline?.textContent).toContain("Проверок нет");

    view.open(detail({ recipe: recipePayload() }), prompts(), {
      items: null,
      journal: null,
      itemsError: "нет сети",
      journalError: "нет сети",
    });
    expect(elements.panes.overview?.textContent).toContain("Журнал недоступен: нет сети");
    expect(toast.show).not.toHaveBeenCalled();
  });

  it("shows manual run results for 202, 503, 422 and network failures without local mutations", async () => {
    const { view, elements } = setup();
    const profile = detail({
      recipe: recipePayload({
        variants: [
          {
            id: "main",
            type: "video",
            steps: [{ id: "llm_step", cube: "llm", workType: "llm" }],
          },
        ],
        checks: [],
      }),
    });
    const snapshot = JSON.stringify(profile);
    const onRunStep = vi.fn<(stepId: string) => Promise<StepRunResult>>();
    view.open(profile, prompts(), { onRunStep });
    const panel = elements.panes.overview;
    const button = panel?.querySelector<HTMLButtonElement>('[data-run-step="llm_step"]');
    const result = panel?.querySelector<HTMLElement>('[data-run-result="llm_step"]');
    expect(button).not.toBeNull();
    expect(result).not.toBeNull();

    onRunStep.mockResolvedValueOnce({
      profileId: "profile_1",
      step: "llm_step",
      status: "started",
      flowRunId: "flow-run-1",
    });
    button?.click();
    expect(result?.textContent).toBe("Запуск…");
    await flush();
    expect(result?.textContent).toBe("Запущено · flow-run-1");

    onRunStep.mockResolvedValueOnce({
      profileId: "profile_1",
      step: "llm_step",
      status: "started",
      flowRunId: null,
    });
    button?.click();
    await flush();
    expect(result?.textContent).toBe("Запущено");

    onRunStep.mockRejectedValueOnce(
      new ApiError("step run unavailable", 503, "step run unavailable"),
    );
    button?.click();
    await flush();
    expect(result?.textContent).toBe("Ошибка старта: step run unavailable");

    onRunStep.mockRejectedValueOnce(new ApiError(MESSAGES.disabled, 503, ""));
    button?.click();
    await flush();
    expect(result?.textContent).toBe(`Ошибка старта: ${MESSAGES.disabled}`);

    onRunStep.mockRejectedValueOnce(
      new ApiError("legacy step is not runnable", 422, "legacy step is not runnable"),
    );
    button?.click();
    await flush();
    expect(result?.textContent).toBe("legacy step is not runnable");

    onRunStep.mockRejectedValueOnce(new ApiError(MESSAGES.offline, 0));
    button?.click();
    await flush();
    expect(result?.textContent).toBe(MESSAGES.offline);

    expect(onRunStep).toHaveBeenCalledTimes(6);
    expect(onRunStep.mock.calls.every(([stepId]) => stepId === "llm_step")).toBe(true);
    expect(JSON.stringify(profile)).toBe(snapshot);
    expect(panel?.querySelectorAll("input, select, textarea")).toHaveLength(0);
  });

  it("treats repeated manual runs as independent requests", async () => {
    const { view, elements } = setup();
    let resolveFirst = (_value: StepRunResult): void => {};
    let resolveSecond = (_value: StepRunResult): void => {};
    const first = new Promise<StepRunResult>((resolve) => {
      resolveFirst = resolve;
    });
    const second = new Promise<StepRunResult>((resolve) => {
      resolveSecond = resolve;
    });
    const onRunStep = vi
      .fn<(stepId: string) => Promise<StepRunResult>>()
      .mockReturnValueOnce(first)
      .mockReturnValueOnce(second);
    view.open(
      detail({
        recipe: recipePayload({
          variants: [
            {
              id: "main",
              type: "video",
              steps: [{ id: "llm_step", cube: "llm", workType: "llm" }],
            },
          ],
          checks: [],
        }),
      }),
      prompts(),
      { onRunStep },
    );
    const button = elements.panes.overview?.querySelector<HTMLButtonElement>(
      '[data-run-step="llm_step"]',
    );
    const result = elements.panes.overview?.querySelector<HTMLElement>(
      '[data-run-result="llm_step"]',
    );

    button?.click();
    button?.click();
    expect(onRunStep).toHaveBeenCalledTimes(2);
    expect(result?.textContent).toBe("Запуск…");

    resolveSecond({ profileId: "profile_1", step: "llm_step", status: "started", flowRunId: "b" });
    await flush();
    expect(result?.textContent).toBe("Запущено · b");
    resolveFirst({ profileId: "profile_1", step: "llm_step", status: "started", flowRunId: "a" });
    await flush();
    expect(result?.textContent).toBe("Запущено · a");
  });

  it("renders large prompt card sets without pagination", () => {
    const { view, elements } = setup();
    const cards = Array.from({ length: 30 }, (_, index) => ({
      id: `card_${index + 1}`,
      title: `Карточка ${index + 1}`,
      description: `Описание ${index + 1}`,
      body: `Текст ${index + 1}`,
    }));
    view.open(
      detail(),
      prompts({
        roleOrder: ["text"],
        roles: {
          text: {
            role: "text",
            count: 30,
            rotation: "round_robin",
            next: "card_1",
            message: null,
            label: "Текст (30)",
            note: "ротация по кругу",
            readonly: true,
            zero: false,
            cards,
            emptyCard: null,
          },
        },
      }),
    );
    elements.tabButtons[1]?.click();
    expect(elements.panes.prompts?.querySelectorAll(".prompt-item")).toHaveLength(30);
    expect(elements.panes.prompts?.textContent).not.toContain("пагинац");
    elements.panes.prompts
      ?.querySelector<HTMLButtonElement>(".prompt-item[data-prompt='29']")
      ?.click();
    expect(elements.panes.prompts?.querySelector(".mini-label")?.textContent).toBe(
      "Текст · карточка 30 из 30",
    );
    expect(elements.panes.prompts?.querySelector(".prompt-text")?.textContent).toBe("Текст 30");
  });

  it("switches the whole profile mode, resets the guard and reports failures", async () => {
    const { view, elements, toast } = setup();
    let resolveMode = (): void => {};
    const onProfileMode = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveMode = resolve;
        }),
    );
    const onProfileReset = vi.fn().mockResolvedValue(undefined);

    view.open(detail({ mode: "manual", tripReason: "guard: ошибки подряд" }), prompts(), {
      onProfileMode,
      onProfileReset,
    });

    expect(elements.dMode.textContent).toBe("▶ Запустить");
    expect(elements.dMode.dataset.mode).toBe("manual");
    expect(elements.dModeLabel.textContent).toBe("manual");
    expect(elements.dTrip.classList.contains("hidden")).toBe(false);
    expect(elements.dTripText.textContent).toBe("предохранитель: guard: ошибки подряд");

    elements.dMode.click();
    expect(onProfileMode).toHaveBeenCalledWith("auto");
    expect(elements.dMode.disabled).toBe(true);
    resolveMode();
    await flush();
    expect(elements.dMode.disabled).toBe(false);
    expect(elements.dMode.textContent).toBe("⏸ Пауза");
    expect(elements.dModeLabel.textContent).toBe("auto");
    expect(elements.dTrip.classList.contains("hidden")).toBe(false);

    elements.dReset.click();
    await flush();
    expect(onProfileReset).toHaveBeenCalledTimes(1);
    expect(elements.dTrip.classList.contains("hidden")).toBe(true);
    expect(elements.dTripText.textContent).toBe("");
    expect(toast.show).toHaveBeenCalledWith("Предохранитель сброшен");

    onProfileMode.mockRejectedValueOnce(new Error("mode failed"));
    elements.dMode.click();
    await flush();
    expect(toast.show).toHaveBeenCalledWith("mode failed");
    expect(elements.dMode.disabled).toBe(false);

    onProfileReset.mockRejectedValueOnce(new Error("reset failed"));
    elements.dReset.click();
    await flush();
    expect(toast.show).toHaveBeenCalledWith("reset failed");
    expect(elements.dReset.disabled).toBe(false);
  });

  it("shows the profile supplier and falls back to an empty assignment", () => {
    const { view, elements } = setup();
    view.open(
      detail({
        supplier: { id: "dating_video", variant: "main" },
        suppliers: [{ id: "dating_video", variant: "main" }],
      }),
      prompts(),
    );

    const panel = elements.panes.overview?.querySelector<HTMLElement>('[data-section="supplier"]');
    expect(panel?.querySelector("h3")?.textContent).toBe("Поставщик");
    expect(panel?.querySelector(".supplier-row")?.getAttribute("data-supplier")).toBe(
      "dating_video",
    );
    expect(panel?.querySelector(".supplier-row")?.textContent).toContain("вариант main");

    view.open(detail({ supplier: null, suppliers: [] }), prompts());
    expect(
      elements.panes.overview?.querySelector('[data-section="supplier"]')?.textContent,
    ).toContain("Не назначен");

    view.open(detail({ supplier: { id: "h3_square", variant: null }, suppliers: [] }), prompts());
    expect(
      elements.panes.overview?.querySelector('[data-section="supplier"] .supplier-row')
        ?.textContent,
    ).toContain("вариант не задан");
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
        dMode: node<HTMLButtonElement>("d-mode"),
        dModeLabel: node("d-mode-label"),
        dTrip: node("d-trip"),
        dTripText: node("d-trip-text"),
        dReset: node<HTMLButtonElement>("d-reset"),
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

describe("supplier tab", () => {
  it("renders supplier mode, target, variant stock, prompts and step status", () => {
    const { view } = setupSupplier();
    view.render([supplier()]);

    const card = document.querySelector<HTMLElement>("#supplier-list .supplier-card");
    expect(card).not.toBeNull();
    expect(card?.dataset).toMatchObject({ supplier: "dating_video", mode: "auto" });
    expect(card?.querySelector(".card-title")?.textContent).toBe("dating_video");
    expect(card?.querySelector(".type-tag")?.textContent).toBe("video");
    expect(card?.querySelector(".mode-tag")?.textContent).toBe("auto");
    expect(card?.querySelector("[data-supplier-toggle]")?.textContent).toBe("⏸ Пауза");
    expect(card?.querySelector(".supplier-actions .stock")?.textContent).toBe("target 3");
    expect(
      Array.from(card?.querySelectorAll(".spec-grid .spec-label") ?? []).map(
        (item) => item.textContent,
      ),
    ).toEqual(["Режим", "Цель добора", "Порог добора", "Варианты"]);
    expect(
      Array.from(card?.querySelectorAll(".spec-grid .spec-val") ?? []).map(
        (item) => item.textContent,
      ),
    ).toEqual(["auto", "target 3", "refill_at 1", "1"]);
    expect(card?.querySelector(".variant-row")?.getAttribute("data-variant")).toBe("main");
    expect(card?.querySelector(".variant-row .sub")?.textContent).toBe(
      "video · raw 2 · claimed 1 · pending 0",
    );
    expect(
      card?.querySelector(".prompt-line[data-variant='main'][data-step='patch'] b")?.textContent,
    ).toBe("main / patch · patch");
    expect(
      Array.from(card?.querySelectorAll(".prompt-line[data-step='patch'] .prompt-text") ?? []).map(
        (item) => item.textContent,
      ),
    ).toEqual(["@prompt.inputs.text · fixed · Сцена для ролика о знакомствах"]);
    expect(
      Array.from(card?.querySelectorAll(".prompt-line[data-step='llm'] .prompt-text") ?? []).map(
        (item) => item.textContent,
      ),
    ).toEqual([
      "Ты пишешь короткий текст для видео-знакомства.",
      "Сгенерируй текст с вопросом зрителю в конце.",
    ]);
    expect(
      Array.from(card?.querySelectorAll(".supplier-steps .check-line") ?? []).map((item) =>
        item.textContent?.replace("Выполнить", "").trim(),
      ),
    ).toEqual(["patchauto · limit 1", "llmauto · limit 2"]);
    expect(card?.querySelectorAll(".supplier-steps [data-run-supplier-step]")).toHaveLength(2);

    view.render([
      supplier({
        id: "h3_square",
        status: {
          mode: "manual",
          tripReason: "guard: пустой ответ",
          steps: [],
          variants: [],
        },
        variants: [],
      }),
    ]);
    const second = document.querySelector<HTMLElement>("#supplier-list .supplier-card");
    expect(second?.querySelector(".mode-tag")?.textContent).toBe("manual");
    expect(second?.querySelector("[data-supplier-toggle]")?.textContent).toBe("▶ Запустить");
    expect(second?.querySelector(".trip-line")?.textContent).toContain("guard: пустой ответ");
    expect(second?.querySelector("[data-supplier-reset]")).not.toBeNull();
    expect(second?.textContent).toContain("Промптов нет");
    expect(second?.textContent).toContain("Шагов нет");

    view.render([]);
    expect(node("supplier-list").querySelector(".empty")?.textContent).toBe("Поставщиков нет");
  });

  it("toggles and resets a supplier through callbacks with busy and error states", async () => {
    const { view, onToggle, onReset, toast } = setupSupplier();
    let resolveToggle = (): void => {};
    onToggle.mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          resolveToggle = resolve;
        }),
    );
    const item = supplier({ status: { ...supplier().status, mode: "manual" } });
    view.render([item]);

    const toggle = document.querySelector<HTMLButtonElement>("[data-supplier-toggle]");
    expect(toggle?.textContent).toBe("▶ Запустить");
    toggle?.click();
    expect(onToggle).toHaveBeenCalledWith(item);
    expect(toggle?.disabled).toBe(true);
    expect(
      Array.from(document.querySelectorAll<HTMLButtonElement>("#supplier-list button")).every(
        (button) => button.disabled,
      ),
    ).toBe(true);
    resolveToggle();
    await flush();
    expect(toast.show).toHaveBeenCalledWith("Режим: auto");

    const tripItem = supplier({
      status: {
        ...supplier().status,
        mode: "manual",
        tripReason: "guard: ошибки подряд",
      },
    });
    view.render([tripItem]);
    document.querySelector<HTMLButtonElement>("[data-supplier-reset]")?.click();
    expect(onReset).toHaveBeenCalledWith(tripItem);
    await flush();
    expect(toast.show).toHaveBeenCalledWith("Предохранитель сброшен");

    onToggle.mockRejectedValueOnce(new Error("toggle failed"));
    document.querySelector<HTMLButtonElement>("[data-supplier-toggle]")?.click();
    await flush();
    expect(toast.show).toHaveBeenCalledWith("toggle failed");
  });

  it("runs one supplier step manually and shows busy, result and failure states", async () => {
    const { view, onRun, toast } = setupSupplier();
    view.render([supplier()]);
    const button = document.querySelector<HTMLButtonElement>('[data-run-supplier-step="llm"]');
    const result = document.querySelector<HTMLElement>('[data-run-result="llm"]');
    expect(button?.textContent).toBe("Выполнить");

    button?.click();
    expect(onRun).toHaveBeenCalledWith(expect.objectContaining({ id: "dating_video" }), "llm");
    expect(button?.disabled).toBe(true);
    expect(result?.textContent).toBe("Запуск…");
    await flush();
    expect(result?.textContent).toBe("Запущено · flow-run-1");

    onRun.mockResolvedValueOnce({
      profileId: "supplier/dating_video",
      step: "llm",
      status: "started",
      flowRunId: null,
    });
    document.querySelector<HTMLButtonElement>('[data-run-supplier-step="llm"]')?.click();
    await flush();
    expect(document.querySelector<HTMLElement>('[data-run-result="llm"]')?.textContent).toBe(
      "Запущено",
    );

    onRun.mockRejectedValueOnce(new Error("run failed"));
    document.querySelector<HTMLButtonElement>('[data-run-supplier-step="llm"]')?.click();
    await flush();
    expect(document.querySelector<HTMLElement>('[data-run-result="llm"]')?.textContent).toBe(
      "run failed",
    );
    expect(toast.show).toHaveBeenCalledWith("run failed");
    expect(
      Array.from(document.querySelectorAll<HTMLButtonElement>("#supplier-list button")).every(
        (item) => !item.disabled,
      ),
    ).toBe(true);
  });
});
