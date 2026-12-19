-- The cache hit RPC is service-role-only and already uses a qualified target.
-- Empty search_path also prevents temporary-schema object shadowing.
alter function public.increment_cached_quries_hit_count(uuid) set search_path = '';
