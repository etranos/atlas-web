-- =============================================================================
-- LOCAL TESTING ONLY. NEVER APPLY THIS FILE TO A SUPABASE PROJECT.
--
-- Minimal emulation of the parts of Supabase that the annotation migration and
-- the local emulator rely on, for a plain PostgreSQL / PGlite test database:
--   * roles anon, authenticated, service_role (BYPASSRLS), authenticator
--   * schema auth with auth.users and auth.uid() / auth.role() / auth.jwt()
--     implemented exactly like Supabase (they read request.jwt.claims)
--   * Supabase's default privileges in schema public (ALL on new tables and
--     EXECUTE on new functions for anon/authenticated/service_role), so that
--     tests prove the migration's explicit REVOKEs actually take effect.
-- The emulated auth.users table has a local-only `encrypted_password` column
-- (scrypt) used by devtools/fake_supabase.py; real Supabase uses bcrypt and
-- manages this table itself.
-- =============================================================================

do $$
begin
  if not exists (select 1 from pg_roles where rolname = 'anon') then
    create role anon nologin noinherit;
  end if;
  if not exists (select 1 from pg_roles where rolname = 'authenticated') then
    create role authenticated nologin noinherit;
  end if;
  if not exists (select 1 from pg_roles where rolname = 'service_role') then
    create role service_role nologin noinherit bypassrls;
  end if;
  if not exists (select 1 from pg_roles where rolname = 'authenticator') then
    create role authenticator noinherit;
  end if;
end
$$;

grant anon, authenticated, service_role to authenticator;

create schema if not exists auth;

create table if not exists auth.users (
  id                  uuid primary key default gen_random_uuid(),
  email               text unique,
  encrypted_password  text,
  email_confirmed_at  timestamptz,
  invited_at          timestamptz,
  last_sign_in_at     timestamptz,
  banned_until        timestamptz,
  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now()
);
-- Keep older local databases in step with this file.
alter table auth.users add column if not exists last_sign_in_at timestamptz;

create or replace function auth.uid()
returns uuid
language sql
stable
as $$
  select coalesce(
    nullif(current_setting('request.jwt.claim.sub', true), ''),
    (nullif(current_setting('request.jwt.claims', true), '')::jsonb ->> 'sub')
  )::uuid
$$;

create or replace function auth.role()
returns text
language sql
stable
as $$
  select coalesce(
    nullif(current_setting('request.jwt.claim.role', true), ''),
    (nullif(current_setting('request.jwt.claims', true), '')::jsonb ->> 'role')
  )::text
$$;

create or replace function auth.jwt()
returns jsonb
language sql
stable
as $$
  select coalesce(
    nullif(current_setting('request.jwt.claim', true), ''),
    nullif(current_setting('request.jwt.claims', true), '')
  )::jsonb
$$;

grant usage on schema auth to anon, authenticated, service_role;
grant execute on function auth.uid(), auth.role(), auth.jwt() to anon, authenticated, service_role;
revoke all on auth.users from anon, authenticated;

grant usage on schema public to anon, authenticated, service_role;
alter default privileges in schema public grant all on tables    to anon, authenticated, service_role;
alter default privileges in schema public grant all on functions to anon, authenticated, service_role;
alter default privileges in schema public grant all on sequences to anon, authenticated, service_role;
