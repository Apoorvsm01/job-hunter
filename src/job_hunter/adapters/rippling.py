from __future__ import annotations

from ..extras import PAY_TEXT_KEY, compact_extras
from ..models import JobDetail, JobSummary
from ..normalizer import parse_flexible_date, stringify
from .base import SchemaError, nested
from .json_api import ConfigurableJsonAdapter, _concat_description

# Detail-record keys that are neither job facts nor worth keeping in `extras`: the description
# (stored separately), the application form definition and the board's branding/legal block
# (large, identical on every job, and the logo URL carries an expiring signature).
_EXTRAS_SKIP = ("description", "activeJobApplication", "board", "applicationConfirmationTemplate")


def pay_text_from_pay_ranges(payload: dict) -> str | None:
    """Rippling posts pay only as structured `payRangeDetails` ([{location, currency, frequency,
    rangeStart, rangeEnd}]), never in the description, so a text mine of the description finds
    nothing. Turns yearly USD ranges into a plain sentence the shared `salary.evaluate_salary`
    reads like any other posting. Only per-year USD pairs with start <= end are used, never a
    guess (an hourly or non-USD figure would read as an annual dollar one). With several pay
    locations the leading range spans all of them and each location is listed after it."""
    ranges = []
    for item in payload.get("payRangeDetails") or []:
        if not isinstance(item, dict):
            continue
        low, high = item.get("rangeStart"), item.get("rangeEnd")
        if (
            item.get("currency") != "USD"
            or item.get("frequency") != "YEAR"
            or isinstance(low, bool)
            or isinstance(high, bool)
            or not isinstance(low, (int, float))
            or not isinstance(high, (int, float))
            or not 0 < low <= high
        ):
            continue
        ranges.append((str(item.get("location") or "").strip(), low, high))
    if not ranges:
        return None
    if len(ranges) == 1:
        _, low, high = ranges[0]
        return f"Pay range: ${low:,.0f} - ${high:,.0f} a year."
    span = f"${min(r[1] for r in ranges):,.0f} - ${max(r[2] for r in ranges):,.0f}"
    per_location = "; ".join(
        f"{place or 'unspecified'}: ${low:,.0f} - ${high:,.0f}" for place, low, high in ranges
    )
    return f"Pay range across locations: {span} a year ({per_location})."


def _unique_parts(*groups: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for group in groups:
        for part in group:
            text = part.strip()
            if text and text.casefold() not in seen:
                seen.add(text.casefold())
                out.append(text)
    return out


class RipplingAdapter(ConfigurableJsonAdapter):
    """Rippling ATS (`ats.rippling.com/<slug>/jobs`) via its public, unauthenticated board API
    `api.rippling.com/platform/api/ats/v1/board/<slug>/jobs` — found behind D-Wave's careers
    link by reading the page's own `__NEXT_DATA__` (a Next.js front end whose paged v2 API
    repeats rows across pages, so the flat legacy list is the reliable one).

    Differences from the plain JSON kernel, each confirmed live against D-Wave's board:
    - The list repeats a job once per work location (47 rows for 37 jobs). Rows are merged by
      `uuid` and their location labels joined, so a job is one summary, not several.
    - The list carries no dates and no description. The per-job record
      (`.../jobs/<uuid>`) has `createdOn` (the posting date, stable), the description split
      across `description.role` and `description.company` (job-specific text first, then the
      employer boilerplate), `workLocations` and `department.name` (`employmentType` is kept in `extras`: the collector
      only reads employment type from the listing, which has none).
    - Pay lives only in structured `payRangeDetails` (see `pay_text_from_pay_ranges`).
    Because the list has no `posted_at`, every job's detail is fetched (no recency shortcut);
    that is ~40 small requests for a board this size."""

    async def fetch_summaries(self) -> list[JobSummary]:
        merged: dict[str, JobSummary] = {}
        locations: dict[str, list[str]] = {}
        for job in await super().fetch_summaries():
            if job.job_id not in merged:
                merged[job.job_id] = job
                locations[job.job_id] = []
            if job.location_raw:
                locations[job.job_id].append(job.location_raw)
        return [
            job.model_copy(update={"location_raw": "; ".join(_unique_parts(locations[job_id])) or None})
            for job_id, job in merged.items()
        ]

    async def fetch_detail(self, summary: JobSummary) -> JobDetail:
        cfg = self.company.config
        template = cfg.get("detail_url_template")
        if not template:
            raise SchemaError("detail_url_template is not configured")
        response = await self.request("GET", template.format(id=summary.job_id))
        payload = response.json()
        if not isinstance(payload, dict):
            raise SchemaError("Rippling job record was not an object")
        description = _concat_description(payload, cfg.get("detail_description_path", "description.role"))
        work_locations = payload.get("workLocations")
        detail_locations = [str(v) for v in work_locations if v] if isinstance(work_locations, list) else []
        location = "; ".join(
            _unique_parts(detail_locations, (summary.location_raw or "").split(";"))
        )
        extras = compact_extras(payload, skip_keys=_EXTRAS_SKIP)
        pay = pay_text_from_pay_ranges(payload)
        if pay:
            extras[PAY_TEXT_KEY] = pay
        return JobDetail(
            description=description,
            location_raw=location or None,
            department=stringify(nested(payload, "department.name")),
            posted_at=parse_flexible_date(payload.get("createdOn")),
            extras=extras or None,
        )
