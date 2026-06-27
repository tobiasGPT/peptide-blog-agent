// embed-posts — admin/ingest Edge Function.
//
// Chunks each blog_posts row and stores Voyage embeddings in post_chunks.
// Admin-only: caller must present the project's SERVICE_ROLE key as a Bearer
// token (the daily agent has it; you have it for backfill).
//
// Secrets required (set via `supabase secrets set` or the dashboard):
//   VOYAGE_API_KEY        — your Voyage AI key
// Auto-provided by Supabase: SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY
//
// Invoke (backfill everything):
//   curl -X POST "$SUPABASE_URL/functions/v1/embed-posts" \
//     -H "Authorization: Bearer $SERVICE_ROLE_KEY" -H "content-type: application/json" \
//     -d '{"force": true}'
// Body options: {"post_id":"<uuid>"} to embed one post, {"force":true} to re-embed
// posts that already have chunks (default skips them).

import { createClient } from "jsr:@supabase/supabase-js@2";

const SUPABASE_URL = Deno.env.get("SUPABASE_URL")!;
const SERVICE_KEY = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!;
const VOYAGE_API_KEY = Deno.env.get("VOYAGE_API_KEY");

const EMBED_MODEL = "voyage-3.5";
const EMBED_DIM = 1024;
const MAX_CHARS = 3200; // ~800 tokens/chunk
const OVERLAP = 300;
const BATCH = 32;

function chunkPost(content: string): string[] {
  const clean = (content ?? "").trim();
  if (!clean) return [];
  const paras = clean.split(/\n{2,}/).map((p) => p.trim()).filter(Boolean);
  const packed: string[] = [];
  let buf = "";
  for (const p of paras) {
    if (buf && buf.length + p.length + 2 > MAX_CHARS) {
      packed.push(buf);
      buf = buf.length > OVERLAP ? buf.slice(buf.length - OVERLAP) + "\n\n" + p : p;
    } else {
      buf = buf ? buf + "\n\n" + p : p;
    }
  }
  if (buf) packed.push(buf);
  // hard-split any pathologically long single paragraph
  const out: string[] = [];
  for (const c of packed) {
    if (c.length <= MAX_CHARS * 1.5) { out.push(c); continue; }
    for (let i = 0; i < c.length; i += MAX_CHARS) out.push(c.slice(i, i + MAX_CHARS));
  }
  return out;
}

async function voyageEmbed(texts: string[], inputType: "document" | "query"): Promise<number[][]> {
  const res = await fetch("https://api.voyageai.com/v1/embeddings", {
    method: "POST",
    headers: { "Authorization": `Bearer ${VOYAGE_API_KEY}`, "content-type": "application/json" },
    body: JSON.stringify({ input: texts, model: EMBED_MODEL, input_type: inputType, output_dimension: EMBED_DIM }),
  });
  if (!res.ok) throw new Error(`Voyage ${res.status}: ${await res.text()}`);
  const json = await res.json();
  return json.data.sort((a: any, b: any) => a.index - b.index).map((d: any) => d.embedding);
}

// Authorize on an exact service-role key match ONLY. We deliberately do not
// decode-and-trust the JWT role claim: a base64 decode without signature
// verification is a full auth bypass (forge an unsigned {"role":"service_role"}
// token) the instant this function is ever deployed without verify_jwt — and
// that flag lives outside the repo. The sole legitimate caller (main.py
// embed_post) sends the service-role key verbatim, so exact match is sufficient.
// verify_jwt is also pinned in supabase/config.toml as defense in depth.
function isServiceRole(req: Request): boolean {
  const token = (req.headers.get("Authorization") ?? "").replace(/^Bearer\s+/i, "");
  return Boolean(SERVICE_KEY) && token === SERVICE_KEY;
}

Deno.serve(async (req) => {
  try {
    if (!isServiceRole(req)) {
      return Response.json({ error: "unauthorized (service-role key required)" }, { status: 401 });
    }
    if (!VOYAGE_API_KEY) {
      return Response.json({ error: "VOYAGE_API_KEY secret not set" }, { status: 500 });
    }

    const body = await req.json().catch(() => ({}));
    const force = body.force === true;
    const onlyPostId: string | undefined = body.post_id;

    const supabase = createClient(SUPABASE_URL, SERVICE_KEY);
    let query = supabase.from("blog_posts").select("id,title,content");
    if (onlyPostId) query = query.eq("id", onlyPostId);
    const { data: posts, error } = await query;
    if (error) throw error;

    let embedded = 0, skipped = 0, chunksTotal = 0;
    for (const post of posts ?? []) {
      if (!force) {
        const { count } = await supabase
          .from("post_chunks").select("id", { count: "exact", head: true })
          .eq("post_id", post.id);
        if ((count ?? 0) > 0) { skipped++; continue; }
      }
      const chunks = chunkPost(post.content ?? "");
      if (chunks.length === 0) { skipped++; continue; }

      const embeddings: number[][] = [];
      for (let i = 0; i < chunks.length; i += BATCH) {
        embeddings.push(...await voyageEmbed(chunks.slice(i, i + BATCH), "document"));
      }

      await supabase.from("post_chunks").delete().eq("post_id", post.id);
      const rows = chunks.map((content, idx) => ({
        post_id: post.id, chunk_index: idx, content, embedding: embeddings[idx],
      }));
      const { error: insErr } = await supabase.from("post_chunks").insert(rows);
      if (insErr) throw insErr;
      embedded++; chunksTotal += chunks.length;
    }

    return Response.json({ ok: true, posts: posts?.length ?? 0, embedded, skipped, chunks: chunksTotal });
  } catch (e) {
    return Response.json({ error: String((e as Error)?.message ?? e) }, { status: 500 });
  }
});
