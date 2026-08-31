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

Matching is a **full rebuild**, so editing a keyword can never leave a stale
assignment behind. Two states deliberately survive a rebuild:

- **Manual assignments** (`match_source='manual'`) — the matcher skips them
  entirely and will never quietly undo your decision. *Hand back to matcher*
  reverses it.
- **Dismissals** — a cleared item stays cleared while the matcher keeps
  suggesting the same model.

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
matcher             full rebuild         → car_model_id / review queue
```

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

## Built for an LLM that hasn't arrived yet

The analysis layer (via `nexus_chat`) comes later, but the schema is shaped for
it now:

- `raw_search_json` / `raw_detail_json` keep the untouched payloads, so a field
  nobody thought to extract can be back-filled by re-parsing — no re-scrape.
- Typed vehicle columns plus a resolved `car_model_id` let SQL narrow to
  "Camrys under $15k from 2015+" *before* anything reaches a model.
- `PriceHistory` is appended only on change, so "dropped $4k over three weeks"
  is a queryable signal rather than a diff nobody computed.
- `Listing.to_prompt_dict()` / `.to_markdown()` are the single place that
  decides how a listing is described to a model.

Listings that disappear flip `is_active` rather than being removed, because a
sold car is still evidence of what the market did.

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
| `matcher.py` | Scoring and the full rebuild. Read the docstring for why it isn't `token_set_ratio` |
| `runner.py` | Single-writer job runner: file lock, status file, click coalescing |
| `tasks.py` | CLI entry point for the timers and manual runs |
| `scrapers/` | Session bootstrap, GraphQL client, sweep, enrichment, parsing |
| `deploy/` | systemd units + server setup, tuning knobs, gotchas |

Deployment, tuning and troubleshooting: [`deploy/deploy.md`](deploy/deploy.md).
