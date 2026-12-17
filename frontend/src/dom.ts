/** Small DOM helpers: every node is built from text nodes, never from HTML. */

/**
 * Create one element.
 */
export function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  className = "",
  text?: string,
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (className) {
    node.className = className;
  }
  if (text !== undefined) {
    node.textContent = text;
  }
  return node;
}

/**
 * Find a required element by id.
 */
export function byId<T extends HTMLElement = HTMLElement>(id: string): T {
  const node = document.getElementById(id);
  if (!node) {
    throw new Error(`Не найден элемент #${id}`);
  }
  return node as T;
}

/**
 * Toggle the mockup ``hidden`` class.
 */
export function setHidden(node: HTMLElement, hidden: boolean): void {
  node.classList.toggle("hidden", hidden);
}

/**
 * Set the text of one element.
 */
export function setText(node: HTMLElement, text: string): void {
  node.textContent = text;
}

/**
 * Parse a two-digit display number used by prompt cards.
 */
export function pad2(value: number): string {
  return String(value).padStart(2, "0");
}
