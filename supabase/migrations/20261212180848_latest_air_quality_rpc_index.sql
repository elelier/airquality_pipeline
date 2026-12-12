-- Fix: la RPC pública get_latest_air_quality_per_city devolvía 500 con
-- "canceling statement due to statement timeout" (anon tiene statement_timeout=3s).
-- La versión en producción recorría toda air_quality_readings con una ventana
-- (row_number) y, con la caché fría, pasaba de 3 s.
--
-- 1) Índice para leer solo la última lectura por ciudad.
-- 2) Aplica la versión con LATERAL ... LIMIT 1 de 20261025001630 (issue #34),
--    que estaba en el repo pero nunca se aplicó en producción.
--
-- Misma firma, mismas columnas y mismas filas (verificado con EXCEPT en ambos
-- sentidos el 2026-12-12: 9 filas, 0 diferencias). CREATE OR REPLACE conserva
-- los permisos EXECUTE.
--
-- Aplicada en producción el 2026-12-12 con OK de EL (ledger 20261212180848). Resultado:
-- buffers 25550 -> 724, 50 ms -> 10 ms con caché caliente.
--
-- Rollback: drop index if exists public.idx_air_quality_readings_city_latest;
-- y re-crear la función con la definición de 20260525125515.

create index if not exists idx_air_quality_readings_city_latest
  on public.air_quality_readings (city_id, reading_timestamp desc, created_at desc, id desc);

create or replace function public.get_latest_air_quality_per_city()
returns table(
  city_id bigint,
  city_name text,
  api_name text,
  latitude double precision,
  longitude double precision,
  reading_timestamp timestamp with time zone,
  aqi_us smallint,
  main_pollutant_us text,
  temperature_c real,
  humidity_percent smallint,
  wind_speed_ms real,
  wind_direction_deg smallint,
  weather_icon text,
  last_successful_update_at timestamp with time zone,
  weather_temperature_c real,
  weather_humidity_percent smallint,
  weather_wind_speed_kmh real,
  weather_wind_direction_deg smallint,
  weather_wind_gust_kmh real,
  weather_provider text,
  weather_timestamp timestamp with time zone
)
language sql
stable
security definer
set search_path = ''
as $function$
  select
    c.id as city_id,
    c.name as city_name,
    c.api_name,
    c.latitude,
    c.longitude,
    latest.reading_timestamp,
    latest.aqi_us,
    latest.main_pollutant_us,
    latest.temperature_c,
    latest.humidity_percent,
    latest.wind_speed_ms,
    latest.wind_direction_deg,
    latest.weather_icon,
    c.last_successful_update_at,
    latest.weather_temperature_c,
    latest.weather_humidity_percent,
    latest.weather_wind_speed_kmh,
    latest.weather_wind_direction_deg,
    latest.weather_wind_gust_kmh,
    latest.weather_provider,
    latest.weather_timestamp
  from public.cities c
  join lateral (
    select aqr.*
    from public.air_quality_readings aqr
    where aqr.city_id = c.id
    order by aqr.reading_timestamp desc, aqr.created_at desc, aqr.id desc
    limit 1
  ) latest on true
  where c.is_active = true
  order by c.name asc;
$function$;
