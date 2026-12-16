/** Profile overview: description, pipeline summary, parameters and kit link. */

import { el, setText, toggle } from "./dom";
import { createCopyControl } from "./lib/copy-control";
import {
  contentTypeLabel,
  formatCount,
  formatSetting,
  languageName,
  methodLabel,
  modeWithRaw,
  profileTypeLabel,
} from "./lib/format";
import type { ProfileDetail, ProfileSettings } from "./profiles-model";

export interface OverviewElements {
  description: HTMLElement;
  pipeline: HTMLElement;
  params: HTMLElement;
  format: HTMLElement;
  kit: HTMLElement;
}

const KEY_LABELS: Record<string, string> = {
  batch: "Партия (batch)",
  interval: "Интервал (interval)",
  max_duration: "Максимальная длительность (max_duration)",
  pause_between_languages: "Пауза между языками (pause_between_languages)",
  width: "Ширина (width)",
  height: "Высота (height)",
  frames: "Кадров (frames)",
  frames_jitter: "Разброс кадров (frames_jitter)",
  fps: "FPS (fps)",
  renderer: "Рендерер (renderer)",
  image: "Образ (image)",
  audio_tracks: "Аудиодорожки (audio_tracks)",
  gpu: "GPU (gpu)",
  max_cost: "Максимальная цена (max_cost)",
  disk_space: "Диск (disk_space)",
  gpu_ram: "Память GPU (gpu_ram)",
  inet_down: "Входящий трафик (inet_down)",
  inet_up_cost: "Цена отдачи (inet_up_cost)",
  inet_down_cost: "Цена загрузки (inet_down_cost)",
  font: "Шрифт (font)",
  footer_font: "Шрифт подписи (footer_font)",
  negative_prompt: "Негативный промпт (negative_prompt)",
  cfg: "CFG (cfg)",
  title_mode: "Режим заголовка (title_mode)",
  title: "Заголовок (title)",
  hashtags: "Хэштеги (hashtags)",
  font_size: "Размер шрифта (font_size)",
  block1_y: "Блок 1, Y (block1_y)",
  block2_y: "Блок 2, Y (block2_y)",
  gap: "Отступ (gap)",
  hug_text: "Обтекание текста (hug_text)",
  keep_lines: "Сохранять строки (keep_lines)",
  max_text_width: "Макс. ширина текста (max_text_width)",
  card_width: "Ширина карточки (card_width)",
  text_pad_x: "Отступ текста (text_pad_x)",
  cta_scale: "Масштаб CTA (cta_scale)",
  cta_divider: "Разделитель CTA (cta_divider)",
  merge_blocks: "Объединить блоки (merge_blocks)",
  text_color: "Цвет текста (text_color)",
  text_bg_color: "Фон текста (text_bg_color)",
  text_bg_alpha: "Прозрачность фона (text_bg_alpha)",
  block2_bg: "Фон блока 2 (block2_bg)",
  block2_text: "Текст блока 2 (block2_text)",
  block2_alpha: "Прозрачность блока 2 (block2_alpha)",
  footer_text: "Текст подписи (footer_text)",
  footer_note: "Примечание подписи (footer_note)",
  footer_size: "Размер подписи (footer_size)",
  footer_color: "Цвет подписи (footer_color)",
  footer_alpha: "Прозрачность подписи (footer_alpha)",
  footer_gap: "Отступ подписи (footer_gap)",
  footer_accent: "Акцент подписи (footer_accent)",
};

/** Render the read-only overview tab of one profile detail. */
export function renderOverview(elements: OverviewElements, profile: ProfileDetail): void {
  const hasSummary = profile.summary !== "";
  setText(elements.description, hasSummary ? profile.summary : "Описание не задано.");
  elements.description.classList.toggle("is-empty", !hasSummary);
  renderPipeline(elements.pipeline, profile);
  renderParams(elements.params, profile);
  renderPostsFormat(elements.format, profile);
  renderKitLink(elements, profile);
}

function renderPipeline(container: HTMLElement, profile: ProfileDetail): void {
  if (profile.stages.length > 0) {
    const list = el("ol", "pipeline-summary-list");
    for (const stage of profile.stages) {
      const item = el("li", "pipeline-summary-item");
      item.append(el("span", "pipeline-summary-name", stage.name || stage.id));
      const details = [stage.flow, stage.producer, stage.engine].filter((part) => part !== "");
      if (details.length > 0) {
        item.append(el("span", "muted", details.join(" · ")));
      }
      list.append(item);
    }
    container.replaceChildren(list);
    return;
  }
  if (profile.pipeline.length > 0) {
    container.replaceChildren(el("p", "", profile.pipeline.join(" → ")));
    return;
  }
  container.replaceChildren(el("p", "muted", "Пайплайн не описан."));
}

function renderParams(container: HTMLElement, profile: ProfileDetail): void {
  const nodes: HTMLElement[] = [];
  const general = el("dl", "settings-list profile-params");
  const rows: Array<[string, unknown]> = [
    ["Тип (profile_type)", profileTypeLabel(profile.profileType)],
    ["Способ (method)", methodLabel(profile.method)],
    ["Язык (language)", profile.languageLabel || languageName(profile.language)],
    ["Тематика (theme)", profile.theme || "—"],
    ["Аудио (audio)", profile.audio ? "да" : "нет"],
    ["Режим (mode)", modeWithRaw(profile.mode)],
    ["Остаток", `${formatCount(profile.stock)} / ${formatCount(profile.target)}`],
    ["Порог добора (refill_at)", formatCount(profile.refillAt)],
  ];
  const size = dimensions(profile);
  if (size !== "—") {
    rows.push(["Размер", size]);
  }
  if (profile.outputs.length > 0) {
    rows.push(["Контент (outputs)", profile.outputs.map(contentTypeLabel).join(", ")]);
  }
  appendSettingRows(general, rows);
  nodes.push(general);

  const settings = profile.settings;
  appendSettingsGroup(nodes, "Видео", settings.video);
  appendSettingsGroup(nodes, "Аренда", settings.rent);
  appendSettingsGroup(nodes, "Текст", settings.text);
  appendSettingsGroup(nodes, "Выдача", settings.delivery);

  if (isEmptySettings(settings)) {
    nodes.push(el("p", "muted", "Нет данных о параметрах."));
  }
  container.replaceChildren(...nodes);
}

function appendSettingsGroup(
  target: HTMLElement[],
  title: string,
  group: Record<string, unknown>,
): void {
  const entries = Object.entries(group);
  if (entries.length === 0) {
    return;
  }
  const section = el("section", "overview-group");
  section.append(el("h4", "", title));
  const list = el("dl", "settings-list");
  appendSettingRows(
    list,
    entries.map(([key, value]) => [keyLabel(key), value]),
  );
  section.append(list);
  target.push(section);
}

function renderPostsFormat(container: HTMLElement, profile: ProfileDetail): void {
  const section = container.closest<HTMLElement>(".overview-section");
  if (profile.profileType !== "posts") {
    if (section) {
      toggle(section, false);
    }
    toggle(container, false);
    container.replaceChildren();
    return;
  }
  if (section) {
    toggle(section, true);
  }
  toggle(container, true);
  const list = el("dl", "settings-list");
  appendSettingRows(list, [
    ["Формат", "обложка + подпись"],
    ["Плановые варианты", ["только картинка", "текст отдельно"]],
  ]);
  container.replaceChildren(list);
}

function renderKitLink(elements: OverviewElements, profile: ProfileDetail): void {
  if (profile.deepLink === "") {
    toggle(elements.kit, false);
    elements.kit.replaceChildren();
    return;
  }
  toggle(elements.kit, true);
  elements.kit.replaceChildren();
  const heading = el("h3", "", "Ссылка на карточку для YouTube Kit");
  const url = el("code", "profile-kit-url", profile.deepLink);
  url.id = "profile-kit-url";
  const control = createCopyControl(profile.deepLink);
  control.button.id = "profile-kit-copy";
  control.status.id = "profile-kit-status";
  const row = el("div", "profile-kit-row");
  row.append(url, control.button);
  elements.kit.append(heading, row, control.status);
}

function appendSettingRows(target: HTMLElement, rows: Array<[string, unknown]>): void {
  for (const [label, value] of rows) {
    const row = el("div", "settings-row");
    row.append(el("dt", "", label), el("dd", "", formatSetting(value)));
    target.append(row);
  }
}

function keyLabel(key: string): string {
  return KEY_LABELS[key] ?? key;
}

function dimensions(profile: ProfileDetail): string {
  return profile.width !== null && profile.height !== null
    ? `${profile.width}×${profile.height}`
    : "—";
}

function isEmptySettings(settings: ProfileSettings): boolean {
  return (
    Object.keys(settings.video).length === 0 &&
    Object.keys(settings.rent).length === 0 &&
    Object.keys(settings.text).length === 0 &&
    Object.keys(settings.delivery).length === 0
  );
}
