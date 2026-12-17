/** Profile detail: 3 tabs of overview, read-only prompts and pipeline stages. */

import type { ProfileDetail, ProfilePromptsPayload, PromptLibraryCard, PromptRole } from "./api";
import { el, pad2, setHidden, setText } from "./dom";
import { copyText } from "./lib/clipboard";
import { profileTypeLabel, roleLabel } from "./lib/format";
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
  tabButtons: HTMLButtonElement[];
  panes: Record<string, HTMLElement>;
}

export interface DetailOptions {
  onBack: () => void;
  toast: ToastView;
}

export interface DetailView {
  open: (
    detail: ProfileDetail,
    prompts: ProfilePromptsPayload,
    options?: { focusBack?: boolean },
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

  function open(
    detail: ProfileDetail,
    prompts: ProfilePromptsPayload,
    openOptions: { focusBack?: boolean } = {},
  ): void {
    promptsPayload = prompts;
    activeRole = chooseRole(detail, prompts);
    activePrompt = 0;
    setText(elements.dNum, detail.number === null ? "Профиль" : `Профиль ${detail.number}`);
    setText(elements.dTitle, detail.title);
    setText(elements.dType, profileTypeLabel(detail.profileType));
    setText(elements.dStock, detail.stockSummary);
    renderOverview(detail);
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

  function renderOverview(detail: ProfileDetail): void {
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
    pane.replaceChildren(...nodes);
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
  }

  return { open, close, isOpen };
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
