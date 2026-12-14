create table if not exists calls (
  id                text primary key,        -- Vapi's call ID
  started_at        timestamptz,
  ended_at          timestamptz,
  duration_seconds  integer,
  ended_reason      text,
  caller_number     text,
  summary           text,
  transcript        text,
  messages          jsonb not null default '[]'::jsonb,
  recording_url     text,
  cost              numeric,
  received_at       timestamptz not null default now()
);
create index if not exists calls_started_at_idx on calls (started_at desc);
alter table calls enable row level security;
