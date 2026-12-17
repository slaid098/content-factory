/** Russian formatting for counts, sizes, labels and profile contracts. */

const BYTE_UNITS = ["Б", "КБ", "МБ", "ГБ"] as const;

const PROFILE_TYPE_NAMES: Record<string, string> = {
  shorts: "Шортсы",
  posts: "Посты",
};

const METHOD_NAMES: Record<string, string> = {
  generation: "Генерация",
  programmatic: "Программная",
  uniqueization: "Уникализация",
};

const THEME_NAMES: Record<string, string> = {
  psychology: "Психология",
  dating: "Dating",
};

const ROLE_NAMES: Record<string, string> = {
  text: "Текст",
  video: "Видео",
  image: "Изображение",
  qa: "QA",
};

/** Format bytes with a comma decimal separator and one decimal for units above bytes. */
export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) {
    return "—";
  }
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < BYTE_UNITS.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const digits = unit === 0 ? 0 : 1;
  const suffix = BYTE_UNITS[unit] ?? BYTE_UNITS[0];
  return `${value.toFixed(digits).replace(".", ",")} ${suffix}`;
}

/** Uppercase language code shown on compact profile cards. */
export function languageName(code: string): string {
  return String(code).toUpperCase();
}

/** Russian profile type label: ``Шортсы`` or ``Посты``. */
export function profileTypeLabel(type: string): string {
  return PROFILE_TYPE_NAMES[type] ?? type;
}

/** Russian production method label. */
export function methodLabel(method: string): string {
  return METHOD_NAMES[method] ?? method;
}

/** Human theme label used by the catalog card. */
export function themeLabel(theme: string): string {
  return THEME_NAMES[theme] ?? theme;
}

/** Human prompt role label. */
export function roleLabel(role: string): string {
  return ROLE_NAMES[role] ?? role;
}

/** Archive content type badge label; a legacy archive without type shows a dash. */
export function archiveTypeLabel(type: string | null): string {
  if (type === "video") {
    return "Шортсы";
  }
  if (type === "photo") {
    return "Посты";
  }
  return "—";
}

/** Russian plural for profiles. */
export function pluralProfiles(count: number): string {
  const m10 = count % 10;
  const m100 = count % 100;
  if (m10 === 1 && m100 !== 11) {
    return "профиль";
  }
  if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) {
    return "профиля";
  }
  return "профилей";
}

/** Russian plural for files in an archive row. */
export function pluralFiles(count: number): string {
  const m10 = count % 10;
  const m100 = count % 100;
  if (m10 === 1 && m100 !== 11) {
    return "файл";
  }
  if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) {
    return "файла";
  }
  return "файлов";
}

/** Russian plural for archive retention hours in the mockup note. */
export function pluralHours(count: number): string {
  const m10 = count % 10;
  const m100 = count % 100;
  if (m10 === 1 && m100 !== 11) {
    return "час";
  }
  if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) {
    return "часа";
  }
  return "часов";
}
