"""Tests for the local per-recipient sending UI and its API."""

from __future__ import annotations

import time
from io import BytesIO

from email_parser.config import NO_DAILY_LIMIT, Settings
from email_parser.exporter import save_results_xlsx
from email_parser.mailer import load_sent_log, save_sent_log
from email_parser.mailer_state import load_state, sent_log_path
from email_parser.models import (
    SOURCE_FB_PAGE,
    STATUS_FB,
    ContactResult,
)
from email_parser.webui import create_app


def _contact() -> ContactResult:
    return ContactResult(
        title="Coastal Salt",
        website="https://coastalsaltoc.com",
        facebook_url="https://www.facebook.com/CoastalSaltOC",
        emails=["info@coastalsaltoc.com", "manager@coastalsaltoc.com"],
        email_sources={
            "info@coastalsaltoc.com": SOURCE_FB_PAGE,
            "manager@coastalsaltoc.com": SOURCE_FB_PAGE,
        },
        status=STATUS_FB,
        address="1 Ocean Ave",
    )


def _app(tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        mail_from="alex@example.com",
        mail_from_name="Alex Los",
        smtp_host="smtp.example.com",
        smtp_port=465,
        smtp_user="alex@example.com",
        smtp_ssl=True,
        smtp_starttls=False,
        mail_daily_limit=5,
    )
    report_dir = tmp_path / "ui-test"
    report_dir.mkdir()
    save_results_xlsx(report_dir / "final_contacts.xlsx", [_contact()])
    return settings, create_app(settings)


def _base_config(report: str = "ui-test/final_contacts.xlsx") -> dict:
    return {
        "report": report,
        "letter": "Hello **Manager** at {restaurant},\n\n- **Server**\n- Cashier\n\n"
        "LinkedIn: linkedin.com/in/aleksey-los/",
        "subject": "Job application — {restaurant}",
        "from_email": "alex@example.com",
        "from_name": "Alex Los",
        "reply_to": "",
        "bcc": "",
        "smtp_host": "smtp.example.com",
        "smtp_port": 465,
        "smtp_user": "alex@example.com",
        "smtp_password": "",
        "smtp_ssl": True,
        "smtp_starttls": False,
        "remember_password": True,
        "daily_limit": 5,
        "delay": 0,
        "resume": "",
        "attach_resume": False,
    }


def test_send_page_loads(tmp_path):
    _settings, app = _app(tmp_path)
    response = app.test_client().get("/send")
    assert response.status_code == 200
    assert "Подтвердите отправку" in response.get_data(as_text=True)
    assert "linkedin.com/in/aleksey-los/" in response.get_data(as_text=True)


def test_settings_are_saved_without_exposing_password(tmp_path):
    settings, app = _app(tmp_path)
    client = app.test_client()
    config = _base_config()
    config["letter"] = "Saved **letter**"
    config["remember_password"] = True
    config["smtp_password"] = "super-secret"

    response = client.post("/api/send/settings", json=config)
    assert response.status_code == 200
    saved = response.get_json()["settings"]
    assert saved["letter"].strip() == "Saved **letter**"
    assert saved["has_saved_password"] is True
    assert "smtp_password" not in saved

    state = load_state(settings)
    assert state["letter"].strip() == "Saved **letter**"
    assert state["smtp_password"] == "super-secret"
    assert (tmp_path / "application_email.txt").read_text(encoding="utf-8") == (
        "Saved **letter**\n"
    )

    again = client.get("/api/send/settings").get_json()["settings"]
    assert again["letter"].strip() == "Saved **letter**"
    assert again["has_saved_password"] is True
    assert "smtp_password" not in again


def test_password_is_not_persisted_without_explicit_consent(tmp_path):
    settings, app = _app(tmp_path)
    client = app.test_client()
    config = _base_config()
    config["remember_password"] = False
    config["smtp_password"] = "secret-without-consent"

    response = client.post("/api/send/settings", json=config)
    assert response.status_code == 200
    assert response.get_json()["settings"]["has_saved_password"] is False
    assert load_state(settings)["smtp_password"] == ""


def test_resume_upload_is_saved_and_attached_in_preview(tmp_path):
    _settings, app = _app(tmp_path)
    client = app.test_client()
    client.post("/api/send/settings", json=_base_config())

    response = client.post(
        "/api/send/upload-resume",
        data={"file": (BytesIO(b"%PDF-1.4 fake resume"), "my-resume.pdf")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    body = response.get_json()
    assert body["resume"].endswith("resumes/my-resume.pdf")
    assert body["settings"]["resume_exists"] is True

    preview = client.post(
        "/api/send/preview",
        json={
            **_base_config(),
            "email": "manager@coastalsaltoc.com",
            "resume": body["resume"],
            "attach_resume": True,
        },
    )
    assert preview.status_code == 200
    assert preview.get_json()["preview"]["attachments"] == ["my-resume.pdf"]


def test_recipient_list_and_preview_render_rich_text(tmp_path):
    _settings, app = _app(tmp_path)
    client = app.test_client()
    client.post("/api/send/settings", json=_base_config())

    listing = client.get("/api/send/recipients").get_json()
    assert listing["ok"] is True
    assert listing["stats"]["total"] == 1
    assert listing["stats"]["selected"] == 1
    assert listing["recipients"][0]["email"] == "manager@coastalsaltoc.com"
    assert listing["recipients"][0]["source_label"] == "Facebook (страница)"
    assert listing["recipients"][0]["sent"] is False

    response = client.post(
        "/api/send/preview",
        json={**_base_config(), "email": "manager@coastalsaltoc.com"},
    )
    assert response.status_code == 200
    preview = response.get_json()["preview"]
    assert "<strong>Manager</strong>" in preview["html"]
    assert "<ul" in preview["html"]
    assert "https://www.linkedin.com/in/aleksey-los/" in preview["html"]
    assert "**" not in preview["plain"]
    assert preview["to"] == "manager@coastalsaltoc.com"
    assert preview["attachments"] == []


def test_send_requires_confirmation_and_calls_one_recipient(tmp_path, monkeypatch):
    _settings, app = _app(tmp_path)
    client = app.test_client()
    client.post("/api/send/settings", json=_base_config())

    calls = []

    def fake_send_one(row, **kwargs):
        calls.append((row, kwargs))
        entry = {
            "restaurant": row.title,
            "subject": "Job application — Coastal Salt",
            "sent_at": "2026-10-23T18:00:00",
            "status": "sent",
        }
        save_sent_log(sent_log_path(_settings), {row.primary_email: entry})
        return {
            "email": row.primary_email,
            "entry": entry,
            "sent_today": 1,
        }

    monkeypatch.setattr("email_parser.webui.send_one", fake_send_one)
    payload = {**_base_config(), "email": "manager@coastalsaltoc.com"}

    refused = client.post("/api/send/send", json=payload)
    assert refused.status_code == 400
    assert calls == []

    accepted = client.post("/api/send/send", json={**payload, "confirm": True})
    assert accepted.status_code == 200, accepted.get_json()
    assert len(calls) == 1
    row, kwargs = calls[0]
    assert row.primary_email == "manager@coastalsaltoc.com"
    assert kwargs["log_path"] == sent_log_path(_settings)
    assert accepted.get_json()["recipient"]["sent"] is True


def test_send_rejects_unknown_recipient(tmp_path, monkeypatch):
    _settings, app = _app(tmp_path)
    client = app.test_client()
    client.post("/api/send/settings", json=_base_config())
    monkeypatch.setattr(
        "email_parser.webui.send_one",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("must not send unknown recipient")
        ),
    )
    response = client.post(
        "/api/send/send",
        json={
            **_base_config(),
            "email": "attacker@example.com",
            "confirm": True,
        },
    )
    assert response.status_code == 400
    assert "не найден" in response.get_json()["error"]


def test_invalid_from_email_is_rejected_on_save(tmp_path):
    _settings, app = _app(tmp_path)
    client = app.test_client()
    response = client.post(
        "/api/send/settings",
        json={**_base_config(), "from_email": "not-an-email"},
    )
    assert response.status_code == 400


def _wait_for_batch(client, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = client.get("/api/send/send-batch/status").get_json()
        if data.get("state") != "running":
            return data
        time.sleep(0.01)
    raise AssertionError("batch send did not finish in time")


class _BatchSmtp:
    def __init__(self):
        self.messages = []

    def send_message(self, message):
        self.messages.append(message)
        return {}

    def quit(self):
        pass


def test_batch_send_is_confirmed_personalized_and_logged(tmp_path, monkeypatch):
    settings, app = _app(tmp_path)
    report = tmp_path / "ui-test" / "final_contacts.xlsx"
    save_results_xlsx(
        report,
        [
            ContactResult(
                title="Coastal Salt",
                facebook_url="https://www.facebook.com/CoastalSaltOC",
                emails=["manager@coastalsaltoc.com"],
                email_sources={"manager@coastalsaltoc.com": SOURCE_FB_PAGE},
                status=STATUS_FB,
            ),
            ContactResult(
                title="Blue Fin",
                facebook_url="https://www.facebook.com/BlueFin",
                emails=["hello@bluefin.example"],
                email_sources={"hello@bluefin.example": SOURCE_FB_PAGE},
                status=STATUS_FB,
            ),
        ],
    )
    client = app.test_client()
    client.post("/api/send/settings", json=_base_config())

    smtp = _BatchSmtp()
    monkeypatch.setattr("email_parser.mailer.open_smtp", lambda _settings: smtp)

    emails = ["manager@coastalsaltoc.com", "hello@bluefin.example"]
    refused = client.post(
        "/api/send/send-batch",
        json={**_base_config(), "emails": emails},
    )
    assert refused.status_code == 400
    assert smtp.messages == []

    accepted = client.post(
        "/api/send/send-batch",
        json={**_base_config(), "emails": emails, "confirm": True},
    )
    assert accepted.status_code == 200, accepted.get_json()
    assert accepted.get_json()["job"]["total"] == 2

    data = _wait_for_batch(client)
    assert data["state"] == "done"
    assert len(data["results"]["sent"]) == 2
    assert data["results"]["failed"] == []
    assert data["sent_today"] == 2
    assert [message["To"] for message in smtp.messages] == emails
    assert [message["Subject"] for message in smtp.messages] == [
        "Job application — Coastal Salt",
        "Job application — Blue Fin",
    ]
    assert load_sent_log(sent_log_path(settings)).keys() >= set(emails)

    listing = client.get("/api/send/recipients").get_json()
    assert listing["sent_today"] == 2
    assert all(item["sent"] for item in listing["recipients"])


def test_junk_titles_are_hidden_from_recipients(tmp_path):
    _settings, app = _app(tmp_path)
    report = tmp_path / "ui-test" / "final_contacts.xlsx"
    junk = ContactResult(
        title="LOCATION!Getaway",
        emails=["hello@getaway.example"],
        email_sources={"hello@getaway.example": SOURCE_FB_PAGE},
        status=STATUS_FB,
    )
    save_results_xlsx(report, [junk, _contact()])
    client = app.test_client()

    listing = client.get("/api/send/recipients").get_json()
    titles = [item["title"] for item in listing["recipients"]]
    assert titles == ["Coastal Salt"]
    assert listing["stats"]["junk"] == 1
    assert listing["stats"]["total"] == 2


def test_reports_listing_shows_city_and_venues(tmp_path):
    _settings, app = _app(tmp_path)
    other_dir = tmp_path / "wildwood"
    other_dir.mkdir()
    save_results_xlsx(
        other_dir / "final_contacts.xlsx",
        [_contact()],
        meta={
            "query": "Wildwood, NJ",
            "queries": ["Wildwood, NJ"],
            "provider": "playwright",
        },
    )
    client = app.test_client()

    reports = client.get("/api/send/reports").get_json()["reports"]
    assert reports
    wildwood = next(report for report in reports if report["folder"] == "wildwood")
    assert wildwood["city"] == "Wildwood, NJ"
    assert wildwood["venues"] == 1
    assert wildwood["emails"] == 1
    assert wildwood["important"] is False
    assert wildwood["modified"]
    # One folder -> one report: the JSON twin never doubles the list.
    assert all(sum(1 for r in reports if r["folder"] == f) == 1 for f in {"ui-test", "wildwood"})


def _city_contact(title: str, email: str) -> ContactResult:
    return ContactResult(
        title=title,
        emails=[email],
        email_sources={email: SOURCE_FB_PAGE},
        status=STATUS_FB,
        address=f"{title} St, Ocean City, MD 21842, United States",
    )


def test_big_report_gets_real_city_name_and_important_flag(tmp_path):
    _settings, app = _app(tmp_path)
    big_dir = tmp_path / "ocean-city"
    big_dir.mkdir()
    rows = [_city_contact(f"Venue {i}", f"venue{i}@oc.example") for i in range(60)]
    save_results_xlsx(
        big_dir / "final_contacts.xlsx",
        rows,
        meta={"queries": ["restaurant"], "provider": "playwright"},
    )
    client = app.test_client()

    reports = client.get("/api/send/reports").get_json()["reports"]
    big = next(report for report in reports if report["folder"] == "ocean-city")
    assert big["city"] == "Ocean City, MD"
    assert big["venues"] == 60
    assert big["emails"] == 60
    assert big["important"] is True


def test_report_below_venue_threshold_is_not_important(tmp_path):
    _settings, app = _app(tmp_path)
    small_dir = tmp_path / "small-town"
    small_dir.mkdir()
    rows = [_city_contact(f"Venue {i}", f"venue{i}@small.example") for i in range(12)]
    save_results_xlsx(
        small_dir / "final_contacts.xlsx",
        rows,
        meta={"queries": ["restaurant"], "provider": "playwright"},
    )
    client = app.test_client()

    reports = client.get("/api/send/reports").get_json()["reports"]
    small = next(report for report in reports if report["folder"] == "small-town")
    assert small["venues"] == 12
    assert small["emails"] == 12
    # Fewer than 50 venues: hidden from the default /send picker.
    assert small["important"] is False


def _oc_row(title: str, email: str, number: int) -> ContactResult:
    return ContactResult(
        title=title,
        emails=[email],
        email_sources={email: SOURCE_FB_PAGE},
        status=STATUS_FB,
        address=f"{number} {title.split()[-1]} St, Ocean City, MD 21842, United States",
    )


def test_same_city_runs_merge_into_one_card_and_one_recipient_list(tmp_path):
    _settings, app = _app(tmp_path)
    run_one = tmp_path / "oc-october"
    run_one.mkdir()
    run_two = tmp_path / "oc-december"
    run_two.mkdir()

    shared = _oc_row("Venue A", "a@oc.example", 1)
    fillers = [_oc_row(f"Filler {i}", f"f{i}@oc.example", 100 + i) for i in range(49)]
    save_results_xlsx(run_one / "final_contacts.xlsx", [shared] + fillers)
    save_results_xlsx(
        run_two / "final_contacts.xlsx",
        [shared, _oc_row("Venue B", "b@oc.example", 2)],
    )
    client = app.test_client()

    reports = client.get("/api/send/reports").get_json()["reports"]
    oc_cards = [report for report in reports if report["city"] == "Ocean City, MD"]
    assert len(oc_cards) == 1
    card = oc_cards[0]
    assert card["path"] == "city:Ocean City, MD"
    assert card["reports_count"] == 2
    assert card["venues"] == 52
    assert card["emails"] == 52
    assert card["important"] is True
    assert card["best_path"].endswith("oc-october/final_contacts.xlsx")

    listing = client.get(
        "/api/send/recipients",
        query_string={"report": "city:Ocean City, MD"},
    ).get_json()
    titles = [item["title"] for item in listing["recipients"]]
    assert titles.count("Venue A") == 1
    assert "Venue B" in titles
    assert listing["stats"]["total"] == 51

    # The preview also resolves recipients through the merged city view.
    preview = client.post(
        "/api/send/preview",
        json={**_base_config(), "report": "city:Ocean City, MD", "email": "b@oc.example"},
    )
    assert preview.status_code == 200, preview.get_json()
    assert preview.get_json()["recipient"]["title"] == "Venue B"


def test_ignore_daily_limit_removes_the_cap(tmp_path, monkeypatch):
    settings, app = _app(tmp_path)
    client = app.test_client()
    config = {**_base_config(), "ignore_daily_limit": True, "daily_limit": 1}
    client.post("/api/send/settings", json=config)

    listing = client.get("/api/send/recipients").get_json()
    assert listing["ignore_daily_limit"] is True
    assert listing["daily_remaining"] >= NO_DAILY_LIMIT - 10

    captured = {}

    def fake_send_one(row, **kwargs):
        captured.update(kwargs)
        entry = {
            "restaurant": row.title,
            "subject": "Job application — Coastal Salt",
            "sent_at": "2026-12-10T18:00:00",
            "status": "sent",
        }
        save_sent_log(sent_log_path(settings), {row.primary_email: entry})
        return {
            "email": row.primary_email,
            "entry": entry,
            "sent_today": 1,
        }

    monkeypatch.setattr("email_parser.webui.send_one", fake_send_one)
    response = client.post(
        "/api/send/send",
        json={**config, "email": "manager@coastalsaltoc.com", "confirm": True},
    )
    assert response.status_code == 200, response.get_json()
    assert captured["daily_limit"] == NO_DAILY_LIMIT
