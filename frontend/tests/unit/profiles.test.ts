import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { MESSAGES } from "../../src/lib/http";
import { createProfilesView } from "../../src/profiles";
import {
  bodyOf,
  type FetchHandler,
  flush,
  jsonResponse,
  mockFetch,
  node,
  resetPage,
} from "./helpers";

function summary(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: "profile_1",
    canonical_id: "profile_1",
    legacy_id: "dating/profile_1",
    category: "dating",
    name: "profile_1",
    language: "ru",
    language_label: "Русский",
    niche: "dating",
    theme: "dating",
    title: "Знакомства",
    summary: "Профиль для знакомств",
    cards: 2,
    profile_type: "shorts",
    method: "generation",
    pipeline: ["generation", "text", "assembly"],
    width: 544,
    height: 960,
    audio: true,
    outputs: ["video"],
    stock: 8,
    target: 20,
    refill_at: 5,
    mode: "manual",
    trip_reason: null,
    preview_url: "/api/v1/content/profiles/profile_1/preview",
    last_run: null,
    ...overrides,
  };
}

function check(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: "mp4",
    name: "MP4",
    description: "Файл читается",
    kind: "check",
    stage: "final",
    flow: "qa_flow",
    producer: "qa",
    mode: "auto",
    active: true,
    rules: ["Длительность не меньше нормы"],
    thresholds: { min_kib: 100 },
    prompts: ["mp4_prompt"],
    prompt_links: ["qa:mp4"],
    rubric_links: [],
    ...overrides,
  };
}

function stage(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    id: "generation",
    block: "generation",
    step: "generation",
    name: "Генерация видео",
    description: "Сборка ролика",
    kind: "stage",
    producer: "vast",
    producers: ["vast"],
    flow: "generate_flow",
    producer_flow: "producer_flow",
    flows: ["generate_flow"],
    engine: "comfy",
    mode: "auto",
    default_mode: "manual",
    schedule: "6h",
    cron: "0 */6 * * *",
    timezone: "Europe/Berlin",
    schedule_status: "known",
    active: true,
    prefect_deployment: "generation-deploy",
    entrypoint: "generate.py",
    rules: ["Без повторов сцен"],
    thresholds: { max_errors: 3 },
    prompts: ["video_prompt"],
    prompt_links: ["prompt:video"],
    rubric_links: ["rubric:video"],
    settings: { max_videos: 5 },
    producer_metadata: {
      id: "vast",
      name: "Vast producer",
      description: "Арендует GPU",
      rules: ["Один сервер за раз"],
      prompts: ["video_prompt"],
    },
    checks: [check()],
    ...overrides,
  };
}

function settingsFixture(): Record<string, unknown> {
  return {
    video: {
      width: 544,
      height: 960,
      frames: 121,
      frames_jitter: 0,
      fps: 25,
      renderer: "default",
      image: "video-gen:test",
      audio_tracks: 3,
    },
    rent: {
      gpu: "RTX 4090",
      max_cost: 0.35,
      disk_space: 80,
      gpu_ram: 30,
      inet_down: 500,
      inet_up_cost: 0.004,
      inet_down_cost: 0.004,
    },
    text: {
      font: "arialbd.ttf",
      negative_prompt: null,
      cfg: null,
      style: { font_size: 0.06, text_color: "#000000" },
    },
    delivery: { title_mode: "generated", title: null, hashtags: [] },
  };
}

function detailFor(
  summaryOverrides: Record<string, unknown> = {},
  overrides: Record<string, unknown> = {},
): Record<string, unknown> {
  return {
    ...summary(summaryOverrides),
    stages: [stage()],
    pipeline_stages: [],
    production: [{ producer: "vast", type: "video", checks: [{ name: "mp4", stage: "final" }] }],
    settings: settingsFixture(),
    ...overrides,
  };
}

function libraryPrompts(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    template: { filename: "prompt_template.txt", text: "Сцена: {age}" },
    cards: [
      {
        id: "c01",
        values: { id: "c01", age: 30 },
        prompt: "Женщина 30 лет",
        overridden: false,
      },
    ],
    photo: { filename: "text_prompt.txt", text: "Голос: спокойный" },
    roles: {
      text: {
        role: "text",
        count: 2,
        rotation: "round_robin",
        next: "c02",
        message: null,
        cards: [
          {
            id: "c01",
            title: "Карточка 1",
            description: "Первая",
            body: "Текст первой карточки",
          },
          {
            id: "c02",
            title: "Карточка 2",
            description: "Вторая",
            body: "Текст второй карточки",
          },
        ],
      },
      video: {
        role: "video",
        count: 1,
        rotation: "fixed",
        next: null,
        message: null,
        cards: [{ id: "v01", title: "Видео 1", description: "", body: "Видео промпт" }],
      },
      image: {
        role: "image",
        count: 0,
        rotation: "none",
        next: null,
        message: "Роль image пуста",
        cards: [],
      },
      qa: {
        role: "qa",
        count: 1,
        rotation: "none",
        next: null,
        message: null,
        cards: [{ id: "q01", title: "QA 1", description: "", body: "QA промпт" }],
      },
    },
    modifiers: [{ id: "jade", title: "Jade", description: "Стиль", body: "Негативный промпт" }],
    checks: [
      {
        id: "jade",
        kind: "llm",
        stage: "text",
        enabled: true,
        name: "Jade",
        description: "Проверка текста",
        model: "judge-model",
        reasoning_effort: "high",
        prompt: "Оцени текст.",
        criteria: ["hook"],
        floors: { hook: 6 },
        pass_score: 80,
      },
    ],
    topics: [
      {
        id: 1,
        text: "Первая тема",
        active: true,
        use_count: 2,
        last_used_at: "2026-01-01T00:00:00Z",
      },
      {
        id: 2,
        text: "Старая тема",
        active: false,
        use_count: 0,
        last_used_at: null,
      },
    ],
    text_settings: {
      writer_model: "writer-model",
      writer_reasoning_effort: "max",
      topic_window: 50,
      title_window: 25,
    },
    ...overrides,
  };
}

interface RouteFailure {
  status: number;
  body: unknown;
}

interface HandlerConfig {
  profiles?: Record<string, unknown>[];
  total?: number;
  languages?: Array<{ code: string; label: string }>;
  niches?: string[];
  catalogError?: RouteFailure;
  details?: Record<string, unknown>;
  detailErrors?: Record<string, RouteFailure>;
  prompts?: unknown;
  promptsByProfile?: Record<string, unknown>;
  promptsErrors?: Record<string, RouteFailure>;
  detailDefault?: unknown;
}

function profileHandler(config: HandlerConfig = {}): FetchHandler {
  const profiles = config.profiles ?? [summary()];
  const languages = config.languages ?? [
    { code: "de", label: "Немецкий" },
    { code: "ru", label: "Русский" },
  ];
  const niches = config.niches ?? ["dating", "psychology"];

  function resolveProfile(id: string): Record<string, unknown> | null {
    const decoded = decodeURIComponent(id);
    return (
      profiles.find(
        (item) =>
          item.id === decoded ||
          item.canonical_id === decoded ||
          item.legacy_id === decoded ||
          `${String(item.category)}/${String(item.name)}` === decoded,
      ) ?? null
    );
  }

  return (input, init) => {
    const url = new URL(String(input), "http://localhost");
    const path = url.pathname;
    const method = init?.method ?? "GET";

    if (path === "/api/v1/content/profiles" && method === "GET") {
      if (config.catalogError) {
        return jsonResponse(config.catalogError.body, config.catalogError.status);
      }
      const language = url.searchParams.get("language");
      const niche = url.searchParams.get("niche");
      const profileType = url.searchParams.get("profile_type");
      const methodFilter = url.searchParams.get("method");
      const filtered = profiles.filter(
        (item) =>
          (language === null || item.language === language) &&
          (niche === null || item.niche === niche) &&
          (profileType === null || item.profile_type === profileType) &&
          (methodFilter === null || item.method === methodFilter),
      );
      return jsonResponse({
        profiles: filtered,
        languages,
        niches,
        total: config.total ?? filtered.length,
      });
    }

    if (path.startsWith("/api/v1/content/profiles/") && method === "GET") {
      const rest = path
        .slice("/api/v1/content/profiles/".length)
        .split("/")
        .map(decodeURIComponent);
      const isPrompts = rest.at(-1) === "prompts";
      const id = (isPrompts ? rest.slice(0, -1) : rest).join("/");
      const found = resolveProfile(id);
      const canonical = typeof found?.id === "string" ? found.id : id;

      if (isPrompts) {
        const failure = config.promptsErrors?.[canonical] ?? config.promptsErrors?.[id];
        if (failure) {
          return jsonResponse(failure.body, failure.status);
        }
        return jsonResponse(
          config.promptsByProfile?.[canonical] ?? config.prompts ?? libraryPrompts(),
        );
      }

      const failure = config.detailErrors?.[canonical] ?? config.detailErrors?.[id];
      if (failure) {
        return jsonResponse(failure.body, failure.status);
      }
      if (config.details?.[canonical] !== undefined) {
        return jsonResponse(config.details[canonical]);
      }
      if (config.details?.[id] !== undefined) {
        return jsonResponse(config.details[id]);
      }
      if (config.detailDefault !== undefined) {
        return jsonResponse(config.detailDefault);
      }
      if (found) {
        return jsonResponse(detailFor(found));
      }
      return jsonResponse({ detail: "profile not found" }, 404);
    }

    if (
      path.startsWith("/api/v1/production/profiles/") &&
      path.endsWith("/mode") &&
      method === "PUT"
    ) {
      const id = decodeURIComponent(
        path.slice("/api/v1/production/profiles/".length, -"/mode".length),
      );
      return jsonResponse({
        steps: [
          {
            profile_id: id,
            step: "generation",
            mode: String(bodyOf(init).mode ?? "manual"),
          },
        ],
      });
    }

    if (
      path.startsWith("/api/v1/production/profiles/") &&
      path.endsWith("/reset") &&
      method === "POST"
    ) {
      const id = decodeURIComponent(
        path.slice("/api/v1/production/profiles/".length, -"/reset".length),
      );
      return jsonResponse({
        steps: [{ profile_id: id, step: "generation", mode: "auto", trip_reason: null }],
      });
    }

    throw new Error(`unexpected ${method} ${url.pathname}${url.search}`);
  };
}

async function loadView(
  config: HandlerConfig = {},
): Promise<ReturnType<typeof createProfilesView>> {
  mockFetch(profileHandler(config));
  const view = createProfilesView();
  await view.load();
  return view;
}

function openButton(id: string): HTMLButtonElement {
  const found = node("profiles-list").querySelector<HTMLButtonElement>(
    `.profile-open[aria-label="Открыть профиль ${id}"]`,
  );
  if (!found) {
    throw new Error(`profile open button missing for ${id}`);
  }
  return found;
}

async function openDetail(
  config: HandlerConfig = {},
  id = "profile_1",
): Promise<ReturnType<typeof createProfilesView>> {
  mockFetch(profileHandler(config));
  const view = createProfilesView();
  await view.load();
  openButton(id).click();
  await flush();
  await flush();
  return view;
}

function previewImage(): HTMLImageElement {
  return node<HTMLImageElement>("profile-preview-image");
}

function lightboxImage(): HTMLImageElement {
  return node<HTMLImageElement>("profile-lightbox-image");
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

beforeEach(() => {
  resetPage();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("profiles catalog", () => {
  it("renders labeled cards grouped by type without a pile of badges", async () => {
    const posts = summary({
      id: "profile_2",
      canonical_id: "profile_2",
      legacy_id: "psychology/profile_2",
      category: "psychology",
      name: "profile_2",
      niche: "psychology",
      theme: "psychology",
      title: "Психология",
      profile_type: "posts",
      method: "programmatic",
      pipeline: ["generation", "text", "assembly"],
      outputs: ["photo"],
      preview_url: "/api/v1/content/profiles/profile_2/preview",
    });
    await loadView({
      profiles: [summary(), posts],
      details: {
        profile_1: detailFor(),
        profile_2: detailFor(
          {
            ...posts,
          },
          {
            stages: [
              stage({
                id: "post_assembly",
                name: "Сборка поста",
                checks: [],
                prompt_links: ["prompt:post"],
              }),
            ],
            production: [],
          },
        ),
      },
    });

    expect(node("profiles-shorts-group").hidden).toBe(false);
    expect(node("profiles-posts-group").hidden).toBe(false);
    const row = node("profiles-shorts").querySelector(".profile-row");
    expect(row).not.toBeNull();
    expect(row?.querySelector(".profile-card-kicker")?.textContent).toBe("Профиль 1");
    expect(row?.querySelector(".profile-title")?.textContent).toBe("Знакомства");
    expect(row?.querySelector(".profile-card-type")?.textContent).toBe("Шортсы");
    expect(row?.querySelector(".badge")).toBeNull();

    const fields = Array.from(row?.querySelectorAll(".profile-field") ?? [], (field) => [
      field.querySelector("dt")?.textContent,
      field.querySelector("dd")?.textContent,
    ]);
    expect(fields).toEqual([
      ["Способ", "Генерация"],
      ["Язык", "Русский"],
      ["Тематика", "dating"],
      ["Аудио", "да"],
    ]);

    const sections = Array.from(row?.querySelectorAll(".profile-card-section") ?? [], (section) => [
      section.querySelector("h4")?.textContent,
      section.querySelector(".profile-card-section-value")?.textContent,
    ]);
    expect(sections).toEqual([
      ["Промпты", "prompt:video, video_prompt"],
      ["Проверки", "MP4"],
      ["Пайплайн", "Генерация видео"],
    ]);
    expect(row?.querySelector(".profile-counts")?.textContent).toBe("8 / 20");

    const postsRow = node("profiles-posts").querySelector(".profile-row");
    expect(postsRow?.querySelector(".profile-card-kicker")?.textContent).toBe("Профиль 2");
    expect(postsRow?.querySelector(".profile-title")?.textContent).toBe("Психология");
    expect(postsRow?.querySelector(".profile-card-type")?.textContent).toBe("Посты");
    expect(postsRow?.textContent).toContain("Программная");
    expect(postsRow?.querySelector(".profile-card-section-value")?.textContent).toBe(
      "prompt:post, video_prompt",
    );
  });

  it("searches by title and profile number without another API call", async () => {
    const profiles = [
      summary(),
      summary({
        id: "profile_2",
        canonical_id: "profile_2",
        legacy_id: "psychology/profile_2",
        category: "psychology",
        name: "profile_2",
        niche: "psychology",
        title: "Психология",
        summary: "Профиль о мышлении",
        profile_type: "posts",
        outputs: ["photo"],
      }),
      summary({
        id: "profile_3",
        canonical_id: "profile_3",
        legacy_id: "travel/profile_3",
        category: "travel",
        name: "profile_3",
        niche: "travel",
        title: "Путешествия",
      }),
    ];
    const fetched = mockFetch(profileHandler({ profiles }));
    const view = createProfilesView();
    await view.load();
    const callsAfterLoad = fetched.calls().length;
    const search = node<HTMLInputElement>("profiles-search");

    search.value = "психолог";
    search.dispatchEvent(new Event("input", { bubbles: true }));
    expect(node("profiles-shorts").children.length).toBe(0);
    expect(node("profiles-posts").children.length).toBe(1);
    expect(node("profiles-posts").textContent).toContain("Психология");
    expect(node("profiles-count").textContent).toBe("1 из 3");

    search.value = "Профиль 3";
    search.dispatchEvent(new Event("input", { bubbles: true }));
    expect(node("profiles-shorts").children.length).toBe(1);
    expect(node("profiles-shorts").textContent).toContain("Профиль 3");
    expect(node("profiles-count").textContent).toBe("1 из 3");

    search.value = "нет такого";
    search.dispatchEvent(new Event("input", { bubbles: true }));
    expect(node("profiles-list").hidden).toBe(true);
    expect(node("profiles-empty").hidden).toBe(false);
    expect(node("profiles-empty").textContent).toBe("Ничего не найдено.");
    expect(fetched.calls().length).toBe(callsAfterLoad);
  });

  it("sends all four filters as backend query params from the collapsible panel", async () => {
    const profiles = [
      summary(),
      summary({
        id: "profile_2",
        canonical_id: "profile_2",
        legacy_id: "psychology/profile_2",
        category: "psychology",
        name: "profile_2",
        language: "de",
        language_label: "Немецкий",
        niche: "psychology",
        theme: "psychology",
        title: "Psychologie",
        profile_type: "posts",
        method: "programmatic",
        outputs: ["photo"],
      }),
    ];
    const fetched = mockFetch(profileHandler({ profiles }));
    const view = createProfilesView();
    await view.load();

    const filters = node<HTMLDetailsElement>("profiles-filters");
    expect(filters.open).toBe(false);
    const type = node<HTMLSelectElement>("profiles-type-filter");
    const method = node<HTMLSelectElement>("profiles-method-filter");
    const language = node<HTMLSelectElement>("profiles-language-filter");
    const niche = node<HTMLSelectElement>("profiles-niche-filter");
    expect(Array.from(type.options, (option) => option.value)).toEqual(["", "shorts", "posts"]);
    expect(Array.from(method.options, (option) => option.value)).toEqual([
      "",
      "generation",
      "programmatic",
      "uniqueization",
    ]);
    expect(Array.from(language.options, (option) => option.textContent)).toEqual([
      "Все языки",
      "Немецкий",
      "Русский",
    ]);
    expect(Array.from(niche.options, (option) => option.textContent)).toEqual([
      "Все тематики",
      "dating",
      "psychology",
    ]);

    function lastListUrl(): string {
      return (
        fetched
          .calls()
          .filter((call) => call.url.startsWith("/api/v1/content/profiles?"))
          .at(-1)?.url ?? ""
      );
    }

    language.value = "de";
    language.dispatchEvent(new Event("change", { bubbles: true }));
    await flush();
    expect(lastListUrl()).toBe("/api/v1/content/profiles?language=de");

    type.value = "posts";
    type.dispatchEvent(new Event("change", { bubbles: true }));
    await flush();
    expect(lastListUrl()).toBe("/api/v1/content/profiles?language=de&profile_type=posts");

    method.value = "programmatic";
    method.dispatchEvent(new Event("change", { bubbles: true }));
    await flush();
    expect(lastListUrl()).toBe(
      "/api/v1/content/profiles?language=de&profile_type=posts&method=programmatic",
    );

    niche.value = "psychology";
    niche.dispatchEvent(new Event("change", { bubbles: true }));
    await flush();
    expect(lastListUrl()).toBe(
      "/api/v1/content/profiles?language=de&niche=psychology&profile_type=posts&method=programmatic",
    );
    expect(node("profiles-shorts").children.length).toBe(0);
    expect(node("profiles-posts").textContent).toContain("Psychologie");
    expect(node("profiles-count").textContent).toBe("1 из 1");
  });

  it("shows empty states for an empty catalog and for a filter with no rows", async () => {
    mockFetch(
      profileHandler({
        profiles: [],
        total: 0,
        details: {},
      }),
    );
    const emptyView = createProfilesView();
    await emptyView.load();
    expect(node("profiles-list").hidden).toBe(true);
    expect(node("profiles-empty").textContent).toBe("Профилей пока нет.");
    expect(node("profiles-count").textContent).toBe("0 из 0");

    resetPage();
    const filteredFetched = mockFetch(profileHandler({ profiles: [summary()], total: 2 }));
    const view = createProfilesView();
    await view.load();
    const language = node<HTMLSelectElement>("profiles-language-filter");
    language.value = "de";
    language.dispatchEvent(new Event("change", { bubbles: true }));
    await flush();
    const last = filteredFetched.calls().at(-1)?.url ?? "";
    expect(last).toContain("language=de");
    expect(node("profiles-list").hidden).toBe(true);
    expect(node("profiles-empty").textContent).toBe("Профилей по фильтру нет.");
    expect(node("profiles-count").textContent).toBe("0 из 2");
  });

  it("shows a catalog loading error without stale group headings", async () => {
    mockFetch(
      profileHandler({
        catalogError: { status: 500, body: { detail: "profiles unavailable" } },
      }),
    );
    const view = createProfilesView();

    await view.load();

    expect(node("profiles-message").hidden).toBe(false);
    expect(node("profiles-message").textContent).toBe("profiles unavailable");
    expect(node("profiles-list").hidden).toBe(true);
    expect(node("profiles-shorts-group").hidden).toBe(true);
    expect(node("profiles-posts-group").hidden).toBe(true);
    expect(node("profiles-empty").hidden).toBe(true);
  });

  it("toggles the profile mode from the card and reports save state", async () => {
    const pending = deferred<Response>();
    const base = profileHandler({ details: { profile_1: detailFor() } });
    const fetched = mockFetch((input, init) => {
      if (init?.method === "PUT") {
        return pending.promise;
      }
      return base(input, init);
    });
    const view = createProfilesView();
    await view.load();
    const refill = node("profiles-list").querySelector<HTMLButtonElement>(".profile-refill");
    if (!refill) {
      throw new Error("refill missing");
    }
    expect(refill.getAttribute("aria-label")).toBe("Включить авто profile_1");

    refill.click();
    await flush();

    const put = fetched.calls().find((call) => call.init?.method === "PUT");
    expect(put?.url).toBe("/api/v1/production/profiles/profile_1/mode");
    expect(bodyOf(put?.init)).toEqual({ mode: "auto" });
    expect(refill.disabled).toBe(true);

    pending.resolve(
      jsonResponse({ steps: [{ profile_id: "profile_1", step: "generation", mode: "auto" }] }),
    );
    await flush();

    expect(refill.disabled).toBe(false);
    expect(refill.getAttribute("aria-label")).toBe("Поставить на паузу profile_1");
    expect(refill.closest(".profile-row")?.textContent).toContain("Сохранено.");
  });
});

describe("profile detail", () => {
  it("opens the detail with header and switches between overview, prompts and pipeline tabs", async () => {
    const fetched = mockFetch(profileHandler({ details: { profile_1: detailFor() } }));
    const view = createProfilesView();
    await view.load();
    openButton("profile_1").click();
    await flush();
    await flush();

    expect(node("profiles-list-view").hidden).toBe(true);
    expect(node("profile-view").hidden).toBe(false);
    expect(node("profile-view-title").textContent).toBe("Профиль 1");
    expect(node("profile-view-name").textContent).toBe("Знакомства");
    expect(node("profile-view-type").textContent).toBe("Шортсы");
    expect(node("profile-view-stock").textContent).toBe("Остаток стока: 8 / 20");
    expect(node("profile-view-meta").textContent).toContain("profile_1");
    expect(node("profile-view-meta").textContent).toContain("dating/profile_1");

    const overview = node<HTMLButtonElement>("profile-tab-overview");
    const prompts = node<HTMLButtonElement>("profile-tab-prompts");
    const pipeline = node<HTMLButtonElement>("profile-tab-pipeline");
    expect([overview.textContent, prompts.textContent, pipeline.textContent]).toEqual([
      "Обзор",
      "Промпты",
      "Пайплайн и проверки",
    ]);
    expect(overview.getAttribute("aria-selected")).toBe("true");
    expect(node("profile-panel-overview").hidden).toBe(false);
    expect(node("profile-panel-prompts").hidden).toBe(true);
    expect(node("profile-panel-pipeline").hidden).toBe(true);

    prompts.click();
    expect(prompts.getAttribute("aria-selected")).toBe("true");
    expect(node("profile-panel-overview").hidden).toBe(true);
    expect(node("profile-panel-prompts").hidden).toBe(false);
    expect(node("profile-panel-pipeline").hidden).toBe(true);

    pipeline.click();
    expect(pipeline.getAttribute("aria-selected")).toBe("true");
    expect(node("profile-panel-prompts").hidden).toBe(true);
    expect(node("profile-panel-pipeline").hidden).toBe(false);

    const urls = fetched.calls().map((call) => call.url);
    expect(urls).toContain("/api/v1/content/profiles/profile_1/prompts");
    expect(urls).toContain("/api/v1/content/profiles/profile_1");
  });

  it("switches detail tabs with arrow, Home and End keys and moves focus", async () => {
    await openDetail({ details: { profile_1: detailFor() } });
    const overview = node<HTMLButtonElement>("profile-tab-overview");
    const prompts = node<HTMLButtonElement>("profile-tab-prompts");
    const pipeline = node<HTMLButtonElement>("profile-tab-pipeline");

    overview.focus();
    overview.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(prompts.getAttribute("aria-selected")).toBe("true");
    expect(prompts.tabIndex).toBe(0);
    expect(overview.tabIndex).toBe(-1);
    expect(document.activeElement).toBe(prompts);
    expect(node("profile-panel-prompts").hidden).toBe(false);
    expect(node("profile-panel-overview").hidden).toBe(true);

    prompts.dispatchEvent(new KeyboardEvent("keydown", { key: "End", bubbles: true }));
    expect(pipeline.getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement).toBe(pipeline);
    expect(node("profile-panel-pipeline").hidden).toBe(false);

    pipeline.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(overview.getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement).toBe(overview);
    expect(node("profile-panel-overview").hidden).toBe(false);

    pipeline.focus();
    pipeline.dispatchEvent(new KeyboardEvent("keydown", { key: "Home", bubbles: true }));
    expect(overview.getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement).toBe(overview);

    overview.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true }));
    expect(pipeline.getAttribute("aria-selected")).toBe("true");
    expect(document.activeElement).toBe(pipeline);
  });

  it("renders the overview, posts format and settings from the API detail", async () => {
    const posts = summary({
      id: "profile_2",
      canonical_id: "profile_2",
      legacy_id: "psychology/profile_2",
      category: "psychology",
      name: "profile_2",
      niche: "psychology",
      title: "Психология",
      summary: "Посты о мышлении",
      profile_type: "posts",
      method: "programmatic",
      outputs: ["photo"],
      stock: 3,
      target: 10,
      mode: "auto",
      preview_url: "/api/v1/content/profiles/profile_2/preview",
    });
    await openDetail(
      {
        profiles: [summary(), posts],
        details: {
          profile_1: detailFor(),
          profile_2: detailFor(posts, {
            stages: [
              stage({ id: "post", name: "Сборка поста", flow: "post_flow", producer: "card" }),
            ],
          }),
        },
      },
      "profile_2",
    );

    expect(node("profile-view-title").textContent).toBe("Профиль 2");
    expect(node("profile-overview-description").textContent).toBe("Посты о мышлении");
    expect(node("profile-overview-pipeline").textContent).toContain("Сборка поста");
    expect(node("profile-overview-pipeline").textContent).toContain("post_flow");
    const params = node("profile-overview-params");
    expect(params.textContent).toContain("Тип (profile_type)");
    expect(params.textContent).toContain("Посты");
    expect(params.textContent).toContain("Способ (method)");
    expect(params.textContent).toContain("Программная");
    expect(params.textContent).toContain("Язык (language)");
    expect(params.textContent).toContain("Русский");
    expect(params.textContent).toContain("Авто (auto)");
    expect(params.textContent).toContain("RTX 4090");
    expect(params.textContent).toContain("generated");

    const format = node("profile-overview-format");
    expect(format.hidden).toBe(false);
    expect(format.textContent).toContain("обложка + подпись");
    expect(format.textContent).toContain("только картинка");
    expect(format.textContent).toContain("текст отдельно");
  });

  it("hides the posts format section for shorts", async () => {
    await openDetail({ details: { profile_1: detailFor() } });
    expect(node("profile-overview-format").hidden).toBe(true);
    expect(
      node("profile-overview-format").closest(".overview-section")?.hasAttribute("hidden"),
    ).toBe(true);
  });

  it("shows the YouTube Kit copy block only when the API provides a link", async () => {
    const linked = detailFor(
      {
        id: "profile_2",
        canonical_id: "profile_2",
        legacy_id: "dating/profile_2",
        name: "profile_2",
        title: "Ссылка",
        preview_url: "/api/v1/content/profiles/profile_2/preview",
      },
      { youtube_kit: { link: "https://kit.example/card/profile_2" } },
    );
    mockFetch(
      profileHandler({
        profiles: [
          summary(),
          summary({
            id: "profile_2",
            canonical_id: "profile_2",
            legacy_id: "dating/profile_2",
            name: "profile_2",
            title: "Ссылка",
            preview_url: "/api/v1/content/profiles/profile_2/preview",
          }),
        ],
        details: { profile_1: detailFor(), profile_2: linked },
      }),
    );
    const view = createProfilesView();
    await view.load();

    openButton("profile_1").click();
    await flush();
    await flush();
    expect(node("profile-kit").hidden).toBe(true);
    expect(node("profile-kit").textContent).toBe("");

    const writeText = vi.fn<(text: string) => Promise<void>>(() => Promise.resolve());
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    view.close();
    openButton("profile_2").click();
    await flush();
    await flush();

    expect(node("profile-kit").hidden).toBe(false);
    expect(node("profile-kit-url").textContent).toBe("https://kit.example/card/profile_2");
    const copy = node<HTMLButtonElement>("profile-kit-copy");
    copy.click();
    await flush();
    expect(writeText).toHaveBeenCalledWith("https://kit.example/card/profile_2");
    expect(node("profile-kit-status").textContent).toBe("Скопировано.");
  });

  it("toggles the detail mode and resets the guard", async () => {
    const guarded = detailFor({ mode: "manual", trip_reason: "Слишком много ошибок" });
    const fetched = mockFetch(profileHandler({ details: { profile_1: guarded } }));
    const view = createProfilesView();
    await view.load();
    openButton("profile_1").click();
    await flush();
    await flush();

    const refill = node<HTMLButtonElement>("profile-view-refill");
    expect(refill.textContent).toBe("Пауза");
    expect(refill.getAttribute("aria-label")).toBe("Включить авто profile_1");
    expect(node("profile-trip").hidden).toBe(false);
    expect(node("profile-trip-reason").textContent).toBe("Слишком много ошибок");

    refill.click();
    await flush();
    const put = fetched.calls().find((call) => call.init?.method === "PUT");
    expect(put?.url).toBe("/api/v1/production/profiles/profile_1/mode");
    expect(bodyOf(put?.init)).toEqual({ mode: "auto" });
    expect(refill.textContent).toBe("Авто");
    expect(refill.getAttribute("aria-label")).toBe("Поставить на паузу profile_1");

    node<HTMLButtonElement>("profile-trip-reset").click();
    await flush();
    const reset = fetched.calls().find((call) => call.init?.method === "POST");
    expect(reset?.url).toBe("/api/v1/production/profiles/profile_1/reset");
    expect(node("profile-trip").hidden).toBe(true);
  });

  it("shows the profile missing error for an unknown profile", async () => {
    mockFetch(
      profileHandler({
        profiles: [],
        detailErrors: { profile_999: { status: 404, body: { detail: "profile not found" } } },
      }),
    );
    const view = createProfilesView();
    await view.load();

    await view.open("profile_999");

    expect(node("profile-view").hidden).toBe(false);
    expect(node("profile-view-title").textContent).toBe("profile_999");
    expect(node("profile-view-message").hidden).toBe(false);
    expect(node("profile-view-message").textContent).toBe(MESSAGES.profileMissing);
    expect(node("profile-view-message").textContent).not.toBe(MESSAGES.archiveGone);
    expect(node("profile-tabs").hidden).toBe(true);
  });
});

describe("profile prompts", () => {
  it("renders read-only roles, rotation, card switching and copy", async () => {
    await openDetail({ details: { profile_1: detailFor() } });
    node<HTMLButtonElement>("profile-tab-prompts").click();
    const container = node("profile-prompts");

    expect(container.querySelectorAll("textarea")).toHaveLength(0);
    expect(container.querySelectorAll("input")).toHaveLength(0);
    expect(container.textContent).toContain("Текст");
    expect(container.textContent).toContain("Ротация: по кругу");
    expect(container.textContent).toContain("Следующая: c02");
    expect(container.textContent).toContain("Роль image пуста");
    expect(container.textContent).toContain("Jade");
    expect(container.textContent).toContain("Негативный промпт");
    expect(container.textContent).not.toContain("Сцена: {age}");
    expect(container.textContent).toContain("Настройки текста");
    expect(container.textContent).toContain("writer-model");
    expect(container.textContent).toContain("Reasoning effort писателя (writer_reasoning_effort)");
    expect(container.textContent).toContain("max");
    expect(container.textContent).toContain("title_window");
    expect(container.textContent).toContain("25");
    const topics = container.querySelector<HTMLElement>('[data-section="topics"]');
    expect(topics?.textContent).toContain("Первая тема");
    expect(topics?.textContent).toContain("использовано: 2");
    expect(topics?.textContent).toContain("активна: да");
    expect(topics?.textContent).toContain("Старая тема");
    expect(topics?.textContent).toContain("активна: нет");

    const textRole = container.querySelector<HTMLElement>('[data-role="text"]');
    expect(textRole).not.toBeNull();
    const buttons = Array.from(
      textRole?.querySelectorAll<HTMLButtonElement>(".prompt-card-option") ?? [],
    );
    expect(buttons.map((button) => button.textContent)).toEqual(["Карточка 1", "Карточка 2"]);
    expect(textRole?.querySelector(".prompt-body")?.textContent).toBe("Текст первой карточки");
    expect(buttons[0]?.getAttribute("aria-pressed")).toBe("true");

    buttons[1]?.click();
    expect(buttons[1]?.getAttribute("aria-pressed")).toBe("true");
    expect(buttons[0]?.getAttribute("aria-pressed")).toBe("false");
    expect(textRole?.querySelector(".prompt-body")?.textContent).toBe("Текст второй карточки");

    const writeText = vi.fn<(text: string) => Promise<void>>(() => Promise.resolve());
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    textRole?.querySelector<HTMLButtonElement>(".copy-button")?.click();
    await flush();
    expect(writeText).toHaveBeenCalledWith("Текст второй карточки");
    expect(textRole?.querySelector(".copy-status")?.textContent).toBe("Скопировано.");
  });

  it("falls back to legacy prompt files read-only when roles are empty", async () => {
    await openDetail({
      details: { profile_1: detailFor() },
      prompts: libraryPrompts({ roles: {}, modifiers: [] }),
    });
    node<HTMLButtonElement>("profile-tab-prompts").click();
    const container = node("profile-prompts");
    expect(container.querySelectorAll("textarea")).toHaveLength(0);
    expect(container.textContent).toContain("prompt_template.txt");
    expect(container.textContent).toContain("Сцена: {age}");
    expect(container.textContent).toContain("Женщина 30 лет");
    expect(container.textContent).toContain("Голос: спокойный");
  });

  it("shows a prompts loading error without losing the detail", async () => {
    await openDetail({
      details: { profile_1: detailFor() },
      promptsErrors: { profile_1: { status: 500, body: { detail: "prompt read failed" } } },
    });
    node<HTMLButtonElement>("profile-tab-prompts").click();
    expect(node("profile-prompts-message").hidden).toBe(false);
    expect(node("profile-prompts-message").textContent).toBe("prompt read failed");
    expect(node("profile-prompts").children).toHaveLength(0);
    expect(node("profile-view-title").textContent).toBe("Профиль 1");
  });
});

describe("profile pipeline", () => {
  it("renders stages and checks from the API including an unknown new check", async () => {
    const customDetail = detailFor(
      {},
      {
        stages: [
          stage({
            id: "audio_master",
            block: "audio_master",
            step: "audio",
            name: "Аудиомастеринг",
            description: "Новый этап из API",
            flow: "audio_master_flow",
            producer: "audio_producer",
            producers: ["audio_producer"],
            mode: "auto",
            rules: ["Сохранить громкость"],
            prompts: ["audio_prompt"],
            prompt_links: ["prompt:audio"],
            settings: { bitrate: 192 },
            producer_metadata: {
              id: "audio_producer",
              name: "Audio Producer",
              description: "Мастеринг звука",
              rules: ["Без клиппинга"],
              prompts: ["audio_prompt"],
            },
            checks: [
              check(),
              check({
                id: "face_gate_v2",
                name: "Новая проверка лица",
                description: "Проверяет лицо на кадре",
                rules: ["Одно лицо в кадре"],
                thresholds: { min_score: 0.8 },
                prompt_links: ["qa:face"],
                questions: { q1: "Есть ли лицо?" },
                floors: { main: 80 },
                pass_score: 85,
                reasoning_effort: "high",
                future_extra: { enabled: true },
              }),
            ],
          }),
        ],
      },
    );
    await openDetail({ details: { profile_1: customDetail } });
    node<HTMLButtonElement>("profile-tab-pipeline").click();
    const container = node("profile-pipeline");

    const stageArticle = container.querySelector<HTMLElement>('[data-stage-id="audio_master"]');
    expect(stageArticle).not.toBeNull();
    expect(stageArticle?.textContent).toContain("Аудиомастеринг");
    expect(stageArticle?.textContent).toContain("Новый этап из API");
    expect(stageArticle?.textContent).toContain("audio_master_flow");
    expect(stageArticle?.textContent).toContain("audio_producer");
    expect(stageArticle?.textContent).toContain("Авто (auto)");
    expect(stageArticle?.textContent).toContain("Сохранить громкость");
    expect(stageArticle?.textContent).toContain("prompt:audio");
    expect(stageArticle?.textContent).toContain("bitrate");
    expect(stageArticle?.textContent).toContain("Audio Producer — Мастеринг звука");
    expect(stageArticle?.textContent).toContain("Без клиппинга");
    expect(stageArticle?.textContent).toContain("MP4");
    expect(stageArticle?.textContent).toContain("Длительность не меньше нормы");

    const checkNode = stageArticle?.querySelector<HTMLDetailsElement>(
      '[data-check-id="face_gate_v2"]',
    );
    expect(checkNode).not.toBeNull();
    expect(checkNode?.open).toBe(true);
    expect(checkNode?.querySelector(".pipeline-check-name")?.textContent).toBe(
      "Новая проверка лица",
    );
    expect(checkNode?.textContent).toContain("Проверяет лицо на кадре");
    expect(checkNode?.textContent).toContain("Одно лицо в кадре");
    expect(checkNode?.textContent).toContain("min_score");
    expect(checkNode?.textContent).toContain("0.8");
    expect(checkNode?.textContent).toContain("questions");
    expect(checkNode?.textContent).toContain("Есть ли лицо?");
    expect(checkNode?.textContent).toContain("floors");
    expect(checkNode?.textContent).toContain("pass_score");
    expect(checkNode?.textContent).toContain("85");
    expect(checkNode?.textContent).toContain("future_extra");
    expect(checkNode?.textContent).toContain("Reasoning effort");
    expect(checkNode?.textContent).toContain("high");
  });
});

describe("profile preview and navigation", () => {
  it("shows only the current profile preview, opens the lightbox and clears on missing preview", async () => {
    const second = summary({
      id: "profile_2",
      canonical_id: "profile_2",
      legacy_id: "dating/profile_2",
      name: "profile_2",
      title: "Без превью",
      preview_url: "",
    });
    const secondDetail = detailFor(second, { preview_url: "" });
    mockFetch(
      profileHandler({
        profiles: [summary(), second],
        details: { profile_1: detailFor(), profile_2: secondDetail },
      }),
    );
    const view = createProfilesView();
    await view.load();

    openButton("profile_1").click();
    await flush();
    await flush();
    const image = previewImage();
    expect(image.getAttribute("src")).toBe("/api/v1/content/profiles/profile_1/preview");
    expect(node<HTMLButtonElement>("profile-preview").disabled).toBe(true);
    image.dispatchEvent(new Event("load"));
    expect(node<HTMLButtonElement>("profile-preview").disabled).toBe(false);
    expect(image.hidden).toBe(false);
    expect(node("profile-preview-fallback").hidden).toBe(true);

    node<HTMLButtonElement>("profile-preview").click();
    expect(node("profile-lightbox").hasAttribute("open")).toBe(true);
    expect(lightboxImage().getAttribute("src")).toBe("/api/v1/content/profiles/profile_1/preview");
    node<HTMLButtonElement>("profile-lightbox-close").click();
    expect(node("profile-lightbox").hasAttribute("open")).toBe(false);

    node<HTMLButtonElement>("profile-back").click();
    openButton("profile_2").click();
    await flush();
    await flush();
    expect(image.hasAttribute("src")).toBe(false);
    expect(image.hidden).toBe(true);
    expect(node("profile-preview-fallback").hidden).toBe(false);
    expect(node("profile-preview-fallback").textContent).toBe("Нет превью");
    expect(node<HTMLButtonElement>("profile-preview").disabled).toBe(true);
  });

  it("reports a broken preview and restores focus on back", async () => {
    const fetched = mockFetch(profileHandler({ details: { profile_1: detailFor() } }));
    const view = createProfilesView();
    await view.load();
    const trigger = openButton("profile_1");
    trigger.focus();
    trigger.click();
    await flush();
    await flush();

    previewImage().dispatchEvent(new Event("error"));
    expect(previewImage().hidden).toBe(true);
    expect(previewImage().hasAttribute("src")).toBe(false);
    expect(node("profile-preview-fallback").hidden).toBe(false);
    expect(node<HTMLButtonElement>("profile-preview").disabled).toBe(true);

    node<HTMLButtonElement>("profile-back").click();
    expect(node("profile-view").hidden).toBe(true);
    expect(node("profiles-list-view").hidden).toBe(false);
    expect(document.activeElement).toBe(trigger);
    expect(fetched.calls().some((call) => call.url.includes("/preview"))).toBe(false);
  });
});
