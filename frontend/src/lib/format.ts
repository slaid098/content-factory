/** Russian formatting for counts, sizes, statuses and profile contracts. */

const BYTE_UNITS = ["Б", "КБ", "МБ", "ГБ"] as const;
const STATUS_NAMES: Record<string, string> = {
  building: "сборка",
  ready: "готово",
  ready_local: "локально",
  empty: "нет видео",
  failed: "ошибка",
  running: "идёт",
  generating: "генерация",
  postprocessing: "постобработка",
  done: "готово",
  dry_run: "пробный",
};
const PROFILE_TYPE_NAMES: Record<string, string> = {
  shorts: "Шортсы",
  posts: "Посты",
};
const METHOD_NAMES: Record<string, string> = {
  generation: "Генерация",
  programmatic: "Программная",
  uniqueization: "Уникализация",
};
const ROTATION_NAMES: Record<string, string> = {
  round_robin: "по кругу",
  fixed: "фиксированная",
  none: "нет",
};
const ROLE_NAMES: Record<string, string> = {
  text: "Текст",
  video: "Видео",
  image: "Изображение",
  qa: "QA",
};
const CONTENT_TYPE_NAMES: Record<string, string> = {
  video: "Видео",
  photo: "Фото",
};

export function formatCount(value: number): string {
  return String(value).replace(/\B(?=(\d{3})+(?!\d))/g, "\u00a0");
}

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

export function languageName(code: string): string {
  return String(code).toUpperCase();
}

export function statusLabel(status: string): string {
  return STATUS_NAMES[status] ?? status;
}

export function profileTypeLabel(type: string): string {
  return PROFILE_TYPE_NAMES[type] ?? type;
}

export function methodLabel(method: string): string {
  return METHOD_NAMES[method] ?? method;
}

export function modeLabel(mode: string): string {
  if (mode === "auto") {
    return "Авто";
  }
  if (mode === "manual") {
    return "Пауза";
  }
  return mode || "—";
}

/** Show the human mode label together with the API value for technical clarity. */
export function modeWithRaw(mode: string): string {
  if (mode === "") {
    return "";
  }
  const label = modeLabel(mode);
  return label === mode ? mode : `${label} (${mode})`;
}

export function rotationLabel(rotation: string): string {
  return ROTATION_NAMES[rotation] ?? rotation;
}

export function roleLabel(role: string): string {
  return ROLE_NAMES[role] ?? role;
}

export function contentTypeLabel(type: string): string {
  return CONTENT_TYPE_NAMES[type] ?? type;
}

/** Format an arbitrary API setting value for compact read-only rows. */
export function formatSetting(value: unknown): string {
  if (value === null || value === undefined) {
    return "—";
  }
  if (typeof value === "boolean") {
    return value ? "да" : "нет";
  }
  if (Array.isArray(value)) {
    if (value.length === 0) {
      return "—";
    }
    return value.map((item) => formatSetting(item)).join(", ");
  }
  if (typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>);
    return entries.length === 0
      ? "—"
      : entries.map(([key, item]) => `${key}: ${formatSetting(item)}`).join(" · ");
  }
  return String(value);
}
