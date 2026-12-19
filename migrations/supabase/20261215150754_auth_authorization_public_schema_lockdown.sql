-- Application database access is exclusively through the server-side API.
-- Remove browser roles' access to the public Data API schema itself, so future
-- default table grants cannot accidentally reopen these tables.
revoke all on schema public from public, anon, authenticated;
grant usage on schema public to service_role;
