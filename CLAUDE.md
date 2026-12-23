# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Job Hunter: manual Python collector for employer career sites. Normalizes postings, applies a
strict U.S.-eligibility filter, persists history in SQLite, emits a compact JSON candidate bundle
for an LLM agent (`skills/job-scout`/`job-reviewer`/`job-radar`, or the `skills/job-hunter`
orchestrator) to score against a resume. Doesn't schedule searches or apply to jobs.

Collection is config-driven HTTP/HTML fetching, with one exception: `stealth_html`
(`src/job_hunter/adapters/stealth_html.py`) drives a real headless stealth browser (Scrapling) for
sources with no plain anonymous endpoint — either bot-blocked (`astemo`: Cloudflare Turnstile) or
JS-rendered content (`google`). Using it is a disclosed choice to defeat anti-automation controls
(real ToS exposure, not solved by "it's public data") — don't reach for it by default; every other
adapter stays plain httpx. See `docs/SPEC.md` §5.8. A blocked/challenged page there must never read
as the end of a listing: `request()` raises (never returns empty HTML) and `strict_pagination` makes
an empty continuation page or an exhausted `max_pages` raise, so a partial run is a `warning` that
keeps its jobs and closes none (it used to be reported `ok` and `mark_missing` aged out the rest).

**Before reaching for `stealth_html`, always check for a real backend behind a blocked/skinned
front end** — a real job link, not a guess, is what reveals it:
- GM: looked Cloudflare-blocked like Astemo; actually a public unauthenticated Workday API. Dropped the adapter.
- Stellantis: JS-`onclick` pagination capped scraping at ~10 jobs; real backend is ADP Recruiting Management, a public two-call handshake (`adp_recruiting.py`). Dropped `stealth_html` too.
- Apple: assumed browser-only; plain HTML actually server-renders a full JSON snapshot (`window.__staticRouterHydrationData`, needs one extra unescape). No browser needed.
- OpenAI: marketing site genuinely Cloudflare-challenged, but the real ATS is Ashby (`jobs.ashbyhq.com/openai`, public posting API), zero-auth.
- Anthropic: NOT on Ashby despite the obvious-looking URL (`jobs.ashbyhq.com/anthropic` 404s) — it's Greenhouse (`job-boards.greenhouse.io/anthropic`).
- Roche: front end works fine unblocked, but each job's `applyUrl` points to a public Workday CXS API with the full global catalog vs. the front end's one-category-at-a-time view. A working front end isn't a reason to stop looking either.
- YC (`workatastartup.com`): looked login-gated (bare `curl` gets 406/302, easy to mistake for needing `stealth_html`) — a real browser-shaped `Accept` header alone flips it to a clean unauthenticated 200. Its Inertia.js pages embed a full JSON snapshot in a `data-page` HTML attribute (same shape as Apple's hydration data, single `html.unescape` instead of Apple's double JS-string unescape) — no browser needed, and even the job-detail page is public; only "Apply" itself redirects to a YC account login. Also job-hunter's first true multi-employer aggregator: `company` comes from each job's own `companyName`, not the fixed `companies.yaml` entry (`ycombinator.py`'s adapter sets it per item — every other adapter sources `company` from config only, confirmed by reading `collector.py`/`base.py` before assuming a framework change was needed). Confirmed live that `?page=`, `?jobs_page=`, `?offset=`, `?cursor=`, `?after=`, `?p=`, `?limit=`, `?per_page=`, and `?query=` all return byte-identical results on this route — a real 200 with real job cards still isn't proof a param does anything (see Molex below); deeper results live behind a client-side search this adapter doesn't chase, so it honestly collects only the first page.

Related trap: **an endpoint good for scraping isn't always safe to hand a human as `url`.** GM's
Workday CXS API and Ford/DENSO's Oracle HCM REST API are JSON endpoints, not browsable pages —
opening them just shows JSON. Fix: decouple `fetch_detail`'s API url from the human-facing `url`
(`workday.py` reconstructs the CXS url from `externalPath`; `json_api.py` gained an opt-in
`public_url_template` for Ford/DENSO). New JSON-API adapters: ask whether `url` is human-openable
or only `fetch_detail`-parseable.

A 200 response with plausible job cards doesn't prove a query param filtered anything — Molex
(koch.avature.net) ignored every guessed param and only revealed its real one (`732_format=...`)
via a one-time Playwright drive to observe its own form-redirect URL. Only two *different* facet
values producing two *different* result sets proves a filter is real. Conversely, not every
Radancy/TalentBrew site hides a different backend — Toro's is genuinely plain server-rendered
HTML; confirm by finding real job cards in the raw response, don't assume from branding.

Division of responsibility is load-bearing: **Python owns networking, normalization, persistence,
health, and location filtering; the agent skill owns evidence-based resume scoring.** Don't move
scoring into Python or retrieval into the skill.

## Safe testing — NEVER overwrite real data

- Smoke tests and pipeline test runs must write to a temp output dir (e.g. `--out-dir $(mktemp -d)`) or use a `--dry-run` flag. Never write to the real daily archive or radar HTML.
- Before any run that writes reports or archives, list the target paths and check whether they exist with `ls -la <exact path>`. Report the result truthfully.
- Output filenames must reflect filters such as `--companies` and `--project`.
- `serve_radar.py` tests/smoke runs use a temp project (`--project`); never point one at the real `data/` for experiments.
- Generated resumes/JDs, `config/resume/*` and the `contact:` block are personal data: never commit them or paste them into tests/docs (use obviously fake values like `Jane Doe`/`jane@example.com`).

## Commands

```bash
uv sync --all-extras                   # runtime + dev + `stealth` extra, in ONE command
uv run playwright install chromium     # once: resume/cover-letter PDFs
uv run scrapling install               # once: only for stealth_html sources
uv run job-hunter doctor               # environment/config sanity check
uv run job-hunter search                # run all enabled sources
uv run job-hunter search --json --output data/latest_search.json
uv run job-hunter search --companies honda,toyota --new-only
uv run job-hunter collect start --slow          # background collection (state: data/collect/state.json)
uv run job-hunter collect status [--json]
uv run job-hunter collect stop                  # cooperative: in-flight sources finish
uv run job-hunter snapshot                      # archive from what's stored so far; then: pipeline --no-scrape --search <path>
uv run job-hunter source-status         # per-source health from SQLite
uv run job-hunter source-test honda     # healthcheck one adapter live
uv run job-hunter db-stats
uv run job-hunter why-missed ford:71202     # why wasn't this job in the radar? stage-by-stage, plus title terms that would admit it
uv run job-hunter near-misses               # report rejected jobs that look relevant from their description + vocabulary hints
uv run job-hunter export --format json
uv run python scripts/check_lm_studio.py  # is the configured LM Studio server actually reachable right now?

uv run pytest                           # full suite (fixtures only, no network)
uv run pytest tests/test_adapters.py::test_name   # single test
uv run pytest -m "not live"             # skip tests marked live (network-dependent)
uv run ruff check .
```

`playwright`/`pypdf` are base dependencies; `stealth` is the only extra (opt-in, ToS exposure). `uv sync`
makes the venv match exactly what's requested, so a bare `uv sync` or a single `--extra X` **removes**
the other extras — always sync with `--all-extras`. Browser binaries live in a shared cache and survive
syncs. Tests use saved response fixtures in `tests/fixtures/` and never hit the network unless marked
`live`. Setup requires `cp config/candidate_profile.example.yaml config/candidate_profile.yaml`
before most commands will find a profile (falls back to the example file otherwise).
`config/settings.yaml` is git-ignored (local choices such as `radar.theme`); the committed template is
`config/settings.example.yaml`, which `load_settings()` falls back to when the local file is absent.

## Architecture

**Pipeline:** `cli.py` → `Collector.search()` (`collector.py`) → per-company `JobAdapter` →
normalize → `location.evaluate_location()` → `prefilter.passes_prefilter()` → `Storage` upsert →
ranked `SearchResult` JSON.

- **`config.py`** — loads/validates three YAML files via pydantic: `config/settings.yaml`
  (collection tuning, DB path), `config/companies.yaml` (per-employer adapter selection),
  `config/candidate_profile.yaml` (title/domain terms, exclusions, resume path). An `unsupported`
  adapter entry *must* carry `unsupported_reason`, enforced by a model validator — a company with
  no verified endpoint and no viable `stealth_html` path stays `unsupported`, never faked data.

- **`adapters/`** — one class per ATS platform family (`workday.py`, `lever.py`, `ashby.py`,
  `greenhouse.py`, `oracle_hcm.py`, `phenom.py`, `successfactors_rmk.py`, `html_paginated.py`,
  `html_multi_index.py`, `discovered_api.py`, `stealth_html.py`, `adp_recruiting.py`, `apple.py`,
  `eightfold.py`, `successfactors_rmk_v2.py`, `bosch.py`, `zf.py`, `csod.py`, `icims_attract.py`,
  `dayforce.py`, `smartrecruiters.py`, `paycom.py`, `paylocity.py`, `ultipro.py`, `brose.py`, `rippling.py`,
  `ycombinator.py`, `jobright_minisite.py`), registered in
  `adapters/__init__.py`'s `ADAPTERS` dict, selected via `companies.yaml`'s `adapter` key. All
  inherit `JobAdapter` (`adapters/base.py`): retry-with-backoff `request()` (429/500/502/503/504 +
  network/timeout, honors `Retry-After`), default `healthcheck()`. Adapters implement
  `fetch_summaries()` (required), optional `fetch_detail()`. A terminal 429/WAF raises
  `RateLimitError` (`http_status`, `retry_after_seconds`); paginating adapters register their
  accumulator with `begin_listing()` (or `keep(batch)` per page) so a rate limit keeps earlier pages.

  `json_api.py`'s `ConfigurableJsonAdapter` is a generic JSON-listing kernel driven by
  `companies.yaml` config (`list_url`, `items_path`, `fields`); several adapters are thin
  subclasses:
  - `oracle_hcm.py` adds pagination (`config: {paginate: true, total_path: ...}`) — Oracle's finder syntax caps page size below some sites' full count.
  - `ashby.py` (OpenAI) is a one-line alias, no bespoke code — the public posting API returns everything flat (full `descriptionHtml`, structured address fields, `workplaceType` → `work_arrangement` via generic opt-in `fields.work_arrangement`).
  - `greenhouse.py` (Anthropic): `content` comes back HTML-entity-double-encoded — `fetch_detail` unescapes once, same shape `apple.py` handles.

  HTML adapters use `selectolax` with CSS-selector config instead of schema paths;
  `posted_at_selector` covers per-card dates (`normalizer.parse_display_date`).
  - `html_paginated.py`'s `fetch_detail` always checks for schema.org JobPosting JSON-LD (`normalizer.extract_job_posting_ld`) regardless of config, using its `datePosted`/`employmentType` without overriding `description_selector`'s find.
  - `html_multi_index.py` (HRI) adds a fallback tried only when JSON-LD finds nothing: a `publicationDate` inside an inline Liferay `JobOfferData` JS object (`normalizer.parse_liferay_publication_date`). Feeds `passes_recency` with no exemption, so most of HRI's postings filter out as stale by design.

  Use `scripts/endpoint_probe.py` (or curl) to inspect a candidate endpoint before wiring a new
  adapter — never hand-invent a shape. When real content/pagination only exists post-JS (or params
  are silently ignored, e.g. Honda's `start`/`num` vs. real `from`/`s`), render once with Scrapling
  (`stealth_html`'s `AsyncStealthySession`) to discover the real DOM/links, then hardcode as static
  config — browser as a one-time discovery tool, not a runtime dependency (`docs/SPEC.md` §5.20).

  Rippling ATS boards (`ats.rippling.com/<slug>/jobs`, D-Wave) are a Next.js skin over a public flat list
  at `api.rippling.com/platform/api/ats/v1/board/<slug>/jobs` that repeats a job once per location (47
  rows = 37 jobs), plus a per-job record with the date, description and pay; the paged v2 API duplicates
  rows across pages, so don't page it. Reusable lesson: after onboarding, compare unique `job_id` count
  to row count, and audit `us_eligible=0` location strings for real U.S. places (that is how the
  `)`/`;` state-boundary gap in `location.py` was found).

  `CERTIFICATE_VERIFY_FAILED` on a site that opens in a browser usually means the server omits its
  intermediate certificate (Harman): set `extra_ca_file` to that PEM (`base.source_client`), never
  turn verification off.

  Other lessons: a static frontend Bearer token embedded in plain HTML (not from a login endpoint)
  is safe to reuse, same category as Ashby's public key (`bosch.py`). When one CSS class holds
  several different fields' values, match by an adjacent label's text, not `:nth-of-type`
  (unreliable — counts among *all* siblings of the tag, not just same-class ones; BMW's
  `.rtltextaligneligible` via `successfactors_rmk_v2.py`'s `_parse_job_layout_tokens`). The same
  ATS platform can wear different templates per customer (BMW/VW both SuccessFactors RMK Job2Web,
  one server-rendered, one client-rendered) — recognize by shared static-asset hosts/paths, not
  page appearance.

- **`collector.py`** — orchestrates one search run: fetches all companies concurrently
  (`max_concurrent_sources` semaphore), fetches details only when needed (no prior record / no
  description / `--refresh-details`), concurrently per source (`max_concurrent_details`),
  re-evaluates location using detail data, upserts into `Storage`, computes `SearchSummary`. One
  source's failure never aborts others (per-company exceptions → `FAILED`/`UNSUPPORTED`
  `SourceHealth`); CLI exits non-zero only if *all* sources failed. A job whose listing-level
  `posted_at` already proves staleness skips its detail fetch (`is_recent()`, `prefilter.py`) —
  this is what made large catalogs (Apple, Ford, Stellantis) fast. Apple/Stellantis also stop
  paginating early (confirmed sorted newest-first); Ford/DENSO's Oracle listing isn't reliably
  sorted, so it always fetches the full catalog. `storage.mark_missing(stale_before=...)` prevents
  early-pagination-stop from falsely closing jobs it simply stopped looking for. See
  `docs/SPEC.md` §12.

  **A run that skips a detail fetch must reach the same answer as the run that made it.** Anything only the
  detail page states (date, employment type, the location used for eligibility, arrangement) must be carried
  forward: `extras["from_detail"]` holds `{field: [listing value, detail value]}` and is reused while the
  listing value is unchanged. Without this, later runs erased dates (so old jobs passed the recency filter).
  A new `JobDetail` field needs the same treatment.

  On any listing failure (`RateLimitError` from a terminal 429/WAF, a timeout, or another
  exception) it keeps `adapter.kept` and records a `warning` `SourceHealth` with `failure_kind`
  (`rate_limited`/`timeout`), `http_status`, `retry_after_seconds` — no `mark_missing`, count
  baseline not advanced; `failed` only when nothing was kept. `collection.source_timeout_seconds`
  (default 1200, `None` disables) bounds the listing phase only.

- **`location.py`** — `evaluate_location` → `LocationDecision` (`us_eligible`, `confidence`,
  `evidence`). Precedence: structured country/state fields → "remote in the U.S." phrasing → U.S.
  state name/abbrev → explicit "United States" text → a short allowlist of state-less U.S. metro phrases ("San Francisco Bay Area"; add here, never bare city names that exist abroad) → recognized non-U.S. country/city list (a whole "City, Region, CC" entry such as "Toronto, ON, CA" or "Barcelona, CT, ES" never counts as a state) → bare
  "remote" with no U.S. evidence rejected as low-confidence. This ordering prevents ambiguous
  multi-location/remote postings from being mis-included/excluded — read the comments before
  reordering.

- **`sponsorship.py`** — `evaluate_sponsorship`, same pattern as `location.py` but for visa stance
  (`Job.visa_sponsorship`: available/not_available/unmentioned + `sponsorship_evidence`).
  **Purely informational, never a filter** — `passes_prefilter` never calls it; a company's stance
  can change, so surface it, don't gate on it. Uses a curated phrase list, not bare `"sponsor"`
  (real false positives: PACCAR's "sponsor Key-Op program", Hyundai's "sponsors... training",
  Valeo's "sponsored sports hall"/Polish insurance phrase — none visa-related). Strips HTML tags
  before matching (Nissan's structured `<b>Sponsorship:</b> No` needs this). Not-available phrases
  checked before available ones (GM's "DOES NOT PROVIDE... SPONSORSHIP" must never hit a looser
  positive pattern). Defaults to `unmentioned` — never guess.

- **`salary.py`** — `evaluate_salary`, same evidence-based never-a-filter pattern, for
  `Job.salary_min`/`salary_max`/`salary_currency` + `salary_evidence` (+ `salary_tiers`, migration v8: ranges within 300
  chars of the first, same hourly/annual kind, are grouped, so min/max span them all and each tier keeps its Level/region
  wording; the radar dropdown lists them). One regex: a real two-number
  range (`$X` then `-`/`–`/`—`/`to` then a second number, `$` optional on the second). Validated
  against live GM/Honda/Ford/Torc postings plus the full stored pool (~9,500/~30,000 matched, no
  false positive beyond the pattern below). Never matches a bare single dollar figure (Ford's
  "$3,000"/"$1,500" benefits boilerplate isn't salary). Excludes literal `"$0.00 - $0.00"`
  (unfilled Workday template field on Caterpillar/Nissan union postings). Unescapes HTML entities
  before matching (Torc's Greenhouse postings render `—` as literal `&mdash;` inside a separator
  `<span>`). `storage.py`'s `reevaluate_salary()`/`reevaluate_sponsorship()` (also CLI commands)
  backfill stored jobs from existing description, no network — needed since `upsert_job` only sets
  these on fresh collection. Also matches `between $X and $Y` ("and" counts only right after
  "between", `$` on both sides). **Pay text outside the description:** `extras.salary_source_text(description,
  extras)` is what both the collector and `reevaluate_salary()` feed to `evaluate_salary` — the description plus
  `extras["detail"]["pay_text"]` when an adapter stored one. Apple keeps its range in the `postingFooters`
  "Pay & Benefits" entry, not `description` (only ~66 of ~5,600 stored Apple jobs had a `$` before this), so
  `apple.py` puts it in `pay_text` and drops the other footers; extras (not the description) so `content_hash` is
  unchanged and no job is re-reviewed. Existing Apple jobs need `search --companies apple --refresh-details`
  then `reevaluate-salary` to gain a salary. Another site with pay outside its description: set `pay_text`.

- **`prefilter.py`** — `passes_prefilter`'s positive-term gate matches only `job.title` +
  `job.department`, never free-text `description`. Deliberate fix: description-wide matching let
  boilerplate ("...autonomous driving technologies...") or optional "preferred" bullets inject a
  target term into unrelated postings (a GM RF-hardware role passed purely via an optional ADAS
  bullet + boilerplate). `department` stays in-gate because it's structured metadata (e.g. Honda's
  "Autonomous Tech Dev Dep"), not marketing prose. `exclude_terms` still scans full `description` —
  over-excluding is low-risk; the fix only targets the inclusion side. `relevance_score` (ordering
  only) still uses the full haystack.

  `passes_prefilter` takes an optional `keywords` override (`--keyword`): when given, *replaces*
  the profile's `target_title_terms`/`target_domains` for that run (still title+department scope);
  `exclude_title_terms`/`exclude_terms`/U.S.-eligibility stay in force. `passes_recency` is a
  separate deterministic date check (`max_posting_age_days`, default 30) — no discoverable
  `posted_at` means kept, not excluded.

  No default candidate cap (`--max-candidates` is explicit opt-in). A removed
  `recommendation.max_results * 3` cap used `relevance_score` (a coarse keyword-count heuristic) as
  tiebreaker under the old full-description gate (~74% pass rate, ~3,100+ jobs/run) — that let
  zero-relevance postings (bare "senior"/generic "validation") occupy review slots. The
  title+department-scoped gate passes ~50-150/day, small enough for full sequential local-LLM
  review. Candidates sort newest-first (not by `relevance_score`) so an interrupted review covers
  freshest postings first; final ranking is always the LLM's own score.

  Two profile fields for feedback-derived exclusions (`docs/feedback-exclusion-plan.md`):
  `soft_exclude_terms` (like `exclude_terms`, title+department only — description-wide matching
  here produced false positives, e.g. Ford's "vehicle platform architectures" vs. Apple's "platform
  architecture") is overridden whenever title+department also matches `strong_relevance_terms`
  (deliberately not `target_domains`, which already contains the broad terms —
  `validation`/`verification`/`simulation` — that caused the false positives). Both empty by
  default; populated only via human-approved `scripts/suggest_exclusions.py` suggestions.

  Gating logic lives in `evaluate_prefilter()` → `PrefilterDecision` (`passes`, `rule:
  PrefilterRule`, `term`, `rescued_by`), mirroring `location.py`/`sponsorship.py`'s structured-
  verdict pattern. `passes_prefilter` is a thin `.passes` wrapper for existing callers.
  Short-circuit evaluation: `rule`/`term` name the *decisive* check only, not every failing check.

- **`src/job_hunter/why_missed.py`** (+ `vocabulary.py`, `active_pool.find_jobs`) — deterministic, read-only
  explanation of a stored job's journey (collected, eligible, recent, prefilter, archive), with title-term suggestions
  whose gain is computed by the real `evaluate_prefilter` on a widened profile copy; never edits the profile. Lesson:
  positive matching is a substring test on title+department, so `vehicle test` does not match "Vehicle Calibration &
  Test", and 61% of eligible jobs have no department, so the title is often the only signal.

- **`src/job_hunter/near_miss.py`** — periodic human-only report of `no_positive_match` rejects whose
  boilerplate-stripped descriptions carry >= 3 distinct strong terms, with vocabulary hints and a department-coverage
  table; reads SQLite read-only (`raw_active_jobs(..., readonly=True)`); state (`last_scan_at`) in
  `data/near-miss/state.json`, and rows dropped by the 100-row first-run cap or `--limit` are counted in the report;
  never scored, merged or added to `candidates`.

- **`scripts/diff_profile.py`** — compares two `CandidateProfile`s (two saved YAMLs, or the
  on-disk profile + an in-memory `--add`/`--remove` patch never written back) against every stored
  `us_eligible`/recency-passing job via `evaluate_prefilter` directly. Reports four counts
  (retained/still-excluded/gained/lost) + terminal summary + HTML report
  (`data/profile-diff/{timestamp}.html`, local-timezone filename via `_report_timestamp`/bare
  `.astimezone()`; `evaluated_at` also converted to local time via `_local()` everywhere displayed)
  with per-job before/after reason plus any existing assessment/feedback label. Reads via a genuine
  read-only SQLite connection (not `Storage`, whose `__init__` runs migrations/commits). Maps
  `canonical_url` → `Job.url`. `--keyword` fully replaces `target_domains`/`target_title_terms`
  like everywhere else — testing a field edit alongside `--keyword` correctly shows zero effect,
  and the tool says so explicitly. Report includes a "Profile terms" section (`_field_term_diffs`:
  +added/-removed/unchanged per field) rendered as tags in the HTML. No `--apply` (see
  `docs/profile-diff-plan.md` §7) — that's about writing changes to the file, separate from the
  baseline mechanism below (a verbatim copy, never a parse/re-serialize).

  With no flags: **check mode** — diffs the on-disk profile against
  `data/candidate_profile.snapshot.yaml` (a plain-text copy of "profile as of last accepted
  baseline," so it can't damage the real file's formatting). Answers "what changed since I last
  looked" regardless of edit source. Only shows the diff, never auto-advances the baseline (an
  earlier version auto-advanced, which could silently bake in an unreviewed diff) — advancing needs
  explicit `--accept-baseline`, which keeps the replaced snapshot at `.snapshot.prev.yaml` for one
  level of undo via `--rollback-baseline` (a true swap, idempotent on repeat). The first-ever
  check-mode run bootstraps the snapshot with nothing to compare — no `--accept-baseline` needed
  for that one. See `skills/job-feedback/SKILL.md`.

- **`scripts/serve_radar.py`** — opt-in localhost live radar: GET `/`, `/applications`, `/api/state`, `/api/feedback`, `/api/applications`; POST `/api/feedback`, `/api/application`, `/api/jd`, `/api/shutdown` (loopback-bind only, replies then stops via a short-lived thread; the radar page's Stop server button) (application snapshot fields derived server-side; every UI edit sends the full record; `applied_at` can't be cleared; unknown job → 404; 15 s handler timeout; feedback untag is idempotent). Loopback by default, unauthenticated. Opens a per-request `Storage`, holds `run_lock("radar-server")`, validates writes against `jobs` (the label is client-supplied and validated; company/title/department/score are derived server-side from the `jobs`/`assessments` tables), never renders on the write path, never writes `data/radar/`; `--project` supported. Live saves don't refresh `data/job_feedback.json`/`.csv`, but each committed application write refreshes `data/applications.json`/`.csv` (`applications_export.py`'s `write_applications_exports`; CSV formula guard prefixes `'` on cells starting `= + - @` tab/CR); a refresh failure surfaces as `export_warning` and never fails or reverts the save. `scripts/render_applications.py` renders `/applications`; `scripts/templates/radar_live_sync.js` is the shared node-tested outbox engine (`tests/js/`) used by both live pages. The unsent-writes outbox is one shared localStorage key (`job-hunter-outbox`); with the server down and two tabs open, an unsent edit in one tab can overwrite the other tab's stored entry (each tab still retries its own from memory; the event-time rule makes duplicate sends harmless).
- **Cold-outreach targets** (`src/job_hunter/targets.py`, `scripts/render_targets.py`, `/targets` + `POST /api/target` in `serve_radar.py`) — ranked companies with no posting, loaded from `data/targets/*.json` (git-ignored; third-party contact emails live there) and shown on the live radar's Targets page. Each row's Resume / Cold email button writes a targeting brief to `data/output/<Company>/JD_<Company>_Product_Designer_<date>.txt` (first line is the role, so `resume-files --jd` works unchanged) and copies the matching skill prompt (`resume-generator`, or `outreach-writer` as a hyper-personalized cold email that must research the company first). Python never writes the resume or letter; rank/score/fit text is whatever the JSON says (judgment, not measured). Reads no SQLite, so it works with an empty database.
- **`src/job_hunter/theme.py`** (+ `scripts/templates/themes/`) — opt-in `forest`/`forest-dawn` page
  themes chosen by `settings.radar.theme` (`render_radar.py --theme` overrides). Pure resolver: `auto`
  returns empty strings so default pages stay byte-identical (the radar and Applications goldens
  guard this). CSS rides on existing token values (`__LIVE_STYLE__`/`__LIVE_SCRIPT__`, plus
  `__THEME_CSS__` on the Applications template) because tokens are substituted in one regex pass —
  adjacent tokens would mis-tokenise. Theme CSS uses `:root:root:root` to beat the page's dark-mode
  block. The first name is the first whitespace token of `contact.name` that is not an honorific
  (`display_first_name`), dropped for placeholders or
  `vision.use_first_name: false`; all dynamic text is written with `textContent`. Live pages dispatch
  `jobhunter:application-status` only for a save that *newly* reaches `offer`.
  The vision card is an email-style notification (`.mf-offer.mf-mail`); `announce()` slides a mail
  banner in before the celebration, and `syncGap()` reserves space so the expanded card never covers
  the stats block.
  On the Applications page `applications.css`/`applications.js` (loaded by `load_applications_assets`,
  appended only for forest themes) add a display-only "inbox" layer (badges, offer ribbon, Compare
  button, themed heading/chips); it listens for `jobhunter:offer-mode` and the goldens are unaffected.
  Under `forest-dawn` the sky follows progress: `applications.js` sets `--mf-rise` (0.1 with no stage row, else furthest of saved/applied/interviewing/offer / 4) and the CSS lifts the sun and fades a `.mf-dusk` overlay.

- **`src/job_hunter/dream.py`** — display-only "Dream" tag + filter chip on the radar, configured by `settings.radar.dream`
  (`DreamConfig`: `companies`, `title_terms`, `min_salary_usd`; any one rule matching tags the job, all empty = feature off).
  `evaluate_dream` returns a `DreamDecision` with the reasons (shown as the badge's tooltip). Title terms match whole words
  only; salary uses the top of a USD range, and a missing salary never disqualifies. Never a filter or score input. The CSS,
  chip and filter JS are injected by `render_radar._apply_dream_assets` only when configured, so the default page stays
  byte-identical (golden). Companies match the employer name/source key exactly, plus the
  `corporate_fare<Employer>place` label Google's pages carry in the scraped description (Google/YouTube/DeepMind),
  so `Google DeepMind` matches only DeepMind postings under the `google` source.

- **Application deadline** (`Job.application_deadline`, `jobs.application_deadline`, migration v6) — the posting's
  "apply before" instant, display-only (never a filter, never in `content_hash`, so a moved deadline forces no
  re-review). Opt-in per source via `detail_deadline_path` on `ConfigurableJsonAdapter`/`oracle_hcm` (Ford:
  `ExternalPostedEndDate`; the listing's `PostingEndDate` is always null — only the per-job detail call has it, midnight
  UTC, so Ford's "01/30/2027 7:00 PM" is 01/31 00:00Z). Only a fresh detail fetch sets it: the collector keeps the stored
  value when no detail is refetched, so existing jobs need `search --companies <key> --refresh-details` to gain one. The
  radar shows an "Apply by <date>" tag (viewer's timezone; "closing soon" within `radar.deadline_soon_days`, struck
  through once passed) plus "Has deadline"/"Closing soon" chips, injected by `render_radar._inject_assets` only when some
  job has a deadline so deadline-free pages stay byte-identical.

- **`src/job_hunter/extras.py`** (`jobs.extras`, migration v7) — everything an adapter's typed fields don't keep, so a
  later "we should have stored X" is a local read, not a re-fetch of every detail. `{"listing": ..., "detail": ...}` JSON,
  empties and the description fields dropped, strings over 2000 chars dropped (key listed in `_omitted_long`), total capped
  ~20KB. The listing item is recaptured every run (`collector._job_extras`); the detail part only when a detail is fetched
  (the stored one is kept otherwise). Detail capture is in `ConfigurableJsonAdapter.fetch_detail` (Oracle/Ford, Greenhouse,
  Lever, Ashby, SmartRecruiters, iCIMS ... inherit it), Workday native, and every adapter that builds its own `JobDetail`:
  eightfold/apple/ultipro (the record minus its description), bosch (the job ad minus its section texts), csod/brose/phenom/
  `html_paginated` and its subclasses zf/html_multi_index/stealth_html (the page's JSON-LD minus its text), paycom (record
  plus its parsed `googleJobJson`), successfactors_rmk_v2 (the other label->value tokens), paylocity (every other labelled
  section). Nothing to capture beyond the listing item (which the collector always keeps): dayforce and adp_recruiting.
  A **new adapter that builds its own `JobDetail` must pass `extras=compact_extras(payload, skip_keys=(description keys))`**
  (`tests/test_adapter_extras.py` is the pattern). Never in
  archives (`Job.extras` is `exclude=True`), never a filter, never in `content_hash`. Existing jobs have none until their
  detail is refetched once (`search --companies X --refresh-details`).
- **Field mappings and their health check** (`docs/SPEC.md` §3.5) — Ford's `department` is the detail call's `Category`
  (`detail_department_path`; the listing has none), and its deadline is `ExternalPostedEndDate`. A company's
  `expect_detail_fields: {department: 0.5}` makes `health.detect_field_coverage` raise a `warning` when freshly fetched
  details stop carrying a field (min sample 10), so an upstream rename can't silently blank a mapped field. A detail-only
  field is kept from the stored row on runs that skip the detail fetch (`collector.py` falls back to `prior[...]`).
- **Source field audit** (`docs/SPEC.md` §3.5): Caterpillar/Valeo carry a Workday `endDate` (read), Nvidia states its
  level in pay text ("USD for Level 4"; a rule needs your threshold), Stellantis exposes nothing beyond the description
  (its ADP listing item is now kept in `extras`), and Workday's `jobFamily` facets are the only department source for
  Workday sites (not built).
- **Workday department facet** — `department_facet: jobFamily` (opt-in, **GM only**) makes `WorkdayAdapter` query each family
  facet once and set `department` by `externalPath`; `expect_listing_fields` warns if it stops filling. Measured before
  enabling (GM +18/-0; Nvidia +25/-16 because of a family named "Program Manager"; Caterpillar/Valeo nothing), so don't
  switch it on elsewhere without re-running that measurement. `prefilter.gate_text_for` joins title and department with
  `" | "`: a plain space let a term straddle the boundary ("...Air Systems" + "Engineering" matched "systems engineering").
- **Dream levels** (`radar.dream.levels`, `{source_key: [LevelRule]}`) — per-source minimum job level for the Dream tag, read
  from posting text by a one-capture-group regex; a source can have several schemes, and a rule may carry
  `min_salary_usd` (level counts only when the job's top USD salary reaches it). Ford: LL4+ (`fordcareers.co/LL(\d+)`,
  ~20% of postings) and GSR 8+ with pay >= $160K (`salary grade (\d+)`, ~60% of postings). The top of a stated range counts.
  Ford's listing `ManagerLevel`/`JobFamily` are null for every job. Checked and *not* rule-able: Valeo, PACCAR (no stated
  level in text or payload), Woven (none). Candidates when thresholds are chosen: Honda `Career Level: N` (36 of 430 jobs,
  corporate roles) and GM `This Level N role` (~13 of 855). Workday-native adapters (GM, Valeo) also read `endDate` as the
  application deadline (date-only -> end of that day UTC), and Phenom (Honda)/`html_paginated` (PACCAR) keep their
  JSON-LD in `extras`.

- **Review prompt** (`src/job_hunter/review_prompt.py`, `scripts/review_with_lm_studio.py`, skill `job-reviewer` 1.4.0) — the
  local model answers `domain_fit` (core/adjacent/off, judged by *technology area*, not job function), `seniority_fit`,
  `blockers`, then `matches`/`gaps`/`score`/`recommended`, in that order (judgments before the number). `apply_caps` then clamps
  the score deterministically (off 49, adjacent 74, any blocker 69; seniority is recorded but sets no ceiling) and writes every clamp into `gaps`
  with the model's own number. The system prompt carries a profile-derived domain definition and a `CANDIDATE HISTORY` block
  (applied/interviewed/offer/saved roles and roles tagged irrelevant, built once per run so the prefix is identical for every
  job; context only, never evidence of skills). Descriptions are sent boilerplate-stripped and head+tail trimmed to ~6,000
  chars (stored text and `content_hash` untouched). New columns `assessments.domain_fit/seniority_fit/blockers` (migration v9);
  older assessments have none and stay valid. Existing scores are never re-run by a prompt change (cache keys on `content_hash`).
- **Fit tier and pay tag** (`src/job_hunter/fit.py`, `settings.radar.fit`, off by default) — display-only "Top pick" / "Likely fit"
  tags + chips and a separate pay tag (top of a stated USD annual range vs `pay_floor_usd`), computed at render time from the
  score and, when present, the judgments above. Pay is kept apart from fit on purpose: a role you would take but whose pay is
  below the floor stays a Top pick with a struck-through pay tag. Never hides anything. Assets are injected conditionally like
  Dream; live pages filter through `radar_live_core.js` facts (the static template's JS anchors do not exist there).
  Calibration lesson (gold set = your interviews/applications): `strong_relevance_terms` evidence and title similarity to acted-on
  jobs *lowered* recall (12/24 vs 16/24 at score>=75) and removed none of the irrelevant jobs, so neither is a gate or a tier input.
- **Model bake-off** (`scripts/bakeoff_models.py`, `scripts/build_golden_jobs.py`, `docs/bakeoff/`) — compares local LM Studio models and
  thinking modes (`off` = `reasoning_effort: "none"`, the only switch that works; `/no_think` does nothing) on a golden set built from your
  own applications and labels (positives = acted on, negatives = tagged irrelevant), through the real review prompt. A run that cannot
  finish inside its time budget is **did-not-finish**: listed apart, no quality numbers, off the table. `--publish` appends aggregates only
  (hardware, prompt commit, golden id; never a company, title or job key) to `docs/bakeoff/results.csv` + `RESULTS.md`; per-job output
  stays in git-ignored `data/golden/`. `tests/test_bakeoff_models.py` fails if a golden title or key leaks into `docs/bakeoff/`. Compare
  a new model by running it together with the current default on the same golden set and prompt, never against rows whose `golden_id`
  or `prompt_commit` differ. See `docs/bakeoff/README.md`. The review reads `reasoning: off|low|default` from `config/lm_studio.yaml`
  (sent as `reasoning_effort`; a bare YAML `off` parses to `False` and is handled) and retries a malformed answer once.
- **`cleanup` keeps jobs you acted on** — `find_stale_closed_jobs` skips any job with an `applications` row or a `job_feedback` label.
- **`scripts/refilter_archive.py`** — answers "what would this already-collected archive's
  candidates look like under the *current* profile," no network. Rebuilds `candidates` from
  SQLite's current `status='active' AND us_eligible=1` pool, scoped to the archive's own
  originally-attempted source keys (so onboarding a new company later can't retroactively add its
  jobs to an old archive) — rather than narrowing the archive's existing `candidates` in place
  (tried first, found to be a one-way ratchet: a `soft_exclude_terms` edit could drop a job whose
  data was then gone, so a later loosening edit had nothing to restore). Rewrites the archive in
  place by default (`--output` for elsewhere); prints gained/lost/retained. Unless `--no-report`,
  writes HTML to `data/profile-diff/archive-{stem}-{timestamp}.html` (same local-timezone helpers,
  shared `_e`/`_fmt_posted_date`/`_job_tags`/feedback JS as `diff_profile.py`, a simpler template
  with no "Profile terms" section — only one profile here). `--keyword` means the same full
  replacement everywhere. Its SQLite query moved to `src/job_hunter/active_pool.py`'s
  `raw_active_jobs()` once `render_radar.py` needed the same query per-source (behavior-preserving
  refactor, confirmed by existing tests).

- **`src/job_hunter/active_pool.py`** — the shared active/eligible-job-pool query.
  `raw_active_jobs()` (every active/US-eligible job, optionally source-scoped, no prefilter/
  recency — `refilter_archive.py` needs the unfiltered shape to distinguish failure reasons) and
  `source_jobs()` (one source's active/eligible/prefilter/recency-passing jobs, built on the
  former — what `render_radar.py`'s fallback calls). `source_scope` is pushed into SQL `WHERE ...
  IN (...)`, not fetch-then-filter (the `jobs` table is 230MB, 98.5% `description` text — a naive
  fetch would mean a full scan per failed source per render); an empty scope short-circuits before
  touching SQLite (empty `IN ()` is invalid SQL).

- **`src/job_hunter/pipeline.py`** — `job-hunter pipeline`: sequences search → review → radar (or,
  `--no-scrape`: refilter → optional review → radar, offline), writing
  `data/runs/<run_id>/manifest.json` (`PipelineManifest`/`PipelineStage`/`PipelineStatus`) so
  `job-hunter pipeline-status` can poll instead of re-parsing three commands. Review/radar (and
  refilter in `--no-scrape`) stages run via `subprocess` against existing standalone scripts — this
  module supervises, doesn't reimplement. `--no-scrape` skips live search, re-runs
  `refilter_archive.py` against a resolved archive (rejects `--companies` — refiltering re-evaluates
  an already-attempted scope, not a fresh selection); its `--review` defaults **off** (opposite of
  normal mode's `--skip-review` opt-out — a deliberate asymmetry, `docs/pipeline-refilter-stale-
  source-plan.md` §4.2). `--no-scrape --search PATH` targets an exact archive, bypassing
  keyword/mtime resolution (added after mtime "newest" picked a narrow recently-refiltered archive
  over a larger one collected more recently — every refilter re-stamps its target's mtime).
  `--keyword` still applies independently of `--search`.

  Each stage invokes its script with `--result-json PATH`; manifest fields are read back from that
  structured file, never parsed from stdout — a stage exiting 0 with no result file is `FAILED`,
  never zero-defaulted. `settings.pipeline.stage_timeout_seconds` (default `28800`/8h, `None`=
  unlimited if unset) bounds each stage, launched via `Popen(start_new_session=True)` so a timeout
  kills the whole process group (`os.killpg`), not just the direct child. Killed-stage output is
  decoded defensively (`_decode_timeout_output`, `errors="replace"`) — `TimeoutExpired.stdout/
  .stderr` can come back as raw bytes even under `text=True`, and a mid-UTF-8-char kill used to
  crash `write_manifest()` outright. `status`: `complete`/`partial`/`failed`/`no_candidates`/
  `model_unavailable`/`lock_held`/`timed_out` (`PIPELINE_NON_SUCCESS_STATUSES` shared between
  `pipeline` and `pipeline-status` CLI handlers). Manifest records `pid`/`pid_start_time`
  (`runlock.process_start_time`) — `pipeline-status` checks both, not just PID liveness, before
  calling a stuck `RUNNING` manifest `abandoned` (PID reuse). Records `profile_fingerprint`/
  `resume_fingerprint`/`model` for provenance only, never wired into cache invalidation. The whole
  function body is wrapped in try/except that finalizes the manifest as `failed` with the real
  error before re-raising (fixes a `--no-scrape` archive-resolution failure leaving the manifest
  stuck `running` forever — regression-tested). `RunLockHeld` → its own `lock_held` status, not
  generic `failed`.

- **`src/job_hunter/background.py`** — `job-hunter collect start|status|stop` and `snapshot`: a
  detached `python -m job_hunter.background` process runs `Collector.search()` while filtering/
  review/render keep working against SQLite. Holds only `run_lock("collector")`, never the shared
  `"job-hunter"` lock; writes `data/collect/state.json` atomically after every source event and
  never writes an archive mid-run (on completion, not stop, it writes the normal
  `archive_path(None, ...)` archive under the shared lock, falling back to a `collect-final` name if the lock is busy). `collect stop` is cooperative (SIGTERM: in-flight sources
  finish, unstarted ones skipped, status `stopped`, no archive); a `running` state with a dead PID
  reads as `abandoned` and doesn't block a new start. `snapshot` writes a minimal archive of only
  finished sources to its own `data/searches/collect-snapshot_<date>.json` (not the default
  archive's name — can't clobber a same-day foreground archive), holding the shared lock only for
  that write, then runs `refilter_archive.py --no-report` on it and prints
  `pipeline --no-scrape --search <path>`. `cleanup --apply` refuses while the collector lock is
  held. `--slow` uses `settings.collection.background`. No scheduling, by design.

- **`src/job_hunter/rootutil.py`, `atomic.py`, `runlock.py`** — portability infra. `atomic.py`/
  `runlock.py` are universal (every load-bearing writer/lock-holder uses them, hooks included).
  `rootutil.py`'s `--project`/`add_project_argument()` is used by the CLI and every *operational*
  `scripts/*.py` entry point (`apply_radar_feedback.py`, `assessments_to_csv.py`,
  `check_lm_studio.py`, `diff_profile.py`, `log_resume.py`, `measure_resume.py`, `refilter_archive.py`, `render_radar.py`,
  `review_with_lm_studio.py`, `suggest_exclusions.py`); not `endpoint_probe.py`/
  `prototype_tfidf_broad_match.py`/`search_to_csv.py`/`render_applications.py`/`test_tesla.py` (diagnostic/prototype/pure-stdio), and hook
  scripts take the project root positionally per their own runtime convention instead. Authoritative
  list: `grep -L add_project_argument scripts/*.py` (`docs/SPEC.md`).

  `--project`/`$JOB_HUNTER_ROOT` resolve+`chdir` once, early, before any relative path is touched
  (`git -C` semantics) — the single choke point making a command location-independent, since every
  config/data default is a bare relative `Path`. Registered on every subparser, not just root
  (argparse needs it per-position; `job-hunter <command> --project X` is the form every skill
  actually uses — this was a real shipped bug before the fix). `atomic.py`'s `atomic_write_text()`
  (temp file + `os.replace()`) backs every load-bearing JSON/HTML write, so an interrupted/racing
  writer never leaves a truncated file. `runlock.py`'s `run_lock()` is a per-project PID-based file
  lock shared under one name, `"job-hunter"`, across every SQLite/archive/`assessments.json`
  mutator outside a single serialized review call: `pipeline` (whole run), `cleanup --apply`,
  `review_with_lm_studio.py`, `refilter_archive.py`'s in-place rewrite — confirmed via a direct
  concurrency repro that a second run against a held lock is refused with `RunLockHeld` naming the
  holder, not raced. Stale-lock reclaim retries unlink-then-recreate, and retries reading a
  freshly-created lock file for ~200ms before concluding it's stale (a lock file is briefly empty
  between `O_CREAT|O_EXCL` and its write — a reader landing there used to misread this as abandoned
  and wrongly reclaim a live lock).

  Because `pipeline.py` holds this lock for the whole run before spawning `review_with_lm_studio.py`/
  `refilter_archive.py` (which take the same-named lock), they'd deadlock against their parent.
  `run_lock_or_inherited()` fixes that: `pipeline.py` writes a per-acquisition token
  (`secrets.token_hex(16)`) into the lock file and passes it via `JOB_HUNTER_LOCK_INHERITED`; a child
  treats the lock as inherited only if that matches `current_lock_token()`'s live read, otherwise it
  really acquires (fails closed). A bare boolean flag was rejected: any standalone caller could set it
  and skip the lock unverified.

- **`src/job_hunter/hook_adapter.py`** — shared logic behind the Claude Code
  (`scripts/claude_profile_hook.py`) and Hermes (`scripts/hermes_profile_hook.py`) profile-diff hooks:
  `should_run_diff()` (does an edited path resolve to this project's `candidate_profile.yaml`) and
  `run_diff()` (runs `diff_profile.py` check mode). Each runtime script owns only its stdin wire shape
  (Claude's `PostToolUse`: `tool_input.file_path`; Hermes's `post_tool_call`: `tool_input.path`), so the
  logic is unit-testable without subprocess/stdin faking. `run_diff()` finds `uv` via `shutil.which`,
  logs every failure to `logs/profile-hook.log` (a silently-failing hook is worse than an advisory one),
  and guards overlap with a non-blocking `run_lock("profile-hook", ...)` plus a 5s debounce marker
  (`logs/.profile-hook-last-run`), both logged. `HOOK_LOCK_NAME` is separate from the `"job-hunter"`
  pipeline lock: the hook only reads SQLite and rewrites the profile-diff snapshot/report.
  `.claude/settings.json`'s `PostToolUse` runs `scripts/run_profile_hook.sh` (portable POSIX `sh`), not a
  bare `uv run python ...` — the direct form failed at the shell level when `uv` wasn't on the invoking
  process's `PATH`, before `hook_adapter.py`'s own check could run. The launcher locates `uv`, falls back
  to `python3` with a stderr note, and always exits 0 (advisory by design).

- **`storage.py`** — SQLite (WAL). Five core tables (plus `feedback_tombstones`, `applications`, `application_tombstones`): `jobs` (one row per `(source_key, job_id)`,
  upserted with `is_new`/`is_changed` from content hash), `runs` (per search invocation),
  `source_health` (per-source rolling status/consecutive-failures/last-success), `assessments`
  (per `(source_key, job_id)`, a local model's verdict — score/recommended/matches/gaps — written
  by `review_with_lm_studio.py` via `upsert_assessment()`/`get_valid_assessment()`, or manually via
  `record-assessment`; never produced by Python itself), `job_feedback` (per `(source_key,
  job_id)`, a human's click-through relevant/okay/irrelevant verdict from a rendered radar report —
  `docs/feedback-exclusion-plan.md`; `diff_profile.py`'s HTML report shares the identical feedback
  buttons/export shape, so `apply_radar_feedback.py`/`suggest_exclusions.py` don't need to know
  which report a label came from). Upserted, not appended — a later label replaces the earlier
  one. Written only by `scripts/apply_radar_feedback.py` from exported feedback JSON — with no
  `--file`, auto-resolves the newest `radar-feedback-*.json` in `~/Downloads` (always prints which
  file/mtime), exits cleanly if none exists. `job-hunter export-feedback` mirrors
  `export-assessments`. Read only by `scripts/suggest_exclusions.py` — `prefilter.py` never reads
  this table directly, only whatever a human approved into the profile. That script re-evaluates
  every tagged job against the *current* profile via real `evaluate_prefilter` to route a
  suggestion to whichever of all six filtering fields the job's pass/fail reason implicates (not
  just `soft_exclude_terms` — `docs/feedback-exclusion-plan.md` §13).
  Since the live radar, `job_feedback` is also written by `serve_radar.py`, last-writer-wins by event time via `Storage.apply_feedback`/`delete_feedback`: a write applies only if strictly newer than the stored `recorded_at` and any `feedback_tombstones` row (one per untagged job, migration v3, cleared only by a newer label). `apply_radar_feedback.py` uses the export mtime as event time (stale-skipped), so an old export can't overwrite a live label or resurrect an untagged job.

  `applications` (migration v4; one row per `(source_key, job_id)`, status/`applied_at`/notes plus a
  snapshot of company/title/url/location/posted_at/score/salary_evidence taken once at creation)
  and `application_tombstones` follow the same last-writer-wins-by-event-time rule through
  `Storage.apply_application`. No foreign key to `jobs`, so `cleanup` never deletes them (a
  cleaned-up posting shows as "removed" on `/applications`). Written by `serve_radar.py`, and by `job-hunter add-application` for postings never collected (`source_key` `manual`, caller-supplied snapshot, shown as "Added manually");
  `job-hunter export-applications` rewrites the JSON/CSV exports.

  A job is marked `closed` after 3 consecutive runs missing from a healthy source's listing
  (`mark_missing`); otherwise stays `active` (why previously-seen jobs surface by default).
  `mark_missing`'s `stale_before` excludes jobs already past a source's early-pagination-stop
  cutoff (otherwise a source that deliberately stops looking past the recency window would falsely
  close every job that ages past it). `Collector.search()` joins `assessments` onto each candidate
  as `Job.prior_assessment` only when the stored `content_hash` still matches — a changed posting
  is treated as unassessed again. Lets `job-hunter`'s per-job sub-agent review skip already-scored
  jobs at zero token cost.

  `find_stale_closed_jobs` (used by both the cleanup dry run and delete) never selects a job that has an `applications` row or a `job_feedback` label, so the posting text you acted on survives for later calibration (`applications` keeps only a thin snapshot, no description). No table ever deletes rows automatically — 230MB after 9 days, 98.5% `jobs.description`, closed
  rows kept forever. `job-hunter cleanup` (`cleanup.py`, opt-in, dry-run by default,
  `docs/retention-cleanup-plan.md`) is the answer, reusing `last_seen_at` as a free "days since
  closed" clock (`mark_missing()` never touches it on close — it already means "last confirmed
  present"). Gotcha: SQLite `DELETE` doesn't shrink the file — `VACUUM` is required to reclaim
  space. Sets `PRAGMA busy_timeout = 5000` so two concurrent job-hunter/agent processes wait
  briefly on lock contention instead of failing immediately. Schema evolution via `PRAGMA
  user_version` against a numbered `_MIGRATIONS` list (replacing ad-hoc `PRAGMA table_info`-plus-
  `ALTER TABLE` checks — mechanism refactor, not behavior change: the two pre-existing checks
  became the first migration entries). `_migrate()` applies every unseen entry then advances
  `user_version` — idempotent.

- **Resume and outreach** (`docs/SPEC.md` §11.2) — Python owns retrieval and mechanics, the two skills own
  the writing. `src/job_hunter/resume_source.py`: `resolve_master_resume()` picks the newest
  `config/resume/main_resume_<YYYY-MM-DD>.md` by *filename* date (never mtime), falling back to the profile's
  `resume_path`; also serves the local-LLM reviewer; `job-hunter resume-files` prints its JSON and rejects the
  example resume. `config.py`'s `ContactInfo`/`contact_problems()` back the profile `contact:` block and
  `job-hunter contact` (exit 2 on missing/placeholder fields). `src/job_hunter/jd_export.py` +
  `job-hunter export-jd` write `data/output/<Company>/JD_*.txt` (sanitized filenames, same-content reuse,
  changed description -> numbered `_2` file). `POST /api/jd` in `serve_radar.py` (source_key/job_id only;
  200/404/409; project-relative path only) backs the live radar's per-row Resume button, which copies
  `Use the resume-generator skill on <path>`. `scripts/measure_resume.py`/`log_resume.py` measure page fill
  and append `data/output/resume_log.csv`; they need Chromium (`uv run playwright install chromium`, one time);
  default tests skip the browser test without it. `skills/resume-generator`
  and `skills/outreach-writer` (symlinked in `.claude/skills/`) take free-text personalization per request plus
  `config/resume/personalization.md`; integrity rules are non-overridable, format rules are defaults.
  The skills hold no personal data or employer-specific rules (portable to any user): everything
  per-user, including conditional per-employer rules, lives in `personalization.md`, started by
  copying the tracked `config/resume/personalization.example.md` (fake values, sibling of
  `candidate_profile.example.yaml`; the real file stays git-ignored). Legacy `<!-- NOTE (tailoring
  rule) -->` comments inside a master resume are still honored, but new rules go in `personalization.md`.
  An unedited copy of the example is withheld by `resume-files` (`personalization: null` plus a
  `personalization_warning`) while its `TEMPLATE-NOT-CUSTOMIZED` line survives, so sample rules never
  steer real output. `resume-files` also lints `personalization.md` (`personalization_problems`: an unknown
  `## ` section that would be silently ignored, leftover sample text) and, given `--company NAME` (the JD's
  output folder name), returns `personalization_company_rules`: the rules that name that employer, by
  deterministic text match (`resume_source.company_rules`), so employer-specific rules don't rest on the
  model's judgment alone. Role-conditioned rules use a leading tag (`- [role: program manager, TPM] ...`):
  `resume-files --jd <JD file>` (which reads the role from the file's first line and the company from its
  `data/output/<Company>/` folder, so no job text reaches a shell) returns `personalization_role_rules`,
  the tagged rules whose title phrases match the job title as whole words (`resume_source.role_rules`);
  the skills apply a tagged rule only when it is listed. `tests/test_no_owner_pii_in_shareable_files.py` fails if the real profile's contact
  details (name, surname as a whole word, email, phone, handles) appear in any tracked or non-ignored file
  (skips with no real profile; `JOB_HUNTER_PII_SKIP_SURNAME=1` skips only the surname check).
  `tests/test_skills_portable.py` guards all user-facing skills against employer/domain examples and PII.

- **Browser extension: moved out.** The one-click resume/cover-letter extension ("Just Fill it!", Chrome +
  Safari) and its local helper now live in their own repo, `../auto_apply_extension`, and use job-hunter as a
  path dependency (it imports `jd_export`, `config`, `resume_source`, `atomic`, `rootutil`, `runlock`,
  `applications_export`; keep those APIs stable or update it too). It reads `config/resume/*` and writes
  `data/output/<Company>/` and `data/output/resume_log.csv` here; its token and drafts stay in its own repo.
  `jd_export.write_numbered_text` was extracted for it (also used by `export_jd`).

- **`health.py`** — `detect_count_anomaly` flags (doesn't fail) a source whose job count drops
  >70% from its last known *non-zero* count (`source_health.last_nonzero_job_count`, migration v5) —
  guards against adapters "succeeding" against a changed page structure while returning far
  fewer/no jobs. The baseline ignores zero-job runs: storing 0 as the baseline once let a second
  empty run compare 0 → 0 unflagged (Apple vanished from the 2026-09-30 radar this way, and the
  radar's stale-source fallback only covers `failed` or early-stopped `warning` sources). `apple.py` also raises on an empty
  first page, so that case is `failed` and fallback-eligible. Only a clean `ok` run advances the
  baseline; an early-stopped partial run (a `warning` with a `failure_kind` or `error_type`) never does.

- **`models.py`** — pydantic schema: `JobSummary` (listing data) → `Job` (summary + detail +
  location decision + dedup metadata); `SearchResult` is the CLI/skill output envelope.

- **`skills/`** — agent-facing half, nine independently-invocable skills
  (`docs/skill-split-plan.md`): `job-scout` (search → archive), `job-reviewer` (local-LLM
  scoring), `job-radar` (compile + render), `job-feedback` (turn radar feedback/profile edits into
  a confirmed profile update via `diff_profile.py` check mode), `job-hunter` (orchestrator),
  `onboard-source` (repo-maintenance skill for adding a new employer source, not end-user;
  `.claude/skills/onboard-source` symlinks to `skills/onboard-source` so it installs for every
  runtime), `resume-generator` and `outreach-writer` (see "Resume and outreach" above), and
  `salary-compare` (compare a job offer's total compensation against the user's current package
  and draft a negotiation plan — `scripts/salary_compare.py` is a deterministic, stdlib-only
  calculator; the skill supplies market/cost-of-living research and writing, never the arithmetic).
  Each `SKILL.md` is the canonical procedure for its stage: run the collector, read only
  `candidates`, never recommend `us_eligible=false`, never invent salary/sponsorship/
  qualifications. Scoring has two interchangeable engines, chosen per invocation (`job-reviewer`'s
  SKILL.md "Engine choice" — ask the user every time unless their request already names one, never
  default silently): **LM Studio** (default) delegates entirely to `scripts/review_with_lm_studio.py`
  (deterministic script, not a sub-agent) — sends each unassessed candidate to a **local** model,
  one at a time, strictly sequential, zero cloud tokens. **Claude** (opt-in) has the calling agent
  score each candidate itself, spending the user's own Claude usage instead — added because a local
  model isn't always available/wanted, not a replacement for the default. Both write through the
  identical `content_hash`-keyed `assessments` store via `job-hunter record-assessment` (the LM
  Studio script calls it internally; the Claude path calls it directly per job), so reviewing part
  of a batch with one engine and finishing with the other is safe and expected — the two can never
  disagree about what's already scored. `review_with_lm_studio.py --export-pending PATH` is the
  hand-off primitive: it resolves resume/rubric/pending-candidates exactly as a real run would, with
  zero network calls and no LM Studio dependency, so the Claude path shares 100% of the same
  cache/partition/resume-resolution logic rather than a parallel reimplementation that could drift.
  `job-hunter pipeline` (Python-owned) has no `--engine` flag — its review stage is hardwired to the
  LM Studio subprocess — so a Claude-engine full-pipeline run takes a different shape (`pipeline
  --skip-review --skip-radar` for search, `job-reviewer`'s Claude procedure to score, then a direct
  `render_radar.py` call), not just a different flag on the same command; see `job-hunter/SKILL.md`
  Path A vs. Path B. The calling agent reads `data/assessments.json`/`export-assessments`
  afterward either way. Persists each verdict immediately, so an interrupted run resumes by
  re-invoking with the same `--keyword`/`--input` regardless of which engine scored what so far.
  `job-reviewer/references/scoring.md` defines the rubric (embedded verbatim in the LM Studio
  script's prompt and read directly off `--export-pending`'s output for the Claude path — one
  rubric file, never two copies to keep in sync); `job-scout/references/troubleshooting.md` covers
  source-health diagnosis.

  When a review run reports `model_unavailable`, run `scripts/check_lm_studio.py` before
  concluding LM Studio itself is down — an agent runtime (Hermes) can misreport this when the real
  fault is its own network path (different container/host, stale LAN IP, firewall). Shares one
  implementation with the real review call, `src/job_hunter/lm_studio_health.py`'s
  `check_lm_studio()`/`load_lm_studio_config()`, so they can't disagree about server state; prints
  `OK`/`FAIL LM Studio: ...` (exit 0/1).

  `job-feedback` mandates two explicit stop-and-confirm points — which terms to write into the
  profile, and whether to accept a diff as the new baseline — never inferred from silence.
  `job-hunter` is a thin wrapper around `job-hunter pipeline`/`pipeline-status`, documenting
  `--no-scrape [--review]` by citing `job-radar`'s `SKILL.md` by step number instead of restating
  its rules. Every skill's frontmatter carries `compatibility`/`metadata`
  (`metadata.hermes.tags`, no `license:` — deliberately unlicensed) and a `## Contract` section
  (`docs/skill-frontmatter-and-hook-plan.md`). **A skill's `version` must bump on any content
  change** — see "Working in this repo" below. Install for other runtimes via
  `scripts/install_skill.sh`, supporting `--update`/`--uninstall`/`--dry-run`/`--link`/`--copy`.
  `--uninstall`/`--update` are gated on an ownership check
  (`<dest-parent>/.job-hunter-installed` marker, one basename per line) rather than unconditional
  `rm -rf`, to avoid deleting a manually-placed or third-party directory at the same path; a
  pre-marker install (this repo's own `.claude/skills/*` symlinks) is still recognized via the
  existing up-to-date/stale-symlink signal. A destination matching neither is refused unless
  `--force`.

  `job-hunter search --archive` writes each run to `data/searches/{slug}_{date}.json`
  (`search_archive.py`'s `archive_path()`) instead of one overwritten `data/latest_search.json` —
  same keyword+day overwrites itself, different day/keyword gets its own file, reachable later via
  `resolve_search_path()` (also `job-hunter resolve-search --keyword ...`). `archive_path()` folds
  `--companies` into the filename when it restricts the run (company keys sorted before
  slugifying) — fixes an incident where a `--companies`-scoped run silently overwrote a same-day
  65-source archive. Omitting `--companies` (most runs) is unaffected.

  `resolve_search_path()`'s "newest" is the run date in the archive's filename, with mtime only
  breaking a same-date tie (`_recency_key`). It used to be raw mtime, which broke twice: every
  refilter re-stamps its target (`pipeline --no-scrape` with no `--keyword` once picked a
  1-company archive over a 43-company sweep 2 days older), and copying `data/` from another
  machine scrambles every mtime (the live radar rendered an 11-day-old archive, so almost
  nothing showed `[New]`). Remaining gap: two archives with the *same* date and different
  keywords still fall back to mtime. `pipeline --no-scrape --search PATH` is the escape hatch
  for a caller who knows the exact archive. For a caller who doesn't, `job-hunter
  resolve-search` prints a stderr scope summary (`scope: N sources attempted (top 5 by job
  count...)`) from the resolved archive's `source_health`, making a mismatch visible at resolution
  time; stdout's bare-path contract is unchanged.

  `data/assessments.json`/the `assessments` table are deliberately **global**, never split per
  keyword/run — a verdict is a property of *(job, resume)*, not of whichever search surfaced it;
  splitting would force re-review of the same job under every different keyword that matches it.
  Cache validity keys on `content_hash` only, never `resume_path` — updating the resume never
  forces re-review (by design); any job actually sent to the model is scored against whatever
  resume is on disk then. `scripts/render_radar.py` is the read-time join: given one archived
  search + the global assessments, renders the grouped/tagged HTML report (Strong ≥75, For-review
  50-74, Below-50; five-step color gradient across 50-100, not a hard 80/90 cutoff; `[New]` tag) to
  `data/radar/{slug}_{date}.html` via `templates/radar_template.html`. Pure presentation — never
  re-derives/adjusts a score. Every actually-scored candidate appears in one of the three sections
  regardless of score; only a review-skipped candidate (LM Studio error, `--limit`) is absent,
  counted in `never_reviewed`.

  One disclosed exception to "pure presentation": the stale-source-collection fallback
  (`docs/pipeline-refilter-stale-source-plan.md` §4.3) — a source whose live collection `failed`
  this run, or a `warning` that stopped early (carries a `failure_kind` or an `error_type`: only a partial
  listing was kept) — not a count-drop `warning`, which had real live data; not `unsupported`, which has no
  cached data — still has last-known-good jobs in SQLite. `build()` merges that source's current active/
  eligible/prefilter/recency-passing jobs (`active_pool.source_jobs()`) into the rendered pool,
  extending its Collection Issues row with a note (job count + last-collected time, or "no prior
  data" if never succeeded); a "Rate limited"/"Timed out" badge marks the row, and `rate_limited_sources` (sources that
  stopped early and kept partial results) in the radar's `--result-json` feeds `PipelineManifest` (a would-be `complete` run with any ends `partial`). This is why `build()`
  takes `database_path`; the archive file is never rewritten, only the HTML, so re-running stays
  idempotent. `--no-collection-fallback` (default: on) restores the old no-jobs note. Scoped to
  `render_radar.py` alone, not `collector.py` — the live collector's meaning ("jobs fetched this
  run") stays untouched; this is a report-layer merge, not a live-collection change.

## Job Radar Pipeline

### Archives & refilter

- 'Default' archive = today's full default search across ALL companies. Do not pick it by mtime alone; resolve it by date plus search name, and print the chosen archive path and its company count before running refilter or reports.
- If a report looks stale (for example, missing tags), check the archive snapshot date before debugging the code.

## Job Sources

### Onboarding a job source checklist

1. Identify the ATS (Greenhouse, Lever, Ashby, Workday, SmartRecruiters, Eightfold, Phenom, etc.) and prefer the JSON API (e.g. Ashby `publishedAt`, JSON-LD `datePosted`) over HTML selectors.
2. Add config and tests, verify live, and confirm that title, description, `posted_at` and location are all populated.
3. Update README and docs.
4. If the site is blocked by Cloudflare or rate-limited, mark it `unsupported` or paced and tell the user.

- On macOS use `sed -i ''` or edit with Python instead.

## Working in this repo

- **Prefer false negatives over false positives in any filtering mechanism** — judge an
  exclude/soft-exclude/scoring gate by whether it could ever wrongly reject a genuinely relevant
  posting, and eliminate that risk, not merely reduce it. A false negative costs a little visible
  wasted review time, cheap to fix next round. A false positive silently costs the job itself,
  invisible in any report. Resolve any either/or tradeoff in favor of fewer false positives.
  Worked example: `docs/feedback-exclusion-plan.md`.
- **Assessment cache validity keys on `content_hash` only — never `resume_path`, model, or
  rubric.** Updating your resume/model/rubric must never force re-review of already-assessed jobs;
  only a changed posting (new `content_hash`) triggers a fresh call. Same tradeoff category as
  above: a little staleness (rerun with `--force` when you want a full re-review) beats burning
  sequential local-model time re-scoring hundreds of unchanged jobs. Don't fold
  `resume_hash`/`rubric_hash`/`model_name`/`profile_version` into the cache key. See `storage.py`
  above, `docs/SPEC.md` §8.4.
- Adapters and location logic fail loudly (`SchemaError`/`AdapterError`) rather than guessing or
  silently returning partial data — preserve this.
- Don't add credentials or session/CSRF replay for collection. `stealth_html` is the only allowed
  browser-based fetch, and only when no anonymous endpoint exists (`docs/SPEC.md` §5.8) — every
  other adapter stays plain httpx.
- `--new-only` filters output, not collection — collection always persists every job returned
  regardless of CLI flags.
- Prefer `ConfigurableJsonAdapter`/`json_api` config over a new adapter class unless the platform
  truly needs bespoke parsing.
- **Any content change to a `skills/*/SKILL.md` file must bump its frontmatter `version`.** It's
  the only signal an install or a diff has that the procedure changed. Semver: new/changed
  capability or step sequencing = minor; wording/citation trim with no behavior change = patch.
  This was missed once (five skills rewritten alongside `job-hunter pipeline` support, no version
  bumped) — don't repeat it.
