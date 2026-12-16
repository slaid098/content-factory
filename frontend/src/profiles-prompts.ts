/** Read-only prompt library: roles, card switcher, rotation and copy. */

import { el, setText, toggle } from "./dom";
import { createCopyControl } from "./lib/copy-control";
import { formatSetting, roleLabel, rotationLabel } from "./lib/format";
import type { ProfilePrompts, PromptLibraryCard, PromptRole } from "./profiles-model";

export interface PromptsElements {
  container: HTMLElement;
  message: HTMLElement;
}

/** Render the read-only prompts tab. */
export function renderPrompts(elements: PromptsElements, prompts: ProfilePrompts): void {
  setPromptsMessage(elements.message, "");
  const nodes: HTMLElement[] = [];
  for (const role of orderedRoles(prompts.roles)) {
    nodes.push(buildRole(role));
  }
  for (const modifier of prompts.modifiers) {
    nodes.push(buildModifier(modifier));
  }
  if (prompts.roles.length === 0) {
    nodes.push(...legacyBlocks(prompts));
  }
  if (nodes.length === 0) {
    elements.container.replaceChildren(el("p", "empty", "Промтов нет."));
    return;
  }
  elements.container.replaceChildren(...nodes);
}

/** Show a prompts loading error without stale cards. */
export function renderPromptsMessage(elements: PromptsElements, text: string): void {
  setPromptsMessage(elements.message, text);
  if (text !== "") {
    elements.container.replaceChildren();
  }
}

function setPromptsMessage(node: HTMLElement, text: string): void {
  setText(node, text);
  node.classList.toggle("is-error", text !== "");
  toggle(node, text !== "");
}

function orderedRoles(roles: PromptRole[]): PromptRole[] {
  const order = ["text", "video", "image", "qa"];
  return [...roles].sort((left, right) => {
    const leftIndex = order.indexOf(left.key);
    const rightIndex = order.indexOf(right.key);
    return (
      (leftIndex < 0 ? order.length : leftIndex) - (rightIndex < 0 ? order.length : rightIndex)
    );
  });
}

function buildRole(role: PromptRole): HTMLElement {
  const section = el("section", "prompt-role");
  section.dataset.role = role.key;
  const head = el("div", "prompt-role-head");
  const title = roleLabel(role.role || role.key);
  head.append(el("h3", "", title));
  head.append(el("span", "muted", `Карточек: ${role.count || role.cards.length}`));
  head.append(el("span", "muted", `Ротация: ${rotationLabel(role.rotation)}`));
  if (role.next !== "") {
    head.append(el("span", "muted", `Следующая: ${role.next}`));
  }
  section.append(head);
  if (role.message !== "") {
    section.append(el("p", "muted prompt-role-message", role.message));
  }
  if (role.cards.length === 0) {
    if (role.message === "") {
      section.append(el("p", "empty", "Карточек нет."));
    }
    return section;
  }
  section.append(buildCardViewer(role, title));
  return section;
}

function buildCardViewer(role: PromptRole, roleTitle: string): HTMLElement {
  const wrapper = el("div", "prompt-role-body");
  let active = 0;
  const switcher = el("div", "segmented prompt-card-switch");
  switcher.setAttribute("role", "group");
  switcher.setAttribute("aria-label", `Карточки роли ${roleTitle}`);
  const view = el("div", "prompt-card-view");
  const buttons: HTMLButtonElement[] = [];
  role.cards.forEach((card, index) => {
    const button = el("button", "segmented-option prompt-card-option", card.title || card.id);
    button.type = "button";
    button.setAttribute("aria-pressed", String(index === 0));
    if (index === 0) {
      button.classList.add("is-active");
    }
    button.addEventListener("click", () => {
      active = index;
      buttons.forEach((item, position) => {
        item.classList.toggle("is-active", position === active);
        item.setAttribute("aria-pressed", String(position === active));
      });
      showCard(view, role.cards[active] ?? role.cards[0] ?? emptyCard());
    });
    buttons.push(button);
    switcher.append(button);
  });
  if (role.cards.length > 1) {
    wrapper.append(switcher);
  }
  wrapper.append(view);
  showCard(view, role.cards[0] ?? emptyCard());
  return wrapper;
}

function showCard(view: HTMLElement, card: PromptLibraryCard): void {
  const article = el("article", "prompt-card prompt-card-readonly");
  article.dataset.cardId = card.id;
  const title = el("h4", "prompt-card-title", card.title || card.id);
  const nodes: HTMLElement[] = [title];
  if (card.description !== "") {
    nodes.push(el("p", "muted", card.description));
  }
  const body = el("pre", "prompt-text prompt-body", card.body);
  const control = createCopyControl(card.body);
  const actions = el("div", "prompt-card-actions");
  actions.append(control.button, control.status);
  nodes.push(body, actions);
  article.append(...nodes);
  view.replaceChildren(article);
}

function buildModifier(modifier: PromptLibraryCard): HTMLElement {
  const section = el("section", "prompt-role prompt-modifier");
  section.dataset.modifierId = modifier.id;
  const head = el("div", "prompt-role-head");
  head.append(el("h3", "", modifier.title || modifier.id));
  if (modifier.description !== "") {
    head.append(el("span", "muted", modifier.description));
  }
  const body = el("pre", "prompt-text prompt-body", modifier.body);
  const control = createCopyControl(modifier.body);
  const actions = el("div", "prompt-card-actions");
  actions.append(control.button, control.status);
  section.append(head, body, actions);
  return section;
}

function legacyBlocks(prompts: ProfilePrompts): HTMLElement[] {
  const blocks: HTMLElement[] = [];
  if (prompts.template !== null) {
    blocks.push(fileBlock("Шаблон профиля", prompts.template.filename, prompts.template.text));
  }
  for (const card of prompts.cards) {
    const article = el("section", "prompt-role prompt-legacy-card");
    article.dataset.cardId = card.id;
    const head = el("div", "prompt-role-head");
    head.append(el("h3", "", card.id));
    const values = describeValues(card.values);
    if (values !== "") {
      head.append(el("span", "muted", values));
    }
    head.append(el("span", "muted", card.overridden ? "Свой промт" : "Из шаблона"));
    const body = el("pre", "prompt-text prompt-body", card.prompt);
    const control = createCopyControl(card.prompt);
    const actions = el("div", "prompt-card-actions");
    actions.append(control.button, control.status);
    article.append(head, body, actions);
    blocks.push(article);
  }
  if (prompts.photo !== null) {
    blocks.push(fileBlock("Текст", prompts.photo.filename, prompts.photo.text));
  }
  return blocks;
}

function fileBlock(title: string, filename: string, text: string): HTMLElement {
  const section = el("section", "prompt-role");
  const head = el("div", "prompt-role-head");
  head.append(el("h3", "", title), el("span", "muted", filename));
  const body = el("pre", "prompt-text prompt-body", text);
  const control = createCopyControl(text);
  const actions = el("div", "prompt-card-actions");
  actions.append(control.button, control.status);
  section.append(head, body, actions);
  return section;
}

function describeValues(values: Record<string, unknown>): string {
  const entries = Object.entries(values).filter(([key]) => key !== "id");
  return entries.map(([key, value]) => `${key}: ${formatSetting(value)}`).join(" · ");
}

function emptyCard(): PromptLibraryCard {
  return { id: "", title: "", description: "", body: "" };
}
