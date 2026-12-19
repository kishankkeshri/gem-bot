-- Schema test for the pipeline migration, on a throwaway Postgres (see tests/run_schema.sh). Never run on Supabase.
\set ON_ERROR_STOP on
\pset tuples_only on

create function pg_temp.fails(sql text, code text) returns void language plpgsql as $$
begin
  begin
    execute sql;
  exception when others then
    if sqlstate = code then return; end if;
    raise exception 'expected % but got % (%) for: %', code, sqlstate, sqlerrm, sql;
  end;
  raise exception 'should have failed with %: %', code, sql;
end $$;
grant execute on function pg_temp.fails(text, text) to public;

set role service_role;
insert into public.bids (source_id, external_id) values ('gem', 'GEM/2026/B/1');
insert into public.bid_cases (bid_ref, bid_id, title, end_at)
  select 'GEM/2026/B/1', id, 'Test', now() + interval '3 days' from public.bids;
insert into public.bid_cases (bid_ref, title) values ('iitism:T-2', 'No card');

-- one case per bid, known states only, blocked needs its reason
select pg_temp.fails($$insert into public.bid_cases (bid_ref, title) values ('GEM/2026/B/1', 'again')$$, '23505');
select pg_temp.fails($$update public.bid_cases set state = 'sent'$$, '23514');
select pg_temp.fails($$update public.bid_cases set state = 'blocked'$$, '23514');

-- a move happens only from the expected state
do $$ declare n int; begin
  update public.bid_cases set state = 'reading' where id = 1 and state = 'collecting'; get diagnostics n = row_count;
  assert n = 1, 'first move';
  update public.bid_cases set state = 'reading' where id = 1 and state = 'collecting'; get diagnostics n = row_count;
  assert n = 0, 'a repeated tap must change nothing';
end $$;

-- history can't be changed, nothing can be deleted
insert into public.bid_case_events (case_id, kind) values (1, 'state');
select pg_temp.fails($$update public.bid_case_events set kind = 'x'$$, '42501');
select pg_temp.fails($$delete from public.bid_case_events$$, '42501');
select pg_temp.fails($$delete from public.bid_cases$$, '42501');

-- jobs: no duplicate open job; several keys allowed; a finished one can be queued again; case-less jobs too
insert into public.pipeline_jobs (case_id, kind) values (1, 'collect');
select pg_temp.fails($$insert into public.pipeline_jobs (case_id, kind) values (1, 'collect')$$, '23505');
insert into public.pipeline_jobs (case_id, kind, key) values (1, 'send', '1'), (1, 'send', '2');
insert into public.pipeline_jobs (kind) values ('inbox');
select pg_temp.fails($$insert into public.pipeline_jobs (kind) values ('inbox')$$, '23505');
select pg_temp.fails($$update public.pipeline_jobs set status = 'running' where kind = 'inbox'$$, '23514');
update public.pipeline_jobs set status = 'failed' where case_id = 1 and kind = 'collect';
do $$ begin assert (select next_action from public.bid_tracker where id = 1) = 'Retry: collect', 'failed job shows'; end $$;
insert into public.pipeline_jobs (case_id, kind, status) values (1, 'collect', 'done');

-- files: a file counts as downloaded only with its hash and path
select pg_temp.fails($$insert into public.bid_files (case_id, kind, name, status) values (1, 'boq', 'a.xlsx', 'read')$$, '23514');
insert into public.bid_files (case_id, kind, name, status) values (1, 'boq', 'a.xlsx', 'failed');

-- OEM mail: one clean address, at most 2 reminders, never 'sending' without a Message-ID
select pg_temp.fails($$insert into public.oem_requests (case_id, oem, email, contact_url, subject, body)
  values (1, 'X', E'a@b.in\nBcc: c@d.in', 'u', 's', 'b')$$, '23514');
insert into public.oem_requests (case_id, oem, email, contact_url, subject, body) values (1, 'X', 'a@b.in', 'u', 's', 'b');
select pg_temp.fails($$update public.oem_requests set status = 'sending'$$, '23514');
select pg_temp.fails($$update public.oem_requests set reminders = 3$$, '23514');

update public.bid_cases set state = 'needs_oem' where id = 1;
do $$ declare t record; begin
  select * into t from public.bid_tracker where id = 1;
  assert t.failed_job is null, 'a later success clears the failure';
  assert t.days_left = 3 and t.files_missing = 1 and t.next_action = 'You: check and send OEM email', t::text;
  assert (select count(*) from public.bid_tracker) = 2, 'one row per case';
end $$;
reset role;

-- the public keys see nothing, on tables or through the view
do $$ declare r text; t text; begin
  foreach r in array array['anon', 'authenticated'] loop
    foreach t in array array['bid_cases', 'bid_case_events', 'bid_files', 'oem_requests', 'pipeline_jobs', 'bid_tracker'] loop
      assert not has_table_privilege(r, 'public.' || t, 'select, insert, update, delete, truncate'), r || ' can reach ' || t;
    end loop;
  end loop;
  assert (select bool_and(relrowsecurity) from pg_class where oid in ('public.bid_cases'::regclass,
    'public.bid_case_events'::regclass, 'public.bid_files'::regclass, 'public.oem_requests'::regclass,
    'public.pipeline_jobs'::regclass)), 'RLS on everywhere';
end $$;
-- even if someone later grants the view to anon, the tables behind it stay closed
grant select on public.bid_tracker to anon;
set role anon;
select pg_temp.fails('select * from public.bid_tracker', '42501');
reset role;
\echo schema test passed
