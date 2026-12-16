import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { MESSAGES } from "../../src/lib/http";
import {
  bodyOf,
  type FetchHandler,
  flush,
  jsonResponse,
  type MockFetch,
  mockFetch,
  node,
  resetPage,
} from "./helpers";

const NOW = new Date("2026-11-26T10:00:00Z");

interface RouteFailure {
  status: number;
  body: unknown;
}

interface ApiData {
  stock?: unknown;
  archives?: unknown;
  overview?: unknown;
  readonlyError?: RouteFailure;
  overviewError?: RouteFailure;
  profiles?: unknown;
  profileDetails?: Record<string, unknown>;
  profileErrors?: Record<string, RouteFailure>;
  prompts?: unknown;
  promptsErrors?: Record<string, RouteFailure>;
  delivery?: unknown;
  deliveryError?: RouteFailure;
}

function stockRow(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  const language = String(overrides.language ?? "ru");
  const labels: Record<string, string> = {
    de: "Немецкий",
    en: "Английский",
    ru: "Русский",
  };
  return {
    language,
    label: labels[language] ?? language.toUpperCase(),
    stock: 12,
    target: 20,
    deficit: 8,
    titled: 10,
    untitled: 2,
    video_bytes: 2 * 1024 * 1024,
    ...overrides,
  };
}

function profileRow(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  const id = String(overrides.id ?? "profile_1");
  const name = String(overrides.name ?? `profile_${id.split("_").at(-1)}`);
  return {
    id,
    canonical_id: id,
    legacy_id: `dating/${name}`,
    category: "dating",
    name,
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
    preview_url: `/api/v1/content/profiles/${id}/preview`,
    last_run: null,
    ...overrides,
  };
}

function profileDetail(row: Record<string, unknown>): Record<string, unknown> {
  return {
    ...row,
    stages: [],
    production: [],
    settings: { video: {}, rent: {}, text: {}, delivery: {} },
  };
}

function overview(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    run: { batch: 5, interval: "6h", max_duration: "45m" },
    session: { queries: 5, duration: "15m" },
    search: { max_queries: 20, scrolls: 5 },
    filter: { max: 100 },
    download: { workers: 4 },
    delivery: { max_count: 50, retention_hours: 72, retention_seconds: 259200 },
    languages: {
      ru: { code: "ru", title: "Русский", enabled: true, stock_target: 10 },
    },
    generator: { target: 20, refill_at: 5, rent_pool_size: 1, model: "gpt-test" },
    safety: { enabled: true, frames: 12, threshold: 0.5 },
    env: {
      CONTENT_FACTORY_DEVICE_GATE_ENABLED: true,
      OPENAI_API_KEY: "SUPER_SECRET_TOKEN_VALUE",
    },
    device: {
      gate_enabled: true,
      link_ttl_hours: 24,
      link_ttl_seconds: 86400,
      ttl_days: 30,
      cookie_secure: false,
    },
    steps: { generation: { mode: "manual", target: 20, refill_at: 5 } },
    step_settings: {},
    step_defaults: {},
    profile_steps: [
      { profile_id: "profile_1", step: "generation", mode: "manual", trip_reason: null },
    ],
    schedules: { generation: { schedule: "6h", active: true } },
    prefect_schedules: { generation: { schedule: "6h", active: true } },
    prefect: {
      available: true,
      status: "known",
      schedules: { generation: { schedule: "6h", active: true } },
      deployments: {},
    },
    checks: {},
    check_metadata: {},
    producers: {},
    stages: [],
    delivery_retention_hours: 72,
    device_gate_enabled: true,
    link_ttl_hours: 24,
    link_ttl_seconds: 86400,
    device_ttl_days: 30,
    device_ttl_days_value: 30,
    rent_pool_size: 1,
    safety_frames: 12,
    safety_threshold: 0.5,
    safety_nude_threshold: 0.3,
    safety_frame_attempts: 2,
    comfy_job_timeout: 1800,
    comfy_health_timeout: 600,
    ...overrides,
  };
}

const defaultStock = {
  generated_at: "2026-11-26T10:00:00Z",
  languages: [
    stockRow(),
    stockRow({ language: "en", stock: 0, target: 5, titled: 0, untitled: 0 }),
  ],
  general: [
    { language: "ru", label: "Русский", stock: 4, target: 10 },
    { language: "en", label: "Английский", stock: 0, target: 5 },
  ],
};

const defaultProfiles = {
  profiles: [
    profileRow(),
    profileRow({
      id: "profile_2",
      title: "Второй",
      stock: 2,
      target: 5,
      profile_type: "posts",
      outputs: ["photo"],
    }),
  ],
  languages: [
    { code: "ru", label: "Русский" },
    { code: "en", label: "Английский" },
  ],
  niches: ["dating"],
  total: 2,
};

const defaultPrompts = {
  template: null,
  cards: [],
  photo: null,
  roles: {},
  modifiers: [],
};

function listProfiles(body: unknown): Record<string, unknown>[] {
  if (typeof body !== "object" || body === null) {
    return [];
  }
  const profiles = (body as { profiles?: unknown }).profiles;
  return Array.isArray(profiles)
    ? profiles.filter(
        (item): item is Record<string, unknown> =>
          typeof item === "object" && item !== null && !Array.isArray(item),
      )
    : [];
}

function handler(data: ApiData = {}): FetchHandler {
  return (input, init) => {
    const url = new URL(String(input), "http://localhost");
    const path = url.pathname;
    const method = init?.method ?? "GET";
    if (path === "/api/v1/stock") {
      return jsonResponse(data.stock ?? defaultStock);
    }
    if (path === "/api/v1/content/archives" && method === "GET") {
      return jsonResponse(data.archives ?? []);
    }
    if (path === "/api/v1/content/settings/readonly" && method === "GET") {
      if (data.readonlyError) {
        return jsonResponse(data.readonlyError.body, data.readonlyError.status);
      }
      return jsonResponse(data.overview ?? overview());
    }
    if (path === "/api/v1/content/settings/overview" && method === "GET") {
      if (data.overviewError) {
        return jsonResponse(data.overviewError.body, data.overviewError.status);
      }
      return jsonResponse(data.overview ?? overview());
    }
    if (path === "/api/v1/content/profiles" && method === "GET") {
      return jsonResponse(data.profiles ?? defaultProfiles);
    }
    if (path.startsWith("/api/v1/content/profiles/") && method === "GET") {
      const rest = path
        .slice("/api/v1/content/profiles/".length)
        .split("/")
        .map(decodeURIComponent);
      const isPrompts = rest.at(-1) === "prompts";
      const id = (isPrompts ? rest.slice(0, -1) : rest).join("/");
      const rows = listProfiles(data.profiles ?? defaultProfiles);
      const row = rows.find(
        (item) =>
          item.id === id ||
          item.canonical_id === id ||
          item.legacy_id === id ||
          `${String(item.category)}/${String(item.name)}` === id,
      );
      if (isPrompts) {
        const failure = data.promptsErrors?.[id] ?? data.promptsErrors?.[row?.id as string];
        if (failure) {
          return jsonResponse(failure.body, failure.status);
        }
        if (!row && data.prompts === undefined) {
          return jsonResponse({ detail: "profile not found" }, 404);
        }
        return jsonResponse(data.prompts ?? defaultPrompts);
      }
      const failure = data.profileErrors?.[id] ?? data.profileErrors?.[row?.id as string];
      if (failure) {
        return jsonResponse(failure.body, failure.status);
      }
      const explicit = data.profileDetails?.[id] ?? data.profileDetails?.[String(row?.id ?? "")];
      if (explicit !== undefined) {
        return jsonResponse(explicit);
      }
      if (!row) {
        return jsonResponse({ detail: "profile not found" }, 404);
      }
      return jsonResponse(profileDetail(row));
    }
    if (path === "/api/v1/content/deliveries/link" && method === "POST") {
      if (data.deliveryError) {
        return jsonResponse(data.deliveryError.body, data.deliveryError.status);
      }
      return jsonResponse(
        data.delivery ?? {
          request_id: "req-1",
          language: "ru",
          status: "building",
          expires_at: "2026-11-26T11:00:00Z",
        },
      );
    }
    if (path.startsWith("/api/v1/content/deliveries/") && method === "GET") {
      return jsonResponse({
        request_id: "req-1",
        language: "ru",
        status: "ready",
        url: "https://filebin.example/req-1.zip",
        expires_at: "2026-11-26T11:00:00Z",
      });
    }
    throw new Error(`unexpected ${method} ${url.pathname}${url.search}`);
  };
}

async function boot(data: ApiData = {}): Promise<MockFetch> {
  return bootWith(handler(data));
}

async function bootWith(fetchHandler: FetchHandler): Promise<MockFetch> {
  const fetched = mockFetch(fetchHandler);
  vi.resetModules();
  await import("../../src/app");
  await flush();
  await flush();
  await flush();
  return fetched;
}

function languageSelect(): HTMLSelectElement {
  return node<HTMLSelectElement>("language");
}

function profileSelect(): HTMLSelectElement {
  return node<HTMLSelectElement>("delivery-profile");
}

function countInput(): HTMLInputElement {
  return node<HTMLInputElement>("count");
}

function submitDelivery(): void {
  node<HTMLFormElement>("delivery-form").dispatchEvent(
    new Event("submit", { bubbles: true, cancelable: true }),
  );
}

function archive(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    request_id: "a1",
    language: "ru",
    language_label: "Русский",
    storage: "local",
    size: 2048,
    files: 2,
    created_at: "2026-11-26T09:00:00Z",
    expires_at: "2026-11-26T10:00:05Z",
    profile: null,
    ...overrides,
  };
}

beforeEach(() => {
  resetPage();
  vi.useFakeTimers({ now: NOW });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("app shell", () => {
  it("boots with three top tabs and opens profiles by default", async () => {
    const fetched = await boot();

    const tabs = Array.from(
      document.querySelectorAll<HTMLElement>('nav.tabs [role="tab"]'),
      (tab) => [tab.id, tab.textContent],
    );
    expect(tabs).toEqual([
      ["tab-profiles", "Профили"],
      ["tab-delivery", "Выдача"],
      ["tab-settings", "Настройки"],
    ]);
    expect(node("tab-profiles").getAttribute("aria-selected")).toBe("true");
    expect(node("panel-profiles").hidden).toBe(false);
    expect(node("panel-delivery").hidden).toBe(true);
    expect(node("panel-settings").hidden).toBe(true);
    expect(node("profiles-list-view").hidden).toBe(false);
    expect(node("profiles-shorts").children.length).toBe(1);
    expect(node("profiles-posts").children.length).toBe(1);
    expect(node("general-value").textContent).toBe("4 / 10");
    expect(fetched.calls().some((call) => call.url.includes("/queries"))).toBe(false);
    expect(fetched.calls().some((call) => call.url === "/api/v1/content/settings/readonly")).toBe(
      true,
    );
  });

  it("opens the settings tab read-only from the API overview", async () => {
    await boot({
      overview: overview({
        run: { batch: 7, interval: "6h", max_duration: "45m" },
        delivery: { max_count: 50, retention_hours: 72, retention_seconds: 259200 },
      }),
    });

    node<HTMLButtonElement>("tab-settings").click();
    await flush();
    expect(node("panel-settings").hidden).toBe(false);
    expect(node("panel-profiles").hidden).toBe(true);
    const overviewNode = node("settings-overview");
    expect(overviewNode.textContent).toContain("Производство");
    expect(overviewNode.textContent).toContain("Выдача и доступ");
    expect(overviewNode.textContent).toContain("Генератор и QA");
    expect(overviewNode.textContent).toContain("Шаги и предохранитель");
    expect(overviewNode.textContent).toContain("Расписания Prefect");
    expect(overviewNode.textContent).toContain("Партия (run.batch)");
    expect(overviewNode.textContent).toContain("7");
    expect(overviewNode.textContent).toContain("gpt-test");
    expect(overviewNode.textContent).not.toContain("SUPER_SECRET_TOKEN_VALUE");
    expect(overviewNode.querySelectorAll("input, select, textarea")).toHaveLength(0);
  });
});

describe("delivery", () => {
  it("renders stock, caps the count by the API limit and shows the retention period", async () => {
    const fetched = await boot({
      overview: overview({
        delivery: { max_count: 3, retention_hours: 48, retention_seconds: 172800 },
        delivery_retention_hours: 48,
      }),
    });

    expect(node("general-language").textContent).toBe("Русский");
    expect(node("general-value").textContent).toBe("4 / 10");
    expect(node("general-bar").getAttribute("aria-valuenow")).toBe("4");
    expect(node("general-bar").getAttribute("aria-valuemax")).toBe("10");
    expect(node("general-bar-fill").style.width).toBe("40%");
    expect(node("general-hint").textContent).toBe("Готово к выдаче: 4.");
    expect(node("profiles-total").textContent).toBe("10");
    expect(node("profiles-stat-hint").textContent).toBe("Профилей: 2 · файлов: 10.");
    expect(node("profiles-stock").children.length).toBe(2);
    expect(node("profiles-stock").textContent).toContain("profile_1");
    expect(node("archives-retention").textContent).toBe("Срок хранения: 48 ч");
    expect(languageSelect().value).toBe("ru");
    expect(profileSelect().options.length).toBe(2);
    expect(profileSelect().options[0]?.textContent).toBe("profile_1");
    expect(node("available").textContent).toBe("доступно 4");
    expect(node("count-hint").textContent).toBe("Не больше 3 за раз (лимит из настроек).");
    expect(countInput().max).toBe("3");

    node("refresh").click();
    await flush();
    expect(fetched.calls().filter((call) => call.url === "/api/v1/stock").length).toBe(2);
  });

  it("submits a general delivery with a clamped count and a UUID", async () => {
    const fetched = await boot();
    countInput().value = "99";

    submitDelivery();
    await flush();

    const post = fetched.calls().find((call) => call.url === "/api/v1/content/deliveries/link");
    expect(post?.init?.method).toBe("POST");
    expect(bodyOf(post?.init)).toMatchObject({ language: "ru", count: 4 });
    expect(String(bodyOf(post?.init).request_id)).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
    );
    expect(countInput().value).toBe("4");
    expect(node("delivery-status").textContent).toBe(
      "Сборка идёт. Статус обновляется автоматически.",
    );
    expect(node("delivery-form").getAttribute("aria-busy")).toBe("false");
  });

  it("switches to a profile source and submits a profile delivery", async () => {
    const fetched = await boot();

    node<HTMLButtonElement>("source-profile").click();
    expect(node("source-profile").getAttribute("aria-pressed")).toBe("true");
    expect(node("language-field").hidden).toBe(true);
    expect(node("profile-field").hidden).toBe(false);
    expect(profileSelect().value).toBe("profile_1");
    expect(node("available").textContent).toBe("доступно 8");

    node<HTMLSelectElement>("delivery-profile").value = "profile_2";
    node<HTMLSelectElement>("delivery-profile").dispatchEvent(
      new Event("change", { bubbles: true }),
    );
    expect(node("available").textContent).toBe("доступно 2");

    countInput().value = "99";
    submitDelivery();
    await flush();

    const post = fetched.calls().find((call) => call.url === "/api/v1/content/deliveries/link");
    expect(bodyOf(post?.init)).toMatchObject({ profile: "profile_2", count: 2 });
    expect(countInput().value).toBe("2");
  });

  it("disables the build when the selected source has no files", async () => {
    const fetched = await boot({
      stock: {
        generated_at: "2026-11-26T10:00:00Z",
        languages: [stockRow({ stock: 0, target: 10 })],
        general: [{ language: "ru", label: "Русский", stock: 0, target: 10 }],
      },
    });

    expect(node("available").textContent).toBe("файлов пока нет");
    expect(node("general-hint").textContent).toBe("Видео без профиля пока нет.");
    expect(node<HTMLButtonElement>("deliver").disabled).toBe(true);
    expect(node<HTMLButtonElement>("deliver").title).toBe(
      "В стоке выбранного источника нет файлов",
    );
    expect(countInput().disabled).toBe(true);

    submitDelivery();
    await flush();
    expect(fetched.calls().some((call) => call.url === "/api/v1/content/deliveries/link")).toBe(
      false,
    );
  });

  it.each([
    ["empty", MESSAGES.empty],
    ["failed", "Сборка не удалась. Подробности в карточке."],
    ["ready", "Архив готов — скачайте его по ссылке."],
    ["ready_local", "Архив готов — скачайте его по ссылке."],
  ])("reports a %s delivery result", async (status, message) => {
    await boot({
      delivery: {
        request_id: "req-1",
        language: "ru",
        status,
        expires_at: "2026-11-26T11:00:00Z",
      },
    });

    submitDelivery();
    await flush();
    expect(node("delivery-status").textContent).toBe(message);
  });

  it("reports a busy delivery request", async () => {
    await boot({ deliveryError: { status: 409, body: { detail: "busy" } } });

    submitDelivery();
    await flush();

    expect(node("delivery-status").textContent).toBe(MESSAGES.busy);
    expect(node("delivery-status").classList.contains("is-error")).toBe(true);
  });

  it("shows a stock error without hiding the counters", async () => {
    const base = handler();
    await bootWith((input, init) => {
      if (String(input) === "/api/v1/stock") {
        throw new TypeError("offline");
      }
      return base(input, init);
    });

    expect(node("stock-message").hidden).toBe(false);
    expect(node("stock-message").textContent).toBe(MESSAGES.offline);
    expect(node("profiles-total").textContent).toBe("10");
  });

  it("shows the archives countdown from expires_at and never offers deletion", async () => {
    await boot({ archives: [archive()] });

    expect(node("archives").children.length).toBe(1);
    const row = node("archives").querySelector(".archive-row");
    expect(row?.querySelector(".countdown")?.textContent).toBe("0:05");
    expect(node("archives-retention").textContent).toBe("Срок хранения: 72 ч");
    const headers = Array.from(
      node("archives").closest("table")?.querySelectorAll("thead th") ?? [],
      (header) => header.textContent,
    );
    expect(headers).toContain("Удаление");
    expect(headers.join(" ")).not.toContain("Удалить");
    expect(node("panel-delivery").textContent).not.toContain("Удалить архив");

    await vi.advanceTimersByTimeAsync(1000);
    expect(row?.querySelector(".countdown")?.textContent).toBe("0:04");

    await vi.advanceTimersByTimeAsync(5000);
    const link = row?.querySelector<HTMLAnchorElement>("a.button");
    expect(row?.classList.contains("is-expired")).toBe(true);
    expect(row?.querySelector(".countdown")?.textContent).toBe("истёк");
    expect(link?.hasAttribute("href")).toBe(false);
    expect(link?.getAttribute("aria-disabled")).toBe("true");
    expect(link?.textContent).toBe("Истёк");
  });

  it("refreshes stock, profiles, archives and settings", async () => {
    let stockCalls = 0;
    const base = handler();
    const fetched = await bootWith((input, init) => {
      if (String(input) === "/api/v1/stock") {
        stockCalls += 1;
        if (stockCalls === 2) {
          return jsonResponse({
            generated_at: "2026-11-26T10:00:00Z",
            languages: [stockRow({ language: "de", stock: 7, target: 10, titled: 7 })],
            general: [{ language: "de", label: "Немецкий", stock: 7, target: 10 }],
          });
        }
      }
      return base(input, init);
    });

    expect(languageSelect().value).toBe("ru");
    node<HTMLButtonElement>("refresh").click();
    await flush();
    await flush();

    expect(languageSelect().value).toBe("de");
    expect(node("general-language").textContent).toBe("Немецкий");
    expect(node("general-value").textContent).toBe("7 / 10");
    expect(fetched.calls().filter((call) => call.url === "/api/v1/stock").length).toBe(2);
    expect(fetched.calls().filter((call) => call.url === "/api/v1/content/profiles").length).toBe(
      4,
    );
    expect(
      fetched.calls().filter((call) => call.url === "/api/v1/content/settings/readonly").length,
    ).toBe(2);
    expect(fetched.calls().filter((call) => call.url === "/api/v1/content/archives").length).toBe(
      2,
    );
  });
});

describe("deep link and history", () => {
  it("opens a deep-linked profile after the catalog loads", async () => {
    window.history.replaceState({}, "", "/?profile=profile_1");
    const fetched = await boot();

    expect(node("profiles-list-view").hidden).toBe(true);
    expect(node("profile-view").hidden).toBe(false);
    expect(node("profile-view-title").textContent).toBe("Профиль 1");
    expect(node("profile-view-name").textContent).toBe("Знакомства");
    expect(window.location.search).toBe("?profile=profile_1");

    const urls = fetched.calls().map((call) => call.url);
    const listIndex = urls.indexOf("/api/v1/content/profiles");
    const detailIndex = urls.indexOf("/api/v1/content/profiles/profile_1");
    const promptsIndex = urls.indexOf("/api/v1/content/profiles/profile_1/prompts");
    expect(listIndex).toBeGreaterThanOrEqual(0);
    expect(detailIndex).toBeGreaterThan(listIndex);
    expect(promptsIndex).toBeGreaterThan(listIndex);

    node<HTMLButtonElement>("profile-back").click();
    await flush();
    expect(node("profiles-list-view").hidden).toBe(false);
    expect(node("profile-view").hidden).toBe(true);
    expect(window.location.search).toBe("");
  });

  it("shows a clear profile error for an unknown deep link, not an archive error", async () => {
    window.history.replaceState({}, "", "/?profile=profile_999");
    await boot();

    expect(node("profile-view").hidden).toBe(false);
    expect(node("profile-view-message").hidden).toBe(false);
    expect(node("profile-view-message").textContent).toBe(MESSAGES.profileMissing);
    expect(node("profile-view-message").textContent).not.toBe(MESSAGES.archiveGone);
    expect(node("profile-tabs").hidden).toBe(true);

    node<HTMLButtonElement>("profile-back").click();
    await flush();
    expect(node("profiles-list-view").hidden).toBe(false);
    expect(window.location.search).toBe("");
  });

  it("pushes the card URL on open and follows browser back and forward", async () => {
    await boot();
    node<HTMLButtonElement>("tab-settings").click();
    await flush();

    node("profiles-list").querySelector<HTMLButtonElement>(".profile-open")?.click();
    await flush();
    await flush();
    expect(window.location.search).toBe("?profile=profile_1");
    expect(node("profile-view").hidden).toBe(false);

    window.history.replaceState({}, "", "/");
    window.dispatchEvent(new PopStateEvent("popstate"));
    await flush();
    expect(node("profile-view").hidden).toBe(true);
    expect(node("profiles-list-view").hidden).toBe(false);

    window.history.replaceState({}, "", "/?profile=profile_1");
    window.dispatchEvent(new PopStateEvent("popstate"));
    await flush();
    await flush();
    expect(node("panel-profiles").hidden).toBe(false);
    expect(node("profile-view").hidden).toBe(false);
    expect(node("profile-view-title").textContent).toBe("Профиль 1");
  });
});
