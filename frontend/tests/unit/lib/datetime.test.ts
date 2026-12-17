import { afterEach, describe, expect, it, vi } from "vitest";

import {
  expiryTarget,
  formatDateTime,
  formatLeft,
  formatRemaining,
  formatShortDateTime,
} from "../../../src/lib/datetime";

const MOMENT = new Date(2026, 11, 15, 19, 36, 0).getTime();

afterEach(() => {
  vi.useRealTimers();
});

describe("datetime helpers", () => {
  it("formats local date and time like the mockup", () => {
    expect(formatDateTime(MOMENT)).toBe("15.12.2026, 19:36");
    expect(formatShortDateTime(MOMENT)).toBe("15.12, 19:36");
    expect(formatDateTime("not-a-date")).toBe("—");
    expect(formatShortDateTime("not-a-date")).toBe("—");
  });

  it("formats time left with padded minutes", () => {
    expect(formatLeft((3 * 60 + 30) * 60_000)).toBe("через 3 ч 30 мин");
    expect(formatLeft(5 * 60_000)).toBe("через 0 ч 05 мин");
    expect(formatLeft(0)).toBe("истёк");
    expect(formatLeft(-5)).toBe("истёк");
    expect(formatLeft(Number.NaN)).toBe("истёк");
  });

  it("recomputes remaining time from expiry and now", () => {
    const expires = new Date(MOMENT + 90 * 60_000).toISOString();
    expect(formatRemaining(expires, MOMENT)).toBe("через 1 ч 30 мин");
    expect(formatRemaining(MOMENT, MOMENT)).toBe("истёк");
    expect(formatRemaining("bad", MOMENT)).toBe("истёк");

    vi.useFakeTimers();
    vi.setSystemTime(MOMENT);
    expect(formatRemaining(expires)).toBe("через 1 ч 30 мин");
    expect(expiryTarget(expires)).toBe(MOMENT + 90 * 60_000);
    expect(expiryTarget("bad")).toBe(0);
  });
});
