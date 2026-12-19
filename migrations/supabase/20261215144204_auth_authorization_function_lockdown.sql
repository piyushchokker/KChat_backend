-- These helpers were formerly used by direct-client RLS policies. Application
-- data now goes through the authenticated server API, so they are private RPCs.
revoke all on function public.current_app_user_id() from public, anon, authenticated;
revoke all on function public.current_user_is_admin() from public, anon, authenticated;
revoke all on function public.current_user_is_registrar_or_admin() from public, anon, authenticated;
grant execute on function public.current_app_user_id() to service_role;
grant execute on function public.current_user_is_admin() to service_role;
grant execute on function public.current_user_is_registrar_or_admin() to service_role;
