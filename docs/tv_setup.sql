-- ============================================================================
-- TV Guardian (Mi Box "My TV Time") — run ONCE in Supabase → SQL Editor.
-- Safe to re-run. Does not change any Browser Guardian table behaviour, except
-- that rows for TV devices (device_id 'tv-%') can no longer be inserted into
-- remote_commands directly with the public anon key: they must go through
-- tv_command(), which checks the dashboard password.
-- ============================================================================

create extension if not exists pgcrypto with schema extensions;

-- 1. Live status pushed by the TV every ~10-30 s ------------------------------
create table if not exists tv_status (
  device_id      text primary key,
  device_name    text,
  android_user   integer,              -- 10 = Kichu's restricted profile, 0 = parent profile
  fg_package     text,
  fg_label       text,
  fg_since       timestamptz,
  used_secs      integer,
  limit_mins     integer,
  bonus_mins     integer,
  remaining_secs integer,
  state          text,                 -- ok | timesup | paused | cutoff
  blocked_apps   text[] default '{}',
  guard_unlocked boolean,
  app_secs       jsonb default '{}',   -- {"com.google.android.youtube.tv": {"label":"YouTube","secs":1234}}
  app_version    text,
  last_updated   timestamptz default now()
);

alter table tv_status enable row level security;
drop policy if exists tv_status_read   on tv_status;
drop policy if exists tv_status_insert on tv_status;
drop policy if exists tv_status_update on tv_status;
create policy tv_status_read   on tv_status for select using (true);
create policy tv_status_insert on tv_status for insert with check (device_id like 'tv-%');
create policy tv_status_update on tv_status for update using (device_id like 'tv-%') with check (device_id like 'tv-%');

-- 2. Dashboard password (bcrypt hash; no policies = unreadable via the API) ----
create table if not exists tv_secrets (
  id          integer primary key default 1 check (id = 1),
  pw_hash     text not null,
  fails       integer not null default 0,
  lock_until  timestamptz
);
alter table tv_secrets enable row level security;

-- 3. Block direct TV command inserts with the public key -----------------------
drop policy if exists tv_cmd_no_direct_insert on remote_commands;
create policy tv_cmd_no_direct_insert on remote_commands
  as restrictive for insert to anon, authenticated
  with check (device_id not like 'tv-%');

-- ...and an existing row cannot be edited into a pending TV command either.
-- (The TV itself only ever updates its rows to status 'executed'.)
drop policy if exists tv_cmd_no_pending_edit on remote_commands;
create policy tv_cmd_no_pending_edit on remote_commands
  as restrictive for update to anon, authenticated
  using (true)
  with check (device_id not like 'tv-%' or status <> 'pending');

-- 4. Password check with lockout: 5 wrong tries -> locked for 15 minutes --------
create or replace function tv_check_password(p_password text)
returns text language plpgsql security definer
set search_path = public, extensions as $$
declare s tv_secrets%rowtype;
begin
  select * into s from tv_secrets where id = 1 for update;
  if not found then return 'not_configured'; end if;
  if s.lock_until is not null and s.lock_until > now() then return 'locked'; end if;
  if crypt(p_password, s.pw_hash) = s.pw_hash then
    update tv_secrets set fails = 0, lock_until = null where id = 1;
    return 'ok';
  end if;
  update tv_secrets
     set fails = s.fails + 1,
         lock_until = case when s.fails + 1 >= 5 then now() + interval '15 minutes' else null end
   where id = 1;
  return 'wrong';
end $$;

-- 5. The only way to send a TV command ----------------------------------------
create or replace function tv_command(p_password text, p_device text, p_command text,
                                      p_params jsonb default '{}'::jsonb)
returns text language plpgsql security definer
set search_path = public, extensions as $$
declare r text;
begin
  r := tv_check_password(p_password);
  if r <> 'ok' then return r; end if;
  if p_device not like 'tv-%' then return 'bad_device'; end if;
  if p_command not in ('add','set_limit','reset','block','unblock','pause','resume',
                       'to_kid_profile','message') then
    return 'bad_command';
  end if;
  insert into remote_commands (device_id, command, params, status)
  values (p_device, p_command, coalesce(p_params, '{}'::jsonb), 'pending');
  return 'ok';
end $$;

revoke all on function tv_check_password(text) from public;
revoke all on function tv_command(text, text, text, jsonb) from public;
grant execute on function tv_check_password(text) to anon, authenticated;
grant execute on function tv_command(text, text, text, jsonb) to anon, authenticated;

-- 6. SET YOUR DASHBOARD PASSWORD — replace the text inside the quotes, then run.
--    Use something different from the TV PIN (Kichu has seen that one typed).
insert into tv_secrets (id, pw_hash)
values (1, extensions.crypt('CHANGE_ME_TO_YOUR_PASSWORD', extensions.gen_salt('bf')))
on conflict (id) do update set pw_hash = excluded.pw_hash, fails = 0, lock_until = null;
