from datetime import datetime, timedelta, timezone

import pytest

import alerts_job
from alert_mailer import EmailMessage, Mailer, SendResult, build_mailer_from_env, mask_email
from alerts_job import AlertSettings, evaluate_city, run_alerts

NOW = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)
SETTINGS = AlertSettings()


def reading(aqi=120, minutes_ago=30, city_id=9, name="Monterrey"):
    return {
        "city_id": city_id,
        "city_name": name,
        "aqi_us": aqi,
        "reading_timestamp": (NOW - timedelta(minutes=minutes_ago)).isoformat(),
    }


class FakeRepo:
    def __init__(self, readings, states=None, pending=None, active=None, settings=SETTINGS):
        self.readings = readings
        self.states = states or {}
        self.pending = pending or []
        self.active = active or {}
        self.settings = settings
        self.deliveries = []
        self.marked = []
        self.upserts = []

    def get_settings(self):
        return self.settings

    def get_latest_readings(self):
        return self.readings

    def get_city_states(self):
        return self.states

    def upsert_city_state(self, row):
        self.upserts.append(row)
        self.states[row["city_id"]] = {**self.states.get(row["city_id"], {}), **row}

    def get_pending_confirmations(self, created_after, only_emails=None):
        self.pending_filter = only_emails
        if only_emails is None:
            return self.pending
        return [p for p in self.pending if p["email"] in only_emails]

    def mark_confirmation_sent(self, subscription_id, now):
        self.marked.append(subscription_id)

    def get_active_subscriptions(self, city_id):
        return self.active.get(city_id, [])

    def insert_delivery(self, row):
        self.deliveries.append(row)


class RecordingMailer(Mailer):
    def __init__(self, status="sent"):
        super().__init__(mode="resend", allow_all=True, api_key="k", sender="s")
        self.sent: list[EmailMessage] = []
        self._status = status

    def send(self, message):
        self.sent.append(message)
        return SendResult(status=self._status, provider="resend")


SUB = {"id": "sub-1", "email": "el@example.com", "unsubscribe_token": "u-tok"}


@pytest.mark.parametrize(
    "kwargs,state,expected",
    [
        ({"aqi": 101}, None, (True, "above_threshold")),
        ({"aqi": 100}, None, (False, "below_threshold")),
        ({"aqi": None}, None, (False, "no_reading")),
        ({"aqi": 150, "minutes_ago": 181}, None, (False, "stale_reading")),
        ({"aqi": 150}, {"last_alert_at": (NOW - timedelta(hours=11)).isoformat()}, (False, "cooldown")),
        ({"aqi": 150}, {"last_alert_at": (NOW - timedelta(hours=13)).isoformat()}, (True, "above_threshold")),
        ({"aqi": 90}, {"threshold_aqi": 80}, (True, "above_threshold")),
    ],
)
def test_evaluate_city(kwargs, state, expected):
    assert evaluate_city(reading(**kwargs), state, SETTINGS, NOW) == expected


def test_same_reading_never_alerts_twice():
    r = reading(aqi=150)
    state = {"last_alert_reading_timestamp": r["reading_timestamp"], "last_alert_at": (NOW - timedelta(hours=20)).isoformat()}
    assert evaluate_city(r, state, SETTINGS, NOW) == (False, "already_alerted_reading")


def test_alert_goes_to_active_subscribers_and_respects_cooldown_next_run():
    repo = FakeRepo([reading(aqi=130)], active={9: [SUB]})
    mailer = RecordingMailer()

    summary = run_alerts(repo, mailer, now=NOW)
    assert summary["cities_alerted"] == ["Monterrey"]
    assert len(mailer.sent) == 1
    msg = mailer.sent[0]
    assert "AQI 130" in msg.subject and "Monterrey" in msg.subject
    assert "alertas/baja?token=u-tok" in msg.text and msg.unsubscribe_url.endswith("u-tok")
    assert repo.deliveries[0]["kind"] == "alert" and repo.deliveries[0]["status"] == "sent"

    # Una lectura nueva 3 h después, aún alta: no repite por cooldown.
    repo.readings = [{**reading(aqi=140), "reading_timestamp": (NOW + timedelta(hours=3) - timedelta(minutes=10)).isoformat()}]
    summary2 = run_alerts(repo, mailer, now=NOW + timedelta(hours=3))
    assert summary2["cities_alerted"] == []
    assert summary2["skipped"] == {"cooldown": 1}
    assert len(mailer.sent) == 1


def test_below_threshold_updates_last_seen_only():
    repo = FakeRepo([reading(aqi=60)], active={9: [SUB]})
    mailer = RecordingMailer()
    run_alerts(repo, mailer, now=NOW)
    assert mailer.sent == []
    assert "last_alert_at" not in repo.upserts[0]
    assert repo.upserts[0]["last_seen_aqi"] == 60


def test_confirmation_email_contains_both_links_and_is_marked_sent():
    pending = [{"id": "p1", "email": "el@example.com", "city_id": 9, "confirm_token": "c-tok",
                "unsubscribe_token": "u-tok", "cities": {"name": "Monterrey"}}]
    repo = FakeRepo([], pending=pending)
    mailer = RecordingMailer()
    summary = run_alerts(repo, mailer, now=NOW, site_url="https://preview.example")
    assert summary["confirmations"]["sent"] == 1
    assert "https://preview.example/alertas/confirmar?token=c-tok" in mailer.sent[0].text
    assert "https://preview.example/alertas/baja?token=u-tok" in mailer.sent[0].text
    assert repo.marked == ["p1"]


def test_dry_run_does_not_mark_confirmation_as_sent():
    pending = [{"id": "p1", "email": "x@example.com", "city_id": 9, "confirm_token": "c",
                "unsubscribe_token": "u", "cities": {"name": "Monterrey"}}]
    repo = FakeRepo([], pending=pending)
    summary = run_alerts(repo, Mailer(mode="dry_run"), now=NOW)
    assert summary["confirmations"]["dry_run"] == 1
    assert repo.marked == [] and repo.deliveries == []


def test_resend_mode_only_sends_to_allowlist(monkeypatch):
    calls = []

    class FakeResponse:
        status_code = 200

    class FakeSession:
        def post(self, url, json, headers, timeout):
            calls.append(json)
            return FakeResponse()

    mailer = Mailer(mode="resend", allowlist={"el@example.com"}, api_key="k", sender="MtyRespira <a@b.com>", session=FakeSession())
    ok = mailer.send(EmailMessage("EL@example.com", "s", "t", "h", "https://x/baja"))
    skipped = mailer.send(EmailMessage("someone@else.com", "s", "t", "h"))
    assert ok.status == "sent" and skipped.status == "skipped_not_allowlisted"
    assert len(calls) == 1
    assert calls[0]["headers"] == {"List-Unsubscribe": "<https://x/baja>"}


def test_build_mailer_defaults_to_dry_run_and_requires_allowlist_for_resend():
    assert build_mailer_from_env({}).mode == "dry_run"
    with pytest.raises(ValueError):
        build_mailer_from_env({"ALERTS_MAIL_MODE": "resend", "RESEND_API_KEY": "k", "ALERTS_MAIL_FROM": "a@b.com"})
    mailer = build_mailer_from_env({"ALERTS_MAIL_MODE": "resend", "RESEND_API_KEY": "k", "ALERTS_MAIL_FROM": "a@b.com",
                                    "ALERTS_EMAIL_ALLOWLIST": " EL@example.com , "})
    assert mailer.allowlist == {"el@example.com"}


def test_mask_email_hides_address():
    assert mask_email("elier@example.com") == "e***@example.com"


def test_missing_schema_is_detected():
    class E(Exception):
        code = "PGRST205"
    assert alerts_job.is_missing_schema_error(E("relation missing"))


def test_dry_run_does_not_consume_cooldown_so_real_run_still_alerts():
    repo = FakeRepo([reading(aqi=130)], active={9: [SUB]})
    run_alerts(repo, Mailer(mode="dry_run"), now=NOW)
    assert "last_alert_at" not in repo.states[9]

    mailer = RecordingMailer()
    summary = run_alerts(repo, mailer, now=NOW + timedelta(minutes=5))
    assert len(mailer.sent) == 1
    assert repo.states[9]["last_alert_at"]
    assert summary["deliveries"] == {"sent": 1}


def test_failed_or_skipped_deliveries_do_not_consume_cooldown():
    repo = FakeRepo([reading(aqi=130)], active={9: [SUB]})
    run_alerts(repo, RecordingMailer(status="failed"), now=NOW)
    assert "last_alert_at" not in repo.states[9]
    run_alerts(repo, RecordingMailer(status="skipped_not_allowlisted"), now=NOW)
    assert "last_alert_at" not in repo.states[9]


def test_allowlist_filters_confirmation_queue_before_the_batch_limit():
    pending = [
        {"id": f"x{i}", "email": f"user{i}@example.com", "city_id": 9, "confirm_token": "c",
         "unsubscribe_token": "u", "cities": {"name": "Monterrey"}}
        for i in range(150)
    ] + [{"id": "el", "email": "el@example.com", "city_id": 9, "confirm_token": "c-el",
          "unsubscribe_token": "u-el", "cities": {"name": "Monterrey"}}]
    repo = FakeRepo([], pending=pending)
    mailer = RecordingMailer()
    mailer.allow_all = False
    mailer.allowlist = {"el@example.com"}
    run_alerts(repo, mailer, now=NOW)
    assert repo.pending_filter == {"el@example.com"}
    assert [m.to for m in mailer.sent] == ["el@example.com"]
    assert repo.marked == ["el"]
