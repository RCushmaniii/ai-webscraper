-- audit_log could be written by anyone holding the public anon key.
-- Rollback: supabase/rollbacks/20261203040000_lock_audit_log_writes_down.sql
--
-- The policy "Service role can insert audit logs" was granted to PUBLIC with
-- WITH CHECK (true): it never applied to the service role (which bypasses RLS)
-- and instead let anon and authenticated insert arbitrary rows, i.e. forge the
-- audit trail through /rest/v1/audit_log. "audit_log_insert_own" let any user
-- write entries about themselves. The only legitimate writer is the backend's
-- service-role client (app/core/audit.py), so no INSERT policy is needed.
-- Found by the Supabase advisors' multiple_permissive_policies warning,
-- 2026-12-03.

drop policy if exists "Service role can insert audit logs" on public.audit_log;
drop policy if exists audit_log_insert_own on public.audit_log;

-- Belt and braces: no client role writes this table.
revoke insert, update, delete on public.audit_log from anon, authenticated;

-- One SELECT policy instead of two (multiple_permissive_policies), with
-- auth.uid() evaluated once per query rather than per row (auth_rls_initplan).
-- Same meaning as before: your own entries, or all entries if you are admin.
drop policy if exists "Admins can read all audit logs" on public.audit_log;
drop policy if exists audit_log_select_own on public.audit_log;

create policy audit_log_select_own_or_admin on public.audit_log
  for select
  to authenticated
  using (
    (select auth.uid()) = user_id
    or exists (
      select 1 from public.users u
      where u.id = (select auth.uid()) and u.is_admin = true
    )
  );
