# Job Hunter — Functionality Specification

Purpose of this document: a complete, accurate reference to what the repo actually does today,
for human onboarding and for quick loading into an LLM's context (this session or a future one)
without re-deriving behavior from source. `CLAUDE.md` is contributor guidance (conventions, "why"
narratives, working rules); this document is the system description itself — what exists, how it
behaves, and every configuration/schema surface. Where the two overlap, this document is the one
kept in sync with the code; `CLAUDE.md`'s narrative callouts are cross-referenced, not repeated.

Status: reflects the repo as of 2026-09-05, **after** the skill-split described in
`skill-split-plan.md` was implemented — four independently-invocable skills
(`job-scout`/`job-reviewer`/`job-radar`/`job-hunter` orchestrator), the `search_archive.py`
resolver, and `review_with_lm_studio.py --status`. Section 11 below reflects this current state.
This document also absorbed the operational/discovery detail that used to live in `README.md`
(per-source posted-date mechanisms and caveats, adapter-specific tradeoffs, measured performance
numbers, adapter config keys) — `README.md` was trimmed to setup/commands/skills/installation only
and now points here for everything else. Also reflects two later additions: the radar
click-feedback → safe-exclusion mechanism (`job_feedback` table, `soft_exclude_terms`/
`strong_relevance_terms`, `apply_radar_feedback.py`/`suggest_exclusions.py` — full design in
`docs/feedback-exclusion-plan.md`) and the profile-diff preview tool (`evaluate_prefilter`/
`PrefilterDecision`, `scripts/diff_profile.py` — full design in `docs/profile-diff-plan.md`).

---

## 1. Purpose and scope

Job Hunter is a manual, config-driven collector for employer career sites. Given a candidate
profile (or ad-hoc keywords), it:

1. Fetches current job listings from ~21 configured employer career sites.
2. Normalizes them into a common schema.
3. Applies a strict, deterministic U.S.-eligibility location filter.
4. Applies a deterministic title/department relevance prefilter and a recency filter.
5. Persists everything to SQLite (history, dedup, source health).
6. Emits a JSON candidate bundle.
7. Scores each candidate against a resume using a **local** LLM (LM Studio) — no cloud/agent
   tokens spent on scoring.
8. Renders results as a text summary and a standalone HTML "radar" report.

**Non-goals:** it does not schedule itself, does not apply to jobs, does not use cloud LLM tokens
for scoring, and does not add credential/session-based scraping workarounds. The one deliberate
exception to "plain HTTP only" is the `stealth_html` adapter (§5.3).

**Two deliberate, load-bearing working principles** govern tradeoffs throughout this pipeline —
both favor a cheap, visible correction later over an invisible, uncorrectable loss now:
- **Filtering must prefer false negatives over false positives** — an irrelevant job slipping
  through costs a little wasted review time and is easy to notice/fix; a relevant job silently
  filtered out costs the job itself, invisibly. See §7.3.
- **The assessment cache is keyed on the job's `content_hash` only, never on `resume_path`,
  model, or rubric** — a resume/model/rubric change never forces a blanket re-review; only a
  genuinely changed posting does. See §8.4.

---

## 2. Architecture overview

```mermaid
flowchart LR
    CLI["job-hunter CLI\n(cli.py)"] --> COL["Collector.search()\n(collector.py)"]
    COL --> ADP["per-company JobAdapter\n(adapters/*)"]
    ADP --> NORM["normalize\n(normalizer.py)"]
    NORM --> LOC["evaluate_location()\n(location.py)"]
    LOC --> SPON["evaluate_sponsorship()\n(sponsorship.py, informational only)"]
    SPON --> PRE["passes_prefilter() / passes_recency()\n(prefilter.py)"]
    PRE --> STORE[("SQLite\njobs / runs / source_health / assessments")]
    STORE --> RESULT["SearchResult JSON\n(models.py)"]

    RESULT --> REVIEW["scripts/review_with_lm_studio.py\n(local LLM via LM Studio, sequential)"]
    REVIEW --> STORE
    STORE --> RADAR["scripts/render_radar.py\n(HTML report)"]
    RESULT --> SKILL["job-scout/job-reviewer/job-radar skills\n(or the job-hunter orchestrator)\ncompiles + reports to user"]
    STORE --> SKILL
```

**Division of responsibility:** Python owns networking, normalization, persistence, health, and
location/recency/relevance filtering. Scoring against a resume is delegated to a local model via a
deterministic script, never to Python logic and never to cloud LLM tokens. The agent skill layer
owns only: invoking the right commands in order, and compiling/reporting already-computed results
to the user in natural language — it never re-derives a score or filtering decision itself.

---

## 3. Configuration

Three YAML files, each loaded and validated with pydantic models in `config.py`.

### 3.1 `config/settings.yaml` → `Settings`

| Field | Type / default | Meaning |
|---|---|---|
| `database_path` | `data/jobs.sqlite3` | SQLite file location |
| `collection.max_concurrent_sources` | int, default 3 | concurrent company fetches |
| `collection.max_concurrent_details` | int, default 8 | concurrent detail fetches *within* one source |
| `collection.max_connections` / `max_keepalive_connections` | 6 / 3 | httpx connection pool tuning |
| `collection.timeout_seconds` | 30 | per-request timeout |
| `collection.max_retries` | 3 | retry-with-backoff attempts (429/500/502/503/504 + network/timeout) |
| `search.country` | `"US"` (fixed) | eligibility target |
| `search.include_work_arrangements` | onsite/hybrid/remote/unknown | which arrangements are acceptable |
| `search.max_posting_age_days` | 30 | recency cutoff, see §7.4 |
| `recommendation.minimum_score` | 75 | default recommendation threshold (profile can override) |

### 3.2 `config/companies.yaml` → `CompaniesFile` (list of `CompanyConfig`)

Each entry: `key`, `company` (display name), `enabled`, `adapter` (one of §5.1's registered
names), optional `platform` label, an adapter-specific `config` dict, and `unsupported_reason`
(**required** by a model validator whenever `adapter: unsupported` — enforced, not a convention).
Keys must be unique (also enforced by a validator).

### 3.3 `config/candidate_profile.yaml` → `CandidateProfile`

| Field | Type / default | Meaning |
|---|---|---|
| `resume_path` | path or none | resume file read fresh at review time (see §8.4) |
| `target_domains` | list[str] | positive-match terms (domain-level, e.g. "ADAS") |
| `target_title_terms` | list[str] | positive-match terms (title-level, e.g. "Product Manager") |
| `exclude_title_terms` | list[str], default `["intern", "co-op"]` | hard exclude, title only |
| `exclude_terms` | list[str] | hard exclude, full description text |
| `soft_exclude_terms` | list[str], default `[]` | title+department-only exclude, overridden by `strong_relevance_terms` (see §7.3) |
| `strong_relevance_terms` | list[str], default `[]` | narrow override list for `soft_exclude_terms` — deliberately not `target_domains` (see §7.3) |
| `minimum_recommendation_score` | int, default 75 | threshold passed into the LLM prompt as `recommended` |
| `location` | dict | reserved for future location-preference config (unused by current filters beyond eligibility) |

Falls back to `candidate_profile.example.yaml` if the real file doesn't exist — every command that
loads a profile behaves this way, not just search.

### 3.4 Adapter config keys (the `config` dict inside a `companies.yaml` entry)

JSON adapters (`ConfigurableJsonAdapter` and its subclasses) accept: `list_url`, `method`,
optional `payload`/`params`; `items_path` (dot-separated path to the posting list); `fields`
(maps normalized names — `id`, `title`, `url`, `location`, `city`, `state`, `country`,
`department`, `employment_type`, `posted_at` — to response paths); `detail_base_url`,
`listing_description_path`, or `detail_description_path`; Oracle HCM's `paginate: true` +
`total_path` (§5.1); the opt-in `public_url_template` (§5.4); and the detail-record mappings below
(see §3.5 "Field mappings", the place to look when a mapped field stops arriving):
`detail_deadline_path` (→ `application_deadline`), `detail_department_path` (→ `department`),
`expect_detail_fields` / `expect_listing_fields` / `expect_detail_min_sample` (coverage warning), and Workday's
`department_facet` (§3.5).

HTML adapters accept: `list_url`, `card_selector`, `link_selector`, `title_selector`,
`location_selector`, `id_attribute`, `next_selector`, `page_parameter`/`page_size` (row-offset
pagination) or `page_number_parameter` (1-indexed page-number pagination), `posted_at_selector`
(parsed via `normalizer.parse_display_date`, e.g. `"Aug 10, 2026"`), `description_selector`.
`html_multi_index` additionally accepts `index_urls`. `stealth_html` accepts every
`html_paginated` key plus `wait_selector`.

Use `scripts/endpoint_probe.py` (or curl) during development to inspect a candidate endpoint
before writing config for it — never hand-invent an endpoint shape (§5.24).

### 3.5 Field mappings: what each source's payload feeds, and how a break shows up

Each adapter maps a few fields of its source's response onto the typed `Job` fields; everything
else is kept in `jobs.extras` (`extras.py`: `{"listing": ..., "detail": ...}`, empties and
description text dropped, strings > 2000 chars dropped with the key named in `_omitted_long`, ~20KB
cap) so a later mapping is a local read, not a re-fetch. One key is read back by code:
`extras["detail"]["pay_text"]` is pay wording a site keeps outside its description (Apple's `postingFooters`
"Pay & Benefits" entry); `extras.salary_source_text()` appends it to the description for `evaluate_salary`, in
both the collector and `reevaluate_salary()`. It lives in extras so `content_hash` (hence review caching) is
untouched; stored jobs gain it only on a detail refetch (`search --companies apple --refresh-details`, then
`reevaluate-salary`). Mappings that are *not* a plain listing field, and where the data comes from:

| Source | Typed field | Source field | Where | Notes |
|---|---|---|---|---|
| Ford (Oracle HCM) | `department` | `Category` (a coarse function, e.g. "PD Operations and Quality", "Manufacturing", "Enterprise Technology"; ~83% filled) | **detail** call only (`detail_department_path`) | The listing's `JobFunction`/`Category`/`JobFamily`/`ManagerLevel` are null on every item. `JobFunction` (finer, e.g. "Industrial and Occupational Ergonomics") is in `extras`. Feeds `prefilter` (positive gate and `soft_exclude_terms` read title + department), so it can change which jobs pass. |
| GM (Workday native) | `department` | listing facet `jobFamily` (55 values, e.g. "Systems Engineering", "Software Engineering") | **listing**, one extra pass (`department_facet`, `WorkdayAdapter._apply_department_facet`) | Workday never states a family on the job, only as a facet, so each facet value is queried once (~69 extra requests per GM run). Opt-in per source. Measured on the real prefilter: GM +18 gains / 0 losses; Nvidia +25/-16 (a family named "Program Manager" admits HR/Real Estate roles) and Caterpillar/Valeo (no genuine gain) are deliberately left off. A failed facet pass never fails the listing: departments stay empty and `expect_listing_fields: {department: 0.7}` raises a warning. |
| Ford (Oracle HCM) | `application_deadline` | `ExternalPostedEndDate` | **detail** call only (`detail_deadline_path`) | Midnight UTC, displayed in the viewer's timezone ("01/30/2027 7:00 PM" Eastern is 01/31 00:00Z). Display-only. |

How the collector handles detail-only fields: a field set by a fresh detail fetch is **kept from the
stored row** when a run skips the detail fetch (`collector.py`: department falls back to
`prior["department"]`, the deadline to `prior["application_deadline"]`), so only a *new or
refreshed* job ever changes it. Existing jobs get a value the first time their detail is refetched:
`job-hunter search --companies ford --refresh-details`.

**Source field audit (2026-11-15, from stored text plus one live read per source).** What each source states
for deadline / level / department, and what is wired (W) or still a suggestion (S):

| Source | Deadline | Level | Department |
|---|---|---|---|
| Ford (Oracle HCM) | W: detail `ExternalPostedEndDate` | W: `fordcareers.co/LL<n>` (~20%), `salary grade <n>` (~60%) in text | W: detail `Category` |
| Caterpillar, Nvidia, GM, Valeo (Workday native) | W: detail `endDate` (Valeo, Caterpillar carry one; the Nvidia job probed had none) | none in payload. Nvidia **states Level in its pay text**, `... USD for Level 4, and ... USD for Level 5` (1,015 of 2,298 jobs; top level: L5 472, L4 301, L6 107): rule-able (S, needs your threshold). GM: `This Level N role` (~13 jobs). Caterpillar: none ("Salary Grade 2/3" is training boilerplate; 54 titles end I/II/III). | none per job, but the listing has **facets** (`jobFamilyGroup`/`jobFamily`: Caterpillar 18, Nvidia 15, GM 22/55, Valeo 19). A per-facet query would map job to family: (S) |
| Honda (Phenom) | none found | `Career Level: N` in text (36 of 430), I/II titles | listing `department` (already mapped, 396 of 430) |
| PACCAR (SuccessFactors RMK) | none found | none | none (SuccessFactors page has no field) |
| Stellantis (ADP) | none | none | none: `organizationalUnits`, `workLocations`, `postingLocations` are empty on all 472 items |

Status of the audit's suggestions: (1) Workday family facets to department: **done for GM only** (table above; the measurement is why the rest are off); (2) Nvidia/GM level rules: **no rule yet** (needs thresholds); Nvidia's Levels are stored as `salary_tiers`
labels ("Level 4", "Level 5") and in the description; (3) **done**: `WorkdayAdapter.fetch_detail` appends Workday `additionalLocations` to the detail's `location_raw` (`; `-joined), so a non-U.S. primary site with a U.S. additional site is eligible (Hitachi: 20 jobs; none stay hidden, a job with no U.S. site anywhere stays ineligible). It applies to every Workday-native source, so re-run `search --companies <key> --refresh-details` for existing ones to apply it. Originally: Workday `additionalLocations` (Nvidia lists e.g.
`["US, TX, Austin", "US, Remote"]` while the listing says "4 Locations") is captured in `extras` from the next run, so a
later check can tell whether a non-US *primary* location is wrongly hiding US-eligible jobs (nothing changes until
then); (4) **done**: `salary.py` groups every range in one pay passage (<= 300 chars apart, same hourly/annual kind;
~24% of postings with pay, e.g. Nvidia per Level, Microsoft/Intuitive per region): `salary_min`/`salary_max` are the
smallest low and largest high, `salary_evidence` the overall span ("$184,000 - $356,500"), `salary_tiers` keeps each
range in its own wording, and the radar shows the span in the row (hover for the tiers) and a "Pay ranges" list in the
expanded dropdown. `job-hunter reevaluate-salary` backfills stored jobs locally from their descriptions.

**Knowing when a mapping breaks.** A company can declare `expect_detail_fields: {department: 0.5}`
(minimum filled fraction, per `JobDetail` field). After each run's detail fetches,
`health.detect_field_coverage` compares the fields' fill rate over the details fetched *this run*
(skipped when fewer than `expect_detail_min_sample`, default 10, were fetched, so a quiet day proves
nothing) and, on an otherwise clean run, downgrades the source to a **`warning`** with a message like
`Detail field coverage dropped: department filled for 3/120 fetched details (expected >= 50%)`.
Jobs are kept; as with a count-drop warning, `mark_missing` and the count baseline are skipped for
that run. It shows in `job-hunter source-status`, `source-test`, and the radar's Collection Issues.
To adjust: re-inspect the live payload (`scripts/endpoint_probe.py` / curl the detail URL), fix
`detail_department_path`, then refetch. If the field is legitimately sparse, lower the threshold
rather than removing the check. Ford's threshold is 0.5 against ~83% observed.

---

## 4. Data model (`models.py`)

```
JobSummary          — listing-page fields only (source_key, job_id, title, url, location_raw,
                       city/state/country, work_arrangement, department, employment_type,
                       posted_at, raw dict excluded from serialization)
JobDetail            — detail-page fields (description, salary_min/max/currency, overrides for
                       location/work_arrangement/department/employment_type/posted_at)
Job(JobSummary)      — the full record: us_eligible, location_confidence/evidence,
                       visa_sponsorship/sponsorship_evidence, description, salary fields,
                       first_seen_at/last_seen_at, content_hash, is_new, is_changed,
                       prior_assessment
Assessment           — source_key, job_id, company, title, url, content_hash, score (0-100),
                       recommended (bool), matches (2-4 strings), gaps (1-3 strings),
                       resume_path, assessed_at
SourceHealth          — source_key, company, status (ok/warning/failed/unsupported), job_count,
                       message, error_type, attempted_at, plus optional failure_kind
                       ("rate_limited"/"timeout"), http_status, retry_after_seconds
                       (absent in older archives; they load unchanged)
SearchSummary          — sources_attempted/succeeded/failed, jobs_observed, us_eligible,
                       prefilter_candidates, stale_excluded, partial_failure
SearchResult            — run (RunInfo), summary, source_health[], candidates: list[Job]
```

`content_hash` is the linchpin of caching everywhere in the system (§8.4): computed per job from
its normalized content, it's how `is_changed` is detected on upsert and how a stored `Assessment`
is judged still valid.

---

## 5. Adapters (`adapters/`)

### 5.1 Registered adapter types (`adapters/__init__.py`'s `ADAPTERS` dict)

| Adapter key | Class | Notes |
|---|---|---|
| `workday` | `WorkdayAdapter` | Workday CXS JSON API |
| `successfactors_rmk` | `SuccessFactorsRmkAdapter` | SAP SuccessFactors career-site JSON |
| `successfactors_rmk_v2` | `SuccessFactorsRmkV2Adapter` | same underlying SuccessFactors RMK ("Job2Web") platform, but the newer client-rendered web-component search widget: unauthenticated `POST .../services/recruiting/v1/jobs`, paginated by a body `pageNumber`, plus a plain-HTML detail page needing label-matched (not CSS-positional) parsing — see §5.12 |
| `lever` | `LeverAdapter` | Lever public JSON API |
| `rippling` | `RipplingAdapter` | Rippling ATS public board API (`api.rippling.com/platform/api/ats/v1/board/<slug>/jobs`) — subclasses `json_api.ConfigurableJsonAdapter` to merge the list's per-location duplicate rows and read date/description/pay from the per-job record — see §5.23 |
| `ashby` | `AshbyAdapter` | Ashby public posting API (`api.ashbyhq.com/posting-api/job-board/<org>`) — bare alias like `lever`, pure config, no bespoke code |
| `greenhouse` | `GreenhouseAdapter` | Greenhouse public Job Board API (`boards-api.greenhouse.io/v1/boards/<token>/jobs`) — subclasses `json_api.ConfigurableJsonAdapter` only to unescape its HTML-entity-double-encoded `content` field |
| `oracle_hcm` | `OracleHcmAdapter` | Oracle HCM REST, subclasses `json_api.ConfigurableJsonAdapter` with pagination (`config: {paginate: true, total_path: ...}`) |
| `phenom` | `PhenomAdapter` | Phenom People career-site JSON |
| `html_paginated` | `HtmlPaginatedAdapter` | generic CSS-selector-driven HTML pagination, always also checks schema.org JobPosting JSON-LD in `fetch_detail` |
| `html_multi_index` | `HtmlMultiIndexAdapter` | HRI-specific: adds a Liferay DDM `JobOfferData` inline-JS date fallback on top of `html_paginated`'s JSON-LD check |
| `discovered_api` | `DiscoveredApiAdapter` | generic config-driven JSON kernel for a hand-probed endpoint that doesn't fit another named platform |
| `stealth_html` | `StealthHtmlAdapter` | real headless browser (Scrapling `AsyncStealthySession`) — see §5.3, the one deliberate exception to plain HTTP |
| `adp_recruiting` | `AdpRecruitingAdapter` | ADP Recruiting Management two-call handshake (unauthenticated `myJobsToken` fetch replayed as a header on a paginated listing endpoint) |
| `apple` | `AppleAdapter` | parses `window.__staticRouterHydrationData` JSON embedded in jobs.apple.com's server-rendered React Router SPA HTML |
| `eightfold` | `EightfoldAdapter` | Eightfold "pcsx" public JSON API |
| `bosch` | `BoschAdapter` | subclasses `json_api.ConfigurableJsonAdapter` for a FirstSpirit CaaS content API needing a static public `Bearer` key, page-number pagination, and a refNumber-filtered second request for description — see §5.13 |
| `zf` | `ZfAdapter` | subclasses `html_paginated.HtmlPaginatedAdapter` for the classic SuccessFactors RMK listing table, adding only a `posted_at` override for a schema.org microdata date `html_paginated`'s JSON-LD-only fallback doesn't cover — see §5.14 |
| `csod` | `CsodAdapter` | Cornerstone OnDemand "Career Site Player" — a short-lived anonymous JWT embedded in the plain careersite page is replayed as a Bearer token on a public search API; detail comes from each job's own JSON-LD detail page — see §5.15 |
| `icims_attract` | `IcimsAttractAdapter` | subclasses `json_api.ConfigurableJsonAdapter` for iCIMS's "Attract" widget's own same-origin `/api/jobs`, adding ordinary `page`/`limit` pagination — see §5.16 |
| `dayforce` | `DayforceAdapter` | Ceridian Dayforce Candidate Portal — a public two-call CSRF handshake (`/api/auth/csrf` token+cookie replayed on the search POST), the same shape as `adp_recruiting` for an unrelated platform — see §5.17 |
| `smartrecruiters` | `SmartRecruitersAdapter` | subclasses `json_api.ConfigurableJsonAdapter` for SmartRecruiters' public Job Board API, adding ordinary offset/limit pagination (server caps at 100/page) — see §5.18 |
| `paycom` | `PaycomAdapter` | Paycom's "career-page" ATS widget — a short-lived anonymous bearer token embedded in the plain page HTML, replayed on a public search/detail API — see §5.19 |
| `paylocity` | `PaylocityAdapter` | Paylocity Recruiting's public job board — parses a `window.pageData` JS object literal embedded in the listing's own plain HTML for the whole job list at once, and label-matched `Description`/`Requirements` divs (not always-present JSON-LD) for detail — see §5.20 |
| `brose` | `BroseAdapter` | subclasses `json_api.ConfigurableJsonAdapter` for a static public `joblist.json` listing; overrides only `fetch_detail` to read each job page's JobPosting JSON-LD (lenient parse, month-first date) — see §5.22 |
| `ultipro` | `UltiProAdapter` | UKG Pro Recruiting (UltiPro) public job board — anonymous `POST .../JobBoardView/LoadSearchResults` with `Top`/`Skip` for the listing, an inline `CandidateOpportunityDetail({...})` JS call on each detail page for the full description — see §5.21 |
| `jobright_minisite` | `JobrightMinisiteAdapter` | multi-employer aggregator (newgrad-jobs.com tabs, served by jobright.ai minisites) — anonymous `POST jobright.ai/swan/mini-sites/list?position=N&count=50` with a `{"category": ...}` body; `company` set per job; listing-only (no per-job request: jobright's job pages rate-limit hard), description built from the listing's `qualifications`/salary/work-model fields |
| `unsupported` | `UnsupportedAdapter` | explicit "no viable path" marker; `unsupported_reason` required |

`json_api.ConfigurableJsonAdapter` (not directly registered, but the base several of the above
subclass) is a generic JSON-listing kernel driven entirely by `companies.yaml` config
(`list_url`, `items_path`, `fields` mapping, optional `public_url_template` for a
human-openable URL distinct from the scraping endpoint).

All adapters inherit `JobAdapter` (`adapters/base.py`), which supplies retry-with-backoff HTTP
(`request()`), and a default `healthcheck()`. Adapters implement `fetch_summaries()` (required)
and optionally `fetch_detail()`.

### 5.2 Currently configured companies (97, `config/companies.yaml`)

Live, current numbers: `uv run job-hunter source-status`. **Every row is deterministic Python —
none of it runs an LLM**; collection always executes as plain `asyncio`/httpx/selectolax(/Scrapling)
code, identically on every run. The only LLM involvement anywhere in the system is later and
separate: `job-reviewer` scoring the JSON output against a resume — it reads this data, it doesn't
produce it. Getting a *new* source working still takes one-time reverse-engineering (§5.24), but
that's a cost paid once per company, not per search.

| Key | Company | Adapter | Posted date | Tools used |
|---|---|---|---|---|
| honda | American Honda Motor Co. | phenom | Yes (`postedDate`/`datePosted`, exact — the two disagree, see §5.7) | httpx only — embedded SEO JSON + JSON-LD; real pagination params are `from`/`s`, not the commonly-guessed `start`/`num` |
| toyota | Toyota Motor North America | workday | Yes (`startDate`) | httpx only (Workday native JSON API) |
| gm | General Motors | workday | Yes (`postedOn`/`startDate`) | httpx only — public unauthenticated Workday CXS API, no bot protection; `stealth_html` was dropped entirely once this was found |
| kla | KLA Corporation | workday | Yes (`startDate` from detail; listing `postedOn` is relative text) | httpx only — public unauthenticated Workday CXS API (Workday-native site, no hidden backend) |
| ford | Ford Motor Company | oracle_hcm | Yes (`PostedDate`) | httpx only — Oracle HCM public REST, offset-paginated, ~824 jobs |
| stellantis | Stellantis | adp_recruiting | Yes (`postingDate`) | httpx only — ADP Recruiting Management public two-call handshake, ~1,006 requisitions (§5.10) |
| nissan | Nissan | workday | Yes (`startDate`) | httpx only (Workday) |
| volkswagen | Volkswagen Group of America | successfactors_rmk | Yes (`td.colDate span.jobDate`) | httpx + selectolax — the US-facet query already covers every brand on the shared Group site incl. the Belmont CA IECC (vwiecc.com is a Squarespace page linking here) and Audi San Jose roles; the "Company" facet (`optionsFacetsDD_facility`) is silently ignored, so no per-brand split |
| tesla | Tesla | **unsupported** | n/a | Akamai edge "Access Denied" — see §5.7 |
| paccar | PACCAR | successfactors_rmk | Yes (`td.colDate span.jobDate`) | httpx + selectolax |
| valeo | Valeo | workday | Yes (`startDate`) | httpx only |
| denso | DENSO | oracle_hcm | Yes (`PostedDate`) | httpx only |
| astemo | Astemo | stealth_html | Yes (JobPosting JSON-LD `datePosted`) | Scrapling stealth browser + selectolax — Cloudflare Turnstile, no unprotected backend found yet |
| hri | Honda Research Institute USA | html_multi_index | Yes — Liferay `JobOfferData` fallback (§5.5) | httpx + selectolax |
| tri | Toyota Research Institute | lever | Yes (`createdAt`) | httpx only (Lever public API) |
| mbrdna | Mercedes-Benz R&D North America | lever | Yes (`createdAt`) | httpx only |
| woven | Woven by Toyota | lever | Yes (`createdAt`) | httpx only — Next.js front end over the same public Lever API (§5.7) |
| zoox | Zoox | lever | Yes (`createdAt`) | httpx only — public Lever postings API (`api.lever.co/v0/postings/zoox`), structured `country` + `workplaceType` |
| hma | Hyundai Motor America | successfactors_rmk | Yes (`td.colDate span.jobDate`) | httpx + selectolax |
| apple | Apple | apple | Yes (`postDateInGMT`) | httpx only — React Router SSR JSON (§5.9) |
| google | Google | stealth_html | No | Scrapling stealth browser + selectolax — not bot-blocked, JS-only "boq-hiring" frontend with Closure-hashed CSS classes (fragile across a redesign) |
| waymo | Waymo | greenhouse | Yes — `content=true` inlines the full description, `first_published` is the posting date | Public Greenhouse job-board API (board token `waymo`), plain httpx; replaced the `stealth_html` card scrape on 2026-10-01 (see the Waymo bullet in §5.7) |
| hatci | Hyundai America Technical Center | successfactors_rmk | Yes (`td.colDate span.jobDate`) | httpx + selectolax |
| caterpillar | Caterpillar | workday | Yes (`startDate`) | httpx only — public unauthenticated Workday CXS API (~982 jobs), same fix as GM (`careers.caterpillar.com` is only the marketing front end); a first-time full-catalog `--refresh-details` run has been observed to hit 429s from Workday's shared host under this project's default detail-fetch concurrency — same known caveat GM's entry already carries, see §5.7 |
| nvidia | NVIDIA | workday | Yes (`startDate`) | httpx only — public unauthenticated Workday CXS API, ~2,000 jobs visible (real catalog ~2,697 per facet counts; this tenant's search hard-caps at 2,000, see §5.7); rate-limits reproducibly even on a normal (non-`--refresh-details`) run, worse than GM/Caterpillar — see §5.7 |
| deere | Deere & Company | eightfold | Yes (`postedTs`) | httpx only — Eightfold's public "pcsx" API (`/api/pcsx/search` + `/api/pcsx/position_details`), found by rendering the JS-only listing once and reading its real XHR calls, not guessed (§5.11); ~99 US jobs, no rate-limit issues observed at this catalog size |
| anthropic | Anthropic | greenhouse | Yes (`first_published`) | httpx only — Greenhouse public Job Board API, `?content=true` inlines every description in one request (592 jobs); first guess was Ashby (wrong — see §2/CLAUDE.md) |
| openai | OpenAI | ashby | Yes (`publishedAt`) | httpx only — Ashby public posting API, one request returns all 779 jobs with full `descriptionHtml` inline; front end (`openai.com/careers`) is Cloudflare-challenge-protected, backend is not |
| perplexity | Perplexity | ashby | Yes (`publishedAt`) | httpx only — same Ashby public posting API shape as openai, 112 jobs |
| cariad | CARIAD (Volkswagen) | successfactors_rmk | Yes (`td.colDate span.jobDate`) | httpx + selectolax — same jobs.volkswagen-group.com SuccessFactors RMK instance as the volkswagen entry, scoped via `q=CARIAD`; currently 0 US-eligible (all ~13 matches are in Germany) — see §5.7 |
| bosch | Bosch | bosch | Yes (`releasedDate`) | httpx only — FirstSpirit CaaS content API behind a static public `Bearer` key embedded in the page's own HTML, 396 US jobs (§5.13) |
| bmw | BMW Group | successfactors_rmk_v2 | Yes (`unifiedStandardStart`, "M/D/YY") | httpx only — same SuccessFactors RMK platform as volkswagen/cariad but a newer client-rendered widget over an unauthenticated POST JSON listing, 118 US jobs (§5.12) |
| wayve | Wayve | html_paginated | Yes (JobPosting JSON-LD `datePosted`) | httpx + selectolax — "First" ATS (firststage.co), plain server-rendered HTML, 163 jobs on one page; not on Greenhouse any more despite the tracked-companies snapshot (§5.7) |
| magna | Magna International | workday | Yes (`postedOn`/`startDate`) | httpx only — public unauthenticated Workday CXS API (1,379 jobs); front end is Workday's newer `myworkdaysite.com/recruiting/<tenant>/<site>` shape rather than the older `wdN.myworkdayjobs.com/<site>` one, native CXS host unaffected |
| aptiv | Aptiv | workday | Yes (`postedOn`/`startDate`) | httpx only — public unauthenticated Workday CXS API, already the native candidate-facing host (729 jobs) |
| stoneridge | Stoneridge | workday | Yes (`postedOn`/`startDate`) | httpx only — public unauthenticated Workday CXS API, already the native candidate-facing host (72 jobs) |
| autodesk | Autodesk | eightfold | Yes (`creationTs`; `postedTs` is re-stamped, so unused) | httpx only — public Eightfold pcsx API on jobs.autodesk.com (moved from Workday 2026-12), U.S. facet, 163 jobs |
| daimler_trucks | Daimler Truck North America | workday | Yes (`postedOn`/`startDate`) | httpx only — public unauthenticated Workday CXS API, already the native candidate-facing host (72 jobs) |
| slate | Slate Motors | workday | Yes (`postedOn`/`startDate`) | httpx only — public unauthenticated Workday CXS API (119 jobs); tenant slug `recar` is an unrelated legal-entity name, not a different company (confirmed via the sample job) |
| subaru | Subaru of America | oracle_hcm | Yes (`PostedDate`) | httpx only — same Oracle Fusion Recruiting Cloud platform as ford/denso, different tenant host/siteNumber (60 jobs) |
| scout_motors | Scout Motors | greenhouse | Yes (`first_published`) | httpx only — same Greenhouse public Job Board API shape as anthropic, `?content=true` inlines every description (233 jobs) |
| meta | Meta | **unsupported** | n/a | robots.txt explicitly prohibits automated collection without Facebook's written permission; job search only renders via an internal Comet/Relay GraphQL contract — see §5.7 |
| zf | ZF Friedrichshafen AG | zf | Yes (JobPosting microdata, Java `Date.toString()`) | httpx + selectolax — classic SuccessFactors RMK listing table (166 US jobs) reused from `html_paginated`, one bespoke `posted_at` override for a non-JSON-LD microdate; given `career5.successfactors.eu` listing URL was a dead end, real site found via the sample job's own host (§5.14) |
| ornl | Oak Ridge National Laboratory | zf | Yes (JobPosting microdata, Java `Date.toString()`) | httpx + selectolax — classic SuccessFactors RMK listing table (131 jobs, all U.S.) via the `zf` adapter's microdata `posted_at` override, config only; given `career-hcm20.ns2cloud.com` Career Site Builder listing URL was a dead end, real site found via the sample job's own host `jobs.ornl.gov` (§5.14) |
| benteler | BENTELER | zf | Yes (JobPosting microdata `datePosted`, Java `Date.toString()` format, detail page only) | httpx only — classic server-rendered RMK `tr.data-row` table at `/search/` (the given `/go/Professionals/...` is one category of it); `optionsFacetsDD_country=US` is a real facet (US 48 vs DE 61 of 127), `startrow` pagination 25/page; `zf` reused via config alone. Listing not confirmed newest-first, so no early-stop |
| schaeffler | Schaeffler | zf | Yes (JobPosting microdata `datePosted`, stable on re-fetch but clustered in the last month — same "republish" caveat as zf) | httpx + selectolax — classic server-rendered SuccessFactors RMK `/search/` page in its *tile* variant (`li.job-tile`, 100/page, city-only location), reusing the `zf` adapter via config; `optionsFacetsDD_country=US` verified exact (695 -> 226); the widget's `/services/recruiting/v1/jobs` API is CSRF-gated and robots.txt-disallowed, so not used; given Vitesco sample (req 42488) is not on this board |
| hella | Forvia Hella | csod | Yes (`postingEffectiveDate` / JobPosting JSON-LD `DatePosted`) | httpx only — Cornerstone OnDemand, a new platform family; a short-lived anonymous JWT embedded in the plain careersite page's own HTML is replayed as a Bearer token on a public search API (488 jobs, 33 US), full description from each job's own JSON-LD detail page (§5.15) |
| cnh | CNH Industrial | successfactors_rmk_v2 | Yes (`unifiedStandardStart`, "M/D/YY") | httpx only — same platform/API shape as bmw, reused via config; needed one shared-adapter addition (an `itemprop="description"` fallback) since CNH's detail page has no labeled `.joblayouttoken` for its description (173 US jobs; pagination confirmed non-deterministic run-to-run, see §5.7) |
| danfoss | Danfoss | successfactors_rmk_v2 | Yes (`unifiedStandardStart`, "D/M/YYYY" — en_GB is the only served locale, so config sets `date_format: "%d/%m/%Y"`) | httpx only — client-rendered "unified" RMK site (`/search/` has no job rows, also with `?unified=legacy`); same unauthenticated `POST .../services/recruiting/v1/jobs` and detail template as bmw/cnh, reused via config plus a new optional `date_format`. **Disclosed: the site's robots.txt has `Disallow: /services/`**, so the listing API is robots-disallowed (maintainer's explicit choice; the allowed alternative is `/sitemap.xml`, 684 job URLs, but it has no dates and needs a new adapter + ~684 GETs/run). `location: "United States"` is a real filter (623 -> 233), 10/page so `max_pages: 30`; pagination is non-deterministic run-to-run like cnh (two scans of 233 gave 206 and 180 unique ids; see §5.7) |
| vector | Vector Informatik | discovered_api | Yes (`datePosted`, matches the SF listing start date) | httpx only — join.vector.com is SF Job2Web but fully client-rendered; the page's own XHR hits an Azure Search index (`POST production.api.recruiting-solutions.org/search`) that returns the full description, dates and addresses in one call, authorised by a static public frontend key + `customerid` header (maintainer-approved; same category as Ashby/Bosch). Replaces the earlier SF `/services/` listing (robots-disallowed, no descriptions). 8 U.S. jobs (Detroit, Providence); location is city + country only. Needed a generic opt-in `headers` config in the json_api kernel |
|| faurecia | Forvia Faurecia | eightfold | Yes (`t_create`, confirmed monotonic — NOT `t_update`) | httpx only — same Eightfold platform as deere but an older API generation (flat response, snake_case fields, absolute detail URL, id-in-path detail fetch); `eightfold.py` generalized to auto-detect both shapes (111 US jobs) |
|| fanuc | FANUC America | adp_recruiting | Yes (`postingDate`) | httpx only — ADP Recruiting Management public two-call handshake, same adapter as stellantis; 43 requisitions, all in one `$top=100` call, confirmed sorted newest-first (early-stop viable) |
|| rivian | Rivian | icims_attract | Yes (`posted_date`, confirmed sorted newest-first) | httpx only — iCIMS "Attract" widget's own same-origin `/api/jobs`, found by rendering once and reading its XHR calls; full description inline, no detail fetch needed (738 jobs) |
| jtekt | JTEKT | dayforce | Yes (`postingStartTimestampUTC`, confirmed sorted newest-first) | httpx only — Ceridian Dayforce Candidate Portal, a public two-call CSRF handshake (`/api/auth/csrf` → token+cookie, replayed on the search POST), same shape as `adp_recruiting.py`; full description inline (46 jobs) |
| kubota | Kubota | dayforce | Yes (`postingStartTimestampUTC`, confirmed sorted newest-first) | httpx only — same Ceridian Dayforce Candidate Portal handshake as JTEKT (§5.17), config-only (`client_namespace: kubota`); full description inline (37 jobs, all US) |
| kubota_adp | Kubota (Georgia sites) | adp_recruiting | Yes (`postingDate`, confirmed sorted newest-first) | httpx only — ADP Recruiting Management public two-call handshake (`career_site_domain: kubotaexternal`), config-only; all 27 requisitions in one `$top=100` call, full description inline |
| kubota_engine | Kubota Engine America | html_paginated | **No** (no listing or detail date, no JSON-LD) | httpx only — SilkRoad OpenHire ePostings, plain server-rendered table (5 jobs, no pagination), job id hashed via `fallback_job_id`, description from `#jobDesciptionDiv`; never recency-filtered since `posted_at` is always empty |
| mathworks | MathWorks | **unsupported** | n/a | mechanism fully mapped (plain HTML, real `?page=N` pagination, JSON-LD detail) but MathWorks' Akamai bot-management deterministically 403s this project's own identifying User-Agent — see §5.7 |
| mazda | Mazda North American Operations | workday | Yes (`startDate`) | httpx only — public unauthenticated Workday CXS API served from the same `myworkdaysite.com` vanity host as the real candidate-facing page (only 6 jobs at onboarding time) |
| zipline | Zipline | greenhouse | Yes (`first_published`) | httpx only — same Greenhouse public Job Board API shape as anthropic/scout_motors, `?content=true` inlines every description (339 jobs); real board token is `flyzipline`, not the guessable `zipline` (404s) — found via the sample job page's own embedded (empty) `greenhouse-embed` div |
| latitude_ai | Latitude AI | greenhouse | Yes (`first_published`) | httpx only — same Greenhouse public Job Board API shape as anthropic/torc_robotics, `?content=true` inlines every description (41 jobs); lat.ai/careers is a shell over the `latitude` board (not `latitude-ai`); multi-site `location.name` strings ("Pittsburgh, PA, Palo Alto, CA, Detroit, MI") pass through as-is |
| harley_davidson | Harley-Davidson | successfactors_rmk | Yes (`td.colDate span.jobDate`, agrees with detail-page microdata `datePosted`) | httpx + selectolax — same server-rendered SuccessFactors RMK shape as volkswagen/paccar, `startrow` pagination verified real (86 jobs over 4 pages), unfiltered by country (3 non-U.S. rows excluded by `evaluate_location`); no early-stop (small catalog) |
| lucid_motors | Lucid Motors | greenhouse | Yes (`first_published`) | httpx only — same Greenhouse public Job Board API shape as anthropic/latitude_ai, `?content=true` inlines every description (426 jobs, ~92 non-U.S., mostly Saudi Arabia); board token is `lucidmotors`; `absolute_url` is already the human-facing lucidmotors.com page |
| volvo_cars | Volvo Cars | successfactors_rmk | Yes (`td.colDate span.jobDate`) | httpx + selectolax — same server-rendered SuccessFactors RMK shape as volkswagen/paccar/harley_davidson, but page size is 20 and `startrow` past the end wraps to page 1; uses the unfiltered listing (46 jobs, 9 U.S.-eligible via `location.py`) rather than the site's `location=US` facet, which works (46 -> 9) but would silently lose a mis-tagged U.S. job |
| cummins | Cummins | oracle_hcm | Yes (`PostedDate`; listing and detail agree for the sample) | httpx only — cummins.jobs is a front end over Oracle HCM (`fa-espx-saasfaprod1.fa.ocs.oraclecloud.com`, site `CX_1`), same public REST API as ford/denso; 1,124 jobs (~490 U.S.) paginated at limit=200; listing order is not date-sorted so no early-stop; `public_url_template` points at Oracle's candidate page |
| blue_bird | Blue Bird | ultipro | Yes (`PostedDate`; listing and detail agree to the millisecond) | httpx only — a new platform family, UKG Pro Recruiting (§5.21); anonymous POST search (`Top`/`Skip`) plus inline detail JSON, 36 jobs, structured per-job Address city/state/country |
| applied_intuition | Applied Intuition | ashby | Yes (`publishedAt`) | httpx only — same Ashby public posting API shape as openai/skydio, full `descriptionHtml` inline (307 jobs, 240 U.S.), structured `address.postalAddress` since the bare `location` is city-only; `workplaceType` is "OnSite" on every job so it is weak evidence; list not date-sorted |
| kodiak | Kodiak | greenhouse | Yes (`first_published`) | httpx only — same Greenhouse public Job Board API shape as anthropic/torc_robotics, `?content=true` inlines every description (68 jobs); free-text location strings with inconsistent state forms, plus a state-less "San Francisco Bay Area" that needed a `location.py` metro-area rule |
| aurora | Aurora | ashby | Yes (`publishedAt`) | httpx only — same Ashby public posting API shape as openai/skydio, 90 jobs with inline `descriptionHtml` and structured `address.postalAddress`; real board slug `aurora-operations-inc` found in the Nuxt runtime config, not the guessable `aurora` (404) |
| visteon | Visteon | unsupported | n/a | Darwinbox candidate-v2 SPA; the real listing call (`POST /ms/candidateapi/job/alljobs`, JSON with inline descriptions, 106 jobs) was seen once via a rendered page, but Cloudflare then 403s every `/ms/candidateapi/*` request for plain httpx, even after a ~5 min cooldown; unverified beyond that, revisit before considering `stealth_html` |
| brose | Brose | brose | Yes (JSON-LD `datePosted`, "MM-DD-YYYY"; varied across 11 sampled jobs, not verified stable across days) | httpx only — the `career2.successfactors.eu` link is a login-flow shell; the real source is brose.com's own static `/de-en/technisch/joblist.json` (103 jobs, 24 U.S.) found in the listing page's inline `$.ajax`, plus per-job JSON-LD for description/date/region (§5.22) |
| motional | Motional | greenhouse | Yes (`first_published`) | httpx only — motional.com/open-positions embeds the `motional` Greenhouse board (`greenhouse.io/embed/job_board/js?for=motional`); same public Job Board API shape as anthropic/kodiak, 72 jobs, `absolute_url` is the human page; multi-site "City, State, Country; ... ; Remote U.S." location strings |
| qualcomm | Qualcomm | eightfold | Yes (`postedTs`; differs from `creationTs`, so likely a re-post date; not verified stable across days) | httpx only — careers.qualcomm.com is Eightfold's newer pcsx front end (same public `/api/pcsx/search` + `position_details` as deere/microsoft); 1,994 global, 766-767 with `location=united states` (verified real filter; live run stored 767, all U.S.-eligible, ~750 with descriptions — one listed job's `position_details` 404s and is kept summary-level); fixed 10/page and it answers even a 2-3 request burst with 429, so it uses the base adapter's opt-in request pacing (3-4s) — a full crawl is slow by design; no early-stop |
| harman | Harman | html_paginated | Yes (`Date Posted: DD-Mon-YYYY` on each card, agrees with detail JSON-LD `datePosted`) | httpx + selectolax — Avature, but unlike molex a plain complete server-rendered SearchJobs listing (358 jobs, 18 pages of 20 via `jobOffset`, 76 U.S.-eligible); label-prefixed card text handled by `location_strip_prefix` and `parse_display_date`'s new label-strip/`DD-Mon-YYYY`; description scoped to the `description-separator` article; not date-sorted, no early-stop |
| mitsubishi_motors_na | Mitsubishi Motors North America | greenhouse | Yes (`first_published`) | httpx only — job-boards.greenhouse.io/mitsubishimotorsna is itself a standard Greenhouse board, same public Job Board API shape as anthropic/kodiak (token `mitsubishimotorsna`), `?content=true` inlines all 8 descriptions; free-text location strings ("Franklin, TN (Hybrid Position)", "South Florida - Remote"); no sample job was given, verified against the board's own listing; a multi-city string containing "Washington DC" records state WA (first state-name match) though eligibility is correct |
| skydio | Skydio | ashby | Yes (`publishedAt`) | httpx only — same Ashby public posting API shape as openai/perplexity, 132 jobs with full `descriptionHtml` inline |
| intuitive | Intuitive Surgical | smartrecruiters | Yes (`releasedDate`) | httpx only — public SmartRecruiters Job Board API behind an Akamai-blocked branded front end (careers.intuitive.com); a new platform family (§5.18), 677 jobs |
| jj | Johnson & Johnson | workday | Yes (`startDate`) | httpx only — public unauthenticated Workday CXS API behind an Akamai-blocked branded front end (careers.jnj.com), same fix as gm/caterpillar/magna (1,706 jobs); a first-time full-catalog `--refresh-details` run hit an isolated 429 on one job's detail fetch — non-fatal (`collector.py`'s per-job try/except keeps the summary and retries next run), source still completed `ok` |
| roche | Roche | workday | Yes (`startDate`) | httpx only — public unauthenticated Workday CXS API; the visible careers.roche.com is a Phenom site whose own eager-loaded JSON works fine unblocked but only exposes one category at a time, and every job's `applyUrl` pointed at Workday anyway (1,199 jobs, global catalog) |
| dematic | Dematic | workday | Yes (`startDate`) | httpx only — the given URL was already Workday's native candidate-facing host (KION Group's Supply Chain Solutions tenant, Dematic's parent brand) with no front-end skin to see through; public unauthenticated CXS API, 364 jobs across many "Dematic ..." legal entities |
| may_mobility | May Mobility | greenhouse | Yes (`first_published`) | httpx only — job-boards.greenhouse.io is already Greenhouse's own public host, no front end involved; same shape as anthropic/scout_motors (47 jobs) |
| formlabs | Formlabs | greenhouse | Yes (`first_published`) | httpx only — careers.formlabs.com is a Next.js front end that server-renders Greenhouse's own job data into `__NEXT_DATA__`, but it's a custom-domain Greenhouse board underneath (token `formlabs`); the standard public Job Board API works directly, no hydration parsing needed (206 jobs) |
| jlr | Jaguar Land Rover | successfactors_rmk | Yes (`span.jobDate`, day-first "D Mon YYYY") | httpx + selectolax — the given `career5.successfactors.eu` URL was zf's exact dead end again (a login-gated widget shell); real site is jaguarlandrovercareers.com, the classic SuccessFactors RMK table, but this tenant's own template has no `colDate` column at all (date only in a mobile-hidden block) and spells September "Sept" (4 letters) — the latter fixed centrally in `normalizer.py` (§5.5) |
| molex | Molex | html_paginated | No (no date field found anywhere) | httpx only — koch.avature.net is a shared multi-brand Koch Industries career portal; Avature's real search only executes via a client-side wizard (found by driving it once with Playwright), replayed over plain httpx as `?732=6322&...` (732=Company facet, 6322=Molex); ~1,200+ global jobs, capped at 6/page server-side regardless of requested page size (§5.19) |
| doordash | DoorDash | greenhouse | Yes (`first_published`) | httpx only — careersatdoordash.com is Cloudflare-challenge-protected, but its real Apply link (found by rendering the sample job once) points at Greenhouse board token `doordashusa` (not the guessable `doordash`, which 404s); 456 jobs |
| microsoft | Microsoft | eightfold | Yes (`postedTs`) | httpx only — apply.careers.microsoft.com is unprotected and runs the same Eightfold "pcsx" platform as deere (SuccessFactors as the underlying ATS per its own frontend config, reached through the same public API regardless); 1,162 US jobs, fixed 10/page |
| uber | Uber | oracle_hcm | Yes (`PostedDate`) | httpx only — jobs.uber.com is a third-party recruitment-marketing CDN front end; its real Apply link (found by rendering the sample job once) points at a public unauthenticated Oracle Fusion Recruiting Cloud tenant (`iaziqy.fa.ocs.oraclecloud.com`, site UberCareers), same platform as ford/denso/subaru (546 jobs, 200/page cap, not date-sorted) |
| isuzu | Isuzu Commercial Truck of America | paycom | Yes (JSON-LD `googleJobJson.datePosted`) | httpx only — a new platform family, Paycom (§5.19); a short-lived anonymous JWT embedded in the plain career-page HTML is replayed as a Bearer token on a public search API, same "public frontend key" shape as bosch/csod (19 jobs) |
| toro | The Toro Company | html_paginated | Yes (JobPosting JSON-LD `datePosted`, non-zero-padded) | httpx + selectolax — a genuinely plain, unprotected Radancy TalentBrew site (unlike GM/Stellantis's TalentBrew fronts, which hid a different real backend) covering multiple in-house brands in one listing; ~128 jobs across 9 pages; JSON-LD's malformed "2026-8-19" date format fixed centrally in `normalizer.py` (§5.5) |
| torc_robotics | Torc Robotics | greenhouse | Yes (`first_published`) | httpx only — job-boards.greenhouse.io/torcrobotics is already Greenhouse's own public host, no front end to see through; same shape as anthropic/scout_motors/may_mobility (52 jobs) |
| hyundai_mobis | Hyundai MOBIS | paylocity | Yes (`PublishedDate`, JSON-LD `datePosted` confirmed a stable but wrong +5h and not used) | httpx + selectolax — a new platform family, Paylocity Recruiting (§5.20); the entire job list, with structured per-job location, is embedded in the listing's own plain HTML as `window.pageData`, no separate API; detail-page JSON-LD is confirmed absent on some jobs, so description comes from label-matched `Description`/`Requirements` divs instead (12 jobs, Mobis Technical Center of North America, Plymouth MI) |
| newgrad_design | newgrad-jobs.com (Creatives and Design) — many employers | jobright_minisite | Yes (listing `postedAt`, ms epoch) | httpx only — the Webflow page iframes a jobright.ai Next.js minisite whose `__NEXT_DATA__` holds only 50 jobs; its "load more" calls a public JSON API found in the page's JS chunk; `position` is a real offset (0 vs 50 differ, confirmed live); ~680 jobs over 14 pages; `url` is the jobright job page (employer link hidden behind a jobright login) |
| stryker | Stryker | workday | Yes (`startDate`/`postedOn`) | httpx only — the branded careers.stryker.com front end sits over a public Workday CXS API (`stryker.wd1.myworkdayjobs.com/StrykerCareers`, ~1,450 jobs globally); `Location_Country` = United States of America is a real facet (854 jobs vs 89 for India), applied via `applied_facets`; `public_base_url` is the native host, not the CXS JSON host |
| nikon_slm | Nikon SLM Solutions | html_paginated | Yes (JSON-LD `datePosted`, detail page only) | httpx only — rexx systems board, plain server-rendered `/job-offers.html` (16 jobs, one page); job id hashed via `fallback_job_id`; opt-in `location_us_state_zip` rewrites bare "City ST 12345" to "City, ST, USA" (otherwise 8 real U.S. jobs were rejected by `location.py`); US board only |
| rigetti | Rigetti Computing | lever | Yes (`createdAt`) | httpx only — public Lever postings API (`api.lever.co/v0/postings/rigetti`), 10 jobs, structured `salaryRange` on 8; quantum-computing watchlist |
| ionq | IonQ | greenhouse | Yes (`first_published`) | httpx only — ionq.com/careers is a skin over Greenhouse (board token `ionq`), `?content=true` inlines all 99 descriptions in one request; about 40% non-U.S. (Oxford UK 22, Geneva, Seoul, Toronto…); quantum-computing watchlist |
| dwave | D-Wave Quantum | rippling | Yes (`createdOn`, detail record only) | httpx only — Rippling ATS public board API (flat list + per-job record, §5.23); 37 jobs after merging per-location duplicate rows; every job's detail fetched; quantum-computing watchlist |
| international | International Motors | icims_attract | Yes (`posted_date`, same value as the job page's JSON-LD `datePosted`) | httpx only — same iCIMS "Attract" `/api/jobs` widget as Rivian (§5.16); full description inline; pay from custom `tags6`/`tags7` via `pay_paths` (172 jobs, all US) |
| mobileye | Mobileye | lever | Yes (`createdAt`) | httpx only — public Lever **EU** postings API (`api.eu.lever.co/v0/postings/mobileye`; the US host 404s), structured `country` + `workplaceType`; 166 jobs, only 2 U.S. (Detroit) at onboarding |
| hitachi | Hitachi | workday | Yes (`startDate`; listing `postedOn` is relative text) | httpx only — careers.hitachi.com (Paradox) is a skin over a public unauthenticated Workday CXS API (`hitachi.wd1.myworkdayjobs.com`, site `hitachi`) found via the sample job's apply link. The unfiltered catalog (~4,270) hits the tenant's 2,000-result cap (Nvidia's trap), so `applied_facets` pins `locationCountry` to United States of America (743 jobs; verified as a real filter, 2000 vs 743 vs 431 for keyword `robot`). Multi-location jobs whose *primary* site is non-U.S. (e.g. Lodz, Poland) but which also list a U.S. site in `additionalLocations` are eligible (20 of 743 at onboarding; see §3.5 item 3) |

Adapter mix (84 entries): workday ×16, greenhouse ×13, successfactors_rmk ×8, ashby ×6, oracle_hcm ×5,
lever ×4, eightfold ×4, unsupported ×4, html_paginated ×3, phenom ×2, adp_recruiting ×2, stealth_html ×2,
successfactors_rmk_v2 ×2, zf ×2, 1 each of smartrecruiters/paycom/paylocity/ultipro/brose/
html_multi_index/apple/bosch/csod/icims_attract/dayforce.
Every `unsupported` entry carries a specific `unsupported_reason` in `config/companies.yaml`.
Active/closed detection is presence-only for every source, including ones with a posted date —
see §5.6.

### 5.3 The `stealth_html` adapter — the one deliberate exception

Every other adapter is plain `httpx`. `stealth_html` drives a real headless stealth browser
(Scrapling) only for a source with no viable anonymous endpoint — either active bot-blocking
(astemo: Cloudflare Turnstile) or content that genuinely doesn't exist until client-side JS runs
(google). This is a disclosed, deliberate choice to defeat a site's own anti-automation controls —
real ToS exposure, not "just reading public data." Before reaching for it, the established
practice (proven repeatedly — GM, Stellantis, Apple all looked like they needed it and didn't) is
to check for an unprotected backend API first. Requires the optional `stealth` extra (`uv sync
--all-extras && uv run scrapling install`), not installed by a bare `uv sync`.

### 5.4 The "scraping endpoint ≠ human-openable URL" trap

Some public JSON APIs (GM/Ford/DENSO's) are great for `fetch_summaries`/`fetch_detail` but just
dump JSON if a human opens them directly. `workday.py`'s `fetch_detail` reconstructs the CXS API
URL independently so `public_base_url` can point at Workday's real candidate-facing host instead;
`json_api.py` gained an opt-in `public_url_template` (Ford/DENSO) for the same reason, verified via
curl against the real rendered page — never guessed.

### 5.5 Posted-date mechanisms

Three independent mechanisms feed a posting date, in order of coverage:

1. **Per-field config** — direct field mapping per adapter/company (§5.2's table): Workday's
   `startDate`/`postedOn`, Oracle HCM's `PostedDate`, Lever's `createdAt`, Phenom's
   `postedDate`/`datePosted`, ADP RM's `postingDate`, Apple's `postDateInGMT` (parsed straight from
   its SSR JSON, §5.9), Eightfold's `postedTs` (epoch seconds, listing-level — confirmed against
   Deere's sample job to match its detail page's JSON-LD `datePosted` exactly, distinct from a
   separate `creationTs` field on the same record that is *not* the same value), most
   `successfactors_rmk` sites' shared `posted_at_selector: td.colDate span.jobDate` (via
   `normalizer.parse_display_date`) — except jlr, whose own template has no `colDate` column at
   all, just a bare `span.jobDate` in a mobile-hidden block — Paycom's embedded schema.org
   `googleJobJson` (a JSON *string*, needing its own `json.loads`) datePosted (§5.19), and
   Paylocity's listing-embedded `PublishedDate` (§5.20) — deliberately preferred over its own
   detail-page JSON-LD `datePosted` when present, confirmed live to run a stable but wrong ~5
   hours later than the true post time, unlike jlr/Toro's fixable format quirks above.
   `parse_display_date` and `parse_flexible_date` have each grown one non-obvious format fix from
   onboarding: jlr's tenant spells September's abbreviation "Sept" (4 letters, normalized to "Sep"
   before any format is tried) and Toro's TalentBrew JSON-LD emits a non-zero-padded
   `datePosted` ("2026-8-19", zero-padded before `fromisoformat`) — both fixed centrally since
   either could recur on a future tenant of the same platform.
2. **Generic schema.org JSON-LD fallback** — `html_paginated.py`'s `fetch_detail` always checks
   for a JobPosting JSON-LD block (`normalizer.extract_job_posting_ld`) regardless of adapter
   config, using its `datePosted`/`employmentType` without overriding a description a
   `description_selector` already found. This is what covers Astemo (no per-field config exists
   for it) and Toro (Waymo used to be covered here too, until it moved to its public Greenhouse feed
   — §5.7). The regex matches `type="application/ld+json"` anywhere in the
   `<script>` tag's attributes, not only immediately after `<script `, since Astemo's markup puts
   another attribute first.
3. **Liferay DDM `JobOfferData` fallback (HRI only)** — HRI's Liferay-backed detail pages carry no
   JSON-LD; `html_multi_index.py`'s `fetch_detail` override
   (`normalizer.parse_liferay_publication_date`) parses an inline `JobOfferData` JS object's
   `publicationDate` (`"Mon D, YYYY H:MM:SS AM/PM"`) whenever the JSON-LD check finds nothing —
   the same value the site itself emails back on application confirmation, i.e. its own
   authoritative publish date. This flows into `passes_recency` with **no per-company exemption** —
   a deliberate choice: verified live, HRI's currently-listed postings are mostly well past the
   30-day cutoff, so most of its jobs filter out as stale rather than being kept for lack of a
   determinable date (the previous behavior, before this extraction existed).

Google and Molex are the two working sources with no date signal via any of these three mechanisms
— confirmed by direct testing (both the listing and detail pages checked, no JSON-LD either), not
assumed.

### 5.6 Active/closed detection — presence-only, by design

No source — including ones with a posted date — exposes an explicit filled/closed/still-hiring
field in its public listing data. Confirmed directly: Honda job 11824 ("Principal ADAS Development
Engineer") was still listed live on Honda's own site despite having gone through an interview for
it. The only remotely-related field is Phenom's `externalApply: false`, whose exact meaning is
unconfirmed. The only signal any public scraper (this tool included) can ever have is "is this job
still present in the site's current listing" — `storage.py`'s `mark_missing()` already tracks
exactly this: a job is `closed` after 3 consecutive healthy runs where it's absent (§8.1). This
status isn't in the main `search` JSON output, only via `db-stats`/`export` (direct SQLite
queries) — and it can only ever be as current as the employer's own site.

**A specific trap already found and avoided:** don't detect "closed" by string-matching a phrase
like "no longer accepting applications" against a *plain* (non-JS) HTML fetch. Honda job 11824's
static HTML contains that exact phrase inside a generic Phenom template component
(`data-component="card-description"`) present on *every* job page's markup regardless of real
status — meant to be shown/hidden by client-side JS depending on whether the job's own API call
resolves. A JS-capable render made the text disappear, replaced by the real title/description and
a working Apply button. A closed-detection heuristic built on static markup alone would
false-positive here.

### 5.7 Known per-source caveats

- **Honda's two date fields disagree.** Phenom exposes a posting date in two places that aren't
  the same value for the same job — the listing page's embedded SEO JSON (`postedDate`, used by
  `fetch_summaries`) and the detail page's JSON-LD (`datePosted`, used by `fetch_detail`). Verified
  against job 11221 on 2026-08-30: listing `postedDate` = `2026-08-19` (a stable original date);
  detail JSON-LD `datePosted` = `2026-08-30` (*today*, at the moment of checking) — behaving like a
  "last shown active"/republish timestamp, not a stable original-post date. Because `collector.py`
  only refetches detail when a job has no prior stored description, most previously-seen Honda jobs
  keep the more stable listing-level `postedDate`; a `--refresh-details` run would start picking up
  JSON-LD's drifting value instead. Prefer the listing's `postedDate` if this date is ever more
  actively relied upon (e.g. a tighter recency cutoff).
- **Waymo: method in use is Greenhouse's public job-board API (since 2026-10-01).**
  `careers.withwaymo.com` is a skin over Greenhouse (job links are `?gh_jid=<id>`); the feed at
  `boards-api.greenhouse.io/v1/boards/waymo/jobs?content=true` is unauthenticated and returns the
  whole catalog (~360 jobs) in one request with full descriptions, a department and a posting date
  on every job. It never touches the careers site, so none of the points below about its WAF apply
  to the current method. **Previous method (kept, commented out, in `config/companies.yaml`):**
  `stealth_html` driving a real browser over the site's listing cards. An AWS WAF request-rate
  challenge sits in front of the careers site and escalates with request volume — an empty HTTP 202
  to curl/httpx once triggered, while a JS-capable fetch (Scrapling) passes until the rate trips it
  (page 8 timed out on 2026-09-30, keeping 210 of ~360 jobs) — and it blocks nearly every detail
  page, so that method only ever saw each card's ~250-char company blurb as the "description" and
  no posting date. Switching changed job ids (hashes → Greenhouse numeric ids), so rows from the
  old method age out through `mark_missing` and their cached assessments do not carry over.
- **Tesla is unsupported, not merely rate-limited.** An Akamai edge-level "Access Denied"
  (`errors.edgesuite.net`) held even with `stealth_html`'s fingerprint spoofing (both
  `AsyncStealthySession` and `AsyncDynamicSession` tried) — this looks like an IP/ASN-reputation
  block, not a JS challenge, which `stealth_html` cannot solve. Getting past it would need a
  residential proxy, a step not taken without a separate explicit decision to do so.
- **Woven by Toyota's Next.js front end** (`woven.toyota/en/careers/`) is a thin layer over the
  same public Lever API used by TRI/MBRDNA — confirmed by matching a real detail-page posting's
  UUID job ID exactly against `jobs.lever.co/woven-by-toyota/<id>`.
- **CARIAD's brand-scoped search path silently ignores query params.** The Volkswagen-Group
  SuccessFactors RMK instance offers `/cariad/search/`, styled the same way other legal entities in
  that instance scope their own listings (`/VWFS/`, `/Porsche_Holding_Portugal/`) — but confirmed
  it does *not* apply `optionsFacetsDD_country` or `startrow` via plain httpx: identical results
  regardless of country facet or pagination offset. The top-level `/search/?q=CARIAD` genuinely
  scopes to CARIAD (every result a `/cariad/job/...` link) but *only* when used alone — adding
  `optionsFacetsDD_country` alongside `q=` silently drops the `q` filter and falls back to
  unfiltered results, confirmed live and independent of the `/cariad/search/` quirk above. The
  `cariad` entry therefore fetches unfiltered-by-country CARIAD results and relies entirely on
  `evaluate_location` to do U.S. filtering after the fact — which currently yields zero candidates
  (all ~13 CARIAD postings are in Germany), a correct reflection of today's listings, not a broken
  filter.
- **Wayve moved off Greenhouse.** The tracked-companies reference snapshot lists Wayve as
  Greenhouse (`job-boards.greenhouse.io/wayve`), but that URL now 302-redirects to
  `wayve.firststage.co/jobs` — a "First" (firststage.co) ATS, a different platform entirely. A
  source onboarded from a reference list should always be re-verified against the live URL, not
  trusted as still current.
- **Large Workday tenants can 429 under a first-time full-catalog detail fetch.** GM and
  Caterpillar's shared Workday CXS hosts have both been observed returning 429 (and GM, separately,
  403) mid-run when `collector.py` fetches details for every job concurrently (bounded only by
  `max_concurrent_details`, default 8) — most likely on the very first ingest of a large tenant
  (~800-1,000 jobs), where every job is new and needs a detail fetch at once. `asyncio.gather`
  without `return_exceptions=True` means one such failure fails the whole company for that run
  (`source_health` shows `FAILED`, zero jobs persisted) even though the summaries fetch and most
  detail fetches succeeded — this is a collection-pipeline concurrency behavior, not specific to
  either adapter config, and retrying the same run (letting Workday's rate-limit window pass) has
  been the practical workaround so far rather than a code fix. **NVIDIA's tenant is worse: even the
  normal recency-skip path (no `--refresh-details`) 429s, reproducibly, across multiple attempts.**
  Confirmed live: of NVIDIA's 2,000 open postings, 1,206 fall inside the default 30-day recency
  window and still need a detail fetch each — the recency-skip only trims total volume by ~40%,
  not nearly enough to stay under this tenant's throttle at 8 concurrent requests. Neither
  `--keyword` nor any other CLI flag helps here: `passes_prefilter` (which `--keyword` feeds into)
  runs in `Collector.search()` only *after* `_collect_source()` has already fetched every summary
  and detail for every company — it filters the in-memory result, never reduces the network calls
  themselves. Onboarding NVIDIA is otherwise complete and verified (adapter/config confirmed
  correct by exercising it directly, sample job/date/location/sponsorship all match), but a full
  `job-hunter search --companies nvidia` run should be expected to need a few retries before it
  succeeds end-to-end until this is addressed (lowering `max_concurrent_details` globally, or
  making `_detail_for` resilient to a single 429 instead of failing the whole company, are the
  two real fixes — neither attempted here, as both are collector-wide changes outside a single
  source's onboarding).
- **CNH Industrial's pagination is not deterministic run-to-run.** Its SuccessFactors RMK v2
  listing API (the same `services/recruiting/v1/jobs` shape as BMW's) returned different job IDs
  for an identical repeated `pageNumber` request in live testing — a full scan of 173 reported
  U.S. jobs across 18 pages yielded only 154 unique IDs. `sortBy` is accepted but confirmed to have
  no effect (tested several values, identical results every time), so no early-pagination-stop
  helps here either. Not a config mistake — accepted as-is, on the same footing as this project's
  already-documented CARIAD/Oracle-HCM pagination quirks: `storage.py`'s 3-consecutive-miss
  tolerance before `mark_missing` closes a job means an occasional single-run miss should
  self-heal across this pipeline's periodic re-runs.
- **Meta is unsupported by explicit policy, not merely hard to reach.** Unlike every other
  `unsupported` entry in this project (Tesla's Akamai edge block), Meta's `robots.txt` opens with a
  plain-language notice that automated collection of Facebook data requires express written
  permission — a real, citable restriction, not a technical hurdle. Its job *detail* pages
  (`metacareers.com/profile/job_details/<id>/`) do embed a genuine server-rendered JSON blob (a
  Relay "preloader" result) with the full posting, no browser needed for that one page — but
  producing a *listing* requires Meta's internal Comet/Relay GraphQL contract
  (doc_id/queryID-keyed queries), which was deliberately not reverse-engineered or replayed. Scraping
  even the detail-only path at the scale needed (hundreds of pages per run, via
  `jobsearch/sitemap.xml`'s job-ID list — which itself carries no real per-job date, only one shared
  sitemap-generation timestamp) is exactly the automated collection the policy addresses.
  `stealth_html` was not used either: the blocker here isn't incidental JS rendering of otherwise-
  public content (Astemo/Google's case), it's an explicit request not to automate collection at all.
- **MathWorks is unsupported for a narrower, more surprising reason than most: our own identity is
  what gets blocked.** The site's mechanism is fully mapped and otherwise completely ordinary —
  plain server-rendered HTML, a real `?page=N` pagination parameter (confirmed live: pages 1-3
  return 20 distinct titles each, page 4 the final 12, page 5 empty), and a clean schema.org
  JobPosting JSON-LD block plus description container on the detail page. But MathWorks' Akamai
  bot-management deterministically 403s every request carrying this project's own identifying
  `User-Agent` (`JobHunter/0.1 (+manual career search)`, `config/settings.yaml`) — confirmed 100%
  reproducible across repeated attempts — while the identical request with httpx's bare default UA
  and no custom string at all succeeds cleanly (200, full data). This was deliberately left
  unsupported rather than fixed with a per-source header override: changing what this project
  identifies itself as, specifically to get a blocked request through one site's own bot-management
  control, is exactly the kind of anti-automation workaround this project reserves for the
  `stealth_html` exception (disclosed, deliberate) rather than something to slip in quietly via a
  config knob for a single company.

### 5.8 `stealth_html` tradeoffs

Setup (opt-in; `uv sync` prunes extras, so request them together with everything else):
```bash
uv sync --all-extras      # base + dev + stealth
uv run scrapling install  # one-time browser binary
```

- **ToS exposure** applies only to `astemo` (actually bot-blocked by Cloudflare Turnstile) — real
  anti-bot circumvention, independent of personal/non-commercial intent. `google` isn't defended
  by anything; using a browser there is a rendering necessity (its JS-only frontend), not
  circumvention.
- **A blocked page never looks like the end of a listing.** `request()` raises on any fetch
  failure (timeout-class errors as `ListingTimeout`, everything else as `AdapterError` naming the
  cause) instead of returning an empty page, and the pagination loops are strict
  (`strict_pagination`): a continuation page with zero cards, or running out of `max_pages` with
  more pages promised, raises. The collector then keeps the pages already fetched, records a
  `warning`, and skips `mark_missing`, so a partial run closes no job. Known limits: a page-number
  source whose total is an exact multiple of its page size ends on a legitimately empty page and
  will show a (harmless, all-jobs-kept) warning; a challenge page that returns *fewer* cards than
  `page_size` still ends pagination quietly. The `skip_detail_fetch` loop supports `next_selector`,
  `page_parameter` (row offset) and `page_number_parameter`, paced by
  `min_request_interval_seconds`. A repeated URL (a "next" link back to a page already fetched)
  raises as a pagination loop rather than ending quietly.
- **A capped listing is a warning, not `ok`.** A source whose real catalog is larger than
  `max_pages` x page size now reports "stopped at max_pages=N with more pages available" as a
  `warning` (every fetched job is kept; `mark_missing` is skipped, so nothing closes). Before this
  it was reported `ok` and the unreached jobs aged out. `google` is the live example: with no
  `max_pages` it has always stopped at the default 20 pages (exactly 400 jobs), so it stays a
  warning until its `max_pages` is raised above its real page count.
- **Per-request cost:** each fetch is a real browser page load (~1-2s), not a lightweight HTTP
  call — detail fetches are concurrent within a source (bounded by `max_concurrent_details`) but a
  large source can still take a while end-to-end.
- **Not a universal fix — always worth checking for an unprotected backend first.** GM looked
  identical to Astemo (same Cloudflare challenge, same Findly-branded platform) until a real job
  link showed its real backend was an unprotected public Workday API — it no longer uses this
  adapter at all. It also does not solve Tesla's Akamai block (a different, network-level problem).
- **ARM64/Raspberry Pi:** not run on a Pi from the development environment (macOS); Scrapling's
  browser binary has Linux ARM64 builds and should run headless on a Pi 4/5, but expect slower
  launches/higher memory pressure — validate directly (`uv run job-hunter source-test gm`) before
  relying on it; lower `max_pages` or run one company at a time (`--companies gm`) if it hangs or
  gets OOM-killed.
- **Scrapling's bundled MCP server** (`scrapling mcp`) is unrelated to this project's own use —
  job-hunter calls Scrapling's Python API directly (`AsyncStealthySession`/`AsyncDynamicSession`),
  never through MCP. If an `mcp__ScraplingServer__*` tool call appears elsewhere in a session,
  that's the same underlying package reached through its own separate MCP interface, not something
  this repo's commands invoke. `uv sync --all-extras` already installs everything job-hunter
  itself needs; running Scrapling's MCP server standalone is a separate, unrelated action.

### 5.9 The `apple` adapter's SSR-JSON parsing

jobs.apple.com's React Router SPA server-renders every page (search results and job detail alike)
with a full JSON snapshot embedded as `window.__staticRouterHydrationData = JSON.parse("...")`.
The argument is double-encoded — the outer JS string-literal escaping must be undone with one
parse before the inner text is itself valid JSON — but needs no browser: a plain GET returns exact
posting dates (`postDateInGMT`), full descriptions, and structured locations, both for the
paginated search endpoint (`?location=united-states-USA&page=N`, 20/page, ~4,537 U.S. postings)
and each job's detail page. A real bug caught during development: httpx's `params=` *replaces* a
URL's existing query string rather than merging with it — passing `page` as a bare `params` dict
against a `list_url` that already carries `?location=...` silently dropped the location filter and
pulled Apple's entire global listing instead (caught because the resulting count, 4,999 =
`page_size × max_pages`, was suspiciously round rather than the real ~4,537). Fixed by merging the
URL's own query string with `page` explicitly before each request.

### 5.10 The `adp_recruiting` adapter's token handshake

Stellantis's Angular SPA front end (`myjobs.adp.com/{career_site_domain}/cx/...`) never renders
content server-side. The real backing calls, found by rendering the page once through a browser to
read its own generated XHR calls: a public, unauthenticated `GET
/public/staffing/v1/career-site/{domain}` returns a `myJobsToken`, replayed by the same front end
as a `myjobstoken` request header on `GET .../job-requisitions/apply-custom-filters` — no login,
cookies, or session/CSRF replay, just a two-step public handshake any anonymous browser performs.
That listing endpoint supports real `$top`/`$skip` OData pagination (capped between 200-500
rows/page — `$top=500` returns a 502, `$top=100` is the configured default) and returns each
requisition's full description, qualifications, and `postingDate` in one shot, so no separate
per-job detail fetch is needed. A future ADP RM customer should generalize to this adapter via
`career_site_domain` config alone.

### 5.11 The `eightfold` adapter and finding it via network-capture

Deere's careers site (`careers.deere.com/careers?query=...`) is Eightfold-branded (`_EF_GROUP_ID`/
`_EF_PRODUCT` globals, `static.vscdn.net` CDN) and, unlike every other source in this project so
far, renders **zero** job data server-side on its listing page — not JS-only-but-scrapable, not a
hydration blob, nothing in the raw HTML at all. Guessing a plausible-looking Eightfold path from
general platform familiarity (`/api/apply/v2/jobs`) returned a same-shaped-but-wrong 403
`{"message": "Not authorized for PCSX"}` — a real response, just the wrong endpoint; the "PCSX" in
that error is what pointed at the actual path. The real one was found by rendering the listing page
once with Playwright and reading its own XHR/fetch calls: a plain, unauthenticated `GET
/api/pcsx/search?domain={group_id}&location=...` for the list and `GET
/api/pcsx/position_details?position_id={id}&domain={group_id}` for the detail — both confirmed to
need no cookies or session at all (tested cold, no prior page load). Pagination via `start` is
real (confirmed: different jobs at start=0/10/20) but the page size is fixed server-side at 10 —
every override tried (`num`, `limit`, `size`, `pageSize`, `per_page`) was silently ignored, so
`EightfoldAdapter.fetch_summaries()` (`adapters/eightfold.py`) loops in strides of whatever the
server actually returned until `data.count` (confirmed stable regardless of those ignored params)
is reached, rather than assuming any particular stride. `postedTs` (epoch seconds) was cross-checked
against the sample job's detail-page JSON-LD `datePosted` and matched exactly; a separate
`creationTs` field on the same record is *not* the same value (confirmed different, ~11 days
earlier) and is not used. `location=united states`/`filter_include_remote=1` are passed as
server-side params (same ones the sample URLs already used) purely to shrink the fetched catalog
(226 global → 99 US) — no `query` keyword param is ever passed, since keyword scoping is this
project's own `passes_prefilter`/`--keyword`, never an adapter's job (see this file's top-level
division-of-responsibility note). A future Eightfold-powered customer should generalize to this
adapter via config alone, substituting `domain`/`list_url`/`detail_url` — the "guess the path,
watch it fail informatively, then network-capture the real one" sequence here is the reusable
lesson, not any specific path string.

### 5.12 The `successfactors_rmk_v2` adapter — a second template of a platform already onboarded

BMW Group's careers site (`jobs.bmwgroup.com`) turned out to be the *same* underlying SAP
SuccessFactors Recruiting Marketing ("Job2Web") platform the `successfactors_rmk` adapter already
covers for Volkswagen-Group/PACCAR/Hyundai (confirmed: BMW's job detail page pulls CSS/JS from
`rmkcdn.successfactors.com` and static assets under `/platform/js/j2w/...`) — but configured with
a newer client-rendered search UI (SAP UI5 web components, `xweb-rmk-jobs-search`) instead of
RMK's classic server-rendered `tr.data-row` table, so plain httpx against `/search/` returns an
empty shell regardless of query params and `html_paginated`'s CSS-selector scraping finds nothing.
Rendering it once with Playwright and reading its own network requests surfaced the real call the
widget makes: an unauthenticated `POST .../services/recruiting/v1/jobs` with a JSON body
(confirmed to work identically via plain httpx, no cookies/session), paginated by a 0-indexed
`pageNumber` field in the body rather than a URL parameter, and filterable to the U.S. via a
free-text `location: "United States"` field (confirmed: 118 of 273 total jobs, stable across
repeated calls). Its detail page, unlike the listing, needs no browser at all — plain, static,
server-rendered HTML — but the posting's four fields (title, posting date, location, description)
are each a `.joblayouttoken` block pairing a `.joblayouttoken-label` ("Job Description:") with a
value in a *same-class* `.rtltextaligneligible` span, so a bare CSS selector for that class matches
all four indiscriminately with no way to select only the description one (`:nth-of-type` was tried
and confirmed unreliable — it counts a node's position among *all* sibling `<div>`s, not just
`.joblayouttoken` ones). `adapters/successfactors_rmk_v2.py`'s `_parse_job_layout_tokens` matches
by the label's own text instead, since page order is a template detail, not a contract. The
listing's `unifiedStandardStart` date field uses its own format ("7/31/26", M/D/2-digit-year) not
covered by any of `normalizer.py`'s existing date parsers, handled locally rather than added to the
shared parser for a single source's quirk.

### 5.13 The `bosch` adapter — a static public frontend key, and a split-field detail lookup

jobs.bosch.com/en's visible search page is a client-rendered shell with no job data anywhere in its
plain HTML. Rendering it once with Playwright and reading its network requests surfaced the real
backend: `bosch-i3-caas-api.e-spirit.cloud`, a FirstSpirit "CaaS" (Content-as-a-Service) API,
called with an `Authorization: Bearer <key>` header — and that key turned out to be sitting
directly in the page's own plain HTML as `window.EXTERNAL_CONFIG.jobsApi.apiKey`, never fetched
from a separate login/token endpoint. That's the same category as Ashby's public posting API key
(a static credential meant for exactly this client-side use, served to every visitor, not a
session secret) — confirmed by grepping for the literal key value in the plain (no-JS) page fetch
and finding it declared there, not synthesized by JS at runtime. The listing endpoint
(`_aggrs/get_jobs`) is genuinely public with just that header attached (confirmed via plain httpx,
zero cookies) and paginates cleanly by a 1-indexed `page` query parameter, reporting its total
under `_embedded.rh:result[0].meta[0].count` (396 US jobs at time of writing, confirmed distinct
non-overlapping pages at `pagesize=100`). The listing payload carries no description at all;
`BoschAdapter.fetch_detail` re-queries the *same* collection filtered by the job's own `refNumber`
(`?filter={"refNumber":...}`, found by watching the detail page's own network request, not
guessed) — that response's `jobAd.sections` splits the posting across four separate HTML fields
(`jobDescription`/`qualifications`/`additionalInformation`/`companyDescription`), concatenated
rather than truncated to the first, the same "don't drop the rest of a multi-field posting" fix
Ford/DENSO's Oracle HCM tenant needed for an entirely unrelated platform (§5.2). The human-facing
job URL is built from the listing's own `jobUrl` field plus a `jobAdLinkPrefix` also read from that
same `window.EXTERNAL_CONFIG` block (`https://jobs.bosch.com/en/job/<jobUrl>`) — confirmed to
render the correct posting, not the raw API JSON, the same "scraping endpoint ≠ human-openable URL"
check every JSON-API adapter should ask (§5.4).

### 5.14 The `zf` adapter — reusing a shared HTML kernel, overriding only the date

ZF's given listing URL (`career5.successfactors.eu/careers?company=zffriedric`, SAP's newer
Career Site Builder product) was a dead end — plain httpx returns 200 but it's an internal
"verp-client" widget shell with no hydration blob, no JSON-LD, and no trace of the sample job
anywhere in it. Following the sample job's own host (`jobs.zf.com`) instead found ZF's real,
live site: the classic server-rendered SuccessFactors RMK ("Job2Web") search table, the exact
same platform/template already covered by the plain `successfactors_rmk` config
(PACCAR/Volkswagen/Valeo) — confirmed via plain curl, no cookies. Its detail page, though, uses
the *other* RMK template (`successfactors_rmk_v2`/BMW's `.joblayouttoken`/
`.rtltextaligneligible` value-class reuse) for its description — except ZF's description sits in
its own uniquely-classed `.jobdescription` span, so plain CSS selector matching (reusing
`html_paginated`'s existing kernel via `ZfAdapter(HtmlPaginatedAdapter)`) handles it with zero
bespoke parsing. The one real gap: the listing table has no date column at all, and the detail
page's JobPosting data is schema.org **microdata** (`<meta itemprop="datePosted" content="Sat
Sep 05 02:00:00 UTC 2026">`), not the `<script type="application/ld+json">` block
`html_paginated`'s built-in fallback looks for, and in Java's `Date.toString()` format — `zf.py`
overrides only `fetch_detail` to backfill this one field, reusing everything else unchanged.
The date is likely a periodic "republish" timestamp rather than a true original posting date
(a low-numbered, presumably long-open requisition showed the same recent date as brand-new
ones) — still useful for `passes_recency`, but not trusted for early-pagination-stop, and the
listing is confirmed not reliably sorted newest-first either.


**Schaeffler** reuses `zf.py` unchanged, via config only. Its landing page
(`jobs.schaeffler.com/?currentPage=&pageSize=`) is a client-rendered shell, and the widget's own API
(`POST /services/recruiting/v1/jobs`, the endpoint BMW's `successfactors_rmk_v2` uses) returns 401
without a per-page-load `X-CSRF-Token` — and `robots.txt` disallows `/services/` — so it is not used.
The classic server-rendered `/search/` page is still there and is not disallowed; it uses the
*tile* variant of the RMK search page (`li.job-tile`, fields repeated for desktop/mobile) rather than
ZF's `tr.data-row` table, shows only a city (US jobs read "Fort Mill, SC") and no date, and paginates
100/page via `startrow`. `optionsFacetsDD_country=US` was verified exact by crawling both sets
(695 -> 226; every ", XX" city is in the filtered set and nothing else is). One of the 226 jobs (a
Wooster, OH CNC operator posting) served a detail page with an empty job body, so it is stored with
no description or date — a site-side gap, not an adapter fault. The requested Vitesco sample
(`career2.successfactors.eu` company `VitescoProd`, req 42488) is a login-flow "verp" widget shell
with no job content, and Vitesco's own careers URL now redirects to schaeffler.com/careers.
### 5.15 The `csod` adapter — a public frontend key minted per page load

Forvia Hella (`hella.csod.com`) runs Cornerstone OnDemand's "Career Site Player" — an Angular
shell with no job data in its own plain HTML. But every page load embeds a short-lived anonymous
JWT in `csod.context.token` (`sub: -102`, a guest user, not a logged-in one) directly in the raw
HTML, no JS execution needed to see it — the same "public frontend key minted by an
unauthenticated page load" shape as `bosch`'s static Bearer key and `adp_recruiting`'s
`myJobsToken`, not a session/CSRF replay. Rendering the listing page once with Playwright
(reading its XHR calls) showed that token replayed as a `Bearer` header on `POST
uk.api.csod.com/rec-job-search/external/jobs` — confirmed genuinely anonymous by re-minting the
token from a second, independent plain httpx GET and replaying it with the same result. That
listing endpoint's own `externalDescription` field is a truncated summary, not the full posting
(confirmed missing Qualifications/benefits sections present on the real detail page), so
`fetch_detail` instead reads the requisition's own public, token-free detail page via its
schema.org JobPosting JSON-LD block — the same `extract_job_posting_ld` helper `html_paginated`
uses for an unrelated platform. One quirk: Hella's JSON-LD uses PascalCase keys
(`DatePosted`/`Title`/`Description`) rather than schema.org's usual camelCase, so `csod.py`
checks both.

### 5.16 The `icims_attract` adapter — a same-origin widget API, not the ATS host itself

Rivian's careers site (`careers.rivian.com`, "Software Powered by iCIMS") is an Angular SPA over
iCIMS's "Attract"/Jibe widget. Its search page renders nothing server-side, but calls its own
same-origin, unauthenticated JSON endpoint — `/api/jobs` — found by rendering the page once and
reading its real XHR calls, confirmed anonymous with plain curl/httpx. This is a deliberately
different host from the underlying `<tenant>.icims.com` ATS host a job's apply link points at
(`us-careers-rivian.icims.com` here) — the same-origin widget endpoint was preferred since it
already returns full plain-text description/qualifications and structured city/state/country
inline, no per-job detail fetch needed, the same shape as this repo's Ashby entry. `limit` is
capped server-side at 100 (101+ returns HTTP 422), well below Rivian's 738-job catalog, and even
sorted newest-first the top page only spans ~4 days — so `IcimsAttractAdapter` always walks the
full catalog via ordinary `page`/`limit` params (`config: {paginate: true}`), a different
pagination shape than Oracle HCM's offset-embedded-in-URL convention, which is why it's a small
new adapter rather than pure `oracle_hcm`-style config reuse.

International Motors (`careers.international.com`, formerly Navistar) runs the same widget and is
config-only apart from pay: its ranges are not in the description but in the custom listing fields
`tags6`/`tags7`. The opt-in `config: {pay_paths: [...]}` stores the two values as
`extras["detail"]["pay_text"]` (read by `salary.py`, outside `content_hash`). A posting with only one
figure (some hourly jobs) gets no salary. `posting_expiry_date`, set on a few postings, is not read as
an application deadline.

### 5.17 The `dayforce` adapter — a public two-call CSRF handshake

JTEKT's candidate portal (`jobs.dayforcehcm.com`, Ceridian Dayforce; Kubota reuses the identical
adapter with only a different `client_namespace`) is a Next.js SPA with no job
data in its own server-rendered HTML. Rendering it once with Playwright surfaced the real
backend: `POST /api/geo/JTEKT/jobposting/search`. That endpoint 403s with no cookie/header
at all — not a Cloudflare bot-management challenge (no JS challenge page, no `cf-mitigated`
header), but a NextAuth double-submit CSRF guard, satisfied by a genuinely anonymous handshake:
`GET /api/auth/csrf` (no login, no session) hands back a `csrfToken` and a matching
`__Host-next-auth.csrf-token` cookie, both replayed on the search POST — confirmed live with
plain httpx and this repo's own non-browser User-Agent, no browser needed at runtime. This is
the same "public two-call handshake" shape as `adp_recruiting`'s `myJobsToken` for an unrelated
platform. The response's `jobPostings[]` items already carry the full, untruncated description
and structured `postingLocations` inline, so no separate detail fetch is needed. Pagination is a
`paginationStart` body offset (fixed page size of 25 — every plausible size override was silently
ignored), and the listing is confirmed sorted newest-first, so `max_posting_age_days`-based
early-pagination-stop is safe here the same way it is for `apple`/`adp_recruiting`.

### 5.18 The `smartrecruiters` adapter — a new platform family behind a blocked front end

Intuitive Surgical's branded career site (`careers.intuitive.com`) is Akamai-fronted and 403s on a
plain request — but unlike the Astemo/OpenAI/GM cases, there's no JSON-LD or hydration payload to
find on that front end at all to confirm what's behind it; the platform was identified instead by
recognizing SmartRecruiters' own documented public Job Board API shape
(`api.smartrecruiters.com/v1/companies/<company>/postings`) and testing it directly. Confirmed
zero-auth, live, and matching the sample job by `id` (the same numeric ID that appears in
`careers.intuitive.com`'s own job URL path). Pagination is ordinary `offset`/`limit` query params
capped at 100/page server-side (`limit=1000` still returns 100) — a plain-query-param version of
the same gap `oracle_hcm.py` fills for Oracle's URL-embedded offset, needing its own small
`smartrecruiters.py` subclass (`config: paginate: true`) since `ConfigurableJsonAdapter` has no
built-in looping. Each listing item's own `ref` field is the absolute per-job detail API URL, but
like Ford's Oracle REST endpoint and GM's Workday CXS host, it returns raw JSON, not a page a human
should be handed — `public_url_template` points at SmartRecruiters' own public candidate-facing
host (`jobs.smartrecruiters.com/<company>/<id>`, confirmed 200, real rendered job, no slug
required) instead. The full description lives in the detail response's `jobAd.sections.<name>.text`
— `jobDescription`/`qualifications`/`additionalInformation` are concatenated;
`companyDescription` (generic boilerplate, not job-specific) is deliberately left out.

### 5.19 The `paycom` adapter, and Molex's Avature wizard-search

Two more onboardings this round each found a new mechanism worth spelling out.

**Molex** (`html_paginated`, no new adapter code) is on koch.avature.net — a single shared career
portal for every Koch Industries subsidiary (Molex, Georgia-Pacific, INVISTA, ...), not a
Molex-only site. Its default "SearchJobs" landing page renders a fixed set of results over plain
httpx regardless of any query string tried (`?query=`, `?keyword=`, a facet id passed as a bare GET
param) — a real trap, since a plain request "succeeding" with plausible-looking job cards can hide
that no actual filtering happened. The real mechanism was found only by driving the page once with
Playwright — selecting the "Company" facet (field id `732`, value `6322` for Molex) and submitting
— and reading the resulting redirect URL: `?732=6322&732_format=1077&listFilterMode=1&
jobRecordsPerPage=6`. That extra `732_format` param is what actually makes the facet filter apply;
confirmed genuinely filtering (not coincidental) by trying a different company's id (Georgia-Pacific,
`6299`) and getting a completely different result set. The server hard-caps at 6 results/page no
matter what `jobRecordsPerPage` requests, and Molex's own global catalog is large enough (real,
distinct postings still appearing past `jobOffset=1100`) that a full crawl runs ~150-200 sequential
requests — a genuine, disclosed slowness tradeoff, not a bug. One more wrinkle: the search-result
card and the detail page's free-text body share the exact same `.article__content__view__field__value`
CSS class Avature uses for *every* labeled field (Location, Job Number, ...) — distinguished not by
a label (BMW's fix, §5.12) but by an ancestor: the description's wrapping `<article>` carries an
extra `js_collapsible` class the metadata block's sibling `<article>` doesn't, so
`description_selector` is scoped to `.js_collapsible .article__content__view__field__value` to avoid
concatenating Location/Job Number junk into the description.

**Isuzu** is on Paycom (`paycom.py`, a new adapter and platform family). Its career-page widget
(`paycomonline.net/v4/ats/web.php/portal/<id>/...`) is a heavy client-rendered SPA with no job data
in its own plain HTML — but every page load (career-page or a job detail page alike) embeds a
short-lived (~2 hour, per its own JWT `exp`/`iat` claims) anonymous bearer token in a
`var configsFromHost = {"sessionJWT": "..."}` block, the same "public frontend key minted by an
unauthenticated page load" shape as `csod.py`'s `csod.context.token` and `bosch.py`'s static Bearer
key — confirmed genuinely anonymous by re-minting the token from a second, independent plain httpx
GET (no cookies, no session) and replaying it with the same result. Found by rendering the
career-page once and reading its XHR calls: the token is replayed as an `Authorization: Bearer`
header on `POST .../api/ats/job-posting-previews/search`, paginated by ordinary `skip`/`take`. That
listing endpoint's own `description` field is a truncated preview (confirmed: cut off mid-sentence),
so `fetch_detail` re-mints its own token against the job's own detail page and calls
`GET .../api/ats/job-postings/{id}` for the full `description`/`qualifications` plus an embedded
`googleJobJson` field — a JSON **string** (needs its own `json.loads`, not already-parsed) holding a
standard schema.org JobPosting, whose `datePosted` is used since the listing-level `postedOn` field
was confirmed always empty on this tenant. `fetch_detail` re-mints a fresh token per job rather than
reusing the one from `fetch_summaries` (this adapter carries no cross-call state) — a fine tradeoff
at the catalog sizes seen so far (19 jobs) but worth revisiting if a much larger Paycom tenant is
onboarded later.

### 5.20 The `paylocity` adapter — an eager-loaded listing blob, and JSON-LD that isn't always there

**Hyundai MOBIS** (`paylocity.py`, a new adapter and platform family) is on Paylocity Recruiting
("Citrus HR"), a shared ATS hosting many unrelated employers at `recruiting.paylocity.com` under a
per-tenant module id — the given URL (`.../recruiting/jobs/All/<guid>/Mobis-North-American-LLC---
Plymouth`) turned out to need no backend-behind-the-skin chase at all: the entire job list,
including a structured per-job `JobLocation` (city/state/zip/country), is embedded server-side in
the listing's own plain HTML as a `window.pageData = {...};` JS object literal — the "eager-loaded
search-results object" case, same category as a Next.js `__NEXT_DATA__` payload but bespoke to this
platform, not a framework convention. No pagination endpoint exists or was needed: the whole tenant
(12 jobs) comes back in one response regardless of count.

The trap: the detail page's own schema.org JobPosting JSON-LD block — the same convention
`html_paginated.py` already leans on elsewhere — is *not* reliably present here. Confirmed live: a
job whose listing-level `JobLocation` carried no city/state (only a bare country) had no JSON-LD
block on its detail page at all, while a job with a full street address did. Depending on it as the
primary description source would have silently produced empty descriptions for some jobs and not
others with no error to notice it by. The fix was to match by the detail page's own
`<div class="job-listing-header">Description/Requirements</div>` labels instead (the same
"match by adjacent label text, not position" lesson as BMW's `.rtltextaligneligible`, §5.12) —
present on every sampled page whether or not JSON-LD also was. One more live-verified wrinkle: when
JSON-LD *was* present, its `datePosted` ran a fixed ~5 hours after the same job's listing-level
`PublishedDate` on repeated fetches (stable, not a Honda-style live drift — but not the true
original post time either), so `fetch_detail` never overrides `posted_at` at all; the
listing-level `PublishedDate` captured in `fetch_summaries` is what's kept.

### 5.21 The `ultipro` adapter — an anonymous POST search and an inline-JS detail blob

**Blue Bird** (`ultipro.py`, a new adapter and platform family) is on UKG Pro Recruiting (formerly
UltiPro), a shared ATS hosting many employers at `recruiting.ultipro.com/<tenant>/JobBoard/<guid>`.
The visible board is a client-side widget with no job data in its raw HTML, but it calls a public,
unauthenticated `POST <board>/JobBoardView/LoadSearchResults` (confirmed with a bare httpx POST, no
cookie or token). `Top`/`Skip` pagination is real — a second page differs from the first, and a
`Skip` past the end returns an empty list — and `totalCount` gives the full count; `Top=500`
returned all 36 jobs in one call. With `OrderBy` on `PostedDate` descending the list was
monotonic on this tenant, but no early-stop is used given the catalog size.

The listing carries only a short `BriefDescription`. The full description lives on the detail page
(`<board>/OpportunityDetail?opportunityId=<id>`) inside an inline
`new US.Opportunity.CandidateOpportunityDetail({...})` JS call whose argument is plain JSON, parsed
with `json.JSONDecoder().raw_decode` so nested braces inside the description can't break it. That
page is also what a person can open, so it is the job's `url` (the search POST is not). The listing
`PostedDate` agrees with the detail's to the millisecond, so `fetch_detail` never overrides it.

Location: each opportunity has a list of structured `Locations` with an `Address` (city, state
`Code`, country `Code` such as `USA`). `LocalizedName` is not always a place — Blue Bird has a site
named "Blue Bird South" whose address is Fort Valley, GA — so the label is built from the structured
"City, ST" when present and falls back to `LocalizedName` (needed for a bare "Remote", which has no
city/state). A multi-location job gets a joined `location_raw` and no single city/state.
`JobLocationType` (values 1/2/None seen) was not mapped to `work_arrangement`, since its meaning was
not verified against a labeled example.

### 5.22 The `brose` adapter — a static JSON file found in the page's own script, and lenient JSON-LD

**Brose** (`brose.py`) links every job's "Application login" to `career2.successfactors.eu`
(`company=brosefahrz`), which is a login-flow shell ("Career Opportunities: Sign In") with no job
content — the same dead end as ZF's and Vitesco's SAP career-site-builder links. The real source is
on brose.com itself: the career search page is a client-rendered table fed by a single static,
unauthenticated file, `/de-en/technisch/joblist.json` (found by reading the listing page's inline
`$.ajax` call; no browser was needed). It is a top-level list of 103 jobs — `{title, url, place[],
country, division[], mode, jobId}` with unique ids/urls, none `deleted`, all `lang: "en"`. `country`
is a full name ("United States of America", 24 jobs) and serves as the structured country. The
list carries no dates or descriptions, so the generic `ConfigurableJsonAdapter` listing config covers
it unchanged.

`BroseAdapter` overrides only `fetch_detail`, since the inherited one expects the detail URL to
return JSON. Each job's own page (the same brose.com URL a human opens, used as `url`) has a
schema.org JobPosting JSON-LD block with `datePosted`, structured `addressRegion`/`addressCountry`,
and the body split across four fields: `description` is only the intro, so it is concatenated with
`responsibilities`, `qualifications` and `jobBenefits` (the qualifications are where a visa statement
would live). Two traps: the JSON-LD contains raw newlines inside JSON strings, which strict
`json.loads` rejects — `normalizer.extract_job_posting_ld` now falls back to `strict=False` (a
general, safe improvement, covered by tests) — and `datePosted` is month-first ("09-25-2026"), parsed
explicitly rather than through `parse_flexible_date`. Eleven sampled jobs' dates ranged 08-27 to 09-25
with higher job ids later, so it looks real rather than a per-request "now", but it was not verified
stable across days, and several jobs share 08-27/09-01 (probably batch publishing); no early-stop. A
first run fetches all 103 detail pages, including non-U.S. ones.

### 5.23 The `rippling` adapter — a Next.js front end over a flat public API that repeats rows

**D-Wave** (`ats.rippling.com/d-wave-quantum/jobs`) is a Rippling ATS board. The page embeds its first
20 jobs in `__NEXT_DATA__`, but the page is not the source: Rippling exposes two plain JSON endpoints
with no auth or cookies. The flat legacy list `api.rippling.com/platform/api/ats/v1/board/<slug>/jobs`
returns every job in one request, and `.../jobs/<uuid>` returns one job's full record. The newer paged
v2 API (`ats.rippling.com/api/v2/board/<slug>/jobs?page=N`) was rejected after testing: its three
pages returned duplicate rows across and within pages (40 rows, 32 unique of 47), so paging it would
silently drop jobs.

`RipplingAdapter` subclasses `ConfigurableJsonAdapter` for three reasons, each confirmed live:

- **The list repeats a job once per work location** (47 rows, 37 jobs). Rows are merged by `uuid` and
  their location labels joined, so one job is one summary.
- **The list has no date and no description.** The per-job record has `createdOn` (the posting date),
  the description split across `description.role` and `description.company` (job-specific text is
  read first), `workLocations` and `department.name`. Because the list has no `posted_at`, every
  job's detail is fetched (no recency shortcut): ~40 small requests for this board.
- **Pay is in structured `payRangeDetails`** for some jobs (9 of 37) and in description text for
  others. Only per-year USD pairs with start <= end become pay text (in `extras`, so the description
  and its `content_hash` are untouched); an hourly or non-USD figure is never guessed into an annual
  dollar one.

Caveats: titles end in a requisition number ("[665]"), kept as posted. `employmentType` is kept in
`extras` only, because the collector reads employment type from the listing, which has none. A job's
location can be several strings ("Hybrid (New Haven, CT, US); New Haven, CT"); `location.py` reads
each. Booked here as a general `location.py` fix found while onboarding: a state code now also ends
at `)` or `;` ("Hybrid (Boca Raton, FL)", "Boca Raton, FL; FL" were rejected as non-U.S.). It applies
to unambiguous codes only: CA/IN/GA and the other codes that are also country codes keep the old,
narrower boundary, so "(Burnaby, British Columbia, CA)" does not become California. Measured across
all 56,939 stored jobs before shipping: exactly 3 flipped, all correct. Not fixed (separate, existing):
"Burnaby, British Columbia, CA" with no parentheses still reads as California, because Canadian
provinces are not in the non-U.S. evidence list.

### 5.24 Adding a new source

A one-time reverse-engineering step, not something that happens on every search: fetch the plain
page (`scripts/endpoint_probe.py` or curl) to check for a real JSON API or clean static HTML
first; if the site needs a browser (JS-rendered, or bot-blocked), render it once with Scrapling to
find the real card/pagination/description selectors; write the result as a static
`config/companies.yaml` entry (or, rarely, new adapter code); verify with `uv run job-hunter
source-test <key>`. From then on every future search runs the same deterministic code — no further
discovery or LLM involvement needed unless the site's markup changes.

This whole process is encoded as the **`onboard-source`** project skill (`skills/onboard-source`
— a repo-maintenance skill for extending job-hunter itself with a new employer source, distinct
from the end-user job-search skills described in §11; `.claude/skills/onboard-source` is a
symlink to the same location, installed for every `install_skill.sh` target including Hermes):
given a company name, its careers listing URL, and one sample job URL, it discovers the real
backing system, wires up (or writes) an adapter, tests it, verifies it live, and updates
`README.md`/`CLAUDE.md`. See its discovery playbook
(`skills/onboard-source/references/discovery-playbook.md`) for known ATS/platform signatures
(Workday, Oracle HCM, Lever, Phenom, SuccessFactors, ADP RM, Next.js/Nuxt/React Router hydration
data, JSON-LD, Liferay DDM) and probing techniques.

---

## 6. Collection pipeline (`collector.py`)

`Collector.search(include_seen, new_only, refresh_details, max_candidates, keywords)`:

1. Fetches all enabled companies **concurrently**, bounded by `max_concurrent_sources`.
2. Within each source, fetches detail pages **concurrently**, bounded by `max_concurrent_details`
   — but only when needed: no prior record, prior has no description, or `--refresh-details`.
3. A job whose *listing-level* `posted_at` already proves it's older than
   `max_posting_age_days` skips its detail fetch entirely (`is_recent()`, §7.4) — this is what
   makes large full-catalog sources (Apple, Ford, Stellantis) tractable.
4. Re-evaluates location using detail data — a detail page can override an ambiguous/remote
   summary location.
5. Upserts into `Storage` (dedup, `is_new`/`is_changed` via `content_hash`).
6. One source's failure never aborts other sources — caught per-company, turned into a
   `FAILED`/`UNSUPPORTED` `SourceHealth` entry. CLI exits non-zero only if *all* attempted sources
   failed.
7. Some sources (Apple, Stellantis: confirmed sorted newest-first) stop *paginating* early once
   postings are provably stale; Ford/DENSO's Oracle HCM listing is *not* reliably date-sorted, so
   it always fetches its full catalog. `mark_missing`'s `stale_before` parameter prevents an
   early-pagination-stop source from falsely marking jobs "closed" just because it stopped looking
   for them.
8. `health.py`'s `detect_count_anomaly` flags (never fails) a source whose job count drops >70%
   from its last non-zero count (that baseline advances only on a clean `ok` run).

### Partial collection and rate limits

- A terminal 429 or WAF challenge (after retries) raises `RateLimitError` (`http_status`, `url`,
  `retry_after_seconds`) instead of a generic `AdapterError`.
- Adapters register what they have fetched so far: `begin_listing()` returns a list the base class
  registers (per `fetch_summaries()` call), and `keep(batch)` extends `adapter.kept` page by page.
  Not registering is valid and means "nothing to salvage".
- On any listing failure (`RateLimitError`, timeout, other exception) the collector keeps
  `adapter.kept`, deduplicated, and runs it through the normal detail/location/upsert path. The
  source is recorded as `warning` with `failure_kind` (`rate_limited`/`timeout`; none for other
  exceptions), never calls `mark_missing`, and does not advance the non-zero count baseline (only a
  clean `ok` run does). `failed` is used only when nothing was kept; `failure_kind`/`http_status`/
  `retry_after_seconds` are still filled when known.
- `collection.source_timeout_seconds` (default 1200; `None` disables) bounds the listing phase of one
  source only, not detail fetching.
- `render_radar.py` shows "Rate limited"/"Timed out" badges in Collection Issues, extends the
  stale-source fallback to `failed`, or a `warning` that stopped early (carries a `failure_kind` or an
  `error_type`; count-drop warnings still get none), and lists such sources (those that stopped early
  and kept partial results) as `rate_limited_sources` in its `--result-json`. The pipeline
  manifest copies that list, and a pipeline that would be `complete` with any rate-limited source
  ends `partial`. `source-status` is unchanged: `failure_kind` lives in the archive, not SQLite.

### 6b. Background collector (`background.py`)

`job-hunter collect start [--companies A,B] [--slow]` spawns a detached process
(`python -m job_hunter.background`) running `Collector.search()` and returns immediately with JSON
`{started, pid, state, log}`. It refuses to start while a live collector is recorded; a recorded
run whose PID is dead (`abandoned`) does not block a new start.

- **State file:** `data/collect/state.json` (`CollectState`), written atomically after every source
  event; log at `data/collect/collector.log`. Fields: `run_id`, `pid`, `pid_start_time`, `status`
  (`running`/`complete`/`stopped`/`failed`), `slow`, `companies_filter`, `started_at`,
  `updated_at`, `completed_at`, `archive`, `error`, and `sources[]` (`source_key`, `company`,
  `status` pending/running/ok/warning/failed/unsupported/skipped, `job_count`, `message`,
  `error_type`, `failure_kind`, `http_status`, `retry_after_seconds`, `attempted_at`,
  `finished_at`). A `running` state whose PID is dead is reported as the derived status `abandoned`.
- **Locks:** the runner holds only `run_lock("collector")`, never the shared `"job-hunter"` lock, so
  refilter, review and render stay available during a collection. `cleanup --apply` refuses
  (`RunLockHeld`) while the collector lock is held; a dry run is unaffected.
- **Archive:** the runner never writes an archive mid-run. On normal completion (not stopped) it
  writes the final archive at the path a foreground `search --archive` run would use
  (`archive_path(None, ...)`, i.e. `data/searches/default_<date>.json`, with the companies suffix
  when `--companies` was given). The runner writes it under the shared `job-hunter` lock; if the
  lock is busy it does not wait and writes a `collect-final` named archive instead.
- **`collect status [--json]`:** prints `N/M sources finished`, lists sources that stopped early (rate-limited/timed-out/errored; reason, HTTP status, kept jobs) and failed sources; exit `2` with a message if no
  collection was ever started.
- **`collect stop`:** cooperative. SIGTERM goes to the live collector; in-flight sources finish,
  not-yet-started sources are skipped, status ends `stopped`, and no archive is written.
- **`snapshot`:** builds an archive on demand from what is stored so far. It writes a minimal
  archive containing only FINISHED sources in `source_health` (including rate-limited/timed-out
  reasons) to its own filename `data/searches/collect-snapshot_<date>.json` (with a `__companies-...` suffix when the run was `--companies`-scoped; deliberately not the
  default archive's name, so it never clobbers a real same-day foreground archive), holding the
  shared `job-hunter` lock only for that short write (exit `2` with an "in progress" message if a
  pipeline/review/cleanup run holds it). It then runs `scripts/refilter_archive.py --no-report` on
  it to rebuild candidates from SQLite and prints the path plus the next command:
  `job-hunter pipeline --no-scrape --search <path>` (add `--review` to score new jobs). Exit `2` if
  there is no state file or no source has finished yet.
- **Slow mode:** `--slow` uses `settings.collection.background` (defaults: 1 source at a time, 30 s
  delay between sources; see the comment in `config/settings.yaml`).
- **Non-goal:** no scheduling. Collection is started by hand; nothing re-runs it.

---

## 7. Filtering pipeline, in order

### 7.1 Location eligibility (`location.py`'s `evaluate_location`)

Returns `LocationDecision` (`us_eligible`, `confidence`, human-readable `evidence`). Precedence,
in order: structured country/state fields → explicit "remote in the U.S." phrasing → U.S. state
name/abbreviation → explicit "United States" text → recognized non-U.S. country/city list → bare
"remote" with no U.S. evidence rejected as low-confidence. Ordering exists specifically to avoid
wrongly excluding/including multi-location or ambiguous-remote postings.

### 7.2 Sponsorship detection (`sponsorship.py`'s `evaluate_sponsorship`) — informational only

Same deterministic-detection pattern as location, but **never a filter** — `passes_prefilter`
never calls it. Sets `Job.visa_sponsorship` to `available`/`not_available`/`unmentioned` plus
`sponsorship_evidence`. Uses a curated phrase list (not a bare `"sponsor"` substring — confirmed
false positives on PACCAR/Hyundai/Valeo copy). Not-available phrases checked before available ones
(so "GM DOES NOT PROVIDE...SPONSORSHIP" can't be miscounted). Descriptions are stripped of HTML
tags before matching. Defaults to `unmentioned` when nothing matches.

`job-hunter reevaluate-sponsorship` re-runs this against every stored job's existing description,
no network — used after a phrase-list change, or to backfill jobs whose source was failing when
`visa_sponsorship` was added.

### 7.3 Prefilter (`prefilter.py`'s `passes_prefilter`)

Order of checks:
1. `job.us_eligible` must be true.
2. `exclude_title_terms` checked against `title` only.
3. `exclude_terms` checked against the **full** `title + department + description` text.
4. Positive match — `keywords` (from `--keyword`) if given, else
   `target_title_terms + target_domains` — checked against **title + department only, never
   description**. This is deliberate: full-description matching let boilerplate/optional-bullet
   text inject an irrelevant target term (confirmed on live postings). `department` stays in scope
   because it's curated structured metadata, not marketing prose.
5. A keyword search only ever *narrows* — exclude terms and U.S. eligibility still apply on top.
6. **Soft exclude** (`soft_exclude_terms`) — checked against **title+department only** (never the
   description, unlike `exclude_terms` — confirmed on live data that description-wide soft-exclude
   matching produces false positives, e.g. Ford's EV "vehicle platform architectures" description
   text vs. the Apple chip-org "platform architecture" postings the term was meant to catch). A
   match is rejected *unless* title+department also contains one of the separately-curated
   `strong_relevance_terms` — deliberately not a reuse of `target_domains`, since that list already
   contains the broad terms (`validation`/`verification`/`simulation`) that caused the false
   positives this mechanism exists to catch. Both fields empty by default, populated only via
   human-approved suggestions from `scripts/suggest_exclusions.py` — see
   `docs/feedback-exclusion-plan.md`.

**Structured decisions, not a bare bool:** the actual logic lives in `evaluate_prefilter()`,
returning a `PrefilterDecision` (`passes`, `rule: PrefilterRule`, `term`, `rescued_by`) — the same
verdict-plus-evidence pattern `location.py`/`sponsorship.py` already use, instead of collapsing
straight to true/false. `passes_prefilter` is a thin `.passes` wrapper, unchanged for every
existing caller. This is what lets `scripts/diff_profile.py` (`docs/profile-diff-plan.md`) explain
*why* a job's candidacy changed between two profiles, not just that it did — though short-circuit
evaluation means `rule`/`term` name the *decisive* check in the order above, not an exhaustive list
of every check that would also have failed.

`relevance_score` is a cheap keyword-count heuristic used only for ordering, never gating — final
semantic scoring is always the LLM review step.

There is **no default candidate cap** — `--max-candidates` is an explicit opt-in. (There used to
be an automatic 3×-recommendation-count cap; removed once the title/department-scoped prefilter
brought typical U.S.-eligible match counts down from ~3,100+ to ~50-150/day, small enough for full
sequential local-LLM review.)

Candidates are sorted **newest-first** (not by `relevance_score`), so an interrupted review has
already covered the freshest postings.

### 7.4 Recency (`prefilter.py`'s `passes_recency` / `is_recent`)

Deterministic, no LLM: excludes a job whose known `posted_at` is older than
`search.max_posting_age_days` (default 30). A job with **no** discoverable `posted_at` is kept,
not excluded — its age can't be determined, and dropping it would look identical to a source
outage.

---

### 7.5 Missed-job diagnostics and near-miss discovery

**Finding.** A Ford posting (id 71202) was collected, U.S.-eligible and recent, yet rejected `no_positive_match`. The
positive gate matches exact phrases as substrings of title + department; the department was empty; and description
matching was removed from the gate on purpose (7.3). Title terms such as `vehicle test` do not match "Vehicle
Calibration & Test".

**Measurements.** Pool of 13,948 eligible/recent jobs: 733 pass, 12,160 are rejected. Across all eligible jobs, 61%
(13,472 of 21,886) have an empty department, and 42 sources are 100% empty. Ford's feed fills no department-like field (verified dead end), so the title is often
the only signal.

**`job-hunter why-missed <ref>`** (`why_missed.py`, `vocabulary.py`, `active_pool.find_jobs`; read-only: every query goes
through a `mode=ro` SQLite connection, including `raw_active_jobs(..., readonly=True)`, so it never creates, migrates
or writes the database). `ref` resolves in order: `source_key:job_id`; then, for a URL, the stored canonical URL equal
after normalizing (scheme/host case, `www.`, trailing `/`, fragment, `utm_*`-style tracking parameters; query-less
only when that is unique), then an id token from its query values or last digit-bearing path segment (a Workday
`_R…`/`_JR…` tail, a UUID, Apple's whole `digits-digits` id) equal to a stored `job_id`, then equal to an id token of a
stored canonical URL (a token shared by several jobs of one source is ignored). The query-less compare applies only
to a ref with no non-tracking query (`/jobs?gh_jid=9` never resolves to a stored `/jobs?gh_jid=1`), and on a host no
stored job uses only distinctive id shapes (UUID, Workday tail, `digits-digits`) may match, never a plain number; then a bare job id; then part of the
title. A URL never falls through to a title match. Not-found or ambiguous exits 2; a not-found URL names its likely
source (same stored host, else a source key in the host) with its last `source_health` row and the `source-test`
command. It walks the stages (collected, location, recency, prefilter, archive membership) and names the
first failing one. For a `no_positive_match` rejection it suggests title terms (annotated when an earlier stage also
blocks the job); each gain is computed by the real
`evaluate_prefilter` over the rejected pool using a widened profile copy, ranked by gain, with a "broad" flag on terms
that would admit many jobs. The profile is never edited.

**`job-hunter near-misses`** (`near_miss.py`). Scans `no_positive_match` rejects, strips boilerplate from the
description, and scores by distinct strong terms (>= 3 to report). Output: `data/near-miss/<timestamp>.html`/`.csv`
with vocabulary hints (same literal-title-substring rule and "broad" flag as `why-missed`) and a department-coverage
table; it reads the database read-only. State in `data/near-miss/state.json` records `last_scan_at`, so later scans list
only jobs first seen after it (`--all` for everything). With no state and no `--limit`, a run is capped at 100 rows.
When `--limit` or that cap drops rows, the report and stdout say how many and how to see them: `--no-state --limit N`
under `--no-state` (state unchanged, so exact); `--all --limit N` after a first run (exact: same ranking); after a
new-since run, `--all` with a larger limit (inexact: `--all` re-ranks every near-miss). State still advances past
dropped rows, since rows are ranked by score rather than age and holding the marker back would re-list the same top
rows forever. `--output-dir` and `--no-state` make a run side-effect free.

**Non-goals.** No change to the gate, no LLM, no profile writes; near-misses are never scored or added to the radar.

## 8. Persistence (`storage.py`) — SQLite, WAL mode

### 8.1 `jobs` — one row per `(source_key, job_id)`

Full normalized record (title, location fields, `us_eligible`, `location_confidence/evidence`,
`visa_sponsorship`/`sponsorship_evidence`, department, description, salary fields,
`application_deadline` (migration v6), `extras` (migration v7, JSON), `salary_tiers` (migration v8, JSON:
every range of a multi-range posting, each `{label, low, high, text}`), `content_hash`,
`first_seen_at`, `last_seen_at`, `status` [`active`/`closed`], `missing_count`). Upserted with
`is_new`/`is_changed` computed from the prior row's `content_hash`. A job is marked `closed` after
3 consecutive runs missing from a healthy source's listing (`mark_missing`); it stays `active`
otherwise — this is why previously-seen jobs surface by default (`--new-only` filters output, not
collection).

### 8.2 `runs` — one row per search invocation

`run_id`, `started_at`/`completed_at`, `status`, `sources_attempted/succeeded`, `jobs_observed`,
`candidates_returned`. **Does not** record `keyword` or an archive file path — see
`skill-split-plan.md` §4 for why archive-file resolution is done via filesystem globbing instead
of an index table.

### 8.3 `source_health` — one row per source, rolling status

`last_attempt_at`, `last_success_at`, `last_job_count`, `last_nonzero_job_count`,
`consecutive_failures`, `last_status`, `last_error_type/message`. `last_nonzero_job_count` (migration
v5) is the baseline `detect_count_anomaly` compares against: a zero-job run never replaces it, so one
empty run can't disarm the check for the next (Apple's 2026-09-30 incident).

### 8.4 `assessments` — one row per `(source_key, job_id)`, a fitness verdict

`score`, `recommended`, `matches`, `gaps`, `content_hash`, `resume_path`, `assessed_at`. Written
only by `scripts/review_with_lm_studio.py` (via `upsert_assessment`) or manually via
`record-assessment`; Python never produces a verdict itself.

**Working principle: cache validity is keyed on `content_hash` only, never on `resume_path`,
model, or rubric.** This sits alongside §7.3's false-negative-over-false-positive rule as one of
the project's deliberate, load-bearing tradeoffs, not an incidental implementation detail:
- `get_valid_assessment(source_key, job_id, content_hash)` returns the stored verdict only if the
  posting's current `content_hash` still matches — a changed posting is treated as unassessed
  again. It does **not** compare `resume_path`, model identifier, or rubric version, so updating
  your resume, switching evaluation models, or editing the scoring rubric never invalidates
  cached verdicts on its own. This is intentional (confirmed in `skill-split-plan.md` §5):
  re-scoring every previously-reviewed job just because the resume changed isn't worth the cost —
  the local model runs strictly sequentially, one job at a time, so a blanket invalidation would
  mean real, visible wall-clock time re-scoring hundreds of jobs that likely wouldn't change
  outcome. A stale cached score for an unchanged job is the accepted cost; `--force` (below) is
  the explicit, opt-in escape hatch whenever a full re-review is actually wanted.
- Every **new** review (a cache miss) is scored against the resume file read fresh at that
  moment (`review_with_lm_studio.py:244`), so newly-seen or newly-changed postings always reflect
  your current resume, even though older cached verdicts don't get retroactively updated.
- `--force` on the review script re-reviews everything regardless of cache validity.

`Collector.search()` joins `assessments` back onto each candidate as `Job.prior_assessment` (same
content_hash-matching rule), letting the skill layer report a job's known verdict without any
additional lookup.

### 8.5 `job_feedback` — one row per `(source_key, job_id)`, a human's radar-report verdict

`company`, `title`, `department`, `score` (the assessment score at the time of tagging, if one
existed), `label` (`relevant`/`okay`/`irrelevant`), `recorded_at`. **Upserted, not appended** — a
later label for the same job replaces the earlier one, so a reviewer correcting an earlier click
(e.g. "okay" reconsidered as "irrelevant") lands on one current row, never two contradictory ones.
Written only by `scripts/apply_radar_feedback.py`, from a JSON export produced by the 👍/🆗/👎
buttons and "Export Feedback" button now built into every radar report row
(`scripts/templates/radar_template.html`) — a job nobody clicks never gets a row at all, and
absence of feedback is never itself a signal in either direction. `job-hunter export-feedback`
mirrors `export-assessments` for read-only inspection (`data/job_feedback.json`,
`data/job_feedback.csv`). Read only by `scripts/suggest_exclusions.py` — `prefilter.py` never
reads this table directly, only the `soft_exclude_terms`/`strong_relevance_terms` a human approved
into `candidate_profile.yaml` from its suggestions. Full design: `docs/feedback-exclusion-plan.md`.

Since the live radar, `job_feedback` is also written by `scripts/serve_radar.py` (`POST /api/feedback`). Writes are last-writer-wins by **event time** through `Storage.apply_feedback`/`delete_feedback`: a write applies only if strictly newer than the stored label's `recorded_at` and any row in `feedback_tombstones` (migration v3; one row per untagged job, retained, cleared only by a newer label). `apply_radar_feedback.py` uses the export file's mtime as the event time, so an old export can neither overwrite a newer live label nor resurrect an untagged job; skipped entries are reported as `stale-skipped` (only when nonzero). Live saves do not refresh either file; `job-hunter export-feedback` refreshes `data/job_feedback.json` and `.csv`, and `apply_radar_feedback.py` refreshes the CSV. `suggest_exclusions.py` reads the table directly. Known limitations: (i) a new export made from a stale static page after a live change still wins, because its mtime is later than the live event; (ii) rows imported from an export carry the export file's mtime as `recorded_at`, not the import time.

### 8.5b `applications` — one row per `(source_key, job_id)`, a human-tracked application

Written by `scripts/serve_radar.py` (`POST /api/application`) and `job-hunter add-application`, both through `Storage.apply_application`. `add-application` tracks a posting job-hunter never collected: `source_key` is `manual` (`models.MANUAL_SOURCE_KEY`), `job_id` defaults to a slug of company + title (re-running with the same pair updates that row), and the snapshot comes from its `--company`/`--title`/`--url`/`--location` arguments since no `jobs` row exists; the Applications page labels these "Added manually" instead of open/closed/removed. Columns: `status` (`saved`/`applied`/`interviewing`/`offer`/`rejected`/`withdrawn`), `applied_at` (local date), `notes` (<= 4000 chars), the snapshot fields `company`/`title`/`url`/`location`/`posted_at`/`score`/`salary_evidence` (taken once at creation from `jobs`/`assessments`, then immutable), `created_at`, `updated_at`. Invariants: `saved` implies no date; the first non-`saved` status defaults `applied_at` to the server's local today; an explicit date must be a real date; a date cannot be cleared (move back to `saved` instead). Writes are last-writer-wins by event time through `application_tombstones` (migration v4; one row per deleted application, so a late write cannot resurrect it), same rule as §8.5's `feedback_tombstones`. There is no foreign key to `jobs`, so `cleanup` never deletes a row; a posting deleted by cleanup shows as "removed" on the Applications page. Rows are exported to `data/applications.json`/`.csv` (fixed columns, `updated_at DESC`; CSV cells starting with `=`, `+`, `-`, `@`, tab or CR are prefixed with `'`) after each committed live write and by `job-hunter export-applications`. A failed export refresh is reported as `export_warning` in the response and never fails or reverts the save. `data/job_feedback.json`/`.csv` are still not refreshed by live saves. The unsent-writes outbox is one shared localStorage key (`job-hunter-outbox`); with the server down and two tabs open, an unsent edit in one tab can overwrite the other tab's stored entry (each tab still retries its own from memory; the event-time rule makes duplicate sends harmless).

### 8.6 Retention/cleanup (`job-hunter cleanup`, `src/job_hunter/cleanup.py`)

None of the above tables (nor `data/searches/`/`data/profile-diff/`/`data/radar/`) ever delete
anything on their own — confirmed live (2026-09-07): 230 MB after 9 days of use, 98.5% of it the
`jobs` table's `description` column, with 4,820 of 31,965 rows already `closed` and permanently
kept. `job-hunter cleanup` (full design: `docs/retention-cleanup-plan.md`) is the deliberate,
explicit, dry-run-by-default answer:

- **Closed jobs**: `Storage.find_stale_closed_jobs(before)`/`delete_closed_jobs(before)` — a job
  is eligible once `status='closed'` and its `last_seen_at` (never touched by `mark_missing()`
  when it closes a job, so it's already exactly "last confirmed present," no migration needed) is
  older than `settings.retention.closed_job_after_days` (default 10). Deletion **cascades** to
  that job's own `assessments`/`job_feedback` rows — an explicit choice, not an oversight: neither
  table has a real foreign key to `jobs`, but a deleted job's history has nowhere else to attach.
  `Storage.vacuum()` (a thin `VACUUM` wrapper) runs afterward unless `--no-vacuum` — `DELETE` alone
  only frees pages for internal reuse, it does not shrink the file on disk.
- **Reports**: `cleanup.py`'s `classify_report`/`scan_reports`/`select_reports_to_delete` match
  only the *exact* filename shapes `diff_profile.py` (`{TIMESTAMP}.html`, both the current
  US-Eastern format and the older bare-UTC one it replaced — both genuinely generated, neither
  hand-named), `refilter_archive.py` (`archive-{slug}_{date}-{TIMESTAMP}.html`), and
  `render_radar.py` (`{slug}_{date}.html`) themselves produce — confirmed live against
  `data/profile-diff/soft_exclude_terms_removed_2026-09-05.html` and
  `data/profile-diff/default_2026-08-31_original-116.html`, two real hand-named files that must
  never be swept up by an age-based glob and are correctly excluded by construction. Eligible
  files are grouped by `(kind, slug)` — a plain `diff_profile.py` report has no slug of its own
  and forms one ungrouped series instead — sorted newest-first by mtime, and only a file *outside*
  the `settings.retention.keep_latest_reports_per_slug` most-recent-per-group (default 2) **and**
  older than `settings.retention.report_after_days` (default 15) is deleted; either condition
  alone is not enough.
- **Safety**: dry-run by default (`--apply` required to actually delete anything); with `--apply`,
  a pre-delete export (exactly what's about to be removed — full job/assessment/job_feedback rows,
  deleted report paths) is written to `data/cleanup-exports/{UTC-timestamp}.json` first, since a
  deleted row/file can't be re-queried afterward to build that record retroactively (skip via
  `--no-export`). `--jobs-only`/`--reports-only` scope to one half only.

`feedback_tombstones` and `application_tombstones` rows are not deleted by cleanup, and `applications` rows are never deleted by cleanup (they carry their own snapshot of the posting).

---

## 9. CLI reference (`job-hunter`, via `cli.py`)

| Command | Key flags | Purpose |
|---|---|---|
| `search` | `--companies` (omit for every enabled company — there is no separate `--all-companies` flag; that was a parsed-but-dead no-op, removed 2026-09-18), `--include-seen`/`--new-only` (mutually exclusive), `--refresh-details`, `--max-candidates`, `--keyword`, `--json`, `--output`/`--archive` (mutually exclusive), `--verbose`, `--debug` | run the collector; `--archive` writes the deterministic `data/searches/{slug}_{date}.json` path (`search_archive.py`'s `archive_path()`) |
| `doctor` | — | environment sanity check (Python version, venv, config load, DB open, resume presence, required packages, DNS, headless-browser note) |
| `source-status` | — | prints `source_health` rows |
| `source-test` | `company` (key) | live healthcheck of one adapter |
| `db-stats` | — | active/closed job counts, run count, source count |
| `export` | `--format json` | dumps all `active` jobs |
| `record-assessment` | `--payload <json>` | manually write one assessment (content_hash always server-derived from the stored job, never caller-supplied) |
| `export-assessments` | — | dumps + writes `data/assessments.json` |
| `export-feedback` | — | dumps + writes `data/job_feedback.json` (§8.5) |
| `export-applications` | — | dumps + writes `data/applications.json` and `.csv` (§8.5b) |
| `add-application` | `--company --title --url [--status --applied-at --notes --location --job-id]` | tracks an application to an uncollected posting (`source_key` `manual`) and rewrites the exports (§8.5b) |
| `resume-files` | `--resume PATH` | prints the resolver's JSON (§11.2): `master_resume`, `master_resume_source`, `personalization`, `personalization_warning`, `personalization_problems`, `personalization_company_rules` (with `--company NAME` or `--jd`), `role`, `personalization_role_rules` (with `--role TITLE` or `--jd`), `cover_letter_sample`, `review_evidence`; exits 2 with guidance if no resume exists or only the example resume does |
| `contact` | — | validates the profile's `contact:` block and prints it as JSON plus derived `first_name`/`last_name`; exits 2 listing missing/placeholder fields (§11.2) |
| `export-jd` | `source_key job_id` | writes (or reuses) the job's JD text file under `data/output/<Company>/` and prints `{path, relative_path, created, prompt}`; exits 1 for an unknown job or one with no description (§11.2) |
| `reevaluate-sponsorship` | — | re-runs sponsorship detection against stored descriptions, no network |
| `resolve-search` | `--search`/`--keyword` (mutually exclusive) | prints which `data/searches/*.json` archive resolves for a given keyword (or the newest overall with neither flag) — the same resolution `review_with_lm_studio.py`/`render_radar.py` use internally; see §11 and `docs/skill-split-plan.md` §4 |
| `cleanup` | `--apply` (default off — dry run), `--no-vacuum`, `--jobs-only`/`--reports-only` (mutually exclusive), `--no-export` | deletes closed jobs and old generated profile-diff/radar reports per `settings.retention.*` (§8.6, `docs/retention-cleanup-plan.md`); writes a pre-delete export before `--apply` actually removes anything |
| `pipeline` | `--keyword`, `--companies`, `--limit`, `--new-only`, `--refresh-details`, `--max-candidates`, `--skip-review`, `--skip-radar`, `--no-scrape`, `--review` | search → review → radar end to end as one command, writing `data/runs/<run_id>/manifest.json` at every stage (`docs/pipeline-refilter-stale-source-plan.md`). `--no-scrape` skips the live search and instead refilters an already-resolved archive against SQLite + the current profile (rejected together with `--companies`); its own `--review` defaults **off** (opposite of normal mode's `--skip-review` opt-out) |
| `collect start` | `--companies`, `--slow` | spawn the detached background collector (§6b); prints `{started, pid, state, log}`; refuses if a live collector is recorded |
| `collect status` | `--json` | per-run progress, rate-limited/timed-out and failed sources; exit `2` if no collection was ever started |
| `collect stop` | — | cooperative stop (SIGTERM to the live collector) |
| `snapshot` | — | build `data/searches/collect-snapshot_<date>.json` from what the collector has stored so far, refilter it, print the next command (§6b); exit `2` if no state or no finished source |
| `pipeline-status` | `--run <id>` (default: newest run overall) | prints a pipeline run's manifest as JSON; exit `2` if `status` is `failed`/`model_unavailable` |

Exit codes: `0` success; `2` on config/validation error or (for `search`) zero sources succeeded;
`source-test` returns `1` if the healthcheck itself reports failed/unsupported.

**`--project <path>` / `$JOB_HUNTER_ROOT`** — a global flag available on *every* `job-hunter`
subcommand (registered on both the root parser and each subparser, so it works whether given
before or after the command token — `job-hunter pipeline --project X` and `job-hunter --project X
pipeline` both work) — resolves and `chdir`s into the given project root once, before any relative
config/data path is touched, the same convention `git -C <path>` uses. Falls back to
`$JOB_HUNTER_ROOT`, then the current directory (unchanged behavior for anyone already running from
the repo root). Every **operational** `scripts/*.py` entry point accepts the identical flag via
`rootutil.add_project_argument()` — `apply_radar_feedback.py`, `assessments_to_csv.py`,
`check_lm_studio.py`, `diff_profile.py`, `refilter_archive.py`, `render_radar.py`,
`review_with_lm_studio.py`, `suggest_exclusions.py`. Confirmed exceptions, by design, not oversight: `endpoint_probe.py`
(diagnostic probing tool), `prototype_tfidf_broad_match.py` (prototype, no operational contract),
`search_to_csv.py` (a pure stdin/stdout-shaped converter with no project-relative path to
resolve); and the hook/installer plumbing — `claude_profile_hook.py`, `hermes_profile_hook.py`,
`install_hermes_hook.py` — which take the project root as a *positional* argument instead, since
each runtime's own hook-invocation convention (or `install_skill.sh`'s own shell wrapper) already
supplies it that way, not via a `--project` flag a human types. This is what makes every command
in this section, and every operational script above, safe to run without first `cd`-ing into the
repo; the exceptions above are the complete, current list — re-verify with `grep -L
add_project_argument scripts/*.py` before trusting it, since new scripts get added over time.

---

## 10. Scripts (`scripts/`)

| Script | Role |
|---|---|
| `review_with_lm_studio.py` | Sends each not-yet-cached U.S.-eligible candidate to a local model (LM Studio OpenAI-compatible API), **one at a time, strictly sequential**, persisting each verdict immediately (§8.4). `--input` (search JSON; if omitted, resolved via `--keyword`/newest-overall), `--keyword` (resolve `--input` by slug), `--config` (LM Studio connection), `--limit` (cap *new* reviews), `--force`, `--status` (print remaining/cached counts, no model calls, no changes). Strict JSON-schema validation of the model's verdict (`ModelVerdict`) — rejects malformed responses rather than coercing them. |
| `render_radar.py` | Pure presentation: joins a search archive + `data/assessments.json` into a single-page HTML report — Strong (≥75)/For-review (50-74) groups, a five-step score-color gradient across the whole 50-100 range plus a `[New]` tag, sponsorship tags, plus a leading "Collection issues" section listing every source that run's `source_health` marked non-`ok` (failed/warning/unsupported, with its message), sorted failed-first. Never re-derives a score, with one disclosed exception: for a `failed` source or a `warning` that carries a `failure_kind` (rate-limited/timed-out; never `unsupported`, never a count-drop `warning`), merges that source's current active/eligible/prefilter-passing/recency-passing jobs from SQLite (`active_pool.source_jobs()`) into the rendered candidate pool, extending its Collection Issues note with how many jobs came from the fallback and when it last actually succeeded — never rewrites the archive file, only the rendered HTML (§4.3 of `docs/pipeline-refilter-stale-source-plan.md`). `--search` (optional — if omitted, resolved via `--keyword`/newest-overall), `--assessments`, `--output` (defaults from the search filename's stem), `--title`, `--keyword`, `--new-days` (default 10), `--no-collection-fallback` (disable the merge, default on). |
| `assessments_to_csv.py` | Human-readable `data/assessments.csv` from the assessments store. |
| `search_to_csv.py` | Human-readable CSV from a search JSON archive. |
| `endpoint_probe.py` | Manual tool for inspecting a candidate scraping endpoint before wiring up a new adapter config. |
| `install_skill.sh` | Symlinks (`--link`, the default) or copies (`--copy`) all nine skill directories (`job-hunter`, `job-scout`, `job-reviewer`, `job-radar`, `job-feedback`, `onboard-source`, `resume-generator`, `outreach-writer`, `salary-compare`) into `~/.hermes/skills/`, `~/.claude/skills/`, `<repo>/.claude/skills/`, and/or `~/.config/opencode/skills/`. `--update` replaces a stale install (a symlink whose target no longer matches the current source, or a `--copy` whose content has diverged) instead of leaving it alone; `--uninstall` removes a previously-installed skill/hook (for `--hermes`, also unregisters `install_hermes_hook.py`'s `config.yaml` entry); `--dry-run` prints what would happen without touching the filesystem. |
| `claude_profile_hook.py` | Claude Code `PostToolUse` adapter for the candidate-profile diff hook — reads `tool_input.file_path` from stdin JSON, delegates to `job_hunter.hook_adapter`. Always exits 0 (`PostToolUse` is advisory-only, fires after the tool already ran). Invoked by `.claude/settings.json` via `scripts/run_profile_hook.sh "${CLAUDE_PROJECT_DIR}"` — a portable POSIX-`sh` launcher (docs/agent-runtime-audit.md's "Claude hook coverage" finding) that finds `uv` itself and falls back to a clear stderr diagnostic (then, best-effort, bare `python3`) instead of the shell failing outright with "command not found" when `uv` isn't on the invoking process's `PATH` — before this script (or `hook_adapter.run_diff`'s own `shutil.which("uv")` check, which only covers the *second*, inner `uv run` call that runs `diff_profile.py`) ever gets a chance to run at all. |
| `hermes_profile_hook.py` | Hermes `post_tool_call` adapter for the same hook — reads `tool_input.path`, same `job_hunter.hook_adapter` delegation, same `extra.status in {"error","blocked"}` skip-on-failed-edit check and final `print("{}")` as before this round, just no longer duplicating the path-matching/subprocess logic inline. |
| `serve_radar.py` | Opt-in localhost live radar (GET `/`, `/applications`, `/api/state`, `/api/feedback`, `/api/applications`; POST `/api/feedback`, `/api/application`, `/api/jd`, `/api/shutdown`); loopback by default; unauthenticated. Never writes `data/radar/`. Application saves refresh `data/applications.json`/`.csv` (failure reported as `export_warning`); handler socket timeout 15 s. |
| `measure_resume.py` | Renders an HTML resume/cover letter in headless Chromium at US Letter with 0.5" margins and prints JSON (`status` `ok`/`underflow`/`overflow`, `pages`, `last_page_fill_pct`, `fill_pct`, `content_height_px`, `delta_lines`, `guidance`); `--target-pages` (1, 1.5, 2), `--save-pdf OUT.pdf`, `--project`. Needs `playwright`/`pypdf` (base dependencies) plus a one-time Chromium download (§11.2). |
| `log_resume.py` | Appends one row to `data/output/resume_log.csv` (`--file --company --date` required; `--role --url --fill --pages --iterations` optional; `--project`). Formula-looking cells are prefixed with `'`. |
| `render_applications.py` | Renders the live Applications page (`/applications`) from `Storage.export_applications()` plus each posting's current state (open/closed/removed); imported by `serve_radar.py`, not a standalone deliverable. Client script: `templates/applications_ui.js`; shared outbox engine: `templates/radar_live_sync.js`. |
| `apply_radar_feedback.py` | Ingests a radar report's exported feedback JSON into `job_feedback` (§8.5), upserting by `(source_key, job_id)`. `--file <path>` is optional (omitted: auto-resolves the newest `radar-feedback-*.json` in `~/Downloads`). Applies each entry at the export file's mtime and skips entries older than a live change/tombstone (reported as `stale-skipped` only when nonzero). Refreshes `data/job_feedback.csv` afterward. See `docs/feedback-exclusion-plan.md`. |
| `suggest_exclusions.py` | Suggests safe `soft_exclude_terms` candidates from `job_feedback`'s `irrelevant`-tagged titles — n-gram frequency (`--min-support`, default 2) filtered against a protected set (every `assessments` row scoring ≥50, plus explicit `relevant`/`okay` labels; an `irrelevant` label always overrides that job's own stale score for this check). Prints a per-term diff preview against a real archive (default newest, or `--search`/`--keyword`) showing exactly what it would exclude and what `strong_relevance_terms` would rescue. Below-`--min-support` (single-occurrence) candidates are shown separately, not silently omitted. **Never writes to `candidate_profile.yaml`** — suggestions only. |
| `diff_profile.py` | Preview-only: compares two `CandidateProfile`s — `--before`/`--after` (two saved YAML files) or the real on-disk profile plus an in-memory `--add field:term`/`--remove field:term` patch (never written back) — against every stored, `us_eligible`, recency-passing job, using `evaluate_prefilter` directly. Reports retained/still-excluded/gained/lost counts, a per-job before/after reason, and existing assessment/`job_feedback` context (a lost job someone tagged `relevant`/`okay` is flagged loudly). `--keyword` replaces `target_domains`/`target_title_terms` exactly like `search --keyword` does — not a narrowing of them, so testing an edit to either field under `--keyword` correctly shows no effect. Reads via a genuine read-only SQLite connection, not `Storage`. No `--apply` — preview only. `--output` (HTML path, default `data/profile-diff/{YYYY-MM-DD-T-HH-MM-SS}.html`, filename timestamp in US Eastern local time via `_report_timestamp`; the report's own `evaluated_at` field stays UTC). See `docs/profile-diff-plan.md`. |
| `refilter_archive.py` | Applies (not preview-only, unlike `diff_profile.py`): rebuilds an already-collected search archive's `candidates` from SQLite's current `status='active' AND us_eligible=1` job pool, scoped to the sources that *succeeded* in that archive's own `source_health` (not merely attempted — see the source-scoping note below) — **no network/adapter call**. For after editing `candidate_profile.yaml` and wanting an existing archive/report to reflect it without a fresh `search`. `--search`/`--keyword` resolve the archive exactly like every other script (`search_archive.resolve_search_path`); `--keyword` also serves as the positive-match override, identical semantics to `search --keyword`. Recomputes recency against wall-clock *now*, not the archive's original collection time. **Rebuilds from SQLite rather than narrowing the archive's own previous `candidates`** — the original design did the latter and was found to be a one-way ratchet: once a `soft_exclude_terms` edit dropped a job from `candidates`, its data was gone from the file, so a later *loosening* edit (a new `strong_relevance_terms` override, a removed exclude term) had nothing left to restore and silently produced no effect. Every job observed by any run is persisted in SQLite regardless of prefilter outcome (`collector.py` upserts before prefilter runs), so this is always possible offline — the same "stored, `us_eligible`, recency-passing job" universe `diff_profile.py` already previews against. One consequence: a candidate's title/description reflects the latest content SQLite has for it (from any run), not a frozen snapshot from this archive's original collection, matching the tool's pre-existing recency-recomputation philosophy. Restricting to the archive's own source scope prevents an old, dated archive from silently gaining a company's jobs just because that company was onboarded later. Prints `N removed, M gained` (not just a net count) so a loosening and tightening edit in the same profile change are both visible. Rewrites only `candidates` and `summary.prefilter_candidates`/`stale_excluded`; every other field (`jobs_observed`, `source_health`, `run` metadata) is left untouched since it describes collection, not filtering. `--output` (default: overwrite the input archive in place). Unless `--no-report`, also writes an HTML gained/lost report to `data/profile-diff/archive-{search_stem}-{YYYY-MM-DD-T-HH-MM-SS}.html` (e.g. `archive-default_2026-09-06-2026-09-06-T-21-36-05.html`; filename timestamp in US Eastern local time via `diff_profile.py`'s shared `_report_timestamp`, imported rather than duplicated) — reuses `diff_profile.py`'s `_e`/`_fmt_posted_date`/`_job_tags` helpers and its identical click-to-feedback export JS, but through its own separate, simpler HTML template with **no "Profile terms" word-diff section**: unlike `diff_profile.py`, which diffs two actual `CandidateProfile` objects and can show `+added`/`-removed` terms per field, this script only ever loads one (the current on-disk) profile and diffs two *job snapshots* (an old archive vs. today's live SQLite pool) against it, so there's no second profile to compute a term diff from. Source scoping only counts a source as in-scope when its `source_health` entry in the archive did **not** record it as `failed`/`unsupported` (opt-out on known failure, not opt-in on known success — a row with no `status` field at all stays in scope) — fixed 2026-09-07 after a live case where a `stealth_html` source failing with "the 'stealth' dependency group is not installed" during an archive's own run still had older `active` jobs in SQLite from an unrelated earlier success, which the old "present in `source_health` at all" scoping pulled back in as spurious "Gained" entries with zero connection to any actual profile edit. Its own SQLite query moved to `src/job_hunter/active_pool.py`'s `raw_active_jobs()` once `render_radar.py`'s stale-source fallback needed the identical query for one source at a time — a behavior-preserving refactor, every existing test still passes unchanged. Invoked as an optional step in the `job-radar` skill (now via `job-hunter pipeline --no-scrape`, see §11), never automatically. |

`src/job_hunter/search_archive.py` is the shared module behind both flags above and the CLI's
`resolve-search`: `slugify()`, `archive_path()` (forward direction — compute where `search
--archive` will write), and `resolve_search_path()` (reverse direction — given an optional
`search` path or `keyword`, find the right existing archive by globbing `data/searches/`, newest
by mtime). One implementation shared by `cli.py`, `review_with_lm_studio.py`, and
`render_radar.py` — see `docs/skill-split-plan.md` §4 for why this replaced an earlier
"maintained pointer file" design.

---

## 11. Agent/skill layer

Eight independently-invocable skills under `skills/`, each with its own canonical `SKILL.md` (see
`docs/skill-split-plan.md` for the design rationale and the sequence/flow diagrams). Every skill's
frontmatter carries `name`/`version`/`description` (top-level, unchanged in position — see
`docs/skill-frontmatter-and-hook-plan.md` §3.1 for why `version` stays there rather than nesting
under `metadata`, a real conflict between Hermes's spec, which requires it top-level, and Claude's
strict claude.ai-upload allowlist, which this project doesn't use), `compatibility`,
`metadata.job_hunter.stage`/`metadata.hermes.tags`, and a `## Contract` section (Input/Output,
stated once, not re-explained through the procedure). No `license:` field — this project is
deliberately unlicensed. A skill's `version` bumps on any content change (minor for a new
documented capability, patch for wording/robustness only — see `CLAUDE.md`'s "Working in this
repo").

- **`job-scout`** — normalizes keyword args, runs `job-hunter search --archive`, reports source
  health and the `prefilter_candidates` count. `references/troubleshooting.md` (moved here from
  the old single skill) covers `doctor`/`source-status`/`source-test` and the `stealth_html`
  ToS-exposure note.
- **`job-reviewer`** — resolves which archive to review (explicit `--keyword`/`--search`, or the
  newest overall as a cold-start-only default — see below), runs `review_with_lm_studio.py`,
  reports reviewed/cached counts. `references/scoring.md` (moved here) is the rubric embedded in
  the review script's prompt. Resuming an interrupted run is just re-invoking with the same
  `--keyword`/`--search` — the script's own per-job persistence (§8.4) makes this correct with no
  extra logic.
- **`job-radar`** — resolves the same way, compiles the text summary (Strong ≥75 / For-review
  50-74, `[90+]`/`[80+]`/`[New]` tags), runs `render_radar.py`, publishes/updates the artifact if
  the runtime supports it. Safe to re-invoke at any time, including mid-review — it always
  reflects exactly what's been reviewed so far and reports `never_reviewed` transparently. Each
  rendered row also carries 👍/🆗/👎 relevance-feedback buttons and a floating "Export Feedback"
  button (§8.5, `docs/feedback-exclusion-plan.md`) — a job nobody clicks is never assumed to be
  anything, in either direction.
- **`job-hunter`** (orchestrator) — a thin wrapper around `job-hunter pipeline`/`pipeline-status`
  (§9, `pipeline.py`), the Python-owned command that actually sequences search → review → radar
  and writes a durable `data/runs/<run_id>/manifest.json` at every stage, rather than three
  separately-inlined commands the skill used to sequence itself. Also documents `--no-scrape
  [--review]` — refilter an already-resolved archive against the current profile with no new
  scrape, review defaulting **off** in this mode (opposite of normal mode's `--skip-review`
  opt-out). Cites `job-radar`'s tiering/tagging/disclaimer text by step number rather than
  restating it (a ~200-word near-duplicate block, identified and removed — see
  `docs/pipeline-refilter-stale-source-plan.md` §9). Still runs its command as a direct CLI
  invocation, not by invoking the other skills as sub-calls — cross-runtime support for one skill
  invoking another isn't guaranteed across every runtime `install_skill.sh` targets.
- **`onboard-source`** — a repo-maintenance skill (extending `job-hunter` itself with a new
  employer source), not an end-user job-search skill. Lives at `skills/onboard-source` (moved from
  `.claude/skills`-only; `.claude/skills/onboard-source` is now a symlink to it), installed for
  every `install_skill.sh` target including Hermes.
- **`job-feedback`** — a separate, occasionally-invoked loop, never part of a `job-hunter` run: runs
  `apply_radar_feedback.py` (ingest any newly-exported radar/profile-diff feedback JSON),
  `suggest_exclusions.py` (turn every recorded `job_feedback` label, old and new, into per-field
  term suggestions against the *current* profile — all six filtering fields, not just
  `soft_exclude_terms`), and `diff_profile.py` in check mode (diff the current on-disk profile
  against the last-accepted baseline snapshot, regardless of whether the change came from an
  approved suggestion or a hand-edit made entirely outside this conversation). Two explicit
  stop-and-confirm points, never inferred from silence: which suggested terms (if any) to write
  into `candidate_profile.yaml`, and whether to accept the shown diff as the new baseline
  (`--accept-baseline`; `--rollback-baseline` undoes one level). See
  `docs/feedback-exclusion-plan.md` and `docs/profile-diff-plan.md`.

**Resolution rule, load-bearing across all three stage skills:** an explicit `--keyword` always
wins and points at a specific historical run regardless of what's run since; omitting both
`--keyword` and `--search` resolves to the newest archive of any keyword, which is a genuine
cold-start convenience ("I don't know/care which run") and *not* a resume guarantee — a skill that
already knows its own keyword (job-scout always does) must pass it forward explicitly rather than
relying on this default, or a later unrelated search could silently redirect it.

### 11.1 Example invocations

Skill names below are shown slash-command style (`/job-hunter ...`), the convention every runtime
`install_skill.sh` targets recognizes once installed; the CLI/script line under each is the exact
command that invocation runs, for a runtime with no slash-command layer or for running by hand.

**Full pipeline, profile-driven (no keyword) — search, review everything, render, one command:**
```
/job-hunter
```
```bash
uv run job-hunter pipeline --project "$CLAUDE_PROJECT_DIR"
uv run job-hunter pipeline-status --project "$CLAUDE_PROJECT_DIR"   # poll/inspect afterward
```
(`pipeline` sequences search → review → radar itself and writes `data/runs/<run_id>/manifest.json`
at every stage — no separate keyword/path threading needed the way the old three-command sequence
required, since one Python-owned command already knows exactly which run it started.)

**Full pipeline, with keyword(s)** — multi-word phrases stay single entries:
```
/job-hunter ADAS
/job-hunter ADAS or Robotics or "Product Technical Leader"
```
```bash
uv run job-hunter pipeline --project "$CLAUDE_PROJECT_DIR" --keyword "ADAS,Robotics,Product Technical Leader"
```

**You edited `candidate_profile.yaml` and want the report to reflect it, no new scrape:**
```
/job-hunter --no-scrape
/job-hunter --no-scrape --review    # also score whatever the refilter surfaces as new/changed
```
```bash
uv run job-hunter pipeline --project "$CLAUDE_PROJECT_DIR" --no-scrape [--review] [--keyword "..."]
```
Refilters an already-resolved archive against SQLite + the current profile (no network), writes
both an updated radar report and the gained/lost diff report `refilter_archive.py` already
produces. Review defaults **off** here — the opposite default from plain `pipeline` mode, an
explicit, disclosed asymmetry (§9, `docs/pipeline-refilter-stale-source-plan.md` §4.2). Not
combinable with `--companies` (refiltering re-evaluates an archive's own already-attempted source
scope, not a fresh company selection).

**Search only — no review or render yet:**
```
/job-scout ADAS
```
```bash
uv run job-hunter search --project "$CLAUDE_PROJECT_DIR" --json --archive --keyword ADAS
```
Archives `data/searches/adas_{date}.json`, reports source health + `prefilter_candidates`. Stops
there — nothing scored or rendered.

**Start (or resume) reviewing a specific keyword's archive:**
```
/job-reviewer --keyword ADAS
```
```bash
uv run python scripts/review_with_lm_studio.py --project "$CLAUDE_PROJECT_DIR" --keyword ADAS
```
Resolves to the newest `adas_*.json` archive and reviews whatever isn't already cached.
**Interrupted?** Re-invoke this exact same command — already-scored jobs are skipped automatically
(§8.4), so resuming is not a separate operation, it's just calling it again.

**Check review progress without reviewing anything:**
```
/job-reviewer --status --keyword ADAS
```
```bash
uv run python scripts/review_with_lm_studio.py --project "$CLAUDE_PROJECT_DIR" --status --keyword ADAS
```
No model calls, no changes — prints remaining/cached/total counts (useful before committing to a
long run, or to confirm a prior run actually finished).

**Review one specific historical archive by exact path**, bypassing keyword resolution entirely —
e.g. an older day's run, when the newest archive for that keyword isn't the one you want:
```
/job-reviewer --search data/searches/adas_2026-08-20.json
```
```bash
uv run python scripts/review_with_lm_studio.py --project "$CLAUDE_PROJECT_DIR" --search data/searches/adas_2026-08-20.json
```

**Render/update the radar report, standalone, at any point — including mid-review:**
```
/job-radar --keyword ADAS
```
```bash
uv run python scripts/render_radar.py --project "$CLAUDE_PROJECT_DIR" --keyword ADAS
```
Always reflects exactly what's been reviewed so far; re-running overwrites the same output
file/artifact — "update the radar" is just "call this again," nothing to sync.

**Cold start — no known keyword, just want whatever's most recent:**
```
/job-reviewer
/job-radar
```
```bash
uv run python scripts/review_with_lm_studio.py --project "$CLAUDE_PROJECT_DIR"
uv run python scripts/render_radar.py --project "$CLAUDE_PROJECT_DIR"
```
Both resolve to the newest archive of any keyword. This is a convenience for "I don't know/care
which run," **not** a resume guarantee — see the resolution rule above before relying on it to
pick up a specific run you know you started.

**Find out which archive a keyword resolves to, without running or reviewing anything:**
```bash
uv run job-hunter resolve-search --project "$CLAUDE_PROJECT_DIR" --keyword ADAS
uv run job-hunter resolve-search --project "$CLAUDE_PROJECT_DIR" --search data/searches/adas_2026-08-20.json   # echoes it back verbatim
uv run job-hunter resolve-search --project "$CLAUDE_PROJECT_DIR"                                              # newest archive overall
```

**Close the loop on radar feedback and/or a profile edit** — after tagging jobs in a radar report
(or a profile-diff report — both export the identical feedback JSON shape) and clicking Export, or
after any `candidate_profile.yaml` change made by hand, with no feedback file involved at all:
```
/job-feedback
```
```bash
uv run python scripts/apply_radar_feedback.py --project "$CLAUDE_PROJECT_DIR"            # ingest any newly-exported feedback JSON
uv run python scripts/suggest_exclusions.py --project "$CLAUDE_PROJECT_DIR"               # per-field term suggestions from all recorded feedback
# ... stop and ask which suggestions (if any) to apply, then make minimal edits to candidate_profile.yaml ...
uv run python scripts/diff_profile.py --project "$CLAUDE_PROJECT_DIR"                      # check mode: diff current profile vs. last-accepted baseline
# ... stop and ask before accepting ...
uv run python scripts/diff_profile.py --project "$CLAUDE_PROJECT_DIR" --accept-baseline    # only on explicit confirmation
```
A routine check-in with nothing new to ingest and no profile change reports "nothing changed" and
stops — this is a safe, idempotent skill to invoke any time, not only right after tagging jobs.

---

### 11.2 Resume and outreach (skills + JD export)

Two skills, `resume-generator` and `outreach-writer`, turn a collected job plus the owner's master
resume into a tailored resume (HTML + PDF) and outreach copy (email, LinkedIn message, cover letter). Python owns
retrieval and mechanics; the skills own the writing. No Word/`.docx` path, no hook, no MCP.

**Data layout** (personal inputs under git-ignored `config/resume/`, generated outputs under git-ignored `data/`):

- `config/resume/main_resume_<YYYY-MM-DD>.md` - master resume; optional siblings
  `cover_letter_<YYYY-MM-DD>.md` (writing sample), `Review_Evidence_<YYYY-MM-DD>.md`, and
  `personalization.md`.
- `data/output/<Company>/` - JD files (`JD_<Company>_<Title>_<YYYY-MM-DD>[_N].txt`) and everything the
  skills generate for that company.
- `data/output/resume_log.csv` - one row per generated resume (`Date, Company, Role, Job_URL,
  Fill_Pct, Pages, Iterations, Resume_File`).

**Resolver** (`src/job_hunter/resume_source.py`, `job-hunter resume-files [--resume PATH]`).
Precedence: explicit `--resume` > newest `config/resume/main_resume_<YYYY-MM-DD>.md` > the profile's
`resume_path` fallback. "Newest" is the date in the *filename*, never mtime; names that do not match
or hold an impossible date are ignored. The same function serves the local-LLM reviewer. Output JSON:
`master_resume`, `master_resume_source` (`explicit`/`dated`/`profile`), `personalization`,
`personalization_warning`, `cover_letter_sample`, `review_evidence` (`personalization`, the sample and the
evidence file are each a path or `null`). A `personalization.md` that still has a line starting with
`TEMPLATE-NOT-CUSTOMIZED` (the shipped example's sentinel) is withheld: `personalization` is `null` and
`personalization_warning` says why, so an unedited copy of the example never steers real output. Exit 2 when
nothing resolves, or when only the repo's example resume (`.example.` in the name) is found: generation
never runs from placeholder text.

**Contact** (`contact:` block in `config/candidate_profile.yaml`, model `ContactInfo`): `name` and
`email` required; `phone`, `linkedin`, `github` optional and omitted from the header when empty.
`job-hunter contact` prints the values plus derived `first_name`/`last_name`, or exits 2 listing every
missing field and every value that is still the example placeholder. The skills stop on exit 2 rather
than invent details.

**JD export** (`src/job_hunter/jd_export.py`, `job-hunter export-jd <source_key> <job_id>`). Writes
`JD_<Company>_<First4TitleWords>_<YYYY-MM-DD>.txt` under `data/output/<Company>/`. Filename parts are
sanitized to `[A-Za-z0-9_-]` (non-ASCII letters are dropped, not transliterated). File layout: title
line, location line, optional department line; then a `Summary` block (`Posted`, `Job ID`, `Job URL`,
`Source`); then `Description` (HTML converted to plain text; scripts/styles dropped; header values
collapsed to one line); then `Pay & Benefits` only when salary evidence exists. Identical content the
same day reuses the file (`created: false`); a changed description gets the next numbered file
(`_2`, `_3`, ...), so the JD an earlier resume was tailored to is never overwritten. `prompt` is
`Use the resume-generator skill on <relative_path>`. Writes are atomic.

**`POST /api/jd`** (`serve_radar.py`): body `{"source_key", "job_id"}` only (`extra="forbid"`); the
browser never supplies a path or text. Replies `200 {ok, path, created, prompt}` with a
*project-relative* `path` (an absolute path never leaves the server), `404` unknown job, `409` job has
no description, `500 internal error` (no path in the message). Reuses every existing POST guard
(Host, Origin, Content-Type, size limit, body drain). No outbox: a failed export is shown, not queued.
The live radar's per-row **Resume** button calls it, copies the prompt to the clipboard and shows
where the JD was saved; the static report has no button.

**`POST /api/shutdown`** (`serve_radar.py`): body `{}` only (`extra="forbid"`), through the same POST
guards as every other route (Host, Content-Type 415, Origin 403, Content-Length, size limit, body drain);
GET is 404. Only honored when the server is bound to loopback (`is_loopback_bind`: 127.0.0.0/8, `::1`,
`localhost`; wildcard binds such as `0.0.0.0`/`::` are not loopback): otherwise `403
{"ok": false, "error": "shutdown disabled on non-loopback bind"}` and the server keeps running. On success it
replies `200 {"ok": true}` first, then a short-lived thread calls `server.shutdown()`; `main()` prints
`Stopping.`, closes the socket and releases `run_lock("radar-server")` exactly as on Ctrl+C. A repeated
request is a no-op. The live radar page's **Stop server** button (not on the Applications page or the
static report) confirms, POSTs it outside the outbox, then shows a `Stopped` status pill, stops polling and
retry timers, and leaves unsent edits in the localStorage outbox.

**`measure_resume.py` / `log_resume.py`**: see the scripts table (§10) for flags and JSON fields. Both
take `--project`. `measure_resume.py` needs `playwright` and `pypdf` (base dependencies) plus a one-time
`uv run playwright install chromium` (`--with-deps` on a bare Linux host). If either is missing it
prints the install commands and exits 2 (a missing input file exits 1). The default test suite skips
the browser test when Chromium isn't installed. Page fill is measured on the machine that renders the PDF;
fonts differ between operating systems, so re-measure per machine.

**Personalization model.** The owner steers every run two ways: free text in the request itself (page
size, emphasis, omissions, tone, recipient name, extra facts) and an optional
`config/resume/personalization.md` with `## all`, `## resume-generator` and `## outreach-writer` sections,
started from the tracked, fake-valued `config/resume/personalization.example.md`. The skills carry no
personal or employer-specific content, so they are portable to any user; conditional per-employer rules
(for example "name a client only when applying to that client") live in `personalization.md`, and legacy
`<!-- NOTE (tailoring rule) -->` comments inside a master resume are still honored at the same precedence.
Precedence, highest first: integrity rules > the current request > `personalization.md` > skill
defaults. A request instruction applies to that run only, and the skills never edit
`personalization.md`. Integrity rules are not overridable: no fabricated experience or metrics, no
invented recipient names or contact details, nothing that contradicts the master resume, and output stays
inside the job-hunter output folder. Format rules (page size, bullet counts, summary length, the
Technical Skills block, role cutoff) are overridable defaults, and the skills report honestly when a
changed target does not fit.

**Skill contracts.**

- `resume-generator` - input: a JD file path or pasted JD (required), optional free-text instructions,
  `--project`. Output: `<LastName>_CV_<CompanyTag>_<RoleToken>_<PageSuffix><YYYY-MM-DD>.html` and `.pdf`
  beside the JD (`<CompanyTag>` is the short tag `job-hunter resume-files` returns as `company_abbrev`:
  initials of a multi-word folder name, a one-word name kept whole, legal suffixes skipped; a
  `[abbrev: SHORT] Company_Name` bullet in `personalization.md` overrides it; the folder keeps the full name), one `resume_log.csv` row, and a report of paths, pages, fill and applied
  personalization. Next: `outreach-writer`.
- `outreach-writer` - input: a JD (file, company folder or pasted), which deliverable(s) (email, LinkedIn
  message, cover letter, both), optional free-text instructions, `--project`. Output in `data/output/<Company>/`:
  `<LastName>_Email_<CompanyTag>_<YYYY-MM-DD>.txt`, `<LastName>_LinkedIn_<CompanyTag>_<YYYY-MM-DD>.txt` and `<FirstName>_CL-<CompanyTag>-<RoleToken>_<YYYY-MM-DD>.pdf`
  (plus `.html` build artifact and `.txt` copy), and a report of word counts and applied
  personalization. It stops when `resume-files` or `contact` fails.

**Browser extension (separate repo).** The one-click extension ("Just Fill it!") lives in
`../auto_apply_extension` and depends on this package by path. It saves the page it is on as a JD file through
`jd_export.write_numbered_text` (same reuse/numbering rule as `export_jd`), reads `config/resume/*` and the
profile's `contact:` block, writes PDFs into `data/output/<Company>/` and appends `data/output/resume_log.csv`
(its token and draft files stay in its own repo). See that repo's README for its design.

---

## 12. Performance notes

- Skipping a detail fetch for a listing-level-provably-stale job (§6, point 3) is what makes large
  full-catalog sources (Apple, Ford, Stellantis) tractable at all.
- Apple/Stellantis additionally stop *paginating* early once postings are provably stale
  (confirmed sorted newest-first); Ford/DENSO's Oracle HCM listing is not reliably date-sorted, so
  it always fetches its full catalog regardless.
- `max_concurrent_sources` / `max_concurrent_details` bound total concurrency; per-source detail
  concurrency is independent of cross-source concurrency.
- Review is deliberately **sequential**, never parallel, against the local model — a design
  constraint of the local-LLM setup, not a Python-side limitation.
- **Measured effect** (2026-08-29, full pipeline): Apple dropped from ~4,529 jobs / 227 pages to
  **1,420 jobs / 71 pages in ~4.5s**; Stellantis from 1,006 jobs / 11 pages to **600 jobs / 6 pages
  in ~10.7s** — both with identical final candidate counts to a full, unoptimized fetch.
- **A correctness trap this creates, and how it's avoided:** a source that stops paginating early
  will never see its own already-stale postings again. Naively, `mark_missing()` would then treat
  every such job as "missing" and close it after 3 runs, even if still live on the real site, just
  outside the window that source now looks at — this is exactly what `stale_before` (§6, point 7)
  exists to prevent, by freezing such a job's last-known status instead of falsely closing it.

---

## 13. Setup and local-only files

- `config/candidate_profile.yaml` and any `config/*resume*` file (except the checked-in
  `config/resume.example.md`) are gitignored — personal by design, never committed. Bring a resume
  as a `.md` file anywhere under `config/` matching that pattern (e.g. `config/my_resume.md`), then
  point `resume_path` at it. `config/resume.example.md` is a fully fictional placeholder (fake
  name, contact info, employers) showing the expected format, including an optional per-employer
  tailoring-note HTML comment the review script's prompt can use.
- `config/lm_studio.yaml` (copied from `config/lm_studio.example.yaml`, also gitignored)
  configures `review_with_lm_studio.py`'s connection to a local LM Studio server (`base_url`,
  `model`, `temperature`, `timeout_seconds` — §10). Requires LM Studio's Developer tab > Start
  Server running locally (or reachable on the LAN) before `job-reviewer` can score anything.
- The company catalog's history: started from 22 originally requested companies, gained Woven by
  Toyota (onboarded later), and dropped Audi and Mercedes-Benz entirely (neither ever had a working
  endpoint) — 21 total, then grown steadily via the `onboard-source` skill (§5.24) with each new
  company's live count, mechanism, and any caveats recorded in its own row/subsection under §5.2 —
  see that section (or `uv run job-hunter source-status`) for the current, authoritative count
  rather than a number restated here that would only go stale again.

---

## 14. Glossary

- **Candidate** — a `Job` that passed location + prefilter + recency; what gets sent for review.
- **Assessment** — a persisted LLM verdict (score/recommended/matches/gaps) for one job+content
  version, keyed by `(source_key, job_id)`, valid only while `content_hash` still matches.
- **content_hash** — fingerprint of a job's normalized content; drives `is_changed` detection and
  assessment cache validity everywhere in the system.
- **Prefilter** — the deterministic title/department positive-match gate (`passes_prefilter`);
  distinct from recency and location, and from the LLM's own semantic scoring.
- **Recency window** — `search.max_posting_age_days` (default 30); a job with no determinable
  `posted_at` is kept, never dropped, for lack of evidence.
- **is_new / is_changed** — "not seen before" / "content changed since last seen" — properties of
  collection history, unrelated to a posting's actual `posted_at` age (see the `[New]` radar tag,
  which is about posting recency, not collection novelty).
- **Archive** — a `job-hunter search --archive` output at the deterministic
  `data/searches/{slug}_{date}.json` path; permanent, never overwritten across different
  keywords/days.
- **Radar** — the rendered HTML report from `render_radar.py`, one per archive.
- **Soft exclude** — `soft_exclude_terms`: a title+department-scoped exclude, overridden by
  `strong_relevance_terms`; distinct from `exclude_terms` (absolute, full-description, no
  override) — see §7.3.
- **job_feedback** — a human's 👍/🆗/👎 click on a radar report row; upserted per `(source_key,
  job_id)`, feeds `suggest_exclusions.py`'s candidate generation but never read by `prefilter.py`
  directly — see §8.5.
- **Prefilter decision** — the `PrefilterDecision` (`passes`/`rule`/`term`/`rescued_by`) returned
  by `evaluate_prefilter`, the structured verdict `passes_prefilter` wraps down to a bool; what
  `diff_profile.py` uses to explain *why* a job's candidacy changed, not just that it did.

### Page themes (`radar.theme`)

`src/job_hunter/theme.py` resolves `--theme` > `settings.radar.theme` > `auto` and packages
`scripts/templates/themes/{forest.css,forest-dawn.css,offer.js}` into a `ResolvedTheme(name, css,
script_html)`. The radar appends `css`/`script_html` to its `__LIVE_STYLE__`/`__LIVE_SCRIPT__` token
values; the Applications page uses a `__THEME_CSS__` token before `</style>` and appends the script
to `__SCRIPTS__`. `auto` is empty, so default output is byte-identical (golden tests). The config
block is `<script type="application/json" id="mf-config">` with keys `theme`, `firstName`, `role`,
`pay`, `when`, escaped with `json_for_script`; `offer.js` writes every dynamic string with
`textContent`. The live pages dispatch `window` event `jobhunter:application-status`
(`detail: {status: "offer", key}`) after the server acknowledges a save that newly reached `offer`
(`RadarLive.isNewOffer`); the theme listens and shows the celebration unless offer mode is off.

The masthead vision card is a mail notification (`aside.mf-offer.mf-mail`) that expands into the
offer email; sender text is fixed (`Hiring Team - Your future employer`), subject/preview/body come
from the `mf-config` block. A zero-height spacer (`.mf-mail-gap`) before the first stats block is
sized by `syncGap()` so the expanded card never covers it (32 px below the card). A real offer event
and the preview button call `JobHunterTheme.announce()` (a `#mf-toast` banner for about 1.8 s, the
masthead card hidden meanwhile, then the celebration); `celebrate()` stays immediate and is what
**Accept offer** uses. Nothing runs while offer mode is off.

Applications "inbox" layer: `load_applications_assets(name, templates_dir=None) -> (css, script_html)`
returns the contents of `applications.css`/`applications.js` (empty for `auto`; rejects unknown names and
style/script terminators); `render_applications.py` appends the CSS to `__THEME_CSS__` and the script after
`offer.js`, so the radar never ships it. Display only: it never changes a status, count or saved value, and
builds nodes with `textContent`. It adds `html.mf-apps`, `p.mf-tag` after the h1, `span.mf-badge[data-s]`
inside each `.app-main` (before `.app-sub`), `span.mf-ribbon` as an offer row's first child and
`button.mf-compare` in its `.app-controls` (copies a `salary-compare` prompt; falls back to showing it in
`#live-notice` when the clipboard is blocked). A MutationObserver on `#app-rows` keeps rows in step with the
page's own `data-status` updates. Under `forest-dawn` only, it also adds `html.mf-dawn` and a `div.mf-dusk` as the first child of `#mf-bg`, and sets `--mf-rise` on `<html>` (0.1 when no row is saved/applied/interviewing/offer, else the furthest stage 1-4 divided by 4; rejected/withdrawn do not count) so the sun rises and the dusk overlay fades as the pipeline advances. Heading, count-chip labels and the empty state are swapped for themed text
and restored when `offer.js` dispatches `window` event `jobhunter:offer-mode` (`detail.off`) on its toggle.
