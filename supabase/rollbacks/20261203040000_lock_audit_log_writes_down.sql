-- Rollback for supabase/migrations/20261203040000_lock_audit_log_writes.sql.
-- Restores the exact policies and grants recorded from production on
-- 2026-12-03 (including the insecure INSERT policy; only roll back if the
-- migration broke something, then fix forward).
-- Run with: npx supabase@latest db query --linked --yes --file THIS_FILE

drop policy if exists audit_log_select_own_or_admin on public.audit_log;

grant insert, update, delete on public.audit_log to anon, authenticated;

create policy "Service role can insert audit logs" on public.audit_log
  for insert to public with check (true);

create policy audit_log_insert_own on public.audit_log
  for insert to public with check ((select auth.uid()) = user_id);

create policy "Admins can read all audit logs" on public.audit_log
  for select to public using (
    exists (select 1 from users where users.id = auth.uid() and users.is_admin = true)
  );

create policy audit_log_select_own on public.audit_log
  for select to public using ((select auth.uid()) = user_id);
