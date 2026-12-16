/** Profile detail: header, preview, tabs of overview, prompts and pipeline. */

import { el, setMessage, setText, toggle } from "./dom";
import { errorMessage } from "./lib/errors";
import { formatCount, modeLabel, profileTypeLabel } from "./lib/format";
import { ApiError, MESSAGES, requestJson } from "./lib/http";
import { icon } from "./profiles-icons";
import type { ProfileDetail, ProfileSummary, StepMode } from "./profiles-model";
import {
  profileHeading,
  profileModeUrl,
  profilePromptsUrl,
  profileResetUrl,
  profileUrl,
} from "./profiles-model";
import { normalizeDetail, normalizePrompts } from "./profiles-normalize";
import { type OverviewElements, renderOverview } from "./profiles-overview";
import { type PipelineElements, renderPipeline, renderPipelineMessage } from "./profiles-pipeline";
import { createPreview, type PreviewElements } from "./profiles-preview";
import { type PromptsElements, renderPrompts, renderPromptsMessage } from "./profiles-prompts";

export type DetailTab = "overview" | "prompts" | "pipeline";

export interface DetailElements {
  view: HTMLElement;
  back: HTMLButtonElement;
  title: HTMLElement;
  name: HTMLElement;
  type: HTMLElement;
  stock: HTMLElement;
  meta: HTMLElement;
  message: HTMLElement;
  refill: HTMLButtonElement;
  trip: HTMLElement;
  tripReason: HTMLElement;
  tripReset: HTMLButtonElement;
  tabs: HTMLElement;
  tabOverview: HTMLButtonElement;
  tabPrompts: HTMLButtonElement;
  tabPipeline: HTMLButtonElement;
  panelOverview: HTMLElement;
  panelPrompts: HTMLElement;
  panelPipeline: HTMLElement;
  overview: OverviewElements;
  prompts: PromptsElements;
  pipeline: PipelineElements;
  preview: PreviewElements;
}

export interface DetailOptions {
  onModeChange?: (id: string, mode: StepMode, tripReason: string) => void;
  onBack?: () => void;
}

export interface DetailView {
  open: (id: string, summary: ProfileSummary | null) => Promise<void>;
  close: () => void;
  isOpen: () => boolean;
  profile: () => ProfileDetail | null;
  syncMode: (id: string, mode: StepMode, tripReason: string) => void;
}

/** Build the profile detail view once. */
export function createDetail(ui: DetailElements, options: DetailOptions = {}): DetailView {
  const preview = createPreview(ui.preview);
  const pending = new Set<string>();
  let profile: ProfileDetail | null = null;
  let tab: DetailTab = "overview";
  let token = 0;
  let open = false;

  async function showProfile(id: string, summary: ProfileSummary | null): Promise<void> {
    open = true;
    const current = ++token;
    profile = null;
    tab = "overview";
    resetView(id, summary);
    ui.back.focus();
    const [detailResult, promptsResult] = await Promise.allSettled([
      requestJson(profileUrl(id)),
      requestJson(profilePromptsUrl(id)),
    ]);
    if (current !== token) {
      return;
    }
    if (detailResult.status === "rejected") {
      showErrorState(id, errorMessage(detailResult.reason));
      return;
    }
    const detail = normalizeDetail(detailResult.value);
    if (detail.id === "") {
      showErrorState(id, MESSAGES.badResponse);
      return;
    }
    profile = detail;
    renderView(detail);
    if (promptsResult.status === "fulfilled") {
      renderPrompts(ui.prompts, normalizePrompts(promptsResult.value));
    } else {
      renderPromptsMessage(ui.prompts, promptError(promptsResult.reason));
    }
  }

  function resetView(id: string, summary: ProfileSummary | null): void {
    preview.closeLightbox();
    preview.reset();
    setText(ui.title, summary ? profileHeading(summary) : id);
    setText(ui.name, summary?.title ?? "");
    toggle(ui.name, (summary?.title ?? "") !== "");
    setText(ui.type, summary ? profileTypeLabel(summary.profileType) : "");
    toggle(ui.type, summary !== null);
    setText(ui.stock, summary ? stockText(summary) : "");
    toggle(ui.stock, summary !== null);
    setText(ui.meta, id);
    setMessage(ui.message, "");
    toggle(ui.trip, false);
    setText(ui.tripReason, "");
    ui.tripReset.disabled = false;
    ui.refill.disabled = true;
    ui.refill.replaceChildren();
    ui.refill.removeAttribute("aria-label");
    ui.tabs.hidden = true;
    ui.panelOverview.hidden = true;
    ui.panelPrompts.hidden = true;
    ui.panelPipeline.hidden = true;
    setText(ui.overview.description, "");
    ui.overview.description.classList.remove("is-empty");
    ui.overview.pipeline.replaceChildren();
    ui.overview.params.replaceChildren();
    ui.overview.format.replaceChildren();
    ui.overview.format.hidden = true;
    const formatSection = ui.overview.format.closest<HTMLElement>(".overview-section");
    if (formatSection) {
      formatSection.hidden = true;
    }
    ui.overview.kit.replaceChildren();
    ui.overview.kit.hidden = true;
    renderPromptsMessage(ui.prompts, "");
    ui.prompts.container.replaceChildren();
    renderPipelineMessage(ui.pipeline, "");
    ui.pipeline.container.replaceChildren();
  }

  function showErrorState(id: string, message: string): void {
    profile = null;
    preview.closeLightbox();
    preview.reset();
    setText(ui.title, id);
    toggle(ui.name, false);
    toggle(ui.type, false);
    toggle(ui.stock, false);
    setText(ui.meta, id);
    setMessage(ui.message, message);
    ui.tabs.hidden = true;
    ui.panelOverview.hidden = true;
    ui.panelPrompts.hidden = true;
    ui.panelPipeline.hidden = true;
    ui.refill.disabled = true;
    ui.refill.replaceChildren();
  }

  function renderView(detail: ProfileDetail): void {
    setText(ui.title, profileHeading(detail));
    setText(ui.name, detail.title);
    toggle(ui.name, detail.title !== "");
    setText(ui.type, profileTypeLabel(detail.profileType));
    toggle(ui.type, true);
    setText(ui.stock, stockText(detail));
    toggle(ui.stock, true);
    const ids =
      detail.legacyId !== "" && detail.legacyId !== detail.id
        ? `${detail.id} · ${detail.legacyId}`
        : detail.id;
    setText(ui.meta, ids);
    setMessage(ui.message, "");
    ui.tabs.hidden = false;
    renderOverview(ui.overview, detail);
    renderPipeline(ui.pipeline, detail);
    preview.show(detail.previewUrl, detail.id);
    renderRefill(detail);
    renderTrip(detail);
    selectTab(tab);
  }

  function renderRefill(detail: ProfileDetail): void {
    ui.refill.replaceChildren(
      icon(detail.mode === "auto" ? "pause" : "play"),
      el("span", "", modeLabel(detail.mode)),
    );
    ui.refill.setAttribute("aria-label", modeAction(detail));
    ui.refill.setAttribute("aria-pressed", String(detail.mode === "auto"));
    ui.refill.disabled = pending.has(detail.id);
    ui.tripReset.disabled = pending.has(detail.id);
  }

  function renderTrip(detail: ProfileDetail): void {
    setText(ui.tripReason, detail.tripReason);
    toggle(ui.trip, detail.tripReason !== "");
    ui.tripReset.disabled = pending.has(detail.id);
  }

  function selectTab(next: DetailTab): void {
    tab = next;
    const entries: Array<[DetailTab, HTMLButtonElement, HTMLElement]> = [
      ["overview", ui.tabOverview, ui.panelOverview],
      ["prompts", ui.tabPrompts, ui.panelPrompts],
      ["pipeline", ui.tabPipeline, ui.panelPipeline],
    ];
    for (const [name, button, panel] of entries) {
      const active = name === next;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-selected", String(active));
      button.tabIndex = active ? 0 : -1;
      toggle(panel, active);
    }
  }

  async function toggleMode(): Promise<void> {
    const current = profile;
    if (current === null || pending.has(current.id)) {
      return;
    }
    pending.add(current.id);
    renderRefill(current);
    setMessage(ui.message, "");
    try {
      const mode = await putProfileMode(current.id, current.mode === "auto" ? "manual" : "auto");
      current.mode = mode;
      options.onModeChange?.(current.id, mode, current.tripReason);
      renderRefill(current);
      renderOverview(ui.overview, current);
    } catch (error) {
      setMessage(ui.message, errorMessage(error));
    } finally {
      pending.delete(current.id);
      if (profile !== null) {
        renderRefill(profile);
      }
    }
  }

  async function resetTrip(): Promise<void> {
    const current = profile;
    if (current === null || pending.has(current.id)) {
      return;
    }
    pending.add(current.id);
    renderRefill(current);
    renderTrip(current);
    setMessage(ui.message, "");
    try {
      const reset = await resetProfile(current.id);
      current.mode = reset.mode;
      current.tripReason = reset.tripReason;
      options.onModeChange?.(current.id, current.mode, current.tripReason);
      renderRefill(current);
      renderTrip(current);
      renderOverview(ui.overview, current);
    } catch (error) {
      setMessage(ui.message, errorMessage(error));
    } finally {
      pending.delete(current.id);
      if (profile !== null) {
        renderRefill(profile);
        renderTrip(profile);
      }
    }
  }

  function close(): void {
    token += 1;
    open = false;
    profile = null;
    preview.closeLightbox();
    preview.reset();
    ui.tabs.hidden = true;
    ui.panelOverview.hidden = true;
    ui.panelPrompts.hidden = true;
    ui.panelPipeline.hidden = true;
    ui.prompts.container.replaceChildren();
    ui.pipeline.container.replaceChildren();
    ui.overview.pipeline.replaceChildren();
    ui.overview.params.replaceChildren();
    ui.overview.format.replaceChildren();
    ui.overview.kit.replaceChildren();
    ui.overview.kit.hidden = true;
    ui.trip.hidden = true;
    setMessage(ui.message, "");
  }

  function syncMode(id: string, mode: StepMode, tripReason: string): void {
    if (profile === null || !sameProfile(profile, id)) {
      return;
    }
    profile.mode = mode;
    profile.tripReason = tripReason;
    renderRefill(profile);
    renderTrip(profile);
    renderOverview(ui.overview, profile);
  }

  ui.back.addEventListener("click", () => {
    options.onBack?.();
  });
  ui.tabOverview.addEventListener("click", () => selectTab("overview"));
  ui.tabPrompts.addEventListener("click", () => selectTab("prompts"));
  ui.tabPipeline.addEventListener("click", () => selectTab("pipeline"));
  ui.refill.addEventListener("click", () => {
    void toggleMode();
  });
  ui.tripReset.addEventListener("click", () => {
    void resetTrip();
  });

  return {
    open: showProfile,
    close,
    isOpen: () => open,
    profile: () => profile,
    syncMode,
  };
}

function sameProfile(profile: ProfileDetail, id: string): boolean {
  return profile.id === id || profile.canonicalId === id || profile.legacyId === id;
}

function stockText(profile: ProfileSummary): string {
  return `Остаток стока: ${formatCount(profile.stock)} / ${formatCount(profile.target)}`;
}

function modeAction(profile: ProfileSummary): string {
  const action = profile.mode === "auto" ? "Поставить на паузу" : "Включить авто";
  return `${action} ${profile.id}`;
}

function promptError(error: unknown): string {
  if (error instanceof ApiError && error.status === 404) {
    return "Промты не найдены.";
  }
  return errorMessage(error);
}

async function putProfileMode(id: string, mode: StepMode): Promise<StepMode> {
  const data = asObject(
    await requestJson(profileModeUrl(id), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode }),
    }),
  );
  const steps = Array.isArray(data.steps) ? data.steps.filter(isObject) : [];
  return steps.length > 0 && steps.every((step) => step.mode === "auto") ? "auto" : "manual";
}

async function resetProfile(id: string): Promise<{ mode: StepMode; tripReason: string }> {
  const data = asObject(await requestJson(profileResetUrl(id), { method: "POST" }));
  const steps = Array.isArray(data.steps) ? data.steps.filter(isObject) : [];
  const mode = steps.length > 0 && steps.every((step) => step.mode === "auto") ? "auto" : "manual";
  const tripped = steps.find((step) => typeof step.trip_reason === "string" && step.trip_reason);
  return {
    mode,
    tripReason: tripped && typeof tripped.trip_reason === "string" ? tripped.trip_reason : "",
  };
}

function asObject(value: unknown): Record<string, unknown> {
  return isObject(value) ? value : {};
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
