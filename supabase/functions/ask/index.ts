// ask — public Q&A Edge Function (RAG over published posts).
//
// Embeds the user's question (Voyage), retrieves the most relevant post
// passages (pgvector via match_post_chunks), and has Claude answer ONLY from
// those passages, with citations. Refuses when the corpus doesn't cover it.
//
// Secrets required: VOYAGE_API_KEY, ANTHROPIC_API_KEY
// Auto-provided by Supabase: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY
//
// The site calls it (supabase-js sends the anon JWT automatically):
//   const { data } = await supabase.functions.invoke("ask", { body: { question } })
//   // data => { answer: string, sources: [{title, slug, similarity}] }

import { createClient } from "jsr:@supabase/supabase-js@2";

const SUPABASE_URL = Deno.env.get("SUPABASE_URL")!;
const SERVICE_KEY = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!;
const VOYAGE_API_KEY = Deno.env.get("VOYAGE_API_KEY");
const ANTHROPIC_API_KEY = Deno.env.get("ANTHROPIC_API_KEY");

const EMBED_MODEL = "voyage-3.5";
const EMBED_DIM = 1024;
const ANSWER_MODEL = "claude-sonnet-4-6";
const TOP_K = 8;
const MIN_SIMILARITY = 0.4;
// Cap each upstream call so a hung provider can't pin a worker for the platform's
// full hard limit (and rack up wall-time). AbortSignal.timeout is native in Deno.
const VOYAGE_TIMEOUT_MS = 20_000;
const ANTHROPIC_TIMEOUT_MS = 45_000;

const CORS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};

function json(obj: unknown, status = 200): Response {
  return new Response(JSON.stringify(obj), { status, headers: { ...CORS, "content-type": "application/json" } });
}

async function voyageEmbed(text: string): Promise<number[]> {
  const res = await fetch("https://api.voyageai.com/v1/embeddings", {
    method: "POST",
    headers: { "Authorization": `Bearer ${VOYAGE_API_KEY}`, "content-type": "application/json" },
    body: JSON.stringify({ input: [text], model: EMBED_MODEL, input_type: "query", output_dimension: EMBED_DIM }),
    signal: AbortSignal.timeout(VOYAGE_TIMEOUT_MS),
  });
  if (!res.ok) throw new Error(`Voyage ${res.status}: ${await res.text()}`);
  const data = await res.json();
  return data.data[0].embedding;
}

const SYSTEM = `You answer questions about peptide research using ONLY the numbered SOURCES provided (passages from a research blog).
Rules:
- Use only information in the SOURCES. Never use outside knowledge or fill gaps from memory.
- Cite inline as [1], [2], … matching the source numbers. Do NOT add a references or footnotes section, and never output a line of the form "[n]: ...".
- If the SOURCES do not answer the question, say so plainly — do not guess.
- This is a research summary, not medical advice. Do not give dosing, protocols, or personal medical recommendations; if asked, say that is outside what these research summaries cover.
- Be concise and specific; lead with the answer.`;

Deno.serve(async (req) => {
  if (req.method === "OPTIONS") return new Response("ok", { headers: CORS });
  try {
    if (!VOYAGE_API_KEY || !ANTHROPIC_API_KEY) {
      return json({ error: "server missing VOYAGE_API_KEY or ANTHROPIC_API_KEY secret" }, 500);
    }
    const { question } = await req.json().catch(() => ({}));
    if (!question || typeof question !== "string" || question.trim().length < 3 || question.length > 1000) {
      return json({ error: "provide a 'question' string between 3 and 1000 characters" }, 400);
    }
    // .length is UTF-16 code units; also bound raw bytes so multibyte scripts
    // can't smuggle ~3x the intended size into the embed + prompt.
    if (new TextEncoder().encode(question).length > 4000) {
      return json({ error: "question is too long" }, 400);
    }

    const supabase = createClient(SUPABASE_URL, SERVICE_KEY);

    // Real client IP for the per-IP limit. cf-connecting-ip is set by the edge
    // and is NOT client-settable; otherwise use the LAST x-forwarded-for hop
    // (the gateway appends the real IP, so the FIRST token is attacker-spoofed).
    // If none, a random id keeps header-less callers in separate buckets (the
    // global cap still governs them) instead of one shared "unknown".
    const xff = (req.headers.get("x-forwarded-for") ?? "").split(",").map((s) => s.trim()).filter(Boolean);
    const clientIp = (req.headers.get("cf-connecting-ip") ?? "").trim()
      || (xff.length ? xff[xff.length - 1] : "")
      || (req.headers.get("x-real-ip") ?? "").trim()
      || crypto.randomUUID();

    // Rate limit BEFORE spending Voyage + Anthropic tokens. Fail CLOSED: if the
    // limiter's verdict is unknown we refuse the expensive downstream calls
    // rather than silently disabling the cap (an attacker could otherwise error
    // the limiter to flip the endpoint into unmetered spend).
    try {
      const { data: allowed, error: rlErr } = await supabase.rpc("ask_rate_check", { p_ip: clientIp });
      if (rlErr || allowed === false) {
        return rlErr
          ? json({ error: "Rate limiter temporarily unavailable — please try again shortly." }, 503)
          : json({ error: "Rate limit exceeded — please wait a bit before asking again." }, 429);
      }
    } catch (_e) {
      return json({ error: "Rate limiter temporarily unavailable — please try again shortly." }, 503);
    }

    const queryEmbedding = await voyageEmbed(question);

    const { data: matches, error } = await supabase.rpc("match_post_chunks", {
      query_embedding: queryEmbedding,
      match_count: TOP_K,
      min_similarity: MIN_SIMILARITY,
    });
    if (error) throw error;

    if (!matches || matches.length === 0) {
      return json({ answer: "I don't have any published research covering that yet.", sources: [] });
    }

    const context = matches
      .map((m: any, i: number) => `[${i + 1}] (from "${m.title}")\n${m.content}`)
      .join("\n\n---\n\n");

    const aRes = await fetch("https://api.anthropic.com/v1/messages", {
      method: "POST",
      headers: {
        "x-api-key": ANTHROPIC_API_KEY,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
      },
      body: JSON.stringify({
        model: ANSWER_MODEL,
        max_tokens: 1024,
        system: SYSTEM,
        messages: [{ role: "user", content: `SOURCES:\n${context}\n\nQUESTION: ${question}` }],
      }),
      signal: AbortSignal.timeout(ANTHROPIC_TIMEOUT_MS),
    });
    if (!aRes.ok) throw new Error(`Anthropic ${aRes.status}: ${await aRes.text()}`);
    const aJson = await aRes.json();
    const answer = (aJson.content ?? [])
      .filter((b: any) => b.type === "text").map((b: any) => b.text).join("").trim();

    // de-dupe cited posts for the source list
    const seen = new Set<string>();
    const sources: Array<{ title: string; slug: string; similarity: number }> = [];
    for (const m of matches as any[]) {
      if (seen.has(m.post_id)) continue;
      seen.add(m.post_id);
      sources.push({ title: m.title, slug: m.slug, similarity: Math.round(m.similarity * 1000) / 1000 });
    }

    if (!answer) {
      // Anthropic returned no text but we have real matches — keep the sources
      // and a clear message instead of letting the UI fall back to the
      // "no research" string above a populated source list.
      return json({ answer: "I found related research but couldn't summarize it — see the sources below.", sources });
    }

    return json({ answer, sources });
  } catch (e) {
    // Log the real detail server-side (visible in `supabase functions logs ask`)
    // but NEVER return it: the thrown messages embed upstream response bodies
    // (Voyage/Anthropic/Postgres) that can leak internals to any public caller.
    const isTimeout = (e as Error)?.name === "TimeoutError";
    console.error("ask failed:", String((e as Error)?.stack ?? (e as Error)?.message ?? e));
    return isTimeout
      ? json({ error: "The request timed out. Please try again." }, 504)
      : json({ error: "Something went wrong answering that. Please try again." }, 500);
  }
});
