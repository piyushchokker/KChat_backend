-- Keep all application database access behind the authenticated server API.
-- The Next.js BFF and Python backend use SUPABASE_SECRET_KEY/SERVICE_ROLE_KEY;
-- browser clients must not query sensitive application tables directly.
do $$
declare
  table_name text;
  policy_name text;
  protected_tables text[] := array[
    'audit_logs', 'cached_quries', 'conversations', 'courses', 'document_types',
    'documents', 'file_job', 'messages', 'resolved_knowledge', 'schools',
    'ticket_events', 'ticket_messages', 'tickets', 'users',
    'student_raised_tickets', 'student_profile_cache',
    'document_metadata_options', 'document_metadata_types',
    'document_metadata_schools', 'document_metadata_courses',
    'agent_prompts', 'observability_events'
  ];
begin
  foreach table_name in array protected_tables loop
    if to_regclass(format('public.%I', table_name)) is not null then
      execute format('alter table public.%I enable row level security', table_name);
      -- The application uses a server-side BFF/service-role architecture.
      -- Remove old permissive policies so a later grant cannot reopen access.
      for policy_name in
        select p.policyname from pg_policies p
        where p.schemaname = 'public' and p.tablename = table_name
      loop
        execute format('drop policy if exists %I on public.%I', policy_name, table_name);
      end loop;
      execute format('revoke all privileges on table public.%I from public, anon, authenticated', table_name);
      execute format('grant all privileges on table public.%I to service_role', table_name);
    end if;
  end loop;
end;
$$;

-- Revoke browser access from any current public tables/views outside the list
-- above as defense in depth; trusted application servers use service_role.
revoke all privileges on all tables in schema public from public, anon, authenticated;
grant all privileges on all tables in schema public to service_role;

revoke all privileges on all sequences in schema public from public, anon, authenticated;
grant usage, select, update on all sequences in schema public to service_role;

-- Approval is opt-in. NULL approval flags must never grant access.
create or replace function public.current_app_user_id()
returns uuid
language sql
stable
security definer
set search_path = ''
as $$
  select u.id
  from public.users as u
  where u.auth_id = auth.uid()::text
    and u.is_allowed is true
    and u.role in ('student', 'registrar', 'admin')
  limit 1
$$;

create or replace function public.current_user_is_admin()
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
  select exists (
    select 1 from public.users as u
    where u.auth_id = auth.uid()::text
      and u.role = 'admin'
      and u.is_allowed is true
  )
$$;

create or replace function public.current_user_is_registrar_or_admin()
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
  select exists (
    select 1 from public.users as u
    where u.auth_id = auth.uid()::text
      and u.role in ('registrar', 'admin')
      and u.is_allowed is true
  )
$$;

-- No browser route calls this counter RPC. Keep it private to trusted servers.
revoke all on function public.increment_cached_quries_hit_count(uuid) from public, anon, authenticated;
grant execute on function public.increment_cached_quries_hit_count(uuid) to service_role;

-- Preserve the document-to-job trigger while pinning its search path and table.
create or replace function public."trigger_newDocument_to_filejob"()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
  if tg_op = 'INSERT' then
    insert into public.file_job (id, status) values (new.id, 'pending');
  elsif tg_op = 'DELETE' then
    delete from public.file_job where id = old.id;
  end if;
  return null;
end;
$$;
revoke all on function public."trigger_newDocument_to_filejob"() from public, anon, authenticated;
grant execute on function public."trigger_newDocument_to_filejob"() to service_role;

alter function public.propagate_user_roll_number_to_conversations() set search_path = '';
alter function public.set_cached_quries_updated_at() set search_path = '';
alter function public.set_current_timestamp_updated_at() set search_path = '';
alter function public.set_document_metadata_catalog_updated_at() set search_path = '';

revoke all on function public.current_app_user_id() from public, anon;
revoke all on function public.current_user_is_admin() from public, anon;
revoke all on function public.current_user_is_registrar_or_admin() from public, anon;
grant execute on function public.current_app_user_id() to authenticated, service_role;
grant execute on function public.current_user_is_admin() to authenticated, service_role;
grant execute on function public.current_user_is_registrar_or_admin() to authenticated, service_role;

-- Files are served through the authenticated download API, which returns a
-- short-lived signed URL after checking the caller's application account.
update storage.buckets
set public = false
where id = 'documents';

do $$
declare
  policy_name text;
begin
  for policy_name in
    select policyname from pg_policies
    where schemaname = 'storage' and tablename = 'objects'
      and (coalesce(qual, '') || coalesce(with_check, '')) ilike '%documents%'
  loop
    execute format('drop policy if exists %I on storage.objects', policy_name);
  end loop;
end;
$$;

-- Avatar objects stay publicly viewable, but authenticated users may only
-- upload/update the object named for their own auth UUID.
drop policy if exists "Users can upload their own avatar" on storage.objects;
create policy "Users can upload their own avatar"
  on storage.objects for insert to authenticated
  with check (
    bucket_id = 'avatars'
    and name in (auth.uid()::text || '.png', auth.uid()::text || '.jpg')
  );
drop policy if exists "Users can update their own avatar" on storage.objects;
create policy "Users can update their own avatar"
  on storage.objects for update to authenticated
  using (
    bucket_id = 'avatars'
    and name in (auth.uid()::text || '.png', auth.uid()::text || '.jpg')
  )
  with check (
    bucket_id = 'avatars'
    and name in (auth.uid()::text || '.png', auth.uid()::text || '.jpg')
  );

update public.documents
set file_url = '/api/documents/download?path=' || replace(storage_path, ' ', '%20')
where storage_path is not null;
