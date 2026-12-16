/** Profiles tab: catalog plus detail view with prompts, pipeline and preview. */

import { byId, toggle } from "./dom";
import { type CatalogElements, createCatalog } from "./profiles-catalog";
import { createDetail, type DetailElements } from "./profiles-detail";
import type { ProfileDetail, StepMode } from "./profiles-model";

export interface ProfilesViewOptions {
  onOpen?: (id: string) => void;
  onBack?: () => void;
  onModeChange?: (id: string, mode: StepMode, tripReason: string) => void;
}

export interface ProfilesView {
  load: (force?: boolean) => Promise<void>;
  open: (id: string) => Promise<void>;
  close: (options?: { restoreFocus?: boolean }) => void;
  isDetailOpen: () => boolean;
  profile: () => ProfileDetail | null;
  syncMode: (id: string, mode: StepMode, tripReason: string) => void;
}

/** Build the profiles tab once. */
export function createProfilesView(options: ProfilesViewOptions = {}): ProfilesView {
  const listView = byId("profiles-list-view");
  const view = byId("profile-view");
  const catalogElements: CatalogElements = {
    listView,
    list: byId("profiles-list"),
    shortsGroup: byId("profiles-shorts-group"),
    postsGroup: byId("profiles-posts-group"),
    shorts: byId("profiles-shorts"),
    posts: byId("profiles-posts"),
    empty: byId("profiles-empty"),
    message: byId("profiles-message"),
    loading: byId("profiles-loading"),
    refresh: byId<HTMLButtonElement>("profiles-refresh"),
    search: byId<HTMLInputElement>("profiles-search"),
    typeFilter: byId<HTMLSelectElement>("profiles-type-filter"),
    methodFilter: byId<HTMLSelectElement>("profiles-method-filter"),
    languageFilter: byId<HTMLSelectElement>("profiles-language-filter"),
    nicheFilter: byId<HTMLSelectElement>("profiles-niche-filter"),
    count: byId("profiles-count"),
  };
  const detailElements: DetailElements = {
    view,
    back: byId<HTMLButtonElement>("profile-back"),
    title: byId("profile-view-title"),
    name: byId("profile-view-name"),
    type: byId("profile-view-type"),
    stock: byId("profile-view-stock"),
    meta: byId("profile-view-meta"),
    message: byId("profile-view-message"),
    refill: byId<HTMLButtonElement>("profile-view-refill"),
    trip: byId("profile-trip"),
    tripReason: byId("profile-trip-reason"),
    tripReset: byId<HTMLButtonElement>("profile-trip-reset"),
    tabs: byId("profile-tabs"),
    tabOverview: byId<HTMLButtonElement>("profile-tab-overview"),
    tabPrompts: byId<HTMLButtonElement>("profile-tab-prompts"),
    tabPipeline: byId<HTMLButtonElement>("profile-tab-pipeline"),
    panelOverview: byId("profile-panel-overview"),
    panelPrompts: byId("profile-panel-prompts"),
    panelPipeline: byId("profile-panel-pipeline"),
    overview: {
      description: byId("profile-overview-description"),
      pipeline: byId("profile-overview-pipeline"),
      params: byId("profile-overview-params"),
      format: byId("profile-overview-format"),
      kit: byId("profile-kit"),
    },
    prompts: {
      container: byId("profile-prompts"),
      message: byId("profile-prompts-message"),
    },
    pipeline: {
      container: byId("profile-pipeline"),
      message: byId("profile-pipeline-message"),
    },
    preview: {
      preview: byId<HTMLButtonElement>("profile-preview"),
      image: byId<HTMLImageElement>("profile-preview-image"),
      fallback: byId("profile-preview-fallback"),
      lightbox: byId<HTMLDialogElement>("profile-lightbox"),
      lightboxTitle: byId("profile-lightbox-title"),
      lightboxImage: byId<HTMLImageElement>("profile-lightbox-image"),
      lightboxClose: byId<HTMLButtonElement>("profile-lightbox-close"),
    },
  };

  let lastTrigger: HTMLButtonElement | null = null;

  const catalog = createCatalog(catalogElements, {
    onOpen: (id, trigger) => {
      void openProfile(id, trigger);
    },
    onModeChange: (id, mode, tripReason) => {
      handleModeChange(id, mode, tripReason);
    },
  });

  const detail = createDetail(detailElements, {
    onModeChange: (id, mode, tripReason) => {
      handleModeChange(id, mode, tripReason);
    },
    onBack: () => {
      if (options.onBack) {
        options.onBack();
      } else {
        close();
      }
    },
  });

  function handleModeChange(id: string, mode: StepMode, tripReason: string): void {
    catalog.syncMode(id, mode, tripReason);
    detail.syncMode(id, mode, tripReason);
    options.onModeChange?.(id, mode, tripReason);
  }

  async function openProfile(id: string, trigger: HTMLButtonElement | null): Promise<void> {
    const summary = catalog.resolve(id);
    lastTrigger = trigger;
    toggle(listView, false);
    toggle(view, true);
    if (trigger !== null) {
      const canonical = summary?.canonicalId || id;
      options.onOpen?.(canonical);
    }
    const targetId = trigger !== null ? summary?.id || id : id;
    await detail.open(targetId, summary);
  }

  function close(closeOptions: { restoreFocus?: boolean } = {}): void {
    detail.close();
    toggle(view, false);
    toggle(listView, true);
    if (closeOptions.restoreFocus !== false) {
      if (lastTrigger?.isConnected) {
        lastTrigger.focus();
      } else {
        catalogElements.refresh.focus();
      }
    }
    lastTrigger = null;
  }

  toggle(view, false);
  toggle(listView, true);

  return {
    load: (force = false) => catalog.load(force),
    open: (id: string) => openProfile(id, null),
    close,
    isDetailOpen: () => !view.hidden,
    profile: () => detail.profile(),
    syncMode: (id, mode, tripReason) => {
      catalog.syncMode(id, mode, tripReason);
      detail.syncMode(id, mode, tripReason);
    },
  };
}
