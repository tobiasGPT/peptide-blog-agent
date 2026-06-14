-- RAG over published posts: pgvector chunk store + cosine search.
-- Applied to the shared Supabase project (lgjtjsdelqafseakofxo).
-- Embeddings: Voyage voyage-3.5 (1024-dim). Query path: supabase/functions/ask.

create extension if not exists vector with schema extensions;

create table if not exists post_chunks (
  id          uuid primary key default gen_random_uuid(),
  post_id     uuid not null references blog_posts(id) on delete cascade,
  chunk_index int  not null,
  content     text not null,
  embedding   vector(1024),
  created_at  timestamptz not null default now(),
  unique (post_id, chunk_index)
);

create index if not exists post_chunks_post_id_idx on post_chunks(post_id);
create index if not exists post_chunks_embedding_idx
  on post_chunks using hnsw (embedding vector_cosine_ops);

-- Service-role-only (edge functions use the service key, which bypasses RLS).
alter table post_chunks enable row level security;

create or replace function match_post_chunks(
  query_embedding vector(1024),
  match_count     int   default 8,
  min_similarity  float default 0.0
)
returns table (id uuid, post_id uuid, content text, similarity float, title text, slug text)
language sql stable
as $$
  select pc.id, pc.post_id, pc.content,
         1 - (pc.embedding <=> query_embedding) as similarity,
         bp.title, bp.slug
  from post_chunks pc
  join blog_posts bp on bp.id = pc.post_id
  where pc.embedding is not null
    and 1 - (pc.embedding <=> query_embedding) >= min_similarity
  order by pc.embedding <=> query_embedding
  limit match_count;
$$;
