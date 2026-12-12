"""Local web UI: draw an area on a map, pick categories, get an Excel report.

The same Flask application also serves the per-recipient Work & Travel mailer:
``/send`` lets the user edit the letter, configure SMTP and confirm every
single letter before it leaves the computer.
"""

from __future__ import annotations

import logging
import re
import smtplib
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request, send_from_directory

from .categories import CATEGORY_GROUPS, FOOD_CATEGORIES
from .config import NO_DAILY_LIMIT, Settings
from .exporter import STATUS_LABELS, load_contacts, merge_contacts
from .mailer import (
    DEFAULT_SUBJECT,
    DEFAULT_TEMPLATE,
    build_message,
    load_sent_log,
    open_smtp,
    select_recipients,
    send_batch,
    send_one,
    sent_today,
)
from .mailer_state import (
    BOOL_FIELDS,
    FLOAT_FIELDS,
    INT_FIELDS,
    STR_FIELDS,
    display_path,
    list_reports,
    load_state,
    public_state,
    resolve_file,
    save_state,
    save_uploaded_resume,
    sent_log_path,
    settings_from_state,
)
from .models import (
    SOURCE_GUESS,
    SOURCE_LABELS,
    STATUS_GUESS,
    ContactResult,
    is_junk_title,
)
from .pipeline import run
from .progress import ProgressTracker
from .utils import parse_area

log = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
REPORT_SUFFIXES = {".xlsx", ".json"}
RESUME_SUFFIXES = {".pdf", ".doc", ".docx", ".rtf", ".txt"}


class Job:
    def __init__(self, out_dir: Path):
        self.out_dir = out_dir
        self.state = "idle"  # idle | running | done | error
        self.log: list[str] = []
        self.stats: dict = {}
        self.error = ""
        self.started = time.time()
        self.progress = ProgressTracker()
        self.lock = threading.Lock()

    def add(self, line: str) -> None:
        with self.lock:
            self.log.append(line)
            if len(self.log) > 3000:
                del self.log[:1000]

    def snapshot(self) -> dict:
        with self.lock:
            files = []
            report_path = ""
            if self.state == "done":
                for name in ("final_contacts.xlsx", "final_contacts.csv"):
                    if (self.out_dir / name).exists():
                        files.append(name)
                xlsx = self.out_dir / "final_contacts.xlsx"
                if xlsx.exists():
                    report_path = display_path(xlsx)
            return {
                "state": self.state,
                "log": self.log[-600:],
                "stats": self.stats,
                "progress": self.progress.snapshot(),
                "error": self.error,
                "files": files,
                "report_path": report_path,
                "elapsed": round(time.time() - self.started, 1),
            }


class BatchJob:
    """Snapshot of a background batch send, polled by the /send page."""

    def __init__(self, total: int, limit: int, sent_today: int):
        self.state = "running"  # running | done | error
        self.total = total
        self.limit = limit
        self.done = 0
        self.sent = 0
        self.failed = 0
        self.skipped = 0
        self.sent_today = sent_today
        self.current = ""
        self.error = ""
        self.results: dict = {}
        self.started = time.time()
        self.finished = 0.0
        self.lock = threading.Lock()

    def progress(self, info: dict) -> None:
        with self.lock:
            self.done = int(info.get("index") or self.done)
            self.sent = int(info.get("sent") or self.sent)
            self.failed = int(info.get("failed") or self.failed)
            self.skipped = int(info.get("skipped") or self.skipped)
            self.sent_today = int(info.get("sent_today") or self.sent_today)
            self.current = str(info.get("title") or info.get("email") or "")

    def finish(self, results: dict | None = None, error: str = "") -> None:
        with self.lock:
            if results is not None:
                self.results = results
                self.sent = len(results.get("sent") or [])
                self.failed = len(results.get("failed") or [])
                self.skipped = len(results.get("skipped") or [])
                self.sent_today = int(results.get("sent_today") or self.sent_today)
                self.done = self.total
                self.error = str(results.get("error") or "")
            if error:
                self.error = error
            self.state = "error" if (error or self.error) else "done"
            self.current = ""
            self.finished = time.time()

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "state": self.state,
                "total": self.total,
                "done": self.done,
                "sent": self.sent,
                "failed": self.failed,
                "skipped": self.skipped,
                "sent_today": self.sent_today,
                "limit": self.limit,
                "current": self.current,
                "error": self.error,
                "results": self.results,
                "elapsed": round((self.finished or time.time()) - self.started, 1),
            }


def _run_batch_job(
    job: BatchJob,
    *,
    settings: Settings,
    state: dict[str, Any],
    rows: list[ContactResult],
    resume: Path | None,
    delay: float,
    daily_limit: int,
    log_path: Path,
) -> None:
    try:
        results = send_batch(
            rows,
            settings=settings,
            template=state["letter"],
            subject_template=state["subject"],
            resume_path=resume,
            log_path=log_path,
            daily_limit=daily_limit,
            delay=delay,
            on_progress=job.progress,
        )
        job.finish(results)
    except Exception as exc:  # noqa: BLE001 - surfaced in the polling UI
        log.exception("Batch send failed")
        job.finish(error=str(exc))


class _ListHandler(logging.Handler):
    def __init__(self, job: Job):
        super().__init__()
        self.job = job

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - logging glue
        try:
            self.job.add(self.format(record))
        except Exception:
            pass


def _run_job(job: Job, settings: Settings, options: dict) -> None:
    handler = _ListHandler(job)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
    package_logger = logging.getLogger("email_parser")
    package_logger.addHandler(handler)
    previous_level = package_logger.level
    package_logger.setLevel(logging.INFO)
    try:
        job.state = "running"
        results, stats = run(
            settings,
            query=options["query"],
            limit=options["limit"],
            provider=options.get("provider") or None,
            out_dir=job.out_dir,
            use_search=options["use_search"],
            search_limit=options["search_limit"],
            js_fallback=options["js"],
            facebook_browser=options["facebook_browser"],
            facebook_limit=options["facebook_limit"],
            guess=options["guess"],
            categories=options["categories"],
            area=options["area"],
            require_website=options["require_website"],
            progress=job.progress,
        )
        job.stats = stats.as_dict()
        job.state = "done"
        job.progress.update(
            stage="done",
            message=f"Готово: {stats.with_email} e-mail из {stats.filtered} заведений",
            emails_found=stats.with_email,
        )
        job.add(
            f"Готово: {stats.with_email} e-mail из {stats.filtered} заведений. "
            f"Отчёт: {job.out_dir / 'final_contacts.xlsx'}"
        )
    except Exception as exc:  # noqa: BLE001 - shown in the UI
        log.exception("UI run failed")
        job.error = str(exc)
        job.state = "error"
        job.progress.update(stage="error", message=str(exc))
        job.add(f"ERROR: {exc}")
    finally:
        package_logger.removeHandler(handler)
        package_logger.setLevel(previous_level)


# --------------------------------------------------------------- mailer glue
def _payload_config(payload: dict[str, Any]) -> dict[str, Any]:
    nested = payload.get("config")
    if isinstance(nested, dict):
        merged = dict(nested)
        # Flat keys are also accepted for convenience and older clients.
        for key, value in payload.items():
            if key != "config":
                merged.setdefault(key, value)
        return merged
    return payload


def _merge_mail_state(
    state: dict[str, Any], config: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """Overlay unsaved form values onto persisted state (without writing)."""
    merged = dict(state)
    for key in STR_FIELDS:
        if key in config and config[key] is not None:
            merged[key] = str(config[key]).strip()
    for key in BOOL_FIELDS:
        if key in config:
            value = config[key]
            if isinstance(value, str):
                merged[key] = value.strip().lower() not in {"", "0", "false", "no", "off"}
            else:
                merged[key] = bool(value)
    for key in INT_FIELDS:
        if key in config and config[key] is not None:
            try:
                merged[key] = int(config[key])
            except (TypeError, ValueError):
                pass
    for key in FLOAT_FIELDS:
        if key in config and config[key] is not None:
            try:
                merged[key] = float(config[key])
            except (TypeError, ValueError):
                pass
    if "letter" in config and config["letter"] is not None:
        merged["letter"] = str(config["letter"])
    if not str(merged.get("letter") or "").strip():
        merged["letter"] = DEFAULT_TEMPLATE
    if not str(merged.get("subject") or "").strip():
        merged["subject"] = DEFAULT_SUBJECT
    merged["smtp_port"] = max(1, min(65535, int(merged.get("smtp_port") or 587)))
    merged["daily_limit"] = max(1, min(1000, int(merged.get("daily_limit") or 50)))
    password = config.get("smtp_password") if "smtp_password" in config else None
    return merged, (str(password) if password is not None else None)


def _mail_context(
    payload: dict[str, Any], settings: Settings
) -> tuple[dict[str, Any], Settings, dict[str, Any]]:
    config = _payload_config(payload or {})
    state, password = _merge_mail_state(load_state(settings), config)
    mail_settings = settings_from_state(state, settings, password_override=password)
    return state, mail_settings, config


def _resolve_report(settings: Settings, state: dict[str, Any], raw: str) -> Path:
    value = (raw or state.get("report") or "").strip()
    if not value:
        raise FileNotFoundError(
            "Сначала выберите Excel-отчёт. Его создаёт поиск заведений."
        )
    if value.lower().startswith(CITY_REPORT_PREFIX):
        paths = _city_report_paths(settings, value[len(CITY_REPORT_PREFIX):])
        if not paths:
            raise FileNotFoundError(
                "Нет отчётов для города "
                f"«{value[len(CITY_REPORT_PREFIX):].strip()}»."
            )
        return paths[0]
    return resolve_file(settings, value, suffixes=REPORT_SUFFIXES)


CITY_REPORT_PREFIX = "city:"


def _city_report_paths(settings: Settings, city: str) -> list[Path]:
    """Real report files behind a ``city:<name>`` picker value, newest first."""
    target = " ".join((city or "").lower().split())
    if not target:
        return []
    paths: list[Path] = []
    for report in list_reports(settings):
        label = " ".join(str(report.get("city") or "").lower().split())
        if label != target:
            continue
        for raw in report.get("paths") or []:
            try:
                paths.append(resolve_file(settings, raw, suffixes=REPORT_SUFFIXES))
            except (FileNotFoundError, ValueError):
                continue
    return paths


def _load_report_rows(
    settings: Settings, state: dict[str, Any], raw: str = ""
) -> tuple[list[ContactResult], str]:
    """Picker value -> venue rows.  ``city:<name>`` merges all runs of a city."""
    value = str(raw or state.get("report") or "").strip()
    if value.lower().startswith(CITY_REPORT_PREFIX):
        city = value[len(CITY_REPORT_PREFIX):].strip()
        paths = _city_report_paths(settings, city)
        if not paths:
            raise FileNotFoundError(f"Нет отчётов для города «{city}».")
        groups = [load_contacts(path) for path in paths]
        return merge_contacts(groups), city
    path = _resolve_report(settings, state, value)
    return load_contacts(path), display_path(path, settings)


def _resume_for_state(settings: Settings, state: dict[str, Any]) -> Path | None:
    if not state.get("attach_resume"):
        return None
    raw = str(state.get("resume") or "").strip()
    if not raw:
        raise FileNotFoundError(
            "Резюме не выбрано. Загрузите PDF/DOCX или снимите галочку «Прикрепить резюме»."
        )
    return resolve_file(settings, raw, suffixes=RESUME_SUFFIXES)


def _daily_limit_for(state: dict[str, Any]) -> int:
    """Daily cap for one send/batch, honoring the "above the limit" checkbox."""
    if state.get("ignore_daily_limit"):
        return NO_DAILY_LIMIT
    return max(1, int(state.get("daily_limit") or 50))


def _sent_display(entry: dict[str, Any] | None) -> str:
    if not entry:
        return ""
    value = str(entry.get("sent_at", ""))
    return value[:16].replace("T", " ") if value else ""


def _recipient_payload(row: ContactResult, sent: dict[str, dict]) -> dict[str, Any]:
    entry = sent.get(row.primary_email.lower())
    source = row.primary_email_source
    return {
        "title": row.title,
        "email": row.primary_email,
        "status": row.status,
        "status_label": STATUS_LABELS.get(row.status, row.status),
        "source": source,
        "source_label": SOURCE_LABELS.get(source, source),
        "source_url": row.primary_email_source_url,
        "website": row.website,
        "facebook": row.facebook_url,
        "maps": row.google_maps_url,
        "address": row.address,
        "phone": row.phone,
        "category": row.category,
        "chain": row.chain,
        "note": row.note,
        "rating": row.rating,
        "reviews": row.reviews,
        "price": row.price,
        "tip_potential": row.tip_potential,
        "tip_label": row.tip_label,
        "tip_reason": row.tip_reason,
        "sent": bool(entry),
        "sent_at": _sent_display(entry),
        "eligible": not bool(entry),
    }


def _find_recipient(results: list[ContactResult], email: str) -> ContactResult:
    target = (email or "").strip().lower()
    if not target:
        raise ValueError("Не выбран получатель.")
    for row in results:
        if row.primary_email.strip().lower() == target:
            if row.primary_email_source == SOURCE_GUESS or row.status == STATUS_GUESS:
                raise ValueError(
                    "Этот адрес помечен как непроверенная догадка и не может "
                    "использоваться для отправки."
                )
            return row
    raise ValueError("Получатель не найден в выбранном отчёте.")


def _report_payload(
    settings: Settings,
    state: dict[str, Any],
    raw: str,
    *,
    min_tip_potential: int = 0,
    tips_only: bool = False,
) -> dict[str, Any]:
    results, label = _load_report_rows(settings, state, raw)
    sent = load_sent_log(sent_log_path(settings))
    # Old reports can still contain map spam such as "LOCATION!Getaway" —
    # never offer those as letter recipients.
    clean_results = [row for row in results if not is_junk_title(row.title or "")]
    junk = len(results) - len(clean_results)
    recipients, skipped = select_recipients(
        clean_results,
        include_guessed=False,
        include_sent=True,
        sent=sent,
        sort_by_tip=True,
    )
    min_tip = max(0, min(100, int(min_tip_potential or 0)))
    if tips_only and min_tip <= 0:
        min_tip = 70
    filtered = []
    low_tips = 0
    for row in recipients:
        tip = int(getattr(row, "tip_potential", 0) or 0)
        if tip < min_tip:
            low_tips += 1
            continue
        filtered.append(row)
    today = sent_today(sent)
    ignore_limit = bool(state.get("ignore_daily_limit"))
    limit = (
        NO_DAILY_LIMIT if ignore_limit else max(1, int(state.get("daily_limit") or 50))
    )
    rows = [_recipient_payload(row, sent) for row in filtered]
    return {
        "report": label,
        "report_label": label,
        "total": len(results),
        "with_email": sum(1 for row in results if row.primary_email),
        "eligible": sum(1 for item in rows if item["eligible"]),
        "chains": sum(1 for item in rows if item["chain"]),
        "sent_today": today,
        "daily_limit": limit,
        "daily_remaining": max(0, limit - today),
        "ignore_daily_limit": ignore_limit,
        "min_tip_potential": min_tip,
        "tips_only": bool(min_tip > 0),
        "stats": {
            "total": len(results),
            "with_email": sum(1 for row in results if row.primary_email),
            "selected": len(rows),
            "without_email": skipped["without_email"],
            "guessed": skipped["guessed"],
            "duplicate": skipped["duplicate"],
            "already_sent": sum(1 for item in rows if item["sent"]),
            "chains": sum(1 for item in rows if item["chain"]),
            "low_tips": low_tips,
            "junk": junk,
        },
        "recipients": rows,
    }


def _smtp_failure(exc: BaseException) -> tuple[str, int]:
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return (
            "SMTP отклонил логин или пароль. Для Gmail/Yandex/Mail.ru нужен "
            "пароль приложения, а не обычный пароль от почты.",
            400,
        )
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return f"SMTP отклонил адрес получателя: {exc}", 400
    if isinstance(exc, (smtplib.SMTPException, OSError, TimeoutError)):
        return f"Ошибка SMTP: {exc}", 502
    return str(exc), 400


def create_app(settings: Settings | None = None) -> Flask:
    settings = settings or Settings.from_env()
    app = Flask(__name__)
    app.config["JSON_AS_ASCII"] = False
    app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024
    state: dict[str, Job | None] = {"job": None}
    batch_state: dict[str, BatchJob | None] = {"job": None}
    lock = threading.Lock()
    batch_lock = threading.Lock()
    send_lock = threading.Lock()

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            categories=list(FOOD_CATEGORIES),
            groups={name: list(items) for name, items in CATEGORY_GROUPS.items()},
        )

    @app.get("/send")
    def send_page():
        return render_template("send.html")

    @app.post("/api/run")
    def start_run():
        payload = request.get_json(silent=True) or {}
        location = (payload.get("location") or "").strip()
        categories = [str(c).strip() for c in (payload.get("categories") or []) if str(c).strip()]
        try:
            area = parse_area(payload.get("area") or payload.get("bbox") or "")
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        if not categories and not location:
            return jsonify({"error": "Укажите город или выделите область на карте"}), 400
        if categories and not location and area is None:
            return jsonify({"error": "Для категорий нужен город или область на карте"}), 400

        with lock:
            current = state.get("job")
            if current is not None and current.state == "running":
                return jsonify({"error": "Поиск уже идёт, дождитесь завершения"}), 409
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            out_dir = settings.ensure_data_dir() / f"ui-{stamp}"
            out_dir.mkdir(parents=True, exist_ok=True)
            job = Job(out_dir)
            state["job"] = job

        options = {
            "query": location,
            "limit": max(1, int(payload.get("limit") or 100)),
            "provider": payload.get("provider") or "",
            "categories": categories,
            "area": area,
            "use_search": bool(payload.get("use_search", True)),
            "search_limit": max(0, int(payload.get("search_limit") or 0)),
            "js": bool(payload.get("js", False)),
            "facebook_browser": bool(payload.get("facebook_browser", True)),
            "facebook_limit": max(0, int(payload.get("facebook_limit") or 60)),
            "guess": bool(payload.get("guess", False)),
            "require_website": bool(payload.get("only_with_website", False)),
        }

        run_settings = Settings.from_env()
        run_settings.data_dir = settings.data_dir
        thread = threading.Thread(
            target=_run_job, args=(job, run_settings, options), daemon=True
        )
        thread.start()
        return jsonify({"ok": True, "out_dir": str(out_dir)})

    @app.get("/api/status")
    def status():
        job = state.get("job")
        if job is None:
            return jsonify(
                {
                    "state": "idle",
                    "log": [],
                    "stats": {},
                    "files": [],
                    "report_path": "",
                    "progress": ProgressTracker().snapshot(),
                }
            )
        return jsonify(job.snapshot())

    @app.get("/api/download/<name>")
    def download(name: str):
        job = state.get("job")
        if job is None or name not in {"final_contacts.xlsx", "final_contacts.csv", "final_contacts.json"}:
            return jsonify({"error": "not found"}), 404
        return send_from_directory(job.out_dir, name, as_attachment=True)

    # ---------------------------------------------------------- sending UI
    @app.get("/api/send/settings")
    def send_settings():
        data = public_state(settings)
        data["default_letter"] = DEFAULT_TEMPLATE
        data["default_subject"] = DEFAULT_SUBJECT
        data["reports"] = list_reports(settings)
        return jsonify({"ok": True, "settings": data})

    @app.post("/api/send/settings")
    def save_send_settings():
        payload = request.get_json(silent=True) or {}
        config = _payload_config(payload)
        from_email = str(config.get("from_email") or "").strip()
        if from_email and not EMAIL_RE.match(from_email):
            return jsonify({"error": "Проверьте e-mail отправителя."}), 400
        try:
            saved = save_state(settings, config)
        except OSError as exc:
            return jsonify({"error": f"Не удалось сохранить настройки: {exc}"}), 500
        data = public_state(settings, saved)
        data["default_letter"] = DEFAULT_TEMPLATE
        data["default_subject"] = DEFAULT_SUBJECT
        return jsonify({"ok": True, "settings": data})

    @app.get("/api/send/reports")
    def send_reports():
        return jsonify({"ok": True, "reports": list_reports(settings)})

    @app.post("/api/send/upload-resume")
    def upload_resume():
        file = request.files.get("file")
        if file is None or not file.filename:
            return jsonify({"error": "Файл резюме не выбран."}), 400
        content = file.read()
        if not content:
            return jsonify({"error": "Файл резюме пустой."}), 400
        try:
            target = save_uploaded_resume(settings, file.filename, content)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except OSError as exc:
            return jsonify({"error": f"Не удалось сохранить резюме: {exc}"}), 500
        saved = save_state(
            settings,
            {
                "resume": display_path(target, settings),
                "attach_resume": True,
            },
        )
        data = public_state(settings, saved)
        data["default_letter"] = DEFAULT_TEMPLATE
        data["default_subject"] = DEFAULT_SUBJECT
        return jsonify(
            {
                "ok": True,
                "settings": data,
                "resume": display_path(target, settings),
                "name": target.name,
            }
        )

    @app.get("/api/send/recipients")
    def send_recipients():
        state_data = load_state(settings)
        raw = request.args.get("report") or state_data.get("report") or ""
        try:
            min_tip = int(request.args.get("min_tip_potential") or 0)
        except (TypeError, ValueError):
            min_tip = 0
        tips_only = str(request.args.get("tips_only") or "").strip().lower() in {
            "1", "true", "yes", "on",
        }
        try:
            data = _report_payload(
                settings,
                state_data,
                raw,
                min_tip_potential=min_tip,
                tips_only=tips_only,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"ok": True, **data})

    @app.post("/api/send/preview")
    def send_preview():
        payload = request.get_json(silent=True) or {}
        email = str(payload.get("email") or "")
        state_data, mail_settings, _config = _mail_context(payload, settings)
        try:
            results, _label = _load_report_rows(settings, state_data, "")
            row = _find_recipient(results, email)
            resume = _resume_for_state(settings, state_data)
        except (OSError, ValueError, RuntimeError, FileNotFoundError) as exc:
            return jsonify({"error": str(exc)}), 400

        message = build_message(
            row,
            settings=mail_settings,
            template=state_data["letter"],
            subject_template=state_data["subject"],
            resume_path=resume,
        )
        plain_body = message.get_body(preferencelist=("plain",))
        html_body = message.get_body(preferencelist=("html",))
        sent = load_sent_log(sent_log_path(settings))
        recipient = _recipient_payload(row, sent)
        return jsonify(
            {
                "ok": True,
                "recipient": recipient,
                "preview": {
                    "from": str(message.get("From", "")),
                    "to": str(message.get("To", "")),
                    "subject": str(message.get("Subject", "")),
                    "plain": plain_body.get_content() if plain_body else "",
                    "html": html_body.get_content() if html_body else "",
                    "attachments": [
                        part.get_filename()
                        for part in message.iter_attachments()
                        if part.get_filename()
                    ],
                    "source_url": row.primary_email_source_url,
                },
            }
        )

    @app.post("/api/send/test-smtp")
    def test_smtp():
        payload = request.get_json(silent=True) or {}
        running = batch_state.get("job")
        if running is not None and running.state == "running":
            return jsonify({"error": "Сейчас отправляется пачка писем — дождитесь завершения."}), 409
        _state_data, mail_settings, _config = _mail_context(payload, settings)
        if not mail_settings.smtp_host.strip():
            return jsonify({"error": "Укажите SMTP-сервер."}), 400
        try:
            with send_lock:
                server = open_smtp(mail_settings)
                try:
                    server.noop()
                finally:
                    try:
                        server.quit()
                    except Exception:
                        pass
        except (smtplib.SMTPException, OSError, RuntimeError, TimeoutError) as exc:
            message, status = _smtp_failure(exc)
            return jsonify({"error": message}), status
        return jsonify({"ok": True, "message": "SMTP-подключение и вход выполнены."})

    @app.post("/api/send/send")
    def send_confirmed():
        payload = request.get_json(silent=True) or {}
        confirmed = payload.get("confirm") is True or str(
            payload.get("confirm", "")
        ).strip().lower() == "true"
        if not confirmed:
            return (
                jsonify(
                    {
                        "error": "Отправка не подтверждена. Каждое письмо требует "
                        "отдельного подтверждения."
                    }
                ),
                400,
            )

        email = str(payload.get("email") or "").strip()
        state_data, mail_settings, config = _mail_context(payload, settings)
        running = batch_state.get("job")
        if running is not None and running.state == "running":
            return jsonify({"error": "Сейчас отправляется пачка писем — дождитесь завершения."}), 409
        from_email = mail_settings.mail_from or mail_settings.smtp_user
        if not from_email or not EMAIL_RE.match(from_email):
            return jsonify({"error": "Укажите корректный e-mail отправителя."}), 400
        if not mail_settings.smtp_host.strip():
            return jsonify({"error": "Укажите SMTP-сервер и порт."}), 400

        with send_lock:
            try:
                results, _label = _load_report_rows(settings, state_data, "")
                row = _find_recipient(results, email)
                resume = _resume_for_state(settings, state_data)
                result = send_one(
                    row,
                    settings=mail_settings,
                    template=state_data["letter"],
                    subject_template=state_data["subject"],
                    resume_path=resume,
                    log_path=sent_log_path(settings),
                    daily_limit=_daily_limit_for(state_data),
                )
            except (FileNotFoundError, ValueError, RuntimeError) as exc:
                return jsonify({"error": str(exc)}), 400
            except (smtplib.SMTPException, OSError, TimeoutError) as exc:
                message, status = _smtp_failure(exc)
                return jsonify({"error": message}), status

            try:
                save_state(settings, config)
            except OSError as exc:  # The letter left successfully; just report it.
                log.warning("Could not save mailer state after send: %s", exc)

            sent = load_sent_log(sent_log_path(settings))
            return jsonify(
                {
                    "ok": True,
                    "message": f"Письмо отправлено на {row.primary_email}.",
                    "sent_today": result["sent_today"],
                    "recipient": _recipient_payload(row, sent),
                    "entry": result["entry"],
                }
            )

    @app.post("/api/send/send-batch")
    def send_batch_confirmed():
        payload = request.get_json(silent=True) or {}
        confirmed = payload.get("confirm") is True or str(
            payload.get("confirm", "")
        ).strip().lower() == "true"
        if not confirmed:
            return (
                jsonify(
                    {
                        "error": "Отправка пачки не подтверждена. Нажмите "
                        "«Подтвердить и отправить» в окне подтверждения."
                    }
                ),
                400,
            )

        raw_emails = payload.get("emails")
        if not isinstance(raw_emails, list):
            return jsonify({"error": "Передайте список e-mail получателей."}), 400
        emails: list[str] = []
        seen: set[str] = set()
        for raw in raw_emails[:1000]:
            email = str(raw or "").strip().lower()
            if not email or email in seen:
                continue
            seen.add(email)
            emails.append(email)
        if not emails:
            return jsonify({"error": "Выберите хотя бы одного получателя."}), 400

        state_data, mail_settings, config = _mail_context(payload, settings)
        from_email = mail_settings.mail_from or mail_settings.smtp_user
        if not from_email or not EMAIL_RE.match(from_email):
            return jsonify({"error": "Укажите корректный e-mail отправителя."}), 400
        if not mail_settings.smtp_host.strip():
            return jsonify({"error": "Укажите SMTP-сервер и порт."}), 400

        with batch_lock:
            running = batch_state.get("job")
            if running is not None and running.state == "running":
                return (
                    jsonify(
                        {
                            "error": "Пачка уже отправляется. Дождитесь "
                            "завершения или перезагрузите страницу."
                        }
                    ),
                    409,
                )
            if send_lock.locked():
                return (
                    jsonify(
                        {
                            "error": "Сейчас выполняется одиночная отправка или "
                            "проверка SMTP. Подождите несколько секунд."
                        }
                    ),
                    409,
                )
            try:
                results, _label = _load_report_rows(settings, state_data, "")
                rows: list[ContactResult] = []
                for email in emails:
                    rows.append(_find_recipient(results, email))
                resume = _resume_for_state(settings, state_data)
            except (FileNotFoundError, ValueError, RuntimeError) as exc:
                return jsonify({"error": str(exc)}), 400

            daily_limit = _daily_limit_for(state_data)
            try:
                delay = max(0.0, min(600.0, float(state_data.get("delay") or 0)))
            except (TypeError, ValueError):
                delay = 0.0
            log_path = sent_log_path(settings)
            today = sent_today(load_sent_log(log_path))
            job = BatchJob(len(rows), daily_limit, today)
            batch_state["job"] = job

        try:
            save_state(settings, config)
        except OSError as exc:
            log.warning("Could not save mailer state before batch: %s", exc)

        thread = threading.Thread(
            target=_run_batch_job,
            args=(job,),
            kwargs={
                "settings": mail_settings,
                "state": state_data,
                "rows": rows,
                "resume": resume,
                "delay": delay,
                "daily_limit": daily_limit,
                "log_path": log_path,
            },
            daemon=True,
        )
        thread.start()
        return jsonify({"ok": True, "job": job.snapshot()})

    @app.get("/api/send/send-batch/status")
    def send_batch_status():
        job = batch_state.get("job")
        if job is None:
            return jsonify({"ok": True, "state": "idle"})
        return jsonify({"ok": True, **job.snapshot()})

    return app


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Map-based UI for email-parser")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--no-browser", action="store_true", help="do not open the browser")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("ddgs").setLevel(logging.WARNING)
    logging.getLogger("primp").setLevel(logging.WARNING)

    app = create_app()
    url = f"http://{args.host}:{args.port}/"
    send_url = f"http://{args.host}:{args.port}/send"
    if not args.no_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    print(f"UI: {url}")
    print(f"Письма: {send_url}")
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False, threaded=True)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
