import { afterEach, describe, expect, it, vi } from "vitest";

import {
  fetchArchives,
  fetchDeliveryJob,
  fetchProfileDetail,
  fetchProfileItems,
  fetchProfileJournal,
  fetchProfilePrompts,
  fetchProfiles,
  fetchSettingsOverview,
  fetchStock,
  profileItemsUrl,
  profileJournalUrl,
  profilePromptsUrl,
  profileRouteId,
  profileUrl,
  runProfileStep,
  startDeliveryJob,
  stepRunUrl,
} from "../../src/api";

function json(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as unknown as Response;
}

function stubFetch(responses: unknown[]): ReturnType<typeof vi.fn> {
  const mock = vi.fn();
  for (const item of responses) {
    mock.mockResolvedValueOnce(item instanceof Response ? item : json(item));
  }
  vi.stubGlobal("fetch", mock);
  return mock;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("API client normalization", () => {
  it("builds encoded profile URLs", () => {
    expect(profileUrl("profile_1")).toBe("/api/v1/content/profiles/profile_1");
    expect(profileUrl("psychology/profile 1")).toBe(
      "/api/v1/content/profiles/psychology/profile%201",
    );
    expect(profilePromptsUrl("dating/profile_2")).toBe(
      "/api/v1/content/profiles/dating/profile_2/prompts",
    );
  });

  it("builds production item, journal and step-run URLs and route ids", () => {
    expect(profileItemsUrl("dating/profile_1")).toBe(
      "/api/v1/production/profiles/dating/profile_1/items",
    );
    expect(profileJournalUrl("dating/profile 1")).toBe(
      "/api/v1/production/profiles/dating/profile%201/journal",
    );
    expect(stepRunUrl("dating/profile_1", "llm step")).toBe(
      "/api/v1/production/steps/dating/profile_1/llm%20step/run",
    );
    expect(
      profileRouteId({
        id: "profile_1",
        legacyId: "psychology/profile_1",
        category: "",
        name: "",
      }),
    ).toBe("psychology/profile_1");
    expect(
      profileRouteId({
        id: "profile_1",
        legacyId: "psychology/profile_1",
        category: "dating",
        name: "profile_1",
      }),
    ).toBe("dating/profile_1");
  });

  it("normalizes the flat profile list with defaults", async () => {
    stubFetch([
      {
        total: 2,
        profiles: [
          {
            id: "profile_1",
            title: "Красные флаги",
            profile_type: "shorts",
            method: "programmatic",
            language: "ru",
            language_label: "Русский",
            niche: "psychology",
            summary: "Описание",
            stock: 3,
            target: 10,
            number: 1,
            deliverable: true,
            audio: true,
            audio_label: "да · audio_approved",
            stock_summary: "3 / 10",
            prompt_summary: "видео 10",
            check_summary: "Clef",
            pipeline_summary: "Генерация → Сборка",
            facts: [{ label: "Тип", value: "Шортсы · видео" }, { value: "без метки" }],
            flow: ["Генерация", "", "Сборка"],
            format_options: {
              active: "Обложка + подпись",
              plan: ["Только картинка", ""],
              note: "Задел",
            },
            default_role: "video",
            yt: { channel: "Канал", binding: "Привязка", url: "https://example.test/card" },
          },
          {
            id: "",
            canonical_id: "profile_2",
            name: "Давай знакомиться",
            audio: false,
            format_options: null,
            yt: { channel: "", binding: "", url: "" },
          },
          { id: "" },
        ],
      },
    ]);

    const payload = await fetchProfiles();

    expect(payload.total).toBe(2);
    expect(payload.languages).toEqual([]);
    expect(payload.niches).toEqual([]);
    expect(payload.profiles).toHaveLength(2);
    const first = payload.profiles[0];
    expect(first).toMatchObject({
      id: "profile_1",
      canonicalId: "profile_1",
      legacyId: "",
      title: "Красные флаги",
      profileType: "shorts",
      method: "programmatic",
      audio: true,
      stock: 3,
      target: 10,
      number: 1,
      deliverable: true,
      stockSummary: "3 / 10",
      promptSummary: "видео 10",
      checkSummary: "Clef",
      pipelineSummary: "Генерация → Сборка",
      defaultRole: "video",
    });
    expect(first?.facts).toEqual([{ label: "Тип", value: "Шортсы · видео" }]);
    expect(first?.flow).toEqual(["Генерация", "Сборка"]);
    expect(first?.formatOptions).toEqual({
      active: "Обложка + подпись",
      plan: ["Только картинка"],
      note: "Задел",
    });
    expect(first?.yt).toEqual({
      channel: "Канал",
      binding: "Привязка",
      url: "https://example.test/card",
    });

    const second = payload.profiles[1];
    expect(second).toMatchObject({
      id: "profile_2",
      canonicalId: "profile_2",
      title: "Давай знакомиться",
      profileType: "shorts",
      method: "generation",
      audio: false,
      audioLabel: "нет",
      number: 2,
      deliverable: true,
      stockSummary: "0 / 0",
      promptSummary: "—",
      checkSummary: "—",
      pipelineSummary: "—",
      formatOptions: null,
      yt: null,
      defaultRole: null,
    });
  });

  it("passes profile filters as query parameters and returns the API filter catalog", async () => {
    const mock = stubFetch([
      {
        profiles: [],
        total: 3,
        languages: [
          { code: "de", label: "Немецкий" },
          { code: "ru", label: "Русский" },
        ],
        niches: ["auto", "overlay"],
      },
    ]);

    const payload = await fetchProfiles({
      profileType: "posts",
      method: "programmatic",
      language: "de",
      niche: "overlay",
    });

    expect(mock.mock.calls[0]?.[0]).toBe(
      "/api/v1/content/profiles?profile_type=posts&method=programmatic&language=de&niche=overlay",
    );
    expect(payload).toEqual({
      profiles: [],
      total: 3,
      languages: [
        { code: "de", label: "Немецкий" },
        { code: "ru", label: "Русский" },
      ],
      niches: ["auto", "overlay"],
    });
  });

  it("uses defaults when profile payload is sparse and rejects missing detail id", async () => {
    stubFetch([{ profiles: [{ canonical_id: "profile_7", name: "Имя" }, "bad"], total: "x" }, {}]);

    const list = await fetchProfiles();
    expect(list.total).toBe(1);
    expect(list.profiles[0]).toMatchObject({
      id: "profile_7",
      title: "Имя",
      number: 7,
      profileType: "shorts",
      method: "generation",
    });

    await expect(fetchProfileDetail("missing")).rejects.toThrow("Сервер вернул неожиданный ответ.");
  });

  it("normalizes profile detail stages with fallbacks", async () => {
    stubFetch([
      {
        id: "profile_1",
        title: "Профиль",
        stages: [
          {
            id: "stage_1",
            name: "Генерация",
            description: "Описание",
            flow: "script",
            mode: "manual",
            checks: [{ id: "script", name: "Скрипт", description: "Проверка", rules: ["a", "b"] }],
          },
          {
            block: "text",
            flow_label: "text_batch",
            subtitle: "Текст",
            display_checks: [{ name: "Промпты", description: "N карточек" }],
            checks: [{ id: "prompts", rules: ["rule"] }],
          },
          { id: "", block: "", name: "", producer_flow: "producer" },
        ],
      },
    ]);

    const detail = await fetchProfileDetail("profile_1");

    expect(detail.stages).toHaveLength(3);
    expect(detail.stages[0]).toMatchObject({
      id: "stage_1",
      name: "Генерация",
      description: "Описание",
      flow: "script",
      mode: "manual",
      flowLabel: "",
      subtitle: "",
      displayChecks: [],
    });
    expect(detail.stages[0]?.checks[0]).toEqual({
      id: "script",
      name: "Скрипт",
      description: "Проверка",
      rules: ["a", "b"],
    });
    expect(detail.stages[1]).toMatchObject({
      id: "text",
      block: "text",
      name: "text",
      flowLabel: "text_batch",
      subtitle: "Текст",
      displayChecks: [{ name: "Промпты", description: "N карточек" }],
    });
    expect(detail.stages[2]).toMatchObject({
      id: "",
      block: "",
      name: "",
      producerFlow: "producer",
    });
  });

  it("normalizes read-only recipe variants and checks without dropping fields", async () => {
    stubFetch([
      {
        id: "profile_1",
        title: "Рецепт",
        stages: [],
        recipe: {
          variants: [
            {
              id: "main",
              type: "video",
              steps: [
                { id: "llm_step", cube: "llm", work_type: "llm", extra: "ignored" },
                { id: "local_step", cube: "prompts", work_type: "local" },
              ],
            },
            { id: "photo", type: "photo", steps: [{ id: "gen_step", cube: "comfy" }] },
          ],
          checks: [
            {
              id: "judge",
              name: "Судья текста",
              kind: "llm",
              stage: "text",
              enabled: false,
              description: "Оценивает хук",
              params: { attempts: 2, nested: { tags: ["a"] } },
              thresholds: { hook: 0.7, bad: "x" },
              floors: { hook: 6 },
              pass_score: 80,
              artifact: "video/mp4",
              model: "judge-model",
              reasoning_effort: "low",
              frames: 12,
              attempts: 2,
              timeout_seconds: 30,
              criteria: ["hook", "punch"],
              rules: ["критерии: hook, punch", ""],
            },
            { id: "minimal" },
          ],
        },
      },
      { id: "profile_2", title: "Legacy", stages: [], recipe: null },
      { id: "profile_3", title: "Old response", stages: [] },
    ]);

    const detail = await fetchProfileDetail("profile_1");
    expect(detail.recipe?.variants).toEqual([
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
        steps: [{ id: "gen_step", cube: "comfy", workType: "" }],
      },
    ]);
    expect(detail.recipe?.checks[0]).toEqual({
      id: "judge",
      name: "Судья текста",
      kind: "llm",
      stage: "text",
      enabled: false,
      description: "Оценивает хук",
      params: { attempts: 2, nested: { tags: ["a"] } },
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
      rules: ["критерии: hook, punch"],
    });
    expect(detail.recipe?.checks[1]).toMatchObject({
      id: "minimal",
      name: "minimal",
      enabled: true,
      params: {},
      rules: [],
      criteria: [],
    });

    const legacy = await fetchProfileDetail("profile_2");
    expect(legacy.recipe).toBeNull();
    const oldResponse = await fetchProfileDetail("profile_3");
    expect(oldResponse.recipe).toBeNull();
  });

  it("normalizes production items, journal entries and step runs", async () => {
    const mock = stubFetch([
      {
        profile_id: "profile_1",
        items: [
          {
            profile_id: "profile_1",
            variant_id: "main",
            item_key: "second",
            step_id: "llm_step",
            status: "rejected",
            inputs: { source: "second" },
            outputs: { nested: { tags: ["готово"] } },
            state: { attempt: 2 },
            reason: "Плохой кадр",
            error: null,
            created_at: "2026-12-15T19:30:05Z",
            updated_at: "2026-12-15T19:32:00Z",
            extra: "kept out",
          },
        ],
      },
      {
        profile_id: "profile_1",
        entries: [
          {
            event_id: "evt-1",
            profile_id: "profile_1",
            variant_id: "main",
            item_key: "second",
            step_id: "llm_step",
            event: "rejected",
            reason: "Плохой кадр",
            data: { score: 0.2 },
            created_at: "2026-12-15T19:32:00Z",
          },
        ],
      },
      {
        profile_id: "profile_1",
        step: "llm_step",
        status: "started",
        flow_run_id: "flow-run-1",
      },
      { profile_id: "profile_1", step: "local_step", status: "started" },
    ]);

    const items = await fetchProfileItems("dating/profile_1", 25);
    expect(mock.mock.calls[0]?.[0]).toBe(
      "/api/v1/production/profiles/dating/profile_1/items?limit=25",
    );
    expect(items).toEqual({
      profileId: "profile_1",
      items: [
        {
          profileId: "profile_1",
          variantId: "main",
          itemKey: "second",
          stepId: "llm_step",
          status: "rejected",
          inputs: { source: "second" },
          outputs: { nested: { tags: ["готово"] } },
          state: { attempt: 2 },
          reason: "Плохой кадр",
          error: null,
          createdAt: "2026-12-15T19:30:05Z",
          updatedAt: "2026-12-15T19:32:00Z",
        },
      ],
    });

    const journal = await fetchProfileJournal("dating/profile_1");
    expect(mock.mock.calls[1]?.[0]).toBe("/api/v1/production/profiles/dating/profile_1/journal");
    expect(journal.entries[0]).toMatchObject({
      eventId: "evt-1",
      stepId: "llm_step",
      event: "rejected",
      reason: "Плохой кадр",
      data: { score: 0.2 },
    });

    const started = await runProfileStep("dating/profile_1", "llm_step");
    expect(mock.mock.calls[2]?.[0]).toBe("/api/v1/production/steps/dating/profile_1/llm_step/run");
    expect(mock.mock.calls[2]?.[1]).toMatchObject({ method: "POST" });
    expect(started).toEqual({
      profileId: "profile_1",
      step: "llm_step",
      status: "started",
      flowRunId: "flow-run-1",
    });

    const withoutFlow = await runProfileStep("dating/profile_1", "local_step");
    expect(withoutFlow).toEqual({
      profileId: "profile_1",
      step: "local_step",
      status: "started",
      flowRunId: null,
    });
  });

  it("normalizes prompt roles and falls back to role keys order", async () => {
    stubFetch([
      {
        roles: {
          text: {
            role: "text",
            count: 2,
            rotation: "round_robin",
            next: "c01",
            message: null,
            label: "Текст (2)",
            note: "ротация",
            readonly: true,
            zero: false,
            cards: [{ id: "c01", title: "Первая", description: "Описание", body: "Текст" }],
            empty_card: null,
          },
          video: {
            role: "video",
            count: 0,
            label: "Видео (0)",
            readonly: false,
            zero: true,
            empty_card: { id: "empty", title: "Нет", description: "", body: "Пусто" },
          },
          qa: { count: 1, cards: [{ title: "QA" }], readonly: false, zero: true },
        },
        role_order: ["text", "missing", "video"],
      },
      {
        roles: {
          qa: { count: 1, cards: [] },
          image: { role: "image", count: 0, zero: false },
        },
        role_order: [],
      },
    ]);

    const payload = await fetchProfilePrompts("profile_1");

    expect(payload.roleOrder).toEqual(["text", "video"]);
    expect(payload.roles.text).toEqual({
      role: "text",
      count: 2,
      rotation: "round_robin",
      next: "c01",
      message: null,
      label: "Текст (2)",
      note: "ротация",
      readonly: true,
      zero: false,
      cards: [{ id: "c01", title: "Первая", description: "Описание", body: "Текст" }],
      emptyCard: null,
    });
    expect(payload.roles.video).toMatchObject({
      role: "video",
      count: 0,
      rotation: "none",
      next: null,
      message: null,
      readonly: false,
      zero: true,
      emptyCard: { id: "empty", title: "Нет", description: "", body: "Пусто" },
    });
    expect(payload.roles.qa).toMatchObject({
      role: "qa",
      count: 1,
      readonly: false,
      zero: true,
      cards: [{ id: "", title: "QA", description: "", body: "" }],
    });

    const fallback = await fetchProfilePrompts("profile_1");
    expect(fallback.roleOrder).toEqual(["qa", "image"]);
    expect(fallback.roles.image?.zero).toBe(true);
  });

  it("normalizes stock, archives and jobs", async () => {
    stubFetch([
      {
        generated_at: "2026-12-15T19:36:00Z",
        languages: [{ language: "ru", label: "Русский", stock: 100, target: 100 }],
        general: [{ language: "en", stock: "5", target: "10" }],
      },
      [
        {
          language: "ru",
          language_label: "Русский",
          request_id: "req-1",
          size: 100,
          created_at: "2026-12-15T19:10:00Z",
          expires_at: "2026-12-16T19:10:00Z",
          storage: "remote",
          url: "https://example.test/archive.zip",
          files: 2,
          profile: "profile_1",
          type: "photo",
        },
        { request_id: "legacy" },
      ],
      { request_id: "req-2", language: "ru", status: "ready", size: 1, files: 1 },
    ]);

    const stock = await fetchStock();
    expect(stock).toEqual({
      generatedAt: "2026-12-15T19:36:00Z",
      languages: [{ language: "ru", label: "Русский", stock: 100, target: 100 }],
      general: [{ language: "en", label: "EN", stock: 5, target: 10 }],
    });

    const archives = await fetchArchives();
    expect(archives[0]).toMatchObject({
      language: "ru",
      languageLabel: "Русский",
      requestId: "req-1",
      size: 100,
      storage: "remote",
      url: "https://example.test/archive.zip",
      files: 2,
      profile: "profile_1",
      type: "photo",
    });
    expect(archives[1]).toMatchObject({
      requestId: "legacy",
      storage: "local",
      url: null,
      files: null,
      profile: null,
      type: null,
    });

    const job = await fetchDeliveryJob("ru", "req/2");
    expect(job).toMatchObject({
      requestId: "req-2",
      language: "ru",
      status: "ready",
      size: 1,
      files: 1,
      url: null,
      error: null,
      profile: null,
      type: null,
    });
  });

  it("rejects a non-array archives body", async () => {
    stubFetch([{ archives: [] }]);
    await expect(fetchArchives()).rejects.toMatchObject({
      message: "Сервер вернул неожиданный ответ.",
      status: 0,
    });
  });

  it("normalizes settings overview aliases and groups", async () => {
    stubFetch([
      {
        delivery_retention_hours: 48,
        delivery: { max_count: 50, retention_hours: 24 },
        groups: [
          {
            key: "production",
            title: "Производство",
            source: "config.yaml · API",
            open: true,
            rows: [
              {
                key: "run.batch",
                description: "Размер батча",
                value: "20",
                src: "config",
              },
            ],
          },
          { key: "", title: "", source: "", open: false, rows: [] },
        ],
      },
      {
        delivery: { retention_hours: 24 },
        runtime: { delivery: { max_count: "80" } },
        config: { delivery: {} },
        groups: [],
      },
      {
        config: { delivery: { max_count: 60 } },
        delivery: { retention_hours: 12 },
        groups: [],
      },
    ]);

    const payload = await fetchSettingsOverview();
    expect(payload.maxCount).toBe(50);
    expect(payload.retentionHours).toBe(48);
    expect(payload.groups).toHaveLength(1);
    expect(payload.groups[0]).toEqual({
      key: "production",
      title: "Производство",
      source: "config.yaml · API",
      open: true,
      rows: [{ key: "run.batch", description: "Размер батча", value: "20", src: "config" }],
    });

    const runtimeFallback = await fetchSettingsOverview();
    expect(runtimeFallback.maxCount).toBe(80);
    expect(runtimeFallback.retentionHours).toBe(24);
    expect(runtimeFallback.groups).toEqual([]);

    const configFallback = await fetchSettingsOverview();
    expect(configFallback.maxCount).toBe(60);
    expect(configFallback.retentionHours).toBe(12);
  });

  it("posts delivery requests by language or profile", async () => {
    const mock = stubFetch([
      { request_id: "req-1", language: "ru", status: "building" },
      { request_id: "req-2", language: "ru", status: "building" },
    ]);

    const general = await startDeliveryJob({
      address: { language: "ru" },
      count: 5,
      requestId: "req-1",
    });
    expect(general.status).toBe("building");
    const [firstUrl, firstInit] = mock.mock.calls[0] as [string, RequestInit];
    expect(firstUrl).toBe("/api/v1/content/deliveries/link");
    expect(firstInit.method).toBe("POST");
    expect(JSON.parse(String(firstInit.body))).toEqual({
      language: "ru",
      count: 5,
      request_id: "req-1",
    });

    await startDeliveryJob({
      address: { profile: "profile_1" },
      count: 1,
      requestId: "req-2",
    });
    const [, secondInit] = mock.mock.calls[1] as [string, RequestInit];
    expect(JSON.parse(String(secondInit.body))).toEqual({
      profile: "profile_1",
      count: 1,
      request_id: "req-2",
    });
  });
});
