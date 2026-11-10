-- Accounts, per-user storage and quotas for SciComAgent.
-- Spec: docs/superpowers/specs/2026-11-09-database-and-accounts-design.md
--
-- The backend talks to this database with the service-role key and enforces
-- ownership itself (api/ownership.py). The RLS policies below are the second
-- wall: they decide what a browser holding a user's JWT could read directly.

-- ---------------------------------------------------------------------------
-- profiles: one row per auth user, created by trigger
-- ---------------------------------------------------------------------------
create table public.profiles (
  id            uuid primary key references auth.users (id) on delete cascade,
  email         text not null default '',
  role          text not null default 'pending'
                check (role in ('admin', 'member', 'demo', 'pending')),
  is_anonymous  boolean not null default false,
  daily_runs    integer,
  daily_images  integer,
  daily_calls   integer,
  created_at    timestamptz not null default now()
);

-- Invited users become members, anonymous guests become demo, anyone else who
-- manages to sign up is pending (no access, no quota). Sign-up stays enabled
-- in Supabase because disabling it would also block anonymous sign-in.
create or replace function public.handle_new_user()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
begin
  insert into public.profiles (id, email, role, is_anonymous)
  values (
    new.id,
    coalesce(new.email, ''),
    case
      when coalesce(new.is_anonymous, false) then 'demo'
      when new.invited_at is not null then 'member'
      else 'pending'
    end,
    coalesce(new.is_anonymous, false)
  );
  return new;
end;
$$;

create trigger on_auth_user_created
  after insert on auth.users
  for each row execute function public.handle_new_user();

-- Admin check that does not recurse through the profiles policies.
create or replace function public.is_admin()
returns boolean
language sql
stable
security definer
set search_path = public
as $$
  select exists (select 1 from public.profiles where id = auth.uid() and role = 'admin');
$$;

-- ---------------------------------------------------------------------------
-- runs and the human work attached to them
-- ---------------------------------------------------------------------------
-- runs.user_id has no foreign key on purpose: deleting a guest must keep the
-- runs the admin marked as samples.
create table public.runs (
  session_id         text primary key,
  user_id            uuid not null,
  kind               text not null default 'run' check (kind in ('run', 'redraft')),
  parent_session_id  text,
  status             text not null default 'running',
  title              text not null default '',
  source             text not null default '',
  language           text not null default '',
  platforms          text[] not null default '{}',
  request            jsonb,
  output             jsonb,
  card               jsonb,
  progress           jsonb not null default '[]'::jsonb,
  channel            text not null default 'board' check (channel in ('board', 'mcp')),
  is_sample          boolean not null default false,
  created_at         timestamptz not null default now(),
  finished_at        timestamptz
);
create index runs_user_created on public.runs (user_id, created_at desc);
create index runs_samples on public.runs (created_at desc) where is_sample;

create table public.reviews (
  session_id  text not null references public.runs (session_id) on delete cascade,
  platform    text not null,
  user_id     uuid not null,
  decisions   jsonb not null default '{}'::jsonb,
  text        text not null default '',
  updated_at  timestamptz not null default now(),
  primary key (session_id, platform)
);

create table public.conversations (
  session_id  text primary key references public.runs (session_id) on delete cascade,
  user_id     uuid not null,
  messages    jsonb not null default '[]'::jsonb,
  updated_at  timestamptz not null default now()
);

create table public.feedback (
  id          bigint generated always as identity primary key,
  session_id  text not null,
  user_id     uuid not null,
  payload     jsonb not null,
  created_at  timestamptz not null default now()
);

create table public.usage_events (
  id          bigint generated always as identity primary key,
  user_id     uuid not null,
  kind        text not null check (kind in ('run', 'image', 'call')),
  n           integer not null check (n >= 0),
  session_id  text,
  is_demo     boolean not null default false,
  created_at  timestamptz not null default now()
);
create index usage_user_kind_time on public.usage_events (user_id, kind, created_at);
create index usage_demo_kind_time on public.usage_events (kind, created_at) where is_demo;

create table public.app_settings (
  id      integer primary key default 1 check (id = 1),
  "values" jsonb not null default '{}'::jsonb
);
insert into public.app_settings (id) values (1);

-- ---------------------------------------------------------------------------
-- try_charge: check the limit and record usage in one serialized statement
-- ---------------------------------------------------------------------------
create or replace function public.try_charge(
  p_user uuid,
  p_kind text,
  p_n integer,
  p_limit integer,
  p_since timestamptz,
  p_session text,
  p_demo_cap integer,
  p_cap_since timestamptz
) returns boolean
language plpgsql
security definer
set search_path = public
as $$
declare
  used integer;
  demo_used integer;
  demo boolean;
begin
  -- Serialize charges of one kind so two requests cannot both take the last unit.
  perform pg_advisory_xact_lock(hashtext('try_charge:' || p_kind));

  if p_limit is not null then
    select coalesce(sum(n), 0) into used
      from usage_events
     where user_id = p_user and kind = p_kind and created_at >= p_since;
    if used + p_n > p_limit then
      return false;
    end if;
  end if;

  if p_demo_cap is not null then
    select coalesce(sum(n), 0) into demo_used
      from usage_events
     where is_demo and kind = p_kind and created_at >= coalesce(p_cap_since, p_since);
    if demo_used + p_n > p_demo_cap then
      return false;
    end if;
  end if;

  select coalesce(role = 'demo', false) into demo from profiles where id = p_user;
  insert into usage_events (user_id, kind, n, session_id, is_demo)
  values (p_user, p_kind, p_n, p_session, coalesce(demo, false));
  return true;
end;
$$;

revoke all on function public.try_charge(uuid, text, integer, integer, timestamptz, text, integer, timestamptz)
  from public, anon, authenticated;
grant execute on function public.try_charge(uuid, text, integer, integer, timestamptz, text, integer, timestamptz)
  to service_role;

-- ---------------------------------------------------------------------------
-- Row-level security
-- ---------------------------------------------------------------------------
alter table public.profiles      enable row level security;
alter table public.runs          enable row level security;
alter table public.reviews       enable row level security;
alter table public.conversations enable row level security;
alter table public.feedback      enable row level security;
alter table public.usage_events  enable row level security;
alter table public.app_settings  enable row level security;

-- profiles: read your own row (admin reads all); nobody changes role or limits
-- from a browser — only the service role (admin view goes through the backend).
create policy profiles_select on public.profiles
  for select to authenticated using (id = auth.uid() or public.is_admin());

-- runs: own rows, samples for every signed-in user, everything for admin.
create policy runs_select on public.runs
  for select to authenticated using (user_id = auth.uid() or is_sample or public.is_admin());
create policy runs_insert on public.runs
  for insert to authenticated with check (user_id = auth.uid() and not is_sample);
create policy runs_update on public.runs
  for update to authenticated using (user_id = auth.uid()) with check (user_id = auth.uid() and not is_sample);

create policy reviews_select on public.reviews
  for select to authenticated using (user_id = auth.uid() or public.is_admin());
create policy reviews_write on public.reviews
  for all to authenticated using (user_id = auth.uid()) with check (user_id = auth.uid());

create policy conversations_select on public.conversations
  for select to authenticated using (user_id = auth.uid() or public.is_admin());
create policy conversations_write on public.conversations
  for all to authenticated using (user_id = auth.uid()) with check (user_id = auth.uid());

create policy feedback_select on public.feedback
  for select to authenticated using (user_id = auth.uid() or public.is_admin());
create policy feedback_insert on public.feedback
  for insert to authenticated with check (user_id = auth.uid());

-- usage: readable, never writable from a browser (try_charge is service-only).
create policy usage_select on public.usage_events
  for select to authenticated using (user_id = auth.uid() or public.is_admin());

-- app_settings: readable by signed-in users; written only by the service role.
create policy app_settings_select on public.app_settings
  for select to authenticated using (true);

-- ---------------------------------------------------------------------------
-- Storage: private buckets, objects under <user_id>/<session_id>/<file>
-- ---------------------------------------------------------------------------
insert into storage.buckets (id, name, public)
values ('images', 'images', false), ('uploads', 'uploads', false)
on conflict (id) do nothing;

create policy storage_select_own on storage.objects
  for select to authenticated
  using (
    bucket_id in ('images', 'uploads')
    and ((storage.foldername(name))[1] = auth.uid()::text or public.is_admin())
  );
create policy storage_insert_own on storage.objects
  for insert to authenticated
  with check (
    bucket_id in ('images', 'uploads')
    and (storage.foldername(name))[1] = auth.uid()::text
  );
