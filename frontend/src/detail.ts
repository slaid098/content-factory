/** Profile detail: 3 tabs of overview, read-only prompts and pipeline stages. */

import type {
  ProductionItemsPayload,
  ProductionJournalPayload,
  ProfileDetail,
  ProfilePromptsPayload,
  ProfileRecipe,
  PromptLibraryCard,
  PromptRole,
  RecipeCheck,
  RecipeVariant,
  StepRunResult,
} from "./api";
import { el, pad2, setHidden, setText } from "./dom";
import { copyText } from "./lib/clipboard";
import { formatDateTime } from "./lib/datetime";
import { errorMessage } from "./lib/errors";
import { profileTypeLabel, roleLabel } from "./lib/format";
import { ApiError } from "./lib/http";
import type { ToastView } from "./toast";

export interface DetailElements {
  cf: HTMLElement;
  catalog: HTMLElement;
  detail: HTMLElement;
  back: HTMLButtonElement;
  dNum: HTMLElement;
  dTitle: HTMLElement;
  dType: HTMLElement;
  dStock: HTMLElement;
  dMode: HTMLButtonElement;
  dModeLabel: HTMLElement;
  dTrip: HTMLElement;
  dTripText: HTMLElement;
  dReset: HTMLButtonElement;
  tabButtons: HTMLButtonElement[];
  panes: Record<string, HTMLElement>;
}

export interface DetailOptions {
  onBack: () => void;
  toast: ToastView;
}

export interface DetailOpenOptions {
  focusBack?: boolean;
  items?: ProductionItemsPayload | null;
  journal?: ProductionJournalPayload | null;
  itemsError?: string | null;
  journalError?: string | null;
  onRunStep?: ((stepId: string) => Promise<StepRunResult>) | null;
  onProfileMode?: ((mode: string) => Promise<void>) | null;
  onProfileReset?: (() => Promise<void>) | null;
}

export interface DetailView {
  open: (
    detail: ProfileDetail,
    prompts: ProfilePromptsPayload,
    options?: DetailOpenOptions,
  ) => void;
  close: () => void;
  isOpen: () => boolean;
}

type DetailTab = "overview" | "prompts" | "pipeline";

interface PromptItemView {
  title: string;
  description: string;
  body: string;
}

/** Build the profile detail view around the existing mockup shell. */
export function createDetail(elements: DetailElements, options: DetailOptions): DetailView {
  let promptsPayload: ProfilePromptsPayload | null = null;
  let activeRole = "";
  let activePrompt = 0;
  let currentMode = "auto";
  let currentTrip: string | null = null;
  let currentOptions: DetailOpenOptions = {};

  for (const button of elements.tabButtons) {
    button.addEventListener("click", () => {
      const tab = button.dataset.tab;
      if (tab === "overview" || tab === "prompts" || tab === "pipeline") {
        showTab(tab);
      }
    });
  }
  elements.back.addEventListener("click", () => {
    options.onBack();
  });
  elements.dMode.addEventListener("click", () => {
    const next = currentMode === "manual" ? "auto" : "manual";
    void changeMode(next, elements.dMode);
  });
  elements.dReset.addEventListener("click", () => {
    void resetGuard(elements.dReset);
  });

  function applyStatus(mode: string, tripReason: string | null): void {
    currentMode = mode === "manual" ? "manual" : "auto";
    currentTrip = tripReason;
    elements.dMode.textContent = currentMode === "manual" ? "▶ Запустить" : "⏸ Пауза";
    elements.dMode.dataset.mode = currentMode;
    elements.dMode.className = `btn mode-btn ${currentMode}`;
    elements.dModeLabel.textContent = currentMode;
    elements.dModeLabel.className = `mode-tag ${currentMode}`;
    setHidden(elements.dTrip, tripReason === null);
    elements.dTripText.textContent = tripReason === null ? "" : `предохранитель: ${tripReason}`;
  }

  async function changeMode(mode: string, button: HTMLButtonElement): Promise<void> {
    button.disabled = true;
    button.classList.add("busy");
    try {
      await currentOptions.onProfileMode?.(mode);
      applyStatus(mode, currentTrip);
    } catch (error) {
      options.toast.show(errorMessage(error));
    } finally {
      button.disabled = false;
      button.classList.remove("busy");
    }
  }

  async function resetGuard(button: HTMLButtonElement): Promise<void> {
    button.disabled = true;
    button.classList.add("busy");
    try {
      await currentOptions.onProfileReset?.();
      applyStatus("auto", null);
      options.toast.show("Предохранитель сброшен");
    } catch (error) {
      options.toast.show(errorMessage(error));
    } finally {
      button.disabled = false;
      button.classList.remove("busy");
    }
  }

  function open(
    detail: ProfileDetail,
    prompts: ProfilePromptsPayload,
    openOptions: DetailOpenOptions = {},
  ): void {
    promptsPayload = prompts;
    activeRole = chooseRole(detail, prompts);
    activePrompt = 0;
    currentOptions = openOptions;
    setText(elements.dNum, detail.number === null ? "Профиль" : `Профиль ${detail.number}`);
    setText(elements.dTitle, detail.title);
    setText(elements.dType, profileTypeLabel(detail.profileType));
    setText(elements.dStock, detail.stockSummary);
    applyStatus(detail.mode, detail.tripReason);
    renderOverview(detail, openOptions);
    renderPrompts();
    renderPipeline(detail);
    showTab("overview");
    setHidden(elements.catalog, true);
    setHidden(elements.detail, false);
    elements.cf.scrollIntoView?.({ behavior: "smooth", block: "start" });
    if (openOptions.focusBack === true) {
      elements.back.focus({ preventScroll: true });
    }
  }

  function close(): void {
    setHidden(elements.detail, true);
    setHidden(elements.catalog, false);
  }

  function isOpen(): boolean {
    return !elements.detail.classList.contains("hidden");
  }

  function showTab(name: DetailTab): void {
    for (const button of elements.tabButtons) {
      button.classList.toggle("active", button.dataset.tab === name);
    }
    for (const key of ["overview", "prompts", "pipeline"]) {
      const pane = elements.panes[key];
      if (pane) {
        setHidden(pane, key !== name);
      }
    }
  }

  function renderOverview(detail: ProfileDetail, openOptions: DetailOpenOptions): void {
    const pane = elements.panes.overview;
    if (!pane) {
      return;
    }
    const nodes: HTMLElement[] = [];

    const grid = el("div", "overview-grid");
    const descriptionPanel = el("div", "panel");
    descriptionPanel.append(el("h3", "", "Описание"), el("p", "desc", detail.summary));
    const flowWrap = el("div", "flow-wrap");
    flowWrap.append(el("div", "mini-label", "Пайплайн"));
    const flow = el("div", "flow");
    detail.flow.forEach((step, index) => {
      if (index > 0) {
        flow.append(el("span", "arrow", "→"));
      }
      flow.append(el("span", "step", step));
    });
    flowWrap.append(flow);
    descriptionPanel.append(flowWrap);

    const parametersPanel = el("div", "panel");
    parametersPanel.append(el("h3", "", "Параметры"));
    const kv = el("dl", "kv");
    for (const fact of detail.facts) {
      kv.append(el("dt", "", fact.label), el("dd", "", fact.value));
    }
    parametersPanel.append(kv);
    grid.append(descriptionPanel, parametersPanel);
    nodes.push(grid);

    if (detail.formatOptions !== null) {
      nodes.push(renderFormatPanel(detail));
    }
    nodes.push(renderYoutubePanel(detail));
    nodes.push(renderSupplierPanel(detail));
    if (detail.recipe !== null) {
      nodes.push(renderRecipePanel(detail.recipe, openOptions.onRunStep ?? null));
      nodes.push(renderJournalPanel(openOptions));
    }
    pane.replaceChildren(...nodes);
  }

  function renderSupplierPanel(detail: ProfileDetail): HTMLElement {
    const panel = el("div", "panel");
    panel.dataset.section = "supplier";
    panel.setAttribute("style", "margin-top:10px");
    panel.append(el("h3", "", "Поставщик"));
    const items = detail.suppliers.length > 0 ? detail.suppliers : [];
    const single = detail.supplier;
    if (items.length === 0 && single === null) {
      panel.append(el("p", "sub", "Не назначен"));
      return panel;
    }
    const list = el("div", "supplier-list");
    const rows = items.length > 0 ? items : single === null ? [] : [single];
    for (const item of rows) {
      const row = el("div", "supplier-row");
      row.dataset.supplier = item.id;
      row.append(
        el("b", "", item.id),
        el("span", "sub", item.variant === null ? "вариант не задан" : `вариант ${item.variant}`),
      );
      list.append(row);
    }
    panel.append(list);
    return panel;
  }

  function renderFormatPanel(detail: ProfileDetail): HTMLElement {
    const format = detail.formatOptions;
    const panel = el("div", "panel");
    panel.setAttribute("style", "margin-top:10px");
    panel.append(el("h3", "", "Формат поста"));
    const chips = el("div", "chips");
    if (format !== null) {
      const active = el("button", "chip active", format.active);
      active.type = "button";
      chips.append(active);
      for (const label of format.plan) {
        const plan = el("button", "chip plan", label);
        plan.type = "button";
        plan.append(el("span", "plan-tag", "план"));
        chips.append(plan);
      }
    }
    panel.append(chips);
    const note = el("p", "sub", format?.note ?? "");
    note.setAttribute("style", "margin-top:8px");
    panel.append(note);
    return panel;
  }

  function renderYoutubePanel(detail: ProfileDetail): HTMLElement {
    const panel = el("div", "panel");
    panel.setAttribute("style", "margin-top:10px");
    panel.append(el("h3", "", "YouTube Kit"));
    const yt = detail.yt;
    if (yt === null) {
      panel.append(el("p", "sub", "Привязок нет"));
      return panel;
    }
    const row = el("div", "yt-row");
    const bindingCol = el("div");
    bindingCol.append(el("div", "mini-label", "Привязка в YouTube Kit"));
    const anchor = el("a", "yt-binding");
    anchor.setAttribute("href", "#");
    anchor.dataset.yt = yt.binding;
    anchor.append(document.createTextNode(`${yt.binding} `), el("span", "ext", "↗"));
    anchor.addEventListener("click", (event) => {
      event.preventDefault();
      options.toast.show("В YouTube Kit эта привязка ведёт на карточку CF");
    });
    const channel = el("div", "sub", `канал ${yt.channel}`);
    channel.setAttribute("style", "margin-top:5px");
    bindingCol.append(anchor, channel);

    const linkCol = el("div");
    linkCol.append(el("div", "mini-label", "Ссылка на карточку"));
    const linkRow = el("div", "link-row");
    const code = el("code", "", yt.url);
    const copy = el("button", "btn tiny", "Копировать");
    copy.type = "button";
    copy.dataset.copy = yt.url;
    copy.addEventListener("click", () => {
      void copyWithToast(yt.url, "Ссылка скопирована");
    });
    linkRow.append(code, copy);
    linkCol.append(linkRow);
    row.append(bindingCol, linkCol);
    panel.append(row);
    return panel;
  }

  async function copyWithToast(text: string, okMessage: string): Promise<void> {
    const ok = await copyText(text);
    options.toast.show(ok ? okMessage : `Скопируйте вручную: ${text}`);
  }

  function chooseRole(detail: ProfileDetail, prompts: ProfilePromptsPayload): string {
    const keys = visibleRoleKeys(prompts);
    if (detail.defaultRole !== null && detail.defaultRole in prompts.roles) {
      return detail.defaultRole;
    }
    return keys[0] ?? Object.keys(prompts.roles)[0] ?? "";
  }

  function visibleRoleKeys(prompts: ProfilePromptsPayload): string[] {
    const ordered = prompts.roleOrder.filter((key) => key in prompts.roles);
    if (ordered.length > 0) {
      return ordered;
    }
    return Object.keys(prompts.roles);
  }

  function renderPrompts(): void {
    const pane = elements.panes.prompts;
    const payload = promptsPayload;
    if (!pane || payload === null) {
      return;
    }
    const roleKeys = visibleRoleKeys(payload);
    if (!(activeRole in payload.roles)) {
      activeRole = roleKeys[0] ?? "";
    }
    const role = payload.roles[activeRole];
    if (!role) {
      pane.replaceChildren();
      return;
    }
    const items = promptItems(role);
    if (activePrompt >= items.length) {
      activePrompt = 0;
    }

    const toolbar = el("div", "toolbar");
    toolbar.setAttribute("style", "margin:0 0 10px");
    const chips = el("div", "chips");
    for (const key of roleKeys) {
      const entry = payload.roles[key];
      if (!entry) {
        continue;
      }
      const label = roleLabelText(key, entry);
      const button = el("button", key === activeRole ? "chip active" : "chip ", label);
      button.type = "button";
      button.dataset.role = key;
      button.addEventListener("click", () => {
        activeRole = key;
        activePrompt = 0;
        renderPrompts();
      });
      chips.append(button);
    }
    toolbar.append(chips, el("div", "count", role.note || ""));

    const wrap = el("div", "prompt-wrap");
    const list = el("div", "prompt-list");
    items.forEach((item, index) => {
      const button = el("button", index === activePrompt ? "prompt-item active" : "prompt-item ");
      button.type = "button";
      button.dataset.prompt = String(index);
      button.append(el("div", "pt", item.title), el("div", "pd", item.description));
      button.addEventListener("click", () => {
        activePrompt = index;
        renderPrompts();
      });
      list.append(button);
    });

    const current = items[activePrompt] ?? { title: "Нет карточек", description: "", body: "" };
    const roleName = roleLabelText(activeRole, role).replace(/\s*\(\d+\)/, "");
    const cardInfo = role.zero
      ? roleName
      : `${roleName} · карточка ${pad2(activePrompt + 1)} из ${items.length}`;

    const body = el("div", "prompt-body");
    const head = el("div", "prompt-body-head");
    const headText = el("div");
    headText.append(el("div", "mini-label", cardInfo), el("h3", "", current.title));
    head.append(headText, el("span", "badge", "read-only"));
    const text = el("div", "prompt-text", current.body);
    const foot = el("div", "prompt-foot");
    const copy = el("button", "btn tiny", "Копировать текст");
    copy.type = "button";
    copy.dataset.copyPrompt = current.body;
    copy.addEventListener("click", () => {
      void copyWithToast(current.body, "Текст промпта скопирован");
    });
    foot.append(el("span", "", current.description), copy);
    body.append(head, text, foot);
    wrap.append(list, body);
    pane.replaceChildren(toolbar, wrap);
  }

  function renderPipeline(detail: ProfileDetail): void {
    const pane = elements.panes.pipeline;
    if (!pane) {
      return;
    }
    const stages = detail.stages.map((stage, index) => {
      const node = el("div", "stage");
      const head = el("div", "stage-head");
      const flow = stage.flowLabel || stage.flow || stage.producerFlow || stage.block;
      head.append(
        el("div", "stage-num", String(index + 1)),
        el("h3", "", stage.name),
        el("span", "badge", flow),
        el("span", "badge ok", stage.mode),
      );
      const subtitle = stage.subtitle || stage.description;
      const checkList = el("div", "check-list");
      const checks =
        stage.displayChecks.length > 0
          ? stage.displayChecks
          : stage.checks.map((check) => ({
              name: check.name || check.id,
              description: check.description || check.rules.join("; "),
            }));
      for (const check of checks) {
        const line = el("div", "check-line");
        line.append(el("b", "", check.name), el("span", "", check.description));
        checkList.append(line);
      }
      node.append(head, el("div", "stage-sub", subtitle), checkList);
      return node;
    });
    pane.replaceChildren(...stages);
    if (detail.recipe !== null) {
      pane.append(renderChecksPanel(detail.recipe));
    }
  }

  return { open, close, isOpen };
}

function renderRecipePanel(
  recipe: ProfileRecipe,
  onRunStep: ((stepId: string) => Promise<StepRunResult>) | null,
): HTMLElement {
  const panel = el("div", "panel");
  panel.dataset.section = "recipe";
  panel.setAttribute("style", "margin-top:10px");
  panel.append(el("h3", "", "Рецепт"));
  if (recipe.variants.length === 0) {
    panel.append(el("p", "sub", "Вариантов нет"));
    return panel;
  }
  recipe.variants.forEach((variant, index) => {
    panel.append(renderRecipeVariant(variant, index, onRunStep));
  });
  return panel;
}

function renderRecipeVariant(
  variant: RecipeVariant,
  index: number,
  onRunStep: ((stepId: string) => Promise<StepRunResult>) | null,
): HTMLElement {
  const wrap = el("div");
  if (index > 0) {
    wrap.setAttribute("style", "margin-top:10px");
  }
  const label = el("div", "mini-label", `${variant.id} · ${variant.type}`);
  const flow = el("div", "flow");
  variant.steps.forEach((step, stepIndex) => {
    if (stepIndex > 0) {
      flow.append(el("span", "arrow", "→"));
    }
    flow.append(el("span", "step", `${step.id} · ${step.cube} · ${step.workType}`));
  });
  wrap.append(label, flow);
  if (onRunStep !== null && variant.steps.length > 0) {
    const list = el("div", "check-list");
    for (const step of variant.steps) {
      const line = el("div", "check-line");
      line.dataset.recipeStep = step.id;
      line.append(el("b", "", step.id));
      const cell = el("span", "", `${step.cube} · ${step.workType} `);
      const button = el("button", "btn tiny", "Выполнить");
      button.type = "button";
      button.dataset.runStep = step.id;
      const result = el("span", "sub", "");
      result.dataset.runResult = step.id;
      result.setAttribute("style", "margin-left:8px");
      button.addEventListener("click", () => {
        void runRecipeStep(step.id, result, onRunStep);
      });
      cell.append(button, result);
      line.append(cell);
      list.append(line);
    }
    wrap.append(list);
  }
  return wrap;
}

async function runRecipeStep(
  stepId: string,
  resultNode: HTMLElement,
  onRunStep: (stepId: string) => Promise<StepRunResult>,
): Promise<void> {
  resultNode.textContent = "Запуск…";
  try {
    const result = await onRunStep(stepId);
    resultNode.textContent =
      result.flowRunId === null ? "Запущено" : `Запущено · ${result.flowRunId}`;
  } catch (error) {
    if (error instanceof ApiError && error.status === 503) {
      resultNode.textContent = `Ошибка старта: ${error.detail || error.message}`;
      return;
    }
    resultNode.textContent = errorMessage(error);
  }
}

function renderJournalPanel(options: DetailOpenOptions): HTMLElement {
  const panel = el("div", "panel");
  panel.dataset.section = "journal";
  panel.setAttribute("style", "margin-top:10px");
  panel.append(el("h3", "", "Журнал"));
  const items = options.items?.items ?? [];
  const entries = options.journal?.entries ?? [];
  const errors = [options.itemsError, options.journalError].filter(
    (value): value is string => typeof value === "string" && value !== "",
  );
  if (errors.length > 0) {
    panel.append(el("p", "sub", `Журнал недоступен: ${errors[0] ?? ""}`));
  }
  if (items.length === 0 && entries.length === 0) {
    if (errors.length === 0) {
      panel.append(el("p", "sub", "Журнал пуст"));
    }
    return panel;
  }
  if (items.length > 0) {
    panel.append(el("div", "mini-label", "Элементы"));
    const list = el("div", "check-list");
    for (const item of items) {
      const line = el("div", "check-line");
      line.dataset.itemKey = item.itemKey;
      line.dataset.status = item.status;
      line.append(el("b", "", `${item.stepId} · ${item.status}`));
      const reason = item.reason || item.error || item.itemKey || "—";
      const when = item.updatedAt || item.createdAt;
      line.append(el("span", "", `${reason} · ${formatDateTime(when)}`));
      list.append(line);
    }
    panel.append(list);
  }
  if (entries.length > 0) {
    const label = el("div", "mini-label", "События");
    if (items.length > 0) {
      label.setAttribute("style", "margin-top:8px");
    }
    panel.append(label);
    const list = el("div", "check-list");
    for (const entry of entries) {
      const line = el("div", "check-line");
      line.dataset.event = entry.event;
      line.append(el("b", "", `${entry.stepId} · ${entry.event}`));
      const reason = entry.reason || entry.itemKey || "—";
      line.append(el("span", "", `${reason} · ${formatDateTime(entry.createdAt)}`));
      list.append(line);
    }
    panel.append(list);
  }
  return panel;
}

function renderChecksPanel(recipe: ProfileRecipe): HTMLElement {
  const panel = el("div", "panel");
  panel.dataset.section = "checks";
  panel.setAttribute("style", "margin-top:10px");
  panel.append(el("h3", "", "Проверки"));
  if (recipe.checks.length === 0) {
    panel.append(el("p", "sub", "Проверок нет"));
    return panel;
  }
  for (const check of recipe.checks) {
    panel.append(renderCheck(check));
  }
  return panel;
}

function renderCheck(check: RecipeCheck): HTMLElement {
  const node = el("div", "stage");
  node.dataset.checkId = check.id;
  const head = el("div", "stage-head");
  head.append(
    el("h3", "", check.name),
    el("span", "badge", check.stage),
    el("span", "badge", check.kind),
  );
  if (!check.enabled) {
    head.append(el("span", "badge", "выключена"));
  }
  node.append(head);
  if (check.description !== null && check.description !== "") {
    node.append(el("div", "stage-sub", check.description));
  }
  for (const text of checkMetaLines(check)) {
    node.append(el("div", "sub", text));
  }
  if (check.rules.length > 0) {
    const list = el("div", "check-list");
    for (const rule of check.rules) {
      const line = el("div", "check-line");
      line.append(el("b", "", "отказ"), el("span", "", rule));
      list.append(line);
    }
    node.append(list);
  }
  return node;
}

function checkMetaLines(check: RecipeCheck): string[] {
  const lines: string[] = [];
  const params = Object.entries(check.params);
  if (params.length > 0) {
    lines.push(
      `параметры: ${params.map(([key, value]) => `${key}=${formatUnknown(value)}`).join(", ")}`,
    );
  }
  const thresholds = Object.entries(check.thresholds);
  if (thresholds.length > 0) {
    lines.push(`пороги: ${thresholds.map(([key, value]) => `${key} ≥ ${value}`).join(", ")}`);
  }
  const floors = Object.entries(check.floors);
  if (floors.length > 0) {
    lines.push(`минимумы: ${floors.map(([key, value]) => `${key} ≥ ${value}`).join(", ")}`);
  }
  if (check.passScore !== null) {
    lines.push(`проходной балл ≥ ${check.passScore}`);
  }
  if (check.criteria.length > 0) {
    lines.push(`критерии: ${check.criteria.join(", ")}`);
  }
  if (check.artifact !== null) {
    lines.push(`артефакт: ${check.artifact}`);
  }
  if (check.model !== null) {
    lines.push(`модель: ${check.model}`);
  }
  if (check.reasoningEffort !== null) {
    lines.push(`reasoning: ${check.reasoningEffort}`);
  }
  if (check.frames !== null) {
    lines.push(`кадры: ${check.frames}`);
  }
  if (check.attempts !== null) {
    lines.push(`попытки: ${check.attempts}`);
  }
  if (check.timeoutSeconds !== null) {
    lines.push(`таймаут: ${check.timeoutSeconds}`);
  }
  return lines;
}

function formatUnknown(value: unknown): string {
  if (typeof value === "string") {
    return value;
  }
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  if (value === null || value === undefined) {
    return "—";
  }
  if (Array.isArray(value)) {
    return value.map((item) => formatUnknown(item)).join(", ");
  }
  try {
    return JSON.stringify(value) ?? String(value);
  } catch {
    return String(value);
  }
}

function roleLabelText(key: string, role: PromptRole): string {
  return role.label || `${roleLabel(role.role || key)} (${role.count})`;
}

function promptItems(role: PromptRole): PromptItemView[] {
  const zeroRole = role.zero || role.count === 0;
  if (zeroRole) {
    return role.emptyCard ? [fromCard(role.emptyCard, false)] : [];
  }
  return role.cards.map((card, index) => fromCard(card, true, index));
}

function fromCard(card: PromptLibraryCard, numbered: boolean, index = 0): PromptItemView {
  return {
    title: numbered ? `${pad2(index + 1)} · ${card.title}` : card.title,
    description: card.description,
    body: card.body,
  };
}
