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

## Varios municipios por persona

- La web inscribe todos los municipios elegidos con `subscribe_air_quality_alerts_cities` (`20261230023848`). Hay una fila por municipio.
- Cada persona recibe **un correo** de confirmación con todos sus pendientes, y **un correo** de alerta con todos sus municipios sobre el umbral.
- Los enlaces llevan un token por municipio separado por punto (`?token=a.b.c`); la página de la web los procesa con un clic.
- `alert_deliveries` guarda una fila por municipio. `shares_email=true` marca las que viajaron en el mismo correo que otra y no cuentan para el cupo diario.
- Orden de publicación: migración, web y después pipeline.

## Datos

- Cada corrida borra las suscripciones pendientes creadas hace más de 10 días y las bajas de hace más de 10 días, como dice el aviso de privacidad.
- Umbral: AQI EPA 100, aprobado por EL el 13 dic 2026.

## Correo

- `ALERTS_MAIL_MODE=dry_run` (default): solo escribe en el log, sin enviar nada.
- `ALERTS_MAIL_MODE=cloudflare` envía con Cloudflare Email Sending (el dominio `elelier.com` ya está verificado como dominio de envío). Necesita `CLOUDFLARE_EMAIL_API_TOKEN` (secret, token con permiso "Email Sending Write"), `CLOUDFLARE_ACCOUNT_ID` (var), `ALERTS_MAIL_FROM` (var, por ejemplo `MtyRespira <alertas@elelier.com>`) y **`ALERTS_EMAIL_ALLOWLIST`** (secret, por ejemplo solo el correo de EL). Sin la lista no arranca, salvo `ALERTS_ALLOW_ALL_RECIPIENTS=true`, que solo se enciende con OK de EL.
- `ALERTS_MAIL_MODE=resend` envía con Resend (plan gratis: 100 correos por día UTC y 3,000 al mes, a cualquier destinatario). Necesita `RESEND_API_KEY` (secret, clave con permiso "Sending access"), `ALERTS_MAIL_FROM` en un dominio verificado en Resend y la lista de prueba o `ALERTS_ALLOW_ALL_RECIPIENTS=true`.
- Cupo: `ALERTS_DAILY_SEND_LIMIT` (var opcional; en `resend` vale 100 por defecto) limita los correos reales por día UTC, contando los `sent` de `alert_deliveries` desde las 00:00 UTC. Si se llega al límite o el proveedor responde 429, la corrida deja de enviar: las confirmaciones siguen pendientes y la alerta de esa ciudad no avanza el cooldown. La siguiente corrida manda solo a quien todavía no recibió esa alerta dentro del cooldown.
- El logo del correo se sirve desde la web: `monterrey-respira/public/correo/logo.png`. No lo muevas ni lo borres.
- Cada correo lleva un enlace de baja en un clic y la cabecera `List-Unsubscribe` con ese enlace. No se usa `List-Unsubscribe-Post` porque el sitio es estático y no recibe POST.

## Encender en pruebas (con OK de EL)

1. Aplicar la migración en Supabase.
2. En el repo, crear `ALERTS_JOB_ENABLED=true`. El job corre en `dry_run` y se revisa el log.
3. Para pruebas reales, crear las vars `ALERTS_MAIL_MODE=cloudflare`, `ALERTS_MAIL_FROM` y `CLOUDFLARE_ACCOUNT_ID`, y los secrets `CLOUDFLARE_EMAIL_API_TOKEN` y `ALERTS_EMAIL_ALLOWLIST=<correo de EL>`. Mientras la cuenta esté en modo `verified_only`, Cloudflare solo entrega a destinatarios verificados, lo que es una segunda protección.

## Cambiar a Resend (con OK de EL)

1. EL crea la cuenta en resend.com y agrega el dominio de envío (por ejemplo `alertas.elelier.com`, para no chocar con los registros de Cloudflare en `cf-bounce` ni con el DMARC de `elelier.com`).
2. Los registros DNS que muestra Resend (DKIM `resend._domainkey`, MX y SPF en `send.<dominio>`) se agregan en la zona `elelier.com` de Cloudflare, con el proxy apagado.
3. EL crea el secret `RESEND_API_KEY` y cambia las vars `ALERTS_MAIL_MODE=resend` y `ALERTS_MAIL_FROM` al remitente del dominio nuevo. Primero se prueba con la lista; después, con su OK, `ALERTS_ALLOW_ALL_RECIPIENTS=true`.

## Rebotes y quejas de spam (Resend)

Resend suprime solo un correo que rebota (rebote duro) o que se marca como spam, y avisa con el evento `suppression.added`. La Edge Function `supabase/functions/resend-webhook` recibe ese evento, revisa la firma (Svix) y da de baja todas las suscripciones de ese correo (`status = unsubscribed`). A los 10 días se borran, como cualquier baja.

Cómo encenderlo (con OK de EL):
1. Desplegar la función sin verificación de JWT: `supabase functions deploy resend-webhook --no-verify-jwt`. Resend no manda el JWT de Supabase; la seguridad es la firma.
2. En Resend → Webhooks, crear uno hacia `https://<proyecto>.supabase.co/functions/v1/resend-webhook` con el evento `suppression.added`.
3. Guardar el "Signing secret" de ese webhook como secret de Edge Functions en Supabase: `RESEND_WEBHOOK_SECRET`. Sin él, la función responde 500 y Resend reintenta.

Pruebas: `node --experimental-strip-types --test supabase/functions/resend-webhook/handler.test.ts` (también corre dentro de pytest si hay Node 22.6 o más).

## Rollback

Borrar `ALERTS_JOB_ENABLED`. El bloque de rollback de la migración está en su encabezado.
