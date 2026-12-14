-- Lame Genie Live: audience interaction for Genius SetList Mobile.
-- Run this once in the Supabase SQL Editor. It is safe to run again (nothing is lost).
-- The admin hash below is filled in by the companion app ("Copy setup SQL"): it is a hash, not the key itself.

create schema if not exists private;

create table if not exists private.lg_state (
  id         int primary key default 1 check (id = 1),
  admin_hash text,
  open_until timestamptz,
  chat_on    boolean not null default true,
  photos_on  boolean not null default true,
  emojis_on  boolean not null default true,
  words      text[]  not null default '{}'
);
insert into private.lg_state (id) values (1) on conflict do nothing;
update private.lg_state set admin_hash = '{{ADMIN_HASH}}' where id = 1;

create table if not exists private.lg_items (
  id      bigint generated always as identity primary key,
  kind    text not null check (kind in ('chat', 'emoji', 'photo')),
  device  text not null,
  ip      text,
  name    text not null,
  body    text not null,          -- the message, the emoji, or the photo as base64 JPEG
  n       int  not null default 1,
  hidden  boolean not null default false,
  created timestamptz not null default now()
);
create index if not exists lg_items_device on private.lg_items (device, kind, created);
create index if not exists lg_items_created on private.lg_items (created);

create table if not exists private.lg_blocked (device text primary key, created timestamptz not null default now());

create or replace function private.lg_ip() returns text
language plpgsql stable as $$
declare h json;
begin
  begin
    h := current_setting('request.headers', true)::json;
  exception when others then
    return null;
  end;
  if h is null then return null; end if;
  return coalesce(nullif(h->>'cf-connecting-ip', ''), nullif(h->>'x-real-ip', ''),
                  nullif(trim(split_part(coalesce(h->>'x-forwarded-for', ''), ',', 1)), ''));
end $$;

-- The checks every submission goes through. Raises with a short code the audience page turns into words.
create or replace function private.lg_guard(p_device text, p_name text, p_kind text, p_gap numeric, p_ip_per_min int)
returns text
language plpgsql security definer set search_path = '' as $$
declare s private.lg_state; v_name text; v_ip text := private.lg_ip();
begin
  select * into s from private.lg_state where id = 1;
  if s.open_until is null or s.open_until <= now() then raise exception 'closed'; end if;
  if (p_kind = 'chat' and not s.chat_on) or (p_kind = 'photo' and not s.photos_on) or (p_kind = 'emoji' and not s.emojis_on) then
    raise exception 'off';
  end if;
  if p_device is null or length(p_device) not between 8 and 64 then raise exception 'bad device'; end if;
  v_name := left(btrim(regexp_replace(coalesce(p_name, ''), '\s+', ' ', 'g')), 24);
  if v_name = '' then raise exception 'name'; end if;
  if exists (select 1 from private.lg_blocked b where b.device = p_device) then raise exception 'blocked'; end if;
  perform pg_advisory_xact_lock(hashtext(p_device));
  if exists (select 1 from private.lg_items i where i.device = p_device and i.kind = p_kind
             and i.created > clock_timestamp() - make_interval(secs => p_gap::double precision)) then
    raise exception 'too fast';
  end if;
  -- per network address (a whole venue can share one, so it is generous) and for the show as a whole
  if v_ip is not null and (select count(*) from private.lg_items i where i.ip = v_ip and i.kind = p_kind
                           and i.created > now() - interval '1 minute') >= p_ip_per_min then
    raise exception 'busy';
  end if;
  if (select count(*) from private.lg_items i where i.created > now() - interval '1 minute') >= 900 then
    raise exception 'busy';
  end if;
  return v_name;
end $$;

-- Blocked words (set from the SetList app) come out as ***.
create or replace function private.lg_clean(p_text text) returns text
language plpgsql security definer set search_path = '' as $$
declare w text; t text := p_text;
begin
  for w in select unnest(words) from private.lg_state where id = 1 loop
    if btrim(w) <> '' then
      t := regexp_replace(t, regexp_replace(btrim(w), '([^a-zA-Z0-9 ])', '\\\1', 'g'), '***', 'gi');
    end if;
  end loop;
  return t;
end $$;

create or replace function public.lg_send_chat(p_device text, p_name text, p_text text) returns bigint
language plpgsql security definer set search_path = '' as $$
declare v_name text; v_text text; v_id bigint;
begin
  v_name := private.lg_guard(p_device, p_name, 'chat', 2.5, 120);
  v_text := left(btrim(regexp_replace(coalesce(p_text, ''), '\s+', ' ', 'g')), 140);
  if v_text = '' then raise exception 'empty'; end if;
  insert into private.lg_items (kind, device, ip, name, body)
  values ('chat', p_device, private.lg_ip(), private.lg_clean(v_name), private.lg_clean(v_text)) returning id into v_id;
  return v_id;
end $$;

create or replace function public.lg_send_emoji(p_device text, p_name text, p_emoji text, p_n int) returns bigint
language plpgsql security definer set search_path = '' as $$
declare v_name text; v_id bigint;
begin
  v_name := private.lg_guard(p_device, p_name, 'emoji', 0.7, 900);
  if p_emoji is null or not (p_emoji = any (array['🤘','🔥','❤️','👏','😂','🎉','🎮','⭐','🍄','🎸'])) then
    raise exception 'emoji';
  end if;
  insert into private.lg_items (kind, device, ip, name, body, n)
  values ('emoji', p_device, private.lg_ip(), private.lg_clean(v_name), p_emoji, least(greatest(coalesce(p_n, 1), 1), 10))
  returning id into v_id;
  return v_id;
end $$;

create or replace function public.lg_send_photo(p_device text, p_name text, p_photo text) returns bigint
language plpgsql security definer set search_path = '' as $$
declare v_name text; v_id bigint;
begin
  v_name := private.lg_guard(p_device, p_name, 'photo', 20, 40);
  if p_photo is null or length(p_photo) not between 100 and 400000 or left(p_photo, 4) <> '/9j/'
     or p_photo !~ '^[A-Za-z0-9+/]+={0,2}$' then
    raise exception 'photo';
  end if;
  insert into private.lg_items (kind, device, ip, name, body)
  values ('photo', p_device, private.lg_ip(), private.lg_clean(v_name), p_photo) returning id into v_id;
  return v_id;
end $$;

-- What a phone polls: is the show open, and the chat since the last id it has (plus which ids are still visible,
-- so a removed message disappears from phones too).
create or replace function public.lg_public(p_after bigint default 0) returns json
language plpgsql security definer set search_path = '' as $$
declare s private.lg_state; v_open boolean; v json;
begin
  select * into s from private.lg_state where id = 1;
  v_open := s.open_until is not null and s.open_until > now();
  with recent as (
    select i.id, i.name, i.body from private.lg_items i
    where v_open and i.kind = 'chat' and not i.hidden and i.created > now() - interval '8 hours'
    order by i.id desc limit 30
  )
  select json_build_object(
    'open', v_open, 'chat_on', s.chat_on, 'photos_on', s.photos_on, 'emojis_on', s.emojis_on,
    'ids', coalesce((select json_agg(r.id order by r.id) from recent r), '[]'::json),
    'chat', coalesce((select json_agg(json_build_object('id', r.id, 'name', r.name, 'text', r.body) order by r.id)
                      from recent r where r.id > coalesce(p_after, 0)), '[]'::json)
  ) into v;
  return v;
end $$;

-- ── Band only (needs the admin key, which only the companion app has) ─────────────────────────────
create or replace function private.lg_admin(p_key text) returns void
language plpgsql security definer set search_path = '' as $$
begin
  if not exists (select 1 from private.lg_state s where s.id = 1
                 and s.admin_hash = encode(sha256(convert_to(coalesce(p_key, ''), 'UTF8')), 'hex')) then
    raise exception 'not allowed';
  end if;
end $$;

-- p_after < 0: the latest 40 (when the companion starts). Otherwise the items after that id, oldest first,
-- minus the ids the companion already holds (so a photo is only downloaded once).
create or replace function public.lg_mod_feed(p_key text, p_after bigint, p_have bigint[] default '{}') returns json
language plpgsql security definer set search_path = '' as $$
declare s private.lg_state; v_items json;
begin
  perform private.lg_admin(p_key);
  select * into s from private.lg_state where id = 1;
  delete from private.lg_items where kind = 'photo' and created < now() - interval '30 days';
  if p_after < 0 then
    select coalesce(json_agg(x order by x.id), '[]'::json) into v_items from (
      select i.id, i.kind, i.device, i.name, i.body, i.n, extract(epoch from now() - i.created)::int as age
      from private.lg_items i where not i.hidden and i.kind <> 'emoji' and i.created > now() - interval '12 hours'
      order by i.id desc limit 40) x;
  else
    select coalesce(json_agg(x order by x.id), '[]'::json) into v_items from (
      select i.id, i.kind, i.device, i.name, i.body, i.n, extract(epoch from now() - i.created)::int as age
      from private.lg_items i where not i.hidden and i.id > p_after and not (i.id = any (coalesce(p_have, '{}'))) and i.created > now() - interval '12 hours'
      order by i.id limit 60) x;
  end if;
  return json_build_object(
    'open', s.open_until is not null and s.open_until > now(),
    'chat_on', s.chat_on, 'photos_on', s.photos_on, 'emojis_on', s.emojis_on,
    'words', s.words, 'blocked', (select count(*) from private.lg_blocked), 'items', v_items);
end $$;

create or replace function public.lg_mod_set(p_key text, p_open boolean default null, p_chat boolean default null,
  p_photos boolean default null, p_emojis boolean default null, p_words text[] default null) returns void
language plpgsql security definer set search_path = '' as $$
begin
  perform private.lg_admin(p_key);
  update private.lg_state set
    open_until = case when p_open is null then open_until when p_open then now() + interval '8 hours' else null end,
    chat_on = coalesce(p_chat, chat_on), photos_on = coalesce(p_photos, photos_on),
    emojis_on = coalesce(p_emojis, emojis_on), words = coalesce(p_words, words)
  where id = 1;
end $$;

create or replace function public.lg_mod_hide(p_key text, p_id bigint) returns void
language plpgsql security definer set search_path = '' as $$
begin
  perform private.lg_admin(p_key);
  update private.lg_items set hidden = true where id = p_id;
end $$;

-- Blocks that phone and takes down everything it sent.
create or replace function public.lg_mod_block(p_key text, p_device text) returns void
language plpgsql security definer set search_path = '' as $$
begin
  perform private.lg_admin(p_key);
  insert into private.lg_blocked (device) values (p_device) on conflict do nothing;
  update private.lg_items set hidden = true where device = p_device;
end $$;

create or replace function public.lg_mod_unblock(p_key text) returns void
language plpgsql security definer set search_path = '' as $$
begin
  perform private.lg_admin(p_key);
  delete from private.lg_blocked;
end $$;

-- Deletes every message and photo (not the blocked list or the settings).
create or replace function public.lg_mod_clear(p_key text) returns void
language plpgsql security definer set search_path = '' as $$
begin
  perform private.lg_admin(p_key);
  delete from private.lg_items where true;
end $$;

revoke all on schema private from anon, authenticated;
revoke all on all tables in schema private from anon, authenticated;
do $$
declare f text;
begin
  foreach f in array array[
    'public.lg_send_chat(text,text,text)', 'public.lg_send_emoji(text,text,text,int)',
    'public.lg_send_photo(text,text,text)', 'public.lg_public(bigint)', 'public.lg_mod_feed(text,bigint,bigint[])',
    'public.lg_mod_set(text,boolean,boolean,boolean,boolean,text[])', 'public.lg_mod_hide(text,bigint)',
    'public.lg_mod_block(text,text)', 'public.lg_mod_unblock(text)', 'public.lg_mod_clear(text)']
  loop
    execute format('revoke all on function %s from public', f);
    execute format('grant execute on function %s to anon, authenticated', f);
  end loop;
end $$;

notify pgrst, 'reload schema';
