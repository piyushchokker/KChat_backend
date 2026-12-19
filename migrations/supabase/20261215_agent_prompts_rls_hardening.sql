-- Harden the prompt audit trigger and make the service-role-only RLS policy explicit.
create or replace function public.set_agent_prompts_updated_at()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  new.updated_at = pg_catalog.now();
  return new;
end;
$$;

drop policy if exists service_role_manages_agent_prompts on public.agent_prompts;
create policy service_role_manages_agent_prompts
on public.agent_prompts
for all
to service_role
using (true)
with check (true);
