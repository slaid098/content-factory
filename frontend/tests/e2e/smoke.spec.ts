import { expect, type Locator, type Route, test } from "@playwright/test";

import {
  archivesPayload,
  productionItemsPayload,
  productionJournalPayload,
  profileDetailPayload,
  profilesPayload,
  promptsPayload,
  recipeDetailPayload,
  settingsOverviewPayload,
  stockPayload,
  suppliersPayload,
} from "./parity-fixtures";

const FROZEN_MS = Date.parse("2026-12-15T19:36:00Z");
const READY_JOB = {
  request_id: "33333333-3333-4333-8333-333333333333",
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

interface ApiCall {
  method: string;
  path: string;
  body: unknown;
}

interface MockOptions {
  before?: (info: { route: Route; method: string; path: string }) => Promise<boolean> | boolean;
}

function jsonRoute(body: unknown, status = 200) {
  return {
    status,
    contentType: "application/json",
    headers: { "cache-control": "no-store" },
    body: JSON.stringify(body),
  };
}

async function mockApi(
  page: import("@playwright/test").Page,
  options: MockOptions = {},
): Promise<{ calls: ApiCall[] }> {
  const calls: ApiCall[] = [];
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const method = request.method();
    let body: unknown;
    if (method === "POST") {
      try {
        body = request.postDataJSON();
      } catch {
        body = undefined;
      }
    }
    calls.push({ method, path, body });
    if (options.before && (await options.before({ route, method, path }))) {
      return;
    }
    if (path === "/api/v1/stock") {
      await route.fulfill(jsonRoute(stockPayload()));
      return;
    }
    if (path === "/api/v1/content/archives") {
      await route.fulfill(jsonRoute(archivesPayload()));
      return;
    }
    if (path === "/api/v1/content/settings/overview") {
      await route.fulfill(jsonRoute(settingsOverviewPayload()));
      return;
    }
    if (path === "/api/v1/production/suppliers") {
      await route.fulfill(jsonRoute(suppliersPayload()));
      return;
    }
    if (path.startsWith("/api/v1/production/suppliers/")) {
      if (method === "POST" && path.endsWith("/run")) {
        await route.fulfill(
          jsonRoute({ profile_id: "supplier/h3_square", step: "server", status: "started" }),
        );
        return;
      }
      await route.fulfill(jsonRoute({ steps: [] }));
      return;
    }
    if (path.startsWith("/api/v1/production/profiles/")) {
      await route.fulfill(jsonRoute({ steps: [] }));
      return;
    }
    if (path === "/api/v1/content/profiles") {
      await route.fulfill(jsonRoute(profilesPayload(url.searchParams)));
      return;
    }
    if (path.startsWith("/api/v1/content/profiles/")) {
      const rest = path
        .slice("/api/v1/content/profiles/".length)
        .split("/")
        .map((part) => decodeURIComponent(part));
      if (rest.at(-1) === "prompts") {
        const id = rest.slice(0, -1).join("/");
        const payload = promptsPayload(id);
        await route.fulfill(
          payload === null ? jsonRoute({ detail: "profile not found" }, 404) : jsonRoute(payload),
        );
        return;
      }
      const payload = profileDetailPayload(rest.join("/"));
      await route.fulfill(
        payload === null ? jsonRoute({ detail: "profile not found" }, 404) : jsonRoute(payload),
      );
      return;
    }
    if (path === "/api/v1/content/deliveries/link" && method === "POST") {
      await route.fulfill(jsonRoute(READY_JOB));
      return;
    }
    if (path.startsWith("/api/v1/content/deliveries/")) {
      await route.fulfill(jsonRoute(READY_JOB));
      return;
    }
    await route.fulfill(jsonRoute({ detail: "not found" }, 404));
  });
  return { calls };
}

function countCalls(calls: ApiCall[], path: string, method = "GET"): number {
  return calls.filter((call) => call.path === path && call.method === method).length;
}

async function activate(locator: Locator, hasTouch: boolean): Promise<void> {
  if (hasTouch) {
    await locator.tap();
  } else {
    await locator.click();
  }
}

test("renders mockup catalog, controls and read-only settings without errors", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") {
      errors.push(message.text());
    }
  });
  await page.addInitScript(() => {
    Reflect.set(window, "__cardSnapshots", []);
    document.addEventListener("DOMContentLoaded", () => {
      const list = document.getElementById("profile-list");
      if (!list) {
        return;
      }
      const record = () => {
        const count = list.querySelectorAll(".card").length;
        if (count === 0) {
          return;
        }
        const key = `${count}:${list.textContent?.length ?? 0}`;
        const snapshots = Reflect.get(window, "__cardSnapshots");
        if (Array.isArray(snapshots) && snapshots.at(-1) !== key) {
          snapshots.push(key);
        }
      };
      record();
      const observer = new MutationObserver(record);
      observer.observe(list, { childList: true, subtree: true, characterData: true });
    });
  });
  await page.clock.setFixedTime(FROZEN_MS);
  const api = await mockApi(page);

  await page.goto("/");
  await expect(page.locator("#profile-list .card")).toHaveCount(4);

  await expect(page).toHaveTitle("Content Factory");
  await expect(page.locator(".brand")).toHaveText("CONTENT FACTORY");
  await expect(page.locator("[data-nav]")).toHaveText([
    "Профили",
    "Поставщики",
    "Выдача",
    "Настройки",
  ]);
  await expect(page.locator("[data-nav='profiles']")).toHaveClass(/active/);
  await expect(page.locator("#page-title")).toHaveText("Профили");
  await expect(page.locator("#profile-count")).toHaveText("4 профиля");
  await expect(page.locator("#filters-toggle")).toContainText("Фильтры · 0");
  await expect(page.locator("#filters-panel")).toBeHidden();
  await expect(page.locator("#view-suppliers")).toHaveClass(/hidden/);
  await expect(page.locator("#view-delivery")).toHaveClass(/hidden/);
  await expect(page.locator("#view-settings")).toHaveClass(/hidden/);

  const cards = page.locator("#profile-list .card");
  await expect(cards.nth(0).locator(".profile-num")).toHaveText("Профиль 1");
  await expect(cards.nth(0).locator(".card-title")).toHaveText("Красные флаги");
  await expect(cards.nth(0).locator(".type-tag")).toHaveText("Шортсы");
  await expect(cards.nth(0).locator(".mode-tag")).toHaveText("manual");
  await expect(cards.nth(0).locator(".trip-line")).toContainText("guard: ошибки подряд");
  await expect(cards.nth(0).locator(".stock")).toHaveText("0 / 10");
  await expect(cards.nth(0).locator(".fact-grid .spec-val")).toHaveText([
    "dating_video · main",
    "видео 10 · текст 3 · QA 2",
    "Clef · Jade · check_video",
    "Генерация → Текст → Сборка",
  ]);
  await expect(cards.nth(1).locator(".card-title")).toHaveText("Давай знакомиться");
  await expect(cards.nth(2).locator(".type-tag")).toHaveText("Посты");
  await expect(cards.nth(3).locator(".type-tag")).toHaveText("Шортсы");
  await expect(
    page.locator("#profiles-shorts, #profiles-posts, .profile-open, .profile-gear"),
  ).toHaveCount(0);
  expect(await cards.evaluateAll((nodes) => nodes.every((node) => node.tagName === "BUTTON"))).toBe(
    true,
  );
  const heights = await cards.evaluateAll((nodes) =>
    nodes.map((node) => node.getBoundingClientRect().height),
  );
  expect(heights.every((height) => height >= 44)).toBe(true);

  const snapshots = await page.evaluate(() => Reflect.get(window, "__cardSnapshots"));
  expect(Array.isArray(snapshots)).toBe(true);
  expect(snapshots).toHaveLength(1);
  expect(String(snapshots?.[0])).toMatch(/^4:/);

  await expect(page.locator("#view-settings details")).toHaveCount(6);
  await expect(page.locator("#view-settings")).toContainText("Только чтение.");
  expect(await page.locator("#view-settings .set-row").count()).toBeGreaterThan(0);
  await expect(
    page.locator("#view-settings input, #view-settings select, #view-settings textarea"),
  ).toHaveCount(0);
  await expect(page.locator("#view-settings button")).toHaveCount(0);
  const secretRow = page
    .locator("#view-settings .set-row")
    .filter({ has: page.locator(".set-key", { hasText: "OPENAI_API_KEY" }) });
  await expect(secretRow.locator(".set-val")).toContainText("скрыт");
  await expect(page.locator("#view-settings")).not.toContainText("SUPER_SECRET_TOKEN_VALUE");

  await expect(page.locator("#supplier-list .supplier-card")).toHaveCount(2);
  await page.locator('[data-nav="suppliers"]').click();
  await expect(page.locator("#page-title")).toHaveText("Поставщики");
  await expect(page.locator("#view-suppliers")).not.toHaveClass(/hidden/);
  await expect(page.locator("#view-profiles")).toHaveClass(/hidden/);
  const supplierCards = page.locator("#supplier-list .supplier-card");
  await expect(supplierCards.nth(0).locator(".card-title")).toHaveText("h3_square");
  await expect(supplierCards.nth(0).locator("[data-supplier-toggle]")).toHaveText("▶ Запустить");
  await expect(supplierCards.nth(1).locator("[data-supplier-toggle]")).toHaveText("⏸ Пауза");
  await expect(supplierCards.nth(1).locator(".supplier-prompts")).toContainText(
    "Сцена для ролика о знакомствах",
  );
  await expect(supplierCards.nth(1).locator(".supplier-prompts")).toContainText(
    "very-long-unbroken-token",
  );
  await expect(supplierCards.nth(1)).toContainText("very-long-unbroken-description");
  const supplierOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(supplierOverflow).toBeLessThanOrEqual(18);
  await expect(supplierCards.nth(1).locator(".supplier-variants")).toContainText("raw 2");
  const backgrounds = await page.evaluate(() => {
    const nodes = [document.documentElement, document.body, document.getElementById("cf")];
    return nodes.map((node) => {
      if (node === null) {
        return "missing";
      }
      return getComputedStyle(node).backgroundColor;
    });
  });
  expect(backgrounds.every((color) => color !== "rgb(255, 255, 255)")).toBe(true);
  expect(backgrounds.every((color) => color !== "rgba(0, 0, 0, 0)")).toBe(true);
  await page.locator('[data-nav="profiles"]').click();
  await expect(page.locator("#page-title")).toHaveText("Профили");

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(overflow).toBeLessThanOrEqual(18);
  expect(api.calls.filter((call) => call.path === "/api/v1/content/profiles")).toHaveLength(1);
  expect(api.calls.some((call) => call.path.startsWith("/api/v1/content/profiles/profile_"))).toBe(
    false,
  );
  expect(api.calls.every((call) => call.method === "GET")).toBe(true);
  expect(errors).toEqual([]);
});

test("opens detail from the card body without flash, focus jump or duplicate fetch", async ({
  page,
}, testInfo) => {
  const hasTouch = testInfo.project.use.hasTouch === true;
  let releaseGate = (): void => {};
  const gate = new Promise<void>((resolve) => {
    releaseGate = resolve;
  });
  let detailStartedResolve = (): void => {};
  const detailStarted = new Promise<void>((resolve) => {
    detailStartedResolve = resolve;
  });
  let promptsStartedResolve = (): void => {};
  const promptsStarted = new Promise<void>((resolve) => {
    promptsStartedResolve = resolve;
  });
  let hold = true;
  const api = await mockApi(page, {
    before: async ({ method, path }) => {
      if (
        hold &&
        method === "GET" &&
        (path === "/api/v1/content/profiles/profile_1" ||
          path === "/api/v1/content/profiles/profile_1/prompts")
      ) {
        if (path === "/api/v1/content/profiles/profile_1") {
          detailStartedResolve();
        } else {
          promptsStartedResolve();
        }
        await gate;
      }
      return false;
    },
  });
  await page.clock.setFixedTime(FROZEN_MS);
  await page.goto("/");
  await expect(page.locator("#profile-list .card")).toHaveCount(4);

  const target = page.locator("#profile-list .card:nth-child(1) .spec-grid");
  await target.scrollIntoViewIfNeeded();
  const beforeScroll = await page.evaluate(() => {
    const max = document.documentElement.scrollHeight - window.innerHeight;
    window.scrollTo(0, Math.min(60, Math.max(max, 0)));
    return window.scrollY;
  });

  await activate(target, hasTouch);
  await Promise.all([detailStarted, promptsStarted]);
  await expect(page.locator("#detail")).toHaveClass(/hidden/);
  await expect(page.locator("#catalog")).not.toHaveClass(/hidden/);
  await expect(page.locator("#profile-list .card")).toHaveCount(4);
  await expect(page.locator("#d-title")).toHaveText("");
  await expect(page.locator("#back")).not.toBeFocused();
  expect(new URL(page.url()).search).toBe("");
  expect(await page.evaluate(() => window.scrollY)).toBe(beforeScroll);
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_1")).toBe(1);
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_1/prompts")).toBe(1);

  await activate(target, hasTouch);
  await expect(page.locator("#detail")).toHaveClass(/hidden/);
  await expect(page.locator("#catalog")).not.toHaveClass(/hidden/);
  expect(new URL(page.url()).search).toBe("");
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_1")).toBe(1);
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_1/prompts")).toBe(1);

  hold = false;
  releaseGate();
  await expect(page.locator("#detail")).not.toHaveClass(/hidden/);
  await expect(page.locator("#d-title")).toHaveText("Красные флаги");
  await expect(page.locator("#d-num")).toHaveText("Профиль 1");
  await expect(page.locator("#d-type")).toHaveText("Шортсы");
  await expect(page.locator("#d-stock")).toHaveText("0 / 10");
  expect(new URL(page.url()).search).toBe("?profile=profile_1");
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_1")).toBe(1);
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_1/prompts")).toBe(1);
  await expect(page.locator("#pane-overview .overview-grid .desc")).toContainText(
    "Психологические шортсы",
  );
  await expect(page.locator("#pane-overview a.yt-binding")).toHaveText("Красные флаги · RU ↗");

  await page.locator('#d-tabs button[data-tab="prompts"]').click();
  await expect(page.locator("#pane-prompts .chips .chip")).toHaveCount(3);
  await expect(page.locator("#pane-prompts .prompt-body-head .badge")).toHaveText("read-only");
  await expect(page.locator("#pane-prompts .prompt-text")).toContainText(
    "Абстрактная тёмная сцена",
  );
  await expect(
    page.locator(
      "#detail textarea, #detail input, #detail select, #detail [contenteditable='true']",
    ),
  ).toHaveCount(0);

  await page.locator('#d-tabs button[data-tab="pipeline"]').click();
  await expect(page.locator("#pane-pipeline .stage")).toHaveCount(6);
  await expect(page.locator("#pane-pipeline .stage").first().locator("h3")).toHaveText("Генерация");
  await expect(
    page.locator("#pane-pipeline .stage").first().locator(".check-line").first(),
  ).toContainText("script");

  await page.locator("#back").click();
  await expect(page.locator("#detail")).toHaveClass(/hidden/);
  await expect(page.locator("#catalog")).not.toHaveClass(/hidden/);
  expect(new URL(page.url()).search).toBe("");
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(beforeScroll);
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_1")).toBe(1);
});

test("supports keyboard open, browser history and canonical deep links", async ({ page }) => {
  await page.clock.setFixedTime(FROZEN_MS);
  const api = await mockApi(page);
  await page.goto("/");
  await expect(page.locator("#profile-list .card")).toHaveCount(4);

  await page.locator("#profile-list .card").first().focus();
  await page.keyboard.press("Enter");
  await expect(page.locator("#detail")).not.toHaveClass(/hidden/);
  await expect(page.locator("#d-title")).toHaveText("Красные флаги");
  expect(new URL(page.url()).search).toBe("?profile=profile_1");
  expect(await page.evaluate(() => document.activeElement?.id)).toBe("back");
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_1")).toBe(1);
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_1/prompts")).toBe(1);

  await page.goBack();
  await expect(page.locator("#detail")).toHaveClass(/hidden/);
  await expect(page.locator("#catalog")).not.toHaveClass(/hidden/);
  expect(new URL(page.url()).search).toBe("");
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_1")).toBe(1);

  await page.goForward();
  await expect(page.locator("#detail")).not.toHaveClass(/hidden/);
  await expect(page.locator("#d-title")).toHaveText("Красные флаги");
  expect(new URL(page.url()).search).toBe("?profile=profile_1");
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_1")).toBe(2);
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_1/prompts")).toBe(2);

  await page.goto("/?profile=profile_2");
  await expect(page.locator("#detail")).not.toHaveClass(/hidden/);
  await expect(page.locator("#d-title")).toHaveText("Давай знакомиться");
  expect(new URL(page.url()).search).toBe("?profile=profile_2");
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_2")).toBe(1);
  expect(countCalls(api.calls, "/api/v1/content/profiles/profile_2/prompts")).toBe(1);
  expect(countCalls(api.calls, "/api/v1/content/profiles/dating/profile_2")).toBe(0);

  await page.goto("/?profile=dating/profile_2");
  await expect(page.locator("#toast")).toHaveText("Профиль не найден.");
  await expect(page.locator("#toast")).toHaveClass(/show/);
  expect(new URL(page.url()).search).toBe("");
  await expect(page.locator("#detail")).toHaveClass(/hidden/);
  await expect(page.locator("#catalog")).not.toHaveClass(/hidden/);
  expect(countCalls(api.calls, "/api/v1/content/profiles/dating/profile_2")).toBe(0);

  await page.goto("/?profile=profile_999");
  await expect(page.locator("#toast")).toHaveText("Профиль не найден.");
  await expect(page.locator("#toast")).toHaveClass(/show/);
  expect(new URL(page.url()).search).toBe("");
  await expect(page.locator("#detail")).toHaveClass(/hidden/);
  await expect(page.locator("#catalog")).not.toHaveClass(/hidden/);
  await expect(page.locator("#profile-list .card")).toHaveCount(4);
  expect(api.calls.some((call) => call.path.includes("profile_999"))).toBe(false);
});

test("renders read-only recipe, checks and journal and runs a recipe step manually", async ({
  page,
}) => {
  let runCalls = 0;
  const api = await mockApi(page, {
    before: async ({ route, method, path }) => {
      if (method === "GET" && path === "/api/v1/content/profiles/profile_1") {
        await route.fulfill(jsonRoute(recipeDetailPayload("profile_1")));
        return true;
      }
      if (method === "GET" && path === "/api/v1/production/profiles/psychology/profile_1/items") {
        await route.fulfill(jsonRoute(productionItemsPayload()));
        return true;
      }
      if (method === "GET" && path === "/api/v1/production/profiles/psychology/profile_1/journal") {
        await route.fulfill(jsonRoute(productionJournalPayload()));
        return true;
      }
      if (
        method === "POST" &&
        path === "/api/v1/production/steps/psychology/profile_1/llm_step/run"
      ) {
        runCalls += 1;
        await route.fulfill(
          runCalls === 1
            ? jsonRoute({
                profile_id: "profile_1",
                step: "llm_step",
                status: "started",
                flow_run_id: "flow-run-1",
              })
            : jsonRoute({ detail: "tick start failed" }, 503),
        );
        return true;
      }
      return false;
    },
  });
  await page.clock.setFixedTime(FROZEN_MS);
  await page.goto("/");
  await expect(page.locator("#profile-list .card")).toHaveCount(4);

  await page.locator("#profile-list .card").first().locator(".card-title").click();
  await expect(page.locator("#detail")).not.toHaveClass(/hidden/);
  await expect(page.locator("#d-title")).toHaveText("Красные флаги");
  await expect(page.locator("#pane-overview")).toContainText("Рецепт");
  await expect(page.locator('#pane-overview [data-section="recipe"] .flow .step')).toHaveText([
    "llm_step · llm · llm",
    "local_step · prompts · local",
    "gen_step · comfy · generate",
  ]);
  await expect(page.locator("#pane-overview")).toContainText("Журнал");
  await expect(page.locator("#pane-overview")).toContainText("Плохой кадр: проверка не прошла");
  await expect(
    page.locator(
      "#detail textarea, #detail input, #detail select, #detail [contenteditable='true']",
    ),
  ).toHaveCount(0);
  await expect(page.locator("#pane-overview [data-run-step]")).toHaveCount(3);

  await page.locator('#pane-overview [data-run-step="llm_step"]').click();
  await expect(page.locator('#pane-overview [data-run-result="llm_step"]')).toHaveText(
    "Запущено · flow-run-1",
  );
  await page.locator('#pane-overview [data-run-step="llm_step"]').click();
  await expect(page.locator('#pane-overview [data-run-result="llm_step"]')).toHaveText(
    "Ошибка старта: tick start failed",
  );

  await page.locator('#d-tabs button[data-tab="pipeline"]').click();
  await expect(page.locator("#pane-pipeline")).toContainText("Проверки");
  await expect(page.locator('#pane-pipeline [data-check-id="judge"]')).toContainText(
    "Судья текста",
  );
  await expect(page.locator('#pane-pipeline [data-check-id="judge"]')).toContainText(
    "параметры: attempts=2",
  );
  await expect(page.locator('#pane-pipeline [data-check-id="judge"]')).toContainText(
    "проходной балл ≥ 80",
  );
  await expect(page.locator('#pane-pipeline [data-check-id="judge"]')).toContainText(
    "критерии: hook, punch",
  );
  await expect(
    page.locator("#pane-pipeline textarea, #pane-pipeline input, #pane-pipeline select"),
  ).toHaveCount(0);

  expect(countCalls(api.calls, "/api/v1/production/profiles/psychology/profile_1/items")).toBe(1);
  expect(countCalls(api.calls, "/api/v1/production/profiles/psychology/profile_1/journal")).toBe(1);
  expect(
    api.calls.filter(
      (call) =>
        call.method === "POST" &&
        call.path === "/api/v1/production/steps/psychology/profile_1/llm_step/run",
    ),
  ).toHaveLength(2);
});

test("shows delivery archives and job flow without delete, settings stay read-only", async ({
  page,
}, testInfo) => {
  await page.clock.setFixedTime(FROZEN_MS);
  const api = await mockApi(page);
  await page.goto("/");
  await expect(page.locator("#profile-list .card")).toHaveCount(4);

  await page.locator('[data-nav="delivery"]').click();
  await expect(page.locator("#view-delivery")).not.toHaveClass(/hidden/);
  await expect(page.locator("#page-title")).toHaveText("Выдача");
  expect(new URL(page.url()).search).toBe("?view=delivery");
  await expect(page.locator("#view-delivery .strip")).toContainText(
    "Общетематичные · Русский100 / 100",
  );
  await expect(page.locator("#archive-rows tr")).toHaveCount(2);
  await expect(page.locator("#archive-rows tr").nth(0).locator(".expires")).toHaveText(
    "через 3 ч 30 мин",
  );
  await expect(page.locator("#archive-rows tr").nth(1).locator(".expires")).toHaveText(
    "через 23 ч 34 мин",
  );
  await expect(page.locator("#archive-rows a.dl").first()).toHaveAttribute(
    "href",
    "/api/v1/content/archives/ru/11111111-1111-4111-8111-111111111111.zip",
  );
  await expect(page.locator("#view-delivery")).toContainText(
    "Хранятся 24 часа и удаляются автоматически. Ручного удаления нет.",
  );
  await expect(
    page.locator("#view-delivery").getByRole("button", { name: /Удалить/i }),
  ).toHaveCount(0);
  const table = await page.evaluate(() => {
    const wrap = document.querySelector("#view-delivery .table-wrap");
    if (!(wrap instanceof HTMLElement)) {
      return null;
    }
    return {
      overflowX: getComputedStyle(wrap).overflowX,
      tableCount: wrap.querySelectorAll("table").length,
    };
  });
  expect(table).toEqual({ overflowX: "auto", tableCount: 1 });

  await page.locator('#source-segmented [data-source="profile"]').click();
  await expect(page.locator("#delivery-profile")).toBeEnabled();
  await page.locator("#delivery-profile").selectOption({ index: 2 });
  await page.locator("#delivery-count").fill("99");
  if (testInfo.project.use.hasTouch === true) {
    await page.locator("#build-zip").evaluate((element) => (element as HTMLButtonElement).click());
  } else {
    await page.locator("#build-zip").click();
  }
  await expect(page.locator("#toast")).toHaveText("Архив готов — скачайте его по ссылке.");
  const post = api.calls.find(
    (call) => call.method === "POST" && call.path === "/api/v1/content/deliveries/link",
  );
  expect(post?.body).toEqual({
    profile: "profile_2",
    count: 5,
    request_id: expect.stringMatching(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
    ),
  });
  await expect(page.locator("#delivery-count")).toHaveValue("5");
  await expect.poll(() => countCalls(api.calls, "/api/v1/content/profiles")).toBe(2);
  expect(countCalls(api.calls, "/api/v1/stock")).toBe(2);
  expect(countCalls(api.calls, "/api/v1/content/archives")).toBe(2);
  expect(countCalls(api.calls, "/api/v1/content/settings/overview")).toBe(1);

  await page.evaluate(() => window.scrollTo(0, 0));
  await page.locator('[data-nav="settings"]').click();
  await expect(page.locator("#view-settings")).not.toHaveClass(/hidden/);
  await expect(page.locator("#page-title")).toHaveText("Настройки");
  expect(new URL(page.url()).search).toBe("?view=settings");
  const groups = page.locator("#view-settings details");
  await expect(groups).toHaveCount(6);
  await expect(page.locator("#view-settings")).toContainText("Только чтение.");
  await expect(
    page.locator("#view-settings input, #view-settings select, #view-settings textarea"),
  ).toHaveCount(0);
  await expect(page.locator("#view-settings button")).toHaveCount(0);
  await expect(groups.nth(0)).toHaveAttribute("open", "");
  await expect(groups.nth(5)).not.toHaveAttribute("open", "");
  await groups.nth(5).locator("summary").click();
  await expect(groups.nth(5)).toHaveAttribute("open", "");
  const secretRow = page
    .locator("#view-settings .set-row")
    .filter({ has: page.locator(".set-key", { hasText: "OPENAI_API_KEY" }) });
  await expect(secretRow.locator(".set-val")).toContainText("скрыт");
  await expect(page.locator("#view-settings")).not.toContainText("SUPER_SECRET_TOKEN_VALUE");
  expect(api.calls.filter((call) => call.method !== "GET")).toEqual([post]);
});
