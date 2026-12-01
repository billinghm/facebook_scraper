# facebook_scraper

Facebook Marketplace, without the radius limit.

Marketplace caps how far a single search reaches, so finding a specific car
across Australia means repeating the same search from a dozen places by hand.
This sweeps a grid of **car models × geographic anchors**, unions and dedupes the
results into a local SQLite database, and serves them through a Flask app —
with the data kept locally, so listings survive being sold or deleted.

Runs standalone (`python app.py`) or embedded in the portal (`portal/app.py`),
against the same database either way.

## The taxonomy is the point

Marketplace's search is loose: a search for a Camry returns Aurions, wrecked
parts listings, and anything whose description mentions one. So between scraping
and display sits a taxonomy you manage in the UI:

```
Brand (Toyota, + aliases: toyta, toyoya)
  └─ Model (Camry)  search_term: "toyota camry"   ← what's sent to Facebook
       ├─ + camry altise, + camry ascent, + camry sl    ← identify
       └─ − wrecking, − parts only, − rear seats        ← disqualify
```

The **search term** is deliberately separate from the **keywords**: one broad
search returns a generous candidate set, and keywords tighten it locally. Adding
a keyword therefore costs nothing at scrape time — be liberal with them.

Every listing is then scored into one of three bands:

| Score | Outcome |
|---|---|
| ≥ 90 | assigned automatically |
| 80–90 | **review queue** — suggestion recorded, waiting on you |
| < 80 | ignored, so the queue stays quiet |

Both thresholds are per-model with global defaults. The review queue's
*Add keyword + assign* action is what makes this converge: one added phrase and
the next rebuild catches every similar listing by itself.

## The second axis: categories

Models answer *"is this a Camry?"*. That's the wrong question for the other half
of the job — finding project cars to fix and flip, where you don't care which
car it is so much as **what state it's in**. So there's a parallel axis:

```
Category (Fixer Cars)   Brisbane only, 75 km · $300–$10,000 · parts excluded
  ├─ searched + matched   "needs work", "no rego", "project car"     ← one query each
  ├─ match only           "non runner", "blown head gasket", …       ← free
  ├─ − negative           "wtb", "wrecking", "skyline", "wrx"        ← vetoes, incl. the car-people tax
  ├─ ⊘ exclusions         brand Nissan / model Skyline               ← taxonomy-backed vetoes
  └─ ◎ places             Brisbane, Ipswich, Gold Coast, …           ← learned from its own searches
```

The two axes are orthogonal, and a listing can be on both — a Corolla that needs
work is a Corolla *and* a fixer, and you want it under either. Four things
differ from model matching, each for a reason:

| | Models | Categories |
|---|---|---|
| Matched against | title + FB attributes | title **+ description** |
| Negatives matched against | same text | **title only** |
| Word locality | ignored | **enforced** |
| Review queue | yes | no — it either fires or it doesn't |

Descriptions matter here because "needs work, been sitting two years" is body
text, where "drives better than a Corolla" is exactly why models ignore it.
Negatives stay title-only because a veto silently loses a car: excluding
"skyline" must not drop a Corolla whose description offers to swap for one.

Locality is the subtle one. Model keywords are *names*, so "camry" and "v6"
scattered through a title still describe one car. Category terms are *phrases*,
where the words only mean anything together — `"no rego"` against **"no work
needed, rego till 2027"** scores a perfect 100 on a per-token minimum, and means
the opposite. So category phrases are scored inside a sliding window instead.

The **search / match-only** split is the budget dial. A searched term costs one
query at every anchor, every rotation; a match-only term is free and simply
mines what the other searches already returned. Since matching is a full
rebuild, adding a term **retroactively** claims listings you already have — a
new category mines the database before it scrapes anything.

Categories sweep on their own rotation with their own budget
(`FB_CATEGORY_BUDGET`), so the two axes can never starve each other.

A category can be **local**. Pinned to one anchor with its own radius, it is
searched from there only — Facebook applies the radius server-side — and the
towns those searches return become its **places**, the only listings it will
admit whichever search found them. That second half matters because matching is
a full rebuild over everything: without it a Perth Corolla that "needs work",
dragged in by a national model sweep, would join a Brisbane hunt on its words
alone. Facebook returns no coordinates per listing, only a "City, STATE" label,
so the label is the geography and the search is the only trustworthy source of
which labels are inside the radius. A local category admits nothing until its
first sweep has taught it some towns; disable a learned town you don't want
rather than deleting it, or the next sweep learns it back. With one anchor a
searched term costs one query per rotation, so a local category can search a
dozen phrases and still come round every run.

Two more gates run before any words are scored: **parts** (a bumper that "needs
work" is still a bumper — the parts dictionary decides) and **placeholder
prices** ($1, $1234, $0: Marketplace's "make me an offer"). A placeholder is
treated as *unknown*, so a price floor never drops a $1 non-runner, and the UI
and the LLM prompt show it as price-on-enquiry rather than as cheap.

Matching is a **full rebuild**, so editing a keyword can never leave a stale
assignment behind. Two states deliberately survive a rebuild:

- **Manual assignments** (`match_source='manual'`) — the matcher skips them
  entirely and will never quietly undo your decision. *Hand back to matcher*
  reverses it.
- **Dismissals** — a cleared item stays cleared while the matcher keeps
  suggesting the same model.

## Scope, and the MX-5 parts report

A category's searches can be scoped on Facebook's side with `fb_scope`:
`vehicles` (the default, and what the model sweep always uses), `vehicles_parts`
(adds Vehicle Parts & Accessories; shipping stays enabled, since parts sellers
often post) or `all`. Set it in the category's *Settings*.

`python tasks.py setup-mx5` seeds an "MX-5 Parts" category (Brisbane, 100 km,
vehicles + parts). `python tasks.py report-mx5` then looks at its listings (and
QLD MX-5s) that have not been analysed yet, sends each one's photos and text to
the **Claude Code CLI** (`analysis/claude_cli.py`, headless `claude -p`, never the
API), computes the match in code, and emails new matches through
`notify/mailer.py`. With no `SMTP_*` / `MAIL_*` environment the email is written
to `instance/outbox/` instead. `MX5_MAX_PER_RUN` (default 20) caps CLI calls per
run, because each one spends the owner's usage allowance.

`python tasks.py report-fixers` does the same for new Brisbane cars to fix: it
rechecks the shortlist, analyses new prospects (repairs, resale anchored on real
comparable listings from `pricing.py`, margin), scores them in code, and emails a
ranked digest. Both run on systemd timers (`deploy/fb-report-*`).

## Getting started

```bash
pip install -r requirements.txt
playwright install chromium

python init_session.py         # log in by hand, once — the code never sees a password
python seed.py                 # 12 Australian anchors + a starter taxonomy
python tasks.py bootstrap      # capture the GraphQL credentials
python tasks.py all --limit 1  # smoke-test ONE (model, anchor) pair, not the whole grid
python app.py                  # http://127.0.0.1:5000/facebook/
```

Use a **dedicated secondary Facebook account** — scraping Marketplace breaches
Facebook's terms and the realistic consequence is account restriction.

## How it fits together

```
init_session.py     you log in once      → instance/storage_state.json (cookies, months)
scrapers/bootstrap  Playwright, rarely   → instance/gql_session.json   (query id + CSRF)
scrapers/gql_client plain HTTP, always   ← replays that captured request
scrapers/search     budgeted sweep       → Listing rows (upsert on Facebook's own id)
scrapers/detail     budgeted enrichment  → attributes, description, gallery
scrapers/detail     budgeted recheck     → still for sale? price now? (classified only)
matcher             full rebuild         → car_model_id / categories / review queue
```

The sweep covers both axes — models × anchors and category terms × anchors — on
separate rotations with separate budgets.

Facebook rotates its GraphQL query ids constantly, so nothing is hardcoded:
bootstrap captures a **real** request and the client replays it as a template,
swapping only the search variables. When it goes stale the client recaptures
once and carries on. Responses are parsed **by shape, not by path** — a listing
is found wherever it sits in the tree, so a Facebook reorganisation doesn't
silently return zero results.

### Why the sweep is budgeted

The grid is models × anchors, which grows fast — 30 models over 12 anchors is
360 pairs, far more than fits in a 30-minute cadence. A run scans only the
stalest `FB_SWEEP_BUDGET` pairs and stamps them, so every pair comes round in
rotation. Adding models stretches the revisit interval smoothly instead of
overrunning the schedule. Per-model **priority** weights the rotation.

## The analysis layer

Listings are judged by Claude through the **Claude Code CLI** in headless mode
(`analysis/claude_cli.py`), never the API: the owner's subscription covers the
CLI, while API credits cost money. Code does everything deterministic — choosing
candidates, fetching photos, pricing, scoring, emailing — and the CLI is called
once per listing, with all its photos, only for the judgement. See "Scope, and
the MX-5 parts report" above, `analysis/fixers.py`, and `deploy/deploy.md`.

### Resale prices come from real comparables

`pricing.py` estimates what a car is worth **once repaired**, from clean,
running Facebook listings — not from a model's recollection, which proved badly
out (a 2006 Getz the model put at $3,500-4,500 has a real Brisbane median of
$2,000). Facebook is the only viable source: nothing free in Australia publishes
sold prices, and RedBook/AutoGrab are commercial.

The hard part is validity. A comparable must be a whole car (Facebook's own
vehicle category), at a real price (no $1 / $1234 / repeated-digit
placeholders, no "per week"), that isn't damaged or non-running — since what's
wanted is the after-repair value. Because the data only covers what has been
searched, `ensure_comps` fetches clean examples of a make/model on demand.
`tasks.py price honda jazz 2009` prints an estimate; daily snapshots
(`PriceSnapshot`) build history as part of every regular scrape. The 7%
asking-to-sold haggle is an assumption, not a measurement — calibrate it from
real buys and sells.

### The schema was shaped for this

The groundwork that makes the analysis cheap:

- `raw_search_json` / `raw_detail_json` keep the untouched payloads, so a field
  nobody thought to extract can be back-filled by re-parsing — no re-scrape.
- Typed vehicle columns plus a resolved `car_model_id` let SQL narrow to
  "Camrys under $15k from 2015+" *before* anything reaches a model.
- `PriceHistory` is appended only on change, so "dropped $4k over three weeks"
  is a queryable signal rather than a diff nobody computed.
- `Listing.to_prompt_dict()` / `.to_markdown()` are the single place that
  decides how a listing is described to a model.

Listings that disappear flip `is_active` rather than being removed, because a
sold car is still evidence of what the market did. For classified listings that
flip comes only from re-fetching the item page (`FB_RECHECK_BUDGET` per run,
least-recently-checked first), never from "a sweep didn't see it": the sweep
stops at the first page with nothing new, so a live three-week-old car is
routinely unseen, and a server that has been off for a fortnight would otherwise
mark everything gone the moment it came back. The recheck also records the
current price, so a drop lands in `PriceHistory` even when no search surfaced
the car. The 14-day unseen cutoff applies only to the unclassified bulk.

Searches also drag in tyres, beadlocks and lock kits. Those score below the
review threshold, so the queue never asks about them — and the listings grid
**defaults to classified listings only**, so they never clutter the main view
either. They're still stored, deliberately: matching is a full rebuild, so
adding a model or keyword later reclaims anything that turns out to matter.
Deleting them would throw that away, and they'd be re-scraped within the hour
regardless.

`tasks.py purge-unmatched --yes` exists purely for reclaiming disk. It's not
part of the normal workflow.

## Layout

| Path | What |
|---|---|
| `models.py` | Schema + the LLM-facing render helpers |
| `matcher.py` | Scoring and the full rebuild, both axes. Read the docstring for why it isn't `token_set_ratio`, and `phrase_score` for why categories need locality |
| `runner.py` | Single-writer job runner: file lock, status file, click coalescing |
| `tasks.py` | CLI entry point for the timers and manual runs |
| `scrapers/` | Session bootstrap, GraphQL client, sweep, enrichment, parsing |
| `deploy/` | systemd units + server setup, tuning knobs, gotchas |

Deployment, tuning and troubleshooting: [`deploy/deploy.md`](deploy/deploy.md).
