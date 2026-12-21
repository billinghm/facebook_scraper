# Deploying the Marketplace scraper on nexus

## Server setup checklist

The server is not always on, and these steps are done by the owner on it. No
secret is ever committed: everything you fill in lives in `.env` (gitignored)
or in the Claude CLI's own login store.

1. **Pull** the repo on the server, then `cd apps/facebook_scraper`.
2. **Run the setup script** (add `--dry-run` first to see what it will do):
   ```bash
   bash deploy/server_setup.sh --dry-run
   bash deploy/server_setup.sh            # sudo is used only for /etc/systemd
   ```
   It installs the Python dependencies and **Playwright Chromium** (needed for
   credential capture *and* the Grays auction adapter; add `--with-deps` on a
   bare server), creates `.env` from `deploy/facebook_scraper.env.example`
   (mode 600) **and stops there**, checks the `claude` CLI, and installs and
   enables every `fb-*` timer with your user and paths substituted in.
3. **Fill in `.env`** (`$EDITOR .env`): `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`,
   `SMTP_PASSWORD`, `MAIL_FROM`, `MAIL_TO`. Leave `ANTHROPIC_API_KEY` unset.
   Re-run the script; it carries on from step 2.
4. **Log the Claude CLI in, once, as the service user**: run `claude`, type
   `/login`, pick the subscription account. (Install it first if the script says
   it is missing.) The reports then reuse that stored login, headless.
5. **`python tasks.py check-config`**: read-only report. Everything should be
   `ok` except what you have not done yet (it never prints secret values and
   fails if `ANTHROPIC_API_KEY` is set anywhere).
6. **`python tasks.py test-email`**: sends one line through your SMTP settings.
   Without SMTP configured it writes the dry-run file to `instance/outbox/`
   instead.
7. **Facebook session**, one of:
   - *Easiest:* on your Windows machine run `python init_session.py`, log in by
     hand, then copy `instance/storage_state.json` to the server's `instance/`.
     (`init_session.py` starts a visible Chrome, so it cannot run on a headless
     server.)
   - *Or* export your facebook.com cookies from a normal browser and run
     `python import_cookies.py cookies.json` on the server.
   Then, on the server: `python tasks.py bootstrap` (captures the GraphQL
   credentials with the headless Chromium) and `python tasks.py all --limit 1`
   (a one-pair smoke test).
8. **Timers**: setup already ran `systemctl enable --now` on each. Confirm with
   `systemctl list-timers 'fb-*' --all`, and fire one by hand:
   `sudo systemctl start fb-report-mx5.service`.

`python` above is the venv's (`<venv>/bin/python`). Re-running `server_setup.sh`
is always safe: it only changes what differs.

---

The units in this directory: `fb-scrape` (sweep, enrich, match), `fb-auctions`,
`fb-report-mx5` and `fb-report-fixers`, each a `.service` that does the work and
a `.timer` that decides when. Same shape as the `ct-scrape-*` units already on
the box; `fb-scrape` differs deliberately, with an irregular interval instead of
a fixed clock time. The committed units are templates written for user
`billinghm` and `/home/billinghm/Documents/projects/portal/...`;
`server_setup.sh` rewrites the user and paths for the real machine when it
installs them, so the repo copies are never edited.

---

## How it works

```
fb-scrape.timer  ──fires every 45-75 min──▶  fb-scrape.service
                                                    │
                                          tasks.py all
                                                    │
                                     ┌──────────────┴──────────────┐
                                     │   takes the scrape lock     │
                                     └──────────────┬──────────────┘
                                                    │
                    1. sweep     reads /cars, /categories + /locations, searches Facebook
                    2. enrich    fills in description, odometer, photos
                    3. recheck   re-fetches classified listings: still for sale? price?
                    4. match     re-scores every listing against the taxonomy
```

Everything runs **outside gunicorn** as a short-lived process. The web app never
scrapes; it only reads the database and, when you press *Scrape now*, launches
this same `tasks.py` as a detached subprocess. One code path, whether the
trigger was a timer or a button.

### What gets scraped is configured in the browser, not here

This is the part worth internalising: **the units contain no cars, no search
terms and no locations.** Every run reads them from the database:

| Page | Supplies |
|---|---|
| `/facebook/cars` | Which models are enabled, each one's search term, price bounds, match thresholds and **priority** |
| `/facebook/categories` | The second axis — themed hunts ("Fixer Cars") and their terms, price bounds and exclusions |
| `/facebook/locations` | Which anchors are enabled and their radius |

Add a Nissan Patrol on the Cars page and the next run picks it up. No file edit,
no `daemon-reload`, no restart. Disable a model and it stops being searched.
That's why there is nothing to keep in sync between the UI and the server.

### Why the interval is irregular

`OnUnitInactiveSec=45min` + `RandomizedDelaySec=30min` gives a real gap of
**45-75 minutes, measured from when the previous run finished**.

- *From the finish, not the start* — a slow run (waiting on the lock, or a
  deliberate backfill) can never queue up behind itself.
- *Jittered* — a perfectly regular request pattern is a poor look from a
  personal account, and it stops this firing in lockstep with the
  `ct-scrape-*` timers on the same box every half hour.

### How Facebook sees it (`pacing.py`)

- **Quiet hours**, 23:30 to 06:30 server time (`FB_QUIET_HOURS`): no request to
  Facebook at all. Each edge moves by up to 20 minutes, differently every day.
  Timer runs still fire and do the steps that don't touch Facebook. A run
  started with *Scrape now* ignores the quiet hours.
- **Random gaps** of 3 to 12 seconds between requests, searches and listing
  pages alike (`FB_MIN_INTERVAL`, `FB_MAX_INTERVAL`).
- **Logged out for nearly everything.** The sweep searches logged out (first
  page of each search), and listing pages are always fetched logged out: they
  carry the same data. The login is used only by the report refreshes, to look
  past the first page of a search whose first page came back full and mostly
  new, and only `FB_LOGGED_IN_PER_DAY` (15) times a day. Logged-out-only mode
  (the Ops switch) stops even that.
- **Removed listings.** Logged out, Facebook answers a removed listing's page by
  redirecting to its login page. A listing redirected twice, at least 20 hours
  apart, that no search has seen for 3 days, is marked gone. If a listing a
  search saw in the last day is redirected too, Facebook is walling everything,
  and nothing is marked gone for the rest of that run.
- **Searches right before each report.** The MX-5 report (07:00, 14:00,
  19:00) and the fixer report (07:30, 12:30, 18:30, plus 00:30 for auction lots
  only) first search what they read, enrich what that found
  (`FB_REPORT_FILL_BUDGET`), re-match, and only then judge and email.

### One writer, always

Every scrape takes an exclusive lock on `instance/scrape.lock` before touching
the database. The timer, the *Scrape now* button and a manual `tasks.py` run all
go through it, so two writers on the shared SQLite file is structurally
impossible. If a run starts while another is going, it waits rather than
corrupting anything — you'll see `waiting for scrape lock` in the log.

### Two axes, two rotations

A run sweeps **both** search axes, each with its own budget and its own state
table, and they never share:

```
models      enabled CarModels  x anchors  →  FB_SWEEP_BUDGET     (scan_state)
categories  searchable terms   x anchors  →  FB_CATEGORY_BUDGET  (category_scan_state)
```

Keeping them separate is the whole point. Adding a dozen "needs work" phrases
must not push the Hilux you're actually hunting to the back of the queue, and
adding twenty car models must not stall the fixer sweep. One shared budget would
make every category term a tax on the other axis.

Only **searched** category terms cost anything here. A term marked match-only on
the Categories page is scored against listings the other searches already
brought back, and never issues a request — which is why the page tells you what
each searched term costs (`terms × enabled anchors` per full rotation).

A **local** category — pinned to one anchor with its own radius, which is what
the Brisbane fixer hunt is — contributes one pair per searched term instead of
one per anchor. Fourteen searched phrases are fourteen pairs, well inside the
default budget, so the whole local grid comes round every run. Its membership is
also gated by the towns its own searches have returned (the Places list on the
Categories page), which is why it admits nothing until its first sweep.

Listings are marked stale once, after *both* axes have run, so a car that only
the category sweep re-saw is never flipped inactive by the model sweep.

### The round-robin, and why a run doesn't scrape everything

The sweep grid is *enabled models × enabled anchors*. Five models over twelve
anchors is 60 pairs; thirty models is 360, which no 30-minute cadence can cover.

So a run scans the **stalest `FB_SWEEP_BUDGET` pairs** and stamps them. Every
pair comes round in rotation, and adding models stretches the revisit interval
smoothly instead of overrunning the schedule.

```
full cycle ≈ (pairs ÷ FB_SWEEP_BUDGET) × 30 min
```

At the defaults, 360 pairs cycle about every 3 hours. If one car needs checking
more often than the rotation allows, raise **its priority** on the Cars page —
that weights the staleness sort — rather than raising the budget for everything.

---

## First-time setup (manual equivalent of `server_setup.sh`)

Prefer the checklist above. These are the individual steps it performs, for when
you want to do one by hand.

```bash
cd ~/Documents/projects/portal
VENV=~/Documents/projects/portal/venv          # or .venv — check which you have

# 1. Dependencies (adds playwright + rapidfuzz to the shared portal venv).
"$VENV/bin/pip" install -r requirements.txt

# 2. Chromium, for capturing Facebook's GraphQL credentials. ~400MB, one-off.
#    It runs only when credentials go stale, never per search.
"$VENV/bin/playwright" install chromium
sudo "$VENV/bin/playwright" install-deps chromium     # shared libs, on a bare server

cd apps/facebook_scraper

# 3. Log in ONCE, by hand. init_session.py opens a real Chrome window, so on a
#    headless server run it on Windows and copy instance/storage_state.json to
#    nexus, or use import_cookies.py with cookies exported from your browser.
"$VENV/bin/python" init_session.py       # only where a desktop Chrome exists

# 4. Anchors + a starter taxonomy (idempotent; skip if you'll add cars in the UI).
"$VENV/bin/python" seed.py

# 5. Capture credentials, then smoke-test ONE pair before enabling the timer.
"$VENV/bin/python" tasks.py bootstrap
"$VENV/bin/python" tasks.py all --limit 1
sqlite3 instance/marketplace.db "PRAGMA integrity_check;"      # expect: ok
```

If a run logs `filelock is not installed — refusing to scrape`, step 1 didn't
take. That guard is deliberate: it fails closed rather than risk two writers.

## Install the units

`bash deploy/server_setup.sh` does this for all four pairs (see the checklist).
By hand, the units must first have `User=`, `WorkingDirectory=`, `ExecStart=`
and the `/home/billinghm` PATH rewritten for your machine, which is what the
script's `sed` step does; copying the committed files unedited only works if the
user and paths happen to match.

```bash
sudo cp fb-scrape.service fb-scrape.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fb-scrape.timer
```

Note you enable the **timer**, not the service. The service is oneshot; enabling
it would try to run it at boot and leave it "failed" afterwards.

## Verify

```bash
systemctl list-timers fb-scrape.timer --all     # armed, with a next-fire time
sudo systemctl start fb-scrape.service          # fire one now, don't wait
journalctl -u fb-scrape.service -n 50 --no-pager
tail -f logs/app.log                            # same log the web app writes
```

A healthy run looks like:

```
Job 'all' (scheduled) waiting for scrape lock...
Sweeping 60 of 360 pairs (budget 60)
  Toyota Hilux  @ Cairns   193 seen, 193 new
Sweeping 24 of 96 category pairs (budget 24)
  Fixer Cars/needs work  @ Cairns    48 seen,  12 new
Sweep complete: 84 pairs, 1252 seen, 99 new (models: 60 pairs / 87 new, categories: 24 pairs / 12 new)
Enriching 40 listings (budget 40)
Rechecking 20 listings (budget 20)
Recheck complete: {'checked': 20, 'live': 17, 'gone': 2, 'sold': 1, 'price_changes': 3, 'missed': 0}
Matching rebuild complete: {'auto_matched': 71, 'review_pending': 2, 'categorised': 38, ...}
```

---

## Tuning

Everything is an environment variable. Two places set them:

- **`.env`** (see `deploy/facebook_scraper.env.example`, which lists every
  setting with its code default). `tasks.py` loads it before importing anything
  else, so timers, dashboard buttons and manual runs all see it.
- **`Environment=` lines in the units**, which *win* over `.env` (the process
  environment is never overridden). The units pin the budgets in the tables
  below; to change one of those, edit the unit and run
  `sudo systemctl daemon-reload` (note `server_setup.sh` overwrites the
  installed units from the repo copies, so change them in the repo too). A
  setting the units do not pin can simply go in `.env`.

The Defaults below are the code defaults; where a unit pins something else, the
table says so.

| Variable | Default | Effect |
|---|---|---|
| `FB_SEARCHES_PER_DAY` | 40 | **The main dial.** The report refreshes search on top of it. Facebook search requests (one per results page) per day, topped up evenly between runs; each run spends what has built up on the stalest pairs of both axes, so the whole grid still comes round, just spread out. Searching the whole grid every run (~3,000 searches a day) got the scraper's account blocked from search on 2026-12-03. 0 = the old per-run budgets below. |
| `FB_SEARCH_BURST` | 4 | Most searches that can build up (e.g. after the server was off). |
| `FB_SWEEP_BUDGET` | 60 | Model pairs per run, only when `FB_SEARCHES_PER_DAY=0`. |
| `FB_CATEGORY_BUDGET` | 24 | Category pairs per run, only when `FB_SEARCHES_PER_DAY=0`. 0 disables the category axis either way. |
| `FB_DETAIL_BUDGET` | 15 | Listings enriched per sweep. One request each. |
| `FB_REPORT_FILL_BUDGET` | 40 | Listings enriched right before a report, after its searches. |
| `FB_RECHECK_BUDGET` | 8 | Classified listings whose item page is re-fetched per run: still for sale, current price. One request each. 0 disables. |
| `FB_RECHECK_MIN_AGE_HOURS` | 48 | A listing is rechecked only when neither a recheck nor a search has seen it for this long. |
| `FB_WATCHED_MIN_AGE_HOURS` | 3 | The same for a car on the watchlist. They go first, out of the same `FB_RECHECK_BUDGET`, so about 20 watched Marketplace cars use all of it. |
| `WATCH_AUCTION_LEAD_HOURS` | 3 | How long before a watched auction ends its notification is marked urgent. |
| `FB_CONFIRM_MAX_AGE_HOURS` | 2 | Right before the fixer or MX-5/R33 email, each Facebook listing in it not checked within this many hours has its item page fetched again; sold or gone ones are left out. 0 disables. |
| `FB_MIN_INTERVAL` | 3 | Shortest random gap between Facebook requests, in seconds. |
| `FB_MAX_INTERVAL` | 12 | Longest; default 4x the shortest. |
| `FB_QUIET_HOURS` | 23:30-06:30 | No Facebook requests (server time). Empty = none. `FB_QUIET_JITTER_MIN` (20) moves each edge. |
| `FB_SWEEP_LOGGED_IN` | 0 | 1 = the sweep searches with the login, probing while search is blocked, as it used to. |
| `FB_DETAIL_LOGGED_IN` | 0 | 1 = listing pages are fetched with the login. |
| `FB_LOGGED_IN_PER_DAY` | 15 | Logged-in searches a day, for the report refreshes' deeper pages. `FB_LOGGED_IN_BURST` (6) is the most that builds up; `FB_TOPUP_PAGES` (4) the most pages one takes. |
| `FB_LOOKBACK_PAGES` | 0 | 0 = stop at the first page with nothing new. N forces N pages, for a backfill. |
| `FB_MAX_PAGES` | 10 | Hard ceiling per search. |
| `COMPS_SOLD_MAX_PER_RUN` | 5 | Sold searches per fixer report: for each make/model the report prices, Marketplace's Sold filter around Brisbane (300 km), so the estimate's sold proxy sees what cars like it actually sold for. Sold rows are stored sold and inactive. 0 disables. |
| `COMPS_SOLD_DAYS` | 7 | A make/model's sold search is redone at most this often (a day, if it found nothing). |
| `COMPS_SOLD_PAGES` | 1 | Pages (24 listings) per sold search. |
| `FB_MATCH_THRESHOLD` | 90 | Auto-assign at or above this score. |
| `FB_REVIEW_THRESHOLD` | 80 | Send to the review queue at or above this score. |
| `FB_AUCTION_BUDGET` | 40 | Auction queries (source x model/category) fetched per run, stalest first. Set in `fb-auctions.service`. 0 disables. |
| `FB_AUCTION_MAX_PAGES` | 3 | Result pages per auction query. Manheim's sales are always read to the end. |
| `FB_AUCTION_SOURCES` | all four | Comma list of auction sources to run (`pickles,manheim,grays,slattery`). Drops a blocking site without a code change. |
| `FB_AUCTION_PHOTO_BUDGET` | 60 | Thumbnails downloaded per auction run, for classified lots only. |
| `SLATTERY_SOLD_BUDGET` | 30 | Slattery lot pages fetched per run to record sold prices of ended lots (the `slattery_sold` step of the `auctions` job). 0 disables. |
| `SLATTERY_SOLD_GRACE_HOURS` | 2 | How long after a lot closes before its result is read (results post late). |

Thresholds are also settable **per model** on the Cars page, which is usually
what you want — the env vars are only the fallback default.

## Other commands

```bash
"$VENV/bin/python" tasks.py search              # sweep + match, skip enrichment
"$VENV/bin/python" tasks.py detail              # enrich the backlog + match
"$VENV/bin/python" tasks.py rematch             # re-classify only, no network
"$VENV/bin/python" tasks.py bootstrap           # force a credential recapture
"$VENV/bin/python" tasks.py purge-unmatched         # dry run: count listings matching no model
"$VENV/bin/python" tasks.py purge-unmatched --yes   # delete them — disk reclamation only
"$VENV/bin/python" tasks.py wait-idle           # block until no scrape is running
```

`wait-idle` is what a deploy script should call before pulling code, so a
`git pull` never lands mid-scrape.

---

## Troubleshooting

**`filelock is not installed — refusing to scrape`**
Dependencies didn't install into the venv the unit uses. Re-run step 1 against
the same venv as `ExecStart`.

**Runs log a login redirect, or every search fails**
The Facebook session expired. Re-run `init_session.py`. Sessions last months;
if this happens weekly, the account is probably being challenged — check it by
logging in normally.

**`recapturing once` occasionally**
Normal. Facebook rotates its GraphQL query ids and the client notices, captures
a fresh one and carries on. A recapture cooldown means it can happen at most
once every 10 minutes no matter how many searches fail.

**`recapturing once` on every single run**
Not normal. Either the session has expired (above), or Facebook changed the
search request shape. Check `instance/sample_search_response.json` — it holds
the last real response body, including error pages.

**A run takes far longer than 35 minutes**
It's waiting on the lock, which means something else is still going. Check with
`systemctl status fb-scrape.service` and look for `waiting for scrape lock`. If
nothing is actually running, delete `instance/scrape.lock`.

**Everything suddenly shows as unmatched**
A brand or model was deleted on the Cars page. Deleting a brand cascades to its
models and unassigns every listing that matched them — the listings are still
there. Re-add the brand and run `tasks.py rematch`. Deleting a *category* is the
same story on the other axis: the listings stay, they just stop being members.

**A category matches nothing**
If it is local (pinned to an anchor), look at its Places first: it admits nothing
until its own searches have returned listings and taught it which towns are
inside the radius, so a freshly created local category is empty until the first
sweep. Then check what its terms are matched against. Descriptions only exist after
enrichment (`detail_fetched_at`), so a phrase that only ever appears in body
text can't fire on a listing that hasn't been enriched yet — the category fills
in over the following runs rather than immediately. Terms in the *title* match
straight away. Also check the category's price bounds: they gate membership as
well as the search, so a car priced outside them is excluded even if the words
match.

**Disk filling up**
`static/listing_photos/` grows ~30-60KB per listing. `tasks.py purge-unmatched
--yes` removes junk listings and their images together. SQLite's WAL can also
hold tens of MB after a large delete — reclaim it with:

```bash
sqlite3 instance/marketplace.db "PRAGMA wal_checkpoint(TRUNCATE); VACUUM;"
```

The photos can live on a bigger drive: move the folder there with no scrape
running and leave a link called `static/listing_photos` in its place. While that
drive isn't mounted, photos don't show and new ones aren't saved.

---

## Notes

- **Use a dedicated Facebook account.** Scraping Marketplace breaches
  Facebook's terms; the realistic consequence is the account being restricted.
- **Don't double-schedule.** Scraping lives only in this timer and the dashboard
  button. Any leftover cron entry would fight the same lock.
- **`instance/` and `static/listing_photos/` are gitignored**, so a `git pull`
  never touches the live database, the session cookies or the cached images.

---

## The auction unit: `fb-auctions`

A third service/timer pair, separate from the Facebook scrape and **not part of
`tasks.py all`**. It fetches lots from four auction sites (Pickles, Manheim,
Grays, Slattery) and stores them as ordinary listings with a `source` other than
`facebook`; see "Auction sources" in the README for what that means.

| Unit | Runs | Command | Per-run cap |
|---|---|---|---|
| `fb-auctions` | 03:15, 09:15, 15:15, 21:15 | `tasks.py auctions` | `FB_AUCTION_BUDGET=40` |

```bash
sudo cp fb-auctions.service fb-auctions.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fb-auctions.timer
```

`OnCalendar=` with `Persistent=true`, like the report units: a slot missed while
the server was off fires once at the next boot. The run is staleness-driven, not
clock-driven: each run fetches the `FB_AUCTION_BUDGET` queries fetched longest
ago (one per source per enabled model, plus one per source per enabled *local*
category), so a long outage means one ordinary run, not a burst.

Smoke-test an adapter by hand, read-only (no DB, no lock):

```bash
python tasks.py auction-test pickles mazda mx-5
python tasks.py auctions --source pickles --limit 2    # real run, one source, two queries
```

A source that fails (blocked, site changed) is logged and skipped for the rest of
the run, and its lots are **not** expired on account of it. To switch one off
until it is fixed, set `FB_AUCTION_SOURCES` to the others.

---

## The report units: `fb-report-mx5` and `fb-report-fixers`

Two more service/timer pairs, separate from the scrape. They take listings
already in the database, send each one's photos and text to the **Claude Code
CLI**, and email the results. One exception: `report-mx5` first searches
Facebook afresh for exactly what it reads (MX-5s around Brisbane, the MX-5 Parts
category, Skylines from Brisbane, Sydney, Melbourne, Townsville and Cairns, and
the Sold search for those model pairs when due), outside `FB_SEARCHES_PER_DAY`,
then enriches what it found and re-matches; `report-fixers` does the same with
the Fixer Cars terms (14 searches). Logged out, first pages, with a logged-in
look deeper where a first page was full of new listings (see "How Facebook
sees it").

| Unit | Runs | Command | Per-run cap |
|---|---|---|---|
| `fb-report-mx5` | 07:00, 14:00, 19:00 | `tasks.py report-mx5` | `MX5_MAX_PER_RUN=40` (unit) |
| `fb-report-fixers` | 00:30 (auction lots only), 07:30, 12:30, 18:30 | `tasks.py report-fixers` | `FIXER_MAX_PER_RUN=30` (unit) |

`server_setup.sh` installs these too. By hand, the same way as the scrape units
(enable the **timers**):

```bash
sudo cp fb-report-mx5.service fb-report-mx5.timer fb-report-fixers.service fb-report-fixers.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fb-report-mx5.timer fb-report-fixers.timer
```

### Scheduling when the server is often off

These use `OnCalendar=` with `Persistent=true`, not `OnUnitInactiveSec=`: a run
missed while the box was down fires once at the next boot, and
`RandomizedDelaySec` plus `After=network-online.target` keep that boot-time run
from firing before the network is up. Nothing in the reports depends on the
schedule: each run takes whatever has not been analysed yet (no
`ListingAnalysis` row for that report, or an error row with fewer than 3
attempts), so one catch-up run after a long outage covers everything.

### Requirements on the server (one-off, by the owner)

1. **Install the Claude Code CLI and log in once, interactively**, as the unit's
   `User=` (run `claude` and sign in with the subscription account). The reports
   run headless `claude -p` and reuse that stored login.
2. **`ANTHROPIC_API_KEY` must NOT be set** for these units, in the unit files, in
   `apps/facebook_scraper/.env`, or in the service user's environment. With a key
   present the CLI bills per token instead of using the subscription. The code
   strips `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` from the child process as
   a backstop, but keep them out.
3. **`claude` must be findable by the unit.** systemd does not read shell
   profiles; the units set `PATH` to include `~/.local/bin` (where the native
   installer puts it). If it is installed elsewhere, set
   `CLAUDE_BIN=/full/path/to/claude` in `.env` (or edit the unit's `PATH`).
   Check the login without spending any usage, as the service user:
   `claude auth status` (also done by `tasks.py check-config` and
   `server_setup.sh`).
4. **SMTP settings** go in `apps/facebook_scraper/.env` (gitignored, loaded by
   `tasks.py` before anything else; `chmod 600` it; template:
   `deploy/facebook_scraper.env.example`): `SMTP_HOST`, `SMTP_PORT` (587), `SMTP_USER`,
   `SMTP_PASSWORD`, `SMTP_STARTTLS` (on), `MAIL_FROM`, `MAIL_TO`
   (comma-separated). With any of host/from/to missing, mail is not sent: each
   digest is written to `instance/outbox/` as `.html` and `.txt`, and counted as
   delivered so it is not re-sent later.

### The fixer report at auction, the overflow model, and the Skyline/MX-5 watch

`fb-report-fixers` also judges **QLD auction lots** from all four houses, salvage
and clean (Manheim's passenger catalogue is fetched too), ending soonest first,
statutory write-offs excluded. An auction has no asking price, so the model gives
resale and repair figures and the code works out a **max bid** (leaves
`FIXER_AUCTION_TARGET_PROFIT` at the expected figures) and a **break-even bid**
(worst case), both net of `AUCTION_BUYER_PREMIUM_PCT` fees. They go in the email's
"At auction" section, ranked by headroom over the public price.

A lot worth more than `FIXER_AUCTION_MAX_RESALE` (10000) once fixed is dropped: before
the CLI call when Marketplace comparables say so, and from the email when the model's
own resale midpoint does. `FIXER_AUCTION_MAX_PRICE` (10000) is the most the owner will
pay: a lot already bid past it is skipped, and one whose suggested max bid is past it is
not emailed. Skylines are exempt from all of these. Salvage lots (a write-off status;
accident, hail, flood, fire, malicious or theft damage; not driveable; or in Manheim's
damaged catalogue) are exempt from the resale cap only, since what they are worth once
fixed can't be judged from the listing. Cosmetic condition notes ("scratches and dents
visible") do not make a lot salvage. Lots scoring under `FIXER_MIN_SCORE` are not emailed.

Repair costs are itemised and grounded: each repair says whether the ad states it, the
photos show it, it is the likely cause of a stated symptom, or it is routine (safety
certificate, registration, WOVR inspection), with the part priced. The code adds the items
up itself; that sum, not the model's total, drives the margin and the max bid.

What each house shows publicly, and so what the price evidence can be:

| House | Live price | After it closes |
|---|---|---|
| Pickles | none (bids are never public; sometimes a starting bid) | nothing: the lot leaves the index |
| Manheim | starting bid only | nothing |
| Grays | current bid, reserve met or not | just "Closed": the **last bid seen** is recorded (`AuctionSale.outcome = last_bid`) as a lower bound |
| Slattery | current bid | the real sale price (`slattery_sold`) |

Every prospect, Facebook or auction, is shown Marketplace asking prices, Marketplace
**confirmed-sold** listings (last asking price), Slattery sold prices and Grays
last bids. Only Marketplace asking prices set the resale estimate; the rest are context.

**Overflow:** the first `FIXER_MAX_PER_RUN` Facebook prospects and
`FIXER_AUCTION_MAX_PER_RUN` auction lots use the primary model. If more are
waiting, up to `FIXER_OVERFLOW_MAX_PER_RUN` / `FIXER_AUCTION_OVERFLOW_MAX_PER_RUN`
more run on `FIXER_OVERFLOW_MODEL` (Sonnet), so a backlog is cleared instead of
left behind. The email marks those "backlog overflow". A usage limit still pauses everything.

**Watch:** every live Skyline or MX-5 at any house, anywhere in Australia, is
listed once under "Interesting at auction" (no CLI call). `fb-auctions` searches
plain "Nissan Skyline" and "Mazda MX-5" nationwide (`WATCH_MODELS` in
`scrapers/auctions/ingest.py`) unless an enabled car model already covers them.

**Marketplace Skylines** go in the MX-5 email instead, but only R33s, each rated out
of 100 for buying (`analysis/skyline_r33.py`). Every possible R33 is first screened
by a cheap model (`R33_SCREEN_MODEL`, Haiku: text and two photos, "is this a whole
R33 for sale?"), so parts, wanted ads and other generations never reach the rating
model (`R33_MODEL`, Sonnet). There is no plain list of other Skylines any more.

### Switching reports off

The **Reports** page (`/facebook/reports`) switches each report on or off, kept in
`instance/report_toggles.json`; the next scheduled run follows it, no deploy or
restart. From a shell: `python tasks.py reports` (show), `python tasks.py reports off
fixers`, `... on fixers`. Switches: `fixers` (with it off the fixer job only sends the
Skyline/MX-5 auction watch list, no Claude calls), `mx5` (MX-5 parts) and `r33` (R33
ratings); the 07:00 job is skipped when both of those are off. Whatever a switched-off
report would have sent waits, unsent, until it is switched back on.

### When Claude runs out of usage (or is logged out)

The reports classify each failed CLI call (`analysis/claude_cli.py`). A **usage
limit** (5-hour or weekly), a **logged-out CLI** or an **overloaded API** is not
the listing's fault, so the run stops calling the CLI, leaves that listing's
retry count alone, and writes a pause to `instance/claude_pause.json`. Until it
expires both reports skip every CLI call (they still recheck the fixer shortlist
and email matches already found). The pause is recorded as an alert in
`instance/alerts.json` for the portal's daily digest; this app sends no alert email itself.

| Pause | Lasts until | What to do |
|---|---|---|
| usage limit | the reset time in the CLI's message, else `CLAUDE_PAUSE_LIMIT_MINUTES` (60) | nothing; the next run after that tries one listing and carries on if it works |
| overloaded | 15 minutes | nothing |
| logged out | until fixed | as the service user run `claude`, then `/login`; then `tasks.py claude-resume` (or wait: the next run clears it once a call succeeds) |

Timeouts and other failures still count an attempt against that listing (3
strikes). `tasks.py claude-status` prints the pause (also shown by
`check-config`); `tasks.py claude-resume` clears it and gives back the retries
that earlier runs had burned on limit/login/overload errors (this repair also runs
automatically at the start of every report).

### Alerts for the portal digest

`instance/alerts.json` lists what is wrong right now (removed when it resolves):
`claude_usage_limit`, `claude_logged_out`, `claude_overloaded` (above);
`fb_session_expired` (the login is dead: a logged-in search hit a login or
checkpoint redirect or a logged-out page, credential capture failed, or 20
searches in a row saw nothing while listing pages also failed. The run does NOT
fail: from that search on, every search runs LOGGED OUT as below, and a run
retries the login when `storage_state.json` has changed or every 6 hours,
clearing the alert when a logged-in probe for "toyota" in Brisbane sees listings.
To fix: log in to the account in a browser and clear any checkpoint, then run
`init_session.py` and copy `storage_state.json` to the server, or use
`import_cookies.py`); `fb_search_throttled` (20 searches in a row saw
nothing while listing pages still loaded: Facebook is blocking search for the
account. While it is up every search runs LOGGED OUT instead
(`scrapers/public_search.py`: no cookies, first page of 24 only, location by
Facebook's city-page id, radius/price/Sold honoured, no category filter), and
each run first sends one logged-in probe; the first probe that sees listings
clears the alert and searching goes back to the account);
`auction_<source>_failing` (every fetch from
that source failed for 24 h). `tasks.py check-config` lists them. The `all` job
also fills missing `fb_category_id` values from stored payloads before it sweeps.

### What it costs, and the caps

Every analysis is one CLI call with up to 10 photos (`MX5_MAX_PHOTOS`,
`FIXER_MAX_PHOTOS`). Measured on three real MX-5 analyses: roughly 30 seconds
each and about $0.14 each at API-equivalent rates. On the subscription that is
not money, it is **usage against the weekly limit**, so the caps matter:

| Variable | Default | Effect |
|---|---|---|
| `MX5_MAX_PER_RUN` | 40 (unit pins 40) | CLI calls per MX-5 run (~35 s each, so ~25 min holding the lock at the cap). |
| `MX5_MAX_PHOTOS` | 10 | Photos per call (also used for R33 ratings). |
| `R33_SCREEN_MODEL` / `R33_MODEL` | claude-haiku-5-5 / claude-sonnet-5-5 | The R33 screen and the R33 rating. |
| `R33_MAX_PER_RUN` | 15 | R33 Skylines rated per MX-5 run (`analysis/skyline_r33.py`): the CLI describes the car (R33?, gearbox, turbo, sunroof, mods, engine, rust) and code scores it out of 100. |
| `R33_BUDGET` / `R33_STRETCH_MAX` / `R33_STRETCH_MIN_SCORE` | 35000 / 40000 / 90 | Price rules of the R33 rating: free up to the budget, up to the stretch only for a car scoring 90+ before price, -20 otherwise, -40 above the stretch. |
| `R33_FAR_OK_SCORE` | 95 | An R33 found in WA, SA, NT, Tasmania or QLD north of Gladstone loses 8-15 points unless it scores this much before price (sunroof and next to nothing wrong). |
| `FIXER_MAX_PER_RUN` | 30 (unit pins 30) | CLI calls per fixer run (~20 min at the cap). Only the first runs hit it — the backlog. |
| `FIXER_MAX_PHOTOS` | 10 | Photos per call. |
| `FIXER_MAX_PRICE` | 6000 | Asking-price ceiling for fixer prospects. |
| `FIXER_MIN_SCORE` | 55 | Marketplace cars and auction lots scoring below this are never emailed (the Skyline/MX-5 watch list is not scored). |
| `FIXER_RUN_MINUTES` | 75 | After this many minutes the fixer report starts no new analysis and emails what it has; the rest wait for the next run. systemd kills the report at 2 hours (a killed run emails nothing), and the 07:00 MX-5 report gives up after waiting an hour for the lock. |
| `FIXER_HALF_RATE` | 200 | The score (`analysis/fixer_rules.py`) is mostly cautious profit per hour of work, selling included: 75 × rate ÷ (rate + this), so this $/hour earns half the 75 points and a better rate always ranks higher. |
| `FIXER_REGO_COST_LOW` / `FIXER_REGO_COST_HIGH` | 450 / 550 | 6 months' QLD registration with CTP (what a car is usually sold with), added to the repair costs of an unregistered car (the ad or the analysis says so; an auction lot unless it says it has rego), because the resale comparables are registered cars. |
| `FIXER_OTHER_BRAND_PENALTY` | 20 | Points off a car that isn't Japanese or a BMW from 2009 on. A penalty, not a filter: a big enough deal still gets through. |
| `FIXER_BACKFILL_MODEL` | claude-haiku-5-5 | Model for `tasks.py fixer-rescore`, which fills in the job type of analyses stored before it was asked (text only), then re-scores every stored analysis. `tasks.py fixer-preview [N]` writes what the report would send to the outbox without sending. |
| `FIXER_RECHECK_MAX` | 20 | Shortlisted cars re-fetched per run to confirm they are still for sale. |
| `CLAUDE_ANALYSIS_MODEL` | `claude-opus-5-5` | Model for both reports. A smaller model uses less of the allowance. |

A listing is analysed once per report and never again, so the real usage is set
by how many NEW candidates appear, not by the schedule. If the weekly limit gets
tight, lower `FIXER_MAX_PER_RUN` first.

Both reports take the scrape lock for their whole run, because they write the
database and the fixer report makes Facebook requests (page fetches, photo
downloads, comparable searches). A report that starts during a scrape waits for
it, and a scrape that starts during a report waits up to an hour.

```bash
systemctl list-timers 'fb-report-*' --all
sudo systemctl start fb-report-fixers.service        # fire one now
journalctl -u fb-report-fixers.service -n 50 --no-pager
```
