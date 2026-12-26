/** Content Factory admin UI: mockup shell wired to the live read-only API. */

import "./styles.css";

import {
  type ArchiveItem,
  fetchArchives,
  fetchProfileDetail,
  fetchProfileItems,
  fetchProfileJournal,
  fetchProfilePrompts,
  fetchProfiles,
  fetchSettingsOverview,
  fetchStock,
  fetchSuppliers,
  type ProductionItemsPayload,
  type ProductionJournalPayload,
  type ProfileFilters,
  type ProfileSummary,
  profileRouteId,
  resetProfile,
  resetSupplierSteps,
  runProfileStep,
  runSupplierStep,
  type SettingsPayload,
  type StockPayload,
  type SupplierSummary,
  setProfileMode,
  setSupplierMode,
} from "./api";
import { type CatalogFilters, createCatalog } from "./catalog";
import { createDeliveryView } from "./delivery";
import { createDetail } from "./detail";
import { byId, setHidden, setText } from "./dom";
import { formatDateTime } from "./lib/datetime";
import { errorMessage } from "./lib/errors";
import { MESSAGES } from "./lib/http";
import { createSettingsView } from "./settings";
import { createSupplierView } from "./suppliers";
import { createToast } from "./toast";

type ViewName = "profiles" | "suppliers" | "delivery" | "settings";

interface HistoryState {
  view?: ViewName;
  profile?: string | null;
}

interface AppState {
  profiles: ProfileSummary[];
  suppliers: SupplierSummary[];
  stock: StockPayload;
  archives: ArchiveItem[];
  settings: SettingsPayload;
  view: ViewName;
  currentId: string | null;
  loadingId: string | null;
  catalogScroll: number;
  refreshing: boolean;
  booted: boolean;
  catalogFilters: CatalogFilters;
}

const EMPTY_STOCK: StockPayload = { generatedAt: "", languages: [], general: [] };
const EMPTY_SETTINGS: SettingsPayload = { groups: [], maxCount: null, retentionHours: null };

/** Start the page; returns a cleanup hook used by unit tests. */
export function startApp(): () => void {
  clearPreviousIntervals();
  const intervals: number[] = [];
  Reflect.set(window, "__contentFactoryIntervals", intervals);

  const toast = createToast(byId("toast"));
  const cf = byId("cf");
  const catalogNode = byId("catalog");
  const detailNode = byId("detail");
  const topUpdated = document.querySelector<HTMLElement>(".top-right span");
  const navButtons = Array.from(document.querySelectorAll<HTMLButtonElement>("[data-nav]"));
  const views: Record<ViewName, HTMLElement> = {
    profiles: byId("view-profiles"),
    suppliers: byId("view-suppliers"),
    delivery: byId("view-delivery"),
    settings: byId("view-settings"),
  };
  const tabButtons = Array.from(document.querySelectorAll<HTMLButtonElement>("#d-tabs button"));

  const catalog = createCatalog(
    {
      list: byId("profile-list"),
      search: byId<HTMLInputElement>("profile-search"),
      filtersToggle: byId<HTMLButtonElement>("filters-toggle"),
      filtersCount: byId("filters-count"),
      count: byId("profile-count"),
      filtersPanel: byId("filters-panel"),
    },
    {
      onOpen: (profile, _trigger, keyboard) => {
        void openProfile(profile.id, { keyboard, recordHistory: true });
      },
      onFiltersChange: (filters) => {
        state.catalogFilters = filters;
        void loadFilteredProfiles(filters);
      },
    },
  );

  const detailView = createDetail(
    {
      cf,
      catalog: catalogNode,
      detail: detailNode,
      back: byId<HTMLButtonElement>("back"),
      dNum: byId("d-num"),
      dTitle: byId("d-title"),
      dType: byId("d-type"),
      dStock: byId("d-stock"),
      dMode: byId<HTMLButtonElement>("d-mode"),
      dModeLabel: byId("d-mode-label"),
      dTrip: byId("d-trip"),
      dTripText: byId("d-trip-text"),
      dReset: byId<HTMLButtonElement>("d-reset"),
      tabButtons,
      panes: {
        overview: byId("pane-overview"),
        prompts: byId("pane-prompts"),
        pipeline: byId("pane-pipeline"),
      },
    },
    {
      onBack: () => {
        leaveDetail({ recordHistory: true });
      },
      toast,
    },
  );

  const settingsView = createSettingsView({
    groups: Array.from(document.querySelectorAll<HTMLDetailsElement>("#view-settings details")),
  });

  const supplierView = createSupplierView(
    { list: byId("supplier-list") },
    {
      toast,
      onToggle: async (supplier) => {
        const stepIds = supplier.status.steps.map((step) => step.step);
        const mode = supplier.status.mode === "manual" ? "auto" : "manual";
        await setSupplierMode(supplier.id, stepIds, mode);
        await loadSuppliers();
      },
      onReset: async (supplier) => {
        const stepIds = supplier.status.steps.map((step) => step.step);
        await resetSupplierSteps(supplier.id, stepIds);
        await loadSuppliers();
      },
      onRun: (supplier, stepId) => runSupplierStep(supplier.id, stepId),
    },
  );

  const delivery = createDeliveryView(
    {
      strip: document.querySelector<HTMLElement>("#view-delivery .strip") ?? byId("view-delivery"),
      sourceButtons: Array.from(
        document.querySelectorAll<HTMLButtonElement>("#source-segmented button"),
      ),
      languageSelect: byId<HTMLSelectElement>("delivery-lang"),
      profileSelect: byId<HTMLSelectElement>("delivery-profile"),
      countInput: byId<HTMLInputElement>("delivery-count"),
      buildButton: byId<HTMLButtonElement>("build-zip"),
      archiveSummary:
        document.querySelector<HTMLElement>("#view-delivery h3 span") ?? byId("archive-rows"),
      archiveNote:
        (document.querySelector<HTMLElement>("#view-delivery .table-wrap")
          ?.previousElementSibling as HTMLElement | null) ?? byId("archive-rows"),
      archiveRows: byId("archive-rows"),
    },
    {
      toast,
      onFinished: () => {
        void reloadAfterJob();
      },
    },
  );
  void delivery;

  const state: AppState = {
    profiles: [],
    suppliers: [],
    stock: EMPTY_STOCK,
    archives: [],
    settings: EMPTY_SETTINGS,
    view: "profiles",
    currentId: null,
    loadingId: null,
    catalogScroll: 0,
    refreshing: false,
    booted: false,
    catalogFilters: { type: "", method: "", lang: "", theme: "" },
  };
  let filterSequence = 0;

  const interval = window.setInterval(() => {
    void refreshAll({ silent: true });
  }, 60000);
  intervals.push(interval);
  for (const button of navButtons) {
    button.addEventListener("click", () => {
      const view = navView(button.dataset.nav);
      if (view !== null) {
        navigate(view);
      }
    });
  }

  byId<HTMLButtonElement>("refresh").addEventListener("click", () => {
    void refreshAll({ silent: false });
  });

  installPopState();

  void boot();

  return () => {
    clearPreviousIntervals();
  };

  function navView(value: string | undefined): ViewName | null {
    if (
      value === "profiles" ||
      value === "suppliers" ||
      value === "delivery" ||
      value === "settings"
    ) {
      return value;
    }
    return null;
  }

  function applyView(view: ViewName): void {
    state.view = view;
    for (const button of navButtons) {
      button.classList.toggle("active", button.dataset.nav === view);
    }
    for (const name of ["profiles", "suppliers", "delivery", "settings"] as ViewName[]) {
      setHidden(views[name], name !== view);
    }
    setText(
      byId("page-title"),
      view === "profiles"
        ? "Профили"
        : view === "suppliers"
          ? "Поставщики"
          : view === "delivery"
            ? "Выдача"
            : "Настройки",
    );
  }

  function navigate(view: ViewName): void {
    if (view === state.view) {
      return;
    }
    applyView(view);
    if (view === "profiles") {
      pushLocation(state.currentId === null ? "/" : profileHref(state.currentId), {
        view: "profiles",
        profile: state.currentId,
      });
    } else {
      pushLocation(`/?view=${view}`, { view });
    }
  }

  function profileHref(id: string): string {
    return `/?profile=${encodeURIComponent(id)}`;
  }

  function pushLocation(url: string, nextState: HistoryState): void {
    window.history.pushState(nextState, "", url);
  }

  function replaceLocation(url: string, nextState: HistoryState): void {
    window.history.replaceState(nextState, "", url);
  }

  function findProfile(id: string): ProfileSummary | null {
    const trimmed = id.trim();
    if (trimmed === "") {
      return null;
    }
    return (
      state.profiles.find((profile) => profile.id === trimmed || profile.canonicalId === trimmed) ??
      null
    );
  }

  function canonicalIdOf(profile: ProfileSummary): string {
    return profile.canonicalId || profile.id;
  }

  function apiIdOf(profile: ProfileSummary): string {
    return profile.canonicalId || profile.id;
  }

  async function openProfile(
    requestedId: string,
    options: { keyboard?: boolean; recordHistory?: boolean } = {},
  ): Promise<boolean> {
    const profile = findProfile(requestedId);
    if (profile === null) {
      toast.show(MESSAGES.profileMissing);
      return false;
    }
    const canonical = canonicalIdOf(profile);
    if (state.currentId === canonical && detailView.isOpen()) {
      applyView("profiles");
      return true;
    }
    if (state.loadingId !== null) {
      if (state.loadingId === canonical) {
        return false;
      }
      return false;
    }
    state.loadingId = canonical;
    try {
      const apiId = apiIdOf(profile);
      const [detail, prompts] = await Promise.all([
        fetchProfileDetail(apiId),
        fetchProfilePrompts(apiId),
      ]);
      if (state.loadingId !== canonical) {
        return false;
      }
      let items: ProductionItemsPayload | null = null;
      let journal: ProductionJournalPayload | null = null;
      let itemsError: string | null = null;
      let journalError: string | null = null;
      const routeId = profileRouteId(detail);
      if (detail.recipe !== null) {
        const [itemsResult, journalResult] = await Promise.allSettled([
          fetchProfileItems(routeId),
          fetchProfileJournal(routeId),
        ]);
        if (itemsResult.status === "fulfilled") {
          items = itemsResult.value;
        } else {
          itemsError = errorMessage(itemsResult.reason);
        }
        if (journalResult.status === "fulfilled") {
          journal = journalResult.value;
        } else {
          journalError = errorMessage(journalResult.reason);
        }
      }
      if (state.loadingId !== canonical) {
        return false;
      }
      if (!detailView.isOpen()) {
        state.catalogScroll = currentScroll();
      }
      applyView("profiles");
      detailView.open(detail, prompts, {
        focusBack: options.keyboard === true,
        items,
        journal,
        itemsError,
        journalError,
        onRunStep: detail.recipe === null ? null : (stepId) => runProfileStep(routeId, stepId),
        onProfileMode: async (mode) => {
          await setProfileMode(routeId, mode);
          await Promise.allSettled([loadProfiles(), loadSuppliers()]);
        },
        onProfileReset: async () => {
          await resetProfile(routeId);
          await Promise.allSettled([loadProfiles(), loadSuppliers()]);
        },
      });
      state.currentId = detail.canonicalId || canonical;
      if (options.recordHistory === true) {
        pushLocation(profileHref(state.currentId), {
          view: "profiles",
          profile: state.currentId,
        });
      } else {
        replaceLocation(profileHref(state.currentId), {
          view: "profiles",
          profile: state.currentId,
        });
      }
      return true;
    } catch (error) {
      toast.show(errorMessage(error));
      if (options.recordHistory !== true) {
        replaceLocation("/", { view: "profiles", profile: null });
      }
      return false;
    } finally {
      state.loadingId = null;
    }
  }

  function leaveDetail(options: { recordHistory?: boolean; restoreScroll?: boolean } = {}): void {
    if (detailView.isOpen()) {
      detailView.close();
    }
    state.currentId = null;
    applyView("profiles");
    if (options.restoreScroll !== false) {
      restoreScroll(state.catalogScroll);
    }
    if (options.recordHistory === true) {
      replaceLocation("/", { view: "profiles", profile: null });
    }
  }

  function currentScroll(): number {
    return typeof window.scrollY === "number" ? window.scrollY : 0;
  }

  function restoreScroll(top: number): void {
    try {
      window.scrollTo(0, top);
    } catch {
      // jsdom has no layout scrolling engine; the browser path handles it.
    }
  }

  function syncFromLocation(): void {
    const params = new URLSearchParams(window.location.search);
    const profileId = (params.get("profile") ?? "").trim();
    const viewParam = params.get("view");
    if (profileId !== "") {
      const known = findProfile(profileId);
      if (known === null) {
        toast.show(MESSAGES.profileMissing);
        if (detailView.isOpen()) {
          leaveDetail({ restoreScroll: false });
        }
        applyView("profiles");
        replaceLocation("/", { view: "profiles", profile: null });
        return;
      }
      applyView("profiles");
      if (state.currentId === canonicalIdOf(known) && detailView.isOpen()) {
        return;
      }
      void openProfile(profileId, { recordHistory: false });
      return;
    }
    if (detailView.isOpen()) {
      leaveDetail({ restoreScroll: true });
    }
    if (viewParam === "delivery" || viewParam === "settings" || viewParam === "suppliers") {
      applyView(viewParam);
    } else {
      applyView("profiles");
    }
  }

  function onPopState(): void {
    syncFromLocation();
  }

  function installPopState(): void {
    const previous = Reflect.get(window, "__contentFactoryPopState");
    if (typeof previous === "function") {
      window.removeEventListener("popstate", previous as EventListener);
    }
    window.addEventListener("popstate", onPopState);
    Reflect.set(window, "__contentFactoryPopState", onPopState);
  }

  function hasActiveFilters(filters: CatalogFilters): boolean {
    return (
      filters.type !== "" || filters.method !== "" || filters.lang !== "" || filters.theme !== ""
    );
  }

  function profileFiltersOf(filters: CatalogFilters): ProfileFilters {
    const result: ProfileFilters = {};
    if (filters.type !== "") {
      result.profileType = filters.type;
    }
    if (filters.method !== "") {
      result.method = filters.method;
    }
    if (filters.lang !== "") {
      result.language = filters.lang;
    }
    if (filters.theme !== "") {
      result.niche = filters.theme;
    }
    return result;
  }

  async function loadFilteredProfiles(filters: CatalogFilters): Promise<void> {
    const sequence = ++filterSequence;
    if (!hasActiveFilters(filters)) {
      catalog.setVisibleIds(null);
      return;
    }
    try {
      const data = await fetchProfiles(profileFiltersOf(filters));
      if (sequence !== filterSequence) {
        return;
      }
      catalog.setVisibleIds(new Set(data.profiles.map((profile) => profile.id)));
    } catch (error) {
      if (sequence !== filterSequence) {
        return;
      }
      toast.show(errorMessage(error));
      catalog.setVisibleIds(new Set());
    }
  }

  async function loadProfiles(): Promise<void> {
    try {
      const data = await fetchProfiles();
      state.profiles = data.profiles;
      catalog.setOptions(data.languages, data.niches);
      catalog.render(data.profiles);
      if (hasActiveFilters(state.catalogFilters)) {
        await loadFilteredProfiles(state.catalogFilters);
      } else {
        filterSequence += 1;
        catalog.setVisibleIds(null);
      }
    } catch (error) {
      filterSequence += 1;
      state.profiles = [];
      catalog.render([]);
      catalog.setVisibleIds(null);
      toast.show(errorMessage(error));
    }
  }

  async function loadStock(): Promise<void> {
    try {
      state.stock = await fetchStock();
    } catch (error) {
      state.stock = EMPTY_STOCK;
      toast.show(errorMessage(error));
    }
  }

  async function loadSuppliers(): Promise<void> {
    try {
      state.suppliers = await fetchSuppliers();
      supplierView.render(state.suppliers);
    } catch (error) {
      state.suppliers = [];
      supplierView.render([]);
      toast.show(errorMessage(error));
    }
  }

  async function loadArchives(): Promise<void> {
    try {
      state.archives = await fetchArchives();
    } catch (error) {
      state.archives = [];
      toast.show(errorMessage(error));
    }
  }

  async function loadSettings(): Promise<void> {
    try {
      state.settings = await fetchSettingsOverview();
      settingsView.render(state.settings.groups);
    } catch (error) {
      state.settings = EMPTY_SETTINGS;
      toast.show(errorMessage(error));
    }
  }

  function renderDelivery(): void {
    delivery.render({
      stock: state.stock,
      profiles: state.profiles,
      archives: state.archives,
      settings: state.settings,
    });
  }

  function updateTimestamp(): void {
    if (topUpdated === null) {
      return;
    }
    const moment = state.stock.generatedAt || Date.now();
    setText(topUpdated, `обновлено ${formatDateTime(moment)}`);
  }

  async function loadAll(): Promise<void> {
    const results = await Promise.allSettled([
      loadProfiles(),
      loadSuppliers(),
      loadStock(),
      loadArchives(),
      loadSettings(),
    ]);
    void results;
    updateTimestamp();
    renderDelivery();
  }

  async function refreshAll(options: { silent: boolean }): Promise<void> {
    if (state.refreshing) {
      return;
    }
    state.refreshing = true;
    try {
      await Promise.allSettled([
        loadProfiles(),
        loadSuppliers(),
        loadStock(),
        loadArchives(),
        loadSettings(),
      ]);
      updateTimestamp();
      renderDelivery();
      if (!options.silent) {
        toast.show("Данные обновлены.");
      }
    } finally {
      state.refreshing = false;
    }
  }

  async function reloadAfterJob(): Promise<void> {
    await Promise.allSettled([loadProfiles(), loadSuppliers(), loadStock(), loadArchives()]);
    updateTimestamp();
    renderDelivery();
  }

  async function boot(): Promise<void> {
    applyView("profiles");
    await loadAll();
    state.booted = true;
    syncFromLocation();
  }
}

function clearPreviousIntervals(): void {
  const previous = Reflect.get(window, "__contentFactoryIntervals");
  if (Array.isArray(previous)) {
    for (const value of previous) {
      window.clearInterval(value as number);
    }
  }
  Reflect.set(window, "__contentFactoryIntervals", []);
}

if (!Reflect.get(window, "__contentFactoryNoAutoStart")) {
  void startApp();
}
