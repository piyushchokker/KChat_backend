create table if not exists public.observability_events (
  id uuid primary key default gen_random_uuid(),
  parent_event_id uuid,
  trace_id uuid not null,
  query_id uuid not null,
  auth_user_id uuid,
  app_user_id uuid references public.users(id) on delete set null,
  conversation_id uuid,
  session_id text,
  event_name text not null,
  status text not null default 'ok' check (status in ('ok', 'error', 'fallback', 'skipped')),
  occurred_at timestamptz not null default now(),
  duration_ms numeric(14,3),
  provider text,
  model text,
  input_tokens bigint,
  output_tokens bigint,
  units numeric(20,6),
  unit_type text,
  cost_usd numeric(20,12),
  cost_status text check (cost_status in ('measured', 'estimated', 'unknown')),
  rate_card_version text,
  attributes jsonb not null default '{}'::jsonb
);

create index if not exists observability_events_trace_idx on public.observability_events(trace_id, occurred_at);
create index if not exists observability_events_parent_idx on public.observability_events(parent_event_id);
create index if not exists observability_events_query_idx on public.observability_events(query_id, occurred_at);
create index if not exists observability_events_user_time_idx on public.observability_events(auth_user_id, occurred_at desc);
create index if not exists observability_events_conversation_idx on public.observability_events(conversation_id, occurred_at);
create index if not exists observability_events_name_idx on public.observability_events(event_name, occurred_at desc);

alter table public.observability_events enable row level security;
revoke all on public.observability_events from anon, authenticated;
grant select, insert on public.observability_events to service_role;

comment on table public.observability_events is 'Append-only backend event ledger. Costs are estimates unless marked measured; event attributes must not contain prompts, answers, credentials, or other message content.';

create or replace view public.observability_query_costs
with (security_invoker = true) as
select auth_user_id, app_user_id, conversation_id, query_id,
       min(occurred_at) as started_at, max(occurred_at) as last_event_at,
       sum(cost_usd) as known_cost_usd,
       count(*)::bigint as event_count,
       count(*) filter (where cost_status = 'unknown')::bigint as unknown_cost_events,
       array_agg(distinct provider || '/' || model)
         filter (where provider is not null and model is not null) as models_used
from public.observability_events
where conversation_id is not null
group by auth_user_id, app_user_id, conversation_id, query_id;

create or replace view public.observability_conversation_costs
with (security_invoker = true) as
select auth_user_id, app_user_id, conversation_id,
       min(occurred_at) as started_at, max(occurred_at) as last_event_at,
       count(distinct query_id)::bigint as query_count,
       sum(cost_usd) as known_cost_usd,
       count(*) filter (where cost_status = 'unknown')::bigint as unknown_cost_events
from public.observability_events
where conversation_id is not null
group by auth_user_id, app_user_id, conversation_id;

create or replace view public.observability_user_costs
with (security_invoker = true) as
select auth_user_id, app_user_id,
       count(distinct query_id) filter (where conversation_id is not null)::bigint as query_count,
       count(distinct conversation_id)::bigint as conversation_count,
       sum(cost_usd) as known_cost_usd,
       count(*) filter (where cost_status = 'unknown')::bigint as unknown_cost_events,
       count(distinct query_id)::bigint as request_count
from public.observability_events
where auth_user_id is not null
group by auth_user_id, app_user_id;

create or replace view public.observability_totals
with (security_invoker = true) as
select count(distinct query_id) filter (where conversation_id is not null)::bigint as query_count,
       count(distinct conversation_id)::bigint as conversation_count,
       count(*)::bigint as event_count,
       sum(cost_usd) as known_cost_usd,
       count(*) filter (where cost_status = 'unknown')::bigint as unknown_cost_events,
       count(distinct query_id)::bigint as request_count,
       count(distinct auth_user_id)::bigint as user_count
from public.observability_events;

revoke all on public.observability_query_costs, public.observability_conversation_costs,
  public.observability_user_costs, public.observability_totals from public, anon, authenticated;
grant select on public.observability_query_costs, public.observability_conversation_costs,
  public.observability_user_costs, public.observability_totals to service_role;
