import { describe, expect, it } from "vitest";

import {
  archiveTypeLabel,
  formatBytes,
  languageName,
  methodLabel,
  pluralFiles,
  pluralHours,
  pluralProfiles,
  profileTypeLabel,
  roleLabel,
  themeLabel,
} from "../../../src/lib/format";

describe("format helpers", () => {
  it("formats bytes with comma decimals and units", () => {
    expect(formatBytes(0)).toBe("0 Б");
    expect(formatBytes(512)).toBe("512 Б");
    expect(formatBytes(1_887_437)).toBe("1,8 МБ");
    expect(formatBytes(13_002_342)).toBe("12,4 МБ");
    expect(formatBytes(14_889_779)).toBe("14,2 МБ");
    expect(formatBytes(2_147_483_648)).toBe("2,0 ГБ");
    expect(formatBytes(Number.NaN)).toBe("—");
    expect(formatBytes(-1)).toBe("—");
  });

  it("maps profile, method, theme and role labels", () => {
    expect(languageName("ru")).toBe("RU");
    expect(profileTypeLabel("shorts")).toBe("Шортсы");
    expect(profileTypeLabel("posts")).toBe("Посты");
    expect(profileTypeLabel("other")).toBe("other");
    expect(methodLabel("generation")).toBe("Генерация");
    expect(methodLabel("programmatic")).toBe("Программная");
    expect(methodLabel("uniqueization")).toBe("Уникализация");
    expect(methodLabel("custom")).toBe("custom");
    expect(themeLabel("psychology")).toBe("Психология");
    expect(themeLabel("dating")).toBe("Dating");
    expect(themeLabel("other")).toBe("other");
    expect(roleLabel("text")).toBe("Текст");
    expect(roleLabel("video")).toBe("Видео");
    expect(roleLabel("image")).toBe("Изображение");
    expect(roleLabel("qa")).toBe("QA");
    expect(roleLabel("custom")).toBe("custom");
  });

  it("labels archive and profile content types", () => {
    expect(archiveTypeLabel("video")).toBe("Шортсы");
    expect(archiveTypeLabel("photo")).toBe("Посты");
    expect(archiveTypeLabel(null)).toBe("—");
    expect(archiveTypeLabel("unknown")).toBe("—");
  });

  it("pluralizes Russian counts correctly", () => {
    expect([1, 2, 4, 5, 11, 12, 14, 21, 22, 25].map(pluralProfiles)).toEqual([
      "профиль",
      "профиля",
      "профиля",
      "профилей",
      "профилей",
      "профилей",
      "профилей",
      "профиль",
      "профиля",
      "профилей",
    ]);
    expect(pluralFiles(1)).toBe("файл");
    expect(pluralFiles(3)).toBe("файла");
    expect(pluralFiles(11)).toBe("файлов");
    expect(pluralHours(1)).toBe("час");
    expect(pluralHours(2)).toBe("часа");
    expect(pluralHours(24)).toBe("часа");
    expect(pluralHours(25)).toBe("часов");
  });
});
