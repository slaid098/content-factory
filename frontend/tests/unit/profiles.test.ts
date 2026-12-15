import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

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
    id: "dating/profile_1",
    category: "dating",
    name: "profile_1",
    language: "ru",
    language_label: "Русский",
    niche: "dating",
    title: "Знакомства",
    summary: "Профиль для знакомств",
    width: 544,
    height: 960,
    audio: true,
    profile_type: "shorts",
    method: "generation",
    pipeline: ["generation", "text", "assembly"],
    outputs: ["video"],
    stock: 8,
    target: 20,
    refill_at: 5,
    mode: "manual",
    trip_reason: null,
    preview_url: "/api/v1/content/profiles/dating/profile_1/preview",
    last_run: null,
    ...overrides,
  };
}

function detail(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    ...summary(overrides),
    production: [
      {
        producer: "vast",
        type: "video",
        checks: [
          { name: "clef", stage: "source" },
          { name: "mp4", stage: "final" },
        ],
      },
    ],
    settings: {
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
    },
  };
}

function prompts(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    template: { filename: "prompt_template.txt", text: "Сцена: {age}" },
    cards: [
      {
        id: "c01",
        values: {
          id: "c01",
          age: 30,
          hair_color_text: "dark brown",
          place: "cafe",
          season: "summer",
          pose_text: "standing",
        },
        prompt: "Женщина 30 лет",
        overridden: false,
      },
    ],
    photo: { filename: "text_prompt.txt", text: "Голос: спокойный" },
    ...overrides,
  };
}

interface RouteOverride {
  detail?: unknown;
  prompts?: unknown;
  detailStatus?: number;
  promptsStatus?: number;
}

interface HandlerOverrides {
  detail?: unknown;
  prompts?: unknown;
  profiles?: unknown[];
  total?: number;
  routes?: Record<string, RouteOverride>;
}

function handler(overrides: HandlerOverrides = {}): FetchHandler {
  return (input, init) => {
    const url = String(input);
    const path = url.split("?")[0] ?? url;
    const method = init?.method ?? "GET";
    if (path === "/api/v1/content/profiles" && method === "GET") {
      return jsonResponse({
        profiles: overrides.profiles ?? [summary()],
        languages: [
          { code: "de", label: "Немецкий" },
          { code: "ru", label: "Русский" },
        ],
        niches: ["dating", "general"],
        total: overrides.total ?? (overrides.profiles ?? [summary()]).length,
      });
    }
    if (path === "/api/v1/content/profiles/dating/profile_1" && method === "GET") {
      return jsonResponse(overrides.detail ?? detail());
    }
    if (path === "/api/v1/content/profiles/dating/profile_1/prompts" && method === "GET") {
      return jsonResponse(overrides.prompts ?? prompts());
    }
    if (path.startsWith("/api/v1/content/profiles/") && method === "GET") {
      const parts = path.slice("/api/v1/content/profiles/".length).split("/");
      if (parts.length === 2 || (parts.length === 3 && parts[2] === "prompts")) {
        const category = decodeURIComponent(parts[0] ?? "");
        const name = decodeURIComponent(parts[1] ?? "");
        const route = overrides.routes?.[`${category}/${name}`];
        if (route) {
          const isPrompts = parts.length === 3;
          const status = (isPrompts ? route.promptsStatus : route.detailStatus) ?? 200;
          const body = isPrompts ? route.prompts : route.detail;
          if (status !== 200) {
            return jsonResponse(body ?? { detail: "profile not found" }, status);
          }
          return jsonResponse(body ?? (isPrompts ? prompts() : detail()));
        }
      }
    }
    if (url.endsWith("/prompts/template") && method === "PUT") {
      return jsonResponse({ filename: "prompt_template.txt", text: bodyOf(init).text });
    }
    if (url.endsWith("/prompts/cards/c01") && method === "PUT") {
      const text = String(bodyOf(init).text ?? "");
      const overridden = text.trim() !== "";
      return jsonResponse({
        id: "c01",
        prompt: overridden ? text : "Женщина 30 лет",
        overridden,
      });
    }
    if (url.endsWith("/prompts/text") && method === "PUT") {
      return jsonResponse({ filename: "text_prompt.txt", text: bodyOf(init).text });
    }
    if (path === "/api/v1/production/profiles/dating/profile_1/mode" && method === "PUT") {
      return jsonResponse({
        steps: [
          {
            profile_id: "dating/profile_1",
            step: "generation",
            mode: String(bodyOf(init).mode ?? "manual"),
          },
        ],
      });
    }
    throw new Error(`unexpected ${method} ${url}`);
  };
}

async function loadView(): Promise<ReturnType<typeof createProfilesView>> {
  const view = createProfilesView();
  await view.load();
  return view;
}

async function openProfile(): Promise<ReturnType<typeof createProfilesView>> {
  const view = await loadView();
  const button = gear();
  button.focus();
  button.click();
  await flush();
  await flush();
  return view;
}

function gear(): HTMLButtonElement {
  const found = node("profiles-list").querySelector<HTMLButtonElement>(".profile-open");
  if (!found) {
    throw new Error("gear button missing");
  }
  return found;
}

function gearFor(id: string): HTMLButtonElement {
  const found = node("profiles-list").querySelector<HTMLButtonElement>(
    `.profile-open[aria-label="Открыть профиль ${id}"]`,
  );
  if (!found) {
    throw new Error(`gear button missing for ${id}`);
  }
  return found;
}

function previewImage(): HTMLImageElement {
  return node<HTMLImageElement>("profile-preview-image");
}

function lightboxImage(): HTMLImageElement {
  return node<HTMLImageElement>("profile-lightbox-image");
}

function dispatchPreviewLoad(): void {
  previewImage().dispatchEvent(new Event("load"));
}

function dispatchPreviewError(): void {
  previewImage().dispatchEvent(new Event("error"));
}

async function openProfileById(id: string): Promise<void> {
  gearFor(id).click();
  await flush();
  await flush();
}

interface TwoProfilesOptions {
  psychologyDetailStatus?: number;
  psychologyDetail?: unknown;
  psychologyPromptsStatus?: number;
}

function twoProfilesHandler(options: TwoProfilesOptions = {}): FetchHandler {
  const datingSummary = summary();
  const psychologySummary = summary({
    id: "psychology/profile_9",
    category: "psychology",
    name: "profile_9",
    niche: "psychology",
    preview_url: "/api/v1/content/profiles/psychology/profile_9/preview",
  });
  const psychologyDetail = detail({
    id: "psychology/profile_9",
    category: "psychology",
    name: "profile_9",
    niche: "psychology",
    preview_url: "/api/v1/content/profiles/psychology/profile_9/preview",
  });
  const detailFailed =
    options.psychologyDetailStatus !== undefined && options.psychologyDetailStatus !== 200;
  return handler({
    profiles: [datingSummary, psychologySummary],
    routes: {
      "psychology/profile_9": {
        detail: detailFailed
          ? (options.psychologyDetail ?? { detail: "profile not found" })
          : (options.psychologyDetail ?? psychologyDetail),
        prompts: prompts(),
        detailStatus: options.psychologyDetailStatus,
        promptsStatus: options.psychologyPromptsStatus,
      },
    },
  });
}

function refillButton(): HTMLButtonElement {
  const found = node("profiles-list").querySelector<HTMLButtonElement>(".profile-refill");
  if (!found) {
    throw new Error("refill button missing");
  }
  return found;
}

function templateTextarea(): HTMLTextAreaElement {
  const found = node("profile-video").querySelector<HTMLTextAreaElement>(".prompt-text");
  if (!found) {
    throw new Error("template textarea missing");
  }
  return found;
}

function cardBlock(): HTMLElement {
  const found = node("profile-video").querySelector<HTMLElement>(".prompt-card");
  if (!found) {
    throw new Error("card block missing");
  }
  return found;
}

function cardTextarea(): HTMLTextAreaElement {
  const found = cardBlock().querySelector<HTMLTextAreaElement>(".prompt-text");
  if (!found) {
    throw new Error("card textarea missing");
  }
  return found;
}

function chipTexts(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll<HTMLElement>(".pipeline-chip"), (chip) => {
    return chip.textContent ?? "";
  });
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

describe("createProfilesView", () => {
  it("renders rows without previews and with source flags and counters", async () => {
    mockFetch(handler());

    await loadView();

    const row = node("profiles-list").querySelector(".profile-row");
    expect(row).not.toBeNull();
    expect(row?.textContent).toContain("dating/profile_1");
    const badges = row?.querySelectorAll(".profile-row-badges .badge") ?? [];
    expect(Array.from(badges, (badge) => badge.textContent)).toEqual([
      "шортсы",
      "генерация",
      "Русский",
      "dating",
    ]);
    expect(row?.querySelector(".profile-title")?.textContent).toBe("Знакомства");
    expect(row?.querySelector(".profile-summary")?.textContent).toBe("Профиль для знакомств");
    expect(row?.textContent).toContain("музыка");
    expect(row?.textContent).toContain("544×960");
    expect(row?.querySelector<HTMLElement>(".profile-counts")?.title).toBe("Видео");
    expect(row?.textContent).not.toContain("фото");
    expect(row?.textContent).toContain("8 / 20");
    expect(row?.querySelector(".profile-preview")).toBeNull();
    expect(refillButton().getAttribute("aria-label")).toBe("Включить авто dating/profile_1");
    expect(gear().getAttribute("aria-label")).toBe("Открыть профиль dating/profile_1");
  });

  it("fills the filter selects from the response and shows the visible and total counts", async () => {
    mockFetch(handler({ total: 5 }));

    await loadView();

    const language = node<HTMLSelectElement>("profiles-language-filter");
    expect(Array.from(language.options, (option) => option.value)).toEqual(["", "de", "ru"]);
    expect(Array.from(language.options, (option) => option.textContent)).toEqual([
      "Все языки",
      "Немецкий",
      "Русский",
    ]);
    const niche = node<HTMLSelectElement>("profiles-niche-filter");
    expect(Array.from(niche.options, (option) => option.value)).toEqual(["", "dating", "general"]);
    expect(Array.from(niche.options, (option) => option.textContent)).toEqual([
      "Все тематики",
      "dating",
      "general",
    ]);
    expect(node("profiles-count").textContent).toBe("1 из 5");
  });

  it("requests the list with the selected language and niche together", async () => {
    const fetched = mockFetch(handler());
    await loadView();
    const language = node<HTMLSelectElement>("profiles-language-filter");
    const niche = node<HTMLSelectElement>("profiles-niche-filter");

    language.value = "de";
    language.dispatchEvent(new Event("change", { bubbles: true }));
    await flush();

    expect(fetched.calls().at(-1)?.url).toBe("/api/v1/content/profiles?language=de");
    expect(language.value).toBe("de");

    niche.value = "dating";
    niche.dispatchEvent(new Event("change", { bubbles: true }));
    await flush();

    expect(fetched.calls().at(-1)?.url).toBe("/api/v1/content/profiles?language=de&niche=dating");
    expect(language.value).toBe("de");
    expect(niche.value).toBe("dating");
  });

  it("disables the filters while a filtered request runs and shows an empty result", async () => {
    const pending = deferred<Response>();
    let calls = 0;
    mockFetch((input, init) => {
      if (String(input).startsWith("/api/v1/content/profiles")) {
        calls += 1;
        if (calls > 1) {
          return pending.promise;
        }
      }
      return handler()(input, init);
    });
    await loadView();
    const language = node<HTMLSelectElement>("profiles-language-filter");
    const niche = node<HTMLSelectElement>("profiles-niche-filter");

    language.value = "de";
    language.dispatchEvent(new Event("change", { bubbles: true }));
    await flush();

    expect(language.disabled).toBe(true);
    expect(niche.disabled).toBe(true);

    pending.resolve(
      jsonResponse({
        profiles: [],
        languages: [
          { code: "de", label: "Немецкий" },
          { code: "ru", label: "Русский" },
        ],
        niches: ["dating", "general"],
        total: 2,
      }),
    );
    await flush();

    expect(language.disabled).toBe(false);
    expect(niche.disabled).toBe(false);
    expect(node("profiles-count").textContent).toBe("0 из 2");
    expect(node("profiles-list").hidden).toBe(true);
    expect(node("profiles-empty").hidden).toBe(false);
  });

  it("drops a filter that disappeared from the response and reloads without it", async () => {
    const fetched = mockFetch((input, init) => {
      if (String(input) === "/api/v1/content/profiles?language=de") {
        return jsonResponse({
          profiles: [],
          languages: [{ code: "ru", label: "Русский" }],
          niches: ["dating"],
          total: 1,
        });
      }
      return handler()(input, init);
    });
    await loadView();
    const language = node<HTMLSelectElement>("profiles-language-filter");

    language.value = "de";
    language.dispatchEvent(new Event("change", { bubbles: true }));
    await flush();

    expect(fetched.calls().map((call) => call.url)).toEqual([
      "/api/v1/content/profiles",
      "/api/v1/content/profiles?language=de",
      "/api/v1/content/profiles",
    ]);
    expect(language.value).toBe("");
    expect(node("profiles-count").textContent).toBe("1 из 1");
  });

  it("shows «Без названия» and no summary block for empty profile text", async () => {
    mockFetch(handler({ profiles: [summary({ title: null, summary: null })] }));

    await loadView();

    const row = node("profiles-list").querySelector(".profile-row");
    expect(row?.querySelector(".profile-title")?.textContent).toBe("Без названия");
    expect(row?.querySelector(".profile-summary")).toBeNull();
  });

  it("switches the profile mode from the list, disables the button while saving and reports the result", async () => {
    const pending = deferred<Response>();
    const fetched = mockFetch((input, init) => {
      if (init?.method === "PUT") {
        return pending.promise;
      }
      return handler()(input, init);
    });

    await loadView();
    refillButton().click();
    await flush();

    const put = fetched.calls().find((call) => call.init?.method === "PUT");
    expect(put?.url).toBe("/api/v1/production/profiles/dating/profile_1/mode");
    expect(bodyOf(put?.init)).toEqual({ mode: "auto" });
    expect(refillButton().disabled).toBe(true);

    pending.resolve(jsonResponse({ steps: [{ mode: "auto" }] }));
    await flush();

    expect(refillButton().disabled).toBe(false);
    expect(refillButton().getAttribute("aria-label")).toBe("Поставить на паузу dating/profile_1");
  });

  it("keeps a refill error visible inline", async () => {
    mockFetch((input, init) =>
      init?.method === "PUT"
        ? jsonResponse({ detail: "настройки недоступны" }, 500)
        : handler()(input, init),
    );

    await loadView();
    refillButton().click();
    await flush();

    const status = node("profiles-list").querySelector<HTMLElement>(".profile-row-status");
    expect(status?.textContent).toBe("настройки недоступны");
    expect(status?.classList.contains("is-error")).toBe(true);
    expect(refillButton().disabled).toBe(false);
  });

  it("opens the detail with meta, output tabs and the recipe chips", async () => {
    mockFetch(handler());

    await openProfile();

    expect(node("profiles-list-view").hidden).toBe(true);
    expect(node("profile-view").hidden).toBe(false);
    expect(node("profile-view-title").textContent).toBe("dating/profile_1");
    expect(node("profile-view-name").textContent).toBe("Знакомства");
    expect(node<HTMLElement>("profile-view-name").hidden).toBe(false);
    expect(node("profile-view-summary").textContent).toBe("Профиль для знакомств");
    expect(node<HTMLElement>("profile-view-summary").hidden).toBe(false);
    expect(node("profile-view-meta").textContent).toBe(
      "шортсы · генерация · Русский · dating · 544×960 · видео",
    );
    expect(node("profile-tab-shorts").textContent).toBe("Шортсы · 8");
    expect(node<HTMLElement>("profile-tab-posts").hidden).toBe(true);
    expect(node("profile-tab-settings").textContent).toBe("Настройки");
    expect(node("profile-panel-shorts").hidden).toBe(false);
    expect(chipTexts(node("profile-video"))).toEqual([
      "vast",
      "проверка кадров",
      "текст + музыка",
      "проверка mp4",
      "сток",
    ]);
    expect(cardBlock().querySelector(".prompt-card-values")?.textContent).toBe(
      "возраст: 30 · волосы: dark brown · место: cafe · сезон: summer · pose_text=standing",
    );
  });

  it("shows only the internal steps present in the pipeline", async () => {
    mockFetch(
      handler({
        detail: {
          ...detail(),
          pipeline: ["generation", "assembly"],
        },
      }),
    );

    await openProfile();

    expect(chipTexts(node("profile-video"))).toEqual([
      "vast",
      "проверка кадров",
      "музыка",
      "проверка mp4",
      "сток",
    ]);
  });

  it("shows unknown checks and producers without inventing internal steps", async () => {
    mockFetch(
      handler({
        detail: {
          ...detail(),
          production: [
            {
              producer: "custom",
              type: "video",
              checks: [{ name: "custom-check", stage: "source" }],
            },
          ],
        },
      }),
    );

    await openProfile();

    expect(chipTexts(node("profile-video"))).toEqual(["custom", "custom-check", "сток"]);
  });

  it("switches the profile mode from the header and syncs the list row", async () => {
    const fetched = mockFetch(handler());
    await openProfile();
    const button = node<HTMLButtonElement>("profile-view-refill");

    expect(button.getAttribute("aria-label")).toBe("Включить авто dating/profile_1");
    button.click();
    await flush();

    const put = fetched.calls().find((call) => call.init?.method === "PUT");
    expect(put?.url).toBe("/api/v1/production/profiles/dating/profile_1/mode");
    expect(bodyOf(put?.init)).toEqual({ mode: "auto" });
    expect(node<HTMLButtonElement>("profile-view-refill").getAttribute("aria-label")).toBe(
      "Поставить на паузу dating/profile_1",
    );
    expect(node("profiles-list").querySelector(".profile-refill")?.getAttribute("aria-label")).toBe(
      "Поставить на паузу dating/profile_1",
    );
  });

  it("shows the trip reason and returns every pipeline step to auto", async () => {
    const fetched = mockFetch((input, init) => {
      if (init?.method === "POST") {
        return jsonResponse({
          steps: ["generation", "text", "assembly"].map((step) => ({
            profile_id: "dating/profile_1",
            step,
            mode: "auto",
            target: 20,
            refill_at: 5,
            limit: 1,
            error_streak: 0,
            idle_ticks: 0,
            tripped_at: null,
            trip_reason: null,
            last_success_at: null,
          })),
        });
      }
      return handler({ detail: detail({ trip_reason: "ошибок подряд: 3 (порог 3)" }) })(
        input,
        init,
      );
    });
    await openProfile();

    expect(node<HTMLElement>("profile-trip").hidden).toBe(false);
    expect(node("profile-trip-reason").textContent).toBe("ошибок подряд: 3 (порог 3)");

    node<HTMLButtonElement>("profile-trip-reset").click();
    await flush();

    const reset = fetched.calls().find((call) => call.init?.method === "POST");
    expect(reset?.url).toBe("/api/v1/production/profiles/dating/profile_1/reset");
    expect(node<HTMLElement>("profile-trip").hidden).toBe(true);
    expect(node("profile-settings-composition").textContent).toContain("Авто");
  });

  it("autosaves the template after 500 ms", async () => {
    vi.useFakeTimers();
    const fetched = mockFetch(handler());
    await openProfile();

    const textarea = templateTextarea();
    textarea.value = "Новый шаблон";
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
    await vi.advanceTimersByTimeAsync(499);
    expect(fetched.calls().some((call) => call.init?.method === "PUT")).toBe(false);

    await vi.advanceTimersByTimeAsync(1);
    await flush();

    const put = fetched.calls().find((call) => call.url.endsWith("/prompts/template"));
    expect(put?.init?.method).toBe("PUT");
    expect(bodyOf(put?.init)).toEqual({ text: "Новый шаблон" });
    expect(node("profile-video").querySelector(".prompt-status")?.textContent).toBe("Сохранено.");
  });

  it("saves a card override and resets it when the text is cleared", async () => {
    vi.useFakeTimers();
    const fetched = mockFetch(handler());
    await openProfile();

    const textarea = cardTextarea();
    textarea.value = "Мой промт";
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
    await vi.advanceTimersByTimeAsync(500);
    await flush();

    const override = fetched.calls().find((call) => call.url.endsWith("/prompts/cards/c01"));
    expect(bodyOf(override?.init)).toEqual({ text: "Мой промт" });
    expect(cardBlock().textContent).toContain("Свой промт");

    textarea.value = "   ";
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
    await vi.advanceTimersByTimeAsync(500);
    await flush();

    const reset = fetched
      .calls()
      .filter((call) => call.url.endsWith("/prompts/cards/c01"))
      .at(-1);
    expect(bodyOf(reset?.init)).toEqual({ text: "   " });
    expect(textarea.value).toBe("Женщина 30 лет");
    expect(cardBlock().textContent).toContain("Из шаблона");
  });

  it("saves the text prompt from the video tab", async () => {
    vi.useFakeTimers();
    const fetched = mockFetch(handler());
    await openProfile();

    const textarea = node("profile-video").querySelector<HTMLTextAreaElement>(
      ".prompt-photo .prompt-text",
    );
    expect(textarea?.value).toBe("Голос: спокойный");

    if (!textarea) {
      throw new Error("text textarea missing");
    }
    textarea.value = "Новый голос";
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
    await vi.advanceTimersByTimeAsync(500);
    await flush();

    const put = fetched.calls().find((call) => call.url.endsWith("/prompts/text"));
    expect(bodyOf(put?.init)).toEqual({ text: "Новый голос" });
  });

  it("shows that a profile without a text prompt has no editor", async () => {
    mockFetch(handler({ prompts: prompts({ photo: null }) }));

    await openProfile();

    expect(node("profile-video").textContent).toContain("Промтов нет.");
    expect(node("profile-video").querySelector(".prompt-photo textarea")).toBeNull();
  });

  it("renders the composition and settings read-only", async () => {
    const fetched = mockFetch(handler());
    await openProfile();
    node<HTMLButtonElement>("profile-tab-settings").click();

    expect(node("profile-settings-composition").textContent).toContain("шортсы");
    expect(node("profile-settings-composition").textContent).toContain("генерация");
    expect(node("profile-settings-composition").textContent).toContain(
      "генерация → текст → сборка",
    );
    expect(node("profile-settings-composition").textContent).toContain("8");
    expect(node("profile-settings-composition").textContent).toContain("20");
    expect(node("profile-settings-composition").textContent).toContain("Пауза");
    expect(node("profile-settings-video").textContent).toContain("Ширина");
    expect(node("profile-settings-video").textContent).toContain("544");
    expect(node("profile-settings-rent").textContent).toContain("RTX 4090");
    expect(node("profile-settings-text").textContent).toContain("arialbd.ttf");
    expect(node("profile-settings-delivery").textContent).toContain("generated");
    expect(node("profile-panel-settings").querySelectorAll("input, select, textarea")).toHaveLength(
      0,
    );
    expect(fetched.calls().some((call) => call.init?.method === "PATCH")).toBe(false);
  });

  it("shows cards in the photo tab of a posts profile", async () => {
    mockFetch(
      handler({
        detail: detail({
          profile_type: "posts",
          method: "programmatic",
          pipeline: ["generation", "text", "assembly"],
          outputs: ["photo"],
          production: [
            {
              producer: "card",
              type: "photo",
              checks: [{ name: "image", stage: "final" }],
            },
          ],
        }),
      }),
    );

    await openProfile();

    expect(node("profile-tab-shorts").hidden).toBe(true);
    expect(node<HTMLButtonElement>("profile-tab-posts").getAttribute("aria-pressed")).toBe("true");
    expect(node("profile-panel-shorts").hidden).toBe(true);
    expect(node("profile-panel-posts").hidden).toBe(false);
    expect(node("profile-photo").querySelector(".prompt-card")).not.toBeNull();
  });

  it("opens the lightbox, closes it on Escape and restores focus", async () => {
    mockFetch(handler());
    await openProfile();
    dispatchPreviewLoad();

    const preview = node<HTMLButtonElement>("profile-preview");
    preview.click();

    const dialog = node<HTMLDialogElement>("profile-lightbox");
    expect(dialog.open).toBe(true);
    expect(lightboxImage().getAttribute("src")).toBe(
      "/api/v1/content/profiles/dating/profile_1/preview",
    );

    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));

    expect(dialog.open).toBe(false);
    expect(document.activeElement).toBe(preview);
  });

  it("closes the lightbox from the close button and the backdrop", async () => {
    mockFetch(handler());
    await openProfile();
    dispatchPreviewLoad();
    const preview = node<HTMLButtonElement>("profile-preview");
    const dialog = node<HTMLDialogElement>("profile-lightbox");

    preview.click();
    node<HTMLButtonElement>("profile-lightbox-close").click();
    expect(dialog.open).toBe(false);

    preview.click();
    dialog.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    expect(dialog.open).toBe(false);
  });

  it("shows a preview only after load and ignores stale events after navigation", async () => {
    mockFetch(twoProfilesHandler());
    await openProfile();

    const preview = node<HTMLButtonElement>("profile-preview");
    const image = previewImage();
    const fallback = node("profile-preview-fallback");
    const dialog = node<HTMLDialogElement>("profile-lightbox");
    expect(image.hidden).toBe(true);
    expect(image.getAttribute("src")).toBe("/api/v1/content/profiles/dating/profile_1/preview");
    expect(preview.disabled).toBe(true);
    preview.click();
    expect(dialog.open).toBe(false);

    node<HTMLButtonElement>("profile-back").click();
    expect(image.hidden).toBe(true);
    expect(image.hasAttribute("src")).toBe(false);
    expect(lightboxImage().hasAttribute("src")).toBe(false);
    expect(preview.disabled).toBe(true);
    dispatchPreviewLoad();
    dispatchPreviewError();
    expect(image.hidden).toBe(true);
    expect(image.hasAttribute("src")).toBe(false);
    expect(fallback.hidden).toBe(false);

    await openProfileById("psychology/profile_9");
    expect(node("profile-view-title").textContent).toBe("psychology/profile_9");
    expect(image.hidden).toBe(true);
    expect(image.getAttribute("src")).toBe("/api/v1/content/profiles/psychology/profile_9/preview");
    expect(preview.disabled).toBe(true);
    preview.click();
    expect(dialog.open).toBe(false);

    dispatchPreviewLoad();
    expect(image.hidden).toBe(false);
    expect(fallback.hidden).toBe(true);
    expect(preview.disabled).toBe(false);
    expect(image.alt).toBe("Превью профиля psychology/profile_9");
    dispatchPreviewError();
    expect(image.hidden).toBe(false);

    preview.click();
    expect(dialog.open).toBe(true);
    expect(lightboxImage().getAttribute("src")).toBe(
      "/api/v1/content/profiles/psychology/profile_9/preview",
    );
  });

  it("hides the previous frame and clears the lightbox before the next preview loads", async () => {
    mockFetch(twoProfilesHandler());
    await openProfile();
    dispatchPreviewLoad();
    expect(previewImage().hidden).toBe(false);
    node<HTMLButtonElement>("profile-preview").click();
    expect(node<HTMLDialogElement>("profile-lightbox").open).toBe(true);

    await openProfileById("psychology/profile_9");

    const image = previewImage();
    expect(image.hidden).toBe(true);
    expect(image.getAttribute("src")).toBe("/api/v1/content/profiles/psychology/profile_9/preview");
    expect(lightboxImage().hasAttribute("src")).toBe(false);
    expect(node<HTMLDialogElement>("profile-lightbox").open).toBe(false);
    expect(node<HTMLButtonElement>("profile-preview").disabled).toBe(true);
  });

  it("shows the fallback and blocks the lightbox when the preview fails", async () => {
    mockFetch(handler());
    await openProfile();

    dispatchPreviewError();

    const image = previewImage();
    const preview = node<HTMLButtonElement>("profile-preview");
    const fallback = node("profile-preview-fallback");
    expect(image.hidden).toBe(true);
    expect(image.hasAttribute("src")).toBe(false);
    expect(fallback.hidden).toBe(false);
    expect(fallback.textContent).toBe("Нет превью");
    expect(preview.disabled).toBe(true);
    preview.click();
    expect(node<HTMLDialogElement>("profile-lightbox").open).toBe(false);
  });

  it("clears the previous frame and lightbox when the next detail request fails", async () => {
    mockFetch(twoProfilesHandler({ psychologyDetailStatus: 404 }));
    await openProfile();
    dispatchPreviewLoad();
    expect(previewImage().hidden).toBe(false);
    node<HTMLButtonElement>("profile-preview").click();
    expect(node<HTMLDialogElement>("profile-lightbox").open).toBe(true);

    await openProfileById("psychology/profile_9");

    const image = previewImage();
    expect(node("profile-view-message").textContent).toBe("Профиль не найден.");
    expect(node("profile-view-message").textContent).not.toBe("Архив уже удалён.");
    expect(image.hidden).toBe(true);
    expect(image.hasAttribute("src")).toBe(false);
    expect(lightboxImage().hasAttribute("src")).toBe(false);
    expect(node<HTMLDialogElement>("profile-lightbox").open).toBe(false);
    expect(node<HTMLButtonElement>("profile-preview").disabled).toBe(true);
    node<HTMLButtonElement>("profile-preview").click();
    expect(node<HTMLDialogElement>("profile-lightbox").open).toBe(false);
  });

  it("returns from the profile view to the list and restores the gear focus", async () => {
    mockFetch(handler());
    await openProfile();
    const trigger = gear();

    node<HTMLButtonElement>("profile-back").click();

    expect(node("profile-view").hidden).toBe(true);
    expect(node("profiles-list-view").hidden).toBe(false);
    expect(document.activeElement).toBe(trigger);
  });
});
