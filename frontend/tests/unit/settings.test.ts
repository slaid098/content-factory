import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { MESSAGES } from "../../src/lib/http";
import { createSettingsView } from "../../src/settings";
import { flush, jsonResponse, mockFetch, node, resetPage } from "./helpers";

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
    generator: {
      target: 20,
      refill_at: 5,
      rent_pool_size: 1,
      model: "gpt-test",
      judge_model: "judge-test",
    },
    safety: { enabled: true, frames: 12, threshold: 0.5 },
    env: {
      CONTENT_FACTORY_DEVICE_GATE_ENABLED: true,
      OPENAI_API_KEY: "SUPER_SECRET_TOKEN_VALUE",
      TELEGRAM_BOT_TOKEN: "telegram-secret-value",
    },
    device: {
      gate_enabled: true,
      link_ttl_hours: 24,
      link_ttl_seconds: 86400,
      ttl_days: 30,
      cookie_secure: false,
    },
    steps: {
      generation: {
        mode: "manual",
        target: 20,
        refill_at: 5,
        max_errors: 3,
        guard: { max_errors: 3, max_idle_ticks: 5 },
      },
    },
    step_settings: {},
    step_defaults: {},
    profile_steps: [
      {
        profile_id: "profile_1",
        step: "generation",
        mode: "manual",
        trip_reason: "too many errors",
        max_errors: 3,
      },
    ],
    schedules: {
      generation: { schedule: "6h", active: true, timezone: "Europe/Berlin" },
    },
    prefect_schedules: {
      generation: { schedule: "6h", active: true, timezone: "Europe/Berlin" },
    },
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

function createView(onOverview = vi.fn<(value: Record<string, unknown>) => void>()) {
  const view = createSettingsView({ onOverview });
  return { view, onOverview };
}

beforeEach(() => {
  resetPage();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("createSettingsView", () => {
  it("loads the read-only API overview once and renders grouped values without secrets", async () => {
    const data = overview();
    const fetched = mockFetch(() => jsonResponse(data));
    const { view, onOverview } = createView();

    const loaded = await view.load();

    expect(loaded).toEqual(data);
    expect(onOverview).toHaveBeenCalledWith(data);
    expect(fetched.calls().map((call) => call.url)).toEqual(["/api/v1/content/settings/readonly"]);

    const container = node("settings-overview");
    const groups = Array.from(
      container.querySelectorAll<HTMLElement>(".settings-block"),
      (group) => group.dataset.group,
    );
    expect(groups).toEqual(["production", "delivery", "generator", "steps", "prefect"]);
    const text = container.textContent ?? "";
    expect(text).toContain("Производство");
    expect(text).toContain("Партия (run.batch)");
    expect(text).toContain("Интервал (run.interval)");
    expect(text).toContain("6h");
    expect(text).toContain("Языки");
    expect(text).toContain("Русский");
    expect(text).toContain("Максимум за выдачу (delivery.max_count)");
    expect(text).toContain("50");
    expect(text).toContain("Срок хранения, ч (delivery.retention_hours)");
    expect(text).toContain("72");
    expect(text).toContain("Проверка устройства (device.gate_enabled)");
    expect(text).toContain("Срок ссылки доступа, ч (device.link_ttl_hours)");
    expect(text).toContain("24");
    expect(text).toContain("Генератор и QA");
    expect(text).toContain("Пул аренды (generator.rent_pool_size)");
    expect(text).toContain("Модель (generator.model)");
    expect(text).toContain("gpt-test");
    expect(text).toContain("Модель судьи (generator.judge_model)");
    expect(text).toContain("judge-test");
    expect(text).toContain("Шаги и предохранитель");
    expect(text).toContain("Шаги профилей");
    expect(text).toContain("generation");
    expect(text).toContain("too many errors");
    expect(text).toContain("Расписания Prefect");
    expect(text).toContain("Prefect доступен (prefect.available)");
    expect(text).toContain("да");
    expect(text).toContain("Europe/Berlin");

    expect(text).not.toContain("SUPER_SECRET_TOKEN_VALUE");
    expect(text).not.toContain("telegram-secret-value");
    expect(text).not.toContain("OPENAI_API_KEY");
    expect(text).not.toContain("TELEGRAM_BOT_TOKEN");
    expect(container.querySelectorAll("input, select, textarea")).toHaveLength(0);
  });

  it("falls back to the overview alias when readonly fails", async () => {
    const fetched = mockFetch((input) => {
      if (String(input).endsWith("/settings/readonly")) {
        return jsonResponse({ detail: "readonly unavailable" }, 500);
      }
      return jsonResponse(overview());
    });
    const { view, onOverview } = createView();

    const loaded = await view.load();

    expect(loaded).toEqual(overview());
    expect(onOverview).toHaveBeenCalledWith(overview());
    expect(fetched.calls().map((call) => call.url)).toEqual([
      "/api/v1/content/settings/readonly",
      "/api/v1/content/settings/overview",
    ]);
    expect(node("settings-overview").textContent).toContain("gpt-test");
    expect(node("settings-message").hidden).toBe(true);
  });

  it("shows an error when both settings endpoints fail", async () => {
    mockFetch((input) => {
      if (String(input).endsWith("/settings/readonly")) {
        return jsonResponse({ detail: "readonly unavailable" }, 500);
      }
      return jsonResponse({ detail: "overview unavailable" }, 500);
    });
    const { view, onOverview } = createView();

    const result = await view.load();

    expect(result).toBeNull();
    expect(onOverview).not.toHaveBeenCalled();
    expect(node("settings-message").hidden).toBe(false);
    expect(node("settings-message").textContent).toBe("readonly unavailable");
    expect(node("settings-overview").children).toHaveLength(0);
  });

  it("reports a malformed overview body as an unexpected response", async () => {
    mockFetch(() => jsonResponse([]));
    const { view } = createView();

    const result = await view.load();

    expect(result).toBeNull();
    expect(node("settings-message").hidden).toBe(false);
    expect(node("settings-message").textContent).toBe(MESSAGES.badResponse);
  });

  it("renders empty states for missing groups", async () => {
    mockFetch(() => jsonResponse({ delivery: { max_count: 10 } }));
    const { view } = createView();

    const loaded = await view.load();

    expect(loaded).toEqual({ delivery: { max_count: 10 } });
    const groups = Array.from(
      node("settings-overview").querySelectorAll<HTMLElement>(".settings-block"),
    );
    const emptyGroups = groups.filter((group) => group.querySelector(".empty") !== null);
    expect(emptyGroups.map((group) => group.dataset.group)).toEqual([
      "production",
      "generator",
      "steps",
      "prefect",
    ]);
    for (const group of emptyGroups) {
      expect(group.querySelector(".empty")?.textContent).toBe("Нет данных.");
    }
  });

  it("loads once and reloads on force or the refresh button", async () => {
    const fetched = mockFetch(() => jsonResponse(overview()));
    const { view } = createView();

    await view.load();
    await view.load();
    expect(fetched.mock).toHaveBeenCalledTimes(1);

    await view.load(true);
    expect(fetched.mock).toHaveBeenCalledTimes(2);

    node<HTMLButtonElement>("settings-refresh").click();
    await flush();
    expect(fetched.mock).toHaveBeenCalledTimes(3);
  });

  it("shows a loading state while the request is pending", async () => {
    let resolve!: (value: Response) => void;
    const pending = new Promise<Response>((done) => {
      resolve = done;
    });
    mockFetch(() => pending);
    const { view } = createView();

    const loading = view.load();

    expect(node("settings-loading").hidden).toBe(false);
    expect(node("settings-overview").getAttribute("aria-busy")).toBe("true");
    resolve(jsonResponse(overview()));
    await loading;

    expect(node("settings-loading").hidden).toBe(true);
    expect(node("settings-overview").getAttribute("aria-busy")).toBe("false");
  });
});
