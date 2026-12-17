import { afterEach, beforeEach, describe, expect, it } from "vitest";

import type { SettingGroup } from "../../src/api";
import { createSettingsView } from "../../src/settings";
import { resetPage } from "./helpers";

function groups(): SettingGroup[] {
  return [
    {
      key: "production",
      title: "Производство",
      source: "config.yaml · API",
      open: true,
      rows: [
        { key: "run.batch", description: "Размер батча сбора", value: "20", src: "config" },
        {
          key: "run.interval",
          description: "Интервал тика (не cron Prefect)",
          value: "15 мин",
          src: "config",
        },
      ],
    },
    {
      key: "delivery_access",
      title: "Выдача и доступ",
      source: "env",
      open: true,
      rows: [],
    },
    {
      key: "generator_qa",
      title: "Генератор и QA",
      source: "env",
      open: true,
      rows: [],
    },
    {
      key: "steps_guard",
      title: "Шаги и предохранитель",
      source: "БД · API шагов",
      open: true,
      rows: [],
    },
    {
      key: "prefect",
      title: "Расписания Prefect",
      source: "prefect.yaml",
      open: false,
      rows: [
        {
          key: "collect / filter",
          description: "Тики сбора",
          value: "*/15 мин",
          src: "prefect",
        },
      ],
    },
    {
      key: "secrets_llm",
      title: "Секреты и LLM",
      source: "env · только чтение",
      open: false,
      rows: [
        {
          key: "OPENAI_API_KEY",
          description: "Ключ LLM; в интерфейсе не показывается",
          value: "скрыт",
          src: "env",
        },
      ],
    },
  ];
}

beforeEach(() => {
  resetPage();
});

afterEach(() => {
  resetPage();
});

describe("read-only settings view", () => {
  it("fills the six ordered details groups from API rows", () => {
    const details = Array.from(
      document.querySelectorAll<HTMLDetailsElement>("#view-settings details"),
    );
    const view = createSettingsView({ groups: details });

    view.render(groups());

    expect(details).toHaveLength(6);
    expect(details.map((item) => item.querySelector("summary")?.textContent?.trim())).toEqual([
      "Производство config.yaml · API",
      "Выдача и доступ env",
      "Генератор и QA env",
      "Шаги и предохранитель БД · API шагов",
      "Расписания Prefect prefect.yaml",
      "Секреты и LLM env · только чтение",
    ]);
    expect(details.map((item) => item.open)).toEqual([true, true, true, true, false, false]);
    expect(
      Array.from(details[0]?.querySelectorAll(".set-row") ?? []).map((row) => ({
        key: row.querySelector(".set-key")?.textContent,
        desc: row.querySelector(".set-desc")?.textContent,
        value: row.querySelector(".set-val")?.textContent,
        src: row.querySelector(".src")?.textContent,
      })),
    ).toEqual([
      {
        key: "run.batch",
        desc: "Размер батча сбора",
        value: "20 config",
        src: "config",
      },
      {
        key: "run.interval",
        desc: "Интервал тика (не cron Prefect)",
        value: "15 мин config",
        src: "config",
      },
    ]);
    expect(details[4]?.querySelector(".set-val")?.textContent).toBe("*/15 мин prefect");
    expect(details[5]?.querySelector(".set-val")?.textContent).toBe("скрыт env");
    expect(details[1]?.querySelector(".set-list")?.children).toHaveLength(0);
  });

  it("skips missing groups and still updates available ones", () => {
    const details = Array.from(
      document.querySelectorAll<HTMLDetailsElement>("#view-settings details"),
    );
    const view = createSettingsView({ groups: details });

    view.render([
      {
        key: "production",
        title: "Другое",
        source: "src",
        open: false,
        rows: [],
      },
    ]);

    expect(details[0]?.open).toBe(false);
    expect(details[0]?.querySelector("summary")?.textContent?.trim()).toBe("Другое src");
    expect(details[1]?.querySelector("summary")?.textContent?.trim()).toBe("Выдача и доступ");
  });

  it("ignores groups whose details block has no summary or list", () => {
    const bare = document.createElement("details");
    const view = createSettingsView({ groups: [bare] });
    expect(() =>
      view.render([
        { key: "production", title: "Производство", source: "config", open: true, rows: [] },
      ]),
    ).not.toThrow();
    expect(bare.open).toBe(true);
  });
});
