// CSA-28: read a streaming chat endpoint (Server-Sent Events over fetch + ReadableStream; EventSource is GET-only).
// The backend sends `delta` {text} while the LLM writes the reply, then `final` (the same JSON as the non-streaming
// endpoint) or `error` {detail, status}. On a stream that cannot start, or fails before any text was shown, the same
// body is posted to the non-streaming endpoint instead, so the customer always gets an answer.

export type StreamChatResult<T> =
  | { kind: "final"; data: T }
  // A status the caller handles itself, as it did before streaming (400: the session expired).
  | { kind: "http"; status: number }
  // The stream broke after the reply started to show (or ended without `final`). Not resent: the backend may have
  // saved the turn already.
  | { kind: "error"; detail: string };

export interface SseEvent {
  event: string;
  data: string;
}

// Statuses the stream endpoint returns before streaming (its pre-checks): the same answer the old endpoint would give.
const CALLER_STATUSES = new Set([400, 401, 403]);

// Split complete events off the front of `buffer`; `rest` is an unfinished event to keep for the next read.
export function parseSseEvents(buffer: string): { events: SseEvent[]; rest: string } {
  const blocks = buffer.replace(/\r\n?/g, "\n").split("\n\n");
  const rest = blocks.pop() ?? "";
  const events: SseEvent[] = [];
  for (const block of blocks) {
    let event = "message";
    const data: string[] = [];
    for (const line of block.split("\n")) {
      if (line.startsWith(":")) continue; // comment
      const colon = line.indexOf(":");
      const field = colon === -1 ? line : line.slice(0, colon);
      const value = colon === -1 ? "" : line.slice(colon + 1).replace(/^ /, "");
      if (field === "event") event = value;
      else if (field === "data") data.push(value);
    }
    if (data.length) events.push({ event, data: data.join("\n") });
  }
  return { events, rest };
}

async function postJson<T>(url: string, body: unknown): Promise<StreamChatResult<T>> {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) return { kind: "http", status: res.status };
  return { kind: "final", data: (await res.json()) as T };
}

export async function streamChat<T>({
  url,
  fallbackUrl,
  body,
  onDelta,
}: {
  url: string;
  fallbackUrl: string;
  body: unknown;
  onDelta: (text: string) => void;
}): Promise<StreamChatResult<T>> {
  const fallback = () => postJson<T>(fallbackUrl, body);

  let res: Response;
  try {
    res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify(body),
    });
  } catch {
    return fallback();
  }
  if (CALLER_STATUSES.has(res.status)) return { kind: "http", status: res.status };
  if (!res.ok || !res.body || !res.headers.get("content-type")?.includes("text/event-stream")) {
    return fallback();
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let sawDelta = false;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      const parsed = parseSseEvents(done ? buffer + "\n\n" : buffer);
      buffer = parsed.rest;
      for (const { event, data } of parsed.events) {
        const payload = JSON.parse(data);
        if (event === "delta") {
          sawDelta = true;
          onDelta(payload.text);
        } else if (event === "final") {
          void reader.cancel();
          return { kind: "final", data: payload as T };
        } else if (event === "error") {
          void reader.cancel();
          if (sawDelta) return { kind: "error", detail: payload.detail };
          // Nothing shown yet: answer the way the old endpoint does (400 as a status, anything else retried there).
          return payload.status === 400 ? { kind: "http", status: 400 } : fallback();
        }
      }
      if (done) break;
    }
  } catch {
    // the connection broke mid-stream
  }
  return { kind: "error", detail: "The reply was interrupted." };
}
