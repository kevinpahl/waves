-- Run once in Supabase: SQL Editor -> New query -> paste -> Run
create table if not exists waves_users (
  username   text primary key,
  salt       text not null,
  pw_hash    text not null,
  favorites  jsonb not null default '[]',
  history    jsonb not null default '[]',
  tokens     jsonb not null default '[]',
  created_at timestamptz default now()
);
-- Lock the table: only the secret service key (kept in Streamlit Secrets) can read or write it.
alter table waves_users enable row level security;
