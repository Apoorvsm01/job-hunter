"""Render the live server's /applications page: every tracked application, sorted by status then
applied date, with counts, days-since-applied and whether the posting is still open, closed, or
removed (deleted by `cleanup`), or was added manually (`job-hunter add-application`). Pure presentation of rows the server reads from SQLite — never
descriptions, never database paths. All text is HTML-escaped; embedded JSON is script-safe."""

from __future__ import annotations

import html
import re
from datetime import date
from typing import Any, Literal

import render_radar
from render_radar import _attr, _e, _json_for_script

from job_hunter.models import MANUAL_SOURCE_KEY
from job_hunter.theme import EMPTY, ResolvedTheme, load_applications_assets

STATUS_ORDER = ("offer", "interviewing", "applied", "saved", "rejected", "withdrawn")
_LIFECYCLE = ("saved", "applied", "interviewing", "offer", "rejected", "withdrawn")
_TEMPLATE_PATH = render_radar._TEMPLATE_DIR / "applications_template.html"
_SCRIPTS = ("radar_live_core.js", "radar_live_sync.js", "applications_ui.js")


def days_since(applied_at: str | None, today: date) -> int | None:
    if not applied_at:
        return None
    try:
        return (today - date.fromisoformat(applied_at)).days
    except ValueError:
        return None


def posting_state(
    job_status: str | None, source_key: str | None = None
) -> Literal["open", "closed", "removed", "manual"]:
    if source_key == MANUAL_SOURCE_KEY:
        return "manual"  # never collected, so there is no posting state to report
    if job_status == "active":
        return "open"
    if job_status == "closed":
        return "closed"
    return "removed"


def _days_text(status: str, applied_at: str | None, today: date) -> str:
    days = days_since(applied_at, today) if status != "saved" else None
    if days is None:
        return ""
    if days <= 0:
        return "Applied today"
    return "Applied 1 day ago" if days == 1 else f"Applied {days} days ago"


def _safe_href(url: str) -> str:
    return html.escape(url, quote=True) if url.lower().startswith(("http://", "https://")) else "#"


def _sort_key(app: dict[str, Any]) -> tuple[int, str, str]:
    order = STATUS_ORDER.index(app["status"]) if app["status"] in STATUS_ORDER else len(STATUS_ORDER)
    # newest applied date first (inverted string ordering), undated last, then most recently edited
    applied = app.get("applied_at") or ""
    inverted = "".join(chr(0x10FFFF - ord(c)) for c in applied) if applied else "\U0010ffff"
    updated = "".join(chr(0x10FFFF - ord(c)) for c in app.get("updated_at") or "")
    return order, inverted, updated


def _posting_text(posting: str) -> str:
    return "Added manually" if posting == "manual" else f"Posting {posting}"


REVIEWED_TAG = "[Apply Reviewed]"  # notes prefix: tailored resume + cover letter checked, ready to submit


def _row_html(app: dict[str, Any], *, posting: str, today: date) -> str:
    status = app["status"]
    options = "".join(
        f'<option value="{s}"{" selected" if s == status else ""}>{s.capitalize()}</option>'
        for s in _LIFECYCLE
    )
    applied = app.get("applied_at") or ""
    disabled = " disabled" if status == "saved" else ""
    meta = " &middot; ".join(
        part for part in (
            _e(app["company"]),
            _e(app.get("location")) if app.get("location") else "",
            f"Score {int(app['score'])}" if app.get("score") is not None else "",
        ) if part
    )
    return (
        f'<article class="app-row" data-source-key="{_attr(app["source_key"])}" '
        f'data-job-id="{_attr(app["job_id"])}" data-status="{_attr(status)}" '
        f'data-applied-at="{_attr(applied)}" data-posting="{posting}" data-company="{_attr(app["company"])}">'
        f'<div class="app-main"><a class="app-title" href="{_safe_href(app["url"])}" target="_blank" '
        f'rel="noopener">{_e(app["title"])}</a>'
        + ('<span class="app-reviewed">Apply Reviewed</span>'
           if (app.get("notes") or "").lstrip().startswith(REVIEWED_TAG) else "")
        + f'<div class="app-sub">{meta} &middot; <span class="posting-{posting}">{_posting_text(posting)}</span></div></div>'
        '<div class="app-controls">'
        f'<a class="app-apply" href="{_safe_href(app["url"])}" target="_blank" rel="noopener">Apply</a>'
        f'<label>Status <select class="app-status">{options}</select></label>'
        f'<label>Applied <input type="date" class="app-date" value="{_attr(applied)}"{disabled}></label>'
        f'<span class="app-days">{_e(_days_text(status, applied or None, today))}</span>'
        f'<label class="app-notes-label">Notes <textarea class="app-notes" rows="2" maxlength="4000">'
        f'\n{_e(app.get("notes"))}</textarea></label>'
        '<button type="button" class="app-delete">Delete</button></div></article>'
    )


def render_applications_page(
    *, applications: list[dict[str, Any]], job_states: dict[str, str], versions: dict[str, str | None],
    today: date, archive_name: str | None = None, theme: ResolvedTheme | None = None,
) -> str:
    ordered = sorted(applications, key=_sort_key)
    rows = "".join(
        _row_html(a, posting=posting_state(job_states.get(f"{a['source_key']}|{a['job_id']}"), a["source_key"]),
                 today=today)
        for a in ordered
    )
    counts = {s: 0 for s in _LIFECYCLE}
    for app in applications:
        counts[app["status"]] = counts.get(app["status"], 0) + 1
    counts_html = f'<span data-count-status="all">Total <b>{len(applications)}</b></span>' + "".join(
        f'<span data-count-status="{s}">{s.capitalize()} <b>{counts[s]}</b></span>' for s in STATUS_ORDER
    )
    companies = sorted({a["company"] for a in applications if a.get("company")}, key=str.lower)
    status_options = (
        '<option value="active" selected>Active (hide rejected and withdrawn)</option>'
        '<option value="">All statuses</option>'
        + "".join(f'<option value="{s}">{s.capitalize()}</option>' for s in STATUS_ORDER)
    )
    company_options = '<option value="">All companies</option>' + "".join(
        f'<option value="{_attr(c)}">{_e(c)}</option>' for c in companies
    )
    filters_html = (
        '<div id="app-filters">'
        f'<label>Status <select id="app-filter-status">{status_options}</select></label>'
        f'<label>Company <select id="app-filter-company">{company_options}</select></label>'
        '</div>'
    )
    scripts = [f"<script>window.__APPS_LIVE__ = {_json_for_script({'versions': versions})};</script>"]
    for name in _SCRIPTS:
        source = (render_radar._TEMPLATE_DIR / name).read_text(encoding="utf-8")
        if "</script" in source.lower():
            raise ValueError(f"{name} must not contain a script terminator")
        scripts.append(f"<script>\n{source}\n</script>")
    active_theme = theme or EMPTY
    apps_css, apps_script = load_applications_assets(
        active_theme.name, render_radar._TEMPLATE_DIR / "themes"
    )
    if active_theme.script_html:
        scripts.append(active_theme.script_html)
    if apps_script:
        scripts.append(apps_script)
    page = _TEMPLATE_PATH.read_text(encoding="utf-8")
    subhead = f"{len(applications)} tracked application{'s' if len(applications) != 1 else ''}. Changes save immediately."
    archive = _e(archive_name) if archive_name else "live"
    tokens = {
        "__TITLE__": "Applications",
        "__SUBHEAD__": _e(subhead),
        "__COUNTS__": counts_html,
        "__FILTERS__": filters_html,
        "__EMPTY_HIDDEN__": " hidden" if applications else "",
        "__ARCHIVE__": archive,
        "__ROWS__": rows,
        "__SCRIPTS__": "\n".join(scripts),
        "__THEME_CSS__": active_theme.css + apps_css,
    }
    # Single pass: substituted text is never rescanned, so titles/notes containing a token are inert.
    return re.sub(r"__[A-Z][A-Z0-9_]*__", lambda m: tokens.get(m.group(0), m.group(0)), page)
