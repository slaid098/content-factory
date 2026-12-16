import { Buffer } from "node:buffer";

import { expect, type Page, test } from "@playwright/test";

const STOCK = {
  generated_at: "2026-11-26T10:00:00Z",
  languages: [
    {
      language: "ru",
      label: "Русский",
      stock: 12,
      target: 20,
      deficit: 8,
      titled: 10,
      untitled: 2,
      video_bytes: 1024,
    },
  ],
  general: [{ language: "ru", label: "Русский", stock: 4, target: 10 }],
};

const SHORTS_PROFILE = {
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
};

const POSTS_PROFILE = {
  id: "profile_2",
  canonical_id: "profile_2",
  legacy_id: "psychology/profile_2",
  category: "psychology",
  name: "profile_2",
  language: "ru",
  language_label: "Русский",
  niche: "psychology",
  theme: "psychology",
  title: "Психология",
  summary: "Посты о мышлении",
  cards: 1,
  profile_type: "posts",
  method: "programmatic",
  pipeline: ["generation", "text", "assembly"],
  width: null,
  height: null,
  audio: false,
  outputs: ["photo"],
  stock: 3,
  target: 10,
  refill_at: 2,
  mode: "auto",
  trip_reason: null,
  preview_url: "/api/v1/content/profiles/profile_2/preview",
  last_run: null,
};

const PROFILES = [SHORTS_PROFILE, POSTS_PROFILE];

const SHORTS_DETAIL = {
  ...SHORTS_PROFILE,
  stages: [],
  pipeline_stages: [],
  production: [],
  settings: { video: {}, rent: {}, text: {}, delivery: {} },
};

const PROFILE_DETAIL = {
  ...POSTS_PROFILE,
  stages: [
    {
      id: "post_assembly",
      block: "post_assembly",
      step: "assembly",
      name: "Сборка поста",
      description: "Обложка и подпись",
      kind: "stage",
      producer: "card",
      producers: ["card"],
      flow: "post_flow",
      producer_flow: "post_flow",
      flows: ["post_flow"],
      engine: "programmatic",
      mode: "auto",
      default_mode: "auto",
      schedule: "6h",
      cron: null,
      timezone: "Europe/Berlin",
      schedule_status: "known",
      active: true,
      prefect_deployment: "post-assembly",
      entrypoint: "assemble.py",
      rules: ["Обложка и подпись вместе"],
      thresholds: {},
      prompts: ["post_prompt"],
      prompt_links: ["prompt:post"],
      rubric_links: [],
      settings: {},
      producer_metadata: null,
      checks: [
        {
          id: "new_face_gate",
          name: "Новая проверка лица",
          description: "Проверяет лицо на обложке",
          kind: "check",
          stage: "final",
          flow: "qa_flow",
          producer: "qa",
          mode: "auto",
          active: true,
          rules: ["Одно лицо"],
          thresholds: {},
          prompts: [],
          prompt_links: [],
          rubric_links: [],
          pass_score: 85,
        },
      ],
    },
  ],
  pipeline_stages: [],
  production: [{ producer: "card", type: "photo", checks: [] }],
  settings: {
    video: {},
    rent: {},
    text: {},
    delivery: { title_mode: "generated", title: null, hashtags: [] },
  },
};

const PROMPTS = {
  template: { filename: "prompt_template.txt", text: "Сцена: {age}" },
  cards: [],
  photo: null,
  roles: {
    text: {
      role: "text",
      count: 2,
      rotation: "round_robin",
      next: "c02",
      message: null,
      cards: [
        { id: "c01", title: "Карточка 1", description: "Первая", body: "Текст первой" },
        { id: "c02", title: "Карточка 2", description: "Вторая", body: "Текст второй" },
      ],
    },
    image: {
      role: "image",
      count: 0,
      rotation: "none",
      next: null,
      message: "Роль image пуста",
      cards: [],
    },
  },
  modifiers: [],
};

const OVERVIEW = {
  run: { batch: 5, interval: "6h", max_duration: "45m" },
  session: { queries: 5, duration: "15m" },
  search: { max_queries: 20, scrolls: 5 },
  filter: { max: 100 },
  download: { workers: 4 },
  delivery: { max_count: 50, retention_hours: 72, retention_seconds: 259200 },
  languages: { ru: { code: "ru", title: "Русский", enabled: true, stock_target: 10 } },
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
  profile_steps: [{ profile_id: "profile_2", step: "assembly", mode: "auto" }],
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
};

const ARCHIVES = [
  {
    request_id: "a1",
    language: "ru",
    language_label: "Русский",
    storage: "local",
    size: 2048,
    files: 2,
    created_at: "2026-11-26T09:00:00Z",
    expires_at: "2099-01-01T00:00:00Z",
    profile: "profile_2",
  },
];

const PREVIEW_PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==",
  "base64",
);

async function mockApi(page: Page): Promise<void> {
  await page.route("**/api/v1/stock", (route) => route.fulfill({ json: STOCK }));
  await page.route("**/api/v1/content/**", (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (path === "/api/v1/content/profiles" && request.method() === "GET") {
      const params = url.searchParams;
      const profiles = PROFILES.filter(
        (profile) =>
          (!params.get("language") || profile.language === params.get("language")) &&
          (!params.get("niche") || profile.niche === params.get("niche")) &&
          (!params.get("profile_type") || profile.profile_type === params.get("profile_type")) &&
          (!params.get("method") || profile.method === params.get("method")),
      );
      return route.fulfill({
        json: {
          profiles,
          languages: [
            { code: "de", label: "Немецкий" },
            { code: "ru", label: "Русский" },
          ],
          niches: ["dating", "psychology"],
          total: profiles.length,
        },
      });
    }
    if (
      path === "/api/v1/content/profiles/profile_2/prompts" ||
      path === "/api/v1/content/profiles/profile_1/prompts"
    ) {
      return route.fulfill({ json: PROMPTS });
    }
    if (path === "/api/v1/content/profiles/profile_2") {
      return route.fulfill({ json: PROFILE_DETAIL });
    }
    if (path === "/api/v1/content/profiles/profile_1") {
      return route.fulfill({ json: SHORTS_DETAIL });
    }
    if (path === "/api/v1/content/profiles/profile_2/preview") {
      return route.fulfill({ contentType: "image/png", body: PREVIEW_PNG });
    }
    if (path === "/api/v1/content/profiles/profile_1/preview") {
      return route.fulfill({ status: 404, json: { detail: "preview not found" } });
    }
    if (path === "/api/v1/content/archives") {
      return route.fulfill({ json: ARCHIVES });
    }
    if (path === "/api/v1/content/settings/readonly") {
      return route.fulfill({ json: OVERVIEW });
    }
    if (path === "/api/v1/content/settings/overview") {
      return route.fulfill({ json: OVERVIEW });
    }
    if (path.startsWith("/api/v1/content/profiles/")) {
      return route.fulfill({ status: 404, json: { detail: "profile not found" } });
    }
    return route.fulfill({ status: 404, json: { detail: "not found" } });
  });
  await page.route(/\/api\/v1\/production\/profiles\/.+\/mode$/, (route) => {
    const body = route.request().postDataJSON() as { mode?: string };
    route.fulfill({ json: { steps: [{ mode: body.mode === "auto" ? "auto" : "manual" }] } });
  });
}

test("renders the profiles catalog by default without horizontal overflow", async ({ page }) => {
  const consoleErrors: string[] = [];
  page.on("console", (message) => {
    if (message.type() === "error") {
      consoleErrors.push(message.text());
    }
  });
  await mockApi(page);

  await page.goto("/");

  await expect(page).toHaveTitle("Content Factory");
  await expect(page.getByRole("heading", { level: 1, name: "Content Factory" })).toBeVisible();
  await expect(page.locator(".brand")).toHaveText("content-factory");
  await expect(page.getByRole("tab", { name: /^(Профили|Выдача|Настройки)$/ })).toHaveText([
    "Профили",
    "Выдача",
    "Настройки",
  ]);
  await expect(page.locator("#tab-profiles")).toHaveAttribute("aria-selected", "true");
  await expect(page.locator("#panel-profiles")).toBeVisible();
  await expect(page.locator("#panel-delivery")).toBeHidden();
  await expect(page.locator("#panel-settings")).toBeHidden();
  await expect(page.locator("#profiles-shorts")).toContainText("Профиль 1");
  await expect(page.locator("#profiles-shorts")).toContainText("Знакомства");
  await expect(page.locator("#profiles-posts")).toContainText("Профиль 2");
  await expect(page.locator("#profiles-posts")).toContainText("Психология");
  await expect(page.locator("#profiles-posts")).toContainText("Посты");
  await expect(page.locator("#profiles-filters")).not.toHaveAttribute("open", "");
  await page.locator("#profiles-search").fill("Психология");
  await expect(page.locator("#profiles-shorts .profile-row")).toHaveCount(0);
  await expect(page.locator("#profiles-posts .profile-row")).toHaveCount(1);
  await page.locator("#profiles-filters summary").click();
  await page.locator("#profiles-type-filter").selectOption("posts");
  await expect(page.locator("#profiles-count")).toHaveText("1 из 1");
  await expect(page.locator("footer")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Сгенерировать" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Запустить" })).toHaveCount(0);

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - window.innerWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);
  expect(consoleErrors).toEqual([]);
});

test("opens a profile detail with read-only prompts, card switching and generic checks", async ({
  page,
}) => {
  await mockApi(page);
  await page.goto("/");

  await page.locator('.profile-open[aria-label="Открыть профиль profile_2"]').click();
  await expect(page).toHaveURL(/\?profile=profile_2$/);
  await expect(page.locator("#profiles-list-view")).toBeHidden();
  await expect(page.locator("#profile-view")).toBeVisible();
  await expect(page.locator("#profile-view-title")).toHaveText("Профиль 2");
  await expect(page.locator("#profile-view-type")).toHaveText("Посты");
  await expect(page.locator("#profile-view-stock")).toHaveText("Остаток стока: 3 / 10");
  await expect(page.locator("#profile-overview-format")).toContainText("обложка + подпись");
  await expect(page.locator("#profile-overview-format")).toContainText("только картинка");
  await expect(page.locator("#profile-overview-format")).toContainText("текст отдельно");
  await expect(page.locator("#profile-kit")).toBeHidden();

  await page.getByRole("tab", { name: "Промпты" }).click();
  await expect(page.locator("#profile-prompts")).toContainText("Ротация: по кругу");
  await expect(page.locator("#profile-prompts")).toContainText("Роль image пуста");
  await expect(page.locator("#profile-prompts textarea")).toHaveCount(0);
  await expect(page.locator("#profile-prompts")).toContainText("Текст первой");
  await page.getByRole("button", { name: "Карточка 2" }).click();
  await expect(page.locator("#profile-prompts")).toContainText("Текст второй");

  await page.getByRole("tab", { name: "Пайплайн и проверки" }).click();
  await expect(page.locator("#profile-pipeline")).toContainText("Сборка поста");
  await expect(page.locator("#profile-pipeline")).toContainText("post_flow");
  await expect(page.locator("#profile-pipeline")).toContainText("Новая проверка лица");
  await expect(page.locator("#profile-pipeline")).toContainText("85");

  await page.locator("#profile-back").click();
  await expect(page.locator("#profiles-list-view")).toBeVisible();
  await expect(page.locator("#profile-view")).toBeHidden();
  await expect(page).not.toHaveURL(/profile=/);
});

test("shows delivery retention and archive countdown without a delete button", async ({ page }) => {
  await mockApi(page);
  await page.goto("/");

  await page.getByRole("tab", { name: "Выдача" }).click();
  await expect(page.locator("#panel-delivery")).toBeVisible();
  await expect(page.locator("#general-value")).toHaveText("4 / 10");
  await expect(page.locator("#profiles-total")).toHaveText("11");
  await expect(page.locator("#archives-retention")).toHaveText("Срок хранения: 72 ч");
  await expect(page.locator("#archives .archive-row")).toHaveCount(1);
  await expect(page.locator("#archives .countdown")).toHaveAttribute(
    "data-expires",
    "2099-01-01T00:00:00Z",
  );
  await expect(page.locator("#archives .countdown")).not.toHaveText("истёк");
  await expect(page.locator("#archives a.button")).toHaveText("Скачать");
  await expect(page.locator("#panel-delivery")).not.toContainText("Удалить архив");

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - window.innerWidth,
  );
  expect(overflow).toBeLessThanOrEqual(1);
});

test("renders grouped read-only settings from the API without secrets", async ({ page }) => {
  await mockApi(page);
  await page.goto("/");

  await page.getByRole("tab", { name: "Настройки" }).click();
  await expect(page.locator("#panel-settings")).toBeVisible();
  await expect(page.locator("#settings-overview")).toContainText("Производство");
  await expect(page.locator("#settings-overview")).toContainText("Выдача и доступ");
  await expect(page.locator("#settings-overview")).toContainText("Генератор и QA");
  await expect(page.locator("#settings-overview")).toContainText("Шаги и предохранитель");
  await expect(page.locator("#settings-overview")).toContainText("Расписания Prefect");
  await expect(page.locator("#settings-overview")).toContainText("gpt-test");
  await expect(page.locator("#settings-overview")).not.toContainText("SUPER_SECRET_TOKEN_VALUE");
  await expect(page.locator("#settings-overview input, #settings-overview select")).toHaveCount(0);
});

test("opens a deep link and shows a clear error for an unknown profile", async ({ page }) => {
  await mockApi(page);

  await page.goto("/?profile=profile_2");
  await expect(page.locator("#profile-view")).toBeVisible();
  await expect(page.locator("#profile-view-title")).toHaveText("Профиль 2");

  await page.goto("/?profile=profile_999");
  await expect(page.locator("#profile-view")).toBeVisible();
  await expect(page.locator("#profile-view-message")).toHaveText("Профиль не найден.");
  await expect(page.locator("#profile-view-message")).not.toContainText("Архив уже удалён.");
  await page.locator("#profile-back").click();
  await expect(page.locator("#profiles-list-view")).toBeVisible();
  await expect(page).not.toHaveURL(/profile=/);
});
