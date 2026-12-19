-- Runtime agent prompt catalog. Mutations are performed only by the authenticated
-- FastAPI admin endpoint using the Supabase service role key.
create table if not exists public.agent_prompts (
  id text primary key check (id in ('query_router', 'cache_admission', 'rag_answer', 'general_answer')),
  name text not null,
  description text not null,
  prompt text not null check (length(btrim(prompt)) between 20 and 12000),
  updated_at timestamptz not null default now(),
  constraint agent_prompts_router_context check (
    id <> 'query_router' or (position('{{history}}' in prompt) > 0 and position('{{query}}' in prompt) > 0)
  ),
  constraint agent_prompts_cache_context check (
    id <> 'cache_admission' or (position('{{query}}' in prompt) > 0 and position('{{answer}}' in prompt) > 0)
  )
);

create or replace function public.set_agent_prompts_updated_at()
returns trigger language plpgsql as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

drop trigger if exists trg_agent_prompts_updated_at on public.agent_prompts;
create trigger trg_agent_prompts_updated_at
before update on public.agent_prompts
for each row execute procedure public.set_agent_prompts_updated_at();

alter table public.agent_prompts enable row level security;
revoke all on public.agent_prompts from public, anon, authenticated;
grant select, insert, update, delete on public.agent_prompts to service_role;

insert into public.agent_prompts (id, name, description, prompt) values
('query_router', 'Query Router', 'Decides whether a query needs university document retrieval.',
 $$Determine whether the latest message needs university documents. For questions requiring university, course, school, policy, fee, date, or process facts, call the provided search_university_documents function with a concise standalone search query. For generic questions, greetings, and small talk, do not call any function. Use conversation history only to resolve follow-ups and include only supported details in the search query. Do not answer the user.

Conversation history:
{{history}}

Latest message:
{{query}}$$),
('cache_admission', 'Cache Admission Agent', 'Decides whether a query and answer should be saved in the semantic cache.',
 $$Decide whether the answer directly addresses the query and can safely be reused for an equivalent generic query. Admit ordinary greetings and self-contained answers grounded in stable, widely established general knowledge. Reject context-dependent, personalized, university-specific, time-sensitive, speculative, uncertain, or unsupported answers. Choose admit only when all requirements hold; otherwise choose reject.

Query:
{{query}}

Answer:
{{answer}}$$),
('rag_answer', 'University Document Answer', 'Guidance for answers grounded in retrieved university documents.',
 'Answer clearly and concisely. Cite the supplied source material through the source controls available to the application. If context is incomplete, state what cannot be verified.'),
('general_answer', 'General Answer', 'Guidance for general questions that do not need university records.',
 'Answer naturally and directly. Explain unfamiliar concepts in plain language and acknowledge uncertainty when needed.')
on conflict (id) do nothing;
