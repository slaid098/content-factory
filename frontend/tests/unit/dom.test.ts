import { afterEach, describe, expect, it, vi } from "vitest";

import { byId, el, pad2, setHidden, setText } from "../../src/dom";
import { createToast } from "../../src/toast";

afterEach(() => {
  vi.useRealTimers();
});

describe("DOM helpers", () => {
  it("builds elements from text, finds by id and toggles state", () => {
    const node = el("div", "panel", "Текст");
    document.body.append(node);
    node.id = "sample";

    expect(node.className).toBe("panel");
    expect(node.textContent).toBe("Текст");
    expect(byId("sample")).toBe(node);
    expect(() => byId("missing")).toThrow("Не найден элемент #missing");

    setHidden(node, true);
    expect(node.classList.contains("hidden")).toBe(true);
    setHidden(node, false);
    expect(node.classList.contains("hidden")).toBe(false);
    setText(node, "Другой");
    expect(node.textContent).toBe("Другой");
    expect(pad2(3)).toBe("03");
    expect(pad2(12)).toBe("12");
    node.remove();
  });

  it("shows a toast for 2.2 seconds and resets the timer", () => {
    vi.useFakeTimers();
    const node = document.createElement("div");
    const toast = createToast(node);

    toast.show("Первое");
    expect(node.textContent).toBe("Первое");
    expect(node.classList.contains("show")).toBe(true);

    vi.advanceTimersByTime(1000);
    toast.show("Второе");
    vi.advanceTimersByTime(1500);
    expect(node.classList.contains("show")).toBe(true);
    vi.advanceTimersByTime(700);
    expect(node.classList.contains("show")).toBe(false);
    expect(node.textContent).toBe("Второе");
  });
});
