import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ArchiveItem, ProfileSummary, SettingsPayload, StockPayload } from "../../src/api";
import { createDeliveryView, type DeliveryElements } from "../../src/delivery";
import { flush, node, resetPage, stopIntervals } from "./helpers";

const BASE_NOW = new Date(2026, 11, 15, 19, 36, 0).getTime();

function response(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as unknown as Response;
}

function profile(overrides: Partial<ProfileSummary> = {}): ProfileSummary {
  return {
    id: "profile_1",
    canonicalId: "profile_1",
    category: "psychology",
    name: "profile_1",
    language: "ru",
    languageLabel: "Русский",
    niche: "psychology",
    theme: "psychology",
    title: "Красные флаги",
    summary: "Описание",
    profileType: "shorts",
    method: "programmatic",
    audio: true,
    stock: 0,
    target: 10,
    mode: "auto",
    refillAt: 1,
    tripReason: null,
    number: 1,
    deliverable: true,
    audioLabel: "да",
    stockSummary: "0 / 10",
    promptSummary: "видео 10",
    checkSummary: "Clef",
    pipelineSummary: "Генерация → Сборка",
    facts: [],
    flow: [],
    formatOptions: null,
    defaultRole: "video",
    supplier: null,
    suppliers: [],
    yt: null,
    ...overrides,
  };
}

function archive(overrides: Partial<ArchiveItem> = {}): ArchiveItem {
  return {
    language: "ru",
    languageLabel: "Русский",
    requestId: "req-1",
    size: 1_887_437,
    createdAt: new Date(2026, 11, 14, 23, 6).toISOString(),
    expiresAt: new Date(BASE_NOW + (3 * 60 + 30) * 60_000).toISOString(),
    storage: "local",
    url: null,
    files: 1,
    profile: null,
    type: "video",
    ...overrides,
  };
}

function stock(overrides: Partial<StockPayload> = {}): StockPayload {
  return {
    generatedAt: new Date(BASE_NOW).toISOString(),
    languages: [{ language: "ru", label: "Русский", stock: 100, target: 100 }],
    general: [{ language: "ru", label: "Русский", stock: 100, target: 100 }],
    ...overrides,
  };
}

function settings(overrides: Partial<SettingsPayload> = {}): SettingsPayload {
  return { groups: [], maxCount: 100, retentionHours: 24, ...overrides };
}

function profile2(): ProfileSummary {
  return profile({
    id: "profile_2",
    canonicalId: "profile_2",
    title: "Давай знакомиться",
    number: 2,
    stock: 5,
    target: 10,
    stockSummary: "5 / 10",
  });
}

function profile5(): ProfileSummary {
  return profile({
    id: "profile_5",
    canonicalId: "profile_5",
    title: "Психология: разборы",
    number: 5,
    deliverable: false,
    stock: 0,
    target: 10,
  });
}

function profile4(): ProfileSummary {
  return profile({
    id: "profile_4",
    canonicalId: "profile_4",
    title: "Цитаты",
    number: 4,
    profileType: "posts",
    stock: 4,
    target: 20,
    stockSummary: "4 / 20",
  });
}

function setup(): {
  elements: DeliveryElements;
  toast: { show: ReturnType<typeof vi.fn> };
  onFinished: ReturnType<typeof vi.fn>;
  view: ReturnType<typeof createDeliveryView>;
} {
  const toast = { show: vi.fn() };
  const onFinished = vi.fn();
  const elements: DeliveryElements = {
    strip: document.querySelector<HTMLElement>("#view-delivery .strip") ?? node("view-delivery"),
    sourceButtons: Array.from(
      document.querySelectorAll<HTMLButtonElement>("#source-segmented button"),
    ),
    languageSelect: node<HTMLSelectElement>("delivery-lang"),
    profileSelect: node<HTMLSelectElement>("delivery-profile"),
    countInput: node<HTMLInputElement>("delivery-count"),
    buildButton: node<HTMLButtonElement>("build-zip"),
    archiveSummary:
      document.querySelector<HTMLElement>("#view-delivery h3 span") ?? node("archive-rows"),
    archiveNote:
      (document.querySelector<HTMLElement>("#view-delivery .table-wrap")
        ?.previousElementSibling as HTMLElement | null) ?? node("archive-rows"),
    archiveRows: node("archive-rows"),
  };
  const view = createDeliveryView(elements, { toast, onFinished });
  return { elements, toast, onFinished, view };
}

function data(
  overrides: {
    stock?: StockPayload;
    profiles?: ProfileSummary[];
    archives?: ArchiveItem[];
    settings?: SettingsPayload;
  } = {},
) {
  return {
    stock: overrides.stock ?? stock(),
    profiles: overrides.profiles ?? [profile(), profile2(), profile5(), profile4()],
    archives: overrides.archives ?? [
      archive(),
      archive({
        requestId: "req-2",
        profile: "profile_1",
        size: 13_002_342,
        createdAt: new Date(2026, 11, 15, 19, 10).toISOString(),
        expiresAt: new Date(BASE_NOW + (23 * 60 + 34) * 60_000).toISOString(),
      }),
    ],
    settings: overrides.settings ?? settings(),
  };
}

beforeEach(() => {
  resetPage();
  vi.useFakeTimers({ now: BASE_NOW });
});

afterEach(() => {
  stopIntervals();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("delivery view", () => {
  it("renders the stock strip, selects, form hint and live archives", () => {
    const { elements, view } = setup();

    view.render(data());

    expect(elements.strip.textContent).toBe(
      "Общетематичные · Русский100 / 100ПрофильныеПрофиль 1 · Красные флаги 0/10 · Профиль 2 · Давай знакомиться 5/10 · Профиль 4 · Цитаты 4/20",
    );
    expect(Array.from(elements.languageSelect.options).map((option) => option.textContent)).toEqual(
      ["Русский"],
    );
    expect(elements.languageSelect.disabled).toBe(false);
    expect(elements.languageSelect.selectedIndex).toBe(0);
    expect(Array.from(elements.profileSelect.options).map((option) => option.textContent)).toEqual([
      "Выберите профиль",
      "Профиль 1 · Красные флаги",
      "Профиль 2 · Давай знакомиться",
      "Профиль 4 · Цитаты",
    ]);
    expect(elements.profileSelect.disabled).toBe(true);
    expect(elements.countInput.max).toBe("100");
    expect(elements.countInput.value).toBe("1");
    expect(elements.countInput.parentElement?.querySelector(".sub")?.textContent).toBe(
      "не больше 100 за раз",
    );
    expect(elements.archiveSummary.textContent).toBe("2 · 14,2 МБ");
    expect(elements.archiveNote.textContent).toBe(
      "Хранятся 24 часа и удаляются автоматически. Ручного удаления нет.",
    );

    const rows = Array.from(elements.archiveRows.querySelectorAll("tr"));
    expect(rows).toHaveLength(2);
    expect(rows[0]?.textContent).toBe(
      "ОбщетематичныеРусский · 1 файлШортсы1,8 МБ14.12.2026, 23:06через 3 ч 30 миндо 15.12, 23:06ZIP ↓",
    );
    expect(rows[1]?.textContent).toBe(
      "Профиль 1 · Красные флагиprofile_1Шортсы12,4 МБ15.12.2026, 19:10через 23 ч 34 миндо 16.12, 19:10ZIP ↓",
    );
    expect(rows[0]?.querySelector(".badge.type")?.textContent).toBe("Шортсы");
    expect(rows[0]?.querySelector<HTMLAnchorElement>("a.dl")?.getAttribute("href")).toBe(
      "/api/v1/content/archives/ru/req-1.zip",
    );
    expect(rows[0]?.querySelector<HTMLAnchorElement>("a.dl")?.dataset.zip).toBe("1");
    expect(rows[0]?.querySelector<HTMLElement>(".expires")?.dataset.target).toBe(
      String(BASE_NOW + (3 * 60 + 30) * 60_000),
    );
    expect(rows[0]?.querySelector("a.dl")?.textContent).toBe("ZIP ↓");
  });

  it("updates countdowns every second and marks expired archives", () => {
    const { elements, view } = setup();
    view.render(
      data({
        archives: [
          archive({
            expiresAt: new Date(BASE_NOW + 60_000).toISOString(),
            type: "photo",
            files: 2,
          }),
          archive({
            requestId: "legacy",
            profile: "unknown/profile",
            type: null,
            files: null,
            storage: "remote",
            url: "https://example.test/archive.zip",
            languageLabel: "",
            expiresAt: new Date(BASE_NOW - 1000).toISOString(),
          }),
        ],
        settings: settings({ retentionHours: 48 }),
      }),
    );

    const rows = Array.from(elements.archiveRows.querySelectorAll("tr"));
    expect(rows[0]?.querySelector(".badge.type")?.textContent).toBe("Посты");
    expect(rows[0]?.querySelector("td .sub")?.textContent).toBe("Русский · 2 файла");
    expect(rows[0]?.querySelector(".expires")?.textContent).toBe("через 0 ч 01 мин");
    expect(rows[1]?.querySelector(".badge.type")?.textContent).toBe("—");
    expect(rows[1]?.querySelector("td b")?.textContent).toBe("unknown/profile");
    expect(rows[1]?.querySelector("td .sub")?.textContent).toBe("");
    expect(rows[1]?.querySelector<HTMLAnchorElement>("a.dl")?.getAttribute("href")).toBe(
      "https://example.test/archive.zip",
    );
    expect(rows[1]?.querySelector(".expires")?.textContent).toBe("истёк");
    expect(rows[1]?.querySelector(".expires")?.classList.contains("expired")).toBe(true);
    expect(elements.archiveNote.textContent).toContain("Хранятся 48 часов");

    vi.advanceTimersByTime(60_000);
    expect(elements.archiveRows.querySelector(".expires")?.textContent).toBe("истёк");
    expect(elements.archiveRows.querySelector(".expires")?.classList.contains("expired")).toBe(
      true,
    );
  });

  it("switches source and language, updates the strip and clamps the count", async () => {
    const { elements, view } = setup();
    view.render(
      data({
        stock: stock({
          languages: [
            { language: "ru", label: "Русский", stock: 100, target: 100 },
            { language: "en", label: "English", stock: 20, target: 20 },
          ],
          general: [
            { language: "ru", label: "Русский", stock: 100, target: 100 },
            { language: "en", label: "English", stock: 20, target: 20 },
          ],
        }),
        settings: settings({ maxCount: 3 }),
      }),
    );

    expect(elements.countInput.max).toBe("3");
    expect(elements.countInput.parentElement?.querySelector(".sub")?.textContent).toBe(
      "не больше 3 за раз",
    );

    elements.languageSelect.selectedIndex = 1;
    elements.languageSelect.dispatchEvent(new Event("change"));
    expect(elements.strip.textContent).toContain("Общетематичные · English20 / 20");

    const profileButton = elements.sourceButtons.find(
      (button) => button.dataset.source === "profile",
    );
    profileButton?.click();
    expect(profileButton?.classList.contains("active")).toBe(true);
    expect(elements.profileSelect.disabled).toBe(false);

    elements.profileSelect.selectedIndex = 2;
    elements.profileSelect.dispatchEvent(new Event("change"));
    elements.countInput.value = "100";
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        response({ request_id: "req-3", language: "ru", status: "ready", type: "video" }),
      );
    vi.stubGlobal("fetch", fetchMock);
    elements.buildButton.click();
    await flush();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(elements.countInput.value).toBe("3");
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/v1/content/deliveries/link");
    expect(JSON.parse(String(init.body))).toEqual({
      profile: "profile_2",
      count: 3,
      request_id: expect.any(String),
    });
  });

  it("handles empty stock, missing profile and zero stock honestly", async () => {
    const { elements, toast, view } = setup();

    view.render(
      data({
        stock: stock({ languages: [], general: [] }),
        profiles: [profile(), profile5()],
      }),
    );
    expect(elements.languageSelect.disabled).toBe(true);
    expect(elements.languageSelect.options[0]?.textContent).toBe("Нет доступных языков");
    expect(Array.from(elements.profileSelect.options).map((option) => option.textContent)).toEqual([
      "Выберите профиль",
      "Профиль 1 · Красные флаги",
    ]);
    elements.buildButton.click();
    await Promise.resolve();
    expect(toast.show).toHaveBeenCalledWith("В стоке этого языка нет видео.");

    view.render(data({ profiles: [profile(), profile2()] }));
    const profileButton = elements.sourceButtons.find(
      (button) => button.dataset.source === "profile",
    );
    profileButton?.click();
    elements.buildButton.click();
    await Promise.resolve();
    expect(toast.show).toHaveBeenCalledWith("Выберите профиль.");

    elements.profileSelect.selectedIndex = 1;
    elements.profileSelect.dispatchEvent(new Event("change"));
    elements.buildButton.click();
    await Promise.resolve();
    expect(toast.show).toHaveBeenCalledWith("В стоке выбранного профиля нет файлов.");

    view.render(
      data({
        stock: stock({
          languages: [{ language: "ru", label: "Русский", stock: 0, target: 100 }],
          general: [{ language: "ru", label: "Русский", stock: 0, target: 100 }],
        }),
      }),
    );
    const generalButton = elements.sourceButtons.find(
      (button) => button.dataset.source === "general",
    );
    generalButton?.click();
    elements.buildButton.click();
    await Promise.resolve();
    expect(toast.show).toHaveBeenCalledWith("В стоке этого языка нет видео.");
  });

  it("starts a job, shows progress, polls and reports ready", async () => {
    const { elements, toast, onFinished, view } = setup();
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(response({ request_id: "req-9", language: "ru", status: "building" }))
      .mockResolvedValueOnce(
        response({
          request_id: "req-9",
          language: "ru",
          status: "ready",
          size: 10,
          files: 1,
          url: "https://example.test/zip",
          type: "video",
        }),
      );
    vi.stubGlobal("fetch", fetchMock);
    view.render(data());

    elements.buildButton.click();
    await flush();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(toast.show).toHaveBeenCalledWith("Сборка идёт. Статус обновляется автоматически.");

    elements.buildButton.click();
    await flush();
    expect(toast.show).toHaveBeenCalledWith(
      "Сборка уже идёт. Дождитесь её завершения и попробуйте снова.",
    );

    await vi.advanceTimersByTimeAsync(3000);
    await flush();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1]?.[0]).toBe("/api/v1/content/deliveries/ru/req-9");
    expect(toast.show).toHaveBeenCalledWith("Архив готов — скачайте его по ссылке.");
    expect(onFinished).toHaveBeenCalledWith(
      expect.objectContaining({ requestId: "req-9", status: "ready" }),
    );
  });

  it("keeps polling while building and stops with a timeout", async () => {
    const { elements, toast, onFinished, view } = setup();
    const fetchMock = vi
      .fn()
      .mockResolvedValue(response({ request_id: "req-9", language: "ru", status: "building" }));
    vi.stubGlobal("fetch", fetchMock);
    view.render(data());

    elements.buildButton.click();
    await flush();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(3000);
    await flush();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(onFinished).not.toHaveBeenCalled();

    vi.setSystemTime(BASE_NOW + 30 * 60 * 1000 + 1000);
    await vi.advanceTimersByTimeAsync(3000);
    expect(toast.show).toHaveBeenCalledWith("Сборка идёт дольше 30 минут. Опрос остановлен.");
    expect(onFinished).not.toHaveBeenCalled();
  });

  it("reports terminal empty/failed states and polling errors", async () => {
    const { elements, toast, onFinished, view } = setup();
    view.render(data());

    const runStartFailure = async (job: Record<string, unknown>) => {
      const fetchMock = vi
        .fn()
        .mockResolvedValueOnce(
          response({ request_id: "req-9", language: "ru", status: "building" }),
        )
        .mockResolvedValueOnce(response(job));
      vi.stubGlobal("fetch", fetchMock);
      elements.buildButton.click();
      await flush();
      await vi.advanceTimersByTimeAsync(3000);
      await flush();
      return fetchMock;
    };

    await runStartFailure({ request_id: "req-9", language: "ru", status: "empty" });
    expect(toast.show).toHaveBeenCalledWith("В стоке этого языка нет видео.");
    expect(onFinished).toHaveBeenLastCalledWith(expect.objectContaining({ status: "empty" }));

    await runStartFailure({
      request_id: "req-8",
      language: "ru",
      status: "failed",
      error: "upload failed",
    });
    expect(toast.show).toHaveBeenCalledWith("Сборка не удалась: upload failed");
    expect(onFinished).toHaveBeenLastCalledWith(expect.objectContaining({ status: "failed" }));

    const failedWithoutError = vi
      .fn()
      .mockResolvedValueOnce(response({ request_id: "req-7", language: "ru", status: "failed" }));
    vi.stubGlobal("fetch", failedWithoutError);
    elements.buildButton.click();
    await flush();
    expect(toast.show).toHaveBeenCalledWith("Сборка не удалась");

    const gone = vi
      .fn()
      .mockResolvedValueOnce(response({ request_id: "req-6", language: "ru", status: "building" }))
      .mockResolvedValueOnce(response({ detail: "job not found" }, 404));
    vi.stubGlobal("fetch", gone);
    elements.buildButton.click();
    await flush();
    await vi.advanceTimersByTimeAsync(3000);
    await flush();
    expect(toast.show).toHaveBeenCalledWith("Задача не найдена или её срок истёк.");
  });

  it("reports start and polling failures without staying busy", async () => {
    const { elements, toast, view } = setup();
    view.render(data());

    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("network")));
    elements.buildButton.click();
    await flush();
    expect(toast.show).toHaveBeenCalledWith(
      "Сервер недоступен. Проверьте соединение и попробуйте ещё раз.",
    );

    const pollFailure = vi
      .fn()
      .mockResolvedValueOnce(response({ request_id: "req-5", language: "ru", status: "building" }))
      .mockRejectedValueOnce(new TypeError("network"));
    vi.stubGlobal("fetch", pollFailure);
    elements.buildButton.click();
    await flush();
    await vi.advanceTimersByTimeAsync(3000);
    await flush();
    expect(pollFailure).toHaveBeenCalledTimes(2);
  });

  it("renders archive source fallbacks and settings defaults", () => {
    const { elements, view } = setup();
    view.render(
      data({
        archives: [
          archive({
            profile: "unknown/profile",
            languageLabel: "Немецкий",
            files: null,
            storage: "remote",
            url: "https://example.test/a.zip",
          }),
          archive({
            requestId: "req-local-no-files",
            files: 2,
            languageLabel: "",
          }),
        ],
        settings: settings({ retentionHours: null, maxCount: null }),
      }),
    );

    const rows = Array.from(elements.archiveRows.querySelectorAll("tr"));
    expect(rows[0]?.querySelector("td b")?.textContent).toBe("unknown/profile");
    expect(rows[1]?.querySelector("td .sub")?.textContent).toBe("RU · 2 файла");
    expect(elements.archiveSummary.textContent).toBe("2 · 3,6 МБ");
    expect(elements.archiveNote.textContent).toContain("Хранятся 24 часа");
    expect(elements.countInput.max).toBe("100");
  });

  it("rejects a build when no data was rendered", async () => {
    const { elements, toast } = setup();
    vi.stubGlobal("fetch", vi.fn());
    elements.buildButton.click();
    await Promise.resolve();
    expect(toast.show).not.toHaveBeenCalled();
  });
});
