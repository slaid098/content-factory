/** Read-only settings overview grouped by production area; secrets stay hidden. */

import { byId, el, setMessage, setText, toggle } from "./dom";
import { errorMessage } from "./lib/errors";
import { formatSetting } from "./lib/format";
import { ApiError, MESSAGES, requestJson } from "./lib/http";

const READONLY_URL = "/api/v1/content/settings/readonly";
const OVERVIEW_URL = "/api/v1/content/settings/overview";

const PATH_LABELS: Record<string, string> = {
  "run.batch": "Партия (run.batch)",
  "run.interval": "Интервал (run.interval)",
  "run.max_duration": "Макс. длительность (run.max_duration)",
  "run.pause_between_languages": "Пауза между языками (run.pause_between_languages)",
  "session.queries": "Запросов за сессию (session.queries)",
  "session.duration": "Длительность сессии (session.duration)",
  "search.max_queries": "Максимум запросов (search.max_queries)",
  "search.scrolls": "Прокруток (search.scrolls)",
  "filter.max": "Максимум фильтра (filter.max)",
  "download.workers": "Потоков загрузки (download.workers)",
  "delivery.max_count": "Максимум за выдачу (delivery.max_count)",
  "delivery.retention_hours": "Срок хранения, ч (delivery.retention_hours)",
  "delivery.retention_seconds": "Срок хранения, с (delivery.retention_seconds)",
  delivery_retention_hours: "Срок хранения, ч (delivery_retention_hours)",
  device_gate_enabled: "Проверка устройства (device_gate_enabled)",
  link_ttl_hours: "Срок ссылки доступа, ч (link_ttl_hours)",
  link_ttl_seconds: "Срок ссылки доступа, с (link_ttl_seconds)",
  device_ttl_days: "Срок устройства, дн (device_ttl_days)",
  device_ttl_days_value: "Срок устройства, дн (device_ttl_days_value)",
  "device.gate_enabled": "Проверка устройства (device.gate_enabled)",
  "device.link_ttl_hours": "Срок ссылки доступа, ч (device.link_ttl_hours)",
  "device.link_ttl_seconds": "Срок ссылки доступа, с (device.link_ttl_seconds)",
  "device.ttl_days": "Срок устройства, дн (device.ttl_days)",
  "generator.target": "Цель стока (generator.target)",
  "generator.refill_at": "Порог добора (generator.refill_at)",
  "generator.rent_pool_size": "Пул аренды (generator.rent_pool_size)",
  "generator.videos_per_server": "Видео на сервер (generator.videos_per_server)",
  "generator.max_servers": "Максимум серверов (generator.max_servers)",
  "generator.offer_refresh_seconds": "Обновление предложений, с (generator.offer_refresh_seconds)",
  "generator.server_ready_timeout": "Готовность сервера, с (generator.server_ready_timeout)",
  "generator.comfy_health_timeout": "Comfy health, с (generator.comfy_health_timeout)",
  "generator.comfy_job_timeout": "Comfy задание, с (generator.comfy_job_timeout)",
  "generator.comfy_health_interval": "Comfy интервал, с (generator.comfy_health_interval)",
  "generator.max_cost_per_hour": "Максимальная цена, $/ч (generator.max_cost_per_hour)",
  "generator.stale_instance_hours": "Устаревший инстанс, ч (generator.stale_instance_hours)",
  "generator.safety_enabled": "Проверка безопасности (generator.safety_enabled)",
  "generator.safety_frames": "Кадров проверки (generator.safety_frames)",
  "generator.safety_threshold": "Порог безопасности (generator.safety_threshold)",
  "generator.safety_nude_threshold": "Порог наготы (generator.safety_nude_threshold)",
  "generator.safety_frame_attempts": "Попыток кадра (generator.safety_frame_attempts)",
  "generator.model": "Модель (generator.model)",
  "generator.judge_model": "Модель судьи (generator.judge_model)",
  "safety.enabled": "Проверка безопасности (safety.enabled)",
  "safety.frames": "Кадров проверки (safety.frames)",
  "safety.threshold": "Порог безопасности (safety.threshold)",
  "safety.nude_threshold": "Порог наготы (safety.nude_threshold)",
  "safety.frame_attempts": "Попыток кадра (safety.frame_attempts)",
  "prefect.available": "Prefect доступен (prefect.available)",
  "prefect.status": "Статус Prefect (prefect.status)",
};

const SECRET_KEY =
  /(token|secret|password|passwd|api[_-]?key|authorization|database_url|dsn|private|telegram.*key|bot.*key)/i;

export interface SettingsViewOptions {
  onOverview?: (overview: Record<string, unknown>) => void;
}

export interface SettingsView {
  load: (force?: boolean) => Promise<Record<string, unknown> | null>;
}

interface Ui {
  container: HTMLElement;
  message: HTMLElement;
  refresh: HTMLButtonElement;
  loading: HTMLElement;
}

/** Build the settings tab: a grouped read-only projection of the API overview. */
export function createSettingsView(options: SettingsViewOptions = {}): SettingsView {
  const ui: Ui = {
    container: byId("settings-overview"),
    message: byId("settings-message"),
    refresh: byId<HTMLButtonElement>("settings-refresh"),
    loading: byId("settings-loading"),
  };
  let loaded = false;
  let loadingPromise: Promise<Record<string, unknown> | null> | null = null;

  async function load(force = false): Promise<Record<string, unknown> | null> {
    if (loadingPromise !== null) {
      return loadingPromise;
    }
    if (loaded && !force) {
      return null;
    }
    loadingPromise = runLoad().finally(() => {
      loadingPromise = null;
    });
    return loadingPromise;
  }

  async function runLoad(): Promise<Record<string, unknown> | null> {
    ui.refresh.disabled = true;
    ui.refresh.classList.add("is-busy");
    ui.container.setAttribute("aria-busy", "true");
    setText(ui.loading, "Загружаем настройки…");
    toggle(ui.loading, true);
    setMessage(ui.message, "");
    let firstError: unknown = null;
    try {
      let data: unknown;
      try {
        data = await requestJson(READONLY_URL);
      } catch (error) {
        firstError = error;
        data = await requestJson(OVERVIEW_URL);
      }
      if (!isRecord(data)) {
        throw new ApiError(MESSAGES.badResponse, 0);
      }
      renderOverview(ui.container, data);
      loaded = true;
      options.onOverview?.(data);
      return data;
    } catch (error) {
      loaded = false;
      setMessage(ui.message, errorMessage(firstError ?? error));
      return null;
    } finally {
      ui.refresh.disabled = false;
      ui.refresh.classList.remove("is-busy");
      ui.container.setAttribute("aria-busy", "false");
      toggle(ui.loading, false);
    }
  }

  ui.refresh.addEventListener("click", () => {
    void load(true);
  });

  return { load };
}

function renderOverview(container: HTMLElement, data: Record<string, unknown>): void {
  const nodes: HTMLElement[] = [
    buildProductionGroup(data),
    buildDeliveryGroup(data),
    buildGeneratorGroup(data),
    buildStepsGroup(data),
    buildPrefectGroup(data),
  ];
  container.replaceChildren(...nodes);
}

function buildProductionGroup(data: Record<string, unknown>): HTMLElement {
  const group = groupSection("Производство", "production");
  for (const key of ["run", "session", "search", "filter", "download"]) {
    appendSubsection(group, key, data[key]);
  }
  if (isRecord(data.languages)) {
    const rows: Row[] = [];
    flattenInto(rows, data.languages, "languages");
    group.append(buildList(rows, "Языки"));
  }
  if (isEmptyGroup(group)) {
    group.append(el("p", "empty", "Нет данных."));
  }
  return group;
}

function buildDeliveryGroup(data: Record<string, unknown>): HTMLElement {
  const group = groupSection("Выдача и доступ", "delivery");
  const deliveryRows: Row[] = [];
  if (isRecord(data.delivery) && Object.keys(data.delivery).length > 0) {
    flattenInto(deliveryRows, data.delivery, "delivery");
  } else if ("delivery_retention_hours" in data) {
    deliveryRows.push({
      label: labelFor("delivery_retention_hours"),
      value: sanitizeValue(data.delivery_retention_hours),
    });
  }
  const deviceRows: Row[] = [];
  if (isRecord(data.device) && Object.keys(data.device).length > 0) {
    flattenInto(deviceRows, data.device, "device");
  } else {
    for (const key of [
      "device_gate_enabled",
      "link_ttl_hours",
      "link_ttl_seconds",
      "device_ttl_days",
      "device_ttl_days_value",
    ]) {
      if (key in data) {
        deviceRows.push({ label: labelFor(key), value: sanitizeValue(data[key]) });
      }
    }
  }
  group.append(buildListOrEmpty([...deliveryRows, ...deviceRows]));
  return group;
}

function buildGeneratorGroup(data: Record<string, unknown>): HTMLElement {
  const group = groupSection("Генератор и QA", "generator");
  const generatorRows: Row[] = [];
  flattenInto(generatorRows, data.generator, "generator");
  const safetyRows: Row[] = [];
  flattenInto(safetyRows, data.safety, "safety");
  if (generatorRows.length === 0) {
    for (const key of [
      "rent_pool_size",
      "comfy_job_timeout",
      "comfy_health_timeout",
      "safety_frames",
      "safety_threshold",
      "safety_nude_threshold",
      "safety_frame_attempts",
    ]) {
      if (key in data) {
        generatorRows.push({ label: labelFor(key), value: sanitizeValue(data[key]) });
      }
    }
  }
  const rows = [...generatorRows, ...safetyRows];
  if (rows.length > 0) {
    group.append(buildList(rows));
  }
  if (isRecord(data.env)) {
    const envRows: Row[] = [];
    flattenInto(envRows, data.env, "env");
    if (envRows.length > 0) {
      group.append(buildList(envRows, "Окружение"));
    }
  }
  if (isEmptyGroup(group)) {
    group.append(el("p", "empty", "Нет данных."));
  }
  return group;
}

function buildStepsGroup(data: Record<string, unknown>): HTMLElement {
  const group = groupSection("Шаги и предохранитель", "steps");
  const steps = firstPopulated(data.steps, data.step_defaults, data.step_settings);
  if (isRecord(steps)) {
    for (const [name, value] of Object.entries(steps)) {
      if (isRecord(value)) {
        const rows: Row[] = [];
        flattenInto(rows, value, name);
        group.append(buildList(rows, name));
      } else {
        const rows: Row[] = [{ label: labelFor(name), value: sanitizeValue(value) }];
        group.append(buildList(rows, name));
      }
    }
  }
  const profileSteps = Array.isArray(data.profile_steps) ? data.profile_steps : [];
  if (profileSteps.length > 0) {
    const subsection = el("div", "settings-subsection");
    subsection.append(el("h4", "", "Шаги профилей"));
    let rendered = false;
    for (const item of profileSteps) {
      if (!isRecord(item)) {
        continue;
      }
      const profile = stringValue(item.profile_id) || stringValue(item.profileId) || "profile";
      const step = stringValue(item.step) || "step";
      const rows: Row[] = [];
      flattenInto(rows, item, `${profile}.${step}`);
      subsection.append(buildList(rows, `${profile} · ${step}`));
      rendered = true;
    }
    if (rendered) {
      group.append(subsection);
    }
  }
  if (isEmptyGroup(group)) {
    group.append(el("p", "empty", "Нет данных."));
  }
  return group;
}

function buildPrefectGroup(data: Record<string, unknown>): HTMLElement {
  const group = groupSection("Расписания Prefect", "prefect");
  const prefect = isRecord(data.prefect) ? data.prefect : {};
  const prefectRows: Row[] = [];
  for (const key of ["available", "status"]) {
    if (key in prefect) {
      prefectRows.push({ label: labelFor(`prefect.${key}`), value: sanitizeValue(prefect[key]) });
    }
  }
  if (prefectRows.length > 0) {
    group.append(buildList(prefectRows));
  }
  const schedules = firstPopulated(
    data.prefect_schedules,
    data.schedules,
    isRecord(prefect) ? prefect.schedules : undefined,
  );
  if (schedules !== undefined && schedules !== null) {
    const rows: Row[] = [];
    flattenInto(rows, schedules, "prefect_schedules");
    if (rows.length > 0) {
      group.append(buildList(rows));
    }
  }
  if (prefectRows.length === 0 && isEmptyGroup(group) && isRecord(prefect.deployments)) {
    const rows: Row[] = [];
    flattenInto(rows, prefect.deployments, "prefect.deployments");
    group.append(buildListOrEmpty(rows));
  }
  if (isEmptyGroup(group)) {
    group.append(el("p", "empty", "Нет данных."));
  }
  return group;
}

interface Row {
  label: string;
  value: unknown;
}

function groupSection(title: string, group: string): HTMLElement {
  const section = el("section", "settings-block settings-card");
  section.dataset.group = group;
  const heading = el("h3", "", title);
  section.append(heading);
  return section;
}

function appendSubsection(parent: HTMLElement, title: string, value: unknown): void {
  if (!isRecord(value) || Object.keys(value).length === 0) {
    return;
  }
  const rows: Row[] = [];
  flattenInto(rows, value, title);
  if (rows.length > 0) {
    parent.append(buildList(rows));
  }
}

function buildListOrEmpty(rows: Row[]): HTMLElement {
  if (rows.length === 0) {
    return el("p", "empty", "Нет данных.");
  }
  return buildList(rows);
}

function buildList(rows: Row[], title?: string): HTMLElement {
  const wrapper = el("div", "settings-subsection");
  if (title !== undefined && title !== "") {
    wrapper.append(el("h4", "", title));
  }
  const list = el("dl", "settings-list");
  for (const row of rows) {
    const item = el("div", "settings-row");
    item.append(el("dt", "", row.label), el("dd", "", formatSetting(row.value)));
    list.append(item);
  }
  wrapper.append(list);
  return wrapper;
}

function flattenInto(rows: Row[], value: unknown, path: string, depth = 0): void {
  if (!isRecord(value)) {
    if (value !== undefined) {
      rows.push({ label: labelFor(path), value: sanitizeValue(value) });
    }
    return;
  }
  const entries = Object.entries(value).filter(([key]) => !SECRET_KEY.test(key));
  if (entries.length === 0) {
    if (Object.keys(value).length === 0) {
      rows.push({ label: labelFor(path), value: "—" });
    }
    return;
  }
  for (const [key, entry] of entries) {
    const childPath = path === "" ? key : `${path}.${key}`;
    if (isRecord(entry) && Object.keys(entry).length > 0 && depth < 3) {
      flattenInto(rows, entry, childPath, depth + 1);
    } else {
      rows.push({ label: labelFor(childPath), value: sanitizeValue(entry) });
    }
  }
}

function sanitizeValue(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value.map(sanitizeValue);
  }
  if (isRecord(value)) {
    const cleaned: Record<string, unknown> = {};
    for (const [key, entry] of Object.entries(value)) {
      if (!SECRET_KEY.test(key)) {
        cleaned[key] = sanitizeValue(entry);
      }
    }
    return cleaned;
  }
  return value;
}

function labelFor(path: string): string {
  const known = PATH_LABELS[path];
  if (known !== undefined) {
    return known;
  }
  const last = path.split(".").pop() ?? path;
  const lastKnown = PATH_LABELS[last];
  if (lastKnown !== undefined) {
    return `${lastKnown} · ${path}`;
  }
  return path;
}

function firstPopulated(...values: unknown[]): unknown {
  for (const value of values) {
    if (isRecord(value) && Object.keys(value).length > 0) {
      return value;
    }
    if (Array.isArray(value) && value.length > 0) {
      return value;
    }
  }
  return undefined;
}

function isEmptyGroup(group: HTMLElement): boolean {
  return group.children.length <= 1;
}

function stringValue(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
