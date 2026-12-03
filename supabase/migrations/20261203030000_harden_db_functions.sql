-- Harden public functions flagged by the Supabase advisors on 2026-12-03.
-- Rollback: supabase/rollbacks/20261203030000_harden_db_functions_down.sql
--
-- 1. SECURITY DEFINER functions were executable by anon and authenticated
--    through /rest/v1/rpc. None is called by the app (grep: no .rpc callers),
--    and each body was read before this change: set_user_admin requires an
--    admin caller and bootstrap_admin only works while no admin exists, so
--    there was no escalation. This removes the exposure anyway.
--    Trigger and event-trigger functions are not checked for EXECUTE when they
--    fire (only at CREATE TRIGGER), so sign-up keeps working; supabase_auth_admin,
--    which inserts into auth.users, is granted explicitly as a belt-and-braces.

revoke execute on function public.bootstrap_admin() from public, anon, authenticated;
revoke execute on function public.set_user_admin(uuid, boolean) from public, anon, authenticated;
revoke execute on function public.test_rls_policies() from public, anon, authenticated;
revoke execute on function public.handle_new_user() from public, anon, authenticated;
revoke execute on function public.handle_auth_user_upsert() from public, anon, authenticated;
revoke execute on function public.prevent_is_admin_escalation() from public, anon, authenticated;
revoke execute on function public.rls_auto_enable() from public, anon, authenticated;

grant execute on function public.handle_new_user() to supabase_auth_admin;
grant execute on function public.handle_auth_user_upsert() to supabase_auth_admin;

-- 2. Pin search_path (lint 0011). Matches the resolution these functions get
--    today: unqualified tables live in public, and the vector `<=>` operator
--    used by find_similar_pages is installed in public.
alter function public.find_similar_pages(uuid, uuid, integer) set search_path = public, extensions, pg_temp;
alter function public.get_crawl_llm_cost(uuid) set search_path = public, extensions, pg_temp;
alter function public.get_user_llm_cost(uuid, timestamp with time zone, timestamp with time zone) set search_path = public, extensions, pg_temp;
alter function public.update_page_analysis_timestamp() set search_path = public, extensions, pg_temp;

-- 3. Every sign-up was stamped role = 'admin' (by this trigger and by the
--    column default). Nothing reads `role` today (admin rights come from
--    is_admin, which prevent_is_admin_escalation guards), but the first code
--    that did would have made every account an admin.
alter table public.users alter column role set default 'user';

create or replace function public.handle_new_user()
returns trigger
language plpgsql
security definer
set search_path = ''
as $function$
begin
  insert into public.users (id, email, role)
  values (new.id, new.email, 'user');
  return new;
end;
$function$;

-- CREATE OR REPLACE keeps existing privileges, but restate them so this file
-- is correct on its own.
revoke execute on function public.handle_new_user() from public, anon, authenticated;
grant execute on function public.handle_new_user() to supabase_auth_admin;

update public.users set role = 'user' where is_admin = false and role = 'admin';
