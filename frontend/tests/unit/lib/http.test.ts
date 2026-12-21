import { afterEach, describe, expect, it, vi } from "vitest";
import { copyText } from "../../../src/lib/clipboard";
import { errorMessage } from "../../../src/lib/errors";
import { ApiError, MESSAGES, request, requestJson } from "../../../src/lib/http";

function response(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  } as unknown as Response;
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("http helpers", () => {
  it("requests JSON with Accept header and parses the body", async () => {
    const fetchMock = vi.fn().mockResolvedValue(response({ ok: true }));
    vi.stubGlobal("fetch", fetchMock);

    const body = await requestJson("/api/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
    });

    expect(body).toEqual({ ok: true });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/test",
      expect.objectContaining({
        method: "POST",
        headers: { Accept: "application/json", "Content-Type": "application/json" },
      }),
    );
  });

  it("maps unsupported statuses to Russian messages", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({}, 401)));
    await expect(requestJson("/api")).rejects.toMatchObject({
      status: 401,
      message: MESSAGES.unauthorized,
    });

    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({}, 503)));
    await expect(requestJson("/api")).rejects.toMatchObject({
      status: 503,
      message: MESSAGES.disabled,
    });

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(response({ detail: "step run unavailable" }, 503)),
    );
    await expect(requestJson("/api")).rejects.toMatchObject({
      status: 503,
      detail: "step run unavailable",
      message: "step run unavailable",
    });

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(response({ detail: "archive not found" }, 404)),
    );
    await expect(requestJson("/api")).rejects.toMatchObject({
      status: 404,
      message: MESSAGES.archiveGone,
    });

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(response({ detail: "profile not found" }, 404)),
    );
    await expect(requestJson("/api")).rejects.toMatchObject({
      status: 404,
      message: MESSAGES.profileMissing,
    });

    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ detail: "other" }, 404)));
    await expect(requestJson("/api")).rejects.toMatchObject({
      status: 404,
      message: MESSAGES.notFound,
    });

    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({}, 409)));
    await expect(requestJson("/api")).rejects.toMatchObject({
      status: 409,
      message: MESSAGES.busy,
    });

    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ detail: "bad field" }, 422)));
    await expect(requestJson("/api")).rejects.toMatchObject({
      status: 422,
      message: "bad field",
    });

    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({}, 422)));
    await expect(requestJson("/api")).rejects.toMatchObject({
      status: 422,
      message: MESSAGES.invalid,
    });

    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ detail: "boom" }, 500)));
    await expect(requestJson("/api")).rejects.toMatchObject({
      status: 500,
      detail: "boom",
      message: "boom",
    });

    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({}, 500)));
    await expect(requestJson("/api")).rejects.toMatchObject({
      status: 500,
      message: "Сервер вернул ошибку (код 500).",
    });
  });

  it("handles non-JSON error bodies and invalid success JSON", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: false,
        status: 400,
        json: async () => {
          throw new SyntaxError("bad");
        },
      }),
    );
    await expect(requestJson("/api")).rejects.toMatchObject({ status: 400 });

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => {
          throw new SyntaxError("bad");
        },
      }),
    );
    await expect(requestJson("/api")).rejects.toMatchObject({
      status: 200,
      message: MESSAGES.badResponse,
    });
  });

  it("maps network failures and aborts", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("network")));
    await expect(request("/api")).rejects.toMatchObject({ message: MESSAGES.offline });

    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new DOMException("aborted", "AbortError")));
    await expect(request("/api")).rejects.toMatchObject({ message: MESSAGES.timeout });

    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new ApiError("existing", 418)));
    await expect(request("/api")).rejects.toMatchObject({ message: "existing", status: 418 });
  });

  it("aborts a slow request by timeout", async () => {
    vi.useFakeTimers();
    vi.stubGlobal(
      "fetch",
      vi.fn((_url: string, init?: RequestInit) => {
        return new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => {
            reject(new DOMException("aborted", "AbortError"));
          });
        });
      }),
    );

    const pending = requestJson("/api", {}, 50);
    const assertion = expect(pending).rejects.toMatchObject({ message: MESSAGES.timeout });
    await vi.advanceTimersByTimeAsync(50);
    await assertion;
  });

  it("copies text with an honest fallback result", async () => {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined) },
    });
    expect(await copyText("hello")).toBe(true);
    expect(navigator.clipboard.writeText).toHaveBeenCalledWith("hello");

    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: vi.fn().mockRejectedValue(new Error("denied")),
      },
    });
    expect(await copyText("hello")).toBe(false);

    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: undefined,
    });
    expect(await copyText("hello")).toBe(false);
  });

  it("turns thrown values into message text", () => {
    expect(errorMessage(new Error("boom"))).toBe("boom");
    expect(errorMessage("raw")).toBe("raw");
  });
});
