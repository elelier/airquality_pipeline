-- Alertas por correo: elegir varios municipios en una sola inscripción.
--
-- - subscribe_air_quality_alerts_cities(correo, municipios[], ...) crea una fila
--   por municipio, todas o ninguna. La respuesta sigue sin revelar si el correo
--   ya estaba inscrito.
-- - El freno contra abuso pasa a contar correos distintos por hora (30), no
--   filas: así quien elige 9 municipios cuenta una vez.
-- - La función anterior (un municipio) queda como envoltura para páginas que ya
--   estaban abiertas.
-- - alert_deliveries.shares_email marca las filas que viajaron en el mismo correo
--   que otra, para que el cupo diario cuente correos y no municipios.
--
-- Se aplica ANTES de publicar la web y el pipeline que la usan.
--
-- Rollback: volver a crear public.subscribe_air_quality_alerts como en
--   20261213030210, drop function public.subscribe_air_quality_alerts_cities(text, bigint[], boolean, text)
--   y alter table public.alert_deliveries drop column shares_email.

alter table public.alert_deliveries
  add column if not exists shares_email boolean not null default false;

comment on column public.alert_deliveries.shares_email is
  'true si esta fila viajó en el mismo correo que otra; no cuenta para el cupo diario.';

create or replace function public.subscribe_air_quality_alerts_cities(
  p_email text,
  p_city_ids bigint[],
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

  if coalesce(cardinality(p_city_ids), 0) not between 1 and 50
    or exists (
      select 1 from unnest(p_city_ids) as wanted(id)
      where not exists (select 1 from public.cities c where c.id = wanted.id and c.is_active)
    )
  then
    return jsonb_build_object('ok', false, 'reason', 'invalid_city');
  end if;

  -- Freno simple contra abuso: máximo 30 correos distintos por hora en todo el sitio.
  select count(distinct lower(s.email)) into v_recent
  from public.alert_subscriptions s
  where s.created_at > now() - interval '1 hour';

  if v_recent >= 30 then
    return jsonb_build_object('ok', false, 'reason', 'rate_limited');
  end if;

  insert into public.alert_subscriptions as s (email, city_id, consent_text_version)
  -- Orden fijo para que dos solicitudes simultáneas no se bloqueen entre sí.
  select v_email, wanted.id, p_consent_version
  from (select distinct u.id from unnest(p_city_ids) as u(id)) as wanted
  order by wanted.id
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

create or replace function public.subscribe_air_quality_alerts(
  p_email text,
  p_city_id bigint,
  p_consent boolean,
  p_consent_version text
)
returns jsonb
language sql
security definer
set search_path = ''
as $function$
  select public.subscribe_air_quality_alerts_cities(p_email, array[p_city_id], p_consent, p_consent_version);
$function$;

revoke all on function public.subscribe_air_quality_alerts_cities(text, bigint[], boolean, text) from public;
grant execute on function public.subscribe_air_quality_alerts_cities(text, bigint[], boolean, text) to anon, authenticated, service_role;
