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
  });
  if (!res.ok) throw new Error(`Voyage ${res.status}: ${await res.text()}`);
  const data = await res.json();
  return data.data[0].embedding;
}

const SYSTEM = `You answer questions about peptide research using ONLY the numbered SOURCES provided (passages from a research blog).
Rules:
- Use only information in the SOURCES. Never use outside knowledge or fill gaps from memory.
- Cite inline as [1], [2], … matching the source numbers.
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

    const supabase = createClient(SUPABASE_URL, SERVICE_KEY);

    // Rate limit BEFORE spending Voyage + Anthropic tokens. The anon key ships
    // in the browser, so `ask` is effectively public. ask_rate_check enforces a
    // per-IP cap AND a global cap — the global cap protects the token budget
    // even if a caller spoofs X-Forwarded-For to dodge the per-IP limit.
    const clientIp = (req.headers.get("x-forwarded-for") ?? "").split(",")[0].trim()
      || (req.headers.get("x-real-ip") ?? "").trim();
    try {
      const { data: allowed, error: rlErr } = await supabase.rpc("ask_rate_check", { p_ip: clientIp });
      if (!rlErr && allowed === false) {
        return json({ error: "Rate limit exceeded — please wait a bit before asking again." }, 429);
      }
      // On rlErr we fail open: the match_post_chunks call below also needs the
      // DB, so a genuine outage still surfaces as a 500 rather than silent spend.
    } catch (_e) { /* fail open */ }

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

    return json({ answer, sources });
  } catch (e) {
    return json({ error: String((e as Error)?.message ?? e) }, 500);
  }
});
