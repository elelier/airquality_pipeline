"""Envío de correos de alertas (#61) con modo simulado por defecto.

Modos (ALERTS_MAIL_MODE):
- ``dry_run`` (default): no envía nada; solo registra lo que se habría enviado.
- ``cloudflare``: envía con Cloudflare Email Sending
  (CLOUDFLARE_EMAIL_API_TOKEN con permiso "Email Sending Write",
  CLOUDFLARE_ACCOUNT_ID y ALERTS_MAIL_FROM en un dominio de envío verificado).
  En el plan gratis de Cloudflare solo entrega a destinos verificados.
- ``resend``: envía con Resend (RESEND_API_KEY y ALERTS_MAIL_FROM en un dominio
  verificado en Resend). El plan gratis permite 100 correos al día y 3,000 al
  mes; al pasarse responde 429 y el correo no se reintenta solo.

Cupo: ALERTS_DAILY_SEND_LIMIT (opcional) fija cuántos correos reales se mandan
por día UTC. Al llegar al límite, o si el proveedor responde 429, el mailer deja
de enviar en esa corrida y lo pendiente se reintenta en la siguiente.

Protección para pruebas: si ALERTS_EMAIL_ALLOWLIST tiene correos, solo esos
reciben correo real; los demás quedan como ``skipped_not_allowlisted``. En modo
``cloudflare`` y ``resend`` la lista es obligatoria salvo ALERTS_ALLOW_ALL_RECIPIENTS=true, que
solo se debe encender con OK explícito de EL.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
import time

import requests

CLOUDFLARE_SEND_ENDPOINT = "https://api.cloudflare.com/client/v4/accounts/{account_id}/email/sending/send"
RESEND_SEND_ENDPOINT = "https://api.resend.com/emails"
REAL_MODES = {"cloudflare", "resend"}
# Sin cupo: el proveedor respondió 429 o se llegó a ALERTS_DAILY_SEND_LIMIT.
QUOTA_ERRORS = {"rate_limited", "daily_limit"}
# Plan gratis de Resend: 100 correos por día UTC (y 3,000 al mes).
RESEND_FREE_DAILY_LIMIT = 100
# Resend gratis permite 2 peticiones por segundo.
RESEND_MIN_INTERVAL_SECONDS = 0.6
# Fallas que no se arreglan reintentando (rebote permanente o lista de supresión).
PERMANENT_FAILURE_ERRORS = {"bounced_or_suppressed"}
REQUEST_TIMEOUT_SECONDS = 10


@dataclass
class EmailMessage:
    to: str
    subject: str
    text: str
    html: str
    unsubscribe_url: str | None = None


@dataclass
class SendResult:
    status: str  # sent | dry_run | skipped_not_allowlisted | failed
    provider: str
    error: str | None = None


def parse_sender(sender: str | None) -> dict | str | None:
    """Convierte "Nombre <correo>" al objeto {address, name} que pide Cloudflare."""
    if not sender:
        return sender
    sender = sender.strip()
    if sender.endswith(">") and "<" in sender:
        name, _, address = sender[:-1].rpartition("<")
        name = name.strip().strip('"')
        return {"address": address.strip(), "name": name or None}
    return sender


def mask_email(email: str) -> str:
    """Oculta el correo en logs: t***@example.com."""
    local, _, domain = email.partition("@")
    if not domain:
        return "***"
    return f"{local[:1]}***@{domain}"


@dataclass
class Mailer:
    mode: str = "dry_run"
    allowlist: set[str] = field(default_factory=set)
    allow_all: bool = False
    api_key: str | None = None
    account_id: str | None = None
    sender: str | None = None
    session: requests.Session | None = None
    # Correos reales que aún se pueden mandar en esta corrida (None = sin límite).
    budget: int | None = None
    daily_limit: int | None = None
    quota_exhausted: bool = False
    min_interval_seconds: float = 0.0
    _last_send_at: float = 0.0

    @property
    def provider(self) -> str:
        return self.mode if self.mode in REAL_MODES else "dry_run"

    def is_recipient_allowed(self, email: str) -> bool:
        if self.allow_all:
            return True
        return email.strip().lower() in self.allowlist

    def send(self, message: EmailMessage) -> SendResult:
        if self.mode not in REAL_MODES:
            logging.info("[dry_run] Correo a %s: %s", mask_email(message.to), message.subject)
            return SendResult(status="dry_run", provider=self.provider)

        if not self.is_recipient_allowed(message.to):
            logging.info("Correo omitido (fuera de la lista de prueba): %s", mask_email(message.to))
            return SendResult(status="skipped_not_allowlisted", provider=self.provider)

        if self.quota_exhausted:
            return SendResult(status="failed", provider=self.provider, error="rate_limited")
        if self.budget is not None and self.budget <= 0:
            return SendResult(status="failed", provider=self.provider, error="daily_limit")

        if self.min_interval_seconds:
            wait = self.min_interval_seconds - (time.monotonic() - self._last_send_at)
            if wait > 0:
                time.sleep(wait)
            self._last_send_at = time.monotonic()

        result = self._send_resend(message) if self.mode == "resend" else self._send_cloudflare(message)
        if result.error == "rate_limited":
            self.quota_exhausted = True
        if result.status == "sent" and self.budget is not None:
            self.budget -= 1
        return result

    def _unsubscribe_headers(self, message: EmailMessage) -> dict:
        # Solo el enlace: el sitio es estático y no recibe el POST de RFC 8058
        # (List-Unsubscribe-Post). La baja ocurre al abrir el enlace.
        return {"List-Unsubscribe": f"<{message.unsubscribe_url}>"} if message.unsubscribe_url else {}

    def _post(self, url: str, payload: dict):
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        http = self.session or requests
        return http.post(url, json=payload, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)

    def _send_resend(self, message: EmailMessage) -> SendResult:
        payload: dict = {
            "from": (self.sender or "").strip(),
            "to": [message.to],
            "subject": message.subject,
            "text": message.text,
            "html": message.html,
        }
        if extra := self._unsubscribe_headers(message):
            payload["headers"] = extra
        try:
            response = self._post(RESEND_SEND_ENDPOINT, payload)
        except requests.RequestException as error:
            return SendResult(status="failed", provider=self.provider, error=type(error).__name__)
        if response.status_code == 429:
            return SendResult(status="failed", provider=self.provider, error="rate_limited")
        if response.status_code >= 300:
            return SendResult(status="failed", provider=self.provider, error=f"http_{response.status_code}")
        return SendResult(status="sent", provider=self.provider)

    def _send_cloudflare(self, message: EmailMessage) -> SendResult:
        payload: dict = {
            "from": parse_sender(self.sender),
            "to": [message.to],
            "subject": message.subject,
            "text": message.text,
            "html": message.html,
        }
        if extra := self._unsubscribe_headers(message):
            payload["headers"] = extra
        try:
            response = self._post(CLOUDFLARE_SEND_ENDPOINT.format(account_id=self.account_id), payload)
        except requests.RequestException as error:
            return SendResult(status="failed", provider=self.provider, error=type(error).__name__)

        if response.status_code == 429:
            return SendResult(status="failed", provider=self.provider, error="rate_limited")
        if response.status_code >= 300:
            return SendResult(status="failed", provider=self.provider, error=f"http_{response.status_code}")

        try:
            body = response.json()
        except ValueError:
            body = {}
        result = body.get("result") or {}
        if body.get("success") is False:
            return SendResult(status="failed", provider=self.provider, error="api_error")
        if result.get("permanent_bounces") or result.get("suppressed_recipients"):
            return SendResult(status="failed", provider=self.provider, error="bounced_or_suppressed")

        return SendResult(status="sent", provider=self.provider)


REQUIRED_ENV = {
    "cloudflare": ("CLOUDFLARE_EMAIL_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "ALERTS_MAIL_FROM"),
    "resend": ("RESEND_API_KEY", "ALERTS_MAIL_FROM"),
}
API_KEY_ENV = {"cloudflare": "CLOUDFLARE_EMAIL_API_TOKEN", "resend": "RESEND_API_KEY"}


def _clean(env: dict[str, str], name: str) -> str | None:
    # Los secrets pegados a mano suelen traer un salto de línea al final, y
    # requests rechaza la cabecera Authorization (InvalidHeader).
    return (env.get(name) or "").strip() or None


def build_mailer_from_env(env: dict[str, str] | None = None) -> Mailer:
    env = dict(os.environ if env is None else env)
    mode = (env.get("ALERTS_MAIL_MODE") or "dry_run").strip().lower()
    allowlist = {
        item.strip().lower()
        for item in (env.get("ALERTS_EMAIL_ALLOWLIST") or "").split(",")
        if item.strip()
    }
    allow_all = (env.get("ALERTS_ALLOW_ALL_RECIPIENTS") or "").strip().lower() == "true"

    if mode not in {"dry_run", *REAL_MODES}:
        raise ValueError("ALERTS_MAIL_MODE debe ser dry_run, cloudflare o resend.")

    if mode in REAL_MODES:
        required = REQUIRED_ENV[mode]
        if not all(_clean(env, name) for name in required):
            raise ValueError(f"Modo {mode} requiere {', '.join(required)}.")
        if not allowlist and not allow_all:
            raise ValueError(
                f"Modo {mode} requiere ALERTS_EMAIL_ALLOWLIST (pruebas) o ALERTS_ALLOW_ALL_RECIPIENTS=true."
            )

    limit_raw = _clean(env, "ALERTS_DAILY_SEND_LIMIT")
    try:
        daily_limit = int(limit_raw) if limit_raw else None
    except ValueError as error:
        raise ValueError("ALERTS_DAILY_SEND_LIMIT debe ser un número entero.") from error
    if daily_limit is None and mode == "resend":
        daily_limit = RESEND_FREE_DAILY_LIMIT

    return Mailer(
        mode=mode,
        allowlist=allowlist,
        allow_all=allow_all,
        api_key=_clean(env, API_KEY_ENV[mode]) if mode in REAL_MODES else None,
        account_id=_clean(env, "CLOUDFLARE_ACCOUNT_ID"),
        sender=_clean(env, "ALERTS_MAIL_FROM"),
        min_interval_seconds=RESEND_MIN_INTERVAL_SECONDS if mode == "resend" else 0.0,
        daily_limit=daily_limit,
    )
