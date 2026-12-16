import { describe, expect, it } from "vitest";

import {
  contentTypeLabel,
  formatBytes,
  formatCount,
  formatSetting,
  languageName,
  methodLabel,
  modeLabel,
  modeWithRaw,
  profileTypeLabel,
  roleLabel,
  rotationLabel,
  statusLabel,
} from "../../../src/lib/format";

describe("formatCount", () => {
  it("formats thousands with a non-breaking space", () => {
    expect(formatCount(1000)).toBe("1\u00a0000");
    expect(formatCount(42)).toBe("42");
  });
});

describe("formatBytes", () => {
  it("uses the matching unit and a comma decimal separator", () => {
    expect(formatBytes(0)).toBe("0 Б");
    expect(formatBytes(1023)).toBe("1023 Б");
    expect(formatBytes(1536)).toBe("1,5 КБ");
    expect(formatBytes(5 * 1024 * 1024)).toBe("5,0 МБ");
    expect(formatBytes(3 * 1024 * 1024 * 1024)).toBe("3,0 ГБ");
  });

  it("returns a dash for negative or non-finite values", () => {
    expect(formatBytes(-1)).toBe("—");
    expect(formatBytes(Number.NaN)).toBe("—");
    expect(formatBytes(Number.POSITIVE_INFINITY)).toBe("—");
  });
});

describe("languageName", () => {
  it("uppercases the code: the title comes from the API", () => {
    expect(languageName("ru")).toBe("RU");
    expect(languageName("de")).toBe("DE");
    expect(languageName("xx")).toBe("XX");
  });
});

describe("statusLabel", () => {
  it("maps known statuses and keeps unknown ones as is", () => {
    expect(statusLabel("building")).toBe("сборка");
    expect(statusLabel("ready_local")).toBe("локально");
    expect(statusLabel("custom")).toBe("custom");
  });
});

describe("profile contract labels", () => {
  it("translates types, methods, modes, roles and rotations", () => {
    expect(profileTypeLabel("shorts")).toBe("Шортсы");
    expect(profileTypeLabel("posts")).toBe("Посты");
    expect(methodLabel("generation")).toBe("Генерация");
    expect(methodLabel("programmatic")).toBe("Программная");
    expect(methodLabel("uniqueization")).toBe("Уникализация");
    expect(modeLabel("auto")).toBe("Авто");
    expect(modeLabel("manual")).toBe("Пауза");
    expect(modeWithRaw("auto")).toBe("Авто (auto)");
    expect(modeWithRaw("manual")).toBe("Пауза (manual)");
    expect(modeWithRaw("")).toBe("");
    expect(rotationLabel("round_robin")).toBe("по кругу");
    expect(rotationLabel("fixed")).toBe("фиксированная");
    expect(rotationLabel("none")).toBe("нет");
    expect(roleLabel("qa")).toBe("QA");
    expect(roleLabel("custom")).toBe("custom");
    expect(contentTypeLabel("photo")).toBe("Фото");
  });

  it("formats arbitrary read-only API values", () => {
    expect(formatSetting(null)).toBe("—");
    expect(formatSetting(true)).toBe("да");
    expect(formatSetting(false)).toBe("нет");
    expect(formatSetting([])).toBe("—");
    expect(formatSetting(["a", "b"])).toBe("a, b");
    expect(formatSetting({ width: 544, audio: true })).toBe("width: 544 · audio: да");
    expect(formatSetting(0.35)).toBe("0.35");
  });
});
