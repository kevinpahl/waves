-- Run once in Supabase: SQL Editor -> New query -> paste -> Run
-- Safe to run again if you already ran an earlier version.
create table if not exists public.waves_users (
  username   text primary key,
  salt       text not null,
  pw_hash    text not null,
  favorites  jsonb not null default '[]',
  history    jsonb not null default '[]',
  tokens     jsonb not null default '[]',
  created_at timestamptz default now()
);

-- Lock the table: the public (anon) and signed-in roles get nothing.
alter table public.waves_users enable row level security;
revoke all on public.waves_users from anon, authenticated;

-- Only the secret service_role key (kept in Streamlit Secrets) may read and write it.
grant usage on schema public to service_role;
grant select, insert, update, delete on public.waves_users to service_role;
