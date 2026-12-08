# UKI Gaming Search Demand

> **Where this runs:** this public repo holds the code, the data and the daily refresh. GitHub Actions minutes are free on public repos. The daily workflow writes `latest.json` / `latest.js` at the top level and in `docs/` (served by GitHub Pages) for the dashboard's **Get latest data** button. The old private repo is no longer used.

UK Google Trends demand for gaming: Casino, Slots, Jackpots, Bingo, Poker, Promotions and General, with Providers, Game titles and Lottery (as a context signal) alongside, plus a Brand tab for gaming operators and prize-competition brands. It refreshes itself every day on GitHub Actions and builds one self-contained file, **`dashboard.html`**, that you can open, keep or email.

## Getting the dashboard
Open `dashboard.html` in this repo and click **Download raw file**. A saved copy can pull newer data with its **Get latest data** button. That button reads `latest.js` / `latest.json` from this repo.

## What's tracked
- **Topics in 10 categories** are all set in `config.json`. Each topic is indexed to its own last-year average, so the 0–100 scales of different Google requests never mix.
  - Headline categories: Casino, Slots, Jackpots, Bingo, Poker, Promotions and General.
  - Shown for context but kept out of the headline: Providers (Playtech, Blueprint Gaming, Pragmatic Play, Evolution, NetEnt, Big Time Gaming, Megaways), Game titles (game details pages, including logged-out and compliance-restricted titles) and Lottery.
  - Lottery and EuroMillions are a demand-influence signal only, used to explain softness in casino and gaming. Lottery is a Sportsbook fixed-odds product, so it is not a gaming target (`context_categories` in config).
- **Topic IDs** are Google Trends topics (`/m/…`, `/g/…`). Bingo `/m/01dknw`, Online gambling `/m/06wfzt` and National Lottery (UK) `/m/02ztws` were set by hand, because autocomplete picks the wrong entity for them. Don't change them.
- **Search terms instead of topics** (`"kind": "query"`): anything Google has no topic for. This covers most of Promotions, Providers and Game titles.
- **Combined Demand - All Topics** is an equal-weight average of the topics without `"in_combined": false`. Every category also has its own combined row.
- **Brands** (`brands`, `brand_tab: true`): 11 gaming operators and 5 prize-competition brands (`"kind": "competition"`), all on one weekly scale, joined through PokerStars. `brand_intelligence` (brand rows on the Overview) stays off.
- **Labels:** WOW, MOM (same day numbers last month), YOY and 2YOY.
- **Sunday estimate:** on a Monday, when Google hasn't finished Sunday yet, the last week uses an estimated Sunday and is marked "Sun est.". The estimate is Saturday × the median Sunday/Saturday ratio of the last 4 weeks and the same weekend last year.

## Tabs
1. **Overview:** WOW headline with YOY and 2YOY, a calendar tile (weekends, month-end payday, holidays, jackpot, TV, Safer Gambling Week), "What drove it", lottery context, and the topic table.
2. **Weekly Analysis:** includes a Google Trends-style compare chart.
3. **Monthly Analysis.**
4. **Demand Drivers:**
   - weekends in the month (replaces the old payday count) and the month-end payday;
   - bank and school holidays, Christmas, and the lottery jackpots;
   - Safer Gambling Week, during and 1–3 weeks after;
   - one-off cultural flags;
   - **Rising games and topics** (weekly momentum, plus Google's rising related searches);
   - lift tables.
5. **TV & Events:** TV runs with sponsor, audience and search lift. Also an event back-test (boxing, football finals, racing, Christmas) against the headline, categories and brand groups, with audience vs lift R².
6. **Brand:** branded search on one scale, Above the Line sponsorships and campaigns with branded-search lift, R² of branded search against on-air weeks (plain and audience-weighted), and wallet share (competition brands vs gaming YOY).
7. **Outlook (26 weeks):** seasonal forecast with a 13-week view and back-test.
8. **Reporting & Exports:** weekly flash and CSVs (including brands, ATL and the event back-test).

Charts name each calendar driver where it happens, so there is no separate key:
- TV runs are bars along the top, with the sponsor.
- School holidays are a strip along the bottom.
- Bank holidays, Christmas and Safer Gambling Week are shaded columns.
- Jackpots are tagged with their size.

The dotted line is always the same weekdays last year, and it is labelled at its end.

## Calendar and sponsorship data (config.json)
- `drivers`: bank holidays (from GOV.UK), lottery (lottery.co.uk), `school_holidays`, `tv_moments`, `safer_gambling_week` and `flags` (one-off moments, shown as anecdotal).
  - The archive writes £ as `&pound;`, so the parser unescapes HTML entities first.
  - Lottery result codes: `R` rolled over, `D` roll down, `W` won. Amounts are rounded to the nearest £100k.
- `atl`: sponsorships and TV campaigns (brand, show, dates, source, confidence).
- `viewership`: audience figures (published or estimated, marked).
- `events`: sporting and seasonal events for the back-test.
- `rising`: seed terms for Google's rising related searches.

These rows were researched from public reports, and each has a source and a confidence level. Check rows marked `medium` or `low` before quoting them, and update TV dates marked `approx` as shows are confirmed.

## How the refresh works
`.github/workflows/daily.yml` runs `scripts/fetch_trends.py` at 05:37, 09:07 and 12:47 UTC, plus 02:17 UTC on Mondays. The repeat runs are there because GitHub often starts scheduled runs hours late. Every dataset has a time-to-live, so a back-up run only pulls what is out of date. You can also start it by hand: Actions → **Daily Google Trends refresh** → **Run workflow**. Tick "force" only to re-pull everything (about 1.5–2 hours).

Each topic gets (Game titles and Providers skip the exact compares):
- a five-year weekly series;
- a 120-day daily series, with the same days one and two years earlier;
- exact last-week and month-to-date compares.

The example queries get the same weekly and daily series. Google is called with pauses, backoff and a circuit breaker, and a failed pull never overwrites good data.

Editing `index.html` or `config.json` on `main` triggers a rebuild of `dashboard.html` without fetching.

### Files
| File | What it is |
|---|---|
| `index.html` | the dashboard page (loads `data/trends.js` and `data/drivers.js`) |
| `config.json` | topics, categories, drivers and settings |
| `scripts/fetch_trends.py` | Google Trends and calendar-drivers fetcher, and page builder (standard-library Python) |
| `data/trends.json` | all Google Trends data |
| `data/drivers.json` | bank holidays, lottery draws, school holidays, TV moments |
| `data/status.json` | last success / error per dataset (`drivers:calendar` for the drivers) |
| `data/latest.json`, `data/latest.js` | copied to the data repo for **Get latest data** |
| `dashboard.html` | the single self-contained file (Chart.js and data built in) |

### Secrets (Settings → Secrets and variables → Actions)
- None needed for publishing: the workflow commits to this repo with its built-in token. **Settings → Pages** serves `main` / `docs`.
- `SERPAPI_KEY`, `TRENDS_PROXY` (optional): a fallback provider and a proxy for when Google rate-limits the runner.

### Running locally
```
python3 scripts/fetch_trends.py --build-only   # rebuild page files from data/, no network
python3 scripts/fetch_trends.py                # refresh what is stale
```
On a company network with TLS inspection, set `TRENDS_RELAX_X509_STRICT=1`. Otherwise, leave the fetching to GitHub Actions.

## Known points
- Most Top games are low volume as exact search terms, so they show "Too sparse". A possible next step is to switch them to Google Trends topics where they exist.
- TV show dates for 2025 onwards are mostly approximate.
