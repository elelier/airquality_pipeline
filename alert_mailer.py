"""Envío de correos de alertas (#61) con modo simulado por defecto.

Modos (ALERTS_MAIL_MODE):
- ``dry_run`` (default): no envía nada; solo registra lo que se habría enviado.
- ``resend``: envía con la API de Resend (RESEND_API_KEY, ALERTS_MAIL_FROM).

Protección para pruebas: si ALERTS_EMAIL_ALLOWLIST tiene correos, solo esos
reciben correo real; los demás quedan como ``skipped_not_allowlisted``. En modo
``resend`` la lista es obligatoria salvo ALERTS_ALLOW_ALL_RECIPIENTS=true, que
solo se debe encender con OK explícito de EL.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os

import requests

RESEND_ENDPOINT = "https://api.resend.com/emails"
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
    sender: str | None = None
    session: requests.Session | None = None

    @property
    def provider(self) -> str:
        return "resend" if self.mode == "resend" else "dry_run"

    def is_recipient_allowed(self, email: str) -> bool:
        if self.allow_all:
            return True
        return email.strip().lower() in self.allowlist

    def send(self, message: EmailMessage) -> SendResult:
        if self.mode != "resend":
            logging.info("[dry_run] Correo a %s: %s", mask_email(message.to), message.subject)
            return SendResult(status="dry_run", provider=self.provider)

        if not self.is_recipient_allowed(message.to):
            logging.info("Correo omitido (fuera de la lista de prueba): %s", mask_email(message.to))
            return SendResult(status="skipped_not_allowlisted", provider=self.provider)

        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        payload: dict = {
            "from": self.sender,
            "to": [message.to],
            "subject": message.subject,
            "text": message.text,
            "html": message.html,
        }
        if message.unsubscribe_url:
            # Solo el enlace: el sitio es estático y no recibe el POST de RFC 8058
            # (List-Unsubscribe-Post). La baja ocurre al abrir el enlace.
            payload["headers"] = {"List-Unsubscribe": f"<{message.unsubscribe_url}>"}

        http = self.session or requests
        try:
            response = http.post(RESEND_ENDPOINT, json=payload, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)
        except requests.RequestException as error:
            return SendResult(status="failed", provider=self.provider, error=type(error).__name__)

        if response.status_code >= 300:
            return SendResult(status="failed", provider=self.provider, error=f"http_{response.status_code}")

        return SendResult(status="sent", provider=self.provider)


def build_mailer_from_env(env: dict[str, str] | None = None) -> Mailer:
    env = dict(os.environ if env is None else env)
    mode = (env.get("ALERTS_MAIL_MODE") or "dry_run").strip().lower()
    allowlist = {
        item.strip().lower()
        for item in (env.get("ALERTS_EMAIL_ALLOWLIST") or "").split(",")
        if item.strip()
    }
    allow_all = (env.get("ALERTS_ALLOW_ALL_RECIPIENTS") or "").strip().lower() == "true"

    if mode not in {"dry_run", "resend"}:
        raise ValueError("ALERTS_MAIL_MODE debe ser dry_run o resend.")

    if mode == "resend":
        if not env.get("RESEND_API_KEY") or not env.get("ALERTS_MAIL_FROM"):
            raise ValueError("Modo resend requiere RESEND_API_KEY y ALERTS_MAIL_FROM.")
        if not allowlist and not allow_all:
            raise ValueError(
                "Modo resend requiere ALERTS_EMAIL_ALLOWLIST (pruebas) o ALERTS_ALLOW_ALL_RECIPIENTS=true."
            )

    return Mailer(
        mode=mode,
        allowlist=allowlist,
        allow_all=allow_all,
        api_key=env.get("RESEND_API_KEY"),
        sender=env.get("ALERTS_MAIL_FROM"),
    )
