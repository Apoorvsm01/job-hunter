from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx

from .adapters import adapter_class
from .adapters.base import ListingTimeout, RateLimitError, source_client
from .config import CandidateProfile, CompanyConfig, Settings
from .extras import build_extras, compact_extras, description_keys, salary_source_text
from .health import detect_count_anomaly, detect_field_coverage
from .location import evaluate_location
from .models import (
    HealthStatus,
    Job,
    JobSummary,
    RunInfo,
    SearchResult,
    SearchSummary,
    SourceHealth,
    WorkArrangement,
)
from .normalizer import description_hash
from .prefilter import is_recent, passes_prefilter, passes_recency
from .salary import evaluate_salary
from .sponsorship import evaluate_sponsorship
from .storage import Storage

LOGGER = logging.getLogger(__name__)

ProgressCallback = Callable[[str, str, "SourceHealth | None"], None]


def _failure_fields(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, RateLimitError):
        return {
            "failure_kind": "rate_limited",
            "http_status": exc.http_status,
            "retry_after_seconds": exc.retry_after_seconds,
        }
    if isinstance(exc, ListingTimeout):
        return {"failure_kind": "timeout"}
    return {}


def _partial_message(exc: BaseException, kept: int) -> str:
    if isinstance(exc, RateLimitError):
        reason = f"rate limited (HTTP {exc.http_status})" if exc.http_status else "rate limited"
        if exc.retry_after_seconds is not None:
            reason += f", Retry-After {exc.retry_after_seconds:g}s"
    elif isinstance(exc, ListingTimeout):
        reason = str(exc) or "listing timed out"
    else:
        reason = f"{type(exc).__name__}: {exc}"
    return (
        f"{reason}; kept {kept} job(s) fetched before it stopped; "
        "remainder not collected, will retry next run"
    )


def _job_extras(summary, detail, prior, config) -> dict | None:
    """`jobs.extras` (see extras.py): the listing item is re-captured every run (it is already in
    hand); the detail payload only when a detail was fetched this run, otherwise the stored one is
    kept so a no-refetch run never discards it."""
    stored = _stored_extras(prior)
    listing = compact_extras(summary.raw, skip_keys=description_keys(config))
    detail_part = (detail.extras if detail and detail.extras else None) or (stored.get("detail") if not detail else None)
    extras = build_extras(listing, detail_part)
    from_detail = _from_detail(summary, detail, prior)
    if from_detail:
        extras = {**(extras or {}), "from_detail": from_detail}
    return extras


def _stored_extras(prior) -> dict:
    if prior is None or not prior["extras"]:
        return {}
    try:
        return json.loads(prior["extras"])
    except ValueError:
        return {}


def _plain(value):
    """A summary/detail value as JSON stores it; "unknown" arrangement counts as no value."""
    if isinstance(value, datetime):
        return value.isoformat()
    value = getattr(value, "value", value)
    return None if value in ("", "unknown") else value


# Fields a detail page can state differently from (or in addition to) the listing.
_DETAIL_FIELDS = ("location_raw", "city", "state", "country", "work_arrangement", "posted_at")


def _from_detail(summary, detail, prior) -> dict:
    """`{field: [listing value, detail value]}`, kept in `extras["from_detail"]` so a run that
    skips the detail fetch reaches the same answer as the run that made it."""
    if detail is None:
        return _stored_extras(prior).get("from_detail") or {}
    record = {}
    for name in _DETAIL_FIELDS:
        listed, found = _plain(getattr(summary, name)), _plain(getattr(detail, name))
        # location_raw is recorded even when the detail has none: it says which listing location
        # the stored country/state were resolved for.
        if (name == "location_raw" and listed is not None) or (found is not None and found != listed):
            record[name] = [listed, found]
    return record


def _resolved(name, summary, detail, record):
    """This run's detail, else what an earlier detail said for this same listing value, else the
    listing."""
    found = getattr(detail, name) if detail else None
    if _plain(found) is not None:
        return found
    listed = getattr(summary, name)
    remembered = record.get(name)
    if detail is None and remembered and remembered[0] == _plain(listed):
        return remembered[1] or listed
    return listed


class Collector:
    def __init__(
        self,
        settings: Settings,
        companies: list[CompanyConfig],
        profile: CandidateProfile,
        source_delay_seconds: float = 0.0,
    ):
        self.settings = settings
        self.companies = companies
        self.profile = profile
        self.source_delay_seconds = source_delay_seconds
        self._sources_started = 0

    async def search(
        self,
        *,
        include_seen: bool = True,
        new_only: bool = False,
        refresh_details: bool = False,
        max_candidates: int | None = None,
        keywords: list[str] | None = None,
        progress: ProgressCallback | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> SearchResult:
        started = datetime.now(UTC)
        run_id = str(uuid4())
        limits = httpx.Limits(
            max_connections=self.settings.collection.max_connections,
            max_keepalive_connections=self.settings.collection.max_keepalive_connections,
        )
        timeout = httpx.Timeout(self.settings.collection.timeout_seconds)
        semaphore = asyncio.Semaphore(self.settings.collection.max_concurrent_sources)
        client_options = {
            "timeout": timeout,
            "limits": limits,
            "follow_redirects": True,
            "headers": {"User-Agent": self.settings.collection.user_agent},
        }
        with Storage(self.settings.database_path) as storage:
            storage.begin_run(run_id, started)
            async with httpx.AsyncClient(**client_options) as client:

                async def _tracked(company: CompanyConfig):
                    async with source_client(company, client, **client_options) as own:
                        outcome = await self._collect_source(
                            company, own, storage, semaphore, refresh_details,
                            progress=progress, stop_event=stop_event,
                        )
                    if progress is not None and outcome[0] is not None:
                        progress("done", company.key, outcome[0])
                    return outcome

                tasks = [_tracked(company) for company in self.companies]
                results = [r for r in await asyncio.gather(*tasks) if r[0] is not None]
            health = [item[0] for item in results]
            jobs = [job for _, source_jobs in results for job in source_jobs]
            # Attach a prior LLM assessment when the job's content hasn't changed since
            # it was reviewed, so the skill can skip re-reviewing it (and spending
            # tokens on it again) without any extra round-trip — the candidate already
            # carries its own verdict. A changed content_hash means the posting was
            # edited since that review, so it's treated as unassessed again.
            assessments = storage.all_assessments()
            for job in jobs:
                prior = assessments.get((job.source_key, job.job_id))
                if prior and prior.content_hash == job.content_hash:
                    job.prior_assessment = prior
            candidates = [
                job for job in jobs if passes_prefilter(job, self.profile, keywords=keywords)
            ]
            max_age_days = self.settings.search.max_posting_age_days
            stale_excluded = sum(not passes_recency(job, max_age_days) for job in candidates)
            candidates = [job for job in candidates if passes_recency(job, max_age_days)]
            if new_only:
                candidates = [job for job in candidates if job.is_new]
            elif not include_seen:
                candidates = [job for job in candidates if job.is_new or job.is_changed]
            # No cap by default: every candidate that clears passes_prefilter/passes_recency
            # is passed on for LLM assessment, ranked newest-first (so an interrupted
            # local-LLM review has already covered the freshest postings). There used to be
            # a default recommendation.max_results*3 cap here, back when passes_prefilter's
            # loose description-wide matching routinely passed 70%+ of all U.S.-eligible
            # jobs — that cap silently discarded most of what it admitted, using a coarse
            # keyword-count heuristic (relevance_score) as the tiebreaker for what survived.
            # Now that the gate itself is precise (see passes_prefilter's docstring),
            # capping is opt-in only, via --max-candidates.
            candidates.sort(
                key=lambda job: (
                    not (job.is_new or job.is_changed),
                    -(job.posted_at.timestamp() if job.posted_at else 0),
                    job.title,
                )
            )
            if max_candidates is not None:
                candidates = candidates[:max_candidates]
            succeeded = sum(
                item.status in {HealthStatus.OK, HealthStatus.WARNING} for item in health
            )
            summary = SearchSummary(
                sources_attempted=len(health),
                sources_succeeded=succeeded,
                sources_failed=len(health) - succeeded,
                jobs_observed=len(jobs),
                us_eligible=sum(job.us_eligible for job in jobs),
                prefilter_candidates=len(candidates),
                stale_excluded=stale_excluded,
                partial_failure=0 < succeeded < len(health),
            )
            completed = datetime.now(UTC)
            status = (
                "success"
                if succeeded == len(health)
                else "partial_failure"
                if succeeded
                else "failed"
            )
            storage.finish_run(
                run_id,
                status=status,
                attempted=len(health),
                succeeded=succeeded,
                observed=len(jobs),
                candidates=len(candidates),
            )
            return SearchResult(
                run=RunInfo(run_id=run_id, started_at=started, completed_at=completed),
                summary=summary,
                source_health=health,
                candidates=candidates,
            )

    async def _fetch_listing(self, adapter) -> list[JobSummary]:
        limit = self.settings.collection.source_timeout_seconds
        if limit is None:
            return await adapter.fetch_summaries()
        timer = asyncio.timeout(limit)
        try:
            async with timer:
                return await adapter.fetch_summaries()
        except TimeoutError as exc:
            if not timer.expired():
                raise  # a socket-level TimeoutError, not our bound
            raise ListingTimeout(f"listing timed out after {limit:g}s") from exc

    async def _collect_source(
        self,
        company: CompanyConfig,
        client: httpx.AsyncClient,
        storage: Storage,
        semaphore: asyncio.Semaphore,
        refresh_details: bool,
        progress: ProgressCallback | None = None,
        stop_event: asyncio.Event | None = None,
    ) -> tuple[SourceHealth | None, list[Job]]:
        async with semaphore:
            if stop_event is not None and stop_event.is_set():
                if progress is not None:
                    progress("skipped", company.key, None)
                return None, []
            if self.source_delay_seconds and self._sources_started:
                await asyncio.sleep(self.source_delay_seconds)
                if stop_event is not None and stop_event.is_set():
                    if progress is not None:
                        progress("skipped", company.key, None)
                    return None, []
            self._sources_started += 1
            if progress is not None:
                progress("start", company.key, None)
            adapter = adapter_class(company.adapter)(
                company,
                client,
                self.settings.collection,
                self.settings.search.max_posting_age_days,
            )
            previous_count = storage.previous_job_count(company.key)
            try:
                listing_error: Exception | None = None
                try:
                    summaries = await self._fetch_listing(adapter)
                except Exception as exc:
                    summaries = list(getattr(adapter, "kept", []))
                    if not summaries:
                        raise  # nothing to salvage: the normal FAILED path below
                    listing_error = exc
                    LOGGER.warning(
                        "Source %s stopped early; keeping %d job(s) fetched so far",
                        company.key, len(summaries), exc_info=True,
                    )
                if listing_error is None:
                    health = SourceHealth(
                        source_key=company.key,
                        company=company.company,
                        status=HealthStatus.OK,
                        job_count=len(summaries),
                    )
                    health = detect_count_anomaly(
                        health, previous_count,
                        int(company.config.get("anomaly_minimum_previous", 20)),
                    )
                    # A field the listing pass itself should fill (e.g. Workday's job-family facet
                    # mapped to department); a facet that silently stopped working shows up here.
                    health = detect_field_coverage(
                        health, summaries, company.config.get("expect_listing_fields"),
                        int(company.config.get("expect_detail_min_sample", 10)), what="listing items",
                    )
                else:
                    health = SourceHealth(
                        source_key=company.key,
                        company=company.company,
                        status=HealthStatus.WARNING,
                        job_count=len(summaries),
                        message=_partial_message(listing_error, len(summaries)),
                        error_type=type(listing_error).__name__,
                        **_failure_fields(listing_error),
                    )
                # storage.get_job is a synchronous, in-process sqlite read with no
                # awaits of its own — safe to call up front for every summary before
                # any concurrent detail-fetching starts, since nothing here writes yet.
                priors = [storage.get_job(s.source_key, s.job_id) for s in summaries]
                detail_semaphore = asyncio.Semaphore(self.settings.collection.max_concurrent_details)

                max_age_days = self.settings.search.max_posting_age_days

                async def _detail_for(summary, prior):
                    should_detail = refresh_details or prior is None or prior["description"] is None
                    if (
                        should_detail
                        and not refresh_details
                        and not is_recent(summary.posted_at, max_age_days)
                    ):
                        # A listing-level date already proves this job is stale; it will
                        # be excluded by passes_recency regardless of its description, so
                        # skip the wasted detail fetch (this is what actually made large
                        # full-catalog sources like Apple/Ford/Stellantis slow — most of
                        # their total job count is older than the recency cutoff).
                        should_detail = False
                    if not should_detail:
                        return None
                    # Ambiguous remote/detail location must also be inspected before exclusion.
                    async with detail_semaphore:
                        try:
                            return await adapter.fetch_detail(summary)
                        except Exception:
                            # A single job's detail fetch failing (a transient rate limit,
                            # a one-off timeout) must never cost the whole source its run —
                            # every other summary already fetched successfully would
                            # otherwise be silently discarded too, since this used to
                            # propagate out of asyncio.gather() and abort collection
                            # entirely (confirmed: one 429 during Caterpillar's first-ever
                            # full collection dropped all 982 already-fetched summaries).
                            # Falls back to this summary's existing stored description (if
                            # any) or no description this run — exactly like should_detail
                            # being False — and retries automatically next run, since a
                            # still-missing description keeps should_detail True above.
                            LOGGER.warning(
                                "Detail fetch failed for %s/%s — keeping summary-level data, will retry next run",
                                company.key,
                                summary.job_id,
                                exc_info=True,
                            )
                            return None

                details = await asyncio.gather(
                    *(_detail_for(summary, prior) for summary, prior in zip(summaries, priors, strict=True))
                )
                health = detect_field_coverage(
                    health, [d for d in details if d is not None],
                    company.config.get("expect_detail_fields"),
                    int(company.config.get("expect_detail_min_sample", 10)),
                )
                jobs: list[Job] = []
                for summary, prior, detail in zip(summaries, priors, details, strict=True):
                    # A structured country/state a previous run's detail fetch already
                    # resolved (e.g. Workday's per-job "India") is only ever available from
                    # a detail fetch — the listing endpoint has no per-item country. When
                    # this run skips the detail fetch (already-cached description), reuse
                    # that prior resolution instead of silently discarding it and falling
                    # back to summary-only text matching, which is ambiguous for codes like
                    # "IN" (Indiana vs. India) with nothing else to disambiguate it. Same
                    # reuse-what-a-prior-detail-fetch-already-resolved pattern as
                    # `description` below.
                    record = _from_detail(summary, detail, prior)

                    # A listing location that changed since the detail was read makes the
                    # stored country/state stale.
                    seen = record.get("location_raw")
                    moved = detail is None and seen and seen[0] != _plain(summary.location_raw)
                    # With a record, the detail's own country/state are remembered in it; the
                    # stored columns are only a fallback for rows saved before records existed.
                    stored = prior if prior and not seen else None
                    prior_country = stored["country"] if stored else None
                    prior_state = stored["state"] if stored else None
                    arrangement = _resolved("work_arrangement", summary, detail, record)
                    if _plain(arrangement) is None and prior and not moved:
                        arrangement = WorkArrangement(prior["work_arrangement"] or "unknown")
                    description = detail.description if detail else (prior["description"] if prior else None)
                    sponsorship = evaluate_sponsorship(description)
                    job_extras = _job_extras(summary, detail, prior, company.config)
                    salary = evaluate_salary(salary_source_text(description, job_extras))
                    decision = evaluate_location(
                        _resolved("location_raw", summary, detail, record),
                        country=_resolved("country", summary, detail, record) or prior_country,
                        state=_resolved("state", summary, detail, record) or prior_state,
                        description=description,
                        arrangement=arrangement,
                    )
                    values = summary.model_dump(exclude={"raw"})
                    values.update(
                        # A detail-only department (Ford's Category) is never on the listing, so
                        # without the prior fallback a run that skips the detail fetch would blank it.
                        department=(
                            detail.department if detail and detail.department
                            else (summary.department or (prior["department"] if prior else None))
                        ),
                        city=_resolved("city", summary, detail, record) or (prior["city"] if prior and not moved else None),
                        employment_type=(
                            (detail.employment_type if detail else None)
                            or summary.employment_type
                            or (prior["employment_type"] if prior else None)
                        ),
                        state=decision.state or summary.state,
                        country=decision.country or summary.country,
                        work_arrangement=decision.arrangement,
                        posted_at=_resolved("posted_at", summary, detail, record) or (prior["posted_at"] if prior else None),
                    )
                    job = Job(
                        **values,
                        us_eligible=decision.us_eligible,
                        location_confidence=decision.confidence,
                        location_evidence=decision.evidence,
                        visa_sponsorship=sponsorship.status,
                        sponsorship_evidence=sponsorship.evidence,
                        description=description,
                        # No adapter currently supplies a structured salary field, but
                        # detail wins if one ever does — evaluate_salary's text-mined
                        # figure is only a fallback, same precedence as location.py's
                        # structured-country-first rule. salary_evidence always comes
                        # from the text mine since no adapter has an equivalent field.
                        salary_min=(detail.salary_min if detail and detail.salary_min else salary.min_value),
                        salary_max=(detail.salary_max if detail and detail.salary_max else salary.max_value),
                        salary_currency=(
                            detail.salary_currency
                            if detail and detail.salary_currency
                            else ("USD" if salary.evidence else None)
                        ),
                        salary_evidence=salary.evidence,
                        salary_tiers=[t.as_dict() for t in salary.tiers] or None,
                        # Only a fresh detail fetch can state a deadline; otherwise keep what is
                        # already stored rather than blanking it on a no-detail run.
                        application_deadline=(
                            detail.application_deadline
                            if detail
                            else (prior["application_deadline"] if prior else None)
                        ),
                        extras=job_extras,
                        content_hash=description_hash(description),
                        last_seen_at=datetime.now(UTC),
                    )
                    jobs.append(storage.upsert_job(job))
                if health.status == HealthStatus.OK:
                    stale_before = datetime.now(UTC) - timedelta(days=max_age_days)
                    storage.mark_missing(
                        company.key, [job.job_id for job in jobs], stale_before=stale_before
                    )
                storage.update_health(health)
                return health, jobs
            except Exception as exc:
                LOGGER.exception("Source %s failed", company.key)
                health = SourceHealth(
                    source_key=company.key,
                    company=company.company,
                    status=HealthStatus.UNSUPPORTED
                    if company.adapter == "unsupported"
                    else HealthStatus.FAILED,
                    error_type=type(exc).__name__,
                    message=str(exc),
                    **_failure_fields(exc),
                )
                storage.update_health(health)
                return health, []
            finally:
                await adapter.aclose()


def select_companies(companies: list[CompanyConfig], csv: str | None) -> list[CompanyConfig]:
    enabled = [company for company in companies if company.enabled]
    if not csv:
        return enabled
    requested = {key.strip().lower() for key in csv.split(",") if key.strip()}
    by_key = {company.key.lower(): company for company in companies}
    unknown = requested - by_key.keys()
    if unknown:
        raise ValueError(f"Unknown companies: {', '.join(sorted(unknown))}")
    return [by_key[key] for key in requested]
