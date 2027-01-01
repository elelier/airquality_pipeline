"""Job de alertas de calidad del aire por correo (elelier/monterrey-respira#61).

Corre después de la ingesta (mismo workflow, cada ~3 h) y:
1. Envía el correo de confirmación (doble opt-in) a suscripciones pendientes.
2. Revisa la última lectura de cada ciudad (RPC get_latest_air_quality_per_city)
   y manda alerta a los suscriptores activos cuando el AQI supera el umbral,
   sin repetir dentro del cooldown.

Por defecto no envía correos reales (ALERTS_MAIL_MODE=dry_run). Ver alert_mailer.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import argparse
import html
import logging
import os
import re
import sys
import unicodedata
from zoneinfo import ZoneInfo

from alert_mailer import PERMANENT_FAILURE_ERRORS, QUOTA_ERRORS, EmailMessage, Mailer, build_mailer_from_env

MONTERREY_TZ = ZoneInfo("America/Monterrey")
DEFAULT_SITE_URL = "https://mtyrespira.elelier.com"
MISSING_SCHEMA_CODES = {"42P01", "PGRST205", "PGRST202"}


# Aviso de privacidad: pendientes sin confirmar y bajas se borran a los 10 días.
DATA_RETENTION_DAYS = 10
# Historial de alertas que se mira para repartir el cupo diario entre suscriptores.
ALERT_HISTORY_DAYS = 7
# Correos de confirmación por corrida; los demás salen en la siguiente.
MAX_CONFIRMATIONS_PER_RUN = 100


@dataclass(frozen=True)
class AlertSettings:
    default_threshold_aqi: int = 100
    cooldown_hours: int = 12
    max_reading_age_minutes: int = 180
    pending_expiry_days: int = 7


def parse_ts(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def aqi_category(aqi: int) -> str:
    if aqi <= 50:
        return "Buena"
    if aqi <= 100:
        return "Moderada"
    if aqi <= 150:
        return "Dañina para grupos sensibles"
    if aqi <= 200:
        return "Dañina"
    if aqi <= 300:
        return "Muy dañina"
    return "Peligrosa"


def evaluate_city(reading: dict, state: dict | None, settings: AlertSettings, now: datetime) -> tuple[bool, str]:
    """Decide si una ciudad debe disparar alerta. Devuelve (alertar, motivo)."""
    aqi = reading.get("aqi_us")
    reading_ts = parse_ts(reading.get("reading_timestamp"))
    state = state or {}
    threshold = state.get("threshold_aqi") or settings.default_threshold_aqi

    if aqi is None or reading_ts is None:
        return False, "no_reading"
    if now - reading_ts > timedelta(minutes=settings.max_reading_age_minutes):
        return False, "stale_reading"
    if aqi <= threshold:
        return False, "below_threshold"
    if parse_ts(state.get("last_alert_reading_timestamp")) == reading_ts:
        return False, "already_alerted_reading"
    last_alert_at = parse_ts(state.get("last_alert_at"))
    if last_alert_at and now - last_alert_at < timedelta(hours=settings.cooldown_hours):
        return False, "cooldown"
    return True, "above_threshold"


MONTHS = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")


def format_local_time(ts: datetime) -> str:
    """Hora de Monterrey: 30 dic, 7:00 p. m. Espacios duros para que no se parta."""
    local = ts.astimezone(MONTERREY_TZ)
    hour = local.strftime("%I:%M").lstrip("0")
    return f"{local.day} {MONTHS[local.month - 1]}, {hour}\u00a0{'a' if local.hour < 12 else 'p'}.\u00a0m."


# La base guarda los municipios sin acentos porque así los pide el proveedor.
# Solo cambia cómo se escriben en los correos.
CITY_DISPLAY_NAMES = {
    "San Pedro Garza Garcia": "San Pedro Garza García",
    "San Nicolas de los Garza": "San Nicolás de los Garza",
    "Garcia": "García",
    "Ciudad Benito Juarez": "Ciudad Benito Juárez",
    "Cadereyta Jimenez": "Cadereyta Jiménez",
}


def city_display_name(name: str) -> str:
    return CITY_DISPLAY_NAMES.get(name, name)


def city_slug(name: str) -> str:
    """Igual que slugifyCityName en la web: San Nicolás de los Garza -> san-nicolas-de-los-garza."""
    plain = unicodedata.normalize("NFD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")


def join_names(names: list[str]) -> str:
    """Monterrey · Monterrey y García · Monterrey, García y Guadalupe."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} y {names[-1]}"


def short_places(names: list[str]) -> str:
    """Para el asunto: nombra hasta dos municipios y después solo los cuenta."""
    return join_names(names) if len(names) <= 2 else f"{len(names)} municipios"


def token_url(site_url: str, path: str, subscriptions: list[dict], field: str) -> str:
    # Un enlace por correo con los tokens de cada municipio, separados por punto.
    # La página de la web los procesa todos con un solo clic.
    return f"{site_url}/alertas/{path}?token={'.'.join(sub[field] for sub in subscriptions)}"


def group_by_email(items: list, email_of) -> list[list]:
    groups: dict[str, list] = {}
    for item in items:
        groups.setdefault(email_of(item).lower(), []).append(item)
    return list(groups.values())


# Colores (fondo, texto) del número de AQI por categoría; los mismos de la web.
AQI_COLORS = {
    "Buena": ("#dcfce7", "#166534"),
    "Moderada": ("#fef3c7", "#92400e"),
    "Dañina para grupos sensibles": ("#ffedd5", "#9a3412"),
    "Dañina": ("#fee2e2", "#b91c1c"),
    "Muy dañina": ("#f3e8ff", "#7e22ce"),
    "Peligrosa": ("#9f1239", "#ffffff"),
}
# Encabezado de la alerta, como la tarjeta principal de la web: del color de la
# categoría al azul noche. (inicio del degradado, aro del número)
NIGHT = "#16213f"
AQI_HERO = {
    "Buena": ("#166534", "#4ade80"),
    "Moderada": ("#a34a08", "#fbbf24"),
    "Dañina para grupos sensibles": ("#c2410c", "#fb923c"),
    "Dañina": ("#b91c1c", "#f87171"),
    "Muy dañina": ("#7e22ce", "#c084fc"),
    "Peligrosa": ("#9f1239", "#fb7185"),
}
SENSITIVE_ADVICE = (
    "Si eres de un grupo sensible (niñez, personas mayores, embarazo, asma o problemas del corazón), "
    "evita el ejercicio intenso al aire libre."
)
FONT = "font-family:Arial,Helvetica,sans-serif"


def health_advice(category: str) -> str:
    """Una recomendación corta según la peor categoría del correo."""
    return {
        "Dañina": (
            "Evita el ejercicio al aire libre. Si eres de un grupo sensible (niñez, personas mayores, embarazo, "
            "asma o problemas del corazón), quédate en interiores."
        ),
        "Muy dañina": "Quédate en interiores y evita toda actividad física al aire libre.",
        "Peligrosa": "Quédate en interiores y evita toda actividad física al aire libre.",
    }.get(category, SENSITIVE_ADVICE)


def email_button(url: str, label: str) -> str:
    return f"""<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr><td bgcolor="#2f6f62" style="border-radius:999px">
<a href="{html.escape(url)}" style="display:inline-block;padding:14px 28px;{FONT};font-size:16px;font-weight:bold;color:#ffffff;text-decoration:none">{html.escape(label)}</a>
</td></tr></table>"""


def email_layout(preheader: str, content: str, footer: str, site_url: str, hero: str = "") -> str:
    """Marco común de los correos, con la identidad de la web. Recibe HTML ya escapado.

    Tablas y estilos en línea: es lo que respetan Gmail y Outlook. La única imagen es
    el logo (monterrey-respira/public/correo/logo.png); si el cliente la bloquea, el
    nombre sigue en texto. ``hero`` son filas <tr> que van arriba del contenido.
    """
    radius = "0 0 20px 20px" if hero else "20px"
    return f"""<!doctype html>
<html lang="es">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background-color:#f4f1ea">
<div style="display:none;max-height:0;overflow:hidden">{preheader}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#f4f1ea">
<tr><td align="center" style="padding:20px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:560px">
<tr><td style="padding:0 8px 16px">
<a href="{html.escape(site_url)}/" style="text-decoration:none;color:#1f302c"><table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
<td width="40" style="padding-right:10px"><img src="{html.escape(site_url)}/correo/logo.png" width="40" height="40" alt="" style="display:block;border:0"></td>
<td style="{FONT};font-size:20px;line-height:1.2;font-weight:900;color:#1f302c">MonterreyRespira<br><span style="font-size:13px;font-weight:normal;color:#64756d">Lecturas disponibles del aire</span></td>
</tr></table></a></td></tr>
{hero}<tr><td bgcolor="#fffdf8" style="padding:24px;border:1px solid #d5ded6;border-radius:{radius};{FONT};font-size:16px;line-height:1.5;color:#1f302c">
{content}
</td></tr>
<tr><td align="center" style="padding:16px 24px;{FONT};font-size:12px;line-height:1.6;color:#64756d">{footer}</td></tr>
</table>
</td></tr></table>
</body>
</html>"""


def build_confirmation_email(
    subscriptions: list[dict], city_names: list[str], site_url: str,
    expiry_days: int = AlertSettings.pending_expiry_days,
) -> EmailMessage:
    """Un solo correo para confirmar todos los municipios pendientes de una persona."""
    names = [city_display_name(name) for name in city_names]
    city = join_names(names)
    confirm_url = token_url(site_url, "confirmar", subscriptions, "confirm_token")
    unsubscribe_url = token_url(site_url, "baja", subscriptions, "unsubscribe_token")
    subject = f"Confirma tus alertas de calidad del aire · {short_places(names)}"
    text = (
        "MonterreyRespira\n\n"
        f"Confirma tu correo para recibir alertas de {city}\n\n"
        f"Pediste que te avisemos cuando el aire en {city} empeore. Abre este enlace y pulsa «Activar mis alertas»:\n"
        f"{confirm_url}\n\n"
        f"El enlace vence {expiry_days} días después de tu solicitud.\n\n"
        "Si no fuiste tú, ignora este correo: sin tu confirmación no te enviaremos alertas.\n\n"
        "Lecturas disponibles de calidad del aire. No es un servicio de emergencias.\n"
        f"Cancelar esta solicitud: {unsubscribe_url}"
    )
    safe_city, safe_unsubscribe = html.escape(city), html.escape(unsubscribe_url)
    body = email_layout(
        f"Falta un paso para que te avisemos cuando el aire en {safe_city} empeore.",
        f"""<h1 style="margin:0 0 12px;font-size:24px;line-height:1.25;color:#1f302c">Confirma tu correo para recibir alertas</h1>
<p style="margin:0 0 24px">Pediste que te avisemos cuando el aire en <strong>{safe_city}</strong> empeore. Confirma tu correo y, en la página que se abre, pulsa «Activar mis alertas».</p>
{email_button(confirm_url, "Confirmar mi correo")}
<p style="margin:24px 0 0;font-size:14px;color:#64756d">El enlace vence {expiry_days} días después de tu solicitud. ¿No fuiste tú? Ignora este correo y no te enviaremos alertas.</p>""",
        f"""Lecturas disponibles de calidad del aire. No es un servicio de emergencias.<br>
<a href="{safe_unsubscribe}" style="color:#64756d">Cancelar esta solicitud</a>""",
        site_url,
    )
    return EmailMessage(subscriptions[0]["email"], subject, text, body, unsubscribe_url)


def build_alert_email(items: list[tuple[dict, dict]], site_url: str) -> EmailMessage:
    """Un solo correo con los municipios de una persona que superan el umbral, el peor primero."""
    items = sorted(items, key=lambda item: -int(item[1]["aqi_us"]))
    subscriptions = [sub for sub, _ in items]
    unsubscribe_url = token_url(site_url, "baja", subscriptions, "unsubscribe_token")
    single = len(items) == 1
    # (municipio, AQI, categoría, hora)
    lines = [
        (city_display_name(r["city_name"]), int(r["aqi_us"]), aqi_category(int(r["aqi_us"])),
         format_local_time(parse_ts(r["reading_timestamp"])))
        for _, r in items
    ]
    _, worst_aqi, worst_category, first_time = lines[0]
    places = short_places([name for name, *_ in lines])
    # Lo normal es que todos se midan a la misma hora: entonces se dice una sola vez.
    same_time = len({when for *_, when in lines}) == 1
    measured = f"Medido el {first_time}" if same_time else "Última medición de cada municipio"
    advice = health_advice(worst_category)
    # La web abre directo en el municipio con peor aire (?city=, ver cityRoutingUtils.ts).
    site_link = f"{site_url}/?city={city_slug(lines[0][0])}"
    if single:
        subject = f"Calidad del aire {worst_category.lower()} en {places}: AQI {worst_aqi}"
    else:
        subject = f"Alerta de calidad del aire en {places}: AQI hasta {worst_aqi}"
    title = f"Alerta del aire en {places}"

    text = (
        f"{title}\n\n"
        + "\n".join(
            f"- {name}: AQI {aqi}, {category.lower()}" + ("" if same_time else f" ({when})")
            for name, aqi, category, when in lines
        )
        + f"\n{measured}\n\n{advice}\n\n"
        f"Ver el aire ahora: {site_link}\n"
        "Fuente oficial del estado: https://aire.nl.gob.mx/\n\n"
        "MonterreyRespira. Las lecturas llegan cada pocas horas; no es un servicio de emergencias.\n"
        f"Darme de baja: {unsubscribe_url}"
    )

    safe_title, safe_name = html.escape(title), html.escape(lines[0][0])
    start, ring = AQI_HERO[worst_category]
    # Con un solo municipio el título ya lo nombra; junto al número va la categoría.
    label = f'<strong style="font-size:20px">{worst_category if single else safe_name}</strong><br>'
    if not single:
        label += f"{worst_category}<br>"
    hero = f"""<tr><td bgcolor="{NIGHT}" style="padding:24px;border-radius:20px 20px 0 0;background-color:{NIGHT};background-image:linear-gradient(120deg,{start} 0%,{NIGHT} 85%);{FONT};color:#ffffff">
<h1 style="margin:0 0 16px;font-size:24px;line-height:1.25;color:#ffffff">{safe_title}</h1>
<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
<td width="98" valign="middle"><table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
<td width="84" height="84" align="center" valign="middle" style="width:84px;height:84px;border:7px solid {ring};border-radius:50%;{FONT};color:#ffffff"><div style="font-size:32px;line-height:34px;font-weight:900">{worst_aqi}</div><div style="font-size:12px;line-height:14px;font-weight:bold">AQI</div></td>
</tr></table></td>
<td style="padding-left:16px;{FONT};font-size:16px;line-height:1.4;color:#ffffff">{label}<span style="font-size:14px">Medido el {first_time}</span></td>
</tr></table></td></tr>
"""

    rows = []
    for index, (name, aqi, category, when) in enumerate(lines[1:]):
        background, color = AQI_COLORS[category]
        detail = category if same_time else f"{category}<br>Medido el {when}"
        border = "border-top:1px solid #d5ded6;" if index else ""
        top = "12px" if index else "0"
        rows.append(
            f'<tr><td style="{border}padding:{top} 12px 12px 0;{FONT};font-size:16px;line-height:1.4;color:#1f302c">'
            f'<strong>{html.escape(name)}</strong><br><span style="font-size:14px;color:#64756d">{detail}</span></td>'
            f'<td width="84" align="right" style="{border}padding:{top} 0 12px">'
            f'<table role="presentation" width="84" cellpadding="0" cellspacing="0" border="0"><tr>'
            f'<td align="center" bgcolor="{background}" style="padding:7px 0;border-radius:999px;{FONT};'
            f'font-size:15px;line-height:1.25;font-weight:bold;white-space:nowrap;color:{color}">AQI&nbsp;{aqi}</td></tr></table></td></tr>'
        )
    others = (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:8px">{"".join(rows)}</table>\n'
        if rows else ""
    )
    body = email_layout(
        html.escape(advice),
        f"""{others}<p style="margin:0 0 20px">{html.escape(advice)}</p>
{email_button(site_link, "Ver el aire ahora")}""",
        f"""Las lecturas llegan cada pocas horas. No es un servicio de emergencias.<br>
<a href="https://aire.nl.gob.mx/" style="color:#64756d">Fuente oficial del estado</a> &nbsp;&nbsp; <a href="{html.escape(unsubscribe_url)}" style="color:#64756d">Darme de baja</a>""",
        site_url,
        hero,
    )
    return EmailMessage(subscriptions[0]["email"], subject, text, body, unsubscribe_url)


class SupabaseAlertsRepository:
    """Acceso a datos con service_role. Aislado para poder probar con un fake."""

    def __init__(self, client):
        self.client = client

    def get_settings(self) -> AlertSettings:
        rows = self.client.table("alert_settings").select("*").limit(1).execute().data or []
        if not rows:
            return AlertSettings()
        row = rows[0]
        return AlertSettings(
            default_threshold_aqi=int(row["default_threshold_aqi"]),
            cooldown_hours=int(row["cooldown_hours"]),
            max_reading_age_minutes=int(row["max_reading_age_minutes"]),
            pending_expiry_days=int(row["pending_expiry_days"]),
        )

    def get_latest_readings(self) -> list[dict]:
        return self.client.rpc("get_latest_air_quality_per_city").execute().data or []

    def get_city_states(self) -> dict[int, dict]:
        rows = self.client.table("alert_city_state").select("*").execute().data or []
        return {int(row["city_id"]): row for row in rows}

    def upsert_city_state(self, row: dict) -> None:
        self.client.table("alert_city_state").upsert(row, on_conflict="city_id").execute()

    def get_pending_confirmations(
        self, created_after: datetime, only_emails: set[str] | None = None, page_size: int = 500
    ) -> list[dict]:
        """Trae todas las pendientes por páginas, para no partir los municipios de una persona."""
        rows: list[dict] = []
        while True:
            query = (
                self.client.table("alert_subscriptions")
                .select("id,email,city_id,confirm_token,unsubscribe_token,cities(name)")
                .eq("status", "pending")
                .is_("confirmation_sent_at", "null")
                .gte("created_at", created_after.isoformat())
            )
            if only_emails is not None:
                # Con lista de prueba, filtra aquí para que los correos omitidos no
                # tapen la cola (los correos se guardan en minúsculas).
                query = query.in_("email", sorted(only_emails))
            page = (
                query.order("created_at").order("id")
                .range(len(rows), len(rows) + page_size - 1).execute().data or []
            )
            rows.extend(page)
            if len(page) < page_size:
                return rows

    def mark_confirmation_sent(self, subscription_id: str, now: datetime) -> None:
        self.client.table("alert_subscriptions").update(
            {"confirmation_sent_at": now.isoformat(), "updated_at": now.isoformat()}
        ).eq("id", subscription_id).execute()

    def get_active_subscriptions(self, city_id: int, page_size: int = 500) -> list[dict]:
        """Trae todas las suscripciones activas por páginas (orden estable por id).

        PostgREST corta las respuestas largas; sin paginar, la alerta avanzaría el
        cooldown sin haber llegado a todos.
        """
        rows: list[dict] = []
        start = 0
        while True:
            page = (
                self.client.table("alert_subscriptions")
                .select("id,email,unsubscribe_token")
                .eq("status", "active")
                .eq("city_id", city_id)
                .order("id")
                .range(start, start + page_size - 1)
                .execute()
                .data
                or []
            )
            rows.extend(page)
            if len(page) < page_size:
                return rows
            start += page_size

    def insert_delivery(self, row: dict) -> None:
        self.client.table("alert_deliveries").insert(row).execute()

    def count_sent_since(self, since: datetime) -> int:
        """Correos reales enviados desde ``since`` (para el cupo diario del proveedor)."""
        response = (
            self.client.table("alert_deliveries")
            .select("id", count="exact")
            .eq("status", "sent")
            .eq("shares_email", False)
            .gte("created_at", since.isoformat())
            .limit(1)
            .execute()
        )
        return int(response.count or 0)

    def get_last_alert_times(self, city_id: int, since: datetime, page_size: int = 500) -> dict[str, str]:
        """Última alerta enviada de esta ciudad a cada suscripción desde ``since``."""
        last: dict[str, str] = {}
        start = 0
        while True:
            # Paginado como get_active_subscriptions: PostgREST corta respuestas largas.
            page = (
                self.client.table("alert_deliveries")
                .select("subscription_id,created_at")
                .eq("kind", "alert")
                .eq("status", "sent")
                .eq("city_id", city_id)
                .gte("created_at", since.isoformat())
                .order("id")
                .range(start, start + page_size - 1)
                .execute()
                .data
                or []
            )
            for row in page:
                sub_id = row.get("subscription_id")
                if sub_id and row["created_at"] > last.get(sub_id, ""):
                    last[sub_id] = row["created_at"]
            if len(page) < page_size:
                return last
            start += page_size

    def purge_expired(self, cutoff: datetime) -> int:
        """Borra pendientes sin confirmar y bajas más viejas que ``cutoff``."""
        pending = (
            self.client.table("alert_subscriptions").delete()
            .eq("status", "pending").lt("created_at", cutoff.isoformat()).execute().data or []
        )
        unsubscribed = (
            self.client.table("alert_subscriptions").delete()
            .eq("status", "unsubscribed").lt("unsubscribed_at", cutoff.isoformat()).execute().data or []
        )
        return len(pending) + len(unsubscribed)


def send_pending_confirmations(repo, mailer: Mailer, settings: AlertSettings, now: datetime, site_url: str) -> dict:
    counts = {"sent": 0, "dry_run": 0, "skipped_not_allowlisted": 0, "failed": 0}
    created_after = now - timedelta(days=settings.pending_expiry_days)
    only_emails = mailer.allowlist if mailer.provider != "dry_run" and not mailer.allow_all else None
    pending = repo.get_pending_confirmations(created_after, only_emails)
    people = group_by_email(pending, lambda sub: sub["email"])
    for subs in people[:MAX_CONFIRMATIONS_PER_RUN]:
        city_names = [(sub.get("cities") or {}).get("name") or "tu ciudad" for sub in subs]
        result = mailer.send(build_confirmation_email(subs, city_names, site_url, settings.pending_expiry_days))
        if result.error in QUOTA_ERRORS:
            # Sin cupo: se queda pendiente y sale en la siguiente corrida.
            counts["quota_exhausted"] = True
            break
        counts[result.status] += 1
        if result.status == "dry_run":
            # En simulación no se marca como enviado: al activar el envío real sí le llega.
            continue
        for index, sub in enumerate(subs):
            repo.insert_delivery({
                "subscription_id": sub["id"], "city_id": sub["city_id"], "kind": "confirmation",
                "status": result.status, "provider": result.provider, "error": result.error,
                "shares_email": index > 0, "created_at": now.isoformat(),
            })
            # Un rebote permanente también sale de la cola: reintentarlo no sirve y
            # bloquearía a los suscriptores siguientes. Las fallas transitorias se reintentan.
            if result.status == "sent" or (result.status == "failed" and result.error in PERMANENT_FAILURE_ERRORS):
                repo.mark_confirmation_sent(sub["id"], now)
    return counts


def check_city_alerts(repo, mailer: Mailer, settings: AlertSettings, now: datetime, site_url: str) -> dict:
    summary = {"cities_checked": 0, "cities_alerted": [], "skipped": {}, "deliveries": {}}
    states = repo.get_city_states()
    readings = repo.get_latest_readings()
    cooldown_start = (now - timedelta(hours=settings.cooldown_hours)).isoformat()
    alerting: set[int] = set()
    delivered: set[int] = set()  # ciudades cuya alerta ya recibió alguien
    cut_by_quota: set[int] = set()  # ciudades con suscriptores que se quedaron sin cupo
    queue: list[tuple[str, dict, dict]] = []  # (última alerta, suscripción, lectura)

    for reading in readings:
        city_id = int(reading["city_id"])
        summary["cities_checked"] += 1
        should_alert, reason = evaluate_city(reading, states.get(city_id), settings, now)
        if not should_alert:
            summary["skipped"][reason] = summary["skipped"].get(reason, 0) + 1
            continue
        alerting.add(city_id)
        summary["cities_alerted"].append(reading.get("city_name"))
        last_sent = repo.get_last_alert_times(city_id, now - timedelta(days=ALERT_HISTORY_DAYS))
        for sub in repo.get_active_subscriptions(city_id):
            last = last_sent.get(sub["id"], "")
            if last >= cooldown_start:
                # Una corrida anterior se quedó sin cupo a la mitad: no se repite
                # a quien ya recibió esta alerta dentro del cooldown.
                delivered.add(city_id)
            else:
                queue.append((last, sub, reading))

    # Un correo por persona con todos sus municipios. Primero quien lleva más
    # tiempo sin recibir una alerta (o nunca la recibió), para que el cupo diario
    # no se gaste siempre en los mismos.
    groups = group_by_email(queue, lambda item: item[1]["email"])
    groups.sort(key=lambda group: max(last for last, _, _ in group))
    for position, group in enumerate(groups):
        result = mailer.send(build_alert_email([(sub, reading) for _, sub, reading in group], site_url))
        if result.error in QUOTA_ERRORS:
            summary["quota_exhausted"] = True
            cut_by_quota = {int(reading["city_id"]) for rest in groups[position:] for _, _, reading in rest}
            break
        summary["deliveries"][result.status] = summary["deliveries"].get(result.status, 0) + 1
        for index, (_, sub, reading) in enumerate(group):
            city_id = int(reading["city_id"])
            repo.insert_delivery({
                "subscription_id": sub["id"], "city_id": city_id, "kind": "alert",
                "reading_timestamp": reading.get("reading_timestamp"), "aqi": reading.get("aqi_us"),
                "status": result.status, "provider": result.provider, "error": result.error,
                "shares_email": index > 0, "created_at": now.isoformat(),
            })
            if result.status == "sent":
                delivered.add(city_id)

    for reading in readings:
        city_id = int(reading["city_id"])
        new_state = {
            "city_id": city_id,
            "last_seen_reading_timestamp": reading.get("reading_timestamp"),
            "last_seen_aqi": reading.get("aqi_us"),
            "updated_at": now.isoformat(),
        }
        if city_id in alerting and city_id in delivered and city_id not in cut_by_quota:
            # El cooldown solo avanza si alguien recibió la alerta de verdad. En
            # dry_run, con la lista de prueba o si el proveedor falla, la
            # siguiente corrida lo vuelve a intentar. Si se acabó el cupo a la
            # mitad, también: la siguiente corrida manda solo a los que faltan.
            new_state.update({
                "last_alert_at": now.isoformat(),
                "last_alert_reading_timestamp": reading.get("reading_timestamp"),
                "last_alert_aqi": reading.get("aqi_us"),
            })
        repo.upsert_city_state(new_state)
    return summary


def run_alerts(repo, mailer: Mailer, now: datetime | None = None, site_url: str = DEFAULT_SITE_URL) -> dict:
    now = now or datetime.now(timezone.utc)
    settings = repo.get_settings()
    purged = repo.purge_expired(now - timedelta(days=DATA_RETENTION_DAYS))
    if mailer.daily_limit is not None and mailer.provider != "dry_run":
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        mailer.budget = max(0, mailer.daily_limit - repo.count_sent_since(day_start))
    confirmations = send_pending_confirmations(repo, mailer, settings, now, site_url)
    alerts = check_city_alerts(repo, mailer, settings, now, site_url)
    return {"mode": mailer.mode, "threshold": settings.default_threshold_aqi, "confirmations": confirmations, "purged": purged, **alerts}


def is_missing_schema_error(error: Exception) -> bool:
    code = getattr(error, "code", None)
    return code in MISSING_SCHEMA_CODES or any(c in str(error) for c in MISSING_SCHEMA_CODES)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Job de alertas de calidad del aire (#61)")
    parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    from supabase_client import get_supabase_client

    mailer = build_mailer_from_env()
    site_url = (os.getenv("ALERTS_SITE_URL") or DEFAULT_SITE_URL).rstrip("/")
    repo = SupabaseAlertsRepository(get_supabase_client())
    try:
        summary = run_alerts(repo, mailer, site_url=site_url)
    except Exception as error:  # noqa: BLE001 - nunca debe romper la ingesta
        if is_missing_schema_error(error):
            logging.warning("Las tablas de alertas no existen todavía (migración sin aplicar). Nada que hacer.")
            return 0
        logging.exception("El job de alertas falló")
        return 1
    logging.info("Resumen de alertas: %s", summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
