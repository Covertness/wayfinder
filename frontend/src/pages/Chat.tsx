import { useEffect, useRef, useState, type FormEvent } from "react";
import axios from "axios";
import { Send } from "lucide-react";
import { customAxios } from "@/api/axios";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import SideBarLayout from "@/layouts/SideBarLayout";

type QueryResult = {
  query: Record<string, unknown>;
  rows: Record<string, unknown>[];
  truncated: boolean;
};

type GeocodeResult = {
  coordinates: unknown;
  address?: string;
  provider?: string;
  error?: string;
};

type Message = {
  role: "user" | "assistant";
  content: string;
  queries?: QueryResult[];
  geocodes?: GeocodeResult[];
};

type ChatResponse = { answer: string; queries: QueryResult[]; geocodes: GeocodeResult[] };
type ChatJob = {
  id: string;
  status: "queued" | "running" | "completed" | "failed" | "expired";
  result?: ChatResponse;
  error?: string;
};

function waitForPoll(signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const timer = window.setTimeout(() => {
      signal.removeEventListener("abort", cancel);
      resolve();
    }, 2000);
    function cancel() {
      window.clearTimeout(timer);
      reject(new DOMException("Polling cancelled", "AbortError"));
    }
    if (signal.aborted) cancel();
    else signal.addEventListener("abort", cancel, { once: true });
  });
}

function displayValue(value: unknown): string {
  if (value === null || value === undefined) return "—";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

export default function Chat() {
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [jobStatus, setJobStatus] = useState<"queued" | "running">("queued");
  const controller = useRef<AbortController | null>(null);

  useEffect(() => () => controller.current?.abort(), []);

  async function submit(event: FormEvent) {
    event.preventDefault();
    const text = input.trim();
    if (!text || loading) return;
    const next: Message[] = [...messages, { role: "user", content: text }];
    setMessages(next);
    setInput("");
    setError("");
    setLoading(true);
    setJobStatus("queued");
    const abort = new AbortController();
    controller.current = abort;
    try {
      const { data: submitted } = await customAxios.post<ChatJob>(
        "/wayfinder/chat/",
        { messages: next.slice(-12).map(({ role, content }) => ({ role, content: content.slice(0, 4000) })) },
        { signal: abort.signal }
      );
      for (;;) {
        await waitForPoll(abort.signal);
        let job: ChatJob;
        try {
          const response = await customAxios.get<ChatJob>(
            `/wayfinder/chat/${submitted.id}/`, { signal: abort.signal }
          );
          job = response.data;
        } catch (err) {
          if (abort.signal.aborted || !axios.isAxiosError(err) ||
              (err.response && err.response.status < 500)) throw err;
          setError("Unable to check the request status. Retrying…");
          continue;
        }
        setError("");
        if (job.status === "queued" || job.status === "running") {
          setJobStatus(job.status);
          continue;
        }
        if (job.status === "completed" && job.result) {
          const data = job.result;
          setMessages([...next, { role: "assistant", content: data.answer, queries: data.queries, geocodes: data.geocodes }]);
          break;
        }
        throw new Error(job.error || "Chat request failed or returned an invalid result.");
      }
    } catch (err) {
      if (!abort.signal.aborted) {
        const detail = axios.isAxiosError<{ detail?: string }>(err) ? err.response?.data?.detail : undefined;
        setError(detail || (err instanceof Error && !axios.isAxiosError(err) ? err.message : "Unable to complete the query. Please try again."));
        setMessages(messages);
        setInput(text);
      }
    } finally {
      if (!abort.signal.aborted) setLoading(false);
      if (controller.current === abort) controller.current = null;
    }
  }

  return (
    <SideBarLayout title="Chat">
      <div className="mx-auto flex h-full w-full max-w-4xl flex-col gap-4 p-4">
        <p className="text-sm text-muted-foreground">
          Ask about your location and visit history. Your questions and query results,
          including potentially precise locations, are sent to the configured model provider
          and may be recorded in server logs. If Tencent Maps reverse geocoding is configured,
          coordinates may also be sent to Tencent to find place names.
        </p>
        <div className="flex-1 space-y-4 overflow-y-auto" aria-live="polite">
          {messages.length === 0 && (
            <p className="text-sm text-muted-foreground">
              Try asking: “How many visits did I make last week?”
            </p>
          )}
          {messages.map((message, index) => (
            <div key={index} className={`rounded-lg border p-4 ${message.role === "user" ? "ml-8 bg-muted" : "mr-8"}`}>
              <p className="mb-2 text-sm font-semibold">{message.role === "user" ? "You" : "Assistant"}</p>
              <p className="whitespace-pre-wrap break-words text-sm">{message.content}</p>
              {message.geocodes?.some((result) => result.provider === "Tencent Maps") && (
                <p className="mt-2 text-sm font-medium">Place data: Tencent Maps</p>
              )}
              {message.queries?.map((result, queryIndex) => (
                <details key={queryIndex} className="mt-3 text-sm">
                  <summary className="cursor-pointer">Query {queryIndex + 1} ({result.rows.length} rows{result.truncated ? ", truncated" : ""})</summary>
                  <pre className="mt-2 overflow-auto rounded bg-muted p-2 text-xs">{JSON.stringify(result.query, null, 2)}</pre>
                  {result.rows.length > 0 && (
                    <div className="mt-2 overflow-auto">
                      <table className="w-full text-left text-xs">
                        <thead><tr>{Object.keys(result.rows[0]).map((key) => <th className="p-2" key={key}>{key}</th>)}</tr></thead>
                        <tbody>{result.rows.map((row, rowIndex) => (
                          <tr className="border-t" key={rowIndex}>
                            {Object.keys(result.rows[0]).map((key) => <td className="p-2" key={key}>{displayValue(row[key])}</td>)}
                          </tr>
                        ))}</tbody>
                      </table>
                    </div>
                  )}
                </details>
              ))}
              {message.geocodes?.map((result, index) => (
                <details key={index} className="mt-3 text-sm">
                  <summary className="cursor-pointer">Place lookup {index + 1}{result.error ? " (failed)" : ""}</summary>
                  <p className="mt-2 break-words">{displayValue(result.coordinates)}</p>
                  <p className="mt-1 break-words">{result.error || result.address}</p>
                  {result.provider && <p className="text-muted-foreground">Source: {result.provider}</p>}
                </details>
              ))}
            </div>
          ))}
          {loading && <p className="text-sm text-muted-foreground" role="status">{jobStatus === "queued" ? "Waiting for a chat worker…" : "Thinking and querying data…"}</p>}
        </div>
        {error && <p className="text-sm text-destructive" role="alert">{error}</p>}
        <form onSubmit={submit} className="flex items-end gap-2">
          <Textarea
            aria-label="Your question"
            placeholder="Ask a question about your data"
            value={input}
            maxLength={4000}
            onChange={(event) => setInput(event.target.value)}
            disabled={loading}
          />
          <Button type="submit" disabled={loading || !input.trim()}>
            <Send /> Send
          </Button>
        </form>
      </div>
    </SideBarLayout>
  );
}
