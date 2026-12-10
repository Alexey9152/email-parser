"""Personalized mailer: ranking, Excel round-trip and message building."""

from __future__ import annotations

from email_parser.config import Settings
from email_parser.exporter import load_results_xlsx, save_results_xlsx
from email_parser.mailer import (
    DEFAULT_TEMPLATE,
    body_to_html,
    body_to_plain,
    build_message,
    describe_source,
    found_note,
    load_sent_log,
    normalize_statuses,
    save_sent_log,
    select_recipients,
    send_batch,
    send_one,
)
from email_parser.models import (
    SOURCE_FB_PAGE,
    SOURCE_GUESS,
    SOURCE_OSM,
    SOURCE_SEARCH,
    SOURCE_SITE,
    STATUS_FB,
    STATUS_GUESS,
    STATUS_OSM,
    STATUS_SITE,
    ContactResult,
)


def make_row(**kwargs) -> ContactResult:
    base = dict(
        title="Coastal Salt",
        website="https://coastalsaltoc.com",
        facebook_url="https://www.facebook.com/CoastalSaltOC",
        emails=["info@coastalsaltoc.com", "manager@coastalsaltoc.com"],
        email_sources={
            "info@coastalsaltoc.com": SOURCE_SITE,
            "manager@coastalsaltoc.com": SOURCE_FB_PAGE,
        },
        status=STATUS_FB,
    )
    base.update(kwargs)
    return ContactResult(**base)


def test_message_mentions_restaurant_email_and_facebook_source():
    row = make_row()
    settings = Settings(mail_from="alex@example.com", mail_from_name="Alex Los")
    message = build_message(row, settings=settings, template=DEFAULT_TEMPLATE)
    body = message.get_body(preferencelist=("plain",)).get_content()

    assert message["To"] == "manager@coastalsaltoc.com"
    assert message["Subject"] == "Job application — Coastal Salt"
    assert "team at Coastal Salt" in body
    assert "I found this e-mail address on your Facebook page." in body
    assert "manager@coastalsaltoc.com" not in body
    assert "https://www.facebook.com/CoastalSaltOC" not in body
    assert "Alex Los" in body
    assert "June 28, 2027" in body
    assert "**" not in body
    # No resume was passed, so the letter must not claim one is attached.
    assert "attached my Resume" not in body


def test_html_body_renders_bold_bullets_and_clickable_linkedin():
    body = (
        "Hello **Manager**,\n\n"
        "- **Server**\n"
        "- Cashier\n\n"
        "LinkedIn: linkedin.com/in/aleksey-los/"
    )
    rendered = body_to_html(body)

    assert "<strong>Manager</strong>" in rendered
    assert "<ul" in rendered
    assert '<li style="margin:3px 0;"><strong>Server</strong></li>' in rendered
    assert (
        '<a href="https://www.linkedin.com/in/aleksey-los/"'
        in rendered
    )
    assert "linkedin.com/in/aleksey-los/" in rendered

    bold_url = body_to_html("**https://example.com/apply**")
    assert '<strong><a href="https://example.com/apply" target="_blank"' in bold_url


def test_plain_body_keeps_bullets_but_strips_markdown_markers():
    body = "**Hello**\n\n- one\n- two\n\nlinkedin.com/in/aleksey-los/"
    plain = body_to_plain(body)

    assert "**" not in plain
    assert "Hello" in plain
    assert "• one" in plain
    assert "• two" in plain


class _FakeSmtp:
    def __init__(self):
        self.messages = []
        self.quit_called = False

    def send_message(self, message):
        self.messages.append(message)
        return {}

    def quit(self):
        self.quit_called = True


def test_send_one_updates_sent_log_and_blocks_duplicate(tmp_path, monkeypatch):
    server = _FakeSmtp()
    monkeypatch.setattr("email_parser.mailer.open_smtp", lambda _settings: server)
    log_path = tmp_path / "sent_log.json"
    settings = Settings(
        mail_from="alex@example.com",
        smtp_host="smtp.example.com",
        smtp_user="alex@example.com",
        smtp_password="secret",
    )
    row = make_row()

    result = send_one(
        row,
        settings=settings,
        template=DEFAULT_TEMPLATE,
        subject_template="Job application — {restaurant}",
        resume_path=None,
        log_path=log_path,
        daily_limit=5,
    )

    assert result["email"] == "manager@coastalsaltoc.com"
    assert result["sent_today"] == 1
    assert len(server.messages) == 1
    assert server.quit_called
    sent = load_sent_log(log_path)
    assert sent["manager@coastalsaltoc.com"]["restaurant"] == "Coastal Salt"
    assert sent["manager@coastalsaltoc.com"]["status"] == "sent"

    try:
        send_one(
            row,
            settings=settings,
            template=DEFAULT_TEMPLATE,
            subject_template="Job application — {restaurant}",
            resume_path=None,
            log_path=log_path,
            daily_limit=5,
        )
    except RuntimeError as exc:
        assert "уже отправлено" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("duplicate send must be rejected")
    assert len(server.messages) == 1


def test_send_batch_personalizes_every_message(tmp_path, monkeypatch):
    server = _FakeSmtp()
    monkeypatch.setattr("email_parser.mailer.open_smtp", lambda _settings: server)
    log_path = tmp_path / "sent_log.json"
    settings = Settings(
        mail_from="alex@example.com",
        smtp_host="smtp.example.com",
        smtp_user="alex@example.com",
        smtp_password="secret",
    )
    rows = [
        make_row(title="Coastal Salt", emails=["manager@coastalsaltoc.com"], email_sources={}),
        make_row(title="Blue Fin", emails=["hello@bluefin.example"], email_sources={}),
    ]
    progress = []

    result = send_batch(
        rows,
        settings=settings,
        template="Hello {restaurant},\n\n{found_note}",
        subject_template="Job application — {restaurant}",
        resume_path=None,
        log_path=log_path,
        daily_limit=10,
        on_progress=progress.append,
    )

    assert len(result["sent"]) == 2
    assert result["failed"] == []
    assert result["skipped"] == []
    assert result["sent_today"] == 2
    assert len(server.messages) == 2
    assert [message["To"] for message in server.messages] == [
        "manager@coastalsaltoc.com",
        "hello@bluefin.example",
    ]
    assert [message["Subject"] for message in server.messages] == [
        "Job application — Coastal Salt",
        "Job application — Blue Fin",
    ]
    bodies = [
        message.get_body(preferencelist=("plain",)).get_content()
        for message in server.messages
    ]
    assert "Coastal Salt" in bodies[0]
    assert "Blue Fin" in bodies[1]
    assert "Blue Fin" not in bodies[0]
    assert progress and progress[-1]["sent"] == 2

    sent = load_sent_log(log_path)
    assert set(sent) == {"manager@coastalsaltoc.com", "hello@bluefin.example"}
    assert all(entry["status"] == "sent" for entry in sent.values())


def test_send_batch_skips_sent_duplicates_and_respects_daily_limit(tmp_path, monkeypatch):
    from datetime import datetime

    log_path = tmp_path / "sent_log.json"
    save_sent_log(
        log_path,
        {
            "already@example.com": {
                "sent_at": datetime.now().isoformat(timespec="seconds"),
                "status": "sent",
            }
        },
    )
    server = _FakeSmtp()
    monkeypatch.setattr("email_parser.mailer.open_smtp", lambda _settings: server)
    settings = Settings(
        mail_from="alex@example.com",
        smtp_host="smtp.example.com",
        smtp_user="alex@example.com",
        smtp_password="secret",
    )
    rows = [
        make_row(title="Already", emails=["already@example.com"], email_sources={}),
        make_row(title="First", emails=["first@example.com"], email_sources={}),
        make_row(title="Second", emails=["second@example.com"], email_sources={}),
    ]

    result = send_batch(
        rows,
        settings=settings,
        template=DEFAULT_TEMPLATE,
        subject_template="Job application — {restaurant}",
        resume_path=None,
        log_path=log_path,
        daily_limit=2,
    )

    assert [item["email"] for item in result["sent"]] == ["first@example.com"]
    assert [item["email"] for item in result["skipped"]] == [
        "already@example.com",
        "second@example.com",
    ]
    assert result["skipped"][0]["reason"] == "already_sent"
    assert result["skipped"][1]["reason"] == "daily_limit"
    assert len(server.messages) == 1


def test_send_one_respects_daily_limit(tmp_path, monkeypatch):
    from email_parser.mailer import save_sent_log
    from datetime import datetime

    log_path = tmp_path / "sent_log.json"
    save_sent_log(
        log_path,
        {
            "already@example.com": {
                "sent_at": datetime.now().isoformat(timespec="seconds"),
                "status": "sent",
            }
        },
    )
    monkeypatch.setattr(
        "email_parser.mailer.open_smtp",
        lambda _settings: (_ for _ in ()).throw(AssertionError("SMTP must not open")),
    )
    row = make_row()
    settings = Settings(
        mail_from="alex@example.com",
        smtp_host="smtp.example.com",
        smtp_user="alex@example.com",
        smtp_password="secret",
    )

    try:
        send_one(
            row,
            settings=settings,
            template=DEFAULT_TEMPLATE,
            subject_template="Job application — {restaurant}",
            resume_path=None,
            log_path=log_path,
            daily_limit=1,
        )
    except RuntimeError as exc:
        assert "Дневной лимит" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("daily limit must be enforced")


def test_message_mentions_website_source():
    row = make_row(
        emails=["manager@coastalsaltoc.com"],
        email_sources={"manager@coastalsaltoc.com": SOURCE_SITE},
        status=STATUS_SITE,
        facebook_url="",
    )
    phrase, link = describe_source(row)
    assert phrase == "on your website"
    assert link == "https://coastalsaltoc.com"


def test_osm_source_phrase_and_link():
    row = make_row(
        emails=["owner@coastalsaltoc.com"],
        email_sources={"owner@coastalsaltoc.com": SOURCE_OSM},
        status=STATUS_OSM,
        google_maps_url="https://www.google.com/maps/search/?api=1&query=Coastal+Salt",
    )
    phrase, link = describe_source(row)
    assert phrase == "in a public OpenStreetMap listing for your business"
    assert link == ""
    note = found_note(row)
    assert note == (
        "I found this e-mail address in a public OpenStreetMap listing for your business."
    )
    assert "owner@coastalsaltoc.com" not in note
    assert "https://www.google.com/maps/search/" not in note


def test_search_source_phrase_contains_venue_name():
    row = make_row(
        emails=["hello@coastalsaltoc.com"],
        email_sources={"hello@coastalsaltoc.com": SOURCE_SEARCH},
        status="Found via web search",
    )
    phrase, link = describe_source(row)
    assert phrase == "in a public online listing for your business"
    assert link == ""
    assert "hello@coastalsaltoc.com" not in found_note(row)


def test_attachment_is_added(tmp_path):
    resume = tmp_path / "Alex_Los_Resume.pdf"
    resume.write_bytes(b"%PDF-1.4 test")
    settings = Settings(mail_from="alex@example.com")
    message = build_message(
        make_row(),
        settings=settings,
        template=DEFAULT_TEMPLATE,
        resume_path=resume,
    )
    attachments = list(message.iter_attachments())
    assert len(attachments) == 1
    assert attachments[0].get_filename() == "Alex_Los_Resume.pdf"
    body = message.get_body(preferencelist=("plain",)).get_content()
    assert "attached my Resume" in body


def test_select_recipients_skips_guessed_duplicates_and_sent():
    first = make_row()
    second = make_row(title="Another", emails=["info@another.com"], email_sources={})
    guessed = make_row(
        title="Guess",
        emails=["info@guess.com"],
        email_sources={"info@guess.com": SOURCE_GUESS},
        status=STATUS_GUESS,
    )
    duplicate = make_row(
        title="Duplicate",
        emails=["info@another.com"],
        email_sources={},
    )

    selected, stats = select_recipients(
        [first, second, guessed, duplicate],
        sent={"manager@coastalsaltoc.com": {"status": "sent"}},
    )
    emails = [row.primary_email for row in selected]
    assert emails == ["info@another.com"]
    assert stats["guessed"] == 1
    assert stats["duplicate"] == 1
    assert stats["already_sent"] == 1


def test_select_recipients_filters_by_tip_potential():
    rows = [
        make_row(title="High", emails=["high@example.com"], tip_potential=80),
        make_row(title="Low", emails=["low@example.com"], tip_potential=30),
    ]
    selected, stats = select_recipients(rows, min_tip_potential=70)
    assert [r.primary_email for r in selected] == ["high@example.com"]
    assert stats["low_tips"] == 1


def test_select_recipients_sorts_by_tip_potential_descending():
    rows = [
        make_row(title="Low", emails=["low@example.com"], tip_potential=20),
        make_row(title="Best", emails=["best@example.com"], tip_potential=95),
        make_row(title="Mid", emails=["mid@example.com"], tip_potential=55),
    ]
    selected, _stats = select_recipients(rows, sort_by_tip=True)
    assert [r.primary_email for r in selected] == [
        "best@example.com",
        "mid@example.com",
        "low@example.com",
    ]


def test_select_recipients_limit_keeps_highest_tips_when_sorted():
    rows = [
        make_row(title="Low", emails=["low@example.com"], tip_potential=20),
        make_row(title="Best", emails=["best@example.com"], tip_potential=95),
        make_row(title="Mid", emails=["mid@example.com"], tip_potential=55),
    ]
    selected, _stats = select_recipients(rows, sort_by_tip=True, limit=1)
    assert [r.primary_email for r in selected] == ["best@example.com"]


def test_status_filter_accepts_russian_labels():
    assert normalize_statuses("Найден на Facebook") == {STATUS_FB}
    assert normalize_statuses("Found on site") == {STATUS_SITE}


def test_xlsx_round_trip_keeps_primary_email_and_source(tmp_path):
    row = make_row()
    path = tmp_path / "report.xlsx"
    save_results_xlsx(path, [row])
    loaded = load_results_xlsx(path)

    assert len(loaded) == 1
    assert loaded[0].primary_email == "manager@coastalsaltoc.com"
    assert loaded[0].primary_email_source == SOURCE_FB_PAGE
    assert loaded[0].primary_email_source_url == "https://www.facebook.com/CoastalSaltOC"
    assert loaded[0].title == "Coastal Salt"
