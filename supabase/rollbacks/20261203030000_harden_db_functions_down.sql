-- Rollback for supabase/migrations/20261203030000_harden_db_functions.sql.
-- Restores the exact pre-state recorded from production on 2026-12-03:
-- every function had EXECUTE for PUBLIC, postgres, anon, authenticated,
-- service_role; the four functions below had no search_path; role default and
-- handle_new_user both used 'admin'; user c9dbd982-eaee-4d0b-9239-3595e9fdc533
-- (is_admin=false) had role 'admin'.
-- Run with: npx supabase@latest db query --linked --yes --file THIS_FILE
-- (not a migration: it lives outside supabase/migrations on purpose).

grant execute on function public.bootstrap_admin() to public, anon, authenticated;
grant execute on function public.set_user_admin(uuid, boolean) to public, anon, authenticated;
grant execute on function public.test_rls_policies() to public, anon, authenticated;
grant execute on function public.handle_new_user() to public, anon, authenticated;
grant execute on function public.handle_auth_user_upsert() to public, anon, authenticated;
grant execute on function public.prevent_is_admin_escalation() to public, anon, authenticated;
grant execute on function public.rls_auto_enable() to public, anon, authenticated;
revoke execute on function public.handle_new_user() from supabase_auth_admin;
revoke execute on function public.handle_auth_user_upsert() from supabase_auth_admin;

alter function public.find_similar_pages(uuid, uuid, integer) reset search_path;
alter function public.get_crawl_llm_cost(uuid) reset search_path;
alter function public.get_user_llm_cost(uuid, timestamp with time zone, timestamp with time zone) reset search_path;
alter function public.update_page_analysis_timestamp() reset search_path;

alter table public.users alter column role set default 'admin';

create or replace function public.handle_new_user()
returns trigger
language plpgsql
security definer
set search_path = ''
as $function$
BEGIN
  INSERT INTO public.users (id, email, role)
  VALUES (NEW.id, NEW.email, 'admin');
  RETURN NEW;
END;
$function$;

update public.users set role = 'admin' where id = 'c9dbd982-eaee-4d0b-9239-3595e9fdc533';
