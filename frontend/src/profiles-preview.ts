/** Profile preview box and lightbox: isolated per profile with stale guards. */

import { setText, toggle } from "./dom";

export interface PreviewElements {
  preview: HTMLButtonElement;
  image: HTMLImageElement;
  fallback: HTMLElement;
  lightbox: HTMLDialogElement;
  lightboxTitle: HTMLElement;
  lightboxImage: HTMLImageElement;
  lightboxClose: HTMLButtonElement;
}

export interface PreviewController {
  show: (url: string, profileId: string) => void;
  reset: () => void;
  closeLightbox: () => void;
}

/** Wire the preview button, fallback and modal lightbox once. */
export function createPreview(ui: PreviewElements): PreviewController {
  let token = 0;
  let loaded = false;
  let cleanup: (() => void) | null = null;
  let trigger: HTMLElement | null = null;
  let opened = false;

  function detach(): void {
    cleanup?.();
    cleanup = null;
  }

  function reset(): void {
    token += 1;
    loaded = false;
    detach();
    ui.image.removeAttribute("src");
    ui.image.alt = "";
    toggle(ui.image, false);
    toggle(ui.fallback, true);
    setText(ui.fallback, "Нет превью");
    ui.preview.disabled = true;
    ui.preview.setAttribute("aria-label", "Открыть превью профиля");
    ui.lightboxImage.removeAttribute("src");
    ui.lightboxImage.alt = "";
  }

  function show(url: string, profileId: string): void {
    reset();
    if (url === "") {
      return;
    }
    const current = token;
    const image = ui.image;
    const onLoad = (): void => {
      if (current !== token) {
        return;
      }
      detach();
      loaded = true;
      ui.preview.disabled = false;
      toggle(ui.fallback, false);
      toggle(ui.image, true);
    };
    const onError = (): void => {
      if (current !== token) {
        return;
      }
      detach();
      token += 1;
      loaded = false;
      image.removeAttribute("src");
      toggle(image, false);
      toggle(ui.fallback, true);
      setText(ui.fallback, "Нет превью");
      ui.preview.disabled = true;
    };
    cleanup = () => {
      image.removeEventListener("load", onLoad);
      image.removeEventListener("error", onError);
    };
    ui.preview.setAttribute("aria-label", `Открыть превью профиля ${profileId}`);
    image.alt = `Превью профиля ${profileId}`;
    image.addEventListener("load", onLoad);
    image.addEventListener("error", onError);
    image.src = url;
  }

  function open(): void {
    const src = ui.image.getAttribute("src");
    if (!loaded || ui.image.hidden || !src) {
      return;
    }
    const profileId = ui.image.alt.replace("Превью профиля ", "");
    trigger = ui.preview;
    setText(ui.lightboxTitle, `Превью ${profileId}`);
    ui.lightboxImage.src = src;
    ui.lightboxImage.alt = ui.image.alt;
    if (typeof ui.lightbox.showModal === "function") {
      ui.lightbox.showModal();
    } else {
      ui.lightbox.setAttribute("open", "");
    }
    opened = true;
    document.addEventListener("keydown", onKeydown);
    ui.lightboxClose.focus();
  }

  function closeLightbox(): void {
    if (!opened) {
      return;
    }
    opened = false;
    document.removeEventListener("keydown", onKeydown);
    if (typeof ui.lightbox.close === "function") {
      ui.lightbox.close();
    }
    ui.lightbox.removeAttribute("open");
    const previous = trigger;
    trigger = null;
    previous?.focus();
  }

  function onKeydown(event: KeyboardEvent): void {
    if (event.key === "Escape") {
      event.preventDefault();
      closeLightbox();
    }
  }

  ui.preview.addEventListener("click", open);
  ui.lightboxClose.addEventListener("click", closeLightbox);
  ui.lightbox.addEventListener("click", (event) => {
    if (event.target === ui.lightbox) {
      closeLightbox();
    }
  });
  ui.lightbox.addEventListener("cancel", (event) => {
    event.preventDefault();
    closeLightbox();
  });

  return { show, reset, closeLightbox };
}
