/** Single toast line with the 2.2s timeout of the approved mockup. */

const TOAST_MS = 2200;

export interface ToastView {
  show: (message: string) => void;
}

/** Create the toast controller around the existing ``#toast`` element. */
export function createToast(node: HTMLElement): ToastView {
  let timer = 0;

  function show(message: string): void {
    node.textContent = message;
    node.classList.add("show");
    if (timer !== 0) {
      window.clearTimeout(timer);
    }
    timer = window.setTimeout(() => {
      node.classList.remove("show");
      timer = 0;
    }, TOAST_MS);
  }

  return { show };
}
