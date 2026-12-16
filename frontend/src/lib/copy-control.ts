/** Reusable read-only copy control with its own live status line. */

import { el, setText, toggle } from "../dom";
import { copyText } from "./clipboard";
import { errorMessage } from "./errors";

export interface CopyControl {
  button: HTMLButtonElement;
  status: HTMLElement;
}

/** Create a copy button and a status line that reports the result. */
export function createCopyControl(text: string, label = "Копировать"): CopyControl {
  const button = el("button", "button secondary copy-button", label);
  button.type = "button";
  const status = el("p", "status copy-status");
  status.setAttribute("role", "status");
  status.setAttribute("aria-live", "polite");
  toggle(status, false);
  button.addEventListener("click", () => {
    void runCopy(text, button, status);
  });
  return { button, status };
}

async function runCopy(
  text: string,
  button: HTMLButtonElement,
  status: HTMLElement,
): Promise<void> {
  button.disabled = true;
  try {
    const ok = await copyText(text);
    setText(status, ok ? "Скопировано." : "Не удалось скопировать.");
    status.classList.toggle("is-error", !ok);
  } catch (error) {
    setText(status, errorMessage(error));
    status.classList.add("is-error");
  } finally {
    toggle(status, true);
    button.disabled = false;
  }
}
