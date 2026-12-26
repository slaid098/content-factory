import { readFileSync } from "node:fs";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

import { expect, type Page, type TestInfo, test } from "@playwright/test";

import {
  archivesPayload,
  profileDetailPayload,
  profilesPayload,
  promptsPayload,
  settingsOverviewPayload,
  stockPayload,
  suppliersPayload,
} from "./parity-fixtures";

const MOCKUP_HTML = readFileSync(
  fileURLToPath(new URL("./mockup/approved.html", import.meta.url)),
  "utf8",
);
const MOCKUP_PATH = "/__mockup/approved.html";
const FROZEN_MS = Date.parse("2026-12-15T19:36:00Z");
const PROFILE_LIST_KEYS = ["profile_1", "profile_2", "profile_4", "profile_5"];

interface PagePair {
  app: Page;
  mockup: Page;
}

function jsonRoute(body: unknown, status = 200) {
  return {
    status,
    contentType: "application/json",
    headers: { "cache-control": "no-store" },
    body: JSON.stringify(body),
  };
}

async function handleApi(route: import("@playwright/test").Route): Promise<void> {
  const url = new URL(route.request().url());
  const path = url.pathname;
  if (path === "/api/v1/content/profiles") {
    await route.fulfill(jsonRoute(profilesPayload(url.searchParams)));
    return;
  }
  if (path.startsWith("/api/v1/content/profiles/")) {
    const rest = path.slice("/api/v1/content/profiles/".length);
    const segments = rest.split("/").map((part) => decodeURIComponent(part));
    if (segments.at(-1) === "prompts") {
      const id = segments.slice(0, -1).join("/");
      const body = promptsPayload(id);
      await route.fulfill(
        body === null ? jsonRoute({ detail: "profile not found" }, 404) : jsonRoute(body),
      );
      return;
    }
    const body = profileDetailPayload(segments.join("/"));
    await route.fulfill(
      body === null ? jsonRoute({ detail: "profile not found" }, 404) : jsonRoute(body),
    );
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
  if (path.startsWith("/api/v1/production/")) {
    await route.fulfill(jsonRoute({ steps: [] }));
    return;
  }
  if (path === "/api/v1/content/deliveries/link" && route.request().method() === "POST") {
    await route.fulfill(
      jsonRoute({
        request_id: "33333333-3333-4333-8333-333333333333",
        language: "ru",
        status: "building",
        type: "video",
      }),
    );
    return;
  }
  if (path.startsWith("/api/v1/content/deliveries/")) {
    await route.fulfill(
      jsonRoute({
        request_id: "33333333-3333-4333-8333-333333333333",
        language: "ru",
        status: "building",
        type: "video",
      }),
    );
    return;
  }
  await route.fulfill(jsonRoute({ detail: "not found" }, 404));
}

async function waitFor(
  page: Page,
  description: string,
  predicate: () => boolean,
  timeout = 15_000,
): Promise<void> {
  const started = Date.now();
  while (Date.now() - started < timeout) {
    if (await page.evaluate(predicate)) {
      return;
    }
    await delay(25);
  }
  throw new Error(`Timed out waiting for ${description}`);
}

const APP_READY = (): boolean => {
  const cards = document.querySelectorAll("#profile-list .card").length;
  const settingsRows = document.querySelectorAll("#view-settings .set-row").length;
  const archiveRows = document.querySelectorAll("#archive-rows tr").length;
  const suppliers = document.querySelectorAll("#supplier-list .supplier-card").length;
  const updated = document.querySelector(".top-right span")?.textContent ?? "";
  return (
    cards === 4 &&
    settingsRows > 0 &&
    archiveRows === 2 &&
    suppliers === 2 &&
    updated.includes("15.12.2026, 19:36")
  );
};

const MOCKUP_READY = (): boolean =>
  document.querySelectorAll("#profile-list .card").length === 4 &&
  document.querySelectorAll("#view-settings .set-row").length > 0 &&
  document.querySelectorAll("#archive-rows tr").length === 2 &&
  document.querySelectorAll("#supplier-list .supplier-card").length === 2;

async function preparePage(
  page: Page,
  path: string,
  isMockup: boolean,
  apiHandler: (route: import("@playwright/test").Route) => Promise<void> = handleApi,
): Promise<void> {
  await page.clock.setFixedTime(FROZEN_MS);
  await page.route("**/api/v1/**", apiHandler);
  if (isMockup) {
    await page.route("**/__mockup/approved.html", (route) =>
      route.fulfill({
        status: 200,
        contentType: "text/html; charset=utf-8",
        body: MOCKUP_HTML,
      }),
    );
  }
  await page.goto(path, { waitUntil: "load" });
  await waitFor(page, `${isMockup ? "mockup" : "app"} ready`, isMockup ? MOCKUP_READY : APP_READY);
}

async function openPair(
  context: import("@playwright/test").BrowserContext,
  page: Page,
): Promise<PagePair> {
  const mockup = await context.newPage();
  await preparePage(mockup, MOCKUP_PATH, true);
  await preparePage(page, "/", false);
  return { app: page, mockup };
}

async function snapshotDom(page: Page): Promise<string> {
  return page.evaluate(() => {
    type Canon = { tag: string; attrs: Array<[string, string]>; children: Array<Canon | string> };
    function canonical(element: Element): Canon {
      const attrs: Array<[string, string]> = [];
      for (const attribute of Array.from(element.attributes)) {
        if (attribute.name === "style" && attribute.value.trim() === "") {
          continue;
        }
        let value = attribute.value;
        if (attribute.name === "href" && element.matches("#archive-rows a.dl")) {
          value = "archive-link";
        }
        attrs.push([attribute.name, value]);
      }
      if (element instanceof HTMLInputElement) {
        attrs.push(["#value", element.value]);
      }
      if (element instanceof HTMLSelectElement) {
        attrs.push(["#selectedIndex", String(element.selectedIndex)]);
      }
      attrs.sort((left, right) => left[0].localeCompare(right[0]));
      const children: Array<Canon | string> = [];
      for (const child of Array.from(element.childNodes)) {
        if (child.nodeType === Node.TEXT_NODE) {
          const text = child.textContent ?? "";
          if (text.trim() === "") {
            continue;
          }
          const last = children.at(-1);
          if (typeof last === "string") {
            children[children.length - 1] = last + text;
          } else {
            children.push(text);
          }
        } else if (child.nodeType === Node.ELEMENT_NODE) {
          children.push(canonical(child as Element));
        }
      }
      return { tag: element.tagName.toLowerCase(), attrs, children };
    }
    const root = document.querySelector("#cf");
    if (root === null) {
      throw new Error("missing #cf");
    }
    return JSON.stringify(canonical(root));
  });
}

function firstDifference(expected: unknown, actual: unknown, path = "cf"): string | null {
  if (typeof expected !== typeof actual) {
    return `${path}: expected ${typeof expected}, got ${typeof actual}`;
  }
  if (expected === null || actual === null) {
    return expected === actual
      ? null
      : `${path}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`;
  }
  if (
    typeof expected === "string" ||
    typeof expected === "number" ||
    typeof expected === "boolean"
  ) {
    return expected === actual
      ? null
      : `${path}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`;
  }
  if (Array.isArray(expected)) {
    if (!Array.isArray(actual)) {
      return `${path}: expected array, got object`;
    }
    if (expected.length !== actual.length) {
      return `${path}: expected array length ${expected.length}, got ${actual.length}`;
    }
    for (let index = 0; index < expected.length; index += 1) {
      const difference = firstDifference(expected[index], actual[index], `${path}[${index}]`);
      if (difference !== null) {
        return difference;
      }
    }
    return null;
  }
  if (typeof expected === "object") {
    if (typeof actual !== "object" || actual === null || Array.isArray(actual)) {
      return `${path}: expected object, got ${JSON.stringify(actual)}`;
    }
    const left = expected as Record<string, unknown>;
    const right = actual as Record<string, unknown>;
    const keys = Array.from(new Set([...Object.keys(left), ...Object.keys(right)])).sort();
    for (const key of keys) {
      if (!(key in left) || !(key in right)) {
        return `${path}.${key}: expected ${key in left ? JSON.stringify(left[key]) : "missing"}, got ${key in right ? JSON.stringify(right[key]) : "missing"}`;
      }
      const difference = firstDifference(left[key], right[key], `${path}.${key}`);
      if (difference !== null) {
        return difference;
      }
    }
    return null;
  }
  return expected === actual ? null : `${path}: values differ`;
}

interface PixelDiff {
  leftWidth: number;
  leftHeight: number;
  rightWidth: number;
  rightHeight: number;
  diff: number;
  first: { x: number; y: number; left: number[]; right: number[] } | null;
}

async function pixelDiff(
  context: import("@playwright/test").BrowserContext,
  leftPng: Buffer,
  rightPng: Buffer,
): Promise<PixelDiff> {
  const compare = await context.newPage();
  try {
    return await compare.evaluate(
      async (encoded: string[]): Promise<PixelDiff> => {
        const left64 = encoded[0] ?? "";
        const right64 = encoded[1] ?? "";
        async function decode(base64: string): Promise<ImageData> {
          const binary = atob(base64);
          const bytes = new Uint8Array(binary.length);
          for (let index = 0; index < binary.length; index += 1) {
            bytes[index] = binary.charCodeAt(index);
          }
          const bitmap = await createImageBitmap(new Blob([bytes], { type: "image/png" }));
          const canvas = document.createElement("canvas");
          canvas.width = bitmap.width;
          canvas.height = bitmap.height;
          const context2d = canvas.getContext("2d");
          if (context2d === null) {
            throw new Error("no 2d canvas context");
          }
          context2d.drawImage(bitmap, 0, 0);
          return context2d.getImageData(0, 0, bitmap.width, bitmap.height);
        }
        const left = await decode(left64);
        const right = await decode(right64);
        const result: PixelDiff = {
          leftWidth: left.width,
          leftHeight: left.height,
          rightWidth: right.width,
          rightHeight: right.height,
          diff: 0,
          first: null,
        };
        if (left.width !== right.width || left.height !== right.height) {
          result.diff = -1;
          return result;
        }
        let diff = 0;
        let first: { x: number; y: number; left: number[]; right: number[] } | null = null;
        for (let index = 0; index < left.data.length; index += 4) {
          if (
            left.data[index] !== right.data[index] ||
            left.data[index + 1] !== right.data[index + 1] ||
            left.data[index + 2] !== right.data[index + 2] ||
            left.data[index + 3] !== right.data[index + 3]
          ) {
            diff += 1;
            if (first === null) {
              const pixel = index / 4;
              first = {
                x: pixel % left.width,
                y: Math.floor(pixel / left.width),
                left: [
                  left.data[index] ?? 0,
                  left.data[index + 1] ?? 0,
                  left.data[index + 2] ?? 0,
                  left.data[index + 3] ?? 0,
                ],
                right: [
                  right.data[index] ?? 0,
                  right.data[index + 1] ?? 0,
                  right.data[index + 2] ?? 0,
                  right.data[index + 3] ?? 0,
                ],
              };
            }
          }
        }
        result.diff = diff;
        result.first = first;
        return result;
      },
      [leftPng.toString("base64"), rightPng.toString("base64")],
    );
  } finally {
    await compare.close();
  }
}

async function prepareForScreenshot(page: Page): Promise<void> {
  await page.evaluate(() => {
    const active = document.activeElement;
    if (active instanceof HTMLElement) {
      active.blur();
    }
    window.scrollTo(0, 0);
    document.documentElement.scrollTop = 0;
    document.body.scrollTop = 0;
  });
  const started = Date.now();
  let stable = 0;
  while (Date.now() - started < 3000) {
    const position = await page.evaluate(() => ({
      x: window.scrollX,
      y: window.scrollY,
    }));
    if (position.x === 0 && position.y === 0) {
      stable += 1;
      if (stable >= 3) {
        break;
      }
    } else {
      stable = 0;
      await page.evaluate(() => {
        window.scrollTo(0, 0);
      });
    }
    await delay(40);
  }
  await page.evaluate(() => {
    const root = document.documentElement;
    const previousStyle = root.getAttribute("style");
    root.style.display = "none";
    void root.offsetHeight;
    if (previousStyle === null) {
      root.removeAttribute("style");
    } else {
      root.setAttribute("style", previousStyle);
    }
  });
}

async function compareState(testInfo: TestInfo, pair: PagePair, name: string): Promise<void> {
  await test.step(`parity: ${name}`, async () => {
    const appDom = await snapshotDom(pair.app);
    const mockupDom = await snapshotDom(pair.mockup);
    await prepareForScreenshot(pair.app);
    await prepareForScreenshot(pair.mockup);
    await pair.app.bringToFront();
    const appViewport = await pair.app.screenshot({ animations: "disabled", caret: "initial" });
    await pair.mockup.bringToFront();
    const mockupViewport = await pair.mockup.screenshot({
      animations: "disabled",
      caret: "initial",
    });
    await pair.app.bringToFront();
    const appFull = await pair.app.screenshot({
      animations: "disabled",
      caret: "initial",
      fullPage: true,
    });
    await pair.mockup.bringToFront();
    const mockupFull = await pair.mockup.screenshot({
      animations: "disabled",
      caret: "initial",
      fullPage: true,
    });
    const domDifference = firstDifference(JSON.parse(mockupDom), JSON.parse(appDom));
    const viewportDiff = await pixelDiff(pair.app.context(), mockupViewport, appViewport);
    const fullDiff = await pixelDiff(pair.app.context(), mockupFull, appFull);
    const problems: string[] = [];
    if (domDifference !== null) {
      problems.push(`DOM/text/order mismatch: ${domDifference}`);
    }
    if (
      viewportDiff.diff !== 0 ||
      viewportDiff.leftWidth !== viewportDiff.rightWidth ||
      viewportDiff.leftHeight !== viewportDiff.rightHeight
    ) {
      problems.push(
        `viewport pixel diff: ${JSON.stringify(viewportDiff)} (${viewportDiff.leftWidth}x${viewportDiff.leftHeight} vs ${viewportDiff.rightWidth}x${viewportDiff.rightHeight})`,
      );
    }
    if (
      fullDiff.diff !== 0 ||
      fullDiff.leftWidth !== fullDiff.rightWidth ||
      fullDiff.leftHeight !== fullDiff.rightHeight
    ) {
      problems.push(
        `full-page pixel diff: ${JSON.stringify(fullDiff)} (${fullDiff.leftWidth}x${fullDiff.leftHeight} vs ${fullDiff.rightWidth}x${fullDiff.rightHeight})`,
      );
    }
    if (problems.length > 0) {
      if (process.env.PARITY_DEBUG_DIR) {
        const { mkdirSync, writeFileSync } = await import("node:fs");
        const { join } = await import("node:path");
        const dir = join(process.env.PARITY_DEBUG_DIR, name.replaceAll(/[^a-z0-9]+/gi, "-"));
        mkdirSync(dir, { recursive: true });
        writeFileSync(join(dir, "app.png"), appViewport);
        writeFileSync(join(dir, "mockup.png"), mockupViewport);
        writeFileSync(join(dir, "app-full.png"), appFull);
        writeFileSync(join(dir, "mockup-full.png"), mockupFull);
        writeFileSync(join(dir, "app-dom.json"), appDom);
        writeFileSync(join(dir, "mockup-dom.json"), mockupDom);
        writeFileSync(
          join(dir, "meta.json"),
          JSON.stringify(
            {
              app: await pair.app.evaluate(() => ({
                scrollX: window.scrollX,
                scrollY: window.scrollY,
                scrollHeight: document.documentElement.scrollHeight,
                innerWidth: window.innerWidth,
                innerHeight: window.innerHeight,
                active: document.activeElement?.tagName ?? "",
              })),
              mockup: await pair.mockup.evaluate(() => ({
                scrollX: window.scrollX,
                scrollY: window.scrollY,
                scrollHeight: document.documentElement.scrollHeight,
                innerWidth: window.innerWidth,
                innerHeight: window.innerHeight,
                active: document.activeElement?.tagName ?? "",
              })),
            },
            null,
            2,
          ),
        );
      }
      await testInfo.attach(`${name}-app-full.png`, { body: appFull, contentType: "image/png" });
      await testInfo.attach(`${name}-mockup-full.png`, {
        body: mockupFull,
        contentType: "image/png",
      });
      await testInfo.attach(`${name}-app-dom.json`, {
        body: appDom,
        contentType: "application/json",
      });
      await testInfo.attach(`${name}-mockup-dom.json`, {
        body: mockupDom,
        contentType: "application/json",
      });
      throw new Error(`Parity mismatch for ${name}:\n${problems.join("\n")}`);
    }
    expect(domDifference).toBeNull();
  });
}

async function clickSelector(page: Page, selector: string): Promise<void> {
  await page.evaluate((target) => {
    const element = document.querySelector(target);
    if (!(element instanceof HTMLElement)) {
      throw new Error(`missing ${target}`);
    }
    element.click();
  }, selector);
}

async function clickPoint(page: Page, selector: string): Promise<void> {
  const point = await page.evaluate((target) => {
    const element = document.querySelector(target);
    if (!(element instanceof HTMLElement)) {
      throw new Error(`missing ${target}`);
    }
    element.scrollIntoView({ block: "center" });
    const rect = element.getBoundingClientRect();
    return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
  }, selector);
  await page.mouse.click(point.x, point.y);
}

async function setSearch(page: Page, value: string): Promise<void> {
  await page.evaluate((next) => {
    const input = document.querySelector("#profile-search");
    if (!(input instanceof HTMLInputElement)) {
      throw new Error("missing search");
    }
    input.value = next;
    input.dispatchEvent(new Event("input", { bubbles: true }));
  }, value);
}

async function selectIndex(page: Page, selector: string, index: number): Promise<void> {
  await page.evaluate(
    ([target, nextIndex]) => {
      const select = document.querySelector(target);
      if (!(select instanceof HTMLSelectElement)) {
        throw new Error(`missing ${target}`);
      }
      select.selectedIndex = nextIndex;
      select.dispatchEvent(new Event("change", { bubbles: true }));
    },
    [selector, index] as [string, number],
  );
}

async function waitDetailOpen(page: Page, title: string): Promise<void> {
  await page.waitForFunction(
    (expected) => {
      const detail = document.querySelector("#detail");
      const titleNode = document.querySelector("#d-title");
      const pane = document.querySelector("#pane-overview");
      const prompts = document.querySelector("#pane-prompts");
      return (
        detail !== null &&
        !detail.classList.contains("hidden") &&
        titleNode?.textContent === expected &&
        (pane?.childElementCount ?? 0) > 0 &&
        (prompts?.childElementCount ?? 0) > 0
      );
    },
    title,
    { timeout: 15_000 },
  );
}

async function waitCatalogOpen(page: Page): Promise<void> {
  await waitFor(
    page,
    "catalog visible",
    () =>
      document.querySelector("#detail")?.classList.contains("hidden") === true &&
      document.querySelector("#catalog")?.classList.contains("hidden") === false,
  );
}

async function openCardBody(pair: PagePair, index: number, mockupKey: string): Promise<void> {
  await clickPoint(pair.app, `#profile-list .card:nth-child(${index}) .spec-grid`);
  await clickPoint(pair.mockup, `#profile-list .card[data-key="${mockupKey}"] .spec-grid`);
}

test.describe("1:1 parity with approved mockup", () => {
  test("catalog filters, search, card body tap, back and deep link", async ({
    context,
    page,
  }, testInfo) => {
    const pair = await openPair(context, page);
    try {
      await compareState(testInfo, pair, "catalog initial");

      await clickSelector(pair.app, "#filters-toggle");
      await clickSelector(pair.mockup, "#filters-toggle");
      await clickSelector(
        pair.app,
        '#filters-panel .filter-row[data-group="type"] .chip[data-value="posts"]',
      );
      await clickSelector(
        pair.mockup,
        '#filters-panel .filter-row[data-group="type"] .chip[data-value="posts"]',
      );
      await clickSelector(
        pair.app,
        '#filters-panel .filter-row[data-group="method"] .chip[data-value="programmatic"]',
      );
      await clickSelector(
        pair.mockup,
        '#filters-panel .filter-row[data-group="method"] .chip[data-value="programmatic"]',
      );
      await clickSelector(
        pair.app,
        '#filters-panel .filter-row[data-group="lang"] .chip[data-value="ru"]',
      );
      await clickSelector(
        pair.mockup,
        '#filters-panel .filter-row[data-group="lang"] .chip[data-value="ru"]',
      );
      await clickSelector(
        pair.app,
        '#filters-panel .filter-row[data-group="theme"] .chip[data-value="psychology"]',
      );
      await clickSelector(
        pair.mockup,
        '#filters-panel .filter-row[data-group="theme"] .chip[data-value="psychology"]',
      );
      await setSearch(pair.app, "цитаты");
      await setSearch(pair.mockup, "цитаты");
      await waitFor(pair.app, "app filters applied", () => {
        const cards = Array.from(document.querySelectorAll<HTMLElement>("#profile-list .card"));
        const visible = cards.filter((card) => !card.classList.contains("hidden"));
        return (
          cards.length === 4 &&
          visible.length === 1 &&
          visible[0]?.dataset.key === "profile_4" &&
          document.querySelector("#profile-count")?.textContent === "1 профиль" &&
          document.querySelector("#filters-count")?.textContent?.includes("· 4") === true
        );
      });
      await compareState(testInfo, pair, "filters and search");
      await compareState(testInfo, pair, "filters and search repeated");

      for (const group of ["type", "method", "lang", "theme"] as const) {
        await clickSelector(
          pair.app,
          `#filters-panel .filter-row[data-group="${group}"] .chip[data-value=""]`,
        );
        await clickSelector(
          pair.mockup,
          `#filters-panel .filter-row[data-group="${group}"] .chip[data-value=""]`,
        );
      }
      await setSearch(pair.app, "");
      await setSearch(pair.mockup, "");
      await waitFor(pair.app, "app filters reset", () => {
        const cards = Array.from(document.querySelectorAll<HTMLElement>("#profile-list .card"));
        const visible = cards.filter((card) => !card.classList.contains("hidden"));
        return (
          cards.length === 4 &&
          visible.length === 4 &&
          document.querySelector("#profile-count")?.textContent === "4 профиля" &&
          document.querySelector("#filters-count")?.textContent?.includes("· 0") === true
        );
      });
      await clickSelector(pair.app, "#filters-toggle");
      await clickSelector(pair.mockup, "#filters-toggle");

      await openCardBody(pair, 1, PROFILE_LIST_KEYS[0] ?? "profile_1");
      await waitDetailOpen(pair.app, "Красные флаги");
      await waitDetailOpen(pair.mockup, "Красные флаги");
      await compareState(testInfo, pair, "detail via card body tap");

      await clickSelector(pair.app, "#back");
      await clickSelector(pair.mockup, "#back");
      await waitCatalogOpen(pair.app);
      await waitCatalogOpen(pair.mockup);
      await compareState(testInfo, pair, "back to catalog");

      await clickPoint(
        pair.mockup,
        `#profile-list .card[data-key="${PROFILE_LIST_KEYS[0]}"] .spec-grid`,
      );
      await waitDetailOpen(pair.mockup, "Красные флаги");
      await pair.app.goto("/?profile=profile_1", { waitUntil: "load" });
      await pair.app.clock.pauseAt(FROZEN_MS);
      await waitFor(pair.app, "app deep link ready", APP_READY);
      await waitDetailOpen(pair.app, "Красные флаги");
      expect(new URL(pair.app.url()).search).toBe("?profile=profile_1");
      await compareState(testInfo, pair, "deep link profile_1");
    } finally {
      await pair.mockup.close();
    }
  });

  test("card body tap keeps catalog, scroll and URL until data arrives without duplicate fetch", async ({
    context,
    page,
  }, testInfo) => {
    let releaseGate = (): void => {};
    const gate = new Promise<void>((resolve) => {
      releaseGate = resolve;
    });
    let resolveStarted = (): void => {};
    const started = new Promise<void>((resolve) => {
      resolveStarted = resolve;
    });
    const detailRequests = { detail: 0, prompts: 0 };
    let hold = true;
    const appHandler = async (route: import("@playwright/test").Route): Promise<void> => {
      const path = new URL(route.request().url()).pathname;
      if (
        hold &&
        (path === "/api/v1/content/profiles/profile_1" ||
          path === "/api/v1/content/profiles/profile_1/prompts")
      ) {
        if (path.endsWith("/prompts")) {
          detailRequests.prompts += 1;
        } else {
          detailRequests.detail += 1;
        }
        if (detailRequests.detail === 1 && detailRequests.prompts === 1) {
          resolveStarted();
        }
        await gate;
      }
      await handleApi(route);
    };
    const mockup = await context.newPage();
    await preparePage(mockup, MOCKUP_PATH, true);
    await preparePage(page, "/", false, appHandler);
    try {
      await page.evaluate(() => {
        const target = document.querySelector("#profile-list .card:nth-child(1) .spec-grid");
        if (!(target instanceof HTMLElement)) {
          throw new Error("missing card body");
        }
        target.scrollIntoView({ block: "center" });
      });
      await delay(50);
      const beforeScroll = await page.evaluate(() => window.scrollY);
      const beforeCatalog = await page.evaluate(
        () => document.querySelector("#catalog")?.innerHTML ?? "",
      );
      const point = await page.evaluate(() => {
        const target = document.querySelector("#profile-list .card:nth-child(1) .spec-grid");
        if (!(target instanceof HTMLElement)) {
          throw new Error("missing card body");
        }
        const rect = target.getBoundingClientRect();
        return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
      });
      await page.mouse.click(point.x, point.y);
      await started;
      expect(await page.evaluate(() => window.scrollY)).toBe(beforeScroll);
      expect(await page.evaluate(() => document.querySelector("#catalog")?.innerHTML)).toBe(
        beforeCatalog,
      );
      expect(await page.evaluate(() => document.querySelector("#detail")?.className)).toContain(
        "hidden",
      );
      expect(
        await page.evaluate(() => document.querySelector("#catalog")?.className),
      ).not.toContain("hidden");
      expect(await page.locator("#profile-list .card").count()).toBe(4);
      expect(await page.locator("#d-title").textContent()).toBe("");
      expect(new URL(page.url()).search).toBe("");
      expect(await page.evaluate(() => document.activeElement?.id ?? "")).not.toBe("back");

      await page.mouse.click(point.x, point.y);
      await delay(150);
      expect(detailRequests).toEqual({ detail: 1, prompts: 1 });
      expect(await page.evaluate(() => window.scrollY)).toBe(beforeScroll);
      expect(new URL(page.url()).search).toBe("");

      hold = false;
      releaseGate();
      await waitDetailOpen(page, "Красные флаги");
      expect(new URL(page.url()).search).toBe("?profile=profile_1");
      await clickPoint(mockup, '#profile-list .card[data-key="profile_1"] .spec-grid');
      await waitDetailOpen(mockup, "Красные флаги");
      await compareState(testInfo, { app: page, mockup }, "card body tap after no-flash wait");
    } finally {
      await mockup.close();
    }
  });

  test("profile detail tabs, prompts, zero roles, formats and checks", async ({
    context,
    page,
  }, testInfo) => {
    const pair = await openPair(context, page);
    try {
      await clickPoint(pair.app, "#profile-list .card:nth-child(3) .card-title");
      await clickPoint(pair.mockup, '#profile-list .card[data-key="profile_4"] .card-title');
      await waitDetailOpen(pair.app, "Цитаты");
      await waitDetailOpen(pair.mockup, "Цитаты");
      await compareState(testInfo, pair, "post overview format and youtube binding");

      await clickSelector(pair.app, '#d-tabs button[data-tab="prompts"]');
      await clickSelector(pair.mockup, '#d-tabs button[data-tab="prompts"]');
      await compareState(testInfo, pair, "post prompts text role");

      await clickSelector(pair.app, '#pane-prompts [data-role="image"]');
      await clickSelector(pair.mockup, '#pane-prompts [data-role="image"]');
      await compareState(testInfo, pair, "post prompts zero image role");

      await clickSelector(pair.app, '#d-tabs button[data-tab="pipeline"]');
      await clickSelector(pair.mockup, '#d-tabs button[data-tab="pipeline"]');
      await compareState(testInfo, pair, "post pipeline checks");

      await clickSelector(pair.app, "#back");
      await clickSelector(pair.mockup, "#back");
      await waitCatalogOpen(pair.app);
      await waitCatalogOpen(pair.mockup);

      await clickPoint(pair.app, "#profile-list .card:nth-child(4) .card-title");
      await clickPoint(pair.mockup, '#profile-list .card[data-key="profile_5"] .card-title');
      await waitDetailOpen(pair.app, "Психология: разборы");
      await waitDetailOpen(pair.mockup, "Психология: разборы");
      await compareState(testInfo, pair, "uniqueization profile overview without youtube binding");

      await clickSelector(pair.app, '#d-tabs button[data-tab="prompts"]');
      await clickSelector(pair.mockup, '#d-tabs button[data-tab="prompts"]');
      await clickSelector(pair.app, '#pane-prompts [data-role="video"]');
      await clickSelector(pair.mockup, '#pane-prompts [data-role="video"]');
      await compareState(testInfo, pair, "uniqueization profile prompts zero video role");

      await clickSelector(pair.app, "#back");
      await clickSelector(pair.mockup, "#back");
      await waitCatalogOpen(pair.app);
      await waitCatalogOpen(pair.mockup);

      await clickPoint(pair.app, "#profile-list .card:nth-child(1) .card-title");
      await clickPoint(pair.mockup, '#profile-list .card[data-key="profile_1"] .card-title');
      await waitDetailOpen(pair.app, "Красные флаги");
      await waitDetailOpen(pair.mockup, "Красные флаги");
      await clickSelector(pair.app, '#d-tabs button[data-tab="prompts"]');
      await clickSelector(pair.mockup, '#d-tabs button[data-tab="prompts"]');
      await clickSelector(pair.app, '#pane-prompts [data-role="qa"]');
      await clickSelector(pair.mockup, '#pane-prompts [data-role="qa"]');
      await clickSelector(pair.app, '#pane-prompts .prompt-item[data-prompt="1"]');
      await clickSelector(pair.mockup, '#pane-prompts .prompt-item[data-prompt="1"]');
      await compareState(testInfo, pair, "profile checks prompts second card");

      await clickSelector(pair.app, '#d-tabs button[data-tab="pipeline"]');
      await clickSelector(pair.mockup, '#d-tabs button[data-tab="pipeline"]');
      await compareState(testInfo, pair, "profile pipeline checks");
    } finally {
      await pair.mockup.close();
    }
  });

  test("suppliers tab shows refill status, pause buttons and prompts", async ({
    context,
    page,
  }, testInfo) => {
    const pair = await openPair(context, page);
    try {
      await clickSelector(pair.app, '[data-nav="suppliers"]');
      await clickSelector(pair.mockup, '[data-nav="suppliers"]');
      await compareState(testInfo, pair, "suppliers view");

      await clickSelector(pair.app, '[data-nav="profiles"]');
      await clickSelector(pair.mockup, '[data-nav="profiles"]');
      await compareState(testInfo, pair, "profiles view after suppliers");
    } finally {
      await pair.mockup.close();
    }
  });

  test("delivery strip, archive table, settings groups and toggles", async ({
    context,
    page,
  }, testInfo) => {
    const pair = await openPair(context, page);
    try {
      await clickSelector(pair.app, '[data-nav="delivery"]');
      await clickSelector(pair.mockup, '[data-nav="delivery"]');
      await compareState(testInfo, pair, "delivery view");

      await clickSelector(pair.app, '#source-segmented button[data-source="profile"]');
      await clickSelector(pair.mockup, '#source-segmented button[data-source="profile"]');
      await selectIndex(pair.app, "#delivery-profile", 2);
      await selectIndex(pair.mockup, "#delivery-profile", 2);
      await compareState(testInfo, pair, "delivery profile source");

      await clickSelector(pair.app, '[data-nav="settings"]');
      await clickSelector(pair.mockup, '[data-nav="settings"]');
      await compareState(testInfo, pair, "settings view");

      for (const target of [pair.app, pair.mockup]) {
        await target.evaluate(() => {
          const details = document.querySelectorAll("#view-settings details");
          const summary = details[5]?.querySelector("summary");
          if (!(summary instanceof HTMLElement)) {
            throw new Error("missing settings summary");
          }
          summary.click();
        });
      }
      await compareState(testInfo, pair, "settings secrets group opened");
    } finally {
      await pair.mockup.close();
    }
  });
});
