from datetime import datetime, timedelta, timezone

import pytest

import alerts_job
from alert_mailer import EmailMessage, Mailer, SendResult, build_mailer_from_env, mask_email, parse_sender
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
        self.purge_cutoffs = []

    def purge_expired(self, cutoff):
        self.purge_cutoffs.append(cutoff)
        return 0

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

    def count_sent_since(self, since):
        return sum(1 for d in self.deliveries if d["status"] == "sent" and not d.get("shares_email") and d["created_at"] >= since.isoformat())

    def get_last_alert_times(self, city_id, since):
        last = {}
        for d in self.deliveries:
            if (d["kind"] == "alert" and d["status"] == "sent" and d["city_id"] == city_id
                    and d["created_at"] >= since.isoformat()):
                last[d["subscription_id"]] = max(last.get(d["subscription_id"], ""), d["created_at"])
        return last

    def insert_delivery(self, row):
        self.deliveries.append(row)


class RecordingMailer(Mailer):
    def __init__(self, status="sent", error=None):
        super().__init__(mode="cloudflare", allow_all=True, api_key="k", account_id="acc", sender="s")
        self.sent: list[EmailMessage] = []
        self._status = status
        self._error = error

    def send(self, message):
        self.sent.append(message)
        return SendResult(status=self._status, provider="cloudflare", error=self._error)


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


def test_confirmation_email_shows_accents_button_and_escapes_html():
    sub = {"email": "el@example.com", "confirm_token": "c-tok", "unsubscribe_token": "u-tok"}
    msg = alerts_job.build_confirmation_email([sub], ["San Pedro Garza Garcia"], "https://preview.example", 5)
    assert msg.subject == "Confirma tus alertas de calidad del aire · San Pedro Garza García"
    assert "Confirmar mi correo</a>" in msg.html and "vence 5 días" in msg.html and "vence 5 días" in msg.text
    assert "Garcia" not in msg.html + msg.text
    escaped = alerts_job.build_confirmation_email([sub], ["<b>X</b>"], "https://preview.example")
    assert "<b>X</b>" not in escaped.html


def test_permanent_bounce_leaves_confirmation_queue_but_transient_failure_retries():
    pending = [{"id": "p1", "email": "el@example.com", "city_id": 9, "confirm_token": "c",
                "unsubscribe_token": "u", "cities": {"name": "Monterrey"}}]
    bounced = FakeRepo([], pending=pending)
    run_alerts(bounced, RecordingMailer(status="failed", error="bounced_or_suppressed"), now=NOW)
    assert bounced.marked == ["p1"]
    assert bounced.deliveries[0]["error"] == "bounced_or_suppressed"
    transient = FakeRepo([], pending=list(pending))
    run_alerts(transient, RecordingMailer(status="failed", error="http_503"), now=NOW)
    assert transient.marked == []


def test_dry_run_does_not_mark_confirmation_as_sent():
    pending = [{"id": "p1", "email": "x@example.com", "city_id": 9, "confirm_token": "c",
                "unsubscribe_token": "u", "cities": {"name": "Monterrey"}}]
    repo = FakeRepo([], pending=pending)
    summary = run_alerts(repo, Mailer(mode="dry_run"), now=NOW)
    assert summary["confirmations"]["dry_run"] == 1
    assert repo.marked == [] and repo.deliveries == []


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body if body is not None else {
            "success": True,
            "result": {"delivered": ["el@example.com"], "queued": [], "permanent_bounces": [], "suppressed_recipients": []},
        }

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, response=None):
        self.calls = []
        self.response = response or FakeResponse()

    def post(self, url, json, headers, timeout):
        self.calls.append({"url": url, "json": json, "headers": headers})
        return self.response


def test_cloudflare_mode_only_sends_to_allowlist():
    session = FakeSession()
    mailer = Mailer(mode="cloudflare", allowlist={"el@example.com"}, api_key="k", account_id="acc123",
                    sender="MtyRespira <alertas@example.com>", session=session)
    ok = mailer.send(EmailMessage("EL@example.com", "s", "t", "h", "https://x/baja"))
    skipped = mailer.send(EmailMessage("someone@else.com", "s", "t", "h"))
    assert ok.status == "sent" and skipped.status == "skipped_not_allowlisted"
    assert len(session.calls) == 1
    call = session.calls[0]
    assert call["url"] == "https://api.cloudflare.com/client/v4/accounts/acc123/email/sending/send"
    assert call["headers"]["Authorization"] == "Bearer k"
    assert call["json"]["from"] == {"address": "alertas@example.com", "name": "MtyRespira"}
    assert call["json"]["headers"] == {"List-Unsubscribe": "<https://x/baja>"}


def test_cloudflare_bounce_or_api_error_is_failed():
    bounced = FakeResponse(body={"success": True, "result": {"delivered": [], "queued": [],
                                 "permanent_bounces": ["el@example.com"], "suppressed_recipients": []}})
    mailer = Mailer(mode="cloudflare", allow_all=True, api_key="k", account_id="a", sender="a@b.com",
                    session=FakeSession(bounced))
    assert mailer.send(EmailMessage("el@example.com", "s", "t", "h")).status == "failed"
    denied = Mailer(mode="cloudflare", allow_all=True, api_key="k", account_id="a", sender="a@b.com",
                    session=FakeSession(FakeResponse(403, {"success": False})))
    assert denied.send(EmailMessage("el@example.com", "s", "t", "h")).error == "http_403"


def test_parse_sender():
    assert parse_sender("alertas@example.com") == "alertas@example.com"
    assert parse_sender('"Mty Respira" <a@b.com>') == {"address": "a@b.com", "name": "Mty Respira"}


def test_build_mailer_defaults_to_dry_run_and_requires_allowlist_for_cloudflare():
    assert build_mailer_from_env({}).mode == "dry_run"
    base = {"ALERTS_MAIL_MODE": "cloudflare", "CLOUDFLARE_EMAIL_API_TOKEN": "k", "CLOUDFLARE_ACCOUNT_ID": "acc",
            "ALERTS_MAIL_FROM": "a@b.com"}
    with pytest.raises(ValueError):
        build_mailer_from_env(base)
    with pytest.raises(ValueError):
        build_mailer_from_env({**base, "CLOUDFLARE_ACCOUNT_ID": "", "ALERTS_EMAIL_ALLOWLIST": "el@example.com"})
    with pytest.raises(ValueError):
        build_mailer_from_env({"ALERTS_MAIL_MODE": "resend"})
    mailer = build_mailer_from_env({**base, "ALERTS_EMAIL_ALLOWLIST": " EL@example.com , "})
    assert mailer.allowlist == {"el@example.com"} and mailer.account_id == "acc"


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


def test_run_alerts_purges_data_older_than_10_days():
    repo = FakeRepo([])
    summary = run_alerts(repo, Mailer(mode="dry_run"), now=NOW)
    assert repo.purge_cutoffs == [NOW - timedelta(days=10)]
    assert summary["purged"] == 0


def test_supabase_repo_paginates_active_subscriptions():
    from alerts_job import SupabaseAlertsRepository

    data = [{"id": f"s{i:03d}", "email": f"u{i}@example.com", "unsubscribe_token": "t"} for i in range(5)]

    class Query:
        def __init__(self):
            self.bounds = None

        def select(self, *_):
            return self

        def eq(self, *_):
            return self

        def order(self, *_):
            return self

        def range(self, start, end):
            self.bounds = (start, end)
            return self

        def execute(self):
            start, end = self.bounds
            return type("R", (), {"data": data[start:end + 1]})()

    class Client:
        def table(self, _):
            return Query()

    rows = SupabaseAlertsRepository(Client()).get_active_subscriptions(9, page_size=2)
    assert [r["id"] for r in rows] == [d["id"] for d in data]


def test_build_mailer_strips_whitespace_from_pasted_secrets():
    mailer = build_mailer_from_env({
        "ALERTS_MAIL_MODE": "cloudflare", "CLOUDFLARE_EMAIL_API_TOKEN": "tok\n", "CLOUDFLARE_ACCOUNT_ID": " acc \n",
        "ALERTS_MAIL_FROM": "MtyRespira <a@b.com>\n", "ALERTS_EMAIL_ALLOWLIST": "el@example.com",
    })
    assert mailer.api_key == "tok" and mailer.account_id == "acc" and mailer.sender == "MtyRespira <a@b.com>"


# --- Resend y cupo diario ---------------------------------------------------

def resend_mailer(session, **kwargs):
    return Mailer(mode="resend", allow_all=True, api_key="re_test", sender="MtyRespira <alertas@example.com>",
                  session=session, **kwargs)


def test_resend_send_posts_to_resend_with_unsubscribe_header():
    session = FakeSession(FakeResponse(200, {"id": "abc"}))
    result = resend_mailer(session).send(EmailMessage("el@example.com", "Hola", "t", "<p>h</p>", "https://x/baja"))
    assert result.status == "sent" and result.provider == "resend"
    call = session.calls[0]
    assert call["url"] == "https://api.resend.com/emails"
    assert call["headers"]["Authorization"] == "Bearer re_test"
    assert call["json"]["from"] == "MtyRespira <alertas@example.com>"
    assert call["json"]["to"] == ["el@example.com"]
    assert call["json"]["headers"] == {"List-Unsubscribe": "<https://x/baja>"}


def test_resend_429_stops_further_sends_in_the_run():
    session = FakeSession(FakeResponse(429, {"name": "rate_limit_exceeded"}))
    mailer = resend_mailer(session)
    first = mailer.send(EmailMessage("el@example.com", "a", "t", "h"))
    second = mailer.send(EmailMessage("el@example.com", "b", "t", "h"))
    assert first.error == "rate_limited" and second.error == "rate_limited"
    assert len(session.calls) == 1


def test_resend_http_error_is_transient_failure():
    result = resend_mailer(FakeSession(FakeResponse(422, {}))).send(EmailMessage("el@example.com", "a", "t", "h"))
    assert result.status == "failed" and result.error == "http_422"


def test_budget_blocks_sends_without_calling_provider():
    session = FakeSession(FakeResponse(200, {"id": "abc"}))
    mailer = resend_mailer(session, budget=1)
    assert mailer.send(EmailMessage("a@example.com", "a", "t", "h")).status == "sent"
    blocked = mailer.send(EmailMessage("b@example.com", "b", "t", "h"))
    assert blocked.error == "daily_limit" and len(session.calls) == 1


def test_build_mailer_resend_requires_key_and_defaults_to_free_daily_limit():
    env = {"ALERTS_MAIL_MODE": "resend", "RESEND_API_KEY": " re_x\n", "ALERTS_MAIL_FROM": "a@example.com",
           "ALERTS_ALLOW_ALL_RECIPIENTS": "true"}
    mailer = build_mailer_from_env(env)
    assert mailer.provider == "resend" and mailer.api_key == "re_x" and mailer.daily_limit == 100
    assert build_mailer_from_env({**env, "ALERTS_DAILY_SEND_LIMIT": "40"}).daily_limit == 40
    with pytest.raises(ValueError):
        build_mailer_from_env({**env, "RESEND_API_KEY": ""})
    with pytest.raises(ValueError):
        build_mailer_from_env({**env, "ALERTS_ALLOW_ALL_RECIPIENTS": ""})
    with pytest.raises(ValueError):
        build_mailer_from_env({**env, "ALERTS_DAILY_SEND_LIMIT": "cien"})


def test_build_mailer_resend_does_not_use_cloudflare_token():
    env = {"ALERTS_MAIL_MODE": "resend", "CLOUDFLARE_EMAIL_API_TOKEN": "cf", "ALERTS_MAIL_FROM": "a@example.com",
           "ALERTS_ALLOW_ALL_RECIPIENTS": "true"}
    with pytest.raises(ValueError):
        build_mailer_from_env(env)


def test_run_alerts_budget_counts_todays_sent_deliveries():
    subs = [{"id": f"s{i}", "email": f"u{i}@example.com", "unsubscribe_token": "u"} for i in range(3)]
    repo = FakeRepo([reading(aqi=130)], active={9: subs})
    repo.deliveries.append({"status": "sent", "kind": "confirmation", "city_id": 9, "subscription_id": "x",
                            "created_at": (NOW - timedelta(hours=1)).isoformat()})
    repo.deliveries.append({"status": "sent", "kind": "confirmation", "city_id": 9, "subscription_id": "y",
                            "created_at": (NOW - timedelta(days=1)).isoformat()})  # ayer no cuenta
    mailer = resend_mailer(FakeSession(FakeResponse(200, {"id": "abc"})), daily_limit=3)
    summary = run_alerts(repo, mailer, now=NOW)
    assert summary["deliveries"] == {"sent": 2}
    assert summary["quota_exhausted"] is True
    # Se cortó a la mitad: el cooldown no avanza para que la siguiente corrida complete.
    assert "last_alert_at" not in repo.states[9]


def test_next_run_after_quota_only_sends_to_missing_subscribers():
    subs = [{"id": f"s{i}", "email": f"u{i}@example.com", "unsubscribe_token": "u"} for i in range(3)]
    repo = FakeRepo([reading(aqi=130)], active={9: subs})
    session = FakeSession(FakeResponse(200, {"id": "abc"}))
    run_alerts(repo, resend_mailer(session, daily_limit=2), now=NOW)
    later = NOW + timedelta(hours=3)
    repo.readings = [{**reading(aqi=130), "reading_timestamp": (later - timedelta(minutes=10)).isoformat()}]
    session2 = FakeSession(FakeResponse(200, {"id": "abc"}))
    summary = run_alerts(repo, resend_mailer(session2, daily_limit=10), now=later)
    assert [c["json"]["to"] for c in session2.calls] == [["u2@example.com"]]
    assert summary["deliveries"] == {"sent": 1}
    assert repo.states[9]["last_alert_at"] == later.isoformat()


def test_confirmations_stop_on_quota_and_stay_pending():
    pending = [{"id": f"p{i}", "email": f"u{i}@example.com", "city_id": 9, "confirm_token": "c",
                "unsubscribe_token": "u", "cities": {"name": "Monterrey"},
                "created_at": NOW.isoformat()} for i in range(3)]
    repo = FakeRepo([], pending=pending)
    summary = run_alerts(repo, resend_mailer(FakeSession(FakeResponse(200, {"id": "a"})), daily_limit=1), now=NOW)
    assert repo.marked == ["p0"]
    assert summary["confirmations"]["sent"] == 1
    assert summary["confirmations"]["quota_exhausted"] is True
    assert len(repo.deliveries) == 1


def test_daily_quota_rotates_so_no_subscriber_is_starved():
    subs = [{"id": f"s{i}", "email": f"u{i}@example.com", "unsubscribe_token": "u"} for i in range(3)]
    repo = FakeRepo([reading(aqi=130)], active={9: subs})
    run_alerts(repo, resend_mailer(FakeSession(FakeResponse(200, {"id": "a"})), daily_limit=2), now=NOW)
    # Al día siguiente (fuera del cooldown), el cupo vuelve a ser 2 y el aire sigue mal.
    tomorrow = NOW + timedelta(days=1)
    repo.readings = [{**reading(aqi=130), "reading_timestamp": (tomorrow - timedelta(minutes=10)).isoformat()}]
    session = FakeSession(FakeResponse(200, {"id": "a"}))
    run_alerts(repo, resend_mailer(session, daily_limit=2), now=tomorrow)
    assert session.calls[0]["json"]["to"] == ["u2@example.com"]


# --- Varios municipios por persona ------------------------------------------

def test_one_confirmation_email_covers_all_pending_cities_of_a_person():
    cities = [(9, "Monterrey"), (12, "San Pedro Garza Garcia"), (5, "Garcia")]
    pending = [{"id": f"p{i}", "email": "el@example.com", "city_id": i, "confirm_token": f"c{i}",
                "unsubscribe_token": f"u{i}", "cities": {"name": name}} for i, name in cities]
    pending.insert(1, {"id": "otra", "email": "otra@example.com", "city_id": 9, "confirm_token": "c-o",
                       "unsubscribe_token": "u-o", "cities": {"name": "Monterrey"}})
    repo = FakeRepo([], pending=pending)
    mailer = RecordingMailer()
    summary = run_alerts(repo, mailer, now=NOW, site_url="https://preview.example")
    assert summary["confirmations"]["sent"] == 2
    msg = mailer.sent[0]
    assert msg.to == "el@example.com" and msg.subject.endswith("· 3 municipios")
    assert "confirmar?token=c9.c12.c5" in msg.html and "Monterrey, San Pedro Garza García y García" in msg.html
    assert "c9" not in mailer.sent[1].text
    assert sorted(repo.marked) == ["otra", "p12", "p5", "p9"]
    # El cupo cuenta correos, no municipios.
    assert repo.count_sent_since(NOW) == 2


def test_one_alert_email_covers_all_bad_cities_of_a_person():
    readings = [reading(aqi=130), reading(aqi=160, city_id=5, name="Garcia"), reading(aqi=60, city_id=7, name="Guadalupe")]
    subs = {c: [{"id": f"s{c}", "email": "el@example.com", "unsubscribe_token": f"u{c}"}] for c in (9, 5, 7)}
    repo = FakeRepo(readings, active=subs)
    mailer = RecordingMailer()
    summary = run_alerts(repo, mailer, now=NOW)
    assert summary["deliveries"] == {"sent": 1} and len(mailer.sent) == 1
    msg = mailer.sent[0]
    assert msg.subject == "Alerta de calidad del aire en García y Monterrey: AQI hasta 160"
    assert "baja?token=u5.u9" in msg.text and "Guadalupe" not in msg.text
    assert {d["subscription_id"] for d in repo.deliveries} == {"s9", "s5"} and repo.count_sent_since(NOW) == 1
    assert repo.states[9]["last_alert_at"] and repo.states[5]["last_alert_at"]
    assert "last_alert_at" not in repo.states[7]


def test_quota_cut_only_holds_cooldown_of_cities_with_missing_people():
    readings = [reading(aqi=130), reading(aqi=160, city_id=5, name="Garcia")]
    subs = {9: [{"id": "a9", "email": "a@example.com", "unsubscribe_token": "u"}],
            5: [{"id": "a5", "email": "a@example.com", "unsubscribe_token": "u"},
                {"id": "b5", "email": "b@example.com", "unsubscribe_token": "u"}]}
    repo = FakeRepo(readings, active=subs)
    run_alerts(repo, resend_mailer(FakeSession(FakeResponse(200, {"id": "a"})), daily_limit=1), now=NOW)
    assert repo.states[9]["last_alert_at"]
    assert "last_alert_at" not in repo.states[5]


def test_pending_pages_keep_all_cities_of_a_person_together():
    data = [{"id": f"p{i}", "email": f"u{i // 3}@example.com"} for i in range(8)]

    class Query:
        def __getattr__(self, _):
            return lambda *args, **kwargs: self

        def range(self, start, end):
            self.bounds = (start, end)
            return self

        def execute(self):
            start, end = self.bounds
            return type("R", (), {"data": data[start:end + 1]})()

    class Client:
        def table(self, _):
            return Query()

    rows = alerts_job.SupabaseAlertsRepository(Client()).get_pending_confirmations(NOW, page_size=4)
    assert rows == data


def test_confirmations_per_run_are_capped_by_person_not_by_city():
    pending = [{"id": f"p{i}-{c}", "email": f"u{i}@example.com", "city_id": c, "confirm_token": "c",
                "unsubscribe_token": "u", "cities": {"name": "Monterrey"}} for i in range(101) for c in (5, 9)]
    repo = FakeRepo([], pending=pending)
    mailer = RecordingMailer()
    run_alerts(repo, mailer, now=NOW)
    assert len(mailer.sent) == 100 and len(repo.marked) == 200


# --- Diseño del correo de alerta ----------------------------------------------

def alert_email(*readings):
    items = [({"email": "el@example.com", "unsubscribe_token": f"u{r['city_id']}"}, r) for r in readings]
    return alerts_job.build_alert_email(items, "https://preview.example")


def test_alert_email_says_shared_time_once_and_lists_worst_city_first():
    msg = alert_email(reading(aqi=110), reading(aqi=130, city_id=5, name="Garcia"))
    for part in (msg.html, msg.text):
        assert part.count("12 dic, 11:30\u00a0a.\u00a0m.") == 1
        assert part.index("García: " if part is msg.text else ">García<") < part.index("AQI 110" if part is msg.text else "AQI&nbsp;110")
    assert "https://preview.example/?city=garcia" in msg.html and "https://preview.example/?city=garcia" in msg.text
    assert "Ver el aire ahora</a>" in msg.html and "alertas/baja?token=u5.u9" in msg.html


def test_alert_email_shows_each_time_when_readings_differ():
    msg = alert_email(reading(aqi=110), reading(aqi=130, minutes_ago=90, city_id=5, name="Garcia"))
    for part in (msg.html, msg.text):
        assert "11:30\u00a0a.\u00a0m." in part and "10:30\u00a0a.\u00a0m." in part


def test_single_city_alert_email_subject_and_escaping():
    assert alert_email(reading(aqi=130)).subject == (
        "Calidad del aire dañina para grupos sensibles en Monterrey: AQI 130")
    assert "<b>X</b>" not in alert_email(reading(name="<b>X</b>")).html


@pytest.mark.parametrize("aqi,expected", [
    (130, "evita el ejercicio intenso"), (160, "quédate en interiores"),
    (250, "evita toda actividad física"), (350, "evita toda actividad física"),
])
def test_alert_advice_follows_the_worst_category(aqi, expected):
    msg = alert_email(reading(aqi=110), reading(aqi=aqi, city_id=5, name="Garcia"))
    assert expected in msg.html and expected in msg.text


def test_emails_carry_the_site_logo_and_name():
    sub = {"email": "el@example.com", "confirm_token": "c", "unsubscribe_token": "u"}
    confirmation = alerts_job.build_confirmation_email([sub], ["Monterrey"], "https://preview.example")
    for msg in (alert_email(reading(aqi=130)), confirmation):
        assert 'src="https://preview.example/correo/logo.png"' in msg.html and "MonterreyRespira<br>" in msg.html
