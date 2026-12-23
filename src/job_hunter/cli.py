from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import re
import socket
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from . import resume_source
from .adapters import adapter_class
from .adapters.base import source_client
from .applications_export import write_applications_exports
from .atomic import atomic_write_text
from .cleanup import CleanupResult, run_cleanup
from .collector import Collector, select_companies
from .config import contact_problems, load_companies, load_profile, load_settings
from .jd_export import JobHasNoDescription, JobNotFound, export_jd
from .logging_config import configure_logging
from .models import (
    MANUAL_SOURCE_KEY,
    PIPELINE_NON_SUCCESS_STATUSES,
    ApplicationStatus,
    Assessment,
    PipelineStatus,
    format_search_summary,
)
from .pipeline import latest_run_id, read_manifest, run_pipeline
from .rootutil import add_project_argument, chdir_to_project_root, nonneg_int
from .runlock import RunLockHeld, pid_alive, process_start_time
from .search_archive import archive_path, resolve_search_path
from .storage import Storage


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="job-hunter")
    add_project_argument(root)
    sub = root.add_subparsers(dest="command", required=True)
    search = sub.add_parser("search")
    search.add_argument("--companies")
    seen = search.add_mutually_exclusive_group()
    seen.add_argument("--include-seen", action="store_true")
    seen.add_argument("--new-only", action="store_true")
    search.add_argument("--refresh-details", action="store_true")
    search.add_argument(
        "--max-candidates",
        type=nonneg_int,
        help="optional cap on candidates returned; none by default — every prefilter match is kept",
    )
    search.add_argument(
        "--keyword",
        help=(
            "comma-separated keyword(s) (e.g. 'ADAS,Robotics,Product Technical Leader'); "
            "when set, replaces target_title_terms/target_domains as the prefilter's "
            "positive-match set for this run only (the profile file itself is untouched)"
        ),
    )
    search.add_argument("--json", action="store_true")
    output_group = search.add_mutually_exclusive_group()
    output_group.add_argument("--output", type=Path)
    output_group.add_argument(
        "--archive",
        action="store_true",
        help=(
            "write to an auto-named data/searches/{keyword-or-default}_{date}.json instead "
            "of choosing a path yourself with --output. The same keyword (and --companies "
            "scope, if given) on the same day overwrites (today's answer refreshing); a new "
            "day, a different keyword, or a different --companies scope gets its own file, "
            "so an earlier run's candidate snapshot is never silently lost. Mutually "
            "exclusive with --output."
        ),
    )
    search.add_argument("--verbose", action="store_true")
    search.add_argument("--debug", action="store_true")
    sub.add_parser("doctor")
    sub.add_parser("source-status")
    collect = sub.add_parser("collect", help="run the collector in the background")
    collect_sub = collect.add_subparsers(dest="collect_command", required=True)
    collect_start = collect_sub.add_parser("start")
    collect_start.add_argument("--companies", default=None)
    collect_start.add_argument(
        "--slow", action="store_true",
        help="use settings collection.background (1 source at a time, delay between sources)",
    )
    collect_status = collect_sub.add_parser("status")
    collect_status.add_argument("--json", action="store_true")
    collect_sub.add_parser("stop")
    for collect_parser in collect_sub.choices.values():
        add_project_argument(collect_parser, suppress_default=True)
    sub.add_parser("snapshot", help="build an archive from what the collector has stored so far")
    test = sub.add_parser("source-test")
    test.add_argument("company")
    sub.add_parser("db-stats")
    export = sub.add_parser("export")
    export.add_argument("--format", choices=["json"], default="json")
    record = sub.add_parser("record-assessment")
    record.add_argument(
        "--payload",
        required=True,
        help=(
            "JSON object: source_key, job_id, company, title, url, score (0-100), "
            "recommended (bool), matches (list[str]), gaps (list[str]), "
            "optional resume_path"
        ),
    )
    sub.add_parser("export-assessments")
    sub.add_parser("export-feedback")
    sub.add_parser("export-applications")
    add_app = sub.add_parser(
        "add-application",
        help="track an application to a posting job-hunter never collected (source_key 'manual')",
    )
    add_app.add_argument("--company", required=True)
    add_app.add_argument("--title", required=True)
    add_app.add_argument("--url", required=True, help="posting link (http/https)")
    add_app.add_argument(
        "--status", choices=[s.value for s in ApplicationStatus], default=ApplicationStatus.APPLIED.value
    )
    add_app.add_argument("--applied-at", type=date.fromisoformat, default=None, help="YYYY-MM-DD")
    add_app.add_argument("--notes", default=None)
    add_app.add_argument("--location", default=None)
    add_app.add_argument(
        "--job-id", default=None,
        help="stable id for this entry (default: slug of company + title; re-running updates it)",
    )
    sub.add_parser("contact")
    export_jd_cmd = sub.add_parser("export-jd")
    export_jd_cmd.add_argument("source_key")
    export_jd_cmd.add_argument("job_id")
    resume_files = sub.add_parser("resume-files")
    resume_files.add_argument("--resume", type=Path, default=None)
    resume_files.add_argument(
        "--company", default=None,
        help="employer name (the JD's output folder name works); also list the personalization rules that name it",
    )
    resume_files.add_argument(
        "--role", default=None,
        help="job title; also list the personalization rules whose [role: ...] tag matches it "
        "(never pass text copied from a job description here: use --jd)",
    )
    resume_files.add_argument(
        "--jd", type=Path, default=None,
        help="a JD_*.txt export: the role is its first line and the company its data/output/<Company> folder "
        "(--role/--company override); reads the file itself so no job text reaches a shell command line",
    )
    sub.add_parser(
        "reevaluate-sponsorship",
        help=(
            "re-run visa-sponsorship detection against every stored job's existing "
            "description (no network) — use after sponsorship.py's phrase list changes, "
            "or to backfill jobs collected before a source (e.g. a rate-limited one) has "
            "successfully re-fetched since visa_sponsorship was added"
        ),
    )
    sub.add_parser(
        "reevaluate-salary",
        help=(
            "re-run salary detection against every stored job's existing description "
            "(no network) — use after salary.py's pattern changes, or to backfill jobs "
            "collected before salary_evidence existed"
        ),
    )
    sub.add_parser(
        "reevaluate-location",
        help=(
            "re-run U.S.-eligibility detection against every stored job whose "
            "classification came from an ambiguous state/country code (e.g. 'IN'/'DE'/'CA') "
            "present in its own location_raw text (no network) — use after a location.py "
            "disambiguation fix; deliberately skips a job whose ambiguous-looking stored "
            "state instead came from a richer structured field never persisted verbatim, "
            "since there's no local evidence to safely re-derive it from"
        ),
    )
    resolve = sub.add_parser(
        "resolve-search",
        help=(
            "resolve which data/searches/*.json archive a downstream stage (review, radar) "
            "should use, without running a new search — prints the path or exits non-zero "
            "with what's actually available. See docs/skill-split-plan.md section 4."
        ),
    )
    resolve_group = resolve.add_mutually_exclusive_group()
    resolve_group.add_argument("--search", type=Path, help="use this exact archive path")
    resolve_group.add_argument(
        "--keyword", help="resolve to the newest archive for this keyword's slug"
    )
    resolve.add_argument(
        "--companies",
        help=(
            "disambiguate among archives sharing --keyword by --companies scope (same value "
            "originally passed to job-hunter search/pipeline --companies) — omit to resolve "
            "only among unscoped archives, the default and overwhelming majority of real runs. "
            "Ignored together with --search, which always resolves to exactly that path."
        ),
    )
    cleanup = sub.add_parser(
        "cleanup",
        help=(
            "delete jobs closed past retention.closed_job_after_days, and generated "
            "profile-diff/radar reports older than retention.report_after_days (keeping the "
            "latest retention.keep_latest_reports_per_slug per slug regardless of age) — "
            "see config/settings.yaml and docs/retention-cleanup-plan.md. Dry-run by default; "
            "--apply is required to actually delete anything, and writes a pre-delete export "
            "to data/cleanup-exports/ first."
        ),
    )
    cleanup.add_argument(
        "--apply", action="store_true", help="actually delete; without this, only reports what would be deleted"
    )
    cleanup.add_argument(
        "--no-vacuum",
        action="store_true",
        help="skip VACUUM after deleting jobs (only relevant with --apply) — DELETE alone does not shrink the file",
    )
    scope = cleanup.add_mutually_exclusive_group()
    scope.add_argument("--jobs-only", action="store_true", help="only clean the database, not report files")
    scope.add_argument("--reports-only", action="store_true", help="only clean report files, not the database")
    cleanup.add_argument(
        "--no-export",
        action="store_true",
        help="skip writing the pre-delete export record (only relevant with --apply)",
    )
    pipeline = sub.add_parser(
        "pipeline",
        help=(
            "run search -> local-LLM review -> radar report end to end as one Python-owned "
            "command, writing a durable data/runs/<run_id>/manifest.json at every stage — the "
            "same three commands the job-hunter skill documents, sequenced deterministically "
            "instead of by agent prose. See `pipeline-status` to poll a run afterward."
        ),
    )
    pipeline.add_argument("--keyword", help="same as job-hunter search --keyword")
    pipeline.add_argument(
        "--search", type=Path,
        help=(
            "with --no-scrape only: refilter this exact archive instead of resolving one by "
            "--keyword/newest-mtime — use when you already know which archive you want "
            "(mtime-based resolution can pick an unexpected one, e.g. a narrow archive "
            "refiltered more recently than a broader one actually collected later; confirmed "
            "live, see docs/agent-runtime-audit.md). --keyword still applies independently as "
            "the refilter's own positive-match-term override, not just an archive-selection hint."
        ),
    )
    pipeline.add_argument("--companies", help="same as job-hunter search --companies")
    pipeline.add_argument(
        "--limit", type=nonneg_int, help="cap on NEW reviews this run (passed through to the review stage)"
    )
    pipeline.add_argument("--new-only", action="store_true", help="same as job-hunter search --new-only")
    pipeline.add_argument("--refresh-details", action="store_true", help="same as job-hunter search --refresh-details")
    pipeline.add_argument(
        "--max-candidates", type=nonneg_int, help="same as job-hunter search --max-candidates"
    )
    pipeline.add_argument("--skip-review", action="store_true", help="search only; leave review/radar for later")
    pipeline.add_argument(
        "--skip-radar", action="store_true", help="search + review only; skip rendering the HTML report"
    )
    pipeline.add_argument(
        "--no-scrape",
        action="store_true",
        help=(
            "skip the live search stage and re-run scripts/refilter_archive.py against an "
            "already-resolved archive instead (the 'I edited candidate_profile.yaml, show me "
            "the report reflecting that, without a new scrape' workflow) — rejected together "
            "with --companies, since refiltering re-evaluates an archive's own already-"
            "attempted source scope, not a fresh company selection; see "
            "docs/pipeline-refilter-stale-source-plan.md section 4.2"
        ),
    )
    pipeline.add_argument(
        "--review",
        action="store_true",
        help=(
            "with --no-scrape only: also run the local-LLM review stage against whatever the "
            "refilter surfaced as new/changed — review defaults OFF in --no-scrape mode "
            "(opt in with this flag), the opposite default from normal pipeline mode's "
            "--skip-review opt-out"
        ),
    )
    status = sub.add_parser(
        "pipeline-status",
        help="print a pipeline run's manifest — the newest run by default, or --run <id>",
    )
    status.add_argument("--run", help="a specific run_id (default: the newest run overall)")
    why_missed = sub.add_parser(
        "why-missed",
        help="explain why a stored job was not in the radar, and suggest title terms that would admit it",
    )
    why_missed.add_argument(
        "ref",
        help="job id, source_key:job_id, a URL (matched by exact URL or ids in its path) or part of the title",
    )
    why_missed.add_argument("--search", type=Path, default=None, help="check this archive instead of the newest")
    why_missed.add_argument("--keyword", default=None, help="evaluate against this keyword override, like `search --keyword`")
    why_missed.add_argument("--json", action="store_true")
    near_misses = sub.add_parser(
        "near-misses",
        help="report rejected jobs that look relevant from their description, plus vocabulary hints",
    )
    near_misses.add_argument("--min-terms", type=nonneg_int, default=3, help="distinct strong terms required (default 3)")
    near_misses.add_argument("--limit", type=nonneg_int, default=None, help="cap rows (default 100 when listing everything)")
    near_misses.add_argument("--all", action="store_true", help="list all, not only jobs first seen since the last scan")
    near_misses.add_argument("--ignore-term", action="append", default=[], help="strong term to ignore (repeatable; added to the default generic set)")
    near_misses.add_argument("--output-dir", type=Path, default=None, help="where to write the report (default data/near-miss/)")
    near_misses.add_argument("--no-state", action="store_true", help="do not advance the last-scan marker")
    # --project is registered on the root parser above so `job-hunter --project X <command>`
    # works, but argparse subparsers only see arguments that appear *after* the command token —
    # `job-hunter <command> --project X` would otherwise be rejected as unrecognized. Registering
    # it again on every subparser here (rather than only documenting "put it before the
    # subcommand") makes both positions work. This used to re-register with the same `default=None`
    # as the root parser, which was a real bug: argparse's subparser pass runs *after* the root
    # pass and unconditionally re-applies its own default whenever the subcommand's own args don't
    # repeat the flag, so `job-hunter --project X doctor` silently lost `X` the moment `doctor`'s
    # subparser re-defaulted it to `None` (confirmed live, and with a standalone argparse repro).
    # `suppress_default=True` fixes this: a subparser with `default=argparse.SUPPRESS` leaves
    # `args.project` untouched when the flag wasn't given at that position, so whichever parser
    # actually saw it wins either way. Confirmed live: every skills/*/SKILL.md example shows
    # `<command> --project ...` (after the subcommand) — that shape must work, not just be
    # documented as the "wrong" order to avoid.
    for subparser in sub.choices.values():
        add_project_argument(subparser, suppress_default=True)
    return root


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, default=str, ensure_ascii=False)


def _archive_scope_summary(archive_path: Path) -> str:
    """One-line, stderr-only scope summary for `resolve-search` -- how many sources an archive's
    own `source_health` recorded as attempted, and the top few by job count -- so a caller can
    sanity-check what a resolution actually landed on before committing to it (e.g. a --no-scrape
    refilter) instead of discovering a mismatch only by reading the archive's raw JSON by hand.
    Confirmed live as a real gap: mtime-based "newest" resolution picked a 1-company archive over
    a 43-company one collected two days earlier, silently, with nothing short of opening the file
    to reveal it (see docs/agent-runtime-audit.md). Never printed to stdout -- resolve-search's
    stdout contract (the bare resolved path, nothing else) is relied on by scripted callers."""
    try:
        data = json.loads(archive_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "scope: unknown (could not read archive)"
    source_health = data.get("source_health") or []
    if not source_health:
        return "scope: unknown (no source_health recorded)"
    by_count = sorted(source_health, key=lambda h: h.get("job_count") or 0, reverse=True)
    top = [h.get("source_key", "?") for h in by_count[:5]]
    total = len(source_health)
    names = ", ".join(top)
    if total > len(top):
        names += f", ... +{total - len(top)} more"
    plural = "source" if total == 1 else "sources"
    return f"scope: {total} {plural} attempted ({names})"


def _print_cleanup_result(result: CleanupResult) -> None:
    verb = "Deleted" if result.applied else "Eligible for deletion (dry run — nothing deleted)"
    jobs_count = result.closed_jobs_deleted if result.applied else result.closed_jobs_eligible
    print(f"{verb}: {jobs_count} closed job(s)")
    if result.applied and jobs_count:
        print(
            f"  cascaded: {result.assessments_deleted} assessment(s), "
            f"{result.job_feedback_deleted} job_feedback label(s)"
        )
        if result.db_size_before is not None:
            print(
                f"  database: {result.db_size_before:,} -> {result.db_size_after:,} bytes"
            )
    reports = result.reports_deleted if result.applied else result.reports_eligible
    print(f"{verb}: {len(reports)} report file(s)")
    for path in reports:
        print(f"  {path}")
    if result.applied:
        if result.export_path:
            print(f"Wrote pre-delete export: {result.export_path}")
    elif jobs_count or reports:
        print("Re-run with --apply to actually delete these (writes an export first).")


def _write_assessments_export(settings, rows: list[dict[str, Any]]) -> Path:
    path = settings.database_path.parent / "assessments.json"
    atomic_write_text(path, _json(rows) + "\n")
    return path


def _write_feedback_export(settings, rows: list[dict[str, Any]]) -> Path:
    path = settings.database_path.parent / "job_feedback.json"
    atomic_write_text(path, _json(rows) + "\n")
    return path


async def _source_test(key: str) -> int:
    import httpx

    settings = load_settings()
    companies = select_companies(load_companies(), key)
    options = {"timeout": settings.collection.timeout_seconds, "follow_redirects": True}
    async with (
        httpx.AsyncClient(**options) as shared,
        source_client(companies[0], shared, **options) as client,
    ):
        adapter = adapter_class(companies[0].adapter)(companies[0], client, settings.collection)
        health = await adapter.healthcheck()
    print(_json(health.model_dump(mode="json")))
    return 0 if health.status.value in {"ok", "warning"} else 1


def _stealth_browser_check(companies: list | None) -> tuple[str, bool, str]:
    """Only actually a check when a configured, enabled company needs it — the stealth
    headless browser is an opt-in dependency (`--all-extras`), not a default one, so
    its absence is only a real failure for a source that would actually invoke it.
    A pure function of (companies, whether scrapling is importable) so `doctor()`'s
    control flow around config-loading failures stays simple and this stays unit-testable
    without touching the filesystem."""
    stealth_companies = (
        sorted(c.key for c in companies if c.enabled and c.adapter == "stealth_html")
        if companies is not None
        else []
    )
    if not stealth_companies:
        return (
            "stealth browser",
            True,
            "not needed — no enabled company config uses the stealth_html adapter",
        )
    installed = importlib.util.find_spec("scrapling") is not None
    detail = (
        f"required by: {', '.join(stealth_companies)}"
        if installed
        else f"required by: {', '.join(stealth_companies)}, but the 'stealth' dependency "
        "extra is not installed (uv sync --all-extras && uv run scrapling install)"
    )
    return "stealth browser", installed, detail


def _hermes_hook_check() -> tuple[str, bool, str]:
    """Confirms a registered Hermes profile-diff hook's own script still exists on disk —
    catches a stale registration left pointing at a moved/deleted checkout (the relocatable-
    registration fix in `scripts/install_hermes_hook.py` stops a *reinstall* from leaving a stale
    entry behind, but a checkout that's moved without ever re-running `install_skill.sh --hermes`
    from the new location is still silently broken until something surfaces it —
    docs/agent-runtime-audit.md's "Hermes registration is not relocatable" finding, point 4). A
    machine with no Hermes install at all (the common case) is reported OK/not-applicable, not a
    failure — same shape as `_stealth_browser_check`'s "not needed" branch."""
    import yaml

    hermes_home = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
    config_path = hermes_home / "config.yaml"
    if not config_path.exists():
        return "hermes hook", True, "not configured — no Hermes config.yaml found"
    try:
        config = yaml.safe_load(config_path.read_text())
    except yaml.YAMLError as exc:
        return "hermes hook", False, f"{config_path} did not parse: {exc}"
    hooks = config.get("hooks") if isinstance(config, dict) else None
    entries = hooks.get("post_tool_call") if isinstance(hooks, dict) else None
    hook_script = hermes_home / "agent-hooks" / "job-hunter-profile.py"
    registered = isinstance(entries, list) and any(
        isinstance(e, dict) and isinstance(e.get("command"), str) and str(hook_script) in e["command"]
        for e in entries
    )
    if not registered:
        return "hermes hook", True, "not registered"
    if hook_script.exists():
        return "hermes hook", True, str(hook_script)
    return (
        "hermes hook",
        False,
        f"registered in {config_path} but {hook_script} does not exist — re-run "
        "`scripts/install_skill.sh --hermes --update` from the current checkout",
    )


def doctor() -> int:
    checks: list[tuple[str, bool, str]] = []
    checks.append(("python", sys.version_info >= (3, 11), sys.version.split()[0]))
    checks.append(
        (
            "uv environment",
            bool(os.environ.get("VIRTUAL_ENV")),
            os.environ.get("VIRTUAL_ENV", "not active"),
        )
    )
    companies = None
    try:
        settings, companies, profile = load_settings(), load_companies(), load_profile()
        checks.append(("configuration", True, f"{len(companies)} companies"))
        with Storage(settings.database_path):
            pass
        checks.append(("database", True, str(settings.database_path)))
        if profile.resume_path:
            checks.append(("resume", profile.resume_path.exists(), str(profile.resume_path)))
        else:
            checks.append(("resume", True, "not configured; profile-only ranking"))
    except Exception as exc:
        checks.append(("configuration/database", False, str(exc)))
    packages = all(
        importlib.util.find_spec(name) for name in ("httpx", "pydantic", "yaml", "selectolax")
    )
    checks.append(("dependencies", packages, "required imports"))
    try:
        socket.getaddrinfo("example.com", 443)
        checks.append(("DNS", True, "available"))
    except OSError as exc:
        checks.append(("DNS", False, str(exc)))
    checks.append(_stealth_browser_check(companies))
    checks.append(_hermes_hook_check())
    for name, ok, detail in checks:
        print(f"{'OK' if ok else 'FAIL':4} {name}: {detail}")
    return 0 if all(ok for _, ok, _ in checks) else 1


def _manual_job_id(company: str, title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", f"{company} {title}".lower()).strip("-")
    return slug[:200] or "application"


def _add_application(args: argparse.Namespace, settings: Any) -> int:
    """Create (or update, keyed on `--job-id`) one manually-tracked application. The snapshot
    comes from the arguments because there is no `jobs` row to take it from."""
    if not args.url.lower().startswith(("http://", "https://")):
        print("job-hunter: --url must start with http:// or https://", file=sys.stderr)
        return 2
    job_id = args.job_id or _manual_job_id(args.company, args.title)
    changes: dict[str, Any] = {"status": ApplicationStatus(args.status)}
    if args.applied_at is not None:
        changes["applied_at"] = args.applied_at
    if args.notes is not None:
        changes["notes"] = args.notes
    snapshot = {
        "company": args.company, "title": args.title, "url": args.url, "location_raw": args.location,
        "posted_at": None, "score": None, "salary_evidence": None,
    }
    with Storage(settings.database_path) as storage:
        try:
            outcome, row = storage.apply_application(
                MANUAL_SOURCE_KEY, job_id, event_at=datetime.now(UTC), changes=changes,
                snapshot=snapshot, today=date.today(),
            )
        except ValueError as exc:
            message = str(exc).strip().splitlines()[0] if str(exc).strip() else "invalid application"
            print(f"job-hunter: {message}", file=sys.stderr)
            return 2
        rows = storage.export_applications()
    write_applications_exports(settings.database_path.parent, rows)
    print(_json({"outcome": outcome, "item": row}))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        chdir_to_project_root(args.project)
        if args.command == "doctor":
            return doctor()
        settings = load_settings()
        if args.command == "collect":
            from .background import cli_collect

            return cli_collect(args)
        if args.command == "snapshot":
            from .background import cli_snapshot

            return cli_snapshot()
        if args.command == "why-missed":
            from .why_missed import cli_why_missed

            return cli_why_missed(args, settings)
        if args.command == "near-misses":
            from .near_miss import cli_near_misses

            return cli_near_misses(args, settings)
        if args.command == "export-applications":
            with Storage(settings.database_path) as storage:
                rows = storage.export_applications()
            write_applications_exports(settings.database_path.parent, rows)
            print(_json(rows))
            return 0
        if args.command == "add-application":
            return _add_application(args, settings)
        if args.command == "contact":
            try:
                contact = load_profile().contact
            except FileNotFoundError:
                contact = None
            problems = contact_problems(contact) if contact else ["contact: no candidate_profile.yaml found"]
            if problems:
                print(
                    "job-hunter: contact details are not ready — edit the `contact:` block in "
                    "config/candidate_profile.yaml:\n  " + "\n  ".join(problems),
                    file=sys.stderr,
                )
                return 2
            payload = {k: v for k, v in contact.model_dump().items() if v}
            payload["first_name"] = contact.first_name
            payload["last_name"] = contact.last_name
            print(_json(payload))
            return 0
        if args.command == "export-jd":
            try:
                with Storage(settings.database_path) as storage:
                    result = export_jd(
                        storage, args.source_key, args.job_id, project_root=Path.cwd(),
                        output_root=settings.database_path.parent / "output", today=date.today(),
                    )
            except (JobNotFound, JobHasNoDescription) as exc:
                print(f"job-hunter: {exc}", file=sys.stderr)
                return 1
            print(_json({
                "path": str(result.path), "relative_path": result.relative_path,
                "created": result.created, "prompt": result.prompt,
            }))
            return 0
        if args.command == "resume-files":
            root = Path.cwd()
            try:
                profile = load_profile()
            except FileNotFoundError:
                profile = None  # a bare project with no profile file: dated resumes still resolve
            try:
                resolved = resume_source.resolve_master_resume(root, explicit=args.resume, profile=profile)
            except FileNotFoundError as exc:
                print(f"job-hunter: {exc}", file=sys.stderr)
                return 2
            if resolved.source == "profile" and resume_source.is_example(resolved.path):
                print(
                    "job-hunter: only the example resume was found (profile resume_path points at "
                    f"{resolved.path.name}). Add your own config/resume/main_resume_<YYYY-MM-DD>.md "
                    "so a resume is never generated from placeholder text.",
                    file=sys.stderr,
                )
                return 2

            def _s(path: Path | None) -> str | None:
                return str(path) if path else None

            personalization, personalization_warning = resume_source.personalization_status(root)
            if personalization_warning:
                print(f"job-hunter: {personalization_warning}", file=sys.stderr)
            company = args.company
            role = args.role
            if args.jd is not None:
                company = company if company is not None else resume_source.jd_company(args.jd)
                role = role if role is not None else resume_source.jd_title(args.jd)
            problems: list[str] = []
            company_hits: list[dict[str, str]] | None = None
            abbrev_text: str | None = None
            role_hits: list[dict[str, object]] | None = None
            if personalization is not None:
                body = personalization.read_text(encoding="utf-8", errors="replace")
                problems = resume_source.personalization_problems(body)
                abbrev_text = body
                for problem in problems:
                    print(f"job-hunter: personalization.md: {problem}", file=sys.stderr)
                if company is not None:
                    company_hits = resume_source.company_rules(body, company)
                if role is not None:
                    role_hits = resume_source.role_rules(body, role)
            print(_json({
                "master_resume": str(resolved.path),
                "master_resume_source": resolved.source,
                "personalization": _s(personalization),
                "personalization_warning": personalization_warning,
                "personalization_problems": problems,
                "company_abbrev": (
                    resume_source.company_abbrev(company, abbrev_text) if company else None
                ),
                "personalization_company_rules": company_hits,
                "role": role,
                "personalization_role_rules": role_hits,
                "cover_letter_sample": _s(resume_source.find_cover_sample(root)),
                "review_evidence": _s(resume_source.find_review_evidence(root)),
            }))
            return 0
        if args.command in {
            "source-status", "db-stats", "export", "export-assessments", "export-feedback",
        }:
            with Storage(settings.database_path) as storage:
                value = (
                    storage.health_rows()
                    if args.command == "source-status"
                    else storage.stats()
                    if args.command == "db-stats"
                    else storage.export_active()
                    if args.command == "export"
                    else storage.export_assessments()
                    if args.command == "export-assessments"
                    else storage.export_job_feedback()
                )
            if args.command == "export-assessments":
                _write_assessments_export(settings, value)
            elif args.command == "export-feedback":
                _write_feedback_export(settings, value)
            print(_json(value))
            return 0
        if args.command == "reevaluate-sponsorship":
            with Storage(settings.database_path) as storage:
                changed = storage.reevaluate_sponsorship()
            print(f"Re-evaluated visa sponsorship for every stored job; {changed} changed.")
            return 0
        if args.command == "reevaluate-salary":
            with Storage(settings.database_path) as storage:
                changed = storage.reevaluate_salary()
            print(f"Re-evaluated salary for every stored job; {changed} changed.")
            return 0
        if args.command == "reevaluate-location":
            with Storage(settings.database_path) as storage:
                changed = storage.reevaluate_location()
            print(f"Re-evaluated U.S. eligibility for every affected stored job; {changed} changed.")
            return 0
        if args.command == "resolve-search":
            resolved = resolve_search_path(search=args.search, keyword=args.keyword, companies=args.companies)
            print(resolved)
            print(_archive_scope_summary(resolved), file=sys.stderr)
            return 0
        if args.command == "pipeline-status":
            run_id = args.run or latest_run_id()
            if run_id is None:
                print("job-hunter: no pipeline runs found (data/runs is empty)", file=sys.stderr)
                return 2
            manifest = read_manifest(run_id)
            # A manifest can be stuck at RUNNING forever if its process died without updating it
            # (killed, crashed, machine restarted) — the manifest file itself never lies about
            # what it last wrote, so this is a read-time, presentation-only verdict computed here,
            # never persisted back to the manifest (see docs/agent-runtime-audit.md's "abandoned
            # vs. running" finding). `pid_alive` alone isn't sufficient: the OS can reuse a dead
            # process's pid for an unrelated later process, which would make a genuinely-abandoned
            # manifest look live for the wrong reason ("PID reuse" finding). When the manifest
            # recorded `pid_start_time` (process identity, not just a number) and the pid's
            # *current* start time can be determined right now, a mismatch means this isn't the
            # same process anymore — treated as abandoned even though `pid_alive` alone would say
            # "alive". Either side being unavailable (`None`) means "can't verify" and falls back
            # to the original PID-only liveness check, never treated as evidence of reuse.
            current_start_time = (
                process_start_time(manifest.pid)
                if manifest.pid is not None and manifest.pid_start_time is not None
                else None
            )
            pid_reused = (
                manifest.pid_start_time is not None
                and current_start_time is not None
                and current_start_time != manifest.pid_start_time
            )
            abandoned = manifest.status == PipelineStatus.RUNNING and manifest.pid is not None and (
                not pid_alive(manifest.pid) or pid_reused
            )
            payload = manifest.model_dump(mode="json")
            if abandoned:
                payload["last_written_status"] = payload["status"]
                payload["status"] = "abandoned"
            print(_json(payload))
            if abandoned:
                return 2
            return 0 if manifest.status not in PIPELINE_NON_SUCCESS_STATUSES else 2
        if args.command == "pipeline":
            if args.no_scrape and args.companies:
                print(
                    "job-hunter: --companies has no effect with --no-scrape (refiltering "
                    "re-evaluates an archive's own already-attempted source scope, not a "
                    "fresh company selection) — drop one of the two flags",
                    file=sys.stderr,
                )
                return 2
            if args.search and not args.no_scrape:
                print(
                    "job-hunter: --search only applies to --no-scrape (a live search always "
                    "writes a fresh archive rather than resolving an existing one) — add "
                    "--no-scrape or drop --search",
                    file=sys.stderr,
                )
                return 2
            manifest = asyncio.run(
                run_pipeline(
                    settings,
                    Path.cwd(),
                    keyword=args.keyword,
                    search=args.search,
                    companies_filter=args.companies,
                    limit=args.limit,
                    new_only=args.new_only,
                    refresh_details=args.refresh_details,
                    max_candidates=args.max_candidates,
                    skip_review=args.skip_review,
                    skip_radar=args.skip_radar,
                    no_scrape=args.no_scrape,
                    review=args.review,
                )
            )
            print(_json(manifest.model_dump(mode="json")))
            return 0 if manifest.status not in PIPELINE_NON_SUCCESS_STATUSES else 2
        if args.command == "cleanup":
            result = run_cleanup(
                settings,
                apply=args.apply,
                jobs_only=args.jobs_only,
                reports_only=args.reports_only,
                vacuum=not args.no_vacuum,
                write_export=not args.no_export,
            )
            _print_cleanup_result(result)
            return 0
        if args.command == "record-assessment":
            payload = json.loads(args.payload)
            payload.pop("content_hash", None)  # always server-derived, never caller-supplied
            with Storage(settings.database_path) as storage:
                prior_job = storage.get_job(
                    payload.get("source_key", ""), payload.get("job_id", "")
                )
                assessment = Assessment(
                    **payload, content_hash=prior_job["content_hash"] if prior_job else None
                )
                storage.upsert_assessment(assessment)
                rows = storage.export_assessments()
            _write_assessments_export(settings, rows)
            print(_json(assessment.model_dump(mode="json")))
            return 0
        if args.command == "source-test":
            return asyncio.run(_source_test(args.company))
        configure_logging(verbose=args.verbose, debug=args.debug)
        companies = select_companies(load_companies(), args.companies)
        keywords = (
            [term.strip() for term in args.keyword.split(",") if term.strip()]
            if args.keyword
            else None
        )
        result = asyncio.run(
            Collector(settings, companies, load_profile()).search(
                include_seen=not args.new_only,
                new_only=args.new_only,
                refresh_details=args.refresh_details,
                max_candidates=args.max_candidates,
                keywords=keywords,
            )
        )
        rendered = _json(result.model_dump(mode="json"))
        output_path = archive_path(args.keyword, companies=args.companies) if args.archive else args.output
        if output_path:
            atomic_write_text(output_path, rendered + "\n")
            print(f"Archived to: {output_path}")
        if args.json:
            print(rendered)
        else:
            for line in format_search_summary(result.summary):
                print(line)
            for health in result.source_health:
                print(
                    f"{health.source_key}: {health.status.value} ({health.job_count}){': ' + health.message if health.message else ''}"
                )
        return 0 if result.summary.sources_succeeded else 2
    except (FileNotFoundError, ValueError, ValidationError, RunLockHeld) as exc:
        print(f"job-hunter: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
