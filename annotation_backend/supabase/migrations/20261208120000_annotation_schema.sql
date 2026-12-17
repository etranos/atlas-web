-- =============================================================================
-- Atlas manual annotation validation: schema, security and RPCs
-- Migration 20261208120000_annotation_schema  (schema version 1)
--
-- Security model
--   annotation      Private data schema. Not exposed by the Supabase Data API.
--                   RLS is enabled on every table with NO policies, and no
--                   privileges are granted to anon / authenticated /
--                   service_role: browsers can never read or write tables.
--   annotation_api  SECURITY DEFINER implementations of the annotator RPCs.
--                   search_path = '' and schema-qualified names; every call is
--                   bound to auth.uid(). EXECUTE is granted to `authenticated`
--                   only. Not exposed by the Data API.
--   public          SECURITY INVOKER wrappers (public.annotation_*): the only
--                   objects reachable through /rest/v1/rpc. EXECUTE revoked
--                   from PUBLIC, anon and service_role; granted to
--                   authenticated.
--   Admin work (upload, freeze, close, export) uses a direct database
--   connection as the table owner from trusted local scripts.
--
-- Integrity model (enforced in the database, not only in JavaScript)
--   * Studies are draft -> frozen -> closed. Observations, labels, candidates
--     and assignments of a non-draft study cannot be inserted, updated or
--     deleted. Freezing validates the study (k candidates per item, Atlas
--     label included, every item assigned, candidate orders are permutations).
--   * Q1 is saved before Q2 is revealed; Q1 is immutable once saved.
--   * Q2 requires Q1, accepts only a candidate from the assignment's frozen
--     set or an allowed exception code, and is write-once.
--   * Responses cannot be deleted or truncated. Timestamps and protocol
--     version are set by the server.
--   * Submissions of one annotator are serialised with a row lock, and every
--     submission is idempotent: an identical retry returns the stored answer,
--     a conflicting retry is rejected.
--
-- Requires the Supabase `auth` schema (auth.users, auth.uid()) and the roles
-- anon, authenticated and service_role. For plain PostgreSQL test databases
-- these are emulated by annotation_backend/devtools/supabase_emulation.sql.
-- =============================================================================

create schema if not exists annotation;
create schema if not exists annotation_api;

comment on schema annotation is
  'Atlas annotation study data (private). Never add this schema to the Data API exposed schemas.';
comment on schema annotation_api is
  'SECURITY DEFINER implementations of annotator RPCs; reached only through public.annotation_* wrappers.';

-- -----------------------------------------------------------------------------
-- Tables
-- -----------------------------------------------------------------------------

create table annotation.studies (
  study_id          text primary key
                    check (study_id ~ '^[a-z0-9][a-z0-9_-]{2,63}$'),
  title             text not null check (length(btrim(title)) > 0),
  protocol_version  text not null check (length(btrim(protocol_version)) between 1 and 64),
  status            text not null default 'draft'
                    check (status in ('draft', 'frozen', 'closed')),
  k                 integer not null check (k between 2 and 20),
  q1_text           text not null check (length(btrim(q1_text)) > 0),
  q2_text           text not null check (length(btrim(q2_text)) > 0),
  -- [{"code": "none_of_these", "label": "..."}]; validated when freezing.
  exception_options jsonb not null default '[]'::jsonb
                    check (jsonb_typeof(exception_options) = 'array'),
  -- Frozen design record: sampling report, candidate provenance, assignment
  -- report, input file hashes, configuration. Private metadata.
  design            jsonb not null default '{}'::jsonb
                    check (jsonb_typeof(design) = 'object'),
  created_at        timestamptz not null default now(),
  frozen_at         timestamptz,
  closed_at         timestamptz,
  check (
       (status = 'draft'  and frozen_at is null     and closed_at is null)
    or (status = 'frozen' and frozen_at is not null and closed_at is null)
    or (status = 'closed' and frozen_at is not null and closed_at is not null)
  )
);

-- Taxonomy snapshot used by a study: one display text per label ID.
create table annotation.labels (
  study_id    text not null references annotation.studies (study_id) on delete cascade,
  label_id    text not null check (length(label_id) between 1 and 200),
  label_text  text not null check (length(btrim(label_text)) > 0),
  primary key (study_id, label_id)
);
-- Display names must be unambiguous within a study (case/whitespace-insensitive).
create unique index labels_unique_display_text
  on annotation.labels (study_id, lower(btrim(label_text)));

-- One sampled URL-year-Atlas-label observation.
create table annotation.observations (
  study_id               text not null references annotation.studies (study_id) on delete cascade,
  item_id                text not null check (length(item_id) between 1 and 200),
  year                   integer not null check (year between 1990 and 2100),
  url                    text not null check (length(btrim(url)) > 0),
  summary                text not null check (length(btrim(summary)) > 0),
  cc_address             text not null check (length(btrim(cc_address)) > 0),
  atlas_label_id         text not null,
  stratum                text not null check (length(btrim(stratum)) > 0),
  inclusion_probability  double precision not null
                         check (inclusion_probability > 0 and inclusion_probability <= 1),
  sampling_weight        double precision not null check (sampling_weight >= 1),
  provenance             jsonb not null default '{}'::jsonb check (jsonb_typeof(provenance) = 'object'),
  primary key (study_id, item_id),
  foreign key (study_id, atlas_label_id) references annotation.labels (study_id, label_id),
  check (abs(sampling_weight * inclusion_probability - 1) < 1e-9)
);

-- Candidate label set of an observation (includes the Atlas label exactly once).
-- retrieval_rank / similarity are private audit metadata, never sent to browsers.
create table annotation.candidates (
  study_id        text not null,
  item_id         text not null,
  label_id        text not null,
  retrieval_rank  integer check (retrieval_rank is null or retrieval_rank >= 1),
  similarity      double precision,
  primary key (study_id, item_id, label_id),
  foreign key (study_id, item_id) references annotation.observations (study_id, item_id) on delete cascade,
  foreign key (study_id, label_id) references annotation.labels (study_id, label_id)
);

-- Pseudonymous annotator registry (no email or name is stored here; the email
-- lives only in auth.users). Enrolment in a study = having assignments in it.
create table annotation.annotators (
  user_id     uuid primary key references auth.users (id) on delete restrict,
  pseudonym   text not null unique check (pseudonym ~ '^[A-Za-z0-9_-]{1,32}$'),
  active      boolean not null default true,
  created_at  timestamptz not null default now()
);

create table annotation.assignments (
  assignment_id    uuid primary key default gen_random_uuid(),
  study_id         text not null,
  item_id          text not null,
  user_id          uuid not null references annotation.annotators (user_id),
  queue_position   integer not null check (queue_position >= 1),
  -- Frozen, per-assignment shuffled display order of candidate label IDs.
  candidate_order  text[] not null check (cardinality(candidate_order) >= 2),
  created_at       timestamptz not null default now(),
  foreign key (study_id, item_id) references annotation.observations (study_id, item_id) on delete cascade,
  unique (study_id, user_id, item_id),
  unique (study_id, user_id, queue_position)
);

create table annotation.responses (
  assignment_id      uuid primary key references annotation.assignments (assignment_id),
  protocol_version   text not null,
  q1_accept          boolean not null,
  q1_submitted_at    timestamptz not null default now(),
  q1_ui_version      text check (q1_ui_version is null or length(q1_ui_version) <= 64),
  q2_label_id        text,
  q2_exception_code  text,
  q2_submitted_at    timestamptz,
  q2_ui_version      text check (q2_ui_version is null or length(q2_ui_version) <= 64),
  check (num_nonnulls(q2_label_id, q2_exception_code) <= 1),
  check ((q2_submitted_at is null) = (q2_label_id is null and q2_exception_code is null)),
  check (q2_submitted_at is null or q2_submitted_at >= q1_submitted_at)
);

-- -----------------------------------------------------------------------------
-- Row level security: enabled everywhere, no policies => deny by default for
-- every role except the table owner (used only by trusted admin scripts).
-- -----------------------------------------------------------------------------
alter table annotation.studies     enable row level security;
alter table annotation.labels      enable row level security;
alter table annotation.observations enable row level security;
alter table annotation.candidates  enable row level security;
alter table annotation.annotators  enable row level security;
alter table annotation.assignments enable row level security;
alter table annotation.responses   enable row level security;

-- -----------------------------------------------------------------------------
-- Study validation (used when freezing; also callable by admins)
-- -----------------------------------------------------------------------------
create function annotation.study_problems(p_study_id text)
returns setof text
language plpgsql
stable
set search_path = ''
as $$
declare
  v_k   integer;
  v_exc jsonb;
begin
  select s.k, s.exception_options into v_k, v_exc
    from annotation.studies s where s.study_id = p_study_id;
  if not found then
    return next format('study %s does not exist', p_study_id);
    return;
  end if;

  return query
    select format('exception option %s is malformed (needs code ^[a-z][a-z0-9_]{1,40}$ and a non-empty label)', e.value::text)
      from jsonb_array_elements(v_exc) as e
     where jsonb_typeof(e.value) <> 'object'
        or coalesce(e.value ->> 'code', '') !~ '^[a-z][a-z0-9_]{1,40}$'
        or length(btrim(coalesce(e.value ->> 'label', ''))) = 0;
  return query
    select format('duplicate exception code %s', x.code)
      from (select e.value ->> 'code' as code from jsonb_array_elements(v_exc) as e) as x
     group by x.code having count(*) > 1;

  if not exists (select 1 from annotation.observations o where o.study_id = p_study_id) then
    return next 'study has no observations';
  end if;

  return query
    select format('item %s has %s candidates but k = %s', o.item_id, count(c.label_id), v_k)
      from annotation.observations o
      left join annotation.candidates c on c.study_id = o.study_id and c.item_id = o.item_id
     where o.study_id = p_study_id
     group by o.item_id
    having count(c.label_id) <> v_k;

  return query
    select format('item %s: Atlas label %s is not in its candidate set', o.item_id, o.atlas_label_id)
      from annotation.observations o
     where o.study_id = p_study_id
       and not exists (select 1 from annotation.candidates c
                        where c.study_id = o.study_id and c.item_id = o.item_id
                          and c.label_id = o.atlas_label_id);

  return query
    select format('item %s has no assignments', o.item_id)
      from annotation.observations o
     where o.study_id = p_study_id
       and not exists (select 1 from annotation.assignments a
                        where a.study_id = o.study_id and a.item_id = o.item_id);

  return query
    select format('assignment %s (item %s): candidate_order is not a permutation of the candidate set',
                  a.assignment_id, a.item_id)
      from annotation.assignments a
     where a.study_id = p_study_id
       and (   cardinality(a.candidate_order) <>
                 (select count(*) from annotation.candidates c
                   where c.study_id = a.study_id and c.item_id = a.item_id)
            or (select count(distinct x.v) from unnest(a.candidate_order) as x(v)) <> cardinality(a.candidate_order)
            or exists (select 1 from unnest(a.candidate_order) as x(v)
                        where not exists (select 1 from annotation.candidates c
                                           where c.study_id = a.study_id and c.item_id = a.item_id
                                             and c.label_id = x.v)));

  return query
    select format('annotator %s: queue positions are not 1..%s', n.pseudonym, count(*))
      from annotation.assignments a
      join annotation.annotators n on n.user_id = a.user_id
     where a.study_id = p_study_id
     group by n.pseudonym
    having min(a.queue_position) <> 1 or max(a.queue_position) <> count(*);
end;
$$;

-- -----------------------------------------------------------------------------
-- Guard triggers
-- -----------------------------------------------------------------------------

-- Study lifecycle: draft -> frozen -> closed. Nothing else may change once frozen.
create function annotation.tg_guard_studies()
returns trigger
language plpgsql
set search_path = ''
as $$
declare
  v_problems text;
begin
  if tg_op = 'DELETE' then
    if old.status <> 'draft' then
      raise exception using errcode = 'P0001', message = 'study_frozen',
        detail = format('Study %s is %s and cannot be deleted.', old.study_id, old.status);
    end if;
    return old;
  end if;

  if tg_op = 'INSERT' then
    if new.status <> 'draft' then
      raise exception using errcode = 'P0001', message = 'study_must_start_as_draft';
    end if;
    return new;
  end if;

  -- UPDATE
  if new.study_id is distinct from old.study_id then
    raise exception using errcode = 'P0001', message = 'study_id_immutable';
  end if;

  if old.status = 'draft' and new.status = 'draft' then
    return new;
  end if;

  if old.status = 'draft' and new.status = 'frozen' then
    if (to_jsonb(new) - 'status' - 'frozen_at') <> (to_jsonb(old) - 'status' - 'frozen_at') then
      raise exception using errcode = 'P0001', message = 'freeze_must_not_change_fields',
        detail = 'Update the study first, then freeze it in a separate statement.';
    end if;
    select string_agg(p, E'\n') into v_problems from annotation.study_problems(new.study_id) as p;
    if v_problems is not null then
      raise exception using errcode = 'P0001', message = 'study_invalid', detail = v_problems;
    end if;
    new.frozen_at := now();
    return new;
  end if;

  if old.status = 'frozen' and new.status = 'closed' then
    if (to_jsonb(new) - 'status' - 'closed_at') <> (to_jsonb(old) - 'status' - 'closed_at') then
      raise exception using errcode = 'P0001', message = 'study_frozen',
        detail = 'Only the status may change when closing a study.';
    end if;
    new.closed_at := now();
    return new;
  end if;

  raise exception using errcode = 'P0001', message = 'study_frozen',
    detail = format('Study %s is %s; transition to %s or field changes are not allowed.',
                    old.study_id, old.status, new.status);
end;
$$;

create trigger guard_studies
  before insert or update or delete on annotation.studies
  for each row execute function annotation.tg_guard_studies();

-- Children of a study (labels, observations, candidates, assignments) are
-- editable only while the study is a draft.
create function annotation.tg_guard_study_children()
returns trigger
language plpgsql
set search_path = ''
as $$
declare
  v_study_id text;
  v_status   text;
begin
  if tg_op = 'UPDATE' and new.study_id is distinct from old.study_id then
    raise exception using errcode = 'P0001', message = 'study_id_immutable';
  end if;
  v_study_id := case when tg_op = 'DELETE' then old.study_id else new.study_id end;
  select s.status into v_status from annotation.studies s where s.study_id = v_study_id;
  -- v_status is null only during the cascade from deleting a draft study (study
  -- deletion is itself guarded) or for orphans, which foreign keys reject.
  if v_status is not null and v_status <> 'draft' then
    raise exception using errcode = 'P0001', message = 'study_frozen',
      detail = format('Study %s is %s; %s on annotation.%s is not allowed.',
                      v_study_id, v_status, tg_op, tg_table_name);
  end if;
  return case when tg_op = 'DELETE' then old else new end;
end;
$$;

create trigger guard_labels before insert or update or delete on annotation.labels
  for each row execute function annotation.tg_guard_study_children();
create trigger guard_observations before insert or update or delete on annotation.observations
  for each row execute function annotation.tg_guard_study_children();
create trigger guard_candidates before insert or update or delete on annotation.candidates
  for each row execute function annotation.tg_guard_study_children();
create trigger guard_assignments before insert or update or delete on annotation.assignments
  for each row execute function annotation.tg_guard_study_children();

-- Annotator identity is fixed; only `active` may change (to revoke access).
-- Annotators referenced by assignments cannot be deleted (foreign key).
create function annotation.tg_guard_annotators()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if new.user_id is distinct from old.user_id or new.pseudonym is distinct from old.pseudonym
     or new.created_at is distinct from old.created_at then
    raise exception using errcode = 'P0001', message = 'annotator_identity_immutable';
  end if;
  return new;
end;
$$;

create trigger guard_annotators before update on annotation.annotators
  for each row execute function annotation.tg_guard_annotators();

-- Responses: server-side timestamps and protocol version, Q1 locked, Q2
-- write-once and validated, no deletion.
create function annotation.tg_guard_responses()
returns trigger
language plpgsql
set search_path = ''
as $$
declare
  v_a      annotation.assignments%rowtype;
  v_study  annotation.studies%rowtype;
begin
  if tg_op = 'DELETE' then
    raise exception using errcode = 'P0001', message = 'responses_immutable',
      detail = 'Responses cannot be deleted.';
  end if;

  select a.* into v_a from annotation.assignments a where a.assignment_id = new.assignment_id;
  select s.* into v_study from annotation.studies s where s.study_id = v_a.study_id;
  if v_study.status is distinct from 'frozen' then
    raise exception using errcode = 'P0001', message = 'study_not_open';
  end if;

  if tg_op = 'INSERT' then
    if num_nonnulls(new.q2_label_id, new.q2_exception_code, new.q2_submitted_at) > 0 then
      raise exception using errcode = 'P0001', message = 'q1_required',
        detail = 'Q2 can only be recorded after Q1 has been saved.';
    end if;
    new.protocol_version := v_study.protocol_version;
    new.q1_submitted_at := now();
    return new;
  end if;

  -- UPDATE
  if new.assignment_id is distinct from old.assignment_id
     or new.protocol_version is distinct from old.protocol_version
     or new.q1_accept is distinct from old.q1_accept
     or new.q1_submitted_at is distinct from old.q1_submitted_at
     or new.q1_ui_version is distinct from old.q1_ui_version then
    raise exception using errcode = 'P0001', message = 'q1_locked',
      detail = 'Q1 cannot be changed once saved.';
  end if;
  if old.q2_submitted_at is not null then
    raise exception using errcode = 'P0001', message = 'q2_locked',
      detail = 'Q2 cannot be changed once saved.';
  end if;
  if num_nonnulls(new.q2_label_id, new.q2_exception_code) <> 1 then
    raise exception using errcode = 'P0001', message = 'answer_required',
      detail = 'Exactly one of q2_label_id or q2_exception_code is required.';
  end if;
  if new.q2_label_id is not null and not (new.q2_label_id = any (v_a.candidate_order)) then
    raise exception using errcode = 'P0001', message = 'invalid_candidate';
  end if;
  if new.q2_exception_code is not null and not exists (
       select 1 from jsonb_array_elements(v_study.exception_options) as e
        where e.value ->> 'code' = new.q2_exception_code) then
    raise exception using errcode = 'P0001', message = 'invalid_exception_code';
  end if;
  new.q2_submitted_at := now();
  return new;
end;
$$;

create trigger guard_responses
  before insert or update or delete on annotation.responses
  for each row execute function annotation.tg_guard_responses();

create function annotation.tg_no_truncate()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  raise exception using errcode = 'P0001', message = 'truncate_not_allowed',
    detail = format('TRUNCATE on annotation.%s is not allowed; delete draft studies instead.', tg_table_name);
end;
$$;

create trigger no_truncate before truncate on annotation.studies     for each statement execute function annotation.tg_no_truncate();
create trigger no_truncate before truncate on annotation.labels      for each statement execute function annotation.tg_no_truncate();
create trigger no_truncate before truncate on annotation.observations for each statement execute function annotation.tg_no_truncate();
create trigger no_truncate before truncate on annotation.candidates  for each statement execute function annotation.tg_no_truncate();
create trigger no_truncate before truncate on annotation.annotators  for each statement execute function annotation.tg_no_truncate();
create trigger no_truncate before truncate on annotation.assignments for each statement execute function annotation.tg_no_truncate();
create trigger no_truncate before truncate on annotation.responses   for each statement execute function annotation.tg_no_truncate();

-- -----------------------------------------------------------------------------
-- Admin helpers (owner only; never granted to API roles)
-- -----------------------------------------------------------------------------
create function annotation.freeze_study(p_study_id text)
returns timestamptz
language sql
set search_path = ''
as $$
  update annotation.studies set status = 'frozen'
   where study_id = p_study_id and status = 'draft'
  returning frozen_at;
$$;

create function annotation.close_study(p_study_id text)
returns timestamptz
language sql
set search_path = ''
as $$
  update annotation.studies set status = 'closed'
   where study_id = p_study_id and status = 'frozen'
  returning closed_at;
$$;

-- -----------------------------------------------------------------------------
-- Annotator RPC implementations (SECURITY DEFINER, bound to auth.uid())
-- Error contract: SQLSTATE 42501 for authentication/enrolment problems,
-- P0001 for protocol errors; MESSAGE is a stable machine-readable code.
-- -----------------------------------------------------------------------------

-- Internal: progress counters for one annotator in one study.
create function annotation_api.progress_of(p_study_id text, p_user_id uuid)
returns jsonb
language sql
stable
security definer
set search_path = ''
as $$
  select jsonb_build_object(
           'total',       count(*),
           'completed',   count(*) filter (where r.q2_submitted_at is not null),
           'in_progress', count(*) filter (where r.assignment_id is not null and r.q2_submitted_at is null))
    from annotation.assignments a
    left join annotation.responses r on r.assignment_id = a.assignment_id
   where a.study_id = p_study_id and a.user_id = p_user_id;
$$;

-- Internal: raise unless the caller is an active annotator enrolled in the study.
create function annotation_api.require_enrolled(p_study_id text)
returns annotation.studies
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  v_uid    uuid := auth.uid();
  v_study  annotation.studies%rowtype;
  v_active boolean;
begin
  if v_uid is null then
    raise exception using errcode = '42501', message = 'not_authenticated';
  end if;
  select n.active into v_active from annotation.annotators n where n.user_id = v_uid;
  select s.* into v_study from annotation.studies s
   where s.study_id = p_study_id
     and exists (select 1 from annotation.assignments a
                  where a.study_id = s.study_id and a.user_id = v_uid);
  -- Same error whether the study does not exist or the caller has no
  -- assignments in it: do not reveal which studies exist.
  if v_study.study_id is null or v_active is null then
    raise exception using errcode = '42501', message = 'not_enrolled';
  end if;
  if not v_active then
    raise exception using errcode = '42501', message = 'annotator_inactive';
  end if;
  if v_study.status = 'draft' then
    raise exception using errcode = 'P0001', message = 'study_not_open';
  end if;
  return v_study;
end;
$$;

-- Current task of the caller: stage 'q1' (item + Atlas label, no candidates),
-- 'q2' (item + candidates in the frozen order, Atlas label not identified),
-- 'complete', 'empty' or 'closed'. Never returns other annotators' data,
-- stratum, weights, item IDs, ranks or similarities.
create function annotation_api.get_task(p_study_id text)
returns jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  v_uid    uuid := auth.uid();
  v_study  annotation.studies%rowtype;
  v_prog   jsonb;
  v_a      annotation.assignments%rowtype;
  v_obs    annotation.observations%rowtype;
  v_result jsonb;
begin
  v_study := annotation_api.require_enrolled(p_study_id);
  v_prog := annotation_api.progress_of(p_study_id, v_uid);
  v_result := jsonb_build_object(
    'study', jsonb_build_object(
      'study_id', v_study.study_id,
      'title', v_study.title,
      'protocol_version', v_study.protocol_version,
      'status', v_study.status,
      'q1_text', v_study.q1_text,
      'q2_text', v_study.q2_text),
    'progress', v_prog);

  if v_study.status = 'closed' then
    return v_result || jsonb_build_object('stage', 'closed');
  end if;

  select a.* into v_a
    from annotation.assignments a
    left join annotation.responses r on r.assignment_id = a.assignment_id
   where a.study_id = p_study_id and a.user_id = v_uid and r.q2_submitted_at is null
   order by a.queue_position
   limit 1;
  if not found then
    return v_result || jsonb_build_object('stage', 'complete');
  end if;

  select o.* into v_obs from annotation.observations o
   where o.study_id = v_a.study_id and o.item_id = v_a.item_id;

  v_result := v_result || jsonb_build_object(
    'assignment_id', v_a.assignment_id,
    'position', v_a.queue_position,
    'item', jsonb_build_object(
      'year', v_obs.year,
      'url', v_obs.url,
      'cc_address', v_obs.cc_address,
      'summary', v_obs.summary));

  if not exists (select 1 from annotation.responses r where r.assignment_id = v_a.assignment_id) then
    return v_result || jsonb_build_object(
      'stage', 'q1',
      'atlas_label', (select l.label_text from annotation.labels l
                       where l.study_id = v_obs.study_id and l.label_id = v_obs.atlas_label_id));
  end if;

  return v_result || jsonb_build_object(
    'stage', 'q2',
    'candidates', (select jsonb_agg(jsonb_build_object('label_id', l.label_id, 'label', l.label_text)
                                    order by x.ord)
                     from unnest(v_a.candidate_order) with ordinality as x(label_id, ord)
                     join annotation.labels l on l.study_id = v_a.study_id and l.label_id = x.label_id),
    'exception_options', (select coalesce(jsonb_agg(jsonb_build_object('code', e.value ->> 'code',
                                                                       'label', e.value ->> 'label')
                                                    order by e.ord), '[]'::jsonb)
                            from jsonb_array_elements(v_study.exception_options) with ordinality as e(value, ord)));
end;
$$;

create function annotation_api.get_progress(p_study_id text)
returns jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
  v_study annotation.studies%rowtype;
begin
  v_study := annotation_api.require_enrolled(p_study_id);
  return annotation_api.progress_of(p_study_id, auth.uid())
         || jsonb_build_object('status', v_study.status);
end;
$$;

-- Internal: lock and return the caller's assignment (serialises all
-- submissions of the annotator; raises if not theirs or not submittable).
create function annotation_api.lock_own_assignment(p_assignment_id uuid)
returns annotation.assignments
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_uid    uuid := auth.uid();
  v_active boolean;
  v_a      annotation.assignments%rowtype;
  v_status text;
begin
  if v_uid is null then
    raise exception using errcode = '42501', message = 'not_authenticated';
  end if;
  -- Per-annotator mutex: concurrent submissions from several tabs/devices of
  -- the same annotator are processed one at a time.
  select n.active into v_active from annotation.annotators n where n.user_id = v_uid for update;
  if v_active is null then
    raise exception using errcode = '42501', message = 'not_enrolled';
  end if;
  if not v_active then
    raise exception using errcode = '42501', message = 'annotator_inactive';
  end if;
  select a.* into v_a from annotation.assignments a
   where a.assignment_id = p_assignment_id and a.user_id = v_uid;
  if not found then
    -- Same error for "does not exist" and "belongs to someone else".
    raise exception using errcode = 'P0001', message = 'assignment_not_found';
  end if;
  select s.status into v_status from annotation.studies s where s.study_id = v_a.study_id;
  if v_status <> 'frozen' then
    raise exception using errcode = 'P0001', message = 'study_not_open';
  end if;
  return v_a;
end;
$$;

create function annotation_api.submit_q1(p_assignment_id uuid, p_accept boolean, p_ui_version text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_a        annotation.assignments%rowtype;
  v_r        annotation.responses%rowtype;
  v_current  uuid;
begin
  if p_accept is null then
    raise exception using errcode = 'P0001', message = 'answer_required';
  end if;
  if p_ui_version is not null and length(p_ui_version) > 64 then
    raise exception using errcode = 'P0001', message = 'invalid_ui_version';
  end if;
  v_a := annotation_api.lock_own_assignment(p_assignment_id);

  select r.* into v_r from annotation.responses r where r.assignment_id = v_a.assignment_id;
  if found then
    if v_r.q1_accept = p_accept then
      return jsonb_build_object('result', 'already_saved', 'assignment_id', v_r.assignment_id,
                                'q1_accept', v_r.q1_accept, 'q1_submitted_at', v_r.q1_submitted_at);
    end if;
    raise exception using errcode = 'P0001', message = 'q1_conflict',
      detail = 'A different Q1 answer is already saved for this item; Q1 is locked.';
  end if;

  -- Items are answered strictly in queue order.
  select a.assignment_id into v_current
    from annotation.assignments a
    left join annotation.responses r on r.assignment_id = a.assignment_id
   where a.study_id = v_a.study_id and a.user_id = v_a.user_id and r.q2_submitted_at is null
   order by a.queue_position
   limit 1;
  if v_current is distinct from v_a.assignment_id then
    raise exception using errcode = 'P0001', message = 'out_of_order';
  end if;

  insert into annotation.responses (assignment_id, protocol_version, q1_accept, q1_ui_version)
  values (v_a.assignment_id, '', p_accept, p_ui_version)   -- protocol_version/timestamp set by trigger
  returning * into v_r;

  return jsonb_build_object('result', 'saved', 'assignment_id', v_r.assignment_id,
                            'q1_accept', v_r.q1_accept, 'q1_submitted_at', v_r.q1_submitted_at);
end;
$$;

create function annotation_api.submit_q2(p_assignment_id uuid,
                                         p_label_id text default null,
                                         p_exception_code text default null,
                                         p_ui_version text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v_a      annotation.assignments%rowtype;
  v_r      annotation.responses%rowtype;
  v_exc    jsonb;
begin
  if num_nonnulls(p_label_id, p_exception_code) <> 1 then
    raise exception using errcode = 'P0001', message = 'answer_required',
      detail = 'Provide exactly one of p_label_id or p_exception_code.';
  end if;
  if p_ui_version is not null and length(p_ui_version) > 64 then
    raise exception using errcode = 'P0001', message = 'invalid_ui_version';
  end if;
  v_a := annotation_api.lock_own_assignment(p_assignment_id);

  select r.* into v_r from annotation.responses r where r.assignment_id = v_a.assignment_id;
  if not found then
    raise exception using errcode = 'P0001', message = 'q1_required';
  end if;

  if v_r.q2_submitted_at is not null then
    if v_r.q2_label_id is not distinct from p_label_id
       and v_r.q2_exception_code is not distinct from p_exception_code then
      return jsonb_build_object('result', 'already_saved', 'assignment_id', v_r.assignment_id,
                                'q2_label_id', v_r.q2_label_id, 'q2_exception_code', v_r.q2_exception_code,
                                'q2_submitted_at', v_r.q2_submitted_at);
    end if;
    raise exception using errcode = 'P0001', message = 'q2_conflict',
      detail = 'A different Q2 answer is already saved for this item; Q2 is locked.';
  end if;

  if p_label_id is not null and not (p_label_id = any (v_a.candidate_order)) then
    raise exception using errcode = 'P0001', message = 'invalid_candidate';
  end if;
  if p_exception_code is not null then
    select s.exception_options into v_exc from annotation.studies s where s.study_id = v_a.study_id;
    if not exists (select 1 from jsonb_array_elements(v_exc) as e where e.value ->> 'code' = p_exception_code) then
      raise exception using errcode = 'P0001', message = 'invalid_exception_code';
    end if;
  end if;

  update annotation.responses
     set q2_label_id = p_label_id,
         q2_exception_code = p_exception_code,
         q2_ui_version = p_ui_version      -- q2_submitted_at set by trigger
   where assignment_id = v_a.assignment_id and q2_submitted_at is null
  returning * into v_r;

  return jsonb_build_object('result', 'saved', 'assignment_id', v_r.assignment_id,
                            'q2_label_id', v_r.q2_label_id, 'q2_exception_code', v_r.q2_exception_code,
                            'q2_submitted_at', v_r.q2_submitted_at);
end;
$$;

-- -----------------------------------------------------------------------------
-- Public Data API surface: SECURITY INVOKER wrappers only
-- -----------------------------------------------------------------------------
create function public.annotation_get_task(p_study_id text)
returns jsonb language sql stable security invoker set search_path = ''
as $$ select annotation_api.get_task(p_study_id) $$;

create function public.annotation_get_progress(p_study_id text)
returns jsonb language sql stable security invoker set search_path = ''
as $$ select annotation_api.get_progress(p_study_id) $$;

create function public.annotation_submit_q1(p_assignment_id uuid, p_accept boolean, p_ui_version text default null)
returns jsonb language sql volatile security invoker set search_path = ''
as $$ select annotation_api.submit_q1(p_assignment_id, p_accept, p_ui_version) $$;

create function public.annotation_submit_q2(p_assignment_id uuid,
                                           p_label_id text default null,
                                           p_exception_code text default null,
                                           p_ui_version text default null)
returns jsonb language sql volatile security invoker set search_path = ''
as $$ select annotation_api.submit_q2(p_assignment_id, p_label_id, p_exception_code, p_ui_version) $$;

comment on function public.annotation_get_task(text) is 'Atlas annotation: current task of the signed-in annotator.';
comment on function public.annotation_get_progress(text) is 'Atlas annotation: progress of the signed-in annotator.';
comment on function public.annotation_submit_q1(uuid, boolean, text) is 'Atlas annotation: save Q1 (idempotent, immutable).';
comment on function public.annotation_submit_q2(uuid, text, text, text) is 'Atlas annotation: save Q2 (idempotent, write-once).';

-- -----------------------------------------------------------------------------
-- Privileges (explicit; Supabase default privileges grant EXECUTE on new
-- functions and ALL on new public tables to anon/authenticated/service_role)
-- -----------------------------------------------------------------------------
revoke all on schema annotation from public, anon, authenticated, service_role;
revoke all on all tables    in schema annotation from public, anon, authenticated, service_role;
revoke all on all sequences in schema annotation from public, anon, authenticated, service_role;
revoke all on all functions in schema annotation from public, anon, authenticated, service_role;

revoke all on schema annotation_api from public, anon, authenticated, service_role;
revoke all on all functions in schema annotation_api from public, anon, authenticated, service_role;
grant usage on schema annotation_api to authenticated;
grant execute on function annotation_api.get_task(text)                     to authenticated;
grant execute on function annotation_api.get_progress(text)                 to authenticated;
grant execute on function annotation_api.submit_q1(uuid, boolean, text)     to authenticated;
grant execute on function annotation_api.submit_q2(uuid, text, text, text)  to authenticated;
-- Internal helpers are called from the definer functions above (as owner).
-- They are not granted to any API role.

revoke all on function public.annotation_get_task(text)                    from public, anon, authenticated, service_role;
revoke all on function public.annotation_get_progress(text)                from public, anon, authenticated, service_role;
revoke all on function public.annotation_submit_q1(uuid, boolean, text)    from public, anon, authenticated, service_role;
revoke all on function public.annotation_submit_q2(uuid, text, text, text) from public, anon, authenticated, service_role;
grant execute on function public.annotation_get_task(text)                    to authenticated;
grant execute on function public.annotation_get_progress(text)                to authenticated;
grant execute on function public.annotation_submit_q1(uuid, boolean, text)    to authenticated;
grant execute on function public.annotation_submit_q2(uuid, text, text, text) to authenticated;
