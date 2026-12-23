import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from job_hunter.adapters.base import RateLimitError
from job_hunter.collector import Collector
from job_hunter.config import CandidateProfile, CollectionConfig, CompanyConfig, Settings
from job_hunter.models import Assessment, JobDetail, JobSummary, WorkArrangement
from job_hunter.normalizer import description_hash
from job_hunter.storage import Storage


class _FakeAdapter:
    detail_calls: list[str] = []

    def __init__(self, company, client, collection, max_posting_age_days=None):
        self.company = company
        self.max_posting_age_days = max_posting_age_days

    async def fetch_summaries(self) -> list[JobSummary]:
        # Anchored to the real clock, not a hardcoded date: the collector's own recency
        # check (is_recent) always compares against datetime.now(UTC), so a fixed fake
        # "now" here silently drifts stale as real time passes it — confirmed as a real
        # regression once "fresh-1" (originally 5 days old relative to a hardcoded
        # 2026-08-29) aged past the 30-day cutoff for real.
        now = datetime.now(UTC)
        return [
            JobSummary(
                source_key="fake",
                source_platform="fake",
                company="Acme",
                job_id="stale-1",
                title="Old Role",
                url="https://example.com/stale-1",
                country="US",
                posted_at=now - timedelta(days=45),
            ),
            JobSummary(
                source_key="fake",
                source_platform="fake",
                company="Acme",
                job_id="fresh-1",
                title="New Role",
                url="https://example.com/fresh-1",
                country="US",
                posted_at=now - timedelta(days=5),
            ),
        ]

    async def fetch_detail(self, summary: JobSummary) -> JobDetail:
        _FakeAdapter.detail_calls.append(summary.job_id)
        return JobDetail(description=f"Description for {summary.job_id}")

    async def healthcheck(self):
        raise NotImplementedError

    async def aclose(self) -> None:
        pass


@pytest.mark.asyncio
async def test_stale_summary_skips_detail_fetch(tmp_path):
    """A job whose listing-level posted_at already proves it's older than the recency
    cutoff should never trigger a detail fetch — it will be excluded by passes_recency
    regardless of its description, so fetching one is pure waste."""
    _FakeAdapter.detail_calls = []
    settings = Settings(database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig())
    company = CompanyConfig(key="fake", company="Acme", adapter="fake", config={})
    profile = CandidateProfile()

    with patch("job_hunter.collector.adapter_class", return_value=_FakeAdapter):
        result = await Collector(settings, [company], profile).search(include_seen=True)

    assert _FakeAdapter.detail_calls == ["fresh-1"]
    jobs_by_id = {job.job_id: job for job in result.candidates}
    assert "stale-1" not in jobs_by_id


def _seed_assessment(db_path, content_hash: str) -> None:
    with Storage(db_path) as storage:
        storage.upsert_assessment(
            Assessment(
                source_key="fake",
                job_id="fresh-1",
                company="Acme",
                title="New Role",
                url="https://example.com/fresh-1",
                content_hash=content_hash,
                score=88,
                recommended=True,
                matches=["a"],
                gaps=["b"],
            )
        )


@pytest.mark.asyncio
async def test_prior_assessment_attached_when_content_hash_matches(tmp_path):
    """A candidate whose stored assessment was made against its exact current
    description should carry that verdict forward, so the skill can skip re-reviewing
    (and spending tokens on) a job it already assessed."""
    db_path = tmp_path / "jobs.sqlite3"
    _seed_assessment(db_path, description_hash("Description for fresh-1"))
    settings = Settings(database_path=db_path, collection=CollectionConfig())
    company = CompanyConfig(key="fake", company="Acme", adapter="fake", config={})

    with patch("job_hunter.collector.adapter_class", return_value=_FakeAdapter):
        result = await Collector(settings, [company], CandidateProfile()).search(include_seen=True)

    jobs_by_id = {job.job_id: job for job in result.candidates}
    assert jobs_by_id["fresh-1"].prior_assessment is not None
    assert jobs_by_id["fresh-1"].prior_assessment.score == 88


@pytest.mark.asyncio
async def test_prior_assessment_not_attached_when_content_hash_stale(tmp_path):
    """An assessment recorded against different content (the posting changed since it
    was reviewed) must not be silently reused — the job is treated as unassessed."""
    db_path = tmp_path / "jobs.sqlite3"
    _seed_assessment(db_path, "a-completely-different-hash")
    settings = Settings(database_path=db_path, collection=CollectionConfig())
    company = CompanyConfig(key="fake", company="Acme", adapter="fake", config={})

    with patch("job_hunter.collector.adapter_class", return_value=_FakeAdapter):
        result = await Collector(settings, [company], CandidateProfile()).search(include_seen=True)

    jobs_by_id = {job.job_id: job for job in result.candidates}
    assert jobs_by_id["fresh-1"].prior_assessment is None


class _ManyJobsAdapter:
    def __init__(self, company, client, collection, max_posting_age_days=None):
        pass

    async def fetch_summaries(self) -> list[JobSummary]:
        # Relative to the real clock: passes_recency compares against today, so a fixed date
        # here silently ages out of max_posting_age_days and drops all but the newest job.
        now = datetime.now(UTC)
        # All titled to pass a "systems" prefilter; posted_at descends so job-0 is newest.
        return [
            JobSummary(
                source_key="fake",
                source_platform="fake",
                company="Acme",
                job_id=f"job-{i}",
                title=f"Systems Engineer {i}",
                url=f"https://example.com/{i}",
                country="US",
                posted_at=now - timedelta(days=i),
            )
            for i in range(5)
        ]

    async def fetch_detail(self, summary: JobSummary) -> JobDetail:
        return JobDetail(description="")

    async def healthcheck(self):
        raise NotImplementedError

    async def aclose(self) -> None:
        pass


@pytest.mark.asyncio
async def test_no_default_cap_without_keywords(tmp_path):
    """The profile-driven, keyword-less path no longer caps candidates at all — that cap
    only made sense when passes_prefilter's loose, description-wide matching passed the
    large majority of jobs; now that the gate itself is precise (title + department
    only), every match should reach assessment, newest first."""
    settings = Settings(database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig())
    company = CompanyConfig(key="fake", company="Acme", adapter="fake", config={})
    profile = CandidateProfile(target_domains=["systems"])

    with patch("job_hunter.collector.adapter_class", return_value=_ManyJobsAdapter):
        result = await Collector(settings, [company], profile).search(include_seen=True)

    assert [job.job_id for job in result.candidates] == [
        "job-0",
        "job-1",
        "job-2",
        "job-3",
        "job-4",
    ]


@pytest.mark.asyncio
async def test_max_candidates_still_caps_explicitly(tmp_path):
    """An explicit --max-candidates remains available as an opt-in cap even though there
    is no longer an automatic default one."""
    settings = Settings(database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig())
    company = CompanyConfig(key="fake", company="Acme", adapter="fake", config={})
    profile = CandidateProfile(target_domains=["systems"])

    with patch("job_hunter.collector.adapter_class", return_value=_ManyJobsAdapter):
        result = await Collector(settings, [company], profile).search(
            include_seen=True, max_candidates=2
        )

    assert [job.job_id for job in result.candidates] == ["job-0", "job-1"]


@pytest.mark.asyncio
async def test_keyword_search_overrides_profile_terms(tmp_path):
    """A keyword search replaces (not requires) the profile's own target terms — every
    job matching the keyword should reach the candidate list even if none of them match
    the configured profile at all."""
    settings = Settings(database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig())
    company = CompanyConfig(key="fake", company="Acme", adapter="fake", config={})
    profile = CandidateProfile(target_domains=["totally-unrelated-term"])

    with patch("job_hunter.collector.adapter_class", return_value=_ManyJobsAdapter):
        result = await Collector(settings, [company], profile).search(
            include_seen=True, keywords=["systems"]
        )

    assert [job.job_id for job in result.candidates] == [
        "job-0",
        "job-1",
        "job-2",
        "job-3",
        "job-4",
    ]


def _partial_summary(job_id: str) -> JobSummary:
    return JobSummary(
        source_key="fake", source_platform="fake", company="Acme", job_id=job_id,
        title="New Role", url=f"https://example.com/{job_id}", country="US",
        posted_at=datetime.now(UTC) - timedelta(days=5),
    )


class _PartialAdapter:
    """Registers one job, then fails the way a rate-limited paginating adapter does."""

    error: Exception = RateLimitError(
        "rate limited (HTTP 429) after 1 attempts: https://x",
        http_status=429, url="https://x", retry_after_seconds=90.0,
    )
    register = True

    def __init__(self, company, client, collection, max_posting_age_days=None):
        self.company = company
        self.kept: list[JobSummary] = []

    async def fetch_summaries(self) -> list[JobSummary]:
        if type(self).register:
            self.kept = [_partial_summary("p1")]
        raise type(self).error

    async def fetch_detail(self, summary: JobSummary) -> JobDetail:
        return JobDetail(description=f"Description for {summary.job_id}")

    async def aclose(self) -> None:
        pass


class _NoKeptAdapter:
    """Like the older fakes/third-party adapters: no `kept` attribute at all."""

    def __init__(self, company, client, collection, max_posting_age_days=None):
        self.company = company

    async def fetch_summaries(self) -> list[JobSummary]:
        raise RuntimeError("boom")

    async def aclose(self) -> None:
        pass


def _fake_company() -> CompanyConfig:
    return CompanyConfig(key="fake", company="Acme", adapter="fake", config={})


async def _search(tmp_path, adapter_cls, **collection):
    settings = Settings(
        database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig(**collection)
    )
    with patch("job_hunter.collector.adapter_class", return_value=adapter_cls):
        return await Collector(settings, [_fake_company()], CandidateProfile()).search(
            include_seen=True
        )


@pytest.mark.asyncio
async def test_rate_limited_listing_keeps_partial_jobs_as_a_warning(tmp_path):
    _PartialAdapter.register = True
    _PartialAdapter.error = RateLimitError(
        "rate limited (HTTP 429) after 1 attempts: https://x",
        http_status=429, url="https://x", retry_after_seconds=90.0,
    )
    result = await _search(tmp_path, _PartialAdapter)
    health = result.source_health[0]
    assert health.status.value == "warning"
    assert health.failure_kind == "rate_limited"
    assert health.http_status == 429
    assert health.retry_after_seconds == 90.0
    assert health.job_count == 1
    assert "rate limited (HTTP 429), Retry-After 90s" in health.message
    assert "kept 1 job(s)" in health.message
    assert result.summary.sources_succeeded == 1
    with Storage(tmp_path / "jobs.sqlite3") as storage:
        assert storage.get_job("fake", "p1") is not None


@pytest.mark.asyncio
async def test_partial_listing_never_marks_unseen_jobs_missing(tmp_path):
    # A first, complete run stores stale-1 and fresh-1.
    with patch("job_hunter.collector.adapter_class", return_value=_FakeAdapter):
        settings = Settings(database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig())
        await Collector(settings, [_fake_company()], CandidateProfile()).search(include_seen=True)
    _PartialAdapter.register = True
    await _search(tmp_path, _PartialAdapter)  # partial run only saw p1
    with Storage(tmp_path / "jobs.sqlite3") as storage:
        row = storage.get_job("fake", "fresh-1")
        assert row["status"] == "active"
        assert row["missing_count"] == 0  # OK-only mark_missing never ran


@pytest.mark.asyncio
async def test_partial_run_does_not_replace_the_count_baseline(tmp_path):
    with patch("job_hunter.collector.adapter_class", return_value=_FakeAdapter):
        settings = Settings(database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig())
        await Collector(settings, [_fake_company()], CandidateProfile()).search(include_seen=True)
    _PartialAdapter.register = True
    await _search(tmp_path, _PartialAdapter)
    with Storage(tmp_path / "jobs.sqlite3") as storage:
        assert storage.previous_job_count("fake") == 2  # not the partial run's 1


@pytest.mark.asyncio
async def test_rate_limited_listing_with_nothing_kept_is_failed_with_failure_kind(tmp_path):
    _PartialAdapter.register = False
    result = await _search(tmp_path, _PartialAdapter)
    health = result.source_health[0]
    assert health.status.value == "failed"
    assert health.failure_kind == "rate_limited"
    assert health.http_status == 429
    assert health.job_count == 0


@pytest.mark.asyncio
async def test_other_exception_after_partial_pages_is_a_loud_warning(tmp_path):
    _PartialAdapter.register = True
    _PartialAdapter.error = ValueError("job card missing required link/title")
    try:
        result = await _search(tmp_path, _PartialAdapter)
    finally:
        _PartialAdapter.error = RateLimitError("x", http_status=429, url="u")
    health = result.source_health[0]
    assert health.status.value == "warning"
    assert health.failure_kind is None
    assert "ValueError: job card missing required link/title" in health.message
    assert health.error_type == "ValueError"


@pytest.mark.asyncio
async def test_adapter_without_kept_attribute_still_fails_cleanly(tmp_path):
    result = await _search(tmp_path, _NoKeptAdapter)
    health = result.source_health[0]
    assert health.status.value == "failed"
    assert health.message == "boom"


class _SlowAdapter(_PartialAdapter):
    async def fetch_summaries(self) -> list[JobSummary]:
        self.kept = [_partial_summary("slow-1")]
        await asyncio.sleep(10)
        return self.kept


@pytest.mark.asyncio
async def test_listing_timeout_keeps_partial_jobs_and_reports_timeout(tmp_path):
    result = await _search(tmp_path, _SlowAdapter, source_timeout_seconds=0.05)
    health = result.source_health[0]
    assert health.status.value == "warning"
    assert health.failure_kind == "timeout"
    assert health.job_count == 1
    assert "listing timed out" in health.message


def test_source_timeout_default_and_disable():
    assert CollectionConfig().source_timeout_seconds == 1200
    assert CollectionConfig(source_timeout_seconds=None).source_timeout_seconds is None


def _named_company(key: str) -> CompanyConfig:
    return CompanyConfig(key=key, company=key.title(), adapter="fake", config={})


class _OkAdapter:
    def __init__(self, company, client, collection, max_posting_age_days=None):
        self.company = company
        self.kept: list[JobSummary] = []

    async def fetch_summaries(self) -> list[JobSummary]:
        return [
            JobSummary(
                source_key=self.company.key, source_platform="fake", company=self.company.company,
                job_id="j1", title="Role", url=f"https://example.com/{self.company.key}",
                country="US", posted_at=datetime.now(UTC) - timedelta(days=1),
            )
        ]

    async def fetch_detail(self, summary: JobSummary) -> JobDetail:
        return JobDetail(description="d")

    async def aclose(self) -> None:
        pass


@pytest.mark.asyncio
async def test_progress_reports_start_and_done_per_source(tmp_path):
    events: list[tuple[str, str]] = []
    settings = Settings(
        database_path=tmp_path / "jobs.sqlite3",
        collection=CollectionConfig(max_concurrent_sources=1),
    )
    with patch("job_hunter.collector.adapter_class", return_value=_OkAdapter):
        await Collector(
            settings, [_named_company("a"), _named_company("b")], CandidateProfile()
        ).search(progress=lambda event, key, health: events.append((event, key)))
    assert events == [("start", "a"), ("done", "a"), ("start", "b"), ("done", "b")]


@pytest.mark.asyncio
async def test_stop_event_skips_sources_that_have_not_started(tmp_path):
    stop = asyncio.Event()
    events: list[tuple[str, str]] = []

    def _progress(event, key, health):
        events.append((event, key))
        if (event, key) == ("done", "a"):
            stop.set()

    settings = Settings(
        database_path=tmp_path / "jobs.sqlite3",
        collection=CollectionConfig(max_concurrent_sources=1),
    )
    companies = [_named_company(k) for k in ("a", "b", "c")]
    with patch("job_hunter.collector.adapter_class", return_value=_OkAdapter):
        result = await Collector(settings, companies, CandidateProfile()).search(
            progress=_progress, stop_event=stop
        )
    assert [h.source_key for h in result.source_health] == ["a"]
    assert ("skipped", "b") in events and ("skipped", "c") in events
    with Storage(tmp_path / "jobs.sqlite3") as storage:
        assert storage.get_job("b", "j1") is None


@pytest.mark.asyncio
async def test_source_delay_waits_between_sources_but_not_before_the_first(tmp_path, monkeypatch):
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def _record_sleep(seconds, *args, **kwargs):
        sleeps.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr("job_hunter.collector.asyncio.sleep", _record_sleep)
    settings = Settings(
        database_path=tmp_path / "jobs.sqlite3",
        collection=CollectionConfig(max_concurrent_sources=1),
    )
    companies = [_named_company(k) for k in ("a", "b", "c")]
    with patch("job_hunter.collector.adapter_class", return_value=_OkAdapter):
        await Collector(settings, companies, CandidateProfile(), source_delay_seconds=7).search()
    assert sleeps.count(7) == 2


@pytest.mark.asyncio
async def test_search_without_hooks_is_unchanged(tmp_path):
    settings = Settings(database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig())
    with patch("job_hunter.collector.adapter_class", return_value=_OkAdapter):
        result = await Collector(settings, [_named_company("a")], CandidateProfile()).search()
    assert [h.source_key for h in result.source_health] == ["a"]


class _ArrangementAdapter:
    """The listing carries a work arrangement (Lever's `workplaceType`); the detail record
    (built from the same listing payload) carries only a description."""

    def __init__(self, company, client, collection, max_posting_age_days=None):
        self.company = company
        self.kept: list[JobSummary] = []

    async def fetch_summaries(self) -> list[JobSummary]:
        return [
            JobSummary(
                source_key="fake", source_platform="fake", company="Acme", job_id="j1",
                title="Role", url="https://example.com/j1", country="US", city="Austin",
                state="TX", work_arrangement=WorkArrangement.HYBRID,
                posted_at=datetime.now(UTC) - timedelta(days=1),
            )
        ]

    async def fetch_detail(self, summary: JobSummary) -> JobDetail:
        return JobDetail(description="A description")  # no work_arrangement of its own

    async def aclose(self) -> None:
        pass


@pytest.mark.asyncio
async def test_listing_work_arrangement_survives_a_detail_record_that_has_none(tmp_path):
    """Regression (Zoox/Lever, 2026-10-02): the collector used `detail.work_arrangement` whenever
    a detail existed, so a detail built only from a description discarded the listing's
    `workplaceType` and every job was stored as `unknown`. City/state/country already fall back
    to the summary; the arrangement must too."""
    settings = Settings(database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig())
    with patch("job_hunter.collector.adapter_class", return_value=_ArrangementAdapter):
        await Collector(settings, [_fake_company()], CandidateProfile()).search(include_seen=True)
    with Storage(settings.database_path) as storage:
        assert storage.get_job("fake", "j1")["work_arrangement"] == "hybrid"


class _DeadlineAdapter(_ArrangementAdapter):
    deadline = datetime(2027, 1, 31, tzinfo=UTC)
    detail_calls = 0

    async def fetch_detail(self, summary: JobSummary) -> JobDetail:
        _DeadlineAdapter.detail_calls += 1
        return JobDetail(description="A description", application_deadline=_DeadlineAdapter.deadline)


@pytest.mark.asyncio
async def test_application_deadline_is_stored_and_kept_when_no_detail_is_refetched(tmp_path):
    """The deadline comes only from a detail fetch. A later run that skips the detail fetch (job
    already stored with a description) must keep the stored deadline, not blank it."""
    settings = Settings(database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig())
    _DeadlineAdapter.detail_calls = 0
    with patch("job_hunter.collector.adapter_class", return_value=_DeadlineAdapter):
        await Collector(settings, [_fake_company()], CandidateProfile()).search(include_seen=True)
        assert _DeadlineAdapter.detail_calls == 1
        await Collector(settings, [_fake_company()], CandidateProfile()).search(include_seen=True)
        assert _DeadlineAdapter.detail_calls == 1  # second run did not refetch the detail
    with Storage(settings.database_path) as storage:
        assert storage.get_job("fake", "j1")["application_deadline"] == _DeadlineAdapter.deadline.isoformat()


class _ExtrasAdapter(_ArrangementAdapter):
    detail_calls = 0

    async def fetch_summaries(self) -> list[JobSummary]:
        jobs = await super().fetch_summaries()
        jobs[0].raw = {"JobFamily": "Eng", "description": "listing text", "Nothing": None}
        return jobs

    async def fetch_detail(self, summary: JobSummary) -> JobDetail:
        _ExtrasAdapter.detail_calls += 1
        return JobDetail(description="A description", extras={"Category": "PD Operations and Quality"})


@pytest.mark.asyncio
async def test_extras_capture_listing_each_run_and_keep_the_stored_detail_part(tmp_path):
    settings = Settings(database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig())
    _ExtrasAdapter.detail_calls = 0
    expected = {"listing": {"JobFamily": "Eng"}, "detail": {"Category": "PD Operations and Quality"}}
    with patch("job_hunter.collector.adapter_class", return_value=_ExtrasAdapter):
        await Collector(settings, [_fake_company()], CandidateProfile()).search(include_seen=True)
        await Collector(settings, [_fake_company()], CandidateProfile()).search(include_seen=True)
    assert _ExtrasAdapter.detail_calls == 1  # second run skipped the detail fetch...
    with Storage(settings.database_path) as storage:
        assert json.loads(storage.get_job("fake", "j1")["extras"]) == expected  # ...and kept its extras


class _DepartmentAdapter(_ArrangementAdapter):
    """Detail-only department (Ford's Category): the listing carries none."""

    fill = True
    calls = 0

    async def fetch_summaries(self) -> list[JobSummary]:
        now = datetime.now(UTC)
        return [
            JobSummary(source_key="fake", source_platform="fake", company="Acme", job_id=f"j{i}",
                       title="Role", url=f"https://example.com/j{i}", country="US", posted_at=now)
            for i in range(12)
        ]

    async def fetch_detail(self, summary: JobSummary) -> JobDetail:
        _DepartmentAdapter.calls += 1
        return JobDetail(description="d", department="Manufacturing" if _DepartmentAdapter.fill else None)


def _dept_company():
    return CompanyConfig(
        key="fake", company="Acme", adapter="fake", config={"expect_detail_fields": {"department": 0.5}}
    )


@pytest.mark.asyncio
async def test_detail_department_is_stored_and_survives_a_run_that_skips_the_detail(tmp_path):
    settings = Settings(database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig())
    _DepartmentAdapter.fill = True
    with patch("job_hunter.collector.adapter_class", return_value=_DepartmentAdapter):
        await Collector(settings, [_dept_company()], CandidateProfile()).search(include_seen=True)
        await Collector(settings, [_dept_company()], CandidateProfile()).search(include_seen=True)  # no detail
        with Storage(settings.database_path) as storage:
            assert storage.get_job("fake", "j0")["department"] == "Manufacturing"
            [row] = storage.health_rows()
            assert row["last_status"] == "ok"


@pytest.mark.asyncio
async def test_missing_expected_detail_field_raises_a_warning_not_a_failure(tmp_path):
    settings = Settings(database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig())
    _DepartmentAdapter.fill = False  # e.g. the source renamed the field
    with patch("job_hunter.collector.adapter_class", return_value=_DepartmentAdapter):
        result = await Collector(settings, [_dept_company()], CandidateProfile()).search(include_seen=True)
    [health] = result.source_health
    assert health.status.value == "warning" and "department filled for 0/12" in health.message
    with Storage(settings.database_path) as storage:
        assert storage.get_job("fake", "j0") is not None  # jobs are kept


class _ListingDeptAdapter(_DepartmentAdapter):
    fill = False

    async def fetch_detail(self, summary: JobSummary) -> JobDetail:
        return JobDetail(description="d")


@pytest.mark.asyncio
async def test_missing_expected_listing_field_raises_a_warning(tmp_path):
    settings = Settings(database_path=tmp_path / "jobs.sqlite3", collection=CollectionConfig())
    company = CompanyConfig(key="fake", company="Acme", adapter="fake", config={"expect_listing_fields": {"department": 0.7}})
    with patch("job_hunter.collector.adapter_class", return_value=_ListingDeptAdapter):
        result = await Collector(settings, [company], CandidateProfile()).search(include_seen=True)
    [health] = result.source_health
    assert health.status.value == "warning" and "department filled for 0/12 listing items" in health.message


class _DetailDateAdapter(_ArrangementAdapter):
    """Detail-only posting date (schema.org `datePosted`, e.g. Nikon SLM): the listing has none."""

    async def fetch_summaries(self):
        return [s.model_copy(update={"posted_at": None}) for s in await super().fetch_summaries()]

    async def fetch_detail(self, summary):
        return JobDetail(description="d", posted_at=datetime.now(UTC).replace(microsecond=0))


async def test_detail_posted_date_survives_a_run_that_skips_the_detail(tmp_path):
    database = tmp_path / "jobs.sqlite3"
    await _search(tmp_path, _DetailDateAdapter)
    with Storage(database) as storage:
        first = storage.get_job("fake", "j1")["posted_at"]
    assert first
    await _search(tmp_path, _DetailDateAdapter)
    with Storage(database) as storage:
        assert storage.get_job("fake", "j1")["posted_at"] == first


class _DetailOnlyFieldsAdapter(_ArrangementAdapter):
    """Listing says "2 Locations"; only the detail page names the place, type and arrangement."""

    listing_location = "2 Locations"
    listing_date = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)

    async def fetch_summaries(self):
        return [
            s.model_copy(update={
                "location_raw": _DetailOnlyFieldsAdapter.listing_location,
                "work_arrangement": WorkArrangement.UNKNOWN,
                "posted_at": _DetailOnlyFieldsAdapter.listing_date,
                "city": None,
                "state": None,
                "country": None,
            })
            for s in await super().fetch_summaries()
        ]

    async def fetch_detail(self, summary):
        return JobDetail(
            description="d",
            location_raw="Austin, TX, United States",
            city="Austin",
            work_arrangement=WorkArrangement.HYBRID,
            employment_type="Full time",
            posted_at=datetime.now(UTC).replace(microsecond=0),
        )


_KEPT = ("us_eligible", "state", "city", "work_arrangement", "employment_type", "posted_at", "location_evidence")


async def _stored_row(tmp_path):
    await _search(tmp_path, _DetailOnlyFieldsAdapter)
    with Storage(tmp_path / "jobs.sqlite3") as storage:
        row = storage.get_job("fake", "j1")
        return {key: row[key] for key in _KEPT}


async def test_detail_only_fields_survive_a_run_that_skips_the_detail(tmp_path):
    _DetailOnlyFieldsAdapter.listing_location = "2 Locations"
    first = await _stored_row(tmp_path)
    assert first["us_eligible"] and first["employment_type"] == "Full time"
    assert first["work_arrangement"] == "hybrid" and first["city"] == "Austin"
    assert await _stored_row(tmp_path) == first
    assert await _stored_row(tmp_path) == first


async def test_a_changed_listing_value_wins_over_the_remembered_detail_value(tmp_path):
    _DetailOnlyFieldsAdapter.listing_location = "2 Locations"
    assert (await _stored_row(tmp_path))["us_eligible"]
    _DetailOnlyFieldsAdapter.listing_location = "Pune, India"
    assert not (await _stored_row(tmp_path))["us_eligible"]
