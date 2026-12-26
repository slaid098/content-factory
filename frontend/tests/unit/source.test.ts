// @vitest-environment node

import { createHash } from "node:crypto";
import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

const SOURCE = fileURLToPath(new URL("../../src", import.meta.url));
const PAGE = fileURLToPath(new URL("../../index.html", import.meta.url));
const MOCKUP = fileURLToPath(new URL("../e2e/mockup/approved.html", import.meta.url));
const STYLES = text(join(SOURCE, "styles.css"));
const APPROVED_SHA256 = "d1f22499e1df8005b6c9daa60c8b9fe28c0fb5ded27abbe78c50563b932381f9";
const ALLOWED_EXTERNAL_URLS = new Set(["http://www.w3.org/2000/svg"]);

function unexpectedExternalUrls(source: string): string[] {
  return (source.match(/https?:\/\/[^\s"'`<>)]*/g) ?? []).filter(
    (url) => !ALLOWED_EXTERNAL_URLS.has(url),
  );
}

function files(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    return entry.isDirectory() ? files(path) : [path];
  });
}

function text(path: string): string {
  return readFileSync(path, "utf8");
}

function sourceFiles(): string[] {
  return files(SOURCE).filter((path) => path.endsWith(".ts"));
}

function relativeName(path: string): string {
  return relative(SOURCE, path).replaceAll("\\", "/");
}

function mockupStyle(): string {
  const match = /<style>\n([\s\S]*?)\n<\/style>/.exec(text(MOCKUP));
  expect(match, "approved.html: inline style block").not.toBeNull();
  return match?.[1] ?? "";
}

describe("approved mockup invariants", () => {
  it("keeps the approved reference byte-for-byte intact", () => {
    const digest = createHash("sha256").update(readFileSync(MOCKUP)).digest("hex");

    expect(digest).toBe(APPROVED_SHA256);
  });

  it("uses the exact mockup stylesheet", () => {
    expect(STYLES.trimEnd()).toBe(mockupStyle().trimEnd());
    expect(STYLES).toContain("@media (max-width:620px)");
    expect(STYLES).not.toContain("@font-face");
    expect(STYLES).not.toContain("http://");
    expect(STYLES).not.toContain("https://");
    expect(STYLES).not.toContain("@layer components");
  });

  it("paints the root layers with the theme background", () => {
    expect(STYLES).toContain(":root{--background:#0f141a}");
    expect(STYLES).toContain("html,body{background:var(--background)}");
    expect(STYLES).toMatch(/\.cf\{[^}]*--bg:#0f141a/);
    expect(STYLES).toMatch(/\.cf\{[^}]*background:var\(--bg\)/);
  });

  it("keeps the mockup shell and read-only settings groups", () => {
    const html = text(PAGE);

    expect(html).toContain('<div class="cf" id="cf">');
    expect(html).toContain('<h1 id="page-title">Профили</h1>');
    expect(html).toContain('id="profile-search"');
    expect(html).toContain('id="filters-toggle"');
    expect(html).toContain('id="profile-list"');
    expect(html).toContain('id="d-tabs"');
    expect(html).toContain('id="pane-overview"');
    expect(html).toContain('id="pane-prompts"');
    expect(html).toContain('id="pane-pipeline"');
    expect(html).toContain('id="view-delivery"');
    expect(html).toContain('id="archive-rows"');
    expect(html).toContain('id="view-settings"');
    expect(html).toContain("Только чтение.");
    expect(html.match(/<details class="set-group"/g) ?? []).toHaveLength(6);
    expect(html).not.toContain("<footer");
    expect(html).not.toContain('class="lead"');
    expect(html).not.toContain('role="tablist"');
    expect(html).not.toContain('id="topics"');
    expect(html).not.toContain('id="archives"');
  });
});

describe("source invariants", () => {
  it("contains only TypeScript and CSS files", () => {
    const names = files(SOURCE)
      .map(relativeName)
      .filter((name) => !name.endsWith(".ts") && !name.endsWith(".css"));

    expect(names).toEqual([]);
  });

  it("does not use HTML injection, eval, any or console output", () => {
    const forbidden = [
      "innerHTML",
      "insertAdjacentHTML",
      "outerHTML",
      "eval(",
      "console.log",
      "@ts-ignore",
      "@ts-expect-error",
    ];

    for (const path of sourceFiles()) {
      const source = text(path);
      for (const needle of forbidden) {
        expect(source, `${relativeName(path)}: ${needle}`).not.toContain(needle);
      }
      expect(source, `${relativeName(path)}: any`).not.toMatch(/\bany\b/);
    }
  });

  it("imports modules without a .js extension", () => {
    for (const path of sourceFiles()) {
      expect(text(path), relativeName(path)).not.toMatch(/from\s+"[^"]+\.js"/);
    }
  });

  it("keeps fetch only in lib/http.ts", () => {
    const users = sourceFiles()
      .filter((path) => /\bfetch\(/.test(text(path)))
      .map(relativeName);

    expect(users).toEqual(["lib/http.ts"]);
  });

  it("keeps Intl and toLocale only in lib/datetime.ts", () => {
    const users = sourceFiles()
      .filter((path) => /Intl\.|toLocale/.test(text(path)))
      .map(relativeName);

    expect(users.every((name) => name === "lib/datetime.ts")).toBe(true);
  });

  it("has no secrets, external URLs or generation buttons", () => {
    const forbidden = [
      "Bearer ",
      "CONTENT_FACTORY_DELIVERY_TOKEN",
      "Authorization",
      "Сгенерировать",
    ];
    const pages = [...sourceFiles(), PAGE, join(SOURCE, "styles.css")];

    for (const path of pages) {
      const source = text(path);
      const name = path === PAGE ? "index.html" : relativeName(path);
      for (const needle of forbidden) {
        expect(source, `${name}: ${needle}`).not.toContain(needle);
      }
      expect(unexpectedExternalUrls(source), `${name}: external URL`).toEqual([]);
    }
  });

  it("allowlists only the SVG namespace and still catches real external URLs", () => {
    expect(unexpectedExternalUrls('const namespace = "http://www.w3.org/2000/svg";')).toEqual([]);
    expect(unexpectedExternalUrls('const api = "https://example.com/api";')).toEqual([
      "https://example.com/api",
    ]);
    expect(unexpectedExternalUrls("http://www.w3.org/2000/svg.evil.test")).toEqual([
      "http://www.w3.org/2000/svg.evil.test",
    ]);
  });

  it("keeps the UI generic and drops old screens and hardcoded profiles", () => {
    const pages = [...sourceFiles(), PAGE];
    expect(sourceFiles().map(relativeName)).not.toContain("queries.ts");
    for (const path of pages) {
      const source = text(path);
      const name = path === PAGE ? "index.html" : relativeName(path);
      expect(source, name).not.toContain("/content/queries");
      expect(source, name).not.toContain("tab-queries");
      expect(source, name).not.toContain("panel-queries");
      expect(source, name).not.toMatch(/["'`](?:dating|psychology)\/profile_/);
      expect(source, name).not.toContain("profile-open");
      expect(source, name).not.toContain("profile-lightbox");
    }
  });
});
