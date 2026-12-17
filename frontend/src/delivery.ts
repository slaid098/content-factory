/** Delivery view: stock strip, archive build form, job polling and live archives. */

import {
  type ArchiveItem,
  type DeliveryJob,
  fetchDeliveryJob,
  type ProfileSummary,
  type SettingsPayload,
  type StockPayload,
  startDeliveryJob,
} from "./api";
import { el } from "./dom";
import {
  expiryTarget,
  formatDateTime,
  formatLeft,
  formatRemaining,
  formatShortDateTime,
} from "./lib/datetime";
import { errorMessage } from "./lib/errors";
import {
  archiveTypeLabel,
  formatBytes,
  languageName,
  pluralFiles,
  pluralHours,
} from "./lib/format";
import { ApiError, MESSAGES } from "./lib/http";
import type { ToastView } from "./toast";

export interface DeliveryElements {
  strip: HTMLElement;
  sourceButtons: HTMLButtonElement[];
  languageSelect: HTMLSelectElement;
  profileSelect: HTMLSelectElement;
  countInput: HTMLInputElement;
  buildButton: HTMLButtonElement;
  archiveSummary: HTMLElement;
  archiveNote: HTMLElement;
  archiveRows: HTMLElement;
}

export interface DeliveryData {
  stock: StockPayload;
  profiles: ProfileSummary[];
  archives: ArchiveItem[];
  settings: SettingsPayload;
}

export interface DeliveryOptions {
  toast: ToastView;
  onFinished: (job: DeliveryJob) => void;
}

export interface DeliveryView {
  render: (data: DeliveryData) => void;
}

type DeliverySource = "general" | "profile";

const POLL_MS = 3000;
const POLL_LIMIT_MS = 30 * 60 * 1000;
const TERMINAL = new Set(["ready", "ready_local", "empty", "failed"]);

/** Build the delivery view and its job/countdown controllers once. */
export function createDeliveryView(
  elements: DeliveryElements,
  options: DeliveryOptions,
): DeliveryView {
  let data: DeliveryData | null = null;
  let source: DeliverySource = "general";
  let selectedLanguage = "";
  let selectedProfile = "";
  let building = false;
  let activeJob: DeliveryJob | null = null;
  let jobStartedAt = 0;
  let pollTimer = 0;

  const countdownInterval = window.setInterval(tickCountdowns, 1000);
  const intervals = Reflect.get(window, "__contentFactoryIntervals");
  if (Array.isArray(intervals)) {
    intervals.push(countdownInterval);
  }

  for (const button of elements.sourceButtons) {
    button.addEventListener("click", () => {
      const next = button.dataset.source === "profile" ? "profile" : "general";
      setSource(next);
    });
  }
  elements.languageSelect.addEventListener("change", () => {
    const rows = data?.stock.languages ?? [];
    selectedLanguage = rows[elements.languageSelect.selectedIndex]?.language ?? "";
    renderStrip();
  });
  elements.profileSelect.addEventListener("change", () => {
    const profiles = deliverableProfiles();
    const index = elements.profileSelect.selectedIndex;
    selectedProfile = index > 0 ? (profiles[index - 1]?.id ?? "") : "";
  });
  elements.buildButton.addEventListener("click", () => {
    void buildArchive();
  });

  function render(next: DeliveryData): void {
    data = next;
    const languages = next.stock.languages;
    if (!languages.some((row) => row.language === selectedLanguage)) {
      selectedLanguage = languages[0]?.language ?? "";
    }
    const profiles = deliverableProfiles();
    if (!profiles.some((item) => item.id === selectedProfile)) {
      selectedProfile = "";
    }
    fillLanguageSelect(languages);
    fillProfileSelect(profiles);
    setSource(source);
    renderStrip();
    updateCountHint();
    renderArchives();
  }

  function deliverableProfiles(): ProfileSummary[] {
    return data?.profiles.filter((profile) => profile.deliverable) ?? [];
  }

  function fillLanguageSelect(rows: StockPayload["languages"]): void {
    elements.languageSelect.replaceChildren();
    if (rows.length === 0) {
      const placeholder = el("option", "", "Нет доступных языков");
      placeholder.disabled = true;
      placeholder.selected = true;
      elements.languageSelect.append(placeholder);
      elements.languageSelect.disabled = true;
      return;
    }
    elements.languageSelect.disabled = false;
    for (const row of rows) {
      elements.languageSelect.append(el("option", "", row.label || languageName(row.language)));
    }
    const index = rows.findIndex((row) => row.language === selectedLanguage);
    elements.languageSelect.selectedIndex = Math.max(index, 0);
  }

  function fillProfileSelect(profiles: ProfileSummary[]): void {
    elements.profileSelect.replaceChildren(el("option", "", "Выберите профиль"));
    for (const profile of profiles) {
      const number = profile.number === null ? "" : `Профиль ${profile.number} · `;
      elements.profileSelect.append(el("option", "", `${number}${profile.title}`));
    }
    const index = profiles.findIndex((item) => item.id === selectedProfile);
    elements.profileSelect.selectedIndex = index >= 0 ? index + 1 : 0;
    elements.profileSelect.disabled = source !== "profile";
  }

  function setSource(next: DeliverySource): void {
    source = next;
    for (const button of elements.sourceButtons) {
      button.classList.toggle("active", button.dataset.source === source);
    }
    elements.profileSelect.disabled = source !== "profile";
  }

  function generalRow(): StockPayload["general"][number] | null {
    return data?.stock.general.find((row) => row.language === selectedLanguage) ?? null;
  }

  function selectedProfileRow(): ProfileSummary | null {
    return deliverableProfiles().find((profile) => profile.id === selectedProfile) ?? null;
  }

  function renderStrip(): void {
    if (!data) {
      return;
    }
    const general = generalRow();
    const language = general?.label || labelOfLanguage(selectedLanguage) || "—";
    const stock = general?.stock ?? 0;
    const target = general?.target ?? 0;
    const generalRowNode = el("div", "strip-row");
    const value = el("span");
    value.append(el("b", "", String(stock)), document.createTextNode(` / ${target}`));
    generalRowNode.append(el("span", "lbl", `Общетематичные · ${language}`), value);

    const profilesRow = el("div", "strip-row");
    const profileValue = el("span");
    const profiles = deliverableProfiles();
    profiles.forEach((profile, index) => {
      const separator = index > 0 ? " · " : "";
      const number = profile.number === null ? "" : `Профиль ${profile.number} · `;
      // One text node per segment keeps font shaping identical to the mockup.
      profileValue.append(
        document.createTextNode(`${separator}${number}${profile.title} `),
        el("b", "", `${profile.stock}/${profile.target}`),
      );
    });
    profilesRow.append(el("span", "lbl", "Профильные"), profileValue);
    elements.strip.replaceChildren(generalRowNode, profilesRow);
  }

  function labelOfLanguage(code: string): string {
    return data?.stock.languages.find((row) => row.language === code)?.label ?? "";
  }

  function maxCount(): number {
    const value = data?.settings.maxCount;
    return value !== null && value !== undefined && value >= 1 ? Math.floor(value) : 100;
  }

  function updateCountHint(): void {
    const limit = maxCount();
    elements.countInput.max = String(limit);
    const hint = elements.countInput.parentElement?.querySelector(".sub");
    if (hint) {
      hint.textContent = `не больше ${limit} за раз`;
    }
    const current = Number.parseInt(elements.countInput.value, 10);
    if (!Number.isFinite(current) || current < 1) {
      elements.countInput.value = "1";
    } else if (current > limit) {
      elements.countInput.value = String(limit);
    }
  }

  function currentStock(): number {
    if (source === "profile") {
      return selectedProfileRow()?.stock ?? 0;
    }
    return generalRow()?.stock ?? 0;
  }

  function clampCount(raw: string, stock: number): number {
    const parsed = Number.parseInt(raw, 10);
    const requested = Number.isFinite(parsed) ? Math.max(1, parsed) : 1;
    return Math.min(maxCount(), stock > 0 ? stock : 1, requested);
  }

  async function buildArchive(): Promise<void> {
    if (!data) {
      return;
    }
    if (building) {
      options.toast.show(MESSAGES.busy);
      return;
    }
    let address: { language: string } | { profile: string };
    if (source === "profile") {
      const profile = selectedProfileRow();
      if (profile === null) {
        options.toast.show("Выберите профиль.");
        return;
      }
      address = { profile: profile.id };
    } else {
      if (selectedLanguage === "") {
        options.toast.show(MESSAGES.empty);
        return;
      }
      address = { language: selectedLanguage };
    }
    const stock = currentStock();
    if (stock <= 0) {
      options.toast.show(
        source === "profile" ? "В стоке выбранного профиля нет файлов." : MESSAGES.empty,
      );
      return;
    }
    const count = clampCount(elements.countInput.value, stock);
    elements.countInput.value = String(count);
    building = true;
    try {
      const job = await startDeliveryJob({
        address,
        count,
        requestId: createRequestId(),
      });
      activeJob = job;
      jobStartedAt = Date.now();
      handleJob(job);
    } catch (error) {
      building = false;
      options.toast.show(errorMessage(error));
    }
  }

  function handleJob(job: DeliveryJob): void {
    activeJob = job;
    if (TERMINAL.has(job.status)) {
      finishJob(job);
      return;
    }
    options.toast.show("Сборка идёт. Статус обновляется автоматически.");
    schedulePoll();
  }

  function schedulePoll(): void {
    stopPolling();
    pollTimer = window.setTimeout(() => {
      void poll();
    }, POLL_MS);
  }

  function stopPolling(): void {
    if (pollTimer !== 0) {
      window.clearTimeout(pollTimer);
      pollTimer = 0;
    }
  }

  async function poll(): Promise<void> {
    const job = activeJob;
    if (!building || job === null) {
      return;
    }
    if (Date.now() - jobStartedAt > POLL_LIMIT_MS) {
      stopPolling();
      building = false;
      options.toast.show("Сборка идёт дольше 30 минут. Опрос остановлен.");
      return;
    }
    try {
      const next = await fetchDeliveryJob(job.language, job.requestId);
      if (TERMINAL.has(next.status)) {
        finishJob(next);
      } else {
        activeJob = next;
        schedulePoll();
      }
    } catch (error) {
      stopPolling();
      building = false;
      if (error instanceof ApiError && error.status === 404) {
        options.toast.show(MESSAGES.jobGone);
      } else {
        options.toast.show(errorMessage(error));
      }
    }
  }

  function finishJob(job: DeliveryJob): void {
    stopPolling();
    building = false;
    activeJob = null;
    if (job.status === "ready" || job.status === "ready_local") {
      options.toast.show("Архив готов — скачайте его по ссылке.");
    } else if (job.status === "empty") {
      options.toast.show(MESSAGES.empty);
    } else if (job.status === "failed") {
      options.toast.show(`Сборка не удалась${job.error ? `: ${job.error}` : ""}`);
    }
    options.onFinished(job);
  }

  function renderArchives(): void {
    const archives = data?.archives ?? [];
    const totalBytes = archives.reduce((sum, item) => sum + (Number(item.size) || 0), 0);
    elements.archiveSummary.textContent = `${archives.length} · ${formatBytes(totalBytes)}`;
    const hours = data?.settings.retentionHours ?? 24;
    elements.archiveNote.textContent = `Хранятся ${hours} ${pluralHours(hours)} и удаляются автоматически. Ручного удаления нет.`;
    const rows = archives.map(buildArchiveRow);
    elements.archiveRows.replaceChildren(...rows);
    tickCountdowns();
  }

  function buildArchiveRow(item: ArchiveItem): HTMLTableRowElement {
    const row = el("tr");
    const sourceCell = el("td");
    const source = archiveSource(item);
    sourceCell.append(el("b", "", source.title), el("div", "sub", source.subtitle));

    const typeCell = el("td");
    typeCell.append(el("span", "badge type", archiveTypeLabel(item.type)));

    const sizeCell = el("td", "", formatBytes(item.size));
    const createdCell = el("td", "", formatDateTime(item.createdAt));

    const expiresCell = el("td");
    const target = expiryTarget(item.expiresAt);
    const countdown = el("div", "expires", formatRemaining(target));
    countdown.dataset.target = String(target);
    countdown.classList.toggle("expired", target - Date.now() <= 0);
    expiresCell.append(countdown, el("div", "sub", `до ${formatShortDateTime(item.expiresAt)}`));

    const linkCell = el("td");
    const link = el("a", "dl", "ZIP ↓");
    link.href = archiveUrl(item);
    link.dataset.zip = "1";
    linkCell.append(link);

    row.append(sourceCell, typeCell, sizeCell, createdCell, expiresCell, linkCell);
    return row;
  }

  function archiveSource(item: ArchiveItem): { title: string; subtitle: string } {
    if (item.profile !== null && item.profile !== "") {
      const profile = data?.profiles.find(
        (entry) =>
          entry.id === item.profile ||
          entry.canonicalId === item.profile ||
          entry.legacyId === item.profile,
      );
      if (profile) {
        const title =
          profile.number === null ? profile.title : `Профиль ${profile.number} · ${profile.title}`;
        return { title, subtitle: item.profile };
      }
      return { title: item.profile, subtitle: "" };
    }
    const label = item.languageLabel || languageName(item.language);
    const subtitle =
      item.files === null ? label : `${label} · ${item.files} ${pluralFiles(item.files)}`;
    return { title: "Общетематичные", subtitle };
  }

  function archiveUrl(item: ArchiveItem): string {
    if (item.storage === "remote" && item.url) {
      return item.url;
    }
    return `/api/v1/content/archives/${encodeURIComponent(item.language)}/${encodeURIComponent(item.requestId)}.zip`;
  }

  function tickCountdowns(): void {
    for (const node of elements.archiveRows.querySelectorAll<HTMLElement>(".expires")) {
      const target = Number(node.dataset.target ?? "0");
      const left = target - Date.now();
      node.textContent = formatLeft(left);
      node.classList.toggle("expired", left <= 0);
    }
  }

  return { render };
}

function createRequestId(): string {
  if (typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = ((bytes[6] ?? 0) & 0x0f) | 0x40;
  bytes[8] = ((bytes[8] ?? 0) & 0x3f) | 0x80;
  const hex = Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
  return [
    hex.slice(0, 8),
    hex.slice(8, 12),
    hex.slice(12, 16),
    hex.slice(16, 20),
    hex.slice(20),
  ].join("-");
}
