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
MX-5s matched by the model sweep) that have not been analysed yet, sends each
one's photos and text to the **Claude Code CLI** (`analysis/claude_cli.py`,
headless `claude -p`, never the API), computes the match in code, and emails new
matches through `notify/mailer.py`. With no `SMTP_*` / `MAIL_*` environment the
email is written to `instance/outbox/` instead. `MX5_MAX_PER_RUN` (default 40)
caps CLI calls per run, because each one spends the owner's usage allowance.

*Geography.* Facebook candidates must be in the **Brisbane area**: the MX-5 Parts
category's own admitted places (learned from its Brisbane 100 km searches), or
`pricing.home_places()` while it has learned none. (It used to be "any QLD MX-5",
which pulled in Yeppoon and Cairns.) A hit of the category's own search with no
location at all is kept, since that search is Brisbane-bound server-side.

*Auctions.* The same run also judges **auction MX-5 lots** (Pickles, Manheim,
Grays, Slattery), nationwide, since the houses transport: live, not yet ended,
NB-compatible year (or none stated). Their analyses use their own kind,
`mx5_auction` (same schema and the same `compute_is_match`, a prompt that treats
the lot as a whole car: "available" = the panel is present and undamaged enough
to use), and one analysis per lot. They go in a separate **"At auction"** section
of the email (source, yard, auction end in Brisbane time, current price label,
damage, write-off status, driveable). Lots are taken soonest-ending first; they
are guaranteed up to half of `MX5_MAX_PER_RUN`, and either side hands its unused
room to the other. A matching lot whose auction has ended by email time is not
sent. Photos come from the lot's stored URLs; nothing is fetched from Facebook.

`python tasks.py report-fixers` does the same for new Brisbane cars to fix: it
rechecks the shortlist, analyses new prospects (repairs, resale anchored on real
comparable listings from `pricing.py`, margin), scores them in code, and emails a
ranked digest. Both run on systemd timers (`deploy/fb-report-*`).

The morning email also rates R33 Skylines (`analysis/skyline_r33.py`). Each
report can be switched off on the Reports page, with no restart
(`report_toggles.py`).

## When Facebook blocks the account

A dead or blocked login doesn't stop the scraping: searches run logged out
instead (first page of results only, from the big-city anchors), and the login is
tried again when a new one arrives or every 6 hours. To never touch the account
at all, set `FB_LOGGED_OUT_ONLY=1` or use the switch on the portal's Ops page
(`login_mode.py`).

Even with a working login, the scraper keeps it for one thing: the report
refreshes' look past the first page of a search, a few times a day. The sweep and
every listing page run logged out, nothing is sent to Facebook overnight, and
requests are a random few seconds apart (`pacing.py`; deploy/deploy.md, "How
Facebook sees it").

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
If the CLI is out of usage, logged out or overloaded, both reports pause (`instance/claude_pause.json`, an alert in `instance/alerts.json`, no listing loses a retry); see `tasks.py claude-status` / `claude-resume` and deploy.md.

### Verdicts on the pages

**Verdicts** lists every project car still for sale that the fixer report has judged
(`analysis/verdicts.py`, read-only): likely profit, hours, repairs, resale and risk,
sorted by profit for the work. Cars ruled out by the owner's limits are hidden until
*Include ruled out* is ticked, and one whose asking price has changed since says what
it was judged at. A listing's own page shows the verdict in full, repair by repair.

### Below market

Every scan ends by pricing the cars for sale (`valuation.py`, with the estimator
described next) and saving the result on the listing. A card says how far below the
market a car is when its price is in the cheapest quarter of cars like it, at least
10% under their median, and the estimate rests on enough of them (medium or high
confidence). Under 40% of the median nothing is said: that's a deposit, a typo or a
scam. Only a car that would count as a comparable is priced, so one described as
damaged never shows as cheap; a marked one whose description hasn't been fetched yet
is fetched ahead of the rest, since that's where the damage is admitted. *Most below
market* sorts by it, and a listing's own page shows the market figure either way.
Model and year are matched, trim isn't: a base model of a car that mostly sells in a
dearer trim can look cheaper than it is.

### Watchlist

The star on a card, or *Watch* on a listing's page, saves a car with a note. What
happens to the cars on it goes to the portal's notification bell only, never by email
(`watchlist.notices`, served at `/api/notices`): a price under the one it had when you
starred it, an auction ending within a day (marked as urgent in its last three hours,
`WATCH_AUCTION_LEAD_HOURS`), or sold, ended or no longer listed. A notice describes
the car as it is now, and its key changes only with new news, so the bell counts each
event once: a drop's key is the lowest price since you starred it (a price that goes
back up, or falls only part of the way back, is nothing new; a new low is), and an
auction's key carries its end date (a late bid's extra minutes are the same news, a
lot relisted for a later auction is new). A bid going up isn't news, and neither is a
price changed to a placeholder; when a car was starred at a placeholder price, the
first real price is where a drop is measured from. Watched Marketplace cars are
rechecked every three hours or so instead of every two days (not overnight), and never
deleted with the unmatched. Run on its own, the app has no bell: the Watchlist page
shows each car's price then and now.

### Price trends

**Trends** charts what `take_snapshot` writes every day (see "Resale prices" below):
for one make and model, the median asking price of clean comparables by date, one line
per year of manufacture, for the whole country or one state. Models are listed by how
many comparables their latest snapshot had, and the search box narrows the list. With
no year picked it draws the six years with the most comparables in the period (each
year keeps its colour when you pick it); a single year adds the middle half of prices
(25th to 75th percentile) as a band. A day whose figure rests on fewer than 8
comparables (`pricing.MIN_COMPS_HIGH`) has an open ring on its point, a gap of more
than a week between snapshots (the server off) breaks the line, and the table gives
every year's latest figures, the change since its first snapshot, how many days it has
and since when. Make and model are the snapshots' own keys (`/trends?make=mazda&model=mx5`,
from `/api/trends`, which returns the lines as JSON), so a trim is part of its model
("Corolla Ascent" is the Corolla), and models are named from the Cars taxonomy where it
has them. A listing's page links to its make and model's trend (and its year, if that
year has one) when there is one.

### Resale prices come from real comparables, Brisbane first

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
(`PriceSnapshot`) build history as part of every regular scrape, and the Trends page
draws it. The 7%
asking-to-sold haggle is an assumption, not a measurement — calibrate it from
real buys and sells.
`tasks.py price` also prints what the car has sold for at auction (see below) as
context; that figure is wholesale and is **not** in the estimate.

**The headline price is a Brisbane price.** The owner buys, repairs and resells
in Brisbane, so comparables are sorted into three tiers by seller location: the
*home area* (`pricing.home_places()`: the union of the enabled places learned by
every local category anchored at "Brisbane", state-filtered; a static list of
metro towns if none exist yet), the rest of QLD, and interstate. With **6 or
more** home comparables in the year window the estimate uses those alone.
Otherwise it blends all three as a weighted median/quartiles: weights home 1.0,
rest of QLD 0.6, interstate 0.35, and the QLD and interstate prices are first
multiplied by a **regional factor**, measured from the data: the median, over
every make/model/3-year band that has 3+ comparables both at home and elsewhere,
of home median / elsewhere median, clamped to 0.85-1.15 and 1.0 when fewer than 3
such bands exist (`pricing.regional_factor_info()` shows it). Year-window
widening, IQR trimming, km adjustment and the 7% haggle work as before.

`estimate_resale` returns the Brisbane figure as `median`/`p25`/`p75` (also under
`home`) **and** the old unweighted, unadjusted national figure under `national`,
plus `tiers` (comparables per tier), `scope` ("Brisbane 3 + QLD 4 + interstate 9
(x0.96)") and `regional_factor`. `tasks.py price` prints both, and the fixer
prompt and digest show both with Brisbane as the anchor. `ensure_comps` counts
only home + QLD comparables as "enough" (6 at home, or 8 with QLD), so plentiful
interstate data never suppresses the Brisbane search. A caveat: a learned place
list is only as good as the searches behind it; if a category learned far-off
towns, disable them on the Categories page (disabled places don't count).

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

## Auction sources

Four Australian auction sites (Pickles, Manheim, Grays, Slattery) feed the same
`listing` table as Marketplace. `Listing.source` says which: `facebook` for
everything scraped before this existed, otherwise the site's name. An auction
lot's id is `<source>-<site id>` (`pickles-12345`), its photos and thumbnail are
cached like any other, and the same matcher classifies it: by model like any
listing, and into a local category by *distance* from the category's anchor
(auction yards have coordinates, not Marketplace place labels; a lot with none is
never admitted to a geo-gated category).

**An auction price is a bid, not an asking price.** `price_amount` is the current
bid, buy-now or starting figure, and `price_kind` says which; the grid shows it
as "bid $1,200" / "buy now $3,000" / "no bids". A starting or current bid under
$50 (or a $1,000 "starting") is only where bidding opens: it is stored as *no
price* and shown as "starting bid", so it can never sort, filter or pass a price
ceiling as "cheap". For that reason auction lots are
kept out of the resale comparables (`pricing.py`) and the fixer prospect report
for now, and a category's *minimum* price does not apply to them (a $1 opening bid
says nothing about the car).

Everything Facebook-specific skips them: enrichment, rechecks, gallery repair and
staleness. A lot ends when its `auction_end` passes and its site's latest fetch no
longer returns it; it is marked inactive, never deleted. A lot the adapter returns
as sold, or already past its end (Slattery's listing still shows lots that closed
minutes ago), is stored inactive on the spot and "seen again" does not reopen it;
only a later end time (a soft-close extension) does. A sale price lands in the
price history.

**Statutory write-offs** can never be re-registered, so a category skips any
listing whose `wovr`, title or description says so (`allow_statutory_wo`, off by
default, editable in the category's Settings). MX-5 Parts turns it on: a parts
donor needn't be registrable.

Adapters live in `scrapers/auctions/<source>.py` and only fetch (contract in
`base.py`). Pickles is JSON, Manheim and Slattery are server-rendered pages, and
Grays renders its lots in the browser, so its adapter loads the public search
pages in headless Chromium (Playwright, already needed for the Facebook
bootstrap) and reads the rendered page; it never calls Grays' search backend
directly. `scrapers/auctions/ingest.py` does all the database work, on its own
timer (`fb-auctions`) and not in `tasks.py all`. The Listings page filters by
source. See `deploy/deploy.md` for the knobs.

**Slattery sold prices** are the one real sold price any source shows: an ended
lot keeps its public page `/assets/{id}` with `salePrice`. After each `auctions`
run the `slattery_sold` step fetches the page of every known Slattery lot that
ended 2+ hours ago (once each, at most `SLATTERY_SOLD_BUDGET` = 30 pages a run,
2-4 s apart) and stores the outcome in `AuctionSale` (`sold`, `passed_in`,
`unknown`; a vendor withdrawal isn't distinguishable on the page), marking the
Listing sold/inactive with the price in its history. `tasks.py slattery-sold
[--limit N] [--backfill N]` runs it by hand; `--backfill` also tries N lot ids
from the public sitemap we never saw. The sitemap has no category or useful
date, so each id costs a page fetch (it is mostly stale lots, many already
gone, and most are not cars): opt-in, capped, never on the timer.
`tasks.py sold mazda mx-5 [year]` prints the history (read-only). These are
**hammer prices before the buyer's premium, on mostly damaged, fleet and repo
stock bought by the trade**: stored and reported apart
(`pricing.auction_sold_summary`, split clean vs damaged), shown in `tasks.py price`
and the fixer prompt/digest as labelled context, and never part of the resale
comparables or the 7% haggle.

## Layout

| Path | What |
|---|---|
| `models.py` | Schema + the LLM-facing render helpers |
| `matcher.py` | Scoring and the full rebuild, both axes. Read the docstring for why it isn't `token_set_ratio`, and `phrase_score` for why categories need locality |
| `valuation.py`, `watchlist.py` | What each car for sale is worth; the cars you're watching and their notices |
| `trends.py` | The Trends page's data: price snapshots as lines by year |
| `runner.py` | Single-writer job runner: file lock, status file, click coalescing |
| `tasks.py` | CLI entry point for the timers and manual runs |
| `scrapers/` | Session bootstrap, GraphQL client, sweep, enrichment, parsing |
| `scrapers/auctions/` | Auction-site adapters (fetch only), `ingest.py` (the DB side), `yards.py` (yard/suburb coordinates) |
| `deploy/` | systemd units + server setup, tuning knobs, gotchas |

Deployment, tuning and troubleshooting: [`deploy/deploy.md`](deploy/deploy.md).

**Server setup** (SMTP, Claude CLI login, timers, all without committing a secret): follow the checklist at the top of [`deploy/deploy.md`](deploy/deploy.md). In short: `bash deploy/server_setup.sh`, fill in `.env` (template: `deploy/facebook_scraper.env.example`), log `claude` in once, then `python tasks.py check-config` and `python tasks.py test-email`.
