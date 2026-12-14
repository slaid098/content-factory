/** Global settings: read-only generator panel and the editable runtime form. */

import { byId, el, setMessage, toggle } from "./dom";
import { errorMessage } from "./lib/errors";
import { ApiError, MESSAGES, request, requestJson } from "./lib/http";

const SETTINGS_URL = "/api/v1/content/settings";
const GENERATOR_URL = "/api/v1/content/settings/generator";
const PREVIEW_URL = "/api/v1/content/settings/preview";
const THEMES_URL = "/api/v1/content/settings/themes";
const LANGUAGES_URL = "/api/v1/content/settings/languages";
const LANGUAGE_CATALOG_URL = "/api/v1/content/settings/languages/catalog";

const GENERATOR_FIELDS: Array<[string, string]> = [
  ["rent_pool_size", "Пул аренды"],
  ["max_servers", "Максимум серверов"],
  ["videos_per_server", "Видео на сервер"],
  ["offer_refresh_seconds", "Обновление предложений, с"],
  ["server_ready_timeout", "Готовность сервера, с"],
  ["comfy_health_timeout", "Comfy health, с"],
  ["comfy_job_timeout", "Comfy задание, с"],
  ["comfy_health_interval", "Comfy интервал, с"],
  ["stale_instance_hours", "Устаревший инстанс, ч"],
  ["safety_enabled", "Проверка безопасности"],
  ["safety_frames", "Кадров проверки"],
  ["safety_threshold", "Порог безопасности"],
  ["safety_nude_threshold", "Порог наготы"],
  ["safety_frame_attempts", "Попыток кадра"],
  ["max_cost_per_hour", "Максимальная цена, $/ч"],
  ["model", "Модель"],
];

export interface SettingsViewOptions {
  onLimits: (settings: Record<string, unknown>) => void;
}

export interface SettingsView {
  load: (force?: boolean) => Promise<Record<string, unknown> | null>;
}

interface ThemeEntry {
  code: string;
  title: string;
}

interface LanguageEntry {
  code: string;
  title: string;
  stock_target: number;
}

interface CatalogLanguage {
  code: string;
  title: string;
}

function settingsUi() {
  return {
    form: byId<HTMLFormElement>("settings-form"),
    themes: byId("settings-themes"),
    themeForm: byId<HTMLFormElement>("settings-theme-form"),
    themeCode: byId<HTMLInputElement>("settings-theme-code"),
    themeTitle: byId<HTMLInputElement>("settings-theme-title"),
    themeAdd: byId<HTMLButtonElement>("settings-theme-add"),
    themeMessage: byId("settings-themes-message"),
    languages: byId("settings-languages"),
    languageForm: byId<HTMLFormElement>("settings-language-form"),
    languageCatalog: byId<HTMLSelectElement>("settings-language-catalog"),
    languageTarget: byId<HTMLInputElement>("settings-language-target"),
    languageAdd: byId<HTMLButtonElement>("settings-language-add"),
    languageMessage: byId("settings-languages-message"),
    batch: byId<HTMLInputElement>("settings-batch"),
    interval: byId<HTMLInputElement>("settings-interval"),
    maxDuration: byId<HTMLInputElement>("settings-max-duration"),
    sessionQueries: byId<HTMLInputElement>("settings-session-queries"),
    sessionDuration: byId<HTMLInputElement>("settings-session-duration"),
    maxQueries: byId<HTMLInputElement>("settings-max-queries"),
    scrolls: byId<HTMLInputElement>("settings-search-scrolls"),
    filterMax: byId<HTMLInputElement>("settings-filter-max"),
    workers: byId<HTMLInputElement>("settings-workers"),
    deliveryMax: byId<HTMLInputElement>("settings-delivery-max"),
    preview: byId<HTMLButtonElement>("settings-preview"),
    apply: byId<HTMLButtonElement>("settings-apply"),
    status: byId("settings-status"),
    diff: byId("settings-diff"),
    diffText: byId("settings-diff-text"),
    backup: byId("settings-backup"),
    message: byId("settings-message"),
    refresh: byId<HTMLButtonElement>("settings-refresh"),
    generator: byId("settings-generator"),
    generatorMessage: byId("settings-generator-message"),
  };
}

/**
 * Build the settings tab: the read-only generator facts and the runtime form.
 */
export function createSettingsView(options: SettingsViewOptions): SettingsView {
  const ui = settingsUi();
  let loaded = false;
  let busy = false;
  let catalogBusy = false;
  let catalog: CatalogLanguage[] = [];
  let added: LanguageEntry[] = [];
  let previewValid = false;
  let previewPayload: string | null = null;

  async function load(force = false): Promise<Record<string, unknown> | null> {
    if (busy) {
      return null;
    }
    if (loaded && !force) {
      return null;
    }
    ui.refresh.disabled = true;
    ui.refresh.classList.add("is-busy");
    ui.form.setAttribute("aria-busy", "true");
    setMessage(ui.message, "");
    setMessage(ui.generatorMessage, "");
    setMessage(ui.themeMessage, "");
    setMessage(ui.languageMessage, "");
    setStatus("Загружаем настройки…", false);
    try {
      const [settingsResult, generatorResult, themesResult, languagesResult, catalogResult] =
        await Promise.allSettled([
          requestJson(SETTINGS_URL),
          requestJson(GENERATOR_URL),
          requestJson(THEMES_URL),
          requestJson(LANGUAGES_URL),
          requestJson(LANGUAGE_CATALOG_URL),
        ]);
      if (generatorResult.status === "fulfilled") {
        renderGenerator(generatorResult.value);
      } else {
        setMessage(ui.generatorMessage, errorMessage(generatorResult.reason));
      }
      renderThemes(themesResult);
      renderLanguages(languagesResult);
      renderLanguageCatalog(catalogResult);
      if (settingsResult.status === "rejected") {
        loaded = false;
        setMessage(ui.message, errorMessage(settingsResult.reason));
        setStatus("Настройки недоступны.", true);
        return null;
      }
      let settings: Record<string, unknown>;
      try {
        settings = asSettings(settingsResult.value);
      } catch (error) {
        loaded = false;
        setMessage(ui.message, errorMessage(error));
        setStatus("Настройки недоступны.", true);
        return null;
      }
      fillForm(settings);
      resetDiff();
      setStatus("", false);
      loaded = true;
      options.onLimits(settings);
      return settings;
    } finally {
      ui.refresh.disabled = busy;
      ui.refresh.classList.remove("is-busy");
      ui.form.setAttribute("aria-busy", String(busy));
    }
  }

  function renderGenerator(value: unknown): void {
    const generator = asObject(value);
    const nodes = GENERATOR_FIELDS.map(([key, label]) => {
      const row = el("div", "settings-row");
      row.append(el("dt", "", label), el("dd", "", formatValue(generator[key])));
      return row;
    });
    ui.generator.replaceChildren(...nodes);
  }

  function renderThemes(result: PromiseSettledResult<unknown>): void {
    if (result.status === "rejected") {
      setMessage(ui.themeMessage, catalogError(result.reason));
      ui.themes.replaceChildren();
      return;
    }
    const entries = asThemes(result.value);
    const nodes = entries.map((theme) => {
      const row = el("div", "settings-catalog-row");
      const name = el("div", "settings-catalog-name");
      name.append(el("span", "", theme.title), el("span", "settings-catalog-code", theme.code));
      const remove = el("button", "button ghost", "Удалить");
      remove.type = "button";
      remove.setAttribute("aria-label", `Удалить тему ${theme.title}`);
      remove.addEventListener("click", () => {
        void removeTheme(theme.code);
      });
      const actions = el("div", "settings-catalog-actions");
      actions.append(remove);
      row.append(name, actions);
      return row;
    });
    if (nodes.length === 0) {
      ui.themes.replaceChildren(el("p", "empty", "Тем пока нет."));
      return;
    }
    ui.themes.replaceChildren(...nodes);
  }

  function renderLanguages(result: PromiseSettledResult<unknown>): void {
    if (result.status === "rejected") {
      setMessage(ui.languageMessage, catalogError(result.reason));
      ui.languages.replaceChildren();
      return;
    }
    added = asLanguages(result.value);
    const nodes = added.map((language) => {
      const row = el("div", "settings-catalog-row");
      const name = el("div", "settings-catalog-name");
      name.append(
        el("span", "", language.title),
        el("span", "settings-catalog-code", language.code),
      );
      const target = el("input", "settings-catalog-target");
      target.type = "number";
      target.inputMode = "numeric";
      target.min = "0";
      target.max = "100000";
      target.step = "1";
      target.value = String(language.stock_target);
      target.setAttribute("aria-label", `Цель General: ${language.title}`);
      const save = el("button", "button secondary", "Сохранить");
      save.type = "button";
      save.addEventListener("click", () => {
        void saveLanguageTarget(language.code, language.title, target);
      });
      const remove = el("button", "button ghost", "Удалить");
      remove.type = "button";
      remove.setAttribute("aria-label", `Удалить язык ${language.title}`);
      remove.addEventListener("click", () => {
        void removeLanguage(language.code);
      });
      const actions = el("div", "settings-catalog-actions");
      actions.append(target, save, remove);
      row.append(name, actions);
      return row;
    });
    if (nodes.length === 0) {
      ui.languages.replaceChildren(el("p", "empty", "Языки не добавлены."));
    } else {
      ui.languages.replaceChildren(...nodes);
    }
    fillLanguageCatalog();
  }

  function renderLanguageCatalog(result: PromiseSettledResult<unknown>): void {
    if (result.status === "rejected") {
      catalog = [];
      setMessage(ui.languageMessage, catalogError(result.reason));
    } else {
      catalog = asCatalog(result.value);
    }
    fillLanguageCatalog();
  }

  function fillLanguageCatalog(): void {
    const taken = new Set(added.map((language) => language.code));
    const options = catalog.filter((language) => !taken.has(language.code));
    const nodes = options.map((language) => {
      const option = el("option", "", language.title);
      option.value = language.code;
      return option;
    });
    if (nodes.length === 0) {
      const option = el("option", "", "Все языки добавлены");
      option.value = "";
      ui.languageCatalog.replaceChildren(option);
      ui.languageCatalog.disabled = true;
      ui.languageAdd.disabled = true;
      return;
    }
    ui.languageCatalog.replaceChildren(...nodes);
    ui.languageCatalog.disabled = false;
    ui.languageAdd.disabled = catalogBusy;
  }

  async function addTheme(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (busy || catalogBusy) {
      return;
    }
    const code = ui.themeCode.value.trim();
    const title = ui.themeTitle.value.trim();
    if (!code || !title) {
      setMessage(ui.themeMessage, "Укажите код и название темы.");
      return;
    }
    setCatalogBusy(true);
    setMessage(ui.themeMessage, "");
    try {
      await requestJson(THEMES_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code, title }),
      });
      ui.themeCode.value = "";
      ui.themeTitle.value = "";
      await refreshCatalogs();
    } catch (error) {
      setMessage(ui.themeMessage, catalogError(error));
    } finally {
      setCatalogBusy(false);
    }
  }

  async function removeTheme(code: string): Promise<void> {
    if (busy || catalogBusy) {
      return;
    }
    setCatalogBusy(true);
    setMessage(ui.themeMessage, "");
    try {
      await request(`${THEMES_URL}/${encodeURIComponent(code)}`, { method: "DELETE" });
      await refreshCatalogs();
    } catch (error) {
      setMessage(ui.themeMessage, catalogError(error));
    } finally {
      setCatalogBusy(false);
    }
  }

  async function addLanguage(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (busy || catalogBusy) {
      return;
    }
    const code = ui.languageCatalog.value;
    if (!code) {
      setMessage(ui.languageMessage, "Выберите язык из каталога.");
      return;
    }
    let target: number;
    try {
      target = readInt(ui.languageTarget, "Цель General", 0, 100000);
    } catch (error) {
      setMessage(ui.languageMessage, errorMessage(error));
      return;
    }
    setCatalogBusy(true);
    setMessage(ui.languageMessage, "");
    try {
      await requestJson(LANGUAGES_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code, stock_target: target }),
      });
      await refreshCatalogs();
    } catch (error) {
      setMessage(ui.languageMessage, catalogError(error));
    } finally {
      setCatalogBusy(false);
    }
  }

  async function saveLanguageTarget(
    code: string,
    title: string,
    input: HTMLInputElement,
  ): Promise<void> {
    if (busy || catalogBusy) {
      return;
    }
    let target: number;
    try {
      target = readInt(input, `Цель General (${title})`, 0, 100000);
    } catch (error) {
      setMessage(ui.languageMessage, errorMessage(error));
      return;
    }
    setCatalogBusy(true);
    setMessage(ui.languageMessage, "");
    try {
      await requestJson(`${LANGUAGES_URL}/${encodeURIComponent(code)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ stock_target: target }),
      });
      await refreshCatalogs();
    } catch (error) {
      setMessage(ui.languageMessage, catalogError(error));
    } finally {
      setCatalogBusy(false);
    }
  }

  async function removeLanguage(code: string): Promise<void> {
    if (busy || catalogBusy) {
      return;
    }
    setCatalogBusy(true);
    setMessage(ui.languageMessage, "");
    try {
      await request(`${LANGUAGES_URL}/${encodeURIComponent(code)}`, { method: "DELETE" });
      await refreshCatalogs();
    } catch (error) {
      setMessage(ui.languageMessage, catalogError(error));
    } finally {
      setCatalogBusy(false);
    }
  }

  async function refreshCatalogs(): Promise<void> {
    const [themesResult, languagesResult, catalogResult] = await Promise.allSettled([
      requestJson(THEMES_URL),
      requestJson(LANGUAGES_URL),
      requestJson(LANGUAGE_CATALOG_URL),
    ]);
    renderThemes(themesResult);
    renderLanguages(languagesResult);
    renderLanguageCatalog(catalogResult);
  }

  function setCatalogBusy(value: boolean): void {
    catalogBusy = value;
    ui.themeForm.setAttribute("aria-busy", String(value));
    ui.languageForm.setAttribute("aria-busy", String(value));
    ui.themeAdd.disabled = value;
    ui.languageAdd.disabled = value || ui.languageCatalog.disabled;
  }

  async function apply(event: SubmitEvent): Promise<void> {
    event.preventDefault();
    if (!previewValid || busy) {
      if (!previewValid) {
        setStatus("Сначала нажмите «Проверить».", true);
      }
      return;
    }
    let payload: Record<string, unknown>;
    let current: string;
    try {
      payload = buildPayload();
      current = JSON.stringify(payload);
    } catch (error) {
      resetDiff();
      setStatus(errorMessage(error), true);
      return;
    }
    if (current !== previewPayload) {
      resetDiff();
      setStatus("Настройки изменены. Нажмите «Проверить» заново.", false);
      return;
    }
    setBusy(true, "apply");
    setMessage(ui.message, "");
    setStatus("Применяем настройки…", false);
    try {
      const response = await requestJson(SETTINGS_URL, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const body = asObject(response);
      const settings = asSettings(body.settings);
      fillForm(settings);
      previewValid = false;
      previewPayload = null;
      const changed = Boolean(body.changed);
      if (changed) {
        const diff = typeof body.diff === "string" ? body.diff : "";
        showDiff(diff);
        setStatus("Настройки применены.", false);
        const backup = typeof body.backup === "string" ? body.backup : "";
        if (backup) {
          ui.backup.textContent = `Бэкап: ${backup}`;
          toggle(ui.backup, true);
        } else {
          toggle(ui.backup, false);
        }
        options.onLimits(settings);
      } else {
        resetDiff();
        setStatus("Изменений нет. Файл не изменён.", false);
        toggle(ui.backup, false);
      }
    } catch (error) {
      setStatus("Применить не удалось.", true);
      setMessage(ui.message, errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  async function preview(): Promise<void> {
    if (busy) {
      return;
    }
    let payload: Record<string, unknown>;
    try {
      payload = buildPayload();
    } catch (error) {
      setStatus(errorMessage(error), true);
      resetDiff();
      return;
    }
    setBusy(true, "preview");
    setMessage(ui.message, "");
    setStatus("Проверяем изменения…", false);
    const sent = JSON.stringify(payload);
    try {
      const response = await requestJson(PREVIEW_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: sent,
      });
      const body = asObject(response);
      const current = serializedForm();
      if (current === null || current !== sent) {
        resetDiff();
        setStatus("Настройки изменены. Нажмите «Проверить» заново.", false);
        return;
      }
      previewPayload = sent;
      const changed = Boolean(body.changed);
      const diff = typeof body.diff === "string" ? body.diff : "";
      if (changed && diff) {
        previewValid = true;
        showDiff(diff);
        setStatus("Есть изменения. Проверьте diff и нажмите «Применить».", false);
      } else {
        resetDiff();
        setStatus("Изменений нет.", false);
      }
    } catch (error) {
      resetDiff();
      setStatus("Проверка не удалась.", true);
      setMessage(ui.message, errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  function fillForm(settings: Record<string, unknown>): void {
    const run = asObject(settings.run);
    const session = asObject(settings.session);
    const search = asObject(settings.search);
    const filter = asObject(settings.filter);
    const download = asObject(settings.download);
    const delivery = asObject(settings.delivery);
    ui.batch.value = String(Number(run.batch) || 1);
    ui.interval.value = String(run.interval ?? "");
    ui.maxDuration.value = String(run.max_duration ?? "");
    ui.sessionQueries.value = String(Number(session.queries) || 1);
    ui.sessionDuration.value = String(session.duration ?? "");
    ui.maxQueries.value = String(Number(search.max_queries) || 1);
    ui.scrolls.value = String(Number(search.scrolls) || 1);
    ui.filterMax.value = String(Number(filter.max) || 1);
    ui.workers.value = String(Number(download.workers) || 1);
    ui.deliveryMax.value = String(Number(delivery.max_count) || 1);
  }

  function buildPayload(): Record<string, unknown> {
    return {
      run: {
        batch: readInt(ui.batch, "run.batch", 1, 1000),
        interval: readText(ui.interval, "run.interval"),
        max_duration: readText(ui.maxDuration, "run.max_duration"),
      },
      session: {
        queries: readInt(ui.sessionQueries, "session.queries", 1, 500),
        duration: readText(ui.sessionDuration, "session.duration"),
      },
      search: {
        max_queries: readInt(ui.maxQueries, "search.max_queries", 1, 500),
        scrolls: readInt(ui.scrolls, "search.scrolls", 1, 50),
      },
      filter: { max: readInt(ui.filterMax, "filter.max", 1, 10000) },
      download: { workers: readInt(ui.workers, "download.workers", 1, 8) },
      delivery: { max_count: readInt(ui.deliveryMax, "delivery.max_count", 1, 300) },
    };
  }

  function serializedForm(): string | null {
    try {
      return JSON.stringify(buildPayload());
    } catch {
      return null;
    }
  }

  function resetDiff(): void {
    previewValid = false;
    previewPayload = null;
    hideDiff();
    ui.apply.disabled = true;
  }

  function setBusy(value: boolean, action: "preview" | "apply" | null = null): void {
    busy = value;
    ui.preview.disabled = value;
    ui.refresh.disabled = value;
    ui.apply.disabled = value || !previewValid;
    ui.preview.classList.toggle("is-busy", value && action === "preview");
    ui.apply.classList.toggle("is-busy", value && action === "apply");
    ui.form.setAttribute("aria-busy", String(value));
  }

  function showDiff(diff: string): void {
    ui.diffText.textContent = diff;
    toggle(ui.diff, true);
  }

  function hideDiff(): void {
    ui.diffText.textContent = "";
    toggle(ui.diff, false);
  }

  function setStatus(text: string, isError: boolean): void {
    ui.status.textContent = text;
    ui.status.classList.toggle("is-error", isError);
  }

  ui.preview.addEventListener("click", () => {
    void preview();
  });
  ui.form.addEventListener("submit", (event) => {
    void apply(event);
  });
  ui.form.addEventListener("input", () => {
    if (busy || !previewValid) {
      return;
    }
    previewValid = false;
    previewPayload = null;
    ui.apply.disabled = true;
    setStatus("Настройки изменены. Нажмите «Проверить» заново.", false);
  });
  ui.refresh.addEventListener("click", () => {
    void load(true);
  });
  ui.themeForm.addEventListener("submit", (event) => {
    void addTheme(event);
  });
  ui.languageForm.addEventListener("submit", (event) => {
    void addLanguage(event);
  });

  return { load };
}

function readInt(input: HTMLInputElement, label: string, min: number, max: number): number {
  const value = Number(input.value);
  if (!Number.isInteger(value)) {
    throw new Error(`Поле «${label}» должно быть целым числом.`);
  }
  if (value < min || value > max) {
    throw new Error(`Поле «${label}» должно быть от ${min} до ${max}.`);
  }
  return value;
}

function readText(input: HTMLInputElement, label: string): string {
  const value = input.value.trim();
  if (!value) {
    throw new Error(`Поле «${label}» не может быть пустым.`);
  }
  return value;
}

function formatValue(value: unknown): string {
  if (value === null || value === undefined) {
    return "—";
  }
  if (typeof value === "boolean") {
    return value ? "да" : "нет";
  }
  return String(value);
}

function asObject(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null ? (value as Record<string, unknown>) : {};
}

function asSettings(value: unknown): Record<string, unknown> {
  const body = asObject(value);
  const sections = ["run", "session", "search", "filter", "download", "delivery"];
  if (sections.some((key) => Object.keys(asObject(body[key])).length === 0)) {
    throw new ApiError(MESSAGES.badResponse, 0);
  }
  return body;
}

function asThemes(value: unknown): ThemeEntry[] {
  const items = Array.isArray(asObject(value).themes) ? (asObject(value).themes as unknown[]) : [];
  return items.flatMap((item) => {
    const source = asObject(item);
    if (typeof source.code !== "string" || typeof source.title !== "string") {
      return [];
    }
    return [{ code: source.code, title: source.title }];
  });
}

function asLanguages(value: unknown): LanguageEntry[] {
  const items = Array.isArray(asObject(value).languages)
    ? (asObject(value).languages as unknown[])
    : [];
  return items.flatMap((item) => {
    const source = asObject(item);
    if (
      typeof source.code !== "string" ||
      typeof source.title !== "string" ||
      typeof source.stock_target !== "number"
    ) {
      return [];
    }
    return [{ code: source.code, title: source.title, stock_target: source.stock_target }];
  });
}

function asCatalog(value: unknown): CatalogLanguage[] {
  const items = Array.isArray(asObject(value).languages)
    ? (asObject(value).languages as unknown[])
    : [];
  return items.flatMap((item) => {
    const source = asObject(item);
    if (typeof source.code !== "string" || typeof source.title !== "string") {
      return [];
    }
    return [{ code: source.code, title: source.title }];
  });
}

function catalogError(error: unknown): string {
  if (error instanceof ApiError && error.detail) {
    return error.detail;
  }
  return errorMessage(error);
}
