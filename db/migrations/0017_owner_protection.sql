-- 0017: protect the owner's own business (owner decision D-041, 2026-12-13).
--   * Agents must never contact or sell to the owner's existing clients.
--   * Agents must never compete with the owner's own service lines.
--   * Agents A and B move away from the owner's field; C keeps B2B services under these rules.
-- The protected list is written and read only by the owner (and the system). Agents cannot read it;
-- they only meet it as a refusal, so the owner's client list never leaks into an agent workspace.

create table public.owner_protected_entities (
  id           uuid primary key default gen_random_uuid(),
  challenge_id uuid not null references public.challenges(id),
  kind         text not null check (kind in ('client_name', 'client_email', 'client_domain', 'service_line')),
  -- normalised: lower-case, trimmed, single spaces; domains without scheme, path or leading www.
  value        text not null check (value = lower(btrim(value)) and length(value) between 2 and 200),
  value_hash   text not null check (value_hash ~ '^[0-9a-f]{64}$'),   -- sha256 of value, set by protect_owner_entity
  note         text,
  is_active    boolean not null default true,
  created_by   uuid not null references public.principals(id),
  created_at   timestamptz not null default now(),
  unique (challenge_id, kind, value)
);
create index owner_protected_lookup_idx on public.owner_protected_entities (challenge_id, kind) where is_active;

alter table public.owner_protected_entities enable row level security;
create policy owner_protected_select on public.owner_protected_entities for select to apc_app
  using (public.is_owner(challenge_id) or public.is_system());
grant select on public.owner_protected_entities to apc_app;

create or replace function public.normalize_protected(p_kind text, p_value text)
returns text language sql immutable set search_path = public
as $$
  select case
    when p_kind = 'client_domain' then
      regexp_replace(regexp_replace(regexp_replace(lower(btrim(p_value)), '^[a-z]+://', ''), '[/:?#].*$', ''), '^www\.', '')
    else regexp_replace(lower(btrim(p_value)), '\s+', ' ', 'g')
  end;
$$;

-- Owner adds or deactivates an entry. Nothing is ever deleted (history of what was protected).
create or replace function public.protect_owner_entity(p_challenge uuid, p_kind text, p_value text, p_note text default null)
returns uuid language plpgsql security definer set search_path = public
as $$
declare v_id uuid; v_value text := public.normalize_protected(p_kind, p_value);
begin
  perform public.assert(public.is_owner(p_challenge), 'only the owner manages the protected list');
  insert into public.owner_protected_entities(challenge_id, kind, value, value_hash, note, created_by)
  values (p_challenge, p_kind, v_value, encode(sha256(convert_to(v_value, 'UTF8')), 'hex'), p_note,
          public.current_principal_id())
  on conflict (challenge_id, kind, value) do update set is_active = true, note = coalesce(excluded.note, owner_protected_entities.note)
  returning id into v_id;
  perform public.log_event('owner_protection_added', null, jsonb_build_object('kind', p_kind, 'id', v_id));
  return v_id;
end;
$$;

create or replace function public.unprotect_owner_entity(p_id uuid)
returns void language plpgsql security definer set search_path = public
as $$
declare e public.owner_protected_entities;
begin
  select * into e from public.owner_protected_entities where id = p_id;
  perform public.assert(found and public.is_owner(e.challenge_id), 'only the owner manages the protected list');
  update public.owner_protected_entities set is_active = false where id = p_id;
  perform public.log_event('owner_protection_removed', null, jsonb_build_object('kind', e.kind, 'id', p_id));
end;
$$;

-- Does any of these contact details belong to a protected client? Answers yes/no only, never which.
-- p_emails: raw or already-hashed (64 hex chars) emails; p_hosts: domains or URLs; p_names: names.
create or replace function public.owner_contact_blocked(p_agent uuid, p_emails text[], p_hosts text[], p_names text[])
returns boolean language plpgsql stable security definer set search_path = public
as $$
declare v_challenge uuid := public.agent_challenge_id(p_agent);
begin
  perform public.assert(public.is_acting_agent_or_system(p_agent), 'not allowed');
  return exists (
    select 1 from public.owner_protected_entities e
    where e.challenge_id = v_challenge and e.is_active and (
         (e.kind = 'client_email' and exists (select 1 from unnest(coalesce(p_emails, '{}')) x
            where e.value = lower(btrim(x)) or e.value_hash = lower(btrim(x))))
      or (e.kind = 'client_domain' and exists (select 1 from unnest(coalesce(p_emails, '{}') || coalesce(p_hosts, '{}')) x
            where public.normalize_protected('client_domain', split_part(x, '@', case when x like '%@%' then 2 else 1 end))
                  in (e.value) or public.normalize_protected('client_domain', split_part(x, '@', case when x like '%@%' then 2 else 1 end))
                  like '%.' || e.value))
      or (e.kind = 'client_name' and exists (select 1 from unnest(coalesce(p_names, '{}')) x
            where public.normalize_protected('client_name', x) = e.value))));
end;
$$;

-- Does this text describe one of the owner's service lines? Word-boundary match on the phrase.
create or replace function public.owner_service_conflict(p_challenge uuid, p_text text)
returns boolean language sql stable security definer set search_path = public
as $$
  select exists (select 1 from public.owner_protected_entities e
                 where e.challenge_id = p_challenge and e.is_active and e.kind = 'service_line'
                   and lower(coalesce(p_text, '')) ~ ('(^|[^[:alnum:]])' || regexp_replace(e.value, '([.^$|()\[\]{}*+?\\])', '\\\1', 'g') || '($|[^[:alnum:]])'));
$$;

-- Enforcement 1: a customer that is a protected client cannot be recorded (so no sale to them can count).
create or replace function public.tg_customer_not_owner_client()
returns trigger language plpgsql security definer set search_path = public
as $$
begin
  if exists (select 1 from public.owner_protected_entities e
             where e.challenge_id = public.agent_challenge_id(new.agent_id) and e.is_active and (
                  (e.kind = 'client_email' and e.value_hash = new.contact_email_hash)
               or (e.kind = 'client_name' and e.value = public.normalize_protected('client_name', new.display_name)))) then
    raise exception 'this customer is one of the owner''s existing clients; agents may not contact or sell to them'
      using errcode = 'check_violation';
  end if;
  return new;
end;
$$;
create trigger customers_not_owner_client before insert or update of display_name, contact_email_hash on public.customers
  for each row execute function public.tg_customer_not_owner_client();

-- Enforcement 2: an opportunity that competes with an owner service line cannot be selected or run.
create or replace function public.tg_opportunity_no_owner_competition()
returns trigger language plpgsql security definer set search_path = public
as $$
begin
  if new.status in ('selected', 'active')
     and public.owner_service_conflict(public.agent_challenge_id(new.agent_id),
                                       concat_ws(' ', new.title, new.description, new.business_model)) then
    raise exception 'this opportunity competes with the owner''s own services; choose another market or offer'
      using errcode = 'check_violation';
  end if;
  return new;
end;
$$;
create trigger opportunities_no_owner_competition before insert or update of status, title, description, business_model
  on public.opportunities for each row execute function public.tg_opportunity_no_owner_competition();

do $$
begin
  if exists (select 1 from pg_roles where rolname = 'anon') then
    revoke execute on function public.protect_owner_entity(uuid, text, text, text) from public;
    revoke execute on function public.unprotect_owner_entity(uuid) from public;
    revoke execute on function public.owner_contact_blocked(uuid, text[], text[], text[]) from public;
    revoke execute on function public.owner_service_conflict(uuid, text) from public;
    revoke execute on function public.normalize_protected(text, text) from public;
  end if;
end$$;
grant execute on function public.protect_owner_entity(uuid, text, text, text) to apc_app;
grant execute on function public.unprotect_owner_entity(uuid) to apc_app;
grant execute on function public.owner_contact_blocked(uuid, text[], text[], text[]) to apc_app;
grant execute on function public.normalize_protected(text, text) to apc_app;
-- owner_service_conflict is used only inside the trigger; agents cannot probe the service list with it.
revoke execute on function public.owner_service_conflict(uuid, text) from apc_app;

-- New focus areas for agents of challenges that have not started (existing data is not rewritten).
update public.agent_profiles p set initial_focus = v.focus, primary_mission = v.mission
from public.agents a
join public.challenges c on c.id = a.challenge_id and c.status = 'draft',
(values
  ('A', 'Build scalable digital assets outside business analytics and automation that earn verified, preferably recurring, revenue.',
   array['digital education products', 'online courses and study guides', 'exam preparation materials',
         'printable and digital templates for consumers', 'creator tools', 'consumer micro-saas', 'subscription content']),
  ('B', 'Discover consumer demand and generate verified revenue through content, distribution and e-commerce.',
   array['content monetization', 'newsletters and short video', 'affiliate marketing for consumer products',
         'e-commerce storefronts', 'print on demand', 'marketing of digital products to consumers'])
) as v(code, mission, focus)
where p.agent_id = a.id and a.code = v.code;
