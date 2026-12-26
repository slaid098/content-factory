import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { MESSAGES } from "../../src/lib/http";
import {
  archivesPayload,
  emptyProductionItemsPayload,
  emptyProductionJournalPayload,
  productionItemsPayload,
  productionJournalPayload,
  profileDetailPayload,
  profilesPayload,
  promptsPayload,
  recipeDetailPayload,
  settingsOverviewPayload,
  stockPayload,
  suppliersPayload,
} from "../e2e/parity-fixtures";
import {
  bodyOf,
  type FetchHandler,
  fixedNow,
  flush,
  jsonResponse,
  type MockFetch,
  mockFetch,
  node,
  resetPage,
  stepRunPayload,
  stopIntervals,
} from "./helpers";

const NOW = fixedNow("2026-12-15T19:36:00Z");

type StartApp = typeof import("../../src/app").startApp;

interface Deferred {
  promise: Promise<void>;
  resolve: () => void;
}

interface ApiOptions {
  stock?: unknown;
  profiles?: unknown;
  archives?: unknown;
  settings?: unknown;
  job?: Record<string, unknown>;
  onRequest?: (
    url: URL,
    init: RequestInit | undefined,
    method: string,
  ) => Response | Promise<Response> | undefined;
}

let startApp: StartApp;
let cleanup: (() => void) | null = null;

beforeAll(async () => {
  Reflect.set(window, "__contentFactoryNoAutoStart", true);
  ({ startApp } = await import("../../src/app"));
});

function deferred(): Deferred {
  let resolve = (): void => {};
  const promise = new Promise<void>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

const READY_JOB = {
  request_id: "req-1",
  language: "ru",
  status: "ready",
  created_at: "2026-12-15T19:36:00Z",
  expires_at: "2026-12-16T19:36:00Z",
  size: 1024,
  files: 1,
  url: "https://filebin.example/req-1.zip",
  error: null,
  profile: null,
  type: "video",
};

function handler(options: ApiOptions = {}): FetchHandler {
  return (input, init) => {
    const url = new URL(String(input), "http://localhost");
    const path = url.pathname;
    const method = init?.method ?? "GET";
    const custom = options.onRequest?.(url, init, method);
    if (custom !== undefined) {
      return custom;
    }
    if (path === "/api/v1/stock") {
      return jsonResponse(options.stock ?? stockPayload());
    }
    if (path === "/api/v1/content/archives" && method === "GET") {
      return jsonResponse(options.archives ?? archivesPayload());
    }
    if (path === "/api/v1/content/settings/overview" && method === "GET") {
      return jsonResponse(options.settings ?? settingsOverviewPayload());
    }
    if (path === "/api/v1/production/suppliers" && method === "GET") {
      return jsonResponse(suppliersPayload());
    }
    if (path.startsWith("/api/v1/production/suppliers/") && method !== "GET") {
      if (path.endsWith("/run")) {
        return jsonResponse(stepRunPayload({ profile_id: "supplier/h3_square" }));
      }
      if (path.endsWith("/mode")) {
        return jsonResponse(stepRunPayload({ profile_id: "supplier/h3_square", mode: "auto" }));
      }
      return jsonResponse(stepRunPayload({ profile_id: "supplier/h3_square" }));
    }
    if (path.startsWith("/api/v1/production/profiles/") && method !== "GET") {
      return jsonResponse({ steps: [] });
    }
    if (path === "/api/v1/content/profiles" && method === "GET") {
      return jsonResponse(options.profiles ?? profilesPayload(url.searchParams));
    }
    if (path.startsWith("/api/v1/content/profiles/") && method === "GET") {
      const rest = path
        .slice("/api/v1/content/profiles/".length)
        .split("/")
        .map((part) => decodeURIComponent(part));
      const isPrompts = rest.at(-1) === "prompts";
      const id = (isPrompts ? rest.slice(0, -1) : rest).join("/");
      const body = isPrompts ? promptsPayload(id) : profileDetailPayload(id);
      return body === null
        ? jsonResponse({ detail: "profile not found" }, 404)
        : jsonResponse(body);
    }
    if (path === "/api/v1/content/deliveries/link" && method === "POST") {
      return jsonResponse(options.job ?? READY_JOB);
    }
    if (path.startsWith("/api/v1/content/deliveries/") && method === "GET") {
      return jsonResponse(options.job ?? READY_JOB);
    }
    return jsonResponse({ detail: "not found" }, 404);
  };
}

function bootWith(fetchHandler: FetchHandler): MockFetch {
  const fetched = mockFetch(fetchHandler);
  cleanup = startApp();
  return fetched;
}

async function boot(options: ApiOptions = {}): Promise<MockFetch> {
  const fetched = bootWith(handler(options));
  await flush();
  await flush();
  return fetched;
}

function cards(): HTMLButtonElement[] {
  return Array.from(document.querySelectorAll<HTMLButtonElement>("#profile-list .card"));
}

function clickCard(card: HTMLButtonElement, keyboard = false): void {
  card.dispatchEvent(
    new MouseEvent("click", { bubbles: true, cancelable: true, detail: keyboard ? 0 : 1 }),
  );
}

function navigate(view: "profiles" | "suppliers" | "delivery" | "settings"): void {
  document.querySelector<HTMLButtonElement>(`[data-nav="${view}"]`)?.click();
}

function visibleCards(): HTMLButtonElement[] {
  return cards().filter((card) => !card.classList.contains("hidden"));
}

function filterChip(group: string, value: string): HTMLButtonElement | null {
  return document.querySelector<HTMLButtonElement>(
    `.filter-row[data-group="${group}"] .chip[data-value="${value}"]`,
  );
}

function callsTo(fetched: MockFetch, path: string, method = "GET"): number {
  return fetched
    .calls()
    .filter(
      (call) =>
        new URL(call.url, "http://localhost").pathname === path &&
        (call.init?.method ?? "GET") === method,
    ).length;
}

beforeEach(() => {
  stopIntervals();
  resetPage();
  vi.useFakeTimers({ now: NOW });
  node("cf").scrollIntoView = vi.fn();
  vi.spyOn(window, "scrollTo").mockImplementation(() => {});
});

afterEach(() => {
  cleanup?.();
  cleanup = null;
  stopIntervals();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  Reflect.deleteProperty(window, "scrollY");
});

describe("app boot and navigation", () => {
  it("boots once with catalog, delivery and read-only settings from the API", async () => {
    const fetched = await boot();

    expect(callsTo(fetched, "/api/v1/stock")).toBe(1);
    expect(callsTo(fetched, "/api/v1/content/profiles")).toBe(1);
    expect(callsTo(fetched, "/api/v1/content/archives")).toBe(1);
    expect(callsTo(fetched, "/api/v1/content/settings/overview")).toBe(1);
    expect(callsTo(fetched, "/api/v1/production/suppliers")).toBe(1);
    expect(cards()).toHaveLength(4);
    expect(node("profile-count").textContent).toBe("4 профиля");
    expect(node("page-title").textContent).toBe("Профили");
    expect(node("view-profiles").classList.contains("hidden")).toBe(false);
    expect(node("view-suppliers").classList.contains("hidden")).toBe(true);
    expect(node("view-delivery").classList.contains("hidden")).toBe(true);
    expect(node("view-settings").classList.contains("hidden")).toBe(true);
    expect(document.querySelectorAll("#supplier-list .supplier-card")).toHaveLength(2);
    expect(document.querySelector(".top-right span")?.textContent).toContain("обновлено");
    expect(document.querySelectorAll("#archive-rows tr")).toHaveLength(2);
    expect(document.querySelectorAll("#view-settings .set-row").length).toBeGreaterThan(0);
    expect(
      document.querySelectorAll(
        "#view-settings input, #view-settings select, #view-settings textarea",
      ),
    ).toHaveLength(0);
    expect(
      fetched
        .calls()
        .every((call) => call.init?.method === undefined || call.init.method === "GET"),
    ).toBe(true);
  });

  it("filters the catalog through the API and keeps full profiles for delivery", async () => {
    const base = profilesPayload();
    const baseProfiles = base.profiles as Array<Record<string, unknown>>;
    const customProfile = {
      ...(baseProfiles[0] ?? {}),
      id: "profile_6",
      canonical_id: "profile_6",
      legacy_id: "overlay/profile_6",
      category: "overlay",
      name: "profile_6",
      title: "Немецкий оверлей",
      language: "de",
      language_label: "Немецкий",
      niche: "overlay",
      theme: "overlay",
      number: 6,
      deliverable: true,
    };
    const fullPayload = {
      ...base,
      profiles: [...baseProfiles, customProfile],
      total: 5,
      languages: [
        ...(base.languages as Array<Record<string, string>>),
        { code: "de", label: "Немецкий" },
      ],
      niches: [...(base.niches as string[]), "overlay"],
    };
    const fetched = await boot({
      profiles: fullPayload,
      onRequest: (url, _init, method) => {
        if (method !== "GET" || url.pathname !== "/api/v1/content/profiles" || url.search === "") {
          return undefined;
        }
        const profileType = url.searchParams.get("profile_type") ?? "";
        const profileMethod = url.searchParams.get("method") ?? "";
        const language = url.searchParams.get("language") ?? "";
        const niche = url.searchParams.get("niche") ?? "";
        const profiles = (fullPayload.profiles as Array<Record<string, unknown>>).filter(
          (profile) =>
            (profileType === "" || profile.profile_type === profileType) &&
            (profileMethod === "" || profile.method === profileMethod) &&
            (language === "" || profile.language === language) &&
            (niche === "" || profile.theme === niche),
        );
        return jsonResponse({ ...fullPayload, profiles });
      },
    });

    expect(cards()).toHaveLength(5);
    expect(filterChip("lang", "de")?.textContent).toBe("DE");
    expect(filterChip("theme", "overlay")?.textContent).toBe("overlay");

    filterChip("lang", "de")?.click();
    await flush();
    await flush();

    expect(cards()).toHaveLength(5);
    expect(visibleCards().map((card) => card.dataset.key)).toEqual(["profile_6"]);
    expect(node("profile-count").textContent).toBe("1 профиль");
    expect(node("filters-count").textContent).toBe("· 1");
    expect(fetched.calls().map((call) => call.url)).toContain(
      "/api/v1/content/profiles?language=de",
    );

    filterChip("theme", "overlay")?.click();
    await flush();
    await flush();

    expect(visibleCards().map((card) => card.dataset.key)).toEqual(["profile_6"]);
    expect(node("filters-count").textContent).toBe("· 2");
    expect(fetched.calls().map((call) => call.url)).toContain(
      "/api/v1/content/profiles?language=de&niche=overlay",
    );

    navigate("delivery");
    await flush();
    const options = Array.from(
      document.querySelectorAll<HTMLOptionElement>("#delivery-profile option"),
    ).map((option) => option.textContent);
    expect(options).toContain("Профиль 6 · Немецкий оверлей");
  });

  it("ignores stale filtered catalog responses from earlier chip clicks", async () => {
    const pending = new Map<string, () => void>();
    await boot({
      onRequest: (url, _init, method) => {
        if (method === "GET" && url.pathname === "/api/v1/content/profiles" && url.search !== "") {
          const key = url.searchParams.get("profile_type") ?? "";
          return new Promise<Response>((resolve) => {
            pending.set(key, () => resolve(jsonResponse(profilesPayload(url.searchParams))));
          });
        }
        return undefined;
      },
    });

    filterChip("type", "posts")?.click();
    filterChip("type", "shorts")?.click();
    await flush();
    expect(pending.has("posts")).toBe(true);
    expect(pending.has("shorts")).toBe(true);

    pending.get("posts")?.();
    await flush();
    await flush();
    expect(visibleCards().map((card) => card.dataset.key)).toEqual([
      "profile_1",
      "profile_2",
      "profile_4",
      "profile_5",
    ]);

    pending.get("shorts")?.();
    await flush();
    await flush();
    expect(visibleCards().map((card) => card.dataset.key)).toEqual([
      "profile_1",
      "profile_2",
      "profile_5",
    ]);
    expect(node("profile-count").textContent).toBe("3 профиля");
  });

  it("switches views, pushes URLs and follows popstate", async () => {
    await boot();

    navigate("suppliers");
    expect(node("page-title").textContent).toBe("Поставщики");
    expect(node("view-suppliers").classList.contains("hidden")).toBe(false);
    expect(node("view-profiles").classList.contains("hidden")).toBe(true);
    expect(window.location.search).toBe("?view=suppliers");
    expect(window.history.state).toEqual({ view: "suppliers" });

    navigate("delivery");
    expect(node("page-title").textContent).toBe("Выдача");
    expect(node("view-delivery").classList.contains("hidden")).toBe(false);
    expect(node("view-profiles").classList.contains("hidden")).toBe(true);
    expect(window.location.search).toBe("?view=delivery");
    expect(window.history.state).toEqual({ view: "delivery" });

    navigate("settings");
    expect(node("page-title").textContent).toBe("Настройки");
    expect(node("view-settings").classList.contains("hidden")).toBe(false);
    expect(window.location.search).toBe("?view=settings");

    navigate("settings");
    expect(window.location.search).toBe("?view=settings");

    navigate("profiles");
    expect(node("page-title").textContent).toBe("Профили");
    expect(node("view-profiles").classList.contains("hidden")).toBe(false);
    expect(window.location.search).toBe("");
    expect(window.history.state).toEqual({ view: "profiles", profile: null });

    window.history.replaceState({ view: "delivery" }, "", "/?view=delivery");
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(node("view-delivery").classList.contains("hidden")).toBe(false);
    expect(node("page-title").textContent).toBe("Выдача");

    window.history.replaceState({ view: "settings" }, "", "/?view=settings");
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(node("view-settings").classList.contains("hidden")).toBe(false);
    expect(node("page-title").textContent).toBe("Настройки");

    window.history.replaceState({ view: "suppliers" }, "", "/?view=suppliers");
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(node("view-suppliers").classList.contains("hidden")).toBe(false);
    expect(node("view-settings").classList.contains("hidden")).toBe(true);
    expect(node("page-title").textContent).toBe("Поставщики");
  });

  it("refreshes all sources manually and silently on the interval", async () => {
    const fetched = await boot();

    node<HTMLButtonElement>("refresh").click();
    await flush();
    await flush();

    expect(callsTo(fetched, "/api/v1/stock")).toBe(2);
    expect(callsTo(fetched, "/api/v1/content/profiles")).toBe(2);
    expect(callsTo(fetched, "/api/v1/content/archives")).toBe(2);
    expect(callsTo(fetched, "/api/v1/content/settings/overview")).toBe(2);
    expect(callsTo(fetched, "/api/v1/production/suppliers")).toBe(2);
    expect(node("toast").textContent).toBe("Данные обновлены.");
    expect(node("toast").classList.contains("show")).toBe(true);

    await vi.advanceTimersByTimeAsync(2200);
    expect(node("toast").classList.contains("show")).toBe(false);

    await vi.advanceTimersByTimeAsync(60000);
    await flush();
    await flush();

    expect(callsTo(fetched, "/api/v1/stock")).toBe(3);
    expect(callsTo(fetched, "/api/v1/content/profiles")).toBe(3);
    expect(callsTo(fetched, "/api/v1/content/archives")).toBe(3);
    expect(callsTo(fetched, "/api/v1/content/settings/overview")).toBe(3);
    expect(callsTo(fetched, "/api/v1/production/suppliers")).toBe(3);
    expect(node("toast").classList.contains("show")).toBe(false);
  });

  it("ignores a repeated manual refresh while one is still running", async () => {
    const gate = deferred();
    let hold = false;
    const fetched = bootWith(
      handler({
        onRequest: (url, _init, method) => {
          if (hold && method === "GET" && url.pathname === "/api/v1/stock") {
            return gate.promise.then(() => jsonResponse(stockPayload()));
          }
          return undefined;
        },
      }),
    );
    await flush();
    await flush();
    hold = true;

    node<HTMLButtonElement>("refresh").click();
    node<HTMLButtonElement>("refresh").click();
    await flush();
    expect(callsTo(fetched, "/api/v1/stock")).toBe(2);
    gate.resolve();
    await flush();
    await flush();
    expect(callsTo(fetched, "/api/v1/stock")).toBe(2);
    expect(node("toast").textContent).toBe("Данные обновлены.");
  });

  it("keeps the page usable and shows errors when every boot request fails", async () => {
    const fetched = bootWith(
      handler({
        onRequest: () => {
          throw new TypeError("offline");
        },
      }),
    );
    await flush();
    await flush();

    expect(callsTo(fetched, "/api/v1/content/profiles")).toBe(1);
    expect(cards()).toHaveLength(0);
    expect(node("profile-count").textContent).toBe("0 профилей");
    expect(document.querySelectorAll("#supplier-list .supplier-card")).toHaveLength(0);
    expect(node("supplier-list").querySelector(".empty")?.textContent).toBe("Поставщиков нет");
    expect(document.querySelectorAll("#archive-rows tr")).toHaveLength(0);
    expect(node("toast").textContent).toBe(MESSAGES.offline);
    expect(node("toast").classList.contains("show")).toBe(true);
    expect(document.querySelector(".top-right span")?.textContent).toContain("обновлено");
  });

  it("clears timers on cleanup", async () => {
    const fetched = await boot();

    cleanup?.();
    cleanup = null;
    await vi.advanceTimersByTimeAsync(60000);
    await flush();
    expect(callsTo(fetched, "/api/v1/stock")).toBe(1);
  });
});

describe("profile open and history", () => {
  it("keeps the catalog until data arrives, guards duplicate opens and pushes URL after fetch", async () => {
    const pending: Array<() => void> = [];
    const fetched = await boot({
      onRequest: (url, _init, method) => {
        const path = url.pathname;
        if (
          method === "GET" &&
          (path === "/api/v1/content/profiles/profile_1" ||
            path === "/api/v1/content/profiles/profile_1/prompts")
        ) {
          return new Promise<Response>((resolve) => {
            pending.push(() =>
              resolve(
                jsonResponse(
                  path.endsWith("/prompts")
                    ? promptsPayload("profile_1")
                    : profileDetailPayload("profile_1"),
                ),
              ),
            );
          });
        }
        return undefined;
      },
    });
    const back = node<HTMLButtonElement>("back");
    const focus = vi.spyOn(back, "focus");

    clickCard(cards()[0] as HTMLButtonElement);
    clickCard(cards()[0] as HTMLButtonElement);
    await flush();

    expect(node("detail").classList.contains("hidden")).toBe(true);
    expect(node("catalog").classList.contains("hidden")).toBe(false);
    expect(cards()).toHaveLength(4);
    expect(node("d-title").textContent).toBe("");
    expect(node("pane-overview").children).toHaveLength(0);
    expect(document.activeElement).not.toBe(back);
    expect(focus).not.toHaveBeenCalled();
    expect(window.location.search).toBe("");
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1")).toBe(1);
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1/prompts")).toBe(1);
    expect(pending).toHaveLength(2);

    for (const release of pending) {
      release();
    }
    await flush();
    await flush();

    expect(node("detail").classList.contains("hidden")).toBe(false);
    expect(node("catalog").classList.contains("hidden")).toBe(true);
    expect(node("d-title").textContent).toBe("Красные флаги");
    expect(node("d-type").textContent).toBe("Шортсы");
    expect(node("d-stock").textContent).toBe("0 / 10");
    expect(window.location.search).toBe("?profile=profile_1");
    expect(window.history.state).toEqual({ view: "profiles", profile: "profile_1" });
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1")).toBe(1);
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1/prompts")).toBe(1);
  });

  it("focuses back without scrolling only for keyboard activation", async () => {
    await boot();
    const back = node<HTMLButtonElement>("back");
    const focus = vi.spyOn(back, "focus");

    clickCard(cards()[0] as HTMLButtonElement, true);
    await flush();
    await flush();

    expect(node("detail").classList.contains("hidden")).toBe(false);
    expect(focus).toHaveBeenCalledWith({ preventScroll: true });
  });

  it("restores catalog scroll and replaces detail URL with catalog on back", async () => {
    Object.defineProperty(window, "scrollY", { configurable: true, value: 240 });
    await boot();

    clickCard(cards()[0] as HTMLButtonElement);
    await flush();
    await flush();
    expect(node("d-title").textContent).toBe("Красные флаги");

    node<HTMLButtonElement>("back").click();

    expect(node("detail").classList.contains("hidden")).toBe(true);
    expect(node("catalog").classList.contains("hidden")).toBe(false);
    expect(window.location.search).toBe("");
    expect(window.history.state).toEqual({ view: "profiles", profile: null });
    expect(window.scrollTo).toHaveBeenCalledWith(0, 240);
  });

  it("keeps back and forward on the catalog after closing detail", async () => {
    const fetched = await boot();
    clickCard(cards()[0] as HTMLButtonElement);
    await flush();
    await flush();
    expect(window.location.search).toBe("?profile=profile_1");

    node<HTMLButtonElement>("back").click();
    expect(node("detail").classList.contains("hidden")).toBe(true);
    expect(window.location.search).toBe("");

    window.history.back();
    await vi.advanceTimersByTimeAsync(1);
    await flush();
    expect(window.location.search).toBe("");
    expect(window.history.state).toEqual({});
    expect(node("detail").classList.contains("hidden")).toBe(true);
    expect(node("catalog").classList.contains("hidden")).toBe(false);

    window.history.forward();
    await vi.advanceTimersByTimeAsync(1);
    await flush();
    expect(window.location.search).toBe("");
    expect(window.history.state).toEqual({ view: "profiles", profile: null });
    expect(node("detail").classList.contains("hidden")).toBe(true);
    expect(node("catalog").classList.contains("hidden")).toBe(false);
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1")).toBe(1);
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1/prompts")).toBe(1);
  });

  it("does not resolve a legacy profile path from the URL", async () => {
    window.history.replaceState({}, "", "/?profile=psychology/profile_1");
    const fetched = await boot();

    expect(node("detail").classList.contains("hidden")).toBe(true);
    expect(node("catalog").classList.contains("hidden")).toBe(false);
    expect(cards()).toHaveLength(4);
    expect(node("toast").textContent).toBe(MESSAGES.profileMissing);
    expect(window.location.search).toBe("");
    expect(window.history.state).toEqual({ view: "profiles", profile: null });
    expect(callsTo(fetched, "/api/v1/content/profiles/psychology/profile_1")).toBe(0);
  });

  it("shows a clear error for an unknown deep link and clears the URL", async () => {
    window.history.replaceState({}, "", "/?profile=profile_999");
    const fetched = await boot();

    expect(node("detail").classList.contains("hidden")).toBe(true);
    expect(node("catalog").classList.contains("hidden")).toBe(false);
    expect(cards()).toHaveLength(4);
    expect(node("toast").textContent).toBe(MESSAGES.profileMissing);
    expect(node("toast").classList.contains("show")).toBe(true);
    expect(window.location.search).toBe("");
    expect(window.history.state).toEqual({ view: "profiles", profile: null });
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_999")).toBe(0);
  });

  it("reports a failed deep-link detail fetch and returns to the catalog", async () => {
    window.history.replaceState({}, "", "/?profile=profile_1");
    await boot({
      onRequest: (url, _init, method) => {
        if (method === "GET" && url.pathname === "/api/v1/content/profiles/profile_1") {
          return jsonResponse({ detail: "boom" }, 500);
        }
        return undefined;
      },
    });

    expect(node("detail").classList.contains("hidden")).toBe(true);
    expect(node("catalog").classList.contains("hidden")).toBe(false);
    expect(node("toast").textContent).toBe("boom");
    expect(window.location.search).toBe("");
  });

  it("follows popstate between catalog and deep-linked profiles without duplicate fetches", async () => {
    const fetched = await boot();

    clickCard(cards()[0] as HTMLButtonElement);
    await flush();
    await flush();
    expect(node("detail").classList.contains("hidden")).toBe(false);

    window.history.replaceState({}, "", "/");
    window.dispatchEvent(new PopStateEvent("popstate"));
    await flush();
    expect(node("detail").classList.contains("hidden")).toBe(true);
    expect(node("catalog").classList.contains("hidden")).toBe(false);
    expect(window.scrollTo).toHaveBeenCalled();

    window.history.replaceState(
      { view: "profiles", profile: "profile_1" },
      "",
      "/?profile=profile_1",
    );
    window.dispatchEvent(new PopStateEvent("popstate"));
    await flush();
    await flush();
    expect(node("detail").classList.contains("hidden")).toBe(false);
    expect(node("d-title").textContent).toBe("Красные флаги");
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1")).toBe(2);
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1/prompts")).toBe(2);

    window.dispatchEvent(new PopStateEvent("popstate"));
    await flush();
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1")).toBe(2);
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1/prompts")).toBe(2);

    window.history.replaceState({}, "", "/?profile=profile_999");
    window.dispatchEvent(new PopStateEvent("popstate"));
    await flush();
    expect(node("toast").textContent).toBe(MESSAGES.profileMissing);
    expect(node("detail").classList.contains("hidden")).toBe(true);
    expect(window.location.search).toBe("");

    window.history.replaceState({}, "", "/?view=delivery");
    window.dispatchEvent(new PopStateEvent("popstate"));
    await flush();
    expect(node("view-delivery").classList.contains("hidden")).toBe(false);
  });

  it("does not fetch recipe journal or items for legacy profiles", async () => {
    const fetched = await boot();

    clickCard(cards()[0] as HTMLButtonElement);
    await flush();
    await flush();
    await flush();

    expect(node("detail").classList.contains("hidden")).toBe(false);
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1")).toBe(1);
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1/prompts")).toBe(1);
    expect(callsTo(fetched, "/api/v1/production/profiles/psychology/profile_1/items")).toBe(0);
    expect(callsTo(fetched, "/api/v1/production/profiles/psychology/profile_1/journal")).toBe(0);
    expect(node("pane-overview").textContent).not.toContain("Рецепт");
    expect(node("pane-overview").textContent).not.toContain("Журнал");
    expect(document.querySelectorAll("#detail [data-run-step]")).toHaveLength(0);
    expect(fetched.calls().every((call) => (call.init?.method ?? "GET") === "GET")).toBe(true);
  });

  it("opens recipe profiles with items and journal and renders read-only sections", async () => {
    const fetched = await boot({
      onRequest: (url, _init, method) => {
        if (method === "GET" && url.pathname === "/api/v1/content/profiles/profile_1") {
          return jsonResponse(recipeDetailPayload("profile_1"));
        }
        if (
          method === "GET" &&
          url.pathname === "/api/v1/production/profiles/psychology/profile_1/items"
        ) {
          return jsonResponse(productionItemsPayload());
        }
        if (
          method === "GET" &&
          url.pathname === "/api/v1/production/profiles/psychology/profile_1/journal"
        ) {
          return jsonResponse(productionJournalPayload());
        }
        return undefined;
      },
    });

    clickCard(cards()[0] as HTMLButtonElement);
    await flush();
    await flush();
    await flush();
    await flush();

    expect(node("detail").classList.contains("hidden")).toBe(false);
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1")).toBe(1);
    expect(callsTo(fetched, "/api/v1/content/profiles/profile_1/prompts")).toBe(1);
    expect(callsTo(fetched, "/api/v1/production/profiles/psychology/profile_1/items")).toBe(1);
    expect(callsTo(fetched, "/api/v1/production/profiles/psychology/profile_1/journal")).toBe(1);
    expect(node("pane-overview").textContent).toContain("Рецепт");
    expect(node("pane-overview").textContent).toContain("main · video");
    expect(node("pane-overview").textContent).toContain("llm_step · llm · llm");
    expect(node("pane-overview").textContent).toContain("Журнал");
    expect(node("pane-overview").textContent).toContain("Плохой кадр: проверка не прошла");
    expect(node("pane-overview").querySelectorAll("[data-run-step]")).toHaveLength(3);

    node("d-tabs").querySelector<HTMLButtonElement>('[data-tab="pipeline"]')?.click();
    expect(node("pane-pipeline").textContent).toContain("Проверки");
    expect(node("pane-pipeline").textContent).toContain("параметры: width=1080");
    expect(node("pane-pipeline").textContent).toContain("проходной балл ≥ 80");
    expect(
      document.querySelectorAll(
        "#detail textarea, #detail input, #detail select, #detail [contenteditable='true']",
      ),
    ).toHaveLength(0);
    expect(fetched.calls().every((call) => (call.init?.method ?? "GET") === "GET")).toBe(true);
  });

  it("runs recipe steps manually and shows 202, 503, 422 and network results", async () => {
    let mode: "ok" | "noflow" | "503" | "422" | "network" = "ok";
    let runCalls = 0;
    const fetched = await boot({
      onRequest: (url, _init, method) => {
        if (method === "GET" && url.pathname === "/api/v1/content/profiles/profile_1") {
          return jsonResponse(recipeDetailPayload("profile_1"));
        }
        if (
          method === "GET" &&
          url.pathname === "/api/v1/production/profiles/psychology/profile_1/items"
        ) {
          return jsonResponse(emptyProductionItemsPayload());
        }
        if (
          method === "GET" &&
          url.pathname === "/api/v1/production/profiles/psychology/profile_1/journal"
        ) {
          return jsonResponse(emptyProductionJournalPayload());
        }
        if (
          method === "POST" &&
          url.pathname === "/api/v1/production/steps/psychology/profile_1/llm_step/run"
        ) {
          runCalls += 1;
          if (mode === "network") {
            throw new TypeError("offline");
          }
          if (mode === "503") {
            return jsonResponse({ detail: "tick deployment failed" }, 503);
          }
          if (mode === "422") {
            return jsonResponse({ detail: "legacy step is not runnable" }, 422);
          }
          return jsonResponse(stepRunPayload(mode === "noflow" ? { flow_run_id: null } : {}));
        }
        return undefined;
      },
    });

    clickCard(cards()[0] as HTMLButtonElement);
    await flush();
    await flush();
    await flush();
    await flush();

    const button = node("pane-overview").querySelector<HTMLButtonElement>(
      '[data-run-step="llm_step"]',
    );
    const result = node("pane-overview").querySelector<HTMLElement>('[data-run-result="llm_step"]');
    expect(button?.textContent).toBe("Выполнить");

    button?.click();
    await flush();
    expect(result?.textContent).toBe("Запущено · flow-run-1");
    const post = fetched.calls().find((call) => call.init?.method === "POST");
    expect(post?.url).toBe("/api/v1/production/steps/psychology/profile_1/llm_step/run");
    expect(post?.init?.method).toBe("POST");

    mode = "noflow";
    button?.click();
    await flush();
    expect(result?.textContent).toBe("Запущено");

    mode = "503";
    button?.click();
    await flush();
    expect(result?.textContent).toBe("Ошибка старта: tick deployment failed");

    mode = "422";
    button?.click();
    await flush();
    expect(result?.textContent).toBe("legacy step is not runnable");

    mode = "network";
    button?.click();
    await flush();
    expect(result?.textContent).toBe(MESSAGES.offline);

    mode = "ok";
    button?.click();
    button?.click();
    await flush();
    await flush();
    expect(runCalls).toBe(7);
    expect(result?.textContent).toBe("Запущено · flow-run-1");

    expect(node("detail").classList.contains("hidden")).toBe(false);
    expect(node("pane-overview").textContent).toContain("Рецепт");
    expect(node("pane-overview").querySelectorAll("[data-run-step]")).toHaveLength(3);
    const mutations = fetched
      .calls()
      .filter((call) => call.init?.method !== undefined && call.init.method !== "GET");
    expect(mutations).toHaveLength(7);
    expect(
      mutations.every(
        (call) =>
          call.init?.method === "POST" &&
          call.url === "/api/v1/production/steps/psychology/profile_1/llm_step/run",
      ),
    ).toBe(true);
    expect(
      fetched.calls().some((call) => call.url.includes("/reset") || call.url.includes("/mode")),
    ).toBe(false);
  });

  it("keeps recipe detail open and reports journal fetch errors", async () => {
    await boot({
      onRequest: (url, _init, method) => {
        if (method === "GET" && url.pathname === "/api/v1/content/profiles/profile_1") {
          return jsonResponse(recipeDetailPayload("profile_1"));
        }
        if (
          method === "GET" &&
          url.pathname === "/api/v1/production/profiles/psychology/profile_1/items"
        ) {
          return jsonResponse({ detail: "items unavailable" }, 500);
        }
        if (
          method === "GET" &&
          url.pathname === "/api/v1/production/profiles/psychology/profile_1/journal"
        ) {
          return jsonResponse(emptyProductionJournalPayload());
        }
        return undefined;
      },
    });

    clickCard(cards()[0] as HTMLButtonElement);
    await flush();
    await flush();
    await flush();
    await flush();

    expect(node("detail").classList.contains("hidden")).toBe(false);
    expect(node("pane-overview").textContent).toContain("Рецепт");
    expect(node("pane-overview").textContent).toContain("Журнал недоступен: items unavailable");
  });

  it("leaves an open detail when popstate navigates to another view", async () => {
    window.history.replaceState({}, "", "/?profile=profile_1");
    await boot();
    expect(node("detail").classList.contains("hidden")).toBe(false);

    window.history.replaceState({}, "", "/?view=settings");
    window.dispatchEvent(new PopStateEvent("popstate"));

    expect(node("detail").classList.contains("hidden")).toBe(true);
    expect(node("catalog").classList.contains("hidden")).toBe(false);
    expect(node("view-settings").classList.contains("hidden")).toBe(false);
    expect(node("page-title").textContent).toBe("Настройки");
  });
});

describe("delivery and settings wiring", () => {
  it("submits a delivery job and reloads profiles, stock and archives afterwards", async () => {
    const fetched = await boot();
    navigate("delivery");
    await flush();

    document.querySelector<HTMLButtonElement>('#source-segmented [data-source="profile"]')?.click();
    const select = node<HTMLSelectElement>("delivery-profile");
    expect(select.disabled).toBe(false);
    select.selectedIndex = 2;
    select.dispatchEvent(new Event("change"));
    const count = node<HTMLInputElement>("delivery-count");
    count.value = "99";

    node<HTMLButtonElement>("build-zip").click();
    await flush();
    await flush();

    const post = fetched.calls().find((call) => call.url === "/api/v1/content/deliveries/link");
    expect(post?.init?.method).toBe("POST");
    expect(bodyOf(post?.init)).toEqual({
      profile: "profile_2",
      count: 5,
      request_id: expect.stringMatching(
        /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
      ),
    });
    expect(count.value).toBe("5");
    expect(node("toast").textContent).toBe("Архив готов — скачайте его по ссылке.");
    expect(callsTo(fetched, "/api/v1/content/profiles")).toBe(2);
    expect(callsTo(fetched, "/api/v1/stock")).toBe(2);
    expect(callsTo(fetched, "/api/v1/content/archives")).toBe(2);
    expect(callsTo(fetched, "/api/v1/content/settings/overview")).toBe(1);
  });

  it("renders settings groups read-only from the API response", async () => {
    await boot();
    navigate("settings");
    await flush();

    const groups = Array.from(
      document.querySelectorAll<HTMLDetailsElement>("#view-settings details"),
    );
    expect(groups).toHaveLength(6);
    expect(groups[0]?.querySelector(".set-key")?.textContent).toBe("run.batch");
    expect(groups[5]?.open).toBe(false);
    const secretRow = Array.from(groups[5]?.querySelectorAll(".set-row") ?? []).find(
      (row) => row.querySelector(".set-key")?.textContent === "OPENAI_API_KEY",
    );
    expect(secretRow?.querySelector(".set-val")?.textContent).toContain("скрыт");
    expect(groups[5]?.textContent).not.toContain("SUPER_SECRET_TOKEN_VALUE");
  });
});

describe("pause and supplier wiring", () => {
  it("switches a profile mode and resets its guard from the detail header", async () => {
    const fetched = await boot();
    clickCard(cards()[0] as HTMLButtonElement);
    await flush();
    await flush();
    await flush();

    expect(node("detail").classList.contains("hidden")).toBe(false);
    expect(node("d-mode").textContent).toBe("▶ Запустить");
    expect(node("d-mode-label").textContent).toBe("manual");
    expect(node("d-trip").classList.contains("hidden")).toBe(false);

    node<HTMLButtonElement>("d-mode").click();
    await flush();
    await flush();
    await flush();

    const put = fetched
      .calls()
      .find((call) => call.init?.method === "PUT" && call.url.endsWith("/mode"));
    expect(put?.url).toBe("/api/v1/production/profiles/psychology/profile_1/mode");
    expect(bodyOf(put?.init)).toEqual({ mode: "auto" });
    expect(node("d-mode").textContent).toBe("⏸ Пауза");
    expect(node("d-mode-label").textContent).toBe("auto");
    expect(callsTo(fetched, "/api/v1/content/profiles")).toBe(2);
    expect(callsTo(fetched, "/api/v1/production/suppliers")).toBe(2);

    node<HTMLButtonElement>("d-reset").click();
    await flush();
    await flush();

    const reset = fetched
      .calls()
      .find((call) => call.init?.method === "POST" && call.url.endsWith("/reset"));
    expect(reset?.url).toBe("/api/v1/production/profiles/psychology/profile_1/reset");
    expect(node("d-trip").classList.contains("hidden")).toBe(true);
    expect(node("d-trip-text").textContent).toBe("");
    expect(node("toast").textContent).toBe("Предохранитель сброшен");
    expect(callsTo(fetched, "/api/v1/content/profiles")).toBe(3);
    expect(callsTo(fetched, "/api/v1/production/suppliers")).toBe(3);
  });

  it("toggles, resets and runs supplier steps from the suppliers tab", async () => {
    const fetched = await boot();
    navigate("suppliers");
    await flush();

    expect(node("page-title").textContent).toBe("Поставщики");
    expect(node("view-suppliers").classList.contains("hidden")).toBe(false);
    const card = document.querySelector<HTMLElement>('#supplier-list [data-supplier="h3_square"]');
    expect(card?.querySelector("[data-supplier-toggle]")?.textContent).toBe("▶ Запустить");
    expect(card?.querySelector(".trip-line")?.textContent).toContain("guard: пустой ответ");

    card?.querySelector<HTMLButtonElement>("[data-supplier-toggle]")?.click();
    await flush();
    await flush();
    await flush();

    const puts = fetched.calls().filter((call) => call.init?.method === "PUT");
    expect(puts.map((call) => call.url)).toEqual([
      "/api/v1/production/suppliers/h3_square/server/mode",
      "/api/v1/production/suppliers/h3_square/comfy/mode",
      "/api/v1/production/suppliers/h3_square/download/mode",
      "/api/v1/production/suppliers/h3_square/stash/mode",
    ]);
    expect(puts.map((call) => bodyOf(call.init))).toEqual([
      { mode: "auto" },
      { mode: "auto" },
      { mode: "auto" },
      { mode: "auto" },
    ]);
    expect(node("toast").textContent).toBe("Режим: auto");
    expect(callsTo(fetched, "/api/v1/production/suppliers")).toBe(2);

    document
      .querySelector<HTMLButtonElement>('[data-supplier="h3_square"] [data-supplier-reset]')
      ?.click();
    await flush();
    await flush();
    await flush();

    const posts = fetched
      .calls()
      .filter(
        (call) =>
          call.init?.method === "POST" &&
          call.url.startsWith("/api/v1/production/suppliers/h3_square/"),
      );
    expect(posts.map((call) => call.url)).toEqual([
      "/api/v1/production/suppliers/h3_square/server/reset",
      "/api/v1/production/suppliers/h3_square/comfy/reset",
      "/api/v1/production/suppliers/h3_square/download/reset",
      "/api/v1/production/suppliers/h3_square/stash/reset",
    ]);
    expect(node("toast").textContent).toBe("Предохранитель сброшен");
    expect(callsTo(fetched, "/api/v1/production/suppliers")).toBe(3);

    document
      .querySelector<HTMLButtonElement>(
        '[data-supplier="h3_square"] [data-run-supplier-step="server"]',
      )
      ?.click();
    await flush();
    await flush();

    const run = fetched
      .calls()
      .find(
        (call) =>
          call.init?.method === "POST" &&
          call.url === "/api/v1/production/suppliers/h3_square/server/run",
      );
    expect(run).toBeDefined();
    expect(
      document.querySelector<HTMLElement>('[data-supplier="h3_square"] [data-run-result="server"]')
        ?.textContent,
    ).toBe("Запущено · flow-run-1");
  });
});
