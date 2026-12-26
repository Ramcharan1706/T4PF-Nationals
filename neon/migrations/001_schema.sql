-- Neon / standard PostgreSQL schema. Apply as the migration owner.
begin;
-- gen_random_uuid() is built into supported PostgreSQL versions (13+).

do $$ begin
  create type public.app_role as enum ('therapist','caregiver','child','admin');
exception when duplicate_object then null;
end $$;

do $$ begin
  create type public.practice_tier as enum ('Isolation','Whole Word','Sentence');
exception when duplicate_object then null;
end $$;

create table if not exists public.organizations (
  id uuid primary key default gen_random_uuid(),
  name text not null,
  created_at timestamptz not null default now()
);

create table if not exists public.users (
  id uuid primary key,
  name text not null,
  email text not null,
  role public.app_role not null,
  organization_id uuid not null references public.organizations(id),
  created_at timestamptz not null default now()
);

create table if not exists public.organization_members (
  organization_id uuid not null references public.organizations(id) on delete cascade,
  user_id uuid not null references public.users(id) on delete cascade,
  primary key (organization_id, user_id)
);

create table if not exists public.children (
  id uuid primary key default gen_random_uuid(),
  name text not null,
  age integer not null check (age between 1 and 18),
  organization_id uuid not null references public.organizations(id),
  therapist_id uuid not null references public.users(id),
  user_id uuid references public.users(id),
  mastery numeric(5,2) not null default 0 check (mastery between 0 and 100),
  adherence numeric(5,2) not null default 0 check (adherence between 0 and 100),
  last_practice timestamptz,
  created_at timestamptz not null default now()
);

create table if not exists public.therapist_child (
  therapist_id uuid not null references public.users(id) on delete cascade,
  child_id uuid not null references public.children(id) on delete cascade,
  primary key (therapist_id, child_id)
);

create table if not exists public.caregiver_child (
  caregiver_id uuid not null references public.users(id) on delete cascade,
  child_id uuid not null references public.children(id) on delete cascade,
  primary key (caregiver_id, child_id)
);

create table if not exists public.sounds (
  id uuid primary key default gen_random_uuid(),
  symbol text unique not null,
  name text,
  created_at timestamptz not null default now()
);

create table if not exists public.words (
  id uuid primary key default gen_random_uuid(),
  word text not null,
  phonemes text[] not null default '{}',
  target_sound text not null,
  word_position text not null,
  syllable_count integer not null default 1,
  difficulty text not null default 'Everyday',
  age_band text not null default '5-9',
  tier public.practice_tier not null default 'Whole Word',
  child_friendly boolean not null default true,
  active boolean not null default true,
  created_at timestamptz not null default now()
);

create table if not exists public.word_targets (
  id uuid primary key default gen_random_uuid(),
  word_id uuid not null references public.words(id) on delete cascade,
  target_sound text not null,
  word_position text not null
);

create table if not exists public.exercises (
  id uuid primary key default gen_random_uuid(),
  word_id uuid references public.words(id),
  title text not null,
  tier public.practice_tier not null,
  active boolean not null default true,
  created_at timestamptz not null default now()
);

create table if not exists public.therapy_plans (
  id uuid primary key default gen_random_uuid(),
  child_id uuid not null references public.children(id) on delete cascade,
  therapist_id uuid not null references public.users(id),
  tier public.practice_tier not null,
  cadence_per_week integer not null check (cadence_per_week between 1 and 7),
  review_date date not null,
  cue text not null default '',
  adaptive_recommended_tier public.practice_tier not null,
  therapist_override_tier public.practice_tier,
  active boolean not null default true,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists public.therapy_plan_targets (
  id uuid primary key default gen_random_uuid(),
  therapy_plan_id uuid not null references public.therapy_plans(id) on delete cascade,
  target_sound text not null,
  position text not null,
  word_ids uuid[] not null default '{}'
);

create table if not exists public.sessions (
  id uuid primary key default gen_random_uuid(),
  child_id uuid not null references public.children(id) on delete cascade,
  started_at timestamptz not null default now(),
  completed_at timestamptz
);

create table if not exists public.attempts (
  id uuid primary key default gen_random_uuid(),
  session_id uuid not null references public.sessions(id) on delete cascade,
  child_id uuid not null references public.children(id) on delete cascade,
  word text not null,
  target_sound text not null,
  score numeric(5,2) not null check (score between 0 and 100),
  transcription text,
  transcription_status text not null default 'pending',
  scoring_status text not null default 'pending',
  duration_ms integer,
  audio_path text,
  created_at timestamptz not null default now()
);

create table if not exists public.progress_snapshots (
  id uuid primary key default gen_random_uuid(),
  child_id uuid not null references public.children(id) on delete cascade,
  mastery numeric(5,2) not null,
  average_score numeric(5,2) not null,
  recent_average numeric(5,2) not null,
  current_tier public.practice_tier not null,
  recommended_tier public.practice_tier not null,
  created_at timestamptz not null default now()
);

create table if not exists public.review_queue (
  id uuid primary key default gen_random_uuid(),
  child_id uuid not null references public.children(id) on delete cascade,
  priority text not null,
  reason text not null,
  status text not null default 'open',
  due_date date,
  reviewed_by uuid references public.users(id),
  reviewed_at timestamptz
);

create table if not exists public.therapist_notes (
  id uuid primary key default gen_random_uuid(),
  child_id uuid not null references public.children(id) on delete cascade,
  therapist_id uuid not null references public.users(id),
  note text not null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table if not exists public.messages (
  id uuid primary key default gen_random_uuid(),
  child_id uuid not null references public.children(id) on delete cascade,
  sender_user_id uuid not null references public.users(id),
  recipient_user_id uuid not null references public.users(id),
  body text not null,
  created_at timestamptz not null default now()
);

create table if not exists public.audit_logs (
  id uuid primary key default gen_random_uuid(),
  organization_id uuid not null references public.organizations(id),
  actor_user_id uuid not null references public.users(id),
  action text not null,
  resource_type text not null,
  resource_id uuid,
  timestamp timestamptz not null default now(),
  metadata jsonb not null default '{}'
);

create table if not exists public.usage_events (
  id uuid primary key default gen_random_uuid(),
  organization_id uuid not null references public.organizations(id),
  child_id uuid references public.children(id),
  event_type text not null,
  quantity numeric not null default 1,
  estimated_cost numeric(12,4) not null default 0,
  created_at timestamptz not null default now()
);

create table if not exists public.cost_rates (
  id uuid primary key default gen_random_uuid(),
  event_type text unique not null,
  unit_cost numeric(12,6) not null default 0
);

create index if not exists idx_children_org on public.children(organization_id);
create index if not exists idx_children_therapist on public.children(therapist_id);
create index if not exists idx_therapist_child_child on public.therapist_child(child_id);
create index if not exists idx_caregiver_child_child on public.caregiver_child(child_id);
create index if not exists idx_messages_child_created on public.messages(child_id, created_at desc);
create index if not exists idx_attempts_child_created on public.attempts(child_id, created_at desc);
create index if not exists idx_attempts_session on public.attempts(session_id);
create index if not exists idx_plans_child_active on public.therapy_plans(child_id, active);
create index if not exists idx_review_status on public.review_queue(status, due_date);
create index if not exists idx_audit_org_timestamp on public.audit_logs(organization_id, timestamp desc);

create table if not exists public.tongue_placements (
  id uuid primary key default gen_random_uuid(),
  target_sound text not null,
  title text not null,
  tongue_position text not null,
  mouth_position text not null default '',
  airflow text not null,
  voice text not null,
  cue text not null,
  caution text,
  language text not null default 'en',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index if not exists idx_tongue_placements_sound_language on public.tongue_placements(target_sound, language);
create table if not exists public.consents (
  id uuid primary key default gen_random_uuid(),
  child_id uuid not null references public.children(id) on delete cascade,
  organization_id uuid not null references public.organizations(id) on delete cascade,
  granted_by uuid not null references public.users(id),
  consent_type text not null,
  granted boolean not null,
  expires_at timestamptz,
  created_at timestamptz not null default now()
);

create table if not exists public.data_retention_events (
  id uuid primary key default gen_random_uuid(),
  child_id uuid not null references public.children(id) on delete cascade,
  organization_id uuid not null references public.organizations(id) on delete cascade,
  action text not null check (action in ('scheduled','deleted','exported','deactivated')),
  actor_user_id uuid not null references public.users(id),
  created_at timestamptz not null default now()
);

-- Supabase Auth IDs are retained as external identifiers. No auth/storage schema
-- is installed in Neon. All application access must go through the FastAPI API.
alter table public.users add column if not exists username text;
alter table public.children add column if not exists active boolean not null default true;
alter table public.attempts add column if not exists word_position text not null default 'Initial';
alter table public.therapy_plan_targets add column if not exists sort_order integer not null default 0;
create unique index if not exists users_email_lower_idx on public.users(lower(email));
create unique index if not exists users_username_lower_idx on public.users(lower(username)) where username is not null;
create unique index if not exists words_curriculum_natural_key_idx on public.words(word, target_sound, word_position);
create unique index if not exists children_one_account_idx on public.children(user_id) where user_id is not null;
create unique index if not exists therapy_plans_one_active_idx on public.therapy_plans(child_id) where active;
create index if not exists idx_children_org_active on public.children(organization_id,active);
create index if not exists idx_users_org_role on public.users(organization_id,role);
create index if not exists idx_plans_therapist on public.therapy_plans(therapist_id);
create index if not exists idx_consents_child_kind_created on public.consents(child_id,consent_type,created_at desc);
create index if not exists idx_sessions_child_started on public.sessions(child_id,started_at desc);
create index if not exists idx_progress_child_created on public.progress_snapshots(child_id,created_at desc);
create index if not exists idx_notes_child_created on public.therapist_notes(child_id,created_at desc);
create index if not exists idx_targets_plan on public.therapy_plan_targets(therapy_plan_id);
-- Prevent attempts attaching a session belonging to another child.
create unique index if not exists sessions_id_child_unique on public.sessions(id,child_id);
do $$ begin
  alter table public.attempts add constraint attempts_session_child_fk foreign key (session_id,child_id) references public.sessions(id,child_id);
exception when duplicate_object then null;
end $$;
-- No public/anonymous access. The deployer grants only required privileges
-- to a dedicated application login role, never to a browser.
revoke all on all tables in schema public from public;

commit;
