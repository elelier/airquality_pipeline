# Alertas de calidad del aire por correo (#61)

Estado: **código listo, apagado**. La migración no está aplicada y no se envían correos reales.

## Piezas

| Pieza | Dónde | Estado |
|---|---|---|
| Tablas y RPC públicas | `supabase/migrations/20261213030210_air_quality_alert_subscriptions.sql` | Aplicada en producción el 13 dic 2026 (todo apagado) |
| Job | `alerts_job.py` + `alert_mailer.py`, paso del workflow después de `main.py` | Apagado (`vars.ALERTS_JOB_ENABLED`) |
| Formulario, confirmación y baja | elelier/monterrey-respira (bandera `VITE_ALERTS_SUBSCRIBE_ENABLED`) | Apagado |

## Reglas del job

- Alerta cuando la **última lectura** de una ciudad supera el umbral (`alert_settings.default_threshold_aqi`, 100 por defecto, con override en `alert_city_state.threshold_aqi`).
- Solo se usan lecturas de menos de `max_reading_age_minutes` (180). Una lectura vieja nunca dispara alerta.
- No se repite la alerta de la misma ciudad durante `cooldown_hours` (12) ni dos veces para la misma lectura.
- Corre cada vez que corre la ingesta (~3 h). La alerta puede llegar horas después de la medición; el correo lo dice.

## Datos

- Cada corrida borra las suscripciones pendientes creadas hace más de 10 días y las bajas de hace más de 10 días, como dice el aviso de privacidad.
- Umbral: AQI EPA 100, aprobado por EL el 13 dic 2026.

## Correo

- `ALERTS_MAIL_MODE=dry_run` (default): solo escribe en el log, sin enviar nada.
- `ALERTS_MAIL_MODE=cloudflare` envía con Cloudflare Email Sending (el dominio `elelier.com` ya está verificado como dominio de envío). Necesita `CLOUDFLARE_EMAIL_API_TOKEN` (secret, token con permiso "Email Sending Write"), `CLOUDFLARE_ACCOUNT_ID` (var), `ALERTS_MAIL_FROM` (var, por ejemplo `MtyRespira <alertas@elelier.com>`) y **`ALERTS_EMAIL_ALLOWLIST`** (secret, por ejemplo solo el correo de EL). Sin la lista no arranca, salvo `ALERTS_ALLOW_ALL_RECIPIENTS=true`, que solo se enciende con OK de EL.
- Cada correo lleva un enlace de baja en un clic y la cabecera `List-Unsubscribe` con ese enlace. No se usa `List-Unsubscribe-Post` porque el sitio es estático y no recibe POST.

## Encender en pruebas (con OK de EL)

1. Aplicar la migración en Supabase.
2. En el repo, crear `ALERTS_JOB_ENABLED=true`. El job corre en `dry_run` y se revisa el log.
3. Para pruebas reales, crear las vars `ALERTS_MAIL_MODE=cloudflare`, `ALERTS_MAIL_FROM` y `CLOUDFLARE_ACCOUNT_ID`, y los secrets `CLOUDFLARE_EMAIL_API_TOKEN` y `ALERTS_EMAIL_ALLOWLIST=<correo de EL>`. Mientras la cuenta esté en modo `verified_only`, Cloudflare solo entrega a destinatarios verificados, lo que es una segunda protección.

## Rollback

Borrar `ALERTS_JOB_ENABLED`. El bloque de rollback de la migración está en su encabezado.
