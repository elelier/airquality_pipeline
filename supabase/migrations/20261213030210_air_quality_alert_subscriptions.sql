-- Issue elelier/monterrey-respira#61 · Alertas de calidad del aire por correo.
--
-- Aplicada en producción el 13 dic 2026 con OK de EL, con todo apagado: el
-- formulario (VITE_ALERTS_SUBSCRIBE_ENABLED) y el job (ALERTS_JOB_ENABLED)
-- siguen apagados hasta su OK.
--
-- Diseño:
-- - Los correos viven SOLO en esta base (tabla con RLS y sin políticas: anon y
--   authenticated no pueden leerla). A Core DB solo va una señal `waitlist`
--   sin `person`.
-- - La web estática llama tres RPC públicas (SECURITY DEFINER) que no devuelven
--   correos ni tokens: suscribir (queda pendiente), confirmar (doble opt-in) y
--   darse de baja (un clic, por token).
-- - El job de alertas (pipeline, service_role) envía la confirmación y las
--   alertas, y registra cada intento en alert_deliveries.
-- - Umbral por defecto en alert_settings (100 = AQI EPA "dañino para grupos
--   sensibles"), con override opcional por ciudad en alert_city_state.
--
-- Rollback: drop function public.subscribe_air_quality_alerts(text, bigint, boolean, text),
--   public.confirm_air_quality_alerts(uuid), public.unsubscribe_air_quality_alerts(uuid);
--   drop table public.alert_deliveries, public.alert_city_state,
--   public.alert_subscriptions, public.alert_settings;

create table if not exists public.alert_settings (
  id boolean primary key default true check (id),
  default_threshold_aqi smallint not null default 100 check (default_threshold_aqi between 1 and 500),
  cooldown_hours smallint not null default 12 check (cooldown_hours between 1 and 168),
  max_reading_age_minutes integer not null default 180 check (max_reading_age_minutes between 30 and 1440),
  pending_expiry_days smallint not null default 7 check (pending_expiry_days between 1 and 30),
  updated_at timestamptz not null default now()
);

comment on table public.alert_settings is
  'Configuración única de alertas (#61). El umbral lo decide EL; 100 es la propuesta inicial.';

insert into public.alert_settings (id) values (true) on conflict (id) do nothing;

create table if not exists public.alert_subscriptions (
  id uuid primary key default gen_random_uuid(),
  email text not null check (
    length(email) between 6 and 254
    and email ~ '^[^@\s]+@[^@\s]+\.[^@\s]+$'
  ),
  city_id bigint not null references public.cities(id),
  status text not null default 'pending' check (status in ('pending', 'active', 'unsubscribed')),
  consent_text_version text not null check (length(consent_text_version) between 1 and 40),
  consent_at timestamptz not null default now(),
  confirm_token uuid not null default gen_random_uuid() unique,
  unsubscribe_token uuid not null default gen_random_uuid() unique,
  confirmation_sent_at timestamptz,
  confirmed_at timestamptz,
  unsubscribed_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

comment on table public.alert_subscriptions is
  'Suscripciones a alertas por correo (#61). Datos personales: sin políticas RLS; solo service_role y RPC SECURITY DEFINER.';

create unique index if not exists alert_subscriptions_email_city_key
  on public.alert_subscriptions (lower(email), city_id);
create index if not exists alert_subscriptions_city_active_idx
  on public.alert_subscriptions (city_id) where status = 'active';
create index if not exists alert_subscriptions_pending_idx
  on public.alert_subscriptions (created_at) where status = 'pending' and confirmation_sent_at is null;

create table if not exists public.alert_city_state (
  city_id bigint primary key references public.cities(id),
  threshold_aqi smallint check (threshold_aqi between 1 and 500),
  last_alert_at timestamptz,
  last_alert_reading_timestamp timestamptz,
  last_alert_aqi smallint,
  last_seen_reading_timestamp timestamptz,
  last_seen_aqi smallint,
  updated_at timestamptz not null default now()
);

comment on column public.alert_city_state.threshold_aqi is
  'Override del umbral para esta ciudad; null usa alert_settings.default_threshold_aqi.';

create table if not exists public.alert_deliveries (
  id bigint generated always as identity primary key,
  subscription_id uuid references public.alert_subscriptions(id) on delete set null,
  city_id bigint references public.cities(id),
  kind text not null check (kind in ('confirmation', 'alert')),
  reading_timestamp timestamptz,
  aqi smallint,
  status text not null check (status in ('sent', 'dry_run', 'skipped_not_allowlisted', 'failed')),
  provider text not null,
  error text,
  created_at timestamptz not null default now()
);

create index if not exists alert_deliveries_subscription_idx
  on public.alert_deliveries (subscription_id, kind, created_at desc);

alter table public.alert_settings enable row level security;
alter table public.alert_subscriptions enable row level security;
alter table public.alert_city_state enable row level security;
alter table public.alert_deliveries enable row level security;

revoke all on public.alert_settings, public.alert_subscriptions, public.alert_city_state, public.alert_deliveries
  from anon, authenticated;

-- Suscribir. Respuesta genérica para no revelar si un correo ya existe.
create or replace function public.subscribe_air_quality_alerts(
  p_email text,
  p_city_id bigint,
  p_consent boolean,
  p_consent_version text
)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $function$
declare
  v_email text := lower(btrim(coalesce(p_email, '')));
  v_recent integer;
  v_expiry integer;
begin
  select coalesce(st.pending_expiry_days, 7) into v_expiry from public.alert_settings st where st.id;
  v_expiry := coalesce(v_expiry, 7);

  if coalesce(p_consent, false) is not true then
    return jsonb_build_object('ok', false, 'reason', 'consent_required');
  end if;

  if length(v_email) not between 6 and 254 or v_email !~ '^[^@\s]+@[^@\s]+\.[^@\s]+$' then
    return jsonb_build_object('ok', false, 'reason', 'invalid_email');
  end if;

  if p_consent_version is null or length(p_consent_version) not between 1 and 40 then
    return jsonb_build_object('ok', false, 'reason', 'invalid_consent_version');
  end if;

  if not exists (select 1 from public.cities c where c.id = p_city_id and c.is_active) then
    return jsonb_build_object('ok', false, 'reason', 'invalid_city');
  end if;

  -- Freno simple contra abuso: máximo 30 altas nuevas por hora en todo el sitio.
  select count(*) into v_recent
  from public.alert_subscriptions s
  where s.created_at > now() - interval '1 hour';

  if v_recent >= 30 then
    return jsonb_build_object('ok', false, 'reason', 'rate_limited');
  end if;

  insert into public.alert_subscriptions as s (email, city_id, consent_text_version)
  values (v_email, p_city_id, p_consent_version)
  on conflict (lower(email), city_id) do update
    set status = 'pending',
        consent_text_version = excluded.consent_text_version,
        consent_at = now(),
        -- Reinicia la ventana de 7 días: la confirmación y su caducidad usan created_at.
        created_at = now(),
        confirm_token = gen_random_uuid(),
        unsubscribe_token = gen_random_uuid(),
        confirmation_sent_at = null,
        confirmed_at = null,
        unsubscribed_at = null,
        updated_at = now()
    -- Renueva bajas y pendientes caducados; una suscripción activa o pendiente
    -- vigente no cambia (la respuesta es la misma para no revelar nada).
    where s.status = 'unsubscribed'
       or (s.status = 'pending' and s.created_at <= now() - make_interval(days => v_expiry));

  return jsonb_build_object('ok', true, 'status', 'check_email');
end;
$function$;

-- Confirmar (doble opt-in).
create or replace function public.confirm_air_quality_alerts(p_token uuid)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $function$
declare
  v_city text;
  v_status text;
  v_expiry smallint;
begin
  select st.pending_expiry_days into v_expiry from public.alert_settings st where st.id;

  select c.name, s.status into v_city, v_status
  from public.alert_subscriptions s
  join public.cities c on c.id = s.city_id
  where s.confirm_token = p_token;

  if v_status is null then
    return jsonb_build_object('ok', false, 'reason', 'invalid_token');
  end if;

  if v_status = 'active' then
    return jsonb_build_object('ok', true, 'status', 'already_active', 'city_name', v_city);
  end if;

  if v_status = 'unsubscribed' then
    return jsonb_build_object('ok', false, 'reason', 'unsubscribed');
  end if;

  update public.alert_subscriptions s
  set status = 'active', confirmed_at = now(), updated_at = now()
  where s.confirm_token = p_token
    and s.status = 'pending'
    and s.created_at > now() - make_interval(days => coalesce(v_expiry, 7));

  if not found then
    return jsonb_build_object('ok', false, 'reason', 'expired');
  end if;

  return jsonb_build_object('ok', true, 'status', 'active', 'city_name', v_city);
end;
$function$;

-- Baja en un clic. Idempotente.
create or replace function public.unsubscribe_air_quality_alerts(p_token uuid)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $function$
declare
  v_city text;
begin
  update public.alert_subscriptions s
  set status = 'unsubscribed', unsubscribed_at = coalesce(s.unsubscribed_at, now()), updated_at = now()
  where s.unsubscribe_token = p_token
  returning (select c.name from public.cities c where c.id = s.city_id) into v_city;

  if not found then
    return jsonb_build_object('ok', false, 'reason', 'invalid_token');
  end if;

  return jsonb_build_object('ok', true, 'status', 'unsubscribed', 'city_name', v_city);
end;
$function$;

revoke all on function public.subscribe_air_quality_alerts(text, bigint, boolean, text) from public;
revoke all on function public.confirm_air_quality_alerts(uuid) from public;
revoke all on function public.unsubscribe_air_quality_alerts(uuid) from public;

grant execute on function public.subscribe_air_quality_alerts(text, bigint, boolean, text) to anon, authenticated, service_role;
grant execute on function public.confirm_air_quality_alerts(uuid) to anon, authenticated, service_role;
grant execute on function public.unsubscribe_air_quality_alerts(uuid) to anon, authenticated, service_role;
