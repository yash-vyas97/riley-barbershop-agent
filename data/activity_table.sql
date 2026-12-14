create table if not exists activity (
  id              bigserial primary key,
  created_at      timestamptz not null default now(),
  kind            text not null,
  summary         text not null,
  appointment_id  text,
  call_id         text,
  details         jsonb not null default '{}'::jsonb
);
create index if not exists activity_created_at_idx on activity (created_at desc);
alter table activity enable row level security;
