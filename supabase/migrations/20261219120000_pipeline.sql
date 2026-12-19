-- Bid pipeline: cases, their history, files, OEM requests and the worker's job queue.
-- Run once in Supabase -> SQL Editor. Same access rule as the other tables: RLS on with no policies,
-- so only the server key on the Pi can read or write.

begin;

create table public.bid_cases (
  id              bigint generated always as identity primary key,
  bid_ref         text not null unique,      -- GeM bid number, else 'source:tender number'
  bid_id          bigint references public.bids(id) on delete set null,  -- empty for a bid that never had a card
  gem_id          bigint,                    -- GeM's internal id (showbidDocument/<id>)
  card_sid        text,                      -- card in data/state.json
  title           text not null,
  org             text,
  doc_url         text,
  state           text not null default 'collecting' check (state in
                    ('collecting', 'reading', 'blocked', 'needs_oem', 'preparing', 'ready',
                     'finalized', 'filed', 'dropped', 'expired')),
  end_at          timestamptz,               -- latest known, corrigendum included
  blocker         jsonb,                     -- {reason, doc, page, quote}
  override_at     timestamptz,               -- Continue anyway tap
  drive_folder_id text,
  filed_at        timestamptz,
  filed_ref       text,
  drop_reason     text,
  created_at      timestamptz not null default now(),
  check (state <> 'blocked' or blocker is not null),
  check (state <> 'filed' or filed_at is not null)
);
create index bid_cases_state_idx on public.bid_cases (state, end_at);
create index bid_cases_bid_idx on public.bid_cases (bid_id);

-- Append only: the grants below give no update or delete.
create table public.bid_case_events (
  id         bigint generated always as identity primary key,
  case_id    bigint not null references public.bid_cases(id),
  kind       text not null,                  -- state | tap | corrigendum | tokens | error ...
  detail     jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now()
);
create index bid_case_events_case_idx on public.bid_case_events (case_id, created_at);
create index bid_case_events_kind_idx on public.bid_case_events (kind, created_at);  -- monthly token total

create table public.bid_files (
  id            bigint generated always as identity primary key,
  case_id       bigint not null references public.bid_cases(id),
  kind          text not null,               -- bid | corrigendum | qa | atc | buyer_doc | boq | oem_letter | draft | signed ...
  name          text not null,
  source_url    text,
  version       int not null default 1 check (version > 0),
  sha256        text check (sha256 ~ '^[0-9a-f]{64}$'),
  path          text,                        -- relative to data/cases/<case id>/
  pages         int check (pages >= 0),
  status        text not null default 'pending' check (status in
                  ('pending', 'downloaded', 'read', 'partly_read', 'failed', 'unsupported', 'outdated')),
  error         text,
  drive_file_id text,
  created_at    timestamptz not null default now(),
  unique (case_id, kind, name, version),
  check (status not in ('downloaded', 'read', 'partly_read') or (sha256 is not null and path is not null))
);

create table public.oem_requests (
  id            bigint generated always as identity primary key,
  case_id       bigint not null references public.bid_cases(id),
  oem           text not null,
  email         text not null check (email ~ '^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$'),  -- one address, no header tricks
  contact_url   text not null,               -- page the address was read from
  subject       text not null,
  body          text not null,
  draft_version int not null default 1 check (draft_version > 0),  -- a Send button names the version it shows
  status        text not null default 'draft' check (status in
                  ('draft', 'sending', 'sent', 'replied', 'received', 'refused', 'bounced', 'skipped', 'unsure')),
  message_id    text unique,                 -- set before sending, so a crash can be checked in Gmail
  test_mode     boolean not null default true,
  sent_at       timestamptz,
  reminders     int not null default 0 check (reminders between 0 and 2),
  last_reminder_at timestamptz,
  replied_at    timestamptz,
  reply         jsonb,
  created_at    timestamptz not null default now(),
  unique (case_id, email),
  check (status in ('draft', 'skipped') or message_id is not null),
  check (status not in ('sent', 'replied', 'received') or sent_at is not null)
);

create table public.pipeline_jobs (
  id          bigint generated always as identity primary key,
  case_id     bigint references public.bid_cases(id),  -- empty for inbox and deadline checks
  kind        text not null,
  key         text not null default '',      -- which one, when a case has several (e.g. the OEM request id)
  payload     jsonb not null default '{}'::jsonb,
  status      text not null default 'queued' check (status in ('queued', 'running', 'done', 'failed', 'cancelled')),
  attempts    int not null default 0 check (attempts >= 0),
  run_after   timestamptz not null default now(),
  lease_until timestamptz,                   -- a running job past this was cut off and may run again
  error       text,
  created_at  timestamptz not null default now(),
  finished_at timestamptz,
  check (status <> 'running' or lease_until is not null)
);
-- One open job per case, kind and key: a double tap can't queue the work twice.
create unique index pipeline_jobs_open_idx on public.pipeline_jobs (coalesce(case_id, 0), kind, key)
  where status in ('queued', 'running');
create index pipeline_jobs_due_idx on public.pipeline_jobs (run_after) where status in ('queued', 'running');

-- security_invoker: the view obeys the caller's rights instead of its owner's, so it can't bypass RLS.
create view public.bid_tracker with (security_invoker = true) as
select c.id, c.bid_ref, c.title, c.org, c.state, c.end_at,
       (c.end_at at time zone 'Asia/Kolkata')::date - (now() at time zone 'Asia/Kolkata')::date as days_left,
       f.files_missing, o.oem_waiting, j.failed_job,
       case
         when j.failed_job is not null        then 'Retry: ' || j.failed_job
         when c.state = 'collecting'          then 'Bot is collecting files'
         when c.state = 'reading'             then 'Bot is reading the documents'
         when c.state = 'blocked'             then 'You: continue anyway or drop'
         when c.state = 'needs_oem' and o.oem_drafts > 0  then 'You: check and send OEM email'
         when c.state = 'needs_oem' and o.oem_waiting > 0 then 'Waiting for OEM reply'
         when c.state = 'needs_oem'           then 'Find an OEM'
         when c.state = 'preparing'           then 'Bot is preparing documents'
         when c.state = 'ready'               then 'You: review, price, finalize'
         when c.state = 'finalized'           then 'You: file on GeM, then tap Filed'
       end as next_action
from public.bid_cases c
cross join lateral (
  select count(*) filter (where status in ('pending', 'failed', 'unsupported')) as files_missing
  from public.bid_files where case_id = c.id) f
cross join lateral (
  select count(*) filter (where status = 'draft') as oem_drafts,
         count(*) filter (where status = 'sent')  as oem_waiting
  from public.oem_requests where case_id = c.id) o
left join lateral (                           -- the latest job of each kind and key decides: a later success clears a failure
  select kind as failed_job from (
    select distinct on (kind, key) kind, status, id from public.pipeline_jobs
    where case_id = c.id order by kind, key, id desc) latest
  where status = 'failed' order by id desc limit 1) j on true;

alter table public.bid_cases       enable row level security;
alter table public.bid_case_events enable row level security;
alter table public.bid_files       enable row level security;
alter table public.oem_requests    enable row level security;
alter table public.pipeline_jobs   enable row level security;

-- Start from nothing (a project's defaults may already grant more), then give the server key what it needs.
revoke all on public.bid_cases, public.bid_case_events, public.bid_files, public.oem_requests,
              public.pipeline_jobs, public.bid_tracker from public, anon, authenticated, service_role;
grant select, insert, update on public.bid_cases, public.bid_files, public.oem_requests, public.pipeline_jobs to service_role;
grant select, insert on public.bid_case_events to service_role;
grant select on public.bid_tracker to service_role;
grant usage, select on all sequences in schema public to service_role;

commit;
