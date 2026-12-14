import { describe, it, expect, vi, beforeEach } from "vitest";
import { parseSseEvents, streamChat } from "./stream-chat";
import { jsonResponse, sseEvent, sseResponse } from "./test-utils";

const URLS = { url: "/api/x/stream", fallbackUrl: "/api/x", body: { thread_id: "t1" } };

function run(stream: () => Promise<Response>, fallback?: () => Promise<Response>) {
  const deltas: string[] = [];
  const fetchMock = vi.fn((url: string) => (url === URLS.url ? stream() : fallback!()));
  vi.stubGlobal("fetch", fetchMock);
  return { deltas, fetchMock, result: streamChat({ ...URLS, onDelta: (t) => deltas.push(t) }) };
}

beforeEach(() => vi.restoreAllMocks());

describe("parseSseEvents", () => {
  it("keeps an unfinished event, handles CRLF, comments and multi-line data", () => {
    const { events, rest } = parseSseEvents(': ping\r\n\r\nevent: delta\r\ndata: {"a":\ndata: 1}\n\nevent: fi');
    expect(events).toEqual([{ event: "delta", data: '{"a":\n1}' }]);
    expect(rest).toBe("event: fi");
  });
});

describe("streamChat", () => {
  it("passes deltas split anywhere (even mid UTF-8) and returns final", async () => {
    const all = sseEvent("delta", { text: "café " }) + sseEvent("delta", { text: "ok" }) + sseEvent("final", { response: "café ok" });
    const bytes = new TextEncoder().encode(all);
    const pieces = Array.from(bytes, (b) => b); // one byte at a time
    const body = new ReadableStream<Uint8Array>({
      start(c) {
        pieces.forEach((b) => c.enqueue(new Uint8Array([b])));
        c.close();
      },
    });
    const { deltas, result } = run(() =>
      Promise.resolve(new Response(body, { headers: { "content-type": "text/event-stream" } }))
    );
    expect(await result).toEqual({ kind: "final", data: { response: "café ok" } });
    expect(deltas.join("")).toBe("café ok");
  });

  it("falls back when the stream cannot start", async () => {
    for (const stream of [
      () => Promise.reject(new TypeError("network")),
      () => Promise.resolve(new Response(null, { status: 404 })),
      () => Promise.resolve(new Response(null, { status: 502 })),
      () => Promise.resolve(jsonResponse({ response: "not a stream" })),
    ]) {
      const { result, fetchMock } = run(stream, () => Promise.resolve(jsonResponse({ response: "plain" })));
      expect(await result).toEqual({ kind: "final", data: { response: "plain" } });
      expect(fetchMock).toHaveBeenLastCalledWith(URLS.fallbackUrl, expect.objectContaining({ method: "POST" }));
    }
  });

  it("returns the stream's own 400/401/403 without falling back", async () => {
    const { result, fetchMock } = run(() => Promise.resolve(new Response(null, { status: 400 })));
    expect(await result).toEqual({ kind: "http", status: 400 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("falls back on an error event before any delta, but not after one", async () => {
    const before = run(
      () => Promise.resolve(sseResponse([sseEvent("error", { detail: "x", status: 500 })])),
      () => Promise.resolve(jsonResponse({ response: "plain" }))
    );
    expect(await before.result).toEqual({ kind: "final", data: { response: "plain" } });

    const after = run(() =>
      Promise.resolve(sseResponse([sseEvent("delta", { text: "Hi" }), sseEvent("error", { detail: "x", status: 500 })]))
    );
    expect(await after.result).toEqual({ kind: "error", detail: "x" });
    expect(after.fetchMock).toHaveBeenCalledTimes(1);
  });

  it("maps an error event with status 400 to http 400", async () => {
    const { result } = run(() => Promise.resolve(sseResponse([sseEvent("error", { detail: "gone", status: 400 })])));
    expect(await result).toEqual({ kind: "http", status: 400 });
  });

  it("is an error, not a resend, when the stream ends without final", async () => {
    const { result, fetchMock } = run(() => Promise.resolve(sseResponse([sseEvent("delta", { text: "Hi" })])));
    expect(await result).toEqual({ kind: "error", detail: "The reply was interrupted." });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
