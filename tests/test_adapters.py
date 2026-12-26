import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx

import job_hunter.adapters as adapters_pkg
from job_hunter.adapters.adp_recruiting import AdpRecruitingAdapter
from job_hunter.adapters.apple import AppleAdapter
from job_hunter.adapters.ashby import AshbyAdapter
from job_hunter.adapters.base import RateLimitError, SchemaError, nested
from job_hunter.adapters.bosch import BoschAdapter
from job_hunter.adapters.brose import BroseAdapter
from job_hunter.adapters.eightfold import EightfoldAdapter
from job_hunter.adapters.greenhouse import GreenhouseAdapter
from job_hunter.adapters.html_multi_index import HtmlMultiIndexAdapter
from job_hunter.adapters.html_paginated import HtmlPaginatedAdapter
from job_hunter.adapters.lever import LeverAdapter
from job_hunter.adapters.oracle_hcm import OracleHcmAdapter
from job_hunter.adapters.paycom import PaycomAdapter
from job_hunter.adapters.paylocity import PaylocityAdapter
from job_hunter.adapters.phenom import PhenomAdapter
from job_hunter.adapters.rippling import RipplingAdapter, pay_text_from_pay_ranges
from job_hunter.adapters.smartrecruiters import SmartRecruitersAdapter
from job_hunter.adapters.successfactors_rmk_v2 import SuccessFactorsRmkV2Adapter
from job_hunter.adapters.ultipro import UltiProAdapter
from job_hunter.adapters.workday import WorkdayAdapter
from job_hunter.adapters.ycombinator import YCombinatorAdapter
from job_hunter.config import CollectionConfig, CompanyConfig
from job_hunter.location import evaluate_location
from job_hunter.models import JobSummary, WorkArrangement
from job_hunter.normalizer import parse_flexible_date
from job_hunter.salary import evaluate_salary

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.asyncio
@respx.mock
async def test_lever_fixture():
    url = "https://api.example/jobs"
    payload = json.loads((FIXTURES / "lever/jobs.json").read_text())
    respx.get(url).mock(return_value=httpx.Response(200, json=payload))
    company = CompanyConfig(
        key="tri",
        company="TRI",
        adapter="lever",
        config={
            "list_url": url,
            "items_path": "",
            "detail_base_url": "https://jobs.example",
            "fields": {
                "id": "id",
                "title": "text",
                "url": "hostedUrl",
                "location": "categories.location",
                "department": "categories.team",
                "employment_type": "categories.commitment",
                "posted_at": "createdAt",
            },
            "listing_description_path": "descriptionPlain",
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = LeverAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert jobs[0].job_id == "tri-1"
    assert jobs[0].location_raw == "Los Altos, CA"
    assert "autonomous" in detail.description


@pytest.mark.asyncio
@respx.mock
async def test_lever_listing_description_path_concatenates_lists_and_additional():
    """Regression for a real bug: Lever's listing payload splits a posting across three
    fields — 'description' (opening paragraph only), 'lists' (Responsibilities/
    Qualifications), and 'additional' (salary range plus legal/benefits boilerplate). A
    single-path listing_description_path of just 'description' silently dropped the other
    two for every job — confirmed live on MBRDNA, where 'additional' is where the ITAR/EAR
    export-control clause (the only signal that a role is sponsorship-restricted) actually
    lives, so sponsorship.py's detection never fired despite the clause being present on
    the real posting."""
    url = "https://api.example/jobs"
    payload = [
        {
            "id": "mbrdna-1",
            "text": "Development Engineer",
            "hostedUrl": "https://jobs.lever.co/MBRDNA/mbrdna-1",
            "categories": {"location": "San Jose, CA"},
            "description": "Build ADAS features.",
            "lists": [{"text": "Minimum Qualifications:", "content": "<li>3+ years experience</li>"}],
            "additional": "This position may involve access to export-controlled technology "
            "under the International Traffic in Arms Regulations (ITAR). As such, the "
            "Company may be required to obtain an export license or authorization in "
            "accordance with United States law.",
        }
    ]
    respx.get(url).mock(return_value=httpx.Response(200, json=payload))
    company = CompanyConfig(
        key="mbrdna",
        company="MBRDNA",
        adapter="lever",
        config={
            "list_url": url,
            "items_path": "",
            "fields": {"id": "id", "title": "text", "url": "hostedUrl", "location": "categories.location"},
            "listing_description_path": ["description", "lists", "additional"],
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = LeverAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert "Build ADAS features." in detail.description
    assert "Minimum Qualifications" in detail.description
    assert "International Traffic in Arms Regulations" in detail.description


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("salary_range", "expected"),
    [
        ({"min": 146000, "max": 199000, "currency": "USD", "interval": "per-year-salary"}, True),
        # Never guess: hourly, non-USD, inverted or absent ranges add nothing.
        ({"min": 50, "max": 70, "currency": "USD", "interval": "per-hour-wage"}, False),
        ({"min": 90000, "max": 120000, "currency": "EUR", "interval": "per-year-salary"}, False),
        ({"min": 199000, "max": 146000, "currency": "USD", "interval": "per-year-salary"}, False),
        (None, False),
    ],
)
async def test_lever_structured_salary_range_is_added_to_description(salary_range, expected):
    """Lever postings carry pay as a structured `salaryRange` object that is not part of
    description/lists/additional (confirmed live on Zoox), so the text mine found nothing."""
    url = "https://api.example/jobs"
    job = {
        "id": "zoox-1",
        "text": "Sensor Engineer",
        "hostedUrl": "https://jobs.lever.co/zoox/zoox-1",
        "categories": {"location": "Foster City, CA"},
        "description": "Build sensors.",
        "lists": [],
        "additional": "Zoox also offers a comprehensive package of benefits.",
    }
    if salary_range:
        job["salaryRange"] = salary_range
    respx.get(url).mock(return_value=httpx.Response(200, json=[job]))
    company = CompanyConfig(
        key="zoox",
        company="Zoox",
        adapter="lever",
        config={
            "list_url": url,
            "items_path": "",
            "fields": {"id": "id", "title": "text", "url": "hostedUrl", "location": "categories.location"},
            "listing_description_path": ["description", "lists", "additional"],
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = LeverAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert "Build sensors." in detail.description
    result = evaluate_salary(detail.description)
    if expected:
        assert "$146,000 - $199,000" in detail.description
        assert (result.min_value, result.max_value) == (146000.0, 199000.0)
    else:
        assert "Pay range" not in detail.description
        assert result.min_value is None


@pytest.mark.asyncio
@respx.mock
async def test_ashby_reads_structured_location_and_work_arrangement():
    """Confirmed live against api.ashbyhq.com/posting-api/job-board/openai: a single
    zero-auth request returns every job with clean (non-double-encoded) descriptionHtml
    inline and a structured address.postalAddress — no per-job detail fetch needed."""
    url = "https://api.ashbyhq.com/posting-api/job-board/example"
    payload = {
        "jobs": [
            {
                "id": "abc-123",
                "title": "Software Engineer",
                "jobUrl": "https://jobs.ashbyhq.com/example/abc-123",
                "location": "San Francisco",
                "department": "Engineering",
                "employmentType": "FullTime",
                "publishedAt": "2026-03-12T16:38:15.322+00:00",
                "workplaceType": "Hybrid",
                "descriptionHtml": "<p>Build things.</p>",
                "address": {
                    "postalAddress": {
                        "addressCountry": "United States",
                        "addressRegion": "California",
                        "addressLocality": "San Francisco",
                    }
                },
            }
        ]
    }
    respx.get(url).mock(return_value=httpx.Response(200, json=payload))
    company = CompanyConfig(
        key="example",
        company="Example",
        adapter="ashby",
        config={
            "list_url": url,
            "items_path": "jobs",
            "listing_description_path": "descriptionHtml",
            "fields": {
                "id": "id",
                "title": "title",
                "url": "jobUrl",
                "location": "location",
                "department": "department",
                "employment_type": "employmentType",
                "posted_at": "publishedAt",
                "work_arrangement": "workplaceType",
                "country": "address.postalAddress.addressCountry",
                "state": "address.postalAddress.addressRegion",
                "city": "address.postalAddress.addressLocality",
            },
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = AshbyAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert jobs[0].job_id == "abc-123"
    assert jobs[0].url == "https://jobs.ashbyhq.com/example/abc-123"
    assert jobs[0].country == "United States"
    assert jobs[0].state == "California"
    assert jobs[0].city == "San Francisco"
    assert jobs[0].work_arrangement == WorkArrangement.HYBRID
    assert detail.description == "<p>Build things.</p>"


@pytest.mark.asyncio
@respx.mock
async def test_json_api_posts_configured_headers_and_payload():
    """Vector's page calls an Azure Search index (POST .../search) whose static public key and
    customerid ride in request headers; the kernel's opt-in `headers` config must send them."""
    url = "https://api.example/search"
    route = respx.post(url).mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {
                        "jobId": "632-en_GB",
                        "title": "Project Engineer",
                        "link": "https://example.com/invite/632",
                        "datePosted": "2026-09-17T16:05:15Z",
                        "country": "United States",
                        "addresses": [{"city": "Detroit"}],
                        "description": "<p>Do things.</p>",
                    }
                ]
            },
        )
    )
    company = CompanyConfig(
        key="example",
        company="Example",
        adapter="discovered_api",
        config={
            "list_url": url,
            "method": "POST",
            "headers": {"x-api-key": "pk_test", "customerid": "example-prod"},
            "payload": {"search": "*", "skip": 0},
            "items_path": "value",
            "public_url_template": "https://example.com/job/{id}",
            "fields": {
                "id": "jobId",
                "title": "title",
                "url": "link",
                "location": "addresses.0.city",
                "country": "country",
                "posted_at": "datePosted",
            },
            "listing_description_path": "description",
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = adapters_pkg.adapter_class("discovered_api")(
            company, client, CollectionConfig(max_retries=0)
        )
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    sent = route.calls.last.request
    assert sent.headers["x-api-key"] == "pk_test"
    assert sent.headers["customerid"] == "example-prod"
    assert json.loads(sent.content) == {"search": "*", "skip": 0}
    assert jobs[0].job_id == "632-en_GB"
    assert jobs[0].url == "https://example.com/job/632-en_GB"
    assert jobs[0].location_raw == "Detroit"
    assert jobs[0].posted_at is not None
    assert detail.description == "<p>Do things.</p>"


@pytest.mark.asyncio
@respx.mock
async def test_ashby_work_arrangement_unknown_when_not_configured():
    """work_arrangement is opt-in — a company config that doesn't map it must not crash
    or guess, same as any other unconfigured field."""
    url = "https://api.ashbyhq.com/posting-api/job-board/example"
    payload = {"jobs": [{"id": "1", "title": "Engineer", "url": "https://example.com/1"}]}
    respx.get(url).mock(return_value=httpx.Response(200, json=payload))
    company = CompanyConfig(
        key="example", company="Example", adapter="ashby",
        config={"list_url": url, "items_path": "jobs"},
    )
    async with httpx.AsyncClient() as client:
        jobs = await AshbyAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert jobs[0].work_arrangement == WorkArrangement.UNKNOWN


@pytest.mark.asyncio
@respx.mock
async def test_ashby_folds_secondary_locations_into_location_raw():
    """The exact bug career-ops' own ashby.mjs independently hit and fixed: a posting
    whose PRIMARY label is a non-US city but that's also open to a U.S. secondaryLocation
    must carry that U.S. evidence in location_raw — otherwise evaluate_location's
    structured non-US rejection has no location text to defer to and wrongly excludes a
    genuinely US-eligible multi-location posting."""
    url = "https://api.ashbyhq.com/posting-api/job-board/example"
    payload = {
        "jobs": [
            {
                "id": "1",
                "title": "Engineer",
                "url": "https://example.com/1",
                "location": "Toronto",
                "secondaryLocations": [
                    {
                        "location": "United States",
                        "address": {
                            "postalAddress": {
                                "addressLocality": "San Francisco",
                                "addressCountry": "United States",
                            }
                        },
                    }
                ],
            }
        ]
    }
    respx.get(url).mock(return_value=httpx.Response(200, json=payload))
    company = CompanyConfig(
        key="example", company="Example", adapter="ashby",
        config={"list_url": url, "items_path": "jobs", "fields": {"location": "location"}},
    )
    async with httpx.AsyncClient() as client:
        jobs = await AshbyAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert jobs[0].location_raw == "Toronto · United States · San Francisco"


@pytest.mark.asyncio
@respx.mock
async def test_ashby_appends_remote_tag_when_workplace_type_remote():
    url = "https://api.ashbyhq.com/posting-api/job-board/example"
    payload = {
        "jobs": [
            {
                "id": "1", "title": "Engineer", "url": "https://example.com/1",
                "location": "San Francisco", "workplaceType": "Remote",
            }
        ]
    }
    respx.get(url).mock(return_value=httpx.Response(200, json=payload))
    company = CompanyConfig(
        key="example", company="Example", adapter="ashby",
        config={"list_url": url, "items_path": "jobs", "fields": {"location": "location"}},
    )
    async with httpx.AsyncClient() as client:
        jobs = await AshbyAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert jobs[0].location_raw == "San Francisco · Remote"


@pytest.mark.asyncio
@respx.mock
async def test_greenhouse_unescapes_double_encoded_content():
    """Confirmed live against boards-api.greenhouse.io/v1/boards/anthropic/jobs: the
    `content` field is HTML-entity-double-encoded (literally "&lt;div&gt;", not "<div>").
    GreenhouseAdapter must unescape it once so the description is real, renderable HTML."""
    url = "https://boards-api.greenhouse.io/v1/boards/example/jobs"
    payload = {
        "jobs": [
            {
                "id": 1,
                "title": "Software Engineer",
                "absolute_url": "https://job-boards.greenhouse.io/example/jobs/1",
                "location": {"name": "New York City, NY"},
                "departments": [{"name": "Engineering"}],
                "first_published": "2024-12-20T13:53:38-05:00",
                "content": "&lt;div class=&quot;content-intro&quot;&gt;&lt;p&gt;We do sponsor visas!&lt;/p&gt;&lt;/div&gt;",
            }
        ]
    }
    respx.get(url).mock(return_value=httpx.Response(200, json=payload))
    company = CompanyConfig(
        key="example",
        company="Example",
        adapter="greenhouse",
        config={
            "list_url": url,
            "items_path": "jobs",
            "listing_description_path": "content",
            "fields": {
                "id": "id",
                "title": "title",
                "url": "absolute_url",
                "location": "location.name",
                "department": "departments.0.name",
                "posted_at": "first_published",
            },
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = GreenhouseAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert jobs[0].url == "https://job-boards.greenhouse.io/example/jobs/1"
    assert jobs[0].department == "Engineering"
    assert detail.description == '<div class="content-intro"><p>We do sponsor visas!</p></div>'
    assert "&lt;" not in detail.description


@pytest.mark.parametrize(
    "data, path, expected",
    [
        ({"departments": [{"name": "Ops"}]}, "departments.0.name", "Ops"),
        ({"departments": []}, "departments.0.name", None),  # empty list: index out of range
        ({"departments": [{"name": "Ops"}]}, "departments.3.name", None),
        ({"departments": []}, "departments.0", None),
        ({"place": []}, "place.0", None),
        ({"a": {"b": []}}, "a.b.0.c", None),
        ({"departments": [{"name": "Ops"}]}, "departments.0.missing", None),  # unchanged behavior
        ({"departments": "Ops"}, "departments.0.name", None),  # wrong type, unchanged
    ],
)
def test_nested_returns_the_default_for_any_path_that_is_not_there(data, path, expected):
    assert nested(data, path) == expected
    assert nested(data, path, "fallback") == (expected if expected is not None else "fallback")


@pytest.mark.asyncio
@respx.mock
async def test_a_job_with_no_department_does_not_fail_the_whole_greenhouse_source():
    """Live regression (Zipline, 2026-10-01): 1 of 352 postings had `departments: []`, and
    `departments.0.name` raised IndexError, failing the entire source for 17 consecutive runs."""
    url = "https://boards-api.greenhouse.io/v1/boards/example/jobs"
    base = {
        "absolute_url": "https://job-boards.greenhouse.io/example/jobs/1",
        "location": {"name": "Austin, TX"},
        "first_published": "2024-12-20T13:53:38-05:00",
        "content": "&lt;p&gt;Hello&lt;/p&gt;",
    }
    payload = {
        "jobs": [
            {**base, "id": 1, "title": "Ops Lead", "departments": [{"name": "Operations"}]},
            {**base, "id": 2, "title": "Customer Advocate", "departments": []},
            {**base, "id": 3, "title": "Pilot", "departments": [{"name": "Flight"}]},
        ]
    }
    respx.get(url).mock(return_value=httpx.Response(200, json=payload))
    company = CompanyConfig(
        key="example", company="Example", adapter="greenhouse",
        config={
            "list_url": url, "items_path": "jobs", "listing_description_path": "content",
            "fields": {
                "id": "id", "title": "title", "url": "absolute_url",
                "location": "location.name", "department": "departments.0.name",
                "posted_at": "first_published",
            },
        },
    )
    async with httpx.AsyncClient() as client:
        jobs = await GreenhouseAdapter(
            company, client, CollectionConfig(max_retries=0)
        ).fetch_summaries()
    assert [(job.job_id, job.department) for job in jobs] == [
        ("1", "Operations"), ("2", None), ("3", "Flight"),
    ]


@pytest.mark.asyncio
@respx.mock
async def test_an_items_path_that_is_not_there_still_fails_loudly():
    """Making nested() tolerant must not make *structural* paths silent: a response whose
    items_path no longer resolves to a list is still a SchemaError, not zero jobs."""
    url = "https://boards-api.greenhouse.io/v1/boards/example/jobs"
    respx.get(url).mock(return_value=httpx.Response(200, json={"items": []}))
    company = CompanyConfig(
        key="example", company="Example", adapter="greenhouse",
        config={"list_url": url, "items_path": "items.0.requisitionList", "fields": {}},
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(SchemaError, match="items_path did not resolve to a list"):
            await GreenhouseAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()


def _greenhouse_company(url: str, **extra_fields):
    fields = {"id": "id", "title": "title", "url": "absolute_url", "location": "location.name"}
    fields.update(extra_fields)
    return CompanyConfig(
        key="example", company="Example", adapter="greenhouse",
        config={"list_url": url, "items_path": "jobs", "fields": fields},
    )


@pytest.mark.asyncio
@respx.mock
async def test_greenhouse_enriches_work_model_only_location_from_offices():
    """The bug career-ops' greenhouse.mjs independently hit: some boards put ONLY a
    work-model string ("Hybrid") in location.name with no city at all — the real city
    lives in a separate /offices endpoint the /jobs list never returns. Without
    enrichment, evaluate_location has no geography to work with and a genuinely
    US-eligible job would be wrongly excluded."""
    jobs_url = "https://boards-api.greenhouse.io/v1/boards/example/jobs"
    offices_url = "https://boards-api.greenhouse.io/v1/boards/example/offices"
    respx.get(jobs_url).mock(
        return_value=httpx.Response(
            200,
            json={"jobs": [{"id": 1, "title": "Engineer", "absolute_url": "https://x/1", "location": {"name": "Hybrid"}}]},
        )
    )
    respx.get(offices_url).mock(
        return_value=httpx.Response(
            200,
            json={
                "offices": [
                    {
                        "name": "San Francisco, CA",
                        "departments": [{"jobs": [{"id": 1}]}],
                        "children": [],
                    }
                ]
            },
        )
    )
    company = _greenhouse_company(jobs_url)
    async with httpx.AsyncClient() as client:
        jobs = await GreenhouseAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert jobs[0].location_raw == "Hybrid · San Francisco, CA"


@pytest.mark.asyncio
@respx.mock
async def test_greenhouse_skips_offices_fetch_when_no_job_needs_it():
    """Enrichment is conditional — a board where every job already has a real city
    must never pay for the (potentially large) /offices request. respx has no mock for
    the offices URL here; if the adapter fetched it anyway, this test would fail with
    an unmocked-request error, which is exactly the assertion."""
    jobs_url = "https://boards-api.greenhouse.io/v1/boards/example/jobs"
    respx.get(jobs_url).mock(
        return_value=httpx.Response(
            200,
            json={"jobs": [{"id": 1, "title": "Engineer", "absolute_url": "https://x/1", "location": {"name": "New York City, NY"}}]},
        )
    )
    company = _greenhouse_company(jobs_url)
    async with httpx.AsyncClient() as client:
        jobs = await GreenhouseAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert jobs[0].location_raw == "New York City, NY"


@pytest.mark.asyncio
@respx.mock
async def test_greenhouse_offices_fetch_failure_falls_back_gracefully():
    """Best-effort enrichment: a board with no /offices (or a failed fetch) must not
    break the whole listing — just keep the bare work-model string."""
    jobs_url = "https://boards-api.greenhouse.io/v1/boards/example/jobs"
    offices_url = "https://boards-api.greenhouse.io/v1/boards/example/offices"
    respx.get(jobs_url).mock(
        return_value=httpx.Response(
            200,
            json={"jobs": [{"id": 1, "title": "Engineer", "absolute_url": "https://x/1", "location": {"name": "Hybrid"}}]},
        )
    )
    respx.get(offices_url).mock(return_value=httpx.Response(404))
    company = _greenhouse_company(jobs_url)
    async with httpx.AsyncClient() as client:
        jobs = await GreenhouseAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert jobs[0].location_raw == "Hybrid"


@pytest.mark.asyncio
@respx.mock
async def test_phenom_fixture():
    search_url = "https://careers.example/us/en/search-results"
    respx.get(search_url).mock(
        return_value=httpx.Response(200, text=(FIXTURES / "phenom/search.html").read_text())
    )
    detail_url = "https://careers.example/us/en/job/123/adas-test-engineer"
    respx.get(detail_url).mock(
        return_value=httpx.Response(200, text=(FIXTURES / "phenom/detail.html").read_text())
    )
    company = CompanyConfig(
        key="honda",
        company="Honda",
        adapter="phenom",
        config={"list_url": search_url},
    )
    async with httpx.AsyncClient() as client:
        adapter = PhenomAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        assert jobs[0].url == detail_url
        detail = await adapter.fetch_detail(jobs[0])
    assert jobs[0].job_id == "123"
    assert jobs[0].location_raw == "Marysville, Ohio, United States"
    assert jobs[0].posted_at is not None
    assert "Validate ADAS features" in detail.description
    assert "&lt;" not in detail.description
    assert detail.employment_type == "FULL_TIME"
    # No pay range in this fixture's page, so nothing is appended.
    assert "Pay range" not in detail.description


@pytest.mark.asyncio
@respx.mock
async def test_phenom_detail_appends_embedded_pay_range():
    """Honda keeps pay in a page-embedded `jobPostingSalaryRange` field, not in the
    JSON-LD description, so the text mine used to find nothing."""
    detail_url = "https://careers.example/us/en/job/123/adas-test-engineer"
    page = (FIXTURES / "phenom/detail.html").read_text().replace(
        "</head>", '<script>var x={"jobPostingSalaryRange":"$84,500.00 - $105,600.00"};</script></head>', 1
    )
    respx.get(detail_url).mock(return_value=httpx.Response(200, text=page))
    company = CompanyConfig(
        key="honda", company="Honda", adapter="phenom",
        config={"list_url": "https://careers.example/us/en/search-results"},
    )
    summary = JobSummary(
        source_key="honda", source_platform="phenom", company="Honda",
        job_id="123", title="ADAS Test Engineer", url=detail_url,
    )
    async with httpx.AsyncClient() as client:
        adapter = PhenomAdapter(company, client, CollectionConfig(max_retries=0))
        detail = await adapter.fetch_detail(summary)
    assert "Validate ADAS features" in detail.description
    assert "$84,500.00 - $105,600.00" in detail.description
    # the page's other JSON-LD fields ride along in extras; the description is already stored
    assert detail.extras and "description" not in detail.extras
    result = evaluate_salary(detail.description)
    assert (result.min_value, result.max_value) == (84500.0, 105600.0)


def _oracle_page(job_ids: list[str], total: int) -> dict:
    return {
        "items": [
            {
                "TotalJobsCount": total,
                "requisitionList": [
                    {
                        "Id": job_id,
                        "Title": f"Role {job_id}",
                        "PrimaryLocation": "Dearborn, Michigan, United States",
                        "PostedDate": "2026-08-20",
                    }
                    for job_id in job_ids
                ],
            }
        ]
    }


@pytest.mark.asyncio
@respx.mock
async def test_oracle_hcm_pagination():
    base = "https://jobs.example/reqs?onlyData=true&finder=findReqs;offset=0"

    def _respond(request: httpx.Request) -> httpx.Response:
        if "offset=0" in str(request.url):
            return httpx.Response(200, json=_oracle_page(["1", "2"], total=3))
        return httpx.Response(200, json=_oracle_page(["3"], total=3))

    respx.get(url__regex=r".*").mock(side_effect=_respond)
    company = CompanyConfig(
        key="ford",
        company="Ford",
        adapter="oracle_hcm",
        config={
            "paginate": True,
            "list_url": base,
            "items_path": "items.0.requisitionList",
            "total_path": "items.0.TotalJobsCount",
            "fields": {
                "id": "Id",
                "title": "Title",
                "url": "Id",
                "location": "PrimaryLocation",
                "posted_at": "PostedDate",
            },
        },
    )
    async with httpx.AsyncClient() as client:
        jobs = await OracleHcmAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert [job.job_id for job in jobs] == ["1", "2", "3"]
    assert jobs[0].posted_at is not None


@pytest.mark.asyncio
@respx.mock
async def test_oracle_hcm_public_url_template_used_for_display_not_detail_fetch():
    """The REST detail endpoint (detail_base_url) returns raw JSON — a human clicking the
    job's url should land on a real page instead. public_url_template must be what's
    shown, while fetch_detail must still hit the REST API (not the display page) to get
    a description. Regression test for a real bug: Ford/DENSO/GM/Toyota/Valeo/Nissan job
    links were opening a JSON dump instead of the posting."""
    base = "https://jobs.example/reqs?onlyData=true&finder=findReqs;offset=0"
    respx.get(base).mock(return_value=httpx.Response(200, json=_oracle_page(["42"], total=1)))
    detail_url = "https://jobs.example/details/42"
    respx.get(detail_url).mock(
        return_value=httpx.Response(200, json={"ExternalDescriptionStr": "Build ADAS features."})
    )
    company = CompanyConfig(
        key="ford",
        company="Ford",
        adapter="oracle_hcm",
        config={
            "paginate": True,
            "list_url": base,
            "items_path": "items.0.requisitionList",
            "total_path": "items.0.TotalJobsCount",
            "detail_base_url": "https://jobs.example/details/",
            "detail_description_path": "ExternalDescriptionStr",
            "public_url_template": "https://jobs.example/candidate/job/{id}",
            "fields": {
                "id": "Id",
                "title": "Title",
                "url": "Id",
                "location": "PrimaryLocation",
                "posted_at": "PostedDate",
            },
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = OracleHcmAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        assert jobs[0].url == "https://jobs.example/candidate/job/42"
        detail = await adapter.fetch_detail(jobs[0])
    assert detail.description == "Build ADAS features."


@pytest.mark.asyncio
@respx.mock
async def test_oracle_hcm_concatenates_multiple_description_fields():
    """Regression for a real bug: Ford's Oracle tenant splits a posting across three
    separate fields (ExternalDescriptionStr/ExternalResponsibilitiesStr/
    ExternalQualificationsStr) instead of putting everything in one — a single-path
    detail_description_path silently dropped Qualifications entirely, including each
    job's visa-sponsorship statement. A list of paths must concatenate all of them, and
    must not choke on an empty field (DENSO's tenant, confirmed live, leaves
    Responsibilities/Qualifications empty and puts everything in the first field alone)."""
    base = "https://jobs.example/reqs?onlyData=true&finder=findReqs;offset=0"
    respx.get(base).mock(return_value=httpx.Response(200, json=_oracle_page(["42"], total=1)))
    respx.get("https://jobs.example/details/42").mock(
        return_value=httpx.Response(
            200,
            json={
                "ExternalDescriptionStr": "Build ADAS features.",
                "ExternalResponsibilitiesStr": "",
                "ExternalQualificationsStr": "Visa sponsorship is not available for this position.",
            },
        )
    )
    company = CompanyConfig(
        key="ford",
        company="Ford",
        adapter="oracle_hcm",
        config={
            "paginate": True,
            "list_url": base,
            "items_path": "items.0.requisitionList",
            "total_path": "items.0.TotalJobsCount",
            "detail_base_url": "https://jobs.example/details/",
            "detail_description_path": [
                "ExternalDescriptionStr",
                "ExternalResponsibilitiesStr",
                "ExternalQualificationsStr",
            ],
            "fields": {"id": "Id", "title": "Title", "url": "Id", "location": "PrimaryLocation"},
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = OracleHcmAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert "Build ADAS features." in detail.description
    assert "Visa sponsorship is not available" in detail.description


@pytest.mark.asyncio
@respx.mock
async def test_oracle_hcm_detail_reads_application_deadline_when_configured():
    """Ford's "Apply Before" lives only in the per-job detail call (ExternalPostedEndDate); a null
    value means no deadline, and a source that doesn't configure the path never reports one."""
    base = "https://jobs.example/reqs?onlyData=true&finder=findReqs;offset=0"
    respx.get(base).mock(return_value=httpx.Response(200, json=_oracle_page(["1", "2"], total=2)))
    respx.get("https://jobs.example/details/1").mock(return_value=httpx.Response(
        200, json={"ExternalDescriptionStr": "A", "Category": "Manufacturing", "ExternalPostedEndDate": "2027-01-31T00:00:00+00:00"}))
    respx.get("https://jobs.example/details/2").mock(return_value=httpx.Response(
        200, json={"ExternalDescriptionStr": "B", "ExternalPostedEndDate": None}))

    def company(**extra):
        return CompanyConfig(key="ford", company="Ford", adapter="oracle_hcm", config={
            "paginate": True, "list_url": base, "items_path": "items.0.requisitionList",
            "total_path": "items.0.TotalJobsCount", "detail_base_url": "https://jobs.example/details/",
            "detail_description_path": ["ExternalDescriptionStr"],
            "fields": {"id": "Id", "title": "Title", "url": "Id", "location": "PrimaryLocation"}, **extra,
        })

    async with httpx.AsyncClient() as client:
        adapter = OracleHcmAdapter(company(detail_deadline_path="ExternalPostedEndDate", detail_department_path="Category"), client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        with_deadline = await adapter.fetch_detail(jobs[0])
        without = await adapter.fetch_detail(jobs[1])
        unconfigured = await OracleHcmAdapter(company(), client, CollectionConfig(max_retries=0)).fetch_detail(jobs[0])
    assert with_deadline.department == "Manufacturing"  # detail_department_path: Category
    assert without.department is None
    # everything the typed fields don't keep rides along in extras, minus the description field
    assert with_deadline.extras == {"Category": "Manufacturing", "ExternalPostedEndDate": "2027-01-31T00:00:00+00:00"}
    assert with_deadline.application_deadline.isoformat() == "2027-01-31T00:00:00+00:00"
    assert without.application_deadline is None
    assert unconfigured.application_deadline is None


def _smartrecruiters_page(job_ids: list[str], total: int) -> dict:
    return {
        "totalFound": total,
        "content": [
            {
                "id": job_id,
                "name": f"Role {job_id}",
                "ref": f"https://api.example/v1/companies/Acme/postings/{job_id}",
                "location": {"fullLocation": "Sunnyvale, CA, United States", "city": "Sunnyvale", "region": "CA", "country": "us"},
                "releasedDate": "2026-09-04T21:32:25.944Z",
            }
            for job_id in job_ids
        ],
    }


@pytest.mark.asyncio
@respx.mock
async def test_smartrecruiters_pagination():
    """Server caps limit at 100/page regardless of what's requested (confirmed live
    against Intuitive's board) — paginate:true must keep incrementing offset by however
    many items actually came back until totalFound is reached, not assume a fixed page
    size matches what was requested."""
    list_url = "https://api.example/v1/companies/Acme/postings"

    def _respond(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if params.get("offset") == "0":
            return httpx.Response(200, json=_smartrecruiters_page(["1", "2"], total=3))
        return httpx.Response(200, json=_smartrecruiters_page(["3"], total=3))

    respx.get(url__regex=r".*").mock(side_effect=_respond)
    company = CompanyConfig(
        key="acme",
        company="Acme",
        adapter="smartrecruiters",
        config={
            "paginate": True,
            "list_url": list_url,
            "items_path": "content",
            "total_path": "totalFound",
            "fields": {
                "id": "id",
                "title": "name",
                "url": "ref",
                "location": "location.fullLocation",
                "posted_at": "releasedDate",
            },
        },
    )
    async with httpx.AsyncClient() as client:
        jobs = await SmartRecruitersAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert [job.job_id for job in jobs] == ["1", "2", "3"]
    assert jobs[0].posted_at is not None


@pytest.mark.asyncio
@respx.mock
async def test_smartrecruiters_public_url_template_and_description_sections():
    """The listing item's own `ref` field is the raw API detail endpoint (a JSON dump, not
    a page a human should open) — public_url_template must be what's shown, and
    fetch_detail must still hit the real API endpoint via that same `ref` for a
    description, concatenating just the job-specific sections (not the generic
    companyDescription boilerplate)."""
    list_url = "https://api.example/v1/companies/Acme/postings"
    respx.get(list_url).mock(return_value=httpx.Response(200, json=_smartrecruiters_page(["42"], total=1)))
    respx.get("https://api.example/v1/companies/Acme/postings/42").mock(
        return_value=httpx.Response(
            200,
            json={
                "jobAd": {
                    "sections": {
                        "companyDescription": {"text": "About Acme."},
                        "jobDescription": {"text": "Build robots."},
                        "qualifications": {"text": "5 years experience."},
                    }
                }
            },
        )
    )
    company = CompanyConfig(
        key="acme",
        company="Acme",
        adapter="smartrecruiters",
        config={
            "paginate": True,
            "list_url": list_url,
            "items_path": "content",
            "total_path": "totalFound",
            "public_url_template": "https://jobs.smartrecruiters.com/Acme/{id}",
            "detail_description_path": ["jobAd.sections.jobDescription.text", "jobAd.sections.qualifications.text"],
            "fields": {"id": "id", "title": "name", "url": "ref", "location": "location.fullLocation"},
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = SmartRecruitersAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        assert jobs[0].url == "https://jobs.smartrecruiters.com/Acme/42"
        detail = await adapter.fetch_detail(jobs[0])
    assert "Build robots." in detail.description
    assert "5 years experience." in detail.description
    assert "About Acme." not in detail.description


def _paycom_page_html(token: str) -> str:
    return f'<html><script>var configsFromHost = {{"sessionJWT":"{token}"}};</script></html>'


@pytest.mark.asyncio
@respx.mock
async def test_paycom_token_scrape_and_search():
    """The career-page widget has no job data in its own plain HTML — every page load
    embeds a short-lived anonymous bearer token that must be scraped and replayed on the
    real search API. Regression: the token must come from the page text, never guessed
    or hardcoded, since a stale token would silently 401."""
    career_page_url = "https://jobs.example/portal/ABC/career-page"
    search_url = "https://jobs.example/api/search"
    respx.get(career_page_url).mock(return_value=httpx.Response(200, text=_paycom_page_html("tok-123")))

    def _respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer tok-123"
        return httpx.Response(
            200,
            json={
                "jobPostingPreviewsCount": 1,
                "jobPostingPreviews": [
                    {"jobId": 42, "jobTitle": "Widget Engineer", "locations": "Plymouth, MI"}
                ],
            },
        )

    respx.post(search_url).mock(side_effect=_respond)
    company = CompanyConfig(
        key="isuzu",
        company="Isuzu",
        adapter="paycom",
        config={
            "career_page_url": career_page_url,
            "search_url": search_url,
            "detail_api_url": "https://jobs.example/api/job-postings/{id}",
            "public_base_url": "https://jobs.example/portal/ABC",
        },
    )
    async with httpx.AsyncClient() as client:
        jobs = await PaycomAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert len(jobs) == 1
    assert jobs[0].job_id == "42"
    assert jobs[0].title == "Widget Engineer"
    assert jobs[0].url == "https://jobs.example/portal/ABC/jobs/42"


@pytest.mark.asyncio
@respx.mock
async def test_paycom_detail_parses_google_job_json_date():
    """The listing preview's description is truncated and postedOn is always empty on
    this platform — fetch_detail must re-mint its own token (a job detail page embeds
    one too, independent of the listing's) and read the full description plus the
    embedded googleJobJson *string* (needs its own json.loads) for a real datePosted."""
    job_url = "https://jobs.example/portal/ABC/jobs/42"
    detail_url = "https://jobs.example/api/job-postings/42"
    respx.get(job_url).mock(return_value=httpx.Response(200, text=_paycom_page_html("tok-456")))

    def _respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer tok-456"
        return httpx.Response(
            200,
            json={
                "jobPosting": {
                    "description": "Build widgets.",
                    "qualifications": "5 years experience.",
                    "googleJobJson": '{"datePosted": "2026-07-29"}',
                }
            },
        )

    respx.get(detail_url).mock(side_effect=_respond)
    company = CompanyConfig(
        key="isuzu",
        company="Isuzu",
        adapter="paycom",
        config={
            "career_page_url": "https://jobs.example/portal/ABC/career-page",
            "search_url": "https://jobs.example/api/search",
            "detail_api_url": "https://jobs.example/api/job-postings/{id}",
            "public_base_url": "https://jobs.example/portal/ABC",
        },
    )
    summary = JobSummary(
        source_key="isuzu",
        source_platform="paycom",
        company="Isuzu",
        job_id="42",
        title="Widget Engineer",
        url=job_url,
    )
    async with httpx.AsyncClient() as client:
        detail = await PaycomAdapter(company, client, CollectionConfig(max_retries=0)).fetch_detail(summary)
    assert "Build widgets." in detail.description
    assert "5 years experience." in detail.description
    assert detail.posted_at == datetime(2026, 7, 29, tzinfo=UTC)


@pytest.mark.asyncio
@respx.mock
async def test_workday_native_public_base_url_used_for_display_not_detail_fetch():
    """Same regression as the Oracle HCM case: the CXS API host (list_url) returns raw
    JSON when opened directly — public_base_url (a real Workday-hosted page) must be
    what's shown, while fetch_detail must still hit the CXS API for a description."""
    list_url = "https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/jobs"
    respx.post(list_url).mock(
        return_value=httpx.Response(
            200,
            json={
                "total": 1,
                "jobPostings": [
                    {
                        "title": "ADAS Engineer",
                        "externalPath": "/job/Some-City/ADAS-Engineer_JR-1",
                        "jobId": "JR-1",
                        "postedOn": "Posted Today",
                    }
                ],
            },
        )
    )
    detail_api_url = "https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/job/Some-City/ADAS-Engineer_JR-1"
    respx.get(detail_api_url).mock(
        return_value=httpx.Response(
            200, json={"jobPostingInfo": {"jobDescription": "Build ADAS features."}}
        )
    )
    company = CompanyConfig(
        key="tenant",
        company="Tenant",
        adapter="workday",
        config={
            "workday_native": True,
            "list_url": list_url,
            "public_base_url": "https://tenant.wd1.myworkdayjobs.com/en-US/site/",
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = WorkdayAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        assert jobs[0].url == "https://tenant.wd1.myworkdayjobs.com/en-US/site/job/Some-City/ADAS-Engineer_JR-1"
        detail = await adapter.fetch_detail(jobs[0])
    assert detail.description == "Build ADAS features."


@pytest.mark.asyncio
@respx.mock
async def test_workday_native_skips_malformed_rows_instead_of_failing_source():
    """Confirmed live 2026-09-08 (Valeo: 1 of 1016, NVIDIA: 32 of the 2000-cap): Workday
    tenants return individual listing entries with every content field null except
    bulletFields (a bare "JR2018101"-style identifier) for postings in a withdrawn-ish
    state. One such entry must be skipped with a warning, not fail the entire 1,000+-job
    source as the old code did — but a page of *only* malformed entries (a genuine
    response-shape change) must still raise SchemaError loudly."""
    list_url = "https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/jobs"
    respx.post(list_url).mock(
        return_value=httpx.Response(
            200,
            json={
                "total": 3,
                "jobPostings": [
                    {
                        "title": "ADAS Engineer",
                        "externalPath": "/job/Some-City/ADAS-Engineer_JR-1",
                        "jobId": "JR-1",
                        "postedOn": "Posted Today",
                    },
                    # The malformed shape seen live: only a bare identifier in bulletFields.
                    {"bulletFields": ["JR2018101"]},
                    {
                        "title": "Test Engineer",
                        "externalPath": "/job/Some-City/Test-Engineer_JR-2",
                        "jobId": "JR-2",
                        "postedOn": "Posted Today",
                    },
                ],
            },
        )
    )
    company = CompanyConfig(
        key="tenant",
        company="Tenant",
        adapter="workday",
        config={
            "workday_native": True,
            "list_url": list_url,
            "public_base_url": "https://tenant.wd1.myworkdayjobs.com/en-US/site/",
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = WorkdayAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
    assert [j.job_id for j in jobs] == ["JR-1", "JR-2"]

    # A whole page of malformed entries is a structural change, not a few withdrawn
    # postings — must fail loudly, not silently return zero jobs.
    respx.post(list_url).mock(
        return_value=httpx.Response(
            200,
            json={
                "total": 2,
                "jobPostings": [
                    {"bulletFields": ["JR0000001"]},
                    {"bulletFields": ["JR0000002"]},
                ],
            },
        )
    )
    async with httpx.AsyncClient() as client:
        adapter = WorkdayAdapter(company, client, CollectionConfig(max_retries=0))
        with pytest.raises(SchemaError, match="only malformed"):
            await adapter.fetch_summaries()


async def _workday_detail_location(info: dict):
    list_url = "https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/jobs"
    respx.post(list_url).mock(
        return_value=httpx.Response(
            200,
            json={
                "total": 1,
                "jobPostings": [
                    {
                        "title": "Engineer",
                        "externalPath": "/job/Lodz/Engineer_JR-1",
                        "jobId": "JR-1",
                        "locationsText": "2 Locations",
                        "postedOn": "Posted Today",
                    }
                ],
            },
        )
    )
    respx.get("https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/job/Lodz/Engineer_JR-1").mock(
        return_value=httpx.Response(200, json={"jobPostingInfo": {"jobDescription": "x", **info}})
    )
    company = CompanyConfig(
        key="tenant",
        company="Tenant",
        adapter="workday",
        config={"workday_native": True, "list_url": list_url},
    )
    async with httpx.AsyncClient() as client:
        adapter = WorkdayAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        return await adapter.fetch_detail(jobs[0])


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("additional", "eligible"),
    [
        (["Raleigh, North Carolina, United States"], True),  # Hitachi shape
        (["US, TX, Austin"], True),  # Nvidia shape
        (["Berlin, Germany"], False),  # no U.S. site anywhere: stays ineligible
        ([], False),
    ],
)
async def test_workday_native_additional_locations_decide_us_eligibility(additional, eligible):
    """A "2 Locations" job whose primary site is abroad but which also hires in the U.S. used to be
    rejected, because only `location`/`country` (the primary) reached evaluate_location."""
    detail = await _workday_detail_location(
        {
            "location": "Lodz, Lodz, Poland",
            "country": {"descriptor": "Poland"},
            "additionalLocations": additional,
        }
    )
    decision = evaluate_location(detail.location_raw, country=detail.country)
    assert decision.us_eligible is eligible


@pytest.mark.asyncio
@respx.mock
async def test_workday_native_reads_remote_type_from_listing_and_detail():
    """Workday's own "remoteType" facet ("Hybrid", "Onsite", "Remote", "Remote/Hybrid") is
    real structured signal the adapter previously never read at all — work_arrangement fell
    back to text-sniffing location_raw, which says nothing about remote/hybrid for most
    postings (e.g. a plain "Sunnyvale, California, United States of America"), silently
    misclassifying real hybrid/remote jobs as unknown. Confirmed live: a GM posting with
    jobPostingInfo.remoteType == "Hybrid" and no "hybrid"/"remote" text anywhere in
    location_raw or the description."""
    list_url = "https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/jobs"
    respx.post(list_url).mock(
        return_value=httpx.Response(
            200,
            json={
                "total": 2,
                "jobPostings": [
                    {
                        "title": "Hybrid Role",
                        "externalPath": "/job/Some-City/Hybrid-Role_JR-1",
                        "jobId": "JR-1",
                        "postedOn": "Posted Today",
                        "remoteType": "Remote/Hybrid",
                    },
                    {
                        "title": "Onsite Role",
                        "externalPath": "/job/Some-City/Onsite-Role_JR-2",
                        "jobId": "JR-2",
                        "postedOn": "Posted Today",
                        "remoteType": "Onsite",
                    },
                ],
            },
        )
    )
    respx.get(
        "https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/job/Some-City/Hybrid-Role_JR-1"
    ).mock(
        return_value=httpx.Response(
            200,
            json={"jobPostingInfo": {"jobDescription": "Build ADAS features.", "remoteType": "Hybrid"}},
        )
    )
    company = CompanyConfig(
        key="tenant",
        company="Tenant",
        adapter="workday",
        config={
            "workday_native": True,
            "list_url": list_url,
            "public_base_url": "https://tenant.wd1.myworkdayjobs.com/en-US/site/",
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = WorkdayAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        # "Remote/Hybrid" resolves to HYBRID via the same hybrid-beats-remote text
        # precedence used everywhere else (detect_arrangement), not a bespoke mapping.
        assert jobs[0].work_arrangement == WorkArrangement.HYBRID
        assert jobs[1].work_arrangement == WorkArrangement.ONSITE
        detail = await adapter.fetch_detail(jobs[0])
    assert detail.work_arrangement == WorkArrangement.HYBRID


@pytest.mark.asyncio
@respx.mock
async def test_workday_native_detail_arrangement_none_when_remote_type_absent():
    """A detail response with no remoteType field must yield work_arrangement=None, not
    UNKNOWN — None is what tells evaluate_location to fall back to parsing location_raw
    text, the same fallback behavior that existed before remoteType was read at all."""
    list_url = "https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/jobs"
    respx.post(list_url).mock(
        return_value=httpx.Response(
            200,
            json={
                "total": 1,
                "jobPostings": [
                    {
                        "title": "ADAS Engineer",
                        "externalPath": "/job/Some-City/ADAS-Engineer_JR-1",
                        "jobId": "JR-1",
                        "postedOn": "Posted Today",
                    }
                ],
            },
        )
    )
    respx.get(
        "https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/job/Some-City/ADAS-Engineer_JR-1"
    ).mock(return_value=httpx.Response(200, json={"jobPostingInfo": {"jobDescription": "Build ADAS features."}}))
    company = CompanyConfig(
        key="tenant",
        company="Tenant",
        adapter="workday",
        config={
            "workday_native": True,
            "list_url": list_url,
            "public_base_url": "https://tenant.wd1.myworkdayjobs.com/en-US/site/",
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = WorkdayAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        assert jobs[0].work_arrangement == WorkArrangement.UNKNOWN
        detail = await adapter.fetch_detail(jobs[0])
    assert detail.work_arrangement is None


@pytest.mark.asyncio
@respx.mock
async def test_workday_native_detail_reads_structured_country():
    """Real live case (Magna): a job's 'location' text alone ("Maharashtra, IN") is
    ambiguous with a U.S. "<City>, Indiana" posting — CXS's own structured "country"
    field ("India") is what lets evaluate_location tell them apart. Confirms fetch_detail
    actually surfaces it rather than only reading location_raw."""
    list_url = "https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/jobs"
    respx.post(list_url).mock(
        return_value=httpx.Response(
            200,
            json={
                "total": 1,
                "jobPostings": [
                    {
                        "title": "Validation Engineer",
                        "externalPath": "/job/Maharashtra-IN/Validation-Engineer_R1",
                        "jobId": "R1",
                        "locationsText": "Maharashtra, IN",
                        "postedOn": "Posted Today",
                    }
                ],
            },
        )
    )
    respx.get(
        "https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/job/Maharashtra-IN/Validation-Engineer_R1"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "jobPostingInfo": {
                    "jobDescription": "Validate ECUs.",
                    "location": "Maharashtra, IN",
                    "country": {"descriptor": "India"},
                }
            },
        )
    )
    company = CompanyConfig(
        key="tenant",
        company="Tenant",
        adapter="workday",
        config={
            "workday_native": True,
            "list_url": list_url,
            "public_base_url": "https://tenant.wd1.myworkdayjobs.com/en-US/site/",
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = WorkdayAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert detail.country == "India"


@pytest.mark.asyncio
@respx.mock
async def test_html_fixture():
    url = "https://jobs.example/search"
    respx.get(url).mock(
        return_value=httpx.Response(200, text=(FIXTURES / "html/jobs.html").read_text())
    )
    company = CompanyConfig(
        key="ford",
        company="Ford",
        adapter="html_paginated",
        config={
            "list_url": url,
            "card_selector": ".job",
            "title_selector": ".title",
            "link_selector": ".title",
            "location_selector": ".location",
        },
    )
    async with httpx.AsyncClient() as client:
        jobs = await HtmlPaginatedAdapter(
            company, client, CollectionConfig(max_retries=0)
        ).fetch_summaries()
    assert jobs[0].job_id == "H1" and jobs[0].location_raw == "Dearborn, MI"


@pytest.mark.asyncio
@respx.mock
async def test_html_detail_json_ld_fallback():
    """A schema.org JobPosting JSON-LD block (id attribute before type=, matching
    Astemo's exact tag shape) should backfill posted_at/employment_type without
    overriding a description that description_selector already found, and should supply
    the description too when description_selector finds nothing."""
    list_url = "https://jobs.example/search"
    respx.get(list_url).mock(
        return_value=httpx.Response(200, text=(FIXTURES / "html/jobs.html").read_text())
    )
    detail_url = "https://jobs.example/job/H1"
    ld_json = (
        '{"@context":"https://schema.org","@type":"JobPosting","datePosted":"2026-05-29",'
        '"employmentType":"FULL_TIME","description":"Fallback description"}'
    )

    company_with_selector = CompanyConfig(
        key="astemo",
        company="Astemo",
        adapter="html_paginated",
        config={
            "list_url": list_url,
            "card_selector": ".job",
            "title_selector": ".title",
            "link_selector": ".title",
            "location_selector": ".location",
            "description_selector": ".real-description",
        },
    )
    html_with_selector = (
        '<div class="real-description">Real description</div>'
        f'<script id="js-job-posting" type="application/ld+json">{ld_json}</script>'
    )
    respx.get(detail_url).mock(return_value=httpx.Response(200, text=html_with_selector))
    async with httpx.AsyncClient() as client:
        adapter = HtmlPaginatedAdapter(company_with_selector, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert detail.description == "Real description"
    assert detail.extras == {"@context": "https://schema.org", "@type": "JobPosting",
                             "datePosted": "2026-05-29", "employmentType": "FULL_TIME"}
    assert detail.posted_at == parse_flexible_date("2026-05-29")
    assert detail.employment_type == "FULL_TIME"

    company_without_selector = CompanyConfig(
        key="astemo2",
        company="Astemo",
        adapter="html_paginated",
        config={
            "list_url": list_url,
            "card_selector": ".job",
            "title_selector": ".title",
            "link_selector": ".title",
            "location_selector": ".location",
        },
    )
    html_without_selector = f'<script id="js-job-posting" type="application/ld+json">{ld_json}</script>'
    respx.get(detail_url).mock(return_value=httpx.Response(200, text=html_without_selector))
    async with httpx.AsyncClient() as client:
        adapter = HtmlPaginatedAdapter(company_without_selector, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert detail.description == "Fallback description"
    assert detail.posted_at == parse_flexible_date("2026-05-29")


@pytest.mark.asyncio
@respx.mock
async def test_html_posted_at_selector():
    url = "https://jobs.example/search"
    html = (
        "<table><tr class='job data-row' data-job-id='H1'>"
        "<td class='title'><a class='title' href='/job/H1'>Senior Systems Engineer</a></td>"
        "<td class='location'><span>Dearborn, MI</span></td>"
        "<td class='colDate'><span class='jobDate'>Aug 10, 2026</span></td>"
        "</tr></table>"
    )
    respx.get(url).mock(return_value=httpx.Response(200, text=html))
    company = CompanyConfig(
        key="paccar",
        company="PACCAR",
        adapter="html_paginated",
        config={
            "list_url": url,
            "card_selector": "tr.job",
            "title_selector": "a.title",
            "link_selector": "a.title",
            "location_selector": "td.location span",
            "posted_at_selector": "td.colDate span.jobDate",
        },
    )
    async with httpx.AsyncClient() as client:
        jobs = await HtmlPaginatedAdapter(
            company, client, CollectionConfig(max_retries=0)
        ).fetch_summaries()
    assert jobs[0].posted_at is not None and jobs[0].posted_at.year == 2026
    assert jobs[0].posted_at.month == 8 and jobs[0].posted_at.day == 10


def _card(job_id: str) -> str:
    return (
        f'<article class="job" data-job-id="{job_id}">'
        f'<a class="title" href="/job/{job_id}">Role {job_id}</a>'
        f'<span class="location">Detroit, MI</span></article>'
    )


@pytest.mark.asyncio
@respx.mock
async def test_html_multi_index_liferay_publication_date():
    """HRI's Liferay DDM detail pages carry no JSON-LD; posted_at should instead be
    backfilled from the inline `JobOfferData.publicationDate` JS-object literal used to
    populate the application-confirmation email."""
    index_url = "https://usa.honda-ri.com/associate-positions"
    respx.get(index_url).mock(
        return_value=httpx.Response(
            200,
            text=(
                '<div class="b-job-item">'
                '<a class="b-button" href="https://usa.honda-ri.com/-/flight-test-team-lead">Apply</a>'
                '<div class="b-job-item__title"><h3>Flight Test Team Lead</h3></div>'
                '<div class="b-job-item__location">Los Angeles County, CA</div>'
                "</div>"
            ),
        )
    )
    detail_url = "https://usa.honda-ri.com/-/flight-test-team-lead"
    respx.get(detail_url).mock(
        return_value=httpx.Response(
            200,
            text=(
                '<article class="journal-content-article">Real description</article>'
                "<script>var JobOfferData = {id: \"P25F15\", name: \"Flight Test Team "
                'Lead", publicationDate: "Jun 24, 2026 6:42:50 AM"};</script>'
            ),
        )
    )
    company = CompanyConfig(
        key="hri",
        company="Honda Research Institute USA",
        adapter="html_multi_index",
        config={
            "index_urls": [index_url],
            "card_selector": ".b-job-item",
            "link_selector": "a.b-button",
            "title_selector": ".b-job-item__title h3",
            "location_selector": ".b-job-item__location",
            "description_selector": ".journal-content-article",
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = HtmlMultiIndexAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert detail.description == "Real description"
    assert detail.posted_at is not None
    assert detail.posted_at.date().isoformat() == "2026-06-24"


@pytest.mark.asyncio
@respx.mock
async def test_html_multi_index_fetches_urls_without_mutating_shared_config():
    """Regression test: fetch_summaries used to fetch each index_url by temporarily
    overwriting company.config["list_url"] in place and restoring it afterward — if a
    later index raised mid-loop, the shared CompanyConfig was left mutated to whichever
    URL was in flight, since the restore line was never reached. It now passes each
    index_url through as a call argument instead of mutating shared config, so a failing
    index can never corrupt it, with nothing to restore."""
    first_url = "https://careers.example/index-a"
    second_url = "https://careers.example/index-b"
    original_list_url = "https://careers.example/original"
    respx.get(first_url).mock(
        return_value=httpx.Response(
            200,
            text=(
                '<div class="job"><a href="https://careers.example/job/1">Engineer</a></div>'
            ),
        )
    )
    respx.get(second_url).mock(return_value=httpx.Response(500))

    company = CompanyConfig(
        key="multi",
        company="Multi",
        adapter="html_multi_index",
        config={
            "list_url": original_list_url,
            "index_urls": [first_url, second_url],
            "card_selector": ".job",
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = HtmlMultiIndexAdapter(company, client, CollectionConfig(max_retries=0))
        with pytest.raises(httpx.HTTPStatusError):
            await adapter.fetch_summaries()
    assert company.config["list_url"] == original_list_url


def _adp_job(req_id: str) -> dict:
    return {
        "reqId": req_id,
        "jobTitle": f"Role {req_id}",
        "publishedJobTitle": f"Role {req_id}",
        "jobDescription": "<p>Build cars.</p>",
        "jobQualifications": "<p>5 years experience.</p>",
        "postingDate": "2026-08-18T17:50:33Z",
        "requisitionLocations": [
            {
                "address": {
                    "cityName": "Auburn Hills",
                    "countrySubdivisionLevel1": {"longName": "Michigan"},
                    "country": {"longName": "United States"},
                }
            }
        ],
    }


@pytest.mark.asyncio
@respx.mock
async def test_adp_recruiting_token_handshake_and_pagination():
    """The Angular front end never renders content server-side; it fetches a public,
    unauthenticated myJobsToken from the career-site endpoint and replays it as a
    myjobstoken header on the paginated job-requisitions listing call."""
    domain = "teststellantis"
    respx.get(f"https://myjobs.adp.com/public/staffing/v1/career-site/{domain}").mock(
        return_value=httpx.Response(200, json={"myJobsToken": "test-token-123"})
    )

    def _respond(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("myjobstoken") == "test-token-123"
        if "%24skip=0" in str(request.url) or "$skip=0" in str(request.url):
            return httpx.Response(
                200, json={"count": 3, "jobRequisitions": [_adp_job("1"), _adp_job("2")]}
            )
        return httpx.Response(200, json={"count": 3, "jobRequisitions": [_adp_job("3")]})

    respx.get(url__regex=r"https://my\.adp\.com/.*apply-custom-filters.*").mock(
        side_effect=_respond
    )
    company = CompanyConfig(
        key="stellantis",
        company="Stellantis",
        adapter="adp_recruiting",
        config={"career_site_domain": domain, "page_size": 2},
    )
    async with httpx.AsyncClient() as client:
        adapter = AdpRecruitingAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert [job.job_id for job in jobs] == ["1", "2", "3"]
    assert jobs[0].url == "https://myjobs.adp.com/teststellantis/cx/job-details?reqId=1"
    assert jobs[0].location_raw == "Auburn Hills, Michigan, United States"
    assert jobs[0].posted_at is not None
    assert "Build cars." in detail.description
    assert "5 years experience." in detail.description
    # the listing item's other fields are kept for jobs.extras; the long description fields are not duplicated
    assert jobs[0].raw["reqId"] == "1" and "jobDescription" not in jobs[0].raw and jobs[0].raw["description"]


@pytest.mark.asyncio
@respx.mock
async def test_adp_recruiting_stops_pagination_once_stale():
    """This listing is confirmed sorted newest-first; once a page's oldest item is
    already past the recency cutoff, every later page is guaranteed older still — the
    adapter must stop there instead of walking the rest of the catalog."""
    domain = "teststellantis"
    respx.get(f"https://myjobs.adp.com/public/staffing/v1/career-site/{domain}").mock(
        return_value=httpx.Response(200, json={"myJobsToken": "test-token-123"})
    )
    now = datetime.now(UTC)
    recent = _adp_job("recent-1")
    recent["postingDate"] = (now - timedelta(days=2)).isoformat().replace("+00:00", "Z")
    stale = _adp_job("stale-1")
    stale["postingDate"] = (now - timedelta(days=45)).isoformat().replace("+00:00", "Z")
    requested_skips: list[str] = []

    def _respond(request: httpx.Request) -> httpx.Response:
        skip = request.url.params.get("$skip")
        requested_skips.append(skip)
        if skip == "0":
            return httpx.Response(200, json={"count": 100, "jobRequisitions": [recent]})
        if skip == "1":
            return httpx.Response(200, json={"count": 100, "jobRequisitions": [stale]})
        raise AssertionError(f"should not have paginated past the stale page (skip={skip})")

    respx.get(url__regex=r"https://my\.adp\.com/.*apply-custom-filters.*").mock(
        side_effect=_respond
    )
    company = CompanyConfig(
        key="stellantis",
        company="Stellantis",
        adapter="adp_recruiting",
        config={"career_site_domain": domain, "page_size": 1},
    )
    async with httpx.AsyncClient() as client:
        adapter = AdpRecruitingAdapter(
            company, client, CollectionConfig(max_retries=0), max_posting_age_days=30
        )
        jobs = await adapter.fetch_summaries()
    assert [job.job_id for job in jobs] == ["recent-1", "stale-1"]
    assert requested_skips == ["0", "1"]


def _hydration_html(data: dict) -> str:
    return (
        f'<html><script>window.__staticRouterHydrationData = '
        f"JSON.parse({json.dumps(json.dumps(data))});</script></html>"
    )


@pytest.mark.asyncio
@respx.mock
async def test_apple_hydration_json_pagination_and_query_merge():
    """jobs.apple.com's list_url already carries its own "location=..." query string;
    httpx's params= replaces rather than merges a URL's existing query, so the adapter
    must merge "page" into it manually or silently lose the location filter."""
    search_data = {
        "loaderData": {
            "search": {
                "totalRecords": 1,
                "searchResults": [
                    {
                        "reqId": "200672640-3760",
                        "postingTitle": "Robotics Prototyping Engineer",
                        "transformedPostingTitle": "robotics-prototyping-engineer",
                        "postDateInGMT": "2026-07-17T16:51:18.167Z",
                        "jobSummary": "Short summary.",
                        "locations": [
                            {"name": "Santa Clara", "stateProvince": "", "countryName": "United States of America"}
                        ],
                    }
                ],
            }
        }
    }
    list_url = "https://jobs.apple.com/en-us/search?location=united-states-USA"

    def _respond(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("location") == "united-states-USA"
        assert request.url.params.get("page") == "1"
        return httpx.Response(200, text=_hydration_html(search_data))

    respx.get(url__regex=r"https://jobs\.apple\.com/en-us/search.*").mock(side_effect=_respond)
    detail_data = {
        "loaderData": {
            "jobDetails": {
                "jobsData": {
                    "description": "Full description.",
                    "postDateInGMT": "2026-07-17T16:51:18.167+00:00",
                    "locations": [
                        {"city": "Santa Clara", "stateProvince": "California", "countryName": "United States"}
                    ],
                }
            }
        }
    }
    detail_url = "https://jobs.apple.com/en-us/details/200672640-3760/robotics-prototyping-engineer"
    respx.get(detail_url).mock(return_value=httpx.Response(200, text=_hydration_html(detail_data)))

    company = CompanyConfig(
        key="apple",
        company="Apple",
        adapter="apple",
        config={"list_url": list_url, "page_size": 20},
    )
    async with httpx.AsyncClient() as client:
        adapter = AppleAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert jobs[0].job_id == "200672640-3760"
    assert jobs[0].posted_at.date().isoformat() == "2026-07-17"
    assert jobs[0].url == detail_url
    assert detail.description == "Full description."
    assert detail.state == "California"


def _apple_result(req_id: str, posted_at: datetime) -> dict:
    return {
        "reqId": req_id,
        "postingTitle": f"Role {req_id}",
        "transformedPostingTitle": f"role-{req_id}",
        "postDateInGMT": posted_at.isoformat().replace("+00:00", "Z"),
        "jobSummary": "Short summary.",
        "locations": [{"name": "Cupertino", "stateProvince": "", "countryName": "United States"}],
    }


@pytest.mark.asyncio
@respx.mock
async def test_apple_stops_pagination_once_stale():
    """Apple's default listing order is confirmed sorted newest-first; once a batch's
    oldest item is already past the recency cutoff, later pages are guaranteed older
    still — the adapter must stop fetching further batches rather than walking the
    whole ~230-page catalog."""
    now = datetime.now(UTC)
    pages = {
        1: {"totalRecords": 60, "searchResults": [_apple_result("p1", now - timedelta(days=2))]},
        2: {"totalRecords": 60, "searchResults": [_apple_result("p2", now - timedelta(days=45))]},
    }
    requested_pages: list[str] = []

    def _respond(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page")
        requested_pages.append(page)
        if int(page) not in pages:
            raise AssertionError(f"should not have paginated past the stale page (page={page})")
        return httpx.Response(
            200,
            text=_hydration_html({"loaderData": {"search": pages[int(page)]}}),
        )

    respx.get(url__regex=r"https://jobs\.apple\.com/en-us/search.*").mock(side_effect=_respond)
    company = CompanyConfig(
        key="apple",
        company="Apple",
        adapter="apple",
        config={
            "list_url": "https://jobs.apple.com/en-us/search?location=united-states-USA",
            "page_size": 20,
            "max_concurrent_pages": 1,
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = AppleAdapter(
            company, client, CollectionConfig(max_retries=0), max_posting_age_days=30
        )
        jobs = await adapter.fetch_summaries()
    assert [job.job_id for job in jobs] == ["p1", "p2"]
    assert requested_pages == ["1", "2"]


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("search", [{"totalRecords": 0, "searchResults": []}, {"searchResults": []}])
async def test_apple_empty_first_page_fails_loudly(search):
    """A US-scoped Apple search is never legitimately empty. An empty first page (observed
    live: a transient empty response) must raise rather than return [] and be recorded as a
    healthy zero-job source."""
    respx.get(url__regex=r"https://jobs\.apple\.com/en-us/search.*").mock(
        return_value=httpx.Response(
            200, text=_hydration_html({"loaderData": {"search": search}})
        )
    )
    company = CompanyConfig(
        key="apple",
        company="Apple",
        adapter="apple",
        config={"list_url": "https://jobs.apple.com/en-us/search?location=united-states-USA"},
    )
    async with httpx.AsyncClient() as client:
        adapter = AppleAdapter(company, client, CollectionConfig(max_retries=0))
        with pytest.raises(SchemaError, match="no results"):
            await adapter.fetch_summaries()


@pytest.mark.asyncio
@respx.mock
async def test_page_number_parameter_pagination():
    base = "https://jobs.example/search"
    page1 = f"<main>{''.join(_card(f'P{i}') for i in range(2))}</main>"
    page2 = f"<main>{_card('P2')}</main>"

    def _respond(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, text=page2)
        return httpx.Response(200, text=page1)

    respx.get(url__regex=r".*").mock(side_effect=_respond)
    company = CompanyConfig(
        key="test",
        company="Test",
        adapter="html_paginated",
        config={
            "list_url": base,
            "card_selector": ".job",
            "title_selector": ".title",
            "link_selector": ".title",
            "location_selector": ".location",
            "page_number_parameter": "page",
            "page_size": 2,
        },
    )
    async with httpx.AsyncClient() as client:
        jobs = await HtmlPaginatedAdapter(
            company, client, CollectionConfig(max_retries=0)
        ).fetch_summaries()
    assert [job.job_id for job in jobs] == ["P0", "P1", "P2"]


@pytest.mark.asyncio
@respx.mock
async def test_eightfold_fixed_page_size_pagination_and_detail_fetch():
    """Eightfold's pcsx API ignores every page-size override tried (num/limit/size/
    pageSize/per_page) and always returns a server-fixed page size, so fetch_summaries
    must paginate by whatever length it actually got back, not a configured page_size,
    stopping once `start` reaches `data.count`."""
    list_url = "https://careers.example/api/pcsx/search"
    detail_url = "https://careers.example/api/pcsx/position_details"

    def _respond(request: httpx.Request) -> httpx.Response:
        start = request.url.params.get("start")
        if start == "2":
            return httpx.Response(
                200,
                json={"data": {"count": 3, "positions": [
                    {
                        "id": "3",
                        "name": "Staff Engineer",
                        "positionUrl": "/careers/job/3",
                        "standardizedLocations": ["Austin, TX, US"],
                        "department": "Engineering",
                        "postedTs": 1786121028,
                    }
                ]}},
            )
        return httpx.Response(
            200,
            json={"data": {"count": 3, "positions": [
                {
                    "id": "1",
                    "name": "ADAS Engineer",
                    "positionUrl": "/careers/job/1",
                    "standardizedLocations": ["Moline, IL, US", "Waterloo, IA, US"],
                    "department": "Engineering",
                    "postedTs": 1786121028,
                },
                {
                    "id": "2",
                    "name": "Robotics Engineer",
                    "positionUrl": "/careers/job/2",
                    "standardizedLocations": ["Ames, IA, US"],
                    "department": "Engineering",
                    "postedTs": 1786121028,
                },
            ]}},
        )

    respx.get(url__regex=r".*pcsx/search.*").mock(side_effect=_respond)
    respx.get(url__regex=r".*pcsx/position_details.*").mock(
        return_value=httpx.Response(
            200, json={"data": {"jobDescription": "Build autonomous systems."}}
        )
    )
    company = CompanyConfig(
        key="deere",
        company="Deere & Company",
        adapter="eightfold",
        config={
            "list_url": list_url,
            "detail_url": detail_url,
            "public_base_url": "https://careers.example",
            "params": {"domain": "example.com", "location": "united states"},
            "detail_params": {"domain": "example.com"},
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = EightfoldAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert [job.job_id for job in jobs] == ["1", "2", "3"]
    assert jobs[0].url == "https://careers.example/careers/job/1"
    assert jobs[0].location_raw == "Moline, IL, US / Waterloo, IA, US"
    assert jobs[0].posted_at.year == 2026
    assert detail.description == "Build autonomous systems."


@pytest.mark.asyncio
@respx.mock
async def test_bosch_pagination_and_refnumber_detail_lookup():
    """Confirmed live against bosch-i3-caas-api.e-spirit.cloud: get_jobs paginates by a
    1-indexed `page` param and reports its total under
    _embedded.rh:result[0].meta[0].count; the listing payload carries no description, so
    fetch_detail re-queries the same collection filtered by refNumber and must
    concatenate all four jobAd.sections fields, not just the first."""
    list_url = "https://caas.example/get_jobs"
    detail_url = "https://caas.example/jobs.content"

    def _page(items: list[dict], total: int) -> dict:
        return {
            "_embedded": {"rh:result": [{"meta": [{"count": total}], "data": items}]}
        }

    def _respond(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer test-key"
        page = request.url.params.get("page")
        if page == "1":
            return httpx.Response(
                200,
                json=_page(
                    [
                        {
                            "_id": "REF1",
                            "refNumber": "REF1",
                            "name": "Autonomous Systems Engineer",
                            "jobUrl": "REF1-autonomous-systems-engineer",
                            "releasedDate": "2026-08-01T00:00:00.000Z",
                            "location": {"city": "Sunnyvale", "workLocation": "Sunnyvale, CA"},
                            "country": {"valueLabel": "United States"},
                            "function": {"label": "Engineering"},
                            "working_hours": {"valueLabel": "Full-time"},
                            "work_mode": "on-site",
                        }
                    ],
                    total=2,
                ),
            )
        return httpx.Response(
            200,
            json=_page(
                [
                    {
                        "_id": "REF2",
                        "refNumber": "REF2",
                        "name": "Quality Engineer",
                        "jobUrl": "REF2-quality-engineer",
                        "releasedDate": "2026-08-02T00:00:00.000Z",
                        "location": {"city": "Fort Lauderdale", "workLocation": "Fort Lauderdale, FL"},
                        "country": {"valueLabel": "United States"},
                    }
                ],
                total=2,
            ),
        )

    respx.get(url__regex=r"https://caas\.example/get_jobs.*").mock(side_effect=_respond)
    respx.get(url__regex=r"https://caas\.example/jobs\.content.*").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "jobAd": {
                        "sections": {
                            "jobDescription": {"text": "Build ADAS."},
                            "qualifications": {"text": "5+ years."},
                        }
                    }
                }
            ],
        )
    )
    company = CompanyConfig(
        key="bosch",
        company="Bosch",
        adapter="bosch",
        config={
            "list_url": list_url,
            "detail_url": detail_url,
            "detail_base_url": "https://jobs.bosch.example/en/job/",
            "api_key": "test-key",
            "pagesize": 1,
            "fields": {
                "id": "refNumber",
                "title": "name",
                "url": "jobUrl",
                "location": "location.workLocation",
                "city": "location.city",
                "country": "country.valueLabel",
                "department": "function.label",
                "employment_type": "working_hours.valueLabel",
                "posted_at": "releasedDate",
                "work_arrangement": "work_mode",
            },
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = BoschAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert [job.job_id for job in jobs] == ["REF1", "REF2"]
    assert jobs[0].url == "https://jobs.bosch.example/en/job/REF1-autonomous-systems-engineer"
    assert jobs[0].work_arrangement == WorkArrangement.ONSITE
    assert detail.description == "Build ADAS.\n\n5+ years."


@pytest.mark.asyncio
@respx.mock
async def test_successfactors_rmk_v2_pagination_and_label_matched_detail():
    """Confirmed live against jobs.bmwgroup.com: the search widget POSTs a JSON body
    paginated by a 0-indexed pageNumber field, and the plain-HTML detail page repeats the
    same value CSS class (.rtltextaligneligible) for title/date/location/description
    alike — fetch_detail must match by the adjacent .joblayouttoken-label text
    ("Job Description:"), not position or a bare class selector."""
    list_url = "https://rmk.example/services/recruiting/v1/jobs"

    def _respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["pageNumber"] == 0:
            return httpx.Response(
                200,
                json={
                    "totalJobs": 2,
                    "jobSearchResult": [
                        {
                            "response": {
                                "id": "111",
                                "unifiedStandardTitle": "Manufacturing Engineer",
                                "urlTitle": "Manufacturing-Engineer",
                                "jobLocationShort": ["Spartanburg, SC, USA, "],
                                "unifiedStandardStart": "7/31/26",
                            }
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "totalJobs": 2,
                "jobSearchResult": [
                    {
                        "response": {
                            "id": "222",
                            "unifiedStandardTitle": "Data Analyst",
                            "urlTitle": "Data-Analyst",
                            "jobLocationShort": ["Spartanburg, SC, USA, "],
                            "unifiedStandardStart": "8/1/26",
                        }
                    }
                ],
            },
        )

    respx.post(list_url).mock(side_effect=_respond)
    detail_html = """
    <div class="joblayouttoken"><span class="joblayouttoken-label">Job Title: </span>
      <span class="rtltextaligneligible">Manufacturing Engineer</span></div>
    <div class="joblayouttoken"><span class="joblayouttoken-label">Posting Start Date: </span>
      <span class="rtltextaligneligible">7/31/26</span></div>
    <div class="joblayouttoken"><span class="joblayouttoken-label">Job Description: </span>
      <span class="rtltextaligneligible">Build vehicles.</span></div>
    """
    respx.get(url__regex=r"https://rmk\.example/job/.*").mock(
        return_value=httpx.Response(200, text=detail_html)
    )
    company = CompanyConfig(
        key="bmw",
        company="BMW Group",
        adapter="successfactors_rmk_v2",
        config={
            "list_url": list_url,
            "detail_base_url": "https://rmk.example/job/",
            "locale": "en_US",
            "location_filter": "United States",
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = SuccessFactorsRmkV2Adapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert [job.job_id for job in jobs] == ["111", "222"]
    assert jobs[0].url == "https://rmk.example/job/Manufacturing-Engineer/111-en_US"
    assert jobs[0].posted_at.strftime("%Y-%m-%d") == "2026-07-31"
    assert detail.description == "Build vehicles."


@pytest.mark.asyncio
@respx.mock
async def test_successfactors_rmk_v2_configurable_date_format_for_en_gb_tenant():
    """Danfoss only serves the en_GB locale, so unifiedStandardStart is "D/M/YYYY"
    ("23/09/2026"); the default "M/D/YY" parse would return None, not a wrong date."""
    list_url = "https://rmk.example/services/recruiting/v1/jobs"
    respx.post(list_url).mock(
        return_value=httpx.Response(
            200,
            json={
                "totalJobs": 1,
                "jobSearchResult": [
                    {
                        "response": {
                            "id": "51543",
                            "unifiedStandardTitle": "Engineer, Product",
                            "urlTitle": "Engineer%2C-Product",
                            "jobLocationShort": ["Cleveland, OH, USA    "],
                            "unifiedStandardStart": "23/09/2026",
                        }
                    }
                ],
            },
        )
    )
    company = CompanyConfig(
        key="danfoss",
        company="Danfoss",
        adapter="successfactors_rmk_v2",
        config={
            "list_url": list_url,
            "detail_base_url": "https://rmk.example/job/",
            "locale": "en_GB",
            "location_filter": "United States",
            "date_format": "%d/%m/%Y",
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = SuccessFactorsRmkV2Adapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
    assert jobs[0].posted_at.strftime("%Y-%m-%d") == "2026-09-23"
    assert jobs[0].url == "https://rmk.example/job/Engineer%2C-Product/51543-en_GB"


_PAYLOCITY_LISTING_HTML = """<html><body><script>
    window.pageData = {"Departments":["All Departments"],"Jobs":[{"JobId":42,"JobTitle":"Program Manager (Hybrid)","LocationName":"Plant A","ShouldDisplayLocation":true,"PublishedDate":"2026-09-10T15:30:11-05:00","Description":"Truncated preview...","IsInternal":false,"HiringDepartment":null,"JobLocation":{"LocationId":1,"ModuleId":99,"Name":"Plant A","Address":"1 Main St","City":"Plymouth","State":"MI","Zip":"48170","Country":"USA","County":null},"IsRemote":true,"IndeedRemoteType":1}],"ModuleId":"99","ModuleTitle":"Acme - Plymouth"};
</script></body></html>"""


@pytest.mark.asyncio
@respx.mock
async def test_paylocity_listing_parses_embedded_page_data():
    """The entire job list is embedded server-side as a `window.pageData = {...};` JS
    object literal, not a separate JSON API — regression: the non-greedy brace regex
    must still find the true outer boundary despite the nested JobLocation object, and
    structured City/State/Country must flow onto the summary directly (not just
    location_raw) so evaluate_location gets high-confidence structured fields."""
    list_url = "https://recruiting.example/recruiting/jobs/All/guid/Acme-Plymouth"
    respx.get(list_url).mock(return_value=httpx.Response(200, text=_PAYLOCITY_LISTING_HTML))
    company = CompanyConfig(
        key="acme",
        company="Acme",
        adapter="paylocity",
        config={"list_url": list_url},
    )
    async with httpx.AsyncClient() as client:
        jobs = await PaylocityAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.job_id == "42"
    assert job.title == "Program Manager (Hybrid)"
    assert job.url == "https://recruiting.paylocity.com/Recruiting/Jobs/Details/42"
    assert job.city == "Plymouth"
    assert job.state == "MI"
    assert job.country == "USA"
    assert job.posted_at.strftime("%Y-%m-%d") == "2026-09-10"


_PAYLOCITY_DETAIL_HTML = """<html><body>
<script type="application/ld+json">{"@type":"JobPosting","description":"Stale JSON-LD description.","datePosted":"2026-09-11T20:30:22-05:00"}</script>
<div class="job-listing-header">Job Type</div>
<div>Full-time</div>
<div class="job-listing-header">Description</div>
<div><p>Real description.</p></div>
<div class="job-listing-header">Requirements</div>
<div data-bind="html: Job.Requirements"><p>Real requirements.</p></div>
</body></html>"""


@pytest.mark.asyncio
@respx.mock
async def test_paylocity_detail_matches_by_label_not_json_ld():
    """The detail page's JobPosting JSON-LD block is confirmed live to be silently
    absent on some jobs (no listing-level city/state), so fetch_detail must not depend
    on it — this fixture deliberately includes a JSON-LD block with different content
    to prove the label-matched Description/Requirements divs win, and that posted_at is
    never set from JSON-LD's datePosted (confirmed live to run a fixed ~5h after the
    listing's own PublishedDate, not the true post time)."""
    job_url = "https://recruiting.example/Recruiting/Jobs/Details/42"
    respx.get(job_url).mock(return_value=httpx.Response(200, text=_PAYLOCITY_DETAIL_HTML))
    company = CompanyConfig(key="acme", company="Acme", adapter="paylocity", config={})
    summary = JobSummary(
        source_key="acme", source_platform="paylocity", company="Acme", job_id="42",
        title="Program Manager", url=job_url,
    )
    async with httpx.AsyncClient() as client:
        detail = await PaylocityAdapter(company, client, CollectionConfig(max_retries=0)).fetch_detail(summary)
    assert "Real description." in detail.description
    assert "Real requirements." in detail.description
    assert "Stale JSON-LD" not in detail.description
    assert detail.employment_type == "Full-time"
    assert detail.posted_at is None


_ULTIPRO_BOARD = "https://recruiting.example/TEN1/JobBoard/guid-1"


def _ultipro_item(job_id, title, locations, posted="2026-09-11T18:40:20.073Z"):
    return {
        "Id": job_id, "Title": title, "JobCategoryName": "Engineering", "FullTime": True,
        "Locations": locations, "PostedDate": posted, "BriefDescription": "short",
    }


def _ultipro_loc(name, city=None, state=None, country="USA"):
    return {
        "LocalizedName": name,
        "Address": {
            "City": city,
            "State": {"Code": state, "Name": state} if state else None,
            "Country": {"Code": country, "Name": "United States"},
        },
    }


@pytest.mark.asyncio
@respx.mock
async def test_ultipro_listing_paginates_and_builds_locations():
    """Top/Skip pagination is followed until totalCount is reached; a site named
    something that isn't a place ("Blue Bird South") must not become location_raw when a
    structured city/state exists; a bare "Remote" (no city/state) keeps its name; a
    multi-location job gets no single city/state; and `url` is the browsable detail page."""
    route = respx.post(f"{_ULTIPRO_BOARD}/JobBoardView/LoadSearchResults")
    route.side_effect = [
        httpx.Response(200, json={"totalCount": 3, "opportunities": [
            _ultipro_item("a1", "Systems Engineer", [_ultipro_loc("Blue Bird South", "Fort Valley", "GA")]),
            _ultipro_item("a2", "Test Lead", [_ultipro_loc("Remote")]),
        ]}),
        httpx.Response(200, json={"totalCount": 3, "opportunities": [
            _ultipro_item("a3", "Buyer", [
                _ultipro_loc("Troy, MI", "Troy", "MI"), _ultipro_loc("Macon, GA", "Macon", "GA"),
            ]),
        ]}),
    ]
    company = CompanyConfig(
        key="acme", company="Acme", adapter="ultipro", config={"board_url": _ULTIPRO_BOARD + "/", "page_size": 2}
    )
    async with httpx.AsyncClient() as client:
        jobs = await UltiProAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert [j.job_id for j in jobs] == ["a1", "a2", "a3"]
    assert route.calls[1].request.content.decode().count('"Skip":2') == 1
    first, remote, multi = jobs
    assert first.location_raw == "Fort Valley, GA"
    assert (first.city, first.state, first.country) == ("Fort Valley", "GA", "USA")
    assert remote.location_raw == "Remote" and remote.city is None
    assert multi.location_raw == "Troy, MI; Macon, GA"
    assert multi.city is None and multi.state is None
    assert first.url == f"{_ULTIPRO_BOARD}/OpportunityDetail?opportunityId=a1"
    assert first.posted_at.strftime("%Y-%m-%d") == "2026-09-11"
    assert first.department == "Engineering" and first.employment_type == "Full-time"


@pytest.mark.asyncio
@respx.mock
async def test_ultipro_detail_reads_inline_opportunity_json():
    """The full description exists only inside the inline
    `new US.Opportunity.CandidateOpportunityDetail({...})` JS call on the detail page."""
    job_url = f"{_ULTIPRO_BOARD}/OpportunityDetail?opportunityId=a1"
    html = (
        "<script>var x = 1; opportunity = new US.Opportunity.CandidateOpportunityDetail("
        '{"Id":"a1","Description":"<p>Real {braces} description.</p>","Title":"T"}'
        "); more();</script>"
    )
    respx.get(job_url).mock(return_value=httpx.Response(200, text=html))
    company = CompanyConfig(key="acme", company="Acme", adapter="ultipro", config={"board_url": _ULTIPRO_BOARD})
    summary = JobSummary(
        source_key="acme", source_platform="ultipro", company="Acme", job_id="a1", title="T", url=job_url,
    )
    async with httpx.AsyncClient() as client:
        detail = await UltiProAdapter(company, client, CollectionConfig(max_retries=0)).fetch_detail(summary)
    assert detail.description == "<p>Real {braces} description.</p>"
    assert detail.posted_at is None


@pytest.mark.asyncio
@respx.mock
async def test_ultipro_detail_without_data_blob_fails_loudly():
    job_url = f"{_ULTIPRO_BOARD}/OpportunityDetail?opportunityId=a1"
    respx.get(job_url).mock(return_value=httpx.Response(200, text="<html>challenge</html>"))
    company = CompanyConfig(key="acme", company="Acme", adapter="ultipro", config={"board_url": _ULTIPRO_BOARD})
    summary = JobSummary(
        source_key="acme", source_platform="ultipro", company="Acme", job_id="a1", title="T", url=job_url,
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(SchemaError):
            await UltiProAdapter(company, client, CollectionConfig(max_retries=0)).fetch_detail(summary)


_BROSE_LIST_URL = "https://brose.example/de-en/technisch/joblist.json"
_BROSE_JOB_URL = "https://brose.example/de-en/career/job---system-engineer-9452.html"


def _brose_company():
    return CompanyConfig(
        key="brose", company="Brose", adapter="brose",
        config={
            "list_url": _BROSE_LIST_URL,
            "fields": {
                "id": "jobId", "title": "title", "url": "url", "location": "place.0",
                "country": "country", "department": "division.0", "employment_type": "mode",
            },
        },
    )


@pytest.mark.asyncio
@respx.mock
async def test_brose_listing_is_a_top_level_json_list():
    respx.get(_BROSE_LIST_URL).mock(return_value=httpx.Response(200, json=[{
        "title": "System Engineer", "url": _BROSE_JOB_URL, "place": ["Auburn Hills"],
        "country": "United States of America", "division": ["Automotive Engineering"],
        "mode": "Full-time", "jobId": "9452", "deleted": "",
    }]))
    async with httpx.AsyncClient() as client:
        jobs = await BroseAdapter(_brose_company(), client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert len(jobs) == 1
    job = jobs[0]
    assert (job.job_id, job.title, job.url) == ("9452", "System Engineer", _BROSE_JOB_URL)
    assert job.location_raw == "Auburn Hills" and job.country == "United States of America"
    assert job.department == "Automotive Engineering" and job.employment_type == "Full-time"
    assert job.posted_at is None


_BROSE_DETAIL_HTML = """<html><head><script type="application/ld+json">{
"@context": "http://schema.org/", "@type": "JobPosting", "title": "System Engineer",
"datePosted": "09-25-2026",
"description": "Intro line one.
Intro line two.",
"responsibilities": "
Build test benches.",
"qualifications": "
Bachelor degree. No visa sponsorship.",
"jobBenefits": "
Health insurance.",
"jobLocation": {"@type": "Place", "address": {"@type": "PostalAddress",
  "addressRegion": "Michigan", "addressCountry": "United States of America"}}
}</script></head><body></body></html>"""


@pytest.mark.asyncio
@respx.mock
async def test_brose_detail_reads_json_ld_with_raw_newlines():
    """Brose's JSON-LD pastes multi-line text straight into JSON strings (raw newlines), which
    strict json.loads rejects — the lenient fallback must still recover the block. Body is the
    concatenation of all four text fields; datePosted is month-first; region/country flow onto
    the detail for evaluate_location."""
    respx.get(_BROSE_JOB_URL).mock(return_value=httpx.Response(200, text=_BROSE_DETAIL_HTML))
    summary = JobSummary(
        source_key="brose", source_platform="brose", company="Brose", job_id="9452",
        title="System Engineer", url=_BROSE_JOB_URL,
    )
    async with httpx.AsyncClient() as client:
        detail = await BroseAdapter(_brose_company(), client, CollectionConfig(max_retries=0)).fetch_detail(summary)
    for text in ("Intro line one.", "Build test benches.", "No visa sponsorship.", "Health insurance."):
        assert text in detail.description
    assert detail.posted_at.strftime("%Y-%m-%d") == "2026-09-25"
    assert (detail.state, detail.country) == ("Michigan", "United States of America")


@pytest.mark.asyncio
@respx.mock
async def test_brose_detail_without_json_ld_fails_loudly():
    respx.get(_BROSE_JOB_URL).mock(return_value=httpx.Response(200, text="<html>nothing</html>"))
    summary = JobSummary(
        source_key="brose", source_platform="brose", company="Brose", job_id="9452",
        title="System Engineer", url=_BROSE_JOB_URL,
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(SchemaError):
            await BroseAdapter(_brose_company(), client, CollectionConfig(max_retries=0)).fetch_detail(summary)


def _avature_card(idx, job_id, title, location, posted):
    return f"""<article class="article article--result" id="article--{idx}">
<div class="article__header"><div class="article__header__text">
<h3 class="article__header__text__title"><a class="link" href="https://jobs.example/en_US/careers/JobDetail/{title.replace(' ', '-')}/{job_id}">{title}</a></h3>
<div class="article__header__text__subtitle">
<span class="list-item-location"><strong> Location:</strong> {location}</span>
<span class="list-item-posted"><strong> Date Posted:</strong> {posted}</span>
</div></div></div></article>"""


@pytest.mark.asyncio
@respx.mock
async def test_avature_cards_label_prefixed_location_and_date_with_joboffset_pagination():
    """Harman's Avature listing: label and value share one span (no value-only node), the date is
    "DD-Mon-YYYY", and pagination is a `jobOffset` row offset that stops on a short page."""
    base = "https://jobs.example/en_US/careers/SearchJobs/?listFilterMode=1&jobRecordsPerPage=2"
    respx.get(base, params={"jobOffset": "2"}).mock(
        return_value=httpx.Response(200, text=_avature_card(1, 3, "Buyer", "New York - USA - 19 West 44th St.", "22-Sep-2026"))
    )
    respx.get(base).mock(
        return_value=httpx.Response(
            200,
            text=_avature_card(1, 1, "Software Architect", "Bucharest - Bucharest, Romania", "15-Jul-2026")
            + _avature_card(2, 2, "Engineer", "Carlsbad – California, USA", "24-Sep-2026"),
        )
    )
    company = CompanyConfig(
        key="harman", company="Harman", adapter="html_paginated",
        config={
            "list_url": base,
            "card_selector": "article.article--result",
            "link_selector": ".article__header__text__title a",
            "title_selector": ".article__header__text__title a",
            "location_selector": ".list-item-location",
            "location_strip_prefix": "Location:",
            "posted_at_selector": ".list-item-posted",
            "page_parameter": "jobOffset",
            "page_size": 2,
        },
    )
    async with httpx.AsyncClient() as client:
        jobs = await HtmlPaginatedAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert [j.title for j in jobs] == ["Software Architect", "Engineer", "Buyer"]
    assert jobs[0].location_raw == "Bucharest - Bucharest, Romania"
    assert jobs[2].location_raw == "New York - USA - 19 West 44th St."
    assert [j.posted_at.strftime("%Y-%m-%d") for j in jobs] == ["2026-07-15", "2026-09-24", "2026-09-22"]


def _yc_page(props: dict) -> str:
    payload = json.dumps({"component": "jobs/public/pages/JobsV2Page", "props": props})
    escaped = payload.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
    return f'<html><body><div data-page="{escaped}"></div></body></html>'


@pytest.mark.asyncio
@respx.mock
async def test_ycombinator_sets_company_per_job_and_fetches_description():
    """workatastartup.com is a multi-employer aggregator: unlike every other adapter,
    `company` must come from each job's own `companyName`, not the fixed companies.yaml
    entry (which only labels the source as a whole)."""
    list_url = "https://www.workatastartup.com/jobs/l/designer"
    listing_props = {
        "totalJobsCount": 1,
        "jobs": [
            {
                "id": 65008,
                "title": "Staff Product Designer",
                "jobType": "Full-time",
                "location": "San Francisco, CA / Remote (US)",
                "roleType": "Product design",
                "companyName": "Ironclad",
                "applyUrl": "https://account.ycombinator.com/authenticate?...",
            }
        ],
    }
    respx.get(list_url, params={}).mock(return_value=httpx.Response(200, text=_yc_page(listing_props)))
    detail_url = "https://www.workatastartup.com/jobs/65008"
    detail_props = {
        "job": {
            "id": 65008,
            "title": "Staff Product Designer",
            "location": "San Francisco, CA / Remote (US)",
            "jobType": "Full-time",
            "sponsorsVisa": "Can sponsor a visa",
            "minExperience": "5+ years",
            "skills": ["Figma", "Design Systems"],
            "descriptionHtml": "<p>Design the future.</p>",
        }
    }
    respx.get(detail_url).mock(return_value=httpx.Response(200, text=_yc_page(detail_props)))

    company = CompanyConfig(
        key="ycombinator",
        company="Y Combinator (Work at a Startup)",
        adapter="ycombinator",
        config={"list_url": list_url, "max_pages": 1},
    )
    async with httpx.AsyncClient() as client:
        adapter = YCombinatorAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        assert len(jobs) == 1
        assert jobs[0].company == "Ironclad"
        assert jobs[0].job_id == "65008"
        assert jobs[0].url == detail_url
        assert jobs[0].location_raw == "San Francisco, CA / Remote (US)"
        detail = await adapter.fetch_detail(jobs[0])
    assert "Design the future." in detail.description
    assert "Figma" in detail.description
    assert "5+ years" in detail.description


@pytest.mark.asyncio
@respx.mock
async def test_html_paginated_rewrites_bare_city_state_zip_location_when_opted_in():
    """Nikon SLM's rexx board writes "Long Beach CA 90808" (no comma before the state), which
    location.py cannot read; `location_us_state_zip` rewrites only that shape to "City, ST, USA"."""
    html = (
        '<article class="joboffer_container"><a href="https://jobs.example/Engineer-j1.html">Engineer</a>'
        '<span class="job_standort">Long Beach CA 90808</span></article>'
        '<article class="joboffer_container"><a href="https://jobs.example/Tech-j2.html">Tech</a>'
        '<span class="job_standort">Michigan, USA</span></article>'
    )
    respx.get("https://jobs.example/job-offers.html").mock(return_value=httpx.Response(200, text=html))
    company = CompanyConfig(
        key="nikon_slm", company="Nikon SLM Solutions", adapter="html_paginated",
        config={
            "list_url": "https://jobs.example/job-offers.html",
            "card_selector": "article.joboffer_container",
            "link_selector": "a", "title_selector": "a",
            "location_selector": "span.job_standort",
            "location_us_state_zip": True,
        },
    )
    async with httpx.AsyncClient() as client:
        jobs = await HtmlPaginatedAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert [j.location_raw for j in jobs] == ["Long Beach, CA, USA", "Michigan, USA"]


@pytest.mark.asyncio
@respx.mock
async def test_apple_keeps_earlier_pages_when_a_later_batch_is_rate_limited():
    now = datetime.now(UTC)

    def _respond(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page"))
        if page == 1:
            data = {"totalRecords": 60, "searchResults": [_apple_result("p1", now - timedelta(days=1))]}
            return httpx.Response(200, text=_hydration_html({"loaderData": {"search": data}}))
        return httpx.Response(429, headers={"Retry-After": "60"})

    respx.get(url__regex=r"https://jobs\.apple\.com/en-us/search.*").mock(side_effect=_respond)
    company = CompanyConfig(
        key="apple", company="Apple", adapter="apple",
        config={
            "list_url": "https://jobs.apple.com/en-us/search?location=united-states-USA",
            "page_size": 20, "max_concurrent_pages": 1,
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = AppleAdapter(company, client, CollectionConfig(max_retries=0))
        with pytest.raises(RateLimitError):
            await adapter.fetch_summaries()
    assert [job.job_id for job in adapter.kept] == ["p1"]


CONVERTED_ADAPTERS = [
    "adp_recruiting", "bosch", "csod", "dayforce", "eightfold", "html_paginated",
    "icims_attract", "oracle_hcm", "paycom", "phenom", "smartrecruiters",
    "successfactors_rmk_v2", "ultipro", "workday",
]


@pytest.mark.parametrize("name", CONVERTED_ADAPTERS)
def test_paginating_adapter_registers_its_listing_for_salvage(name):
    source = (Path(adapters_pkg.__file__).parent / f"{name}.py").read_text()
    assert "self.begin_listing()" in source, f"{name} must register its accumulator"


@pytest.mark.asyncio
@respx.mock
async def test_plain_html_paginated_still_treats_an_empty_page_after_jobs_as_the_end():
    """Only stealth sources apply the strict empty-continuation rule; a plain adapter keeps
    the long-standing behavior (an empty page after some jobs is a graceful end)."""
    page1 = f"<main>{''.join(_card(f'P{i}') for i in range(2))}</main>"

    def _respond(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, text="<main></main>")
        return httpx.Response(200, text=page1)

    respx.get(url__regex=r".*").mock(side_effect=_respond)
    company = CompanyConfig(
        key="test", company="Test", adapter="html_paginated",
        config={
            "list_url": "https://jobs.example/search", "card_selector": ".job",
            "title_selector": ".title", "link_selector": ".title",
            "location_selector": ".location", "page_number_parameter": "page", "page_size": 2,
        },
    )
    async with httpx.AsyncClient() as client:
        jobs = await HtmlPaginatedAdapter(
            company, client, CollectionConfig(max_retries=0)
        ).fetch_summaries()
    assert [job.job_id for job in jobs] == ["P0", "P1"]


@pytest.mark.asyncio
@respx.mock
async def test_html_paginated_keeps_earlier_pages_when_a_later_page_is_rate_limited():
    page1 = f"<main>{''.join(_card(f'P{i}') for i in range(2))}</main>"

    def _respond(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(429, headers={"Retry-After": "60"})
        return httpx.Response(200, text=page1)

    respx.get(url__regex=r".*").mock(side_effect=_respond)
    company = CompanyConfig(
        key="test", company="Test", adapter="html_paginated",
        config={
            "list_url": "https://jobs.example/search", "card_selector": ".job",
            "title_selector": ".title", "link_selector": ".title",
            "location_selector": ".location", "page_number_parameter": "page", "page_size": 2,
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = HtmlPaginatedAdapter(company, client, CollectionConfig(max_retries=0))
        with pytest.raises(RateLimitError):
            await adapter.fetch_summaries()
    assert [job.job_id for job in adapter.kept] == ["P0", "P1"]


@pytest.mark.asyncio
@respx.mock
async def test_html_multi_index_keeps_the_indexes_it_finished_before_a_rate_limit():
    def _respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/b"):
            return httpx.Response(429)
        return httpx.Response(200, text=f"<main>{_card('A0')}</main>")

    respx.get(url__regex=r".*").mock(side_effect=_respond)
    company = CompanyConfig(
        key="test", company="Test", adapter="html_multi_index",
        config={
            "index_urls": ["https://jobs.example/a", "https://jobs.example/b"],
            "card_selector": ".job", "title_selector": ".title", "link_selector": ".title",
            "location_selector": ".location",
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = HtmlMultiIndexAdapter(company, client, CollectionConfig(max_retries=0))
        with pytest.raises(RateLimitError):
            await adapter.fetch_summaries()
    assert [job.job_id for job in adapter.kept] == ["A0"]


@pytest.mark.asyncio
@respx.mock
async def test_oracle_hcm_keeps_earlier_pages_when_a_later_page_is_rate_limited():
    base = "https://jobs.example/reqs?onlyData=true&finder=findReqs;offset=0"

    def _respond(request: httpx.Request) -> httpx.Response:
        if "offset=0" in str(request.url):
            return httpx.Response(200, json=_oracle_page(["1", "2"], total=4))
        return httpx.Response(429)

    respx.get(url__regex=r".*").mock(side_effect=_respond)
    company = CompanyConfig(
        key="ford", company="Ford", adapter="oracle_hcm",
        config={
            "paginate": True, "list_url": base,
            "items_path": "items.0.requisitionList", "total_path": "items.0.TotalJobsCount",
            "fields": {
                "id": "Id", "title": "Title", "url": "Id",
                "location": "PrimaryLocation", "posted_at": "PostedDate",
            },
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = OracleHcmAdapter(company, client, CollectionConfig(max_retries=0))
        with pytest.raises(RateLimitError):
            await adapter.fetch_summaries()
    assert [job.job_id for job in adapter.kept] == ["1", "2"]


def test_smartrecruiters_pay_from_custom_fields():
    """Intuitive posts pay only as structured customField entries, never in the text."""
    from job_hunter.adapters.smartrecruiters import pay_text_from_custom_fields
    from job_hunter.salary import evaluate_salary

    def field(label, value):
        return {"fieldLabel": label, "valueLabel": value}

    payload = {
        "customField": [
            field("Max. Salary Region 2", "208500 USD"),
            field("Max. Salary Region 1", "245300 USD"),
            field("Min. Salary Region 1", "170500 USD"),
            field("Min. Salary Region 2", "144900 USD"),
            field("Ways of Working", "Onsite - This job is fully onsite."),
        ]
    }
    text = pay_text_from_custom_fields(payload)
    assert "Region 1: $170,500 - $245,300 USD" in text
    assert "Region 2: $144,900 - $208,500 USD" in text
    decision = evaluate_salary(text)
    assert (decision.min_value, decision.max_value) == (144900.0, 245300.0)
    # one region -> just that range; non-USD, half a pair or min > max -> nothing, never a guess
    assert pay_text_from_custom_fields({"customField": payload["customField"][1:3]}) == (
        "Pay range: $170,500 - $245,300 USD."
    )
    assert pay_text_from_custom_fields({"customField": [field("Min. Salary Region 1", "1 EUR")]}) is None
    assert pay_text_from_custom_fields({"customField": [field("Min. Salary Region 1", "5 USD")]}) is None
    assert pay_text_from_custom_fields({}) is None


def _avature_page(titles: list[str]) -> str:
    cards = "".join(
        f'<article class="article--result"><h3 class="t"><a href="/job/{t}">{t}</a></h3></article>'
        for t in titles
    ) or (
        '<article class="article--result"><h3 class="t">No jobs found</h3></article>'
    )
    return f"<html><body>{cards}</body></html>"


@pytest.mark.asyncio
@respx.mock
async def test_html_empty_page_placeholder_ends_the_listing_when_jobs_exist():
    """Harman (Avature): a catalog that is an exact multiple of page_size is followed by a
    'No jobs found' placeholder inside the same card element — the end of the listing, not a
    broken card."""
    base = "https://jobs.example/search"
    respx.get(base, params={"off": "2"}).mock(return_value=httpx.Response(200, text=_avature_page([])))
    respx.get(base, params={"off": "0"}).mock(return_value=httpx.Response(200, text=_avature_page(["a", "b"])))
    respx.get(base).mock(return_value=httpx.Response(200, text=_avature_page(["a", "b"])))
    cfg = {
        "list_url": base, "card_selector": "article.article--result", "link_selector": ".t a",
        "title_selector": ".t a", "page_parameter": "off", "page_size": 2, "max_pages": 5,
        "empty_page_text": "No jobs found",
    }
    company = CompanyConfig(key="h", company="H", adapter="html_paginated", config=cfg)
    async with httpx.AsyncClient() as client:
        jobs = await HtmlPaginatedAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()
    assert [j.title for j in jobs] == ["a", "b"]


@pytest.mark.asyncio
@respx.mock
async def test_html_empty_page_placeholder_on_the_first_page_still_fails_loudly():
    base = "https://jobs.example/search"
    respx.get(base).mock(return_value=httpx.Response(200, text=_avature_page([])))
    cfg = {
        "list_url": base, "card_selector": "article.article--result", "link_selector": ".t a",
        "title_selector": ".t a", "empty_page_text": "No jobs found",
    }
    company = CompanyConfig(key="h", company="H", adapter="html_paginated", config=cfg)
    async with httpx.AsyncClient() as client:
        with pytest.raises(SchemaError):
            await HtmlPaginatedAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()


@pytest.mark.asyncio
@respx.mock
async def test_html_placeholder_without_the_setting_is_still_a_schema_error():
    """Opt-in only: no silent behavior change for any other source."""
    base = "https://jobs.example/search"
    respx.get(base).mock(return_value=httpx.Response(200, text=_avature_page(["a", "b"]) + _avature_page([])))
    company = CompanyConfig(key="h", company="H", adapter="html_paginated", config={
        "list_url": base, "card_selector": "article.article--result", "link_selector": ".t a",
        "title_selector": ".t a",
    })
    async with httpx.AsyncClient() as client:
        with pytest.raises(SchemaError):
            await HtmlPaginatedAdapter(company, client, CollectionConfig(max_retries=0)).fetch_summaries()


@pytest.mark.asyncio
@respx.mock
async def test_jobright_minisite_pages_by_offset_and_sets_company_per_job():
    """newgrad-jobs.com's jobright API pages by `position` offset and names each job's own
    employer; descriptions come from the listing, with no per-job request."""
    from job_hunter.adapters.jobright_minisite import JobrightMinisiteAdapter

    def item(job_id, title, company, posted_ms):
        return {
            "jobId": job_id, "postedAt": posted_ms,
            "properties": {"title": title, "company": company, "location": "Seattle, WA",
                           "salary": "$81000-$141700/yr", "workModel": "On Site",
                           "industry": ["Software"], "qualifications": "1. 1+ years of design experience"},
        }

    route = respx.post("https://jobright.ai/swan/mini-sites/list")
    route.side_effect = [
        httpx.Response(200, json={"success": True, "result": {"total": 2, "jobList": [
            item("aaa", "UX Designer I", "Acme Corp", 1791366472000)]}}),
        httpx.Response(200, json={"success": True, "result": {"total": 2, "jobList": [
            item('"bbb"', "Product Designer", "Globex", 1791280072000)]}}),
    ]
    company = CompanyConfig(
        key="newgrad_design", company="newgrad-jobs.com (Creatives and Design)",
        adapter="jobright_minisite", config={"category": "newgrad:us:creatives_design", "max_pages": 5},
    )
    async with httpx.AsyncClient() as client:
        adapter = JobrightMinisiteAdapter(company, client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(jobs[0])
    assert [j.company for j in jobs] == ["Acme Corp", "Globex"]
    assert [j.job_id for j in jobs] == ["aaa", "bbb"]
    assert jobs[0].url == "https://jobright.ai/jobs/info/aaa"
    assert jobs[0].posted_at.strftime("%Y-%m-%d") == "2026-10-07"
    assert [c.request.url.params["position"] for c in route.calls] == ["0", "50"]
    assert json.loads(route.calls[0].request.content) == {"category": "newgrad:us:creatives_design"}
    assert "1+ years of design experience" in detail.description
    assert "Salary: $81000-$141700/yr" in detail.description
    assert len(route.calls) == 2


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    ("end_date", "expected"),
    [("2026-12-20", "2026-12-20T23:59:59+00:00"), ("2026-12-20T15:30:00+00:00", "2026-12-20T15:30:00+00:00"), (None, None)],
)
async def test_workday_native_detail_reads_end_date_as_application_deadline(end_date, expected):
    """Valeo's Workday detail carries `endDate` ("End Date: December 20, 2026"). A date-only value is
    stored as the end of that day so it never displays as the evening before in US timezones."""
    list_url = "https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/jobs"
    respx.post(list_url).mock(return_value=httpx.Response(200, json={"total": 1, "jobPostings": [
        {"title": "R", "externalPath": "/job/C/R_JR-1", "jobId": "JR-1", "postedOn": "Posted Today"}]}))
    info = {"jobDescription": "d", "title": "R"}
    if end_date:
        info["endDate"] = end_date
    respx.get("https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/job/C/R_JR-1").mock(
        return_value=httpx.Response(200, json={"jobPostingInfo": info}))
    company = CompanyConfig(key="tenant", company="Tenant", adapter="workday", config={
        "workday_native": True, "list_url": list_url,
        "public_base_url": "https://tenant.wd1.myworkdayjobs.com/en-US/site/"})
    async with httpx.AsyncClient() as client:
        adapter = WorkdayAdapter(company, client, CollectionConfig(max_retries=0))
        detail = await adapter.fetch_detail((await adapter.fetch_summaries())[0])
    got = detail.application_deadline.isoformat() if detail.application_deadline else None
    assert got == expected
    assert "jobDescription" not in (detail.extras or {})


def _workday_facet_mock(list_url, families, *, fail_family=None):
    """Workday list endpoint: with no applied facet it returns every job plus the facet list; with
    `jobFamily: [id]` it returns only that family's jobs (as the real CXS endpoint does)."""
    jobs = {
        "fam-sys": [("Systems Role", "/job/A/Systems-Role_JR-1"), ("AV Sensing Role", "/job/A/AV_JR-2")],
        "fam-mfg": [("Plant Role", "/job/B/Plant_JR-3")],
    }

    def respond(request):
        body = json.loads(request.content)
        applied = (body.get("appliedFacets") or {}).get("jobFamily")
        if applied and applied[0] == fail_family:
            return httpx.Response(500)
        chosen = jobs[applied[0]] if applied else [j for js in jobs.values() for j in js]
        page = chosen[body["offset"] : body["offset"] + body["limit"]]
        return httpx.Response(200, json={
            "total": len(chosen),
            "facets": [{"facetParameter": "jobFamily", "values": [
                {"id": "fam-sys", "descriptor": "Systems Engineering", "count": 2},
                {"id": "fam-mfg", "descriptor": "Manufacturing", "count": 1}]}],
            "jobPostings": [{"title": t, "externalPath": p, "jobId": p.rsplit("_", 1)[1], "postedOn": "Posted Today"} for t, p in page],
        })

    respx.post(list_url).mock(side_effect=respond)


def _workday_dept_company(list_url, **extra):
    return CompanyConfig(key="tenant", company="Tenant", adapter="workday", config={
        "workday_native": True, "list_url": list_url, "page_size": 2,
        "public_base_url": "https://tenant.wd1.myworkdayjobs.com/en-US/site/", **extra})


@pytest.mark.asyncio
@respx.mock
async def test_workday_department_facet_maps_each_job_to_its_family_and_is_opt_in():
    list_url = "https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/jobs"
    _workday_facet_mock(list_url, None)
    async with httpx.AsyncClient() as client:
        on = WorkdayAdapter(_workday_dept_company(list_url, department_facet="jobFamily"), client, CollectionConfig(max_retries=0))
        jobs = await on.fetch_summaries()
        off = WorkdayAdapter(_workday_dept_company(list_url), client, CollectionConfig(max_retries=0))
        plain = await off.fetch_summaries()
    assert {j.title: j.department for j in jobs} == {
        "Systems Role": "Systems Engineering", "AV Sensing Role": "Systems Engineering", "Plant Role": "Manufacturing"}
    assert all(j.department is None for j in plain)  # off unless configured


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("facet,fail", [("jobFamily", "fam-mfg"), ("noSuchFacet", None)])
async def test_workday_department_facet_failure_never_fails_the_listing(facet, fail):
    list_url = "https://tenant.wd1.myworkdayjobs.com/wday/cxs/tenant/site/jobs"
    _workday_facet_mock(list_url, None, fail_family=fail)
    async with httpx.AsyncClient() as client:
        adapter = WorkdayAdapter(_workday_dept_company(list_url, department_facet=facet), client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
    assert len(jobs) == 3  # the listing itself is intact
    assert all(j.department is None for j in jobs)  # a failed pass applies nothing, never a partial map


@pytest.mark.asyncio
@respx.mock
async def test_apple_pay_footer_goes_to_extras_not_description():
    """Apple keeps the stated base-pay range in a "Pay & Benefits" posting footer, not in
    `description`. It must land in extras["pay_text"] (read by salary_source_text) and leave the
    description, hence content_hash, untouched."""
    from job_hunter.extras import salary_source_text
    from job_hunter.salary import evaluate_salary

    pay = (
        "<p>The base pay range for this role is between $150,400 and $277,600, and your base "
        "pay will depend on your skills.</p>"
    )
    detail_data = {
        "loaderData": {
            "jobDetails": {
                "jobsData": {
                    "description": "Full description.",
                    "postDateInGMT": "2026-07-17T16:51:18.167+00:00",
                    "locations": [
                        {"city": "Cupertino", "stateProvince": "California", "countryName": "United States"}
                    ],
                    "postingFooters": [
                        {"localizations": {"en_US": [{"name": "Pay & Benefits", "content": pay}]}},
                        {"localizations": {"en_US": [{"name": "EEO Statement", "content": "<p>EEO.</p>"}]}},
                    ],
                }
            }
        }
    }
    url = "https://jobs.apple.com/en-us/details/200694620-3749/hardware-system-validation-engineer"
    respx.get(url).mock(return_value=httpx.Response(200, text=_hydration_html(detail_data)))
    company = CompanyConfig(key="apple", company="Apple", adapter="apple", config={"list_url": "https://jobs.apple.com/en-us/search"})
    summary = JobSummary(
        source_key="apple", source_platform="apple", company="Apple", job_id="200694620-3749", title="X", url=url
    )
    async with httpx.AsyncClient() as client:
        detail = await AppleAdapter(company, client, CollectionConfig(max_retries=0)).fetch_detail(summary)
    assert detail.description == "Full description."
    assert "150,400" in detail.extras["pay_text"]
    assert "postingFooters" not in detail.extras
    assert evaluate_salary(detail.description).min_value is None
    decision = evaluate_salary(salary_source_text(detail.description, {"detail": detail.extras}))
    assert (decision.min_value, decision.max_value) == (150400.0, 277600.0)


@pytest.mark.asyncio
@respx.mock
async def test_oracle_hcm_pay_range_from_by_id_flex_field():
    """Opt-in `detail_by_id_url`: the finder=ById record carries a tenant's custom "Pay Range"
    flex field; it is stored as extras pay_text (with `$`) and parses as a salary."""
    by_id = {
        "items": [
            {
                "Id": "42",
                "ExternalDescriptionStr": "<p>Test the thing.</p>",
                "ExternalPostedEndDate": "2026-12-01T17:00:00+00:00",
                "requisitionFlexFields": [
                    {"Prompt": "Relocation Eligible?", "Value": "No"},
                    {"Prompt": "Pay Range", "Value": "100,000.00 - 150,000.00 USD ANNUAL"},
                ],
            }
        ]
    }
    route = respx.get(url__regex=r"https://jobs\.example/detail.*finder=ById.*").mock(
        return_value=httpx.Response(200, json=by_id)
    )
    company = CompanyConfig(
        key="acme",
        company="Acme",
        adapter="oracle_hcm",
        config={
            "list_url": "https://jobs.example/reqs",
            "detail_base_url": "https://jobs.example/old/",
            "detail_by_id_url": "https://jobs.example/detail?finder=ById;Id=%22{id}%22",
            "detail_description_path": ["ExternalDescriptionStr"],
            "detail_deadline_path": "ExternalPostedEndDate",
            "pay_flex_prompt": "Pay Range",
            "public_url_template": "https://jobs.example/job/{id}",
            "fields": {"id": "Id", "title": "Title", "url": "Id"},
        },
    )
    summary = JobSummary(
        source_key="acme",
        source_platform="oracle_hcm",
        company="Acme",
        job_id="42",
        title="Role",
        url="https://jobs.example/job/42",
        raw={"Id": "42", "Title": "Role"},
    )
    async with httpx.AsyncClient() as client:
        detail = await OracleHcmAdapter(company, client, CollectionConfig(max_retries=0)).fetch_detail(summary)
    assert route.called
    assert detail.extras["pay_text"] == "$100,000.00 - $150,000.00 USD ANNUAL"
    assert detail.application_deadline is not None
    result = evaluate_salary(detail.extras["pay_text"])
    assert (result.min_value, result.max_value) == (100000.0, 150000.0)


def _rippling_company() -> CompanyConfig:
    base = "https://api.example/board/acme/jobs"
    return CompanyConfig(
        key="acme_rippling",
        company="Acme Quantum",
        adapter="rippling",
        config={
            "list_url": base,
            "detail_url_template": base + "/{id}",
            "detail_description_path": ["description.role", "description.company"],
            "fields": {
                "id": "uuid",
                "title": "name",
                "url": "url",
                "location": "workLocation.label",
                "department": "department.label",
            },
        },
    )


@pytest.mark.asyncio
@respx.mock
async def test_rippling_merges_per_location_rows_and_reads_the_detail_record():
    """Rippling's flat list repeats a job once per work location and has no date or
    description; the per-job record carries `createdOn`, the split description, locations and
    structured pay. Two rows for one uuid must become one summary with both locations."""
    base = "https://api.example/board/acme/jobs"
    row = {"uuid": "u1", "name": "Staff PM [665]", "url": "https://ats.example/acme/jobs/u1"}
    respx.get(base).mock(
        return_value=httpx.Response(
            200,
            json=[
                {**row, "department": {"id": "R&D", "label": "R&D"}, "workLocation": {"label": "New Haven, CT"}},
                {**row, "department": {"id": "R&D", "label": "R&D"}, "workLocation": {"label": "Boca Raton, FL"}},
                {
                    "uuid": "u2",
                    "name": "Cryo Engineer",
                    "url": "https://ats.example/acme/jobs/u2",
                    "department": {"id": "R&D", "label": "R&D"},
                    "workLocation": {"label": "Burnaby, Canada"},
                },
            ],
        )
    )
    respx.get(base + "/u1").mock(
        return_value=httpx.Response(
            200,
            json={
                "uuid": "u1",
                "name": "Staff PM [665]",
                "description": {"role": "<p>Lead the QPU roadmap.</p>", "company": "<p>About Acme.</p>"},
                "workLocations": ["Hybrid (New Haven, CT, US)"],
                "department": {"name": "Product Management", "base_department": "R&D"},
                "employmentType": {"label": "SALARIED_FT", "id": "Salaried, full-time"},
                "createdOn": "2026-11-20T08:22:56.716000-08:00",
                "payRangeDetails": [
                    {"location": "New Haven, CT", "currency": "USD", "frequency": "YEAR", "rangeStart": 140000.0, "rangeEnd": 170000.0}
                ],
                "board": {"legalNotice": "x" * 5000},
                "activeJobApplication": {"basicQuestions": []},
            },
        )
    )
    async with httpx.AsyncClient() as client:
        adapter = RipplingAdapter(_rippling_company(), client, CollectionConfig(max_retries=0))
        jobs = await adapter.fetch_summaries()
        assert [job.job_id for job in jobs] == ["u1", "u2"]
        assert jobs[0].location_raw == "New Haven, CT; Boca Raton, FL"
        assert jobs[0].url == "https://ats.example/acme/jobs/u1"
        assert jobs[0].posted_at is None  # the list has no date; only the detail does
        detail = await adapter.fetch_detail(jobs[0])
    assert detail.description.index("QPU roadmap") < detail.description.index("About Acme")
    assert detail.posted_at is not None and detail.posted_at.year == 2026 and detail.posted_at.day == 20
    assert detail.department == "Product Management"
    assert detail.extras["employmentType"]["id"] == "Salaried, full-time"
    assert detail.location_raw == "Hybrid (New Haven, CT, US); New Haven, CT; Boca Raton, FL"
    assert detail.extras["pay_text"] == "Pay range: $140,000 - $170,000 a year."
    assert "board" not in detail.extras and "activeJobApplication" not in detail.extras
    evidence = evaluate_salary(detail.extras["pay_text"])
    assert (evidence.min_value, evidence.max_value) == (140000, 170000)


@pytest.mark.parametrize(
    ("ranges", "expected"),
    [
        ([], None),
        ([{"currency": "USD", "frequency": "HOUR", "rangeStart": 30, "rangeEnd": 40}], None),
        ([{"currency": "CAD", "frequency": "YEAR", "rangeStart": 100000, "rangeEnd": 120000}], None),
        ([{"currency": "USD", "frequency": "YEAR", "rangeStart": 120000, "rangeEnd": 100000}], None),
        ([{"currency": "USD", "frequency": "YEAR", "rangeStart": None, "rangeEnd": 100000}], None),
        (
            [
                {"location": "A", "currency": "USD", "frequency": "YEAR", "rangeStart": 100000, "rangeEnd": 120000},
                {"location": "B", "currency": "USD", "frequency": "YEAR", "rangeStart": 90000, "rangeEnd": 110000},
            ],
            "Pay range across locations: $90,000 - $120,000 a year (A: $100,000 - $120,000; B: $90,000 - $110,000).",
        ),
    ],
)
def test_rippling_pay_text_only_uses_yearly_usd_pairs(ranges, expected):
    assert pay_text_from_pay_ranges({"payRangeDetails": ranges}) == expected


@respx.mock
@pytest.mark.asyncio
async def test_icims_attract_pay_paths_keep_tag_pay_as_pay_text():
    def job(slug, low, high):
        data = {
            "slug": slug,
            "title": "Test Engineer",
            "description": "<p>Validate vehicles.</p>",
            "tags6": [low] if low else [],
            "tags7": [high] if high else [],
        }
        return {"data": data}

    respx.get("https://careers.example.com/api/jobs").mock(
        return_value=httpx.Response(
            200,
            json={
                "totalCount": 2,
                "jobs": [
                    job("1", "USD $84,800.00/Yr.", "USD $127,200.00/Yr."),
                    job("2", "USD $20.00/Hr.", None),
                ],
            },
        )
    )
    company = CompanyConfig(
        key="example",
        company="Example",
        adapter="icims_attract",
        config={
            "paginate": True,
            "list_url": "https://careers.example.com/api/jobs",
            "items_path": "jobs",
            "total_path": "totalCount",
            "listing_description_path": "data.description",
            "pay_paths": ["data.tags6.0", "data.tags7.0"],
            "fields": {"id": "data.slug", "title": "data.title", "url": "data.slug"},
        },
    )
    async with httpx.AsyncClient() as client:
        adapter = adapters_pkg.ADAPTERS["icims_attract"](company, client, CollectionConfig())
        with_range, single = await adapter.fetch_summaries()
        detail = await adapter.fetch_detail(with_range)
        single_detail = await adapter.fetch_detail(single)

    assert detail.description == "<p>Validate vehicles.</p>"
    salary = evaluate_salary(detail.extras["pay_text"])
    assert (salary.min_value, salary.max_value) == (84800, 127200)
    assert single_detail.extras is None  # one figure is not a range
