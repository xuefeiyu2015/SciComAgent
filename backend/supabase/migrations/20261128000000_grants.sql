-- Table access, stated explicitly.
--
-- Older Supabase projects granted every new public table to anon, authenticated
-- and service_role on their own; newer projects do not, so a fresh project
-- refused every table ("permission denied", 42501). The grants live here now:
--   service_role   the backend: everything (it enforces ownership in code);
--   authenticated  a signed-in browser: SELECT only, row-level security limits
--                  the rows (every write goes through the backend);
--   anon           a signed-out visitor: no table at all.
-- Safe to run on a project that already had the old defaults.

grant usage on schema public to anon, authenticated, service_role;

grant all on public.profiles, public.runs, public.reviews, public.conversations,
  public.feedback, public.usage_events, public.app_settings to service_role;
grant usage, select on all sequences in schema public to service_role;

revoke all on public.profiles, public.runs, public.reviews, public.conversations,
  public.feedback, public.usage_events, public.app_settings from anon, authenticated;
grant select on public.profiles, public.runs, public.reviews, public.conversations,
  public.feedback, public.usage_events, public.app_settings to authenticated;

-- Used inside the SELECT policies, so a signed-in browser must be able to call it.
grant execute on function public.is_admin() to authenticated, service_role;
