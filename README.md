# Kestrel Supply Chain Control Tower

One screen that shows where Kestrel is losing service and money, plus a box where you can ask
questions in plain English and get an answer with the numbers and the SQL behind it.

Read [`DECISIONS.md`](DECISIONS.md) for what was built, what was not, and why.

## Run it (cold start, one machine)

You need **Python 3.10 to 3.14**, `curl`, and Kestrel's database file (not in this repo).

```bash
git clone <this repo> && cd <repo>
mkdir -p data && cp /path/to/kestrel_ops.db data/      # or: export KESTREL_DB=/path/to/kestrel_ops.db
./run.sh
```

Open **http://localhost:8000**.

`run.sh` does everything:

1. creates `.venv` and installs `requirements.txt` (FastAPI, Uvicorn, Anthropic SDK);
2. starts the BazaarPulse site on :8080 and the partner API on :8088 (unless they are already running);
3. runs the pipeline: builds the curated tables (~5 s), scrapes BazaarPulse (~100 s, it obeys the
   site's 1-second crawl delay), and pulls all carrier invoices (~2 min, the API throws 429s and 503s on purpose);
4. serves the dashboard. Ctrl-C stops everything.

The first run takes about 4 minutes. Later runs reuse the finished invoice download and take
about 2 minutes (`./run.sh --refresh-freight` downloads the invoices again, `--skip-scrape` skips the scrape).

### Ask-anything

Free-form questions need an Anthropic API key:

```bash
export ANTHROPIC_API_KEY=sk-ant-...
./run.sh
```

Without a key the box still works in **offline mode**: it maps the question to the closest of
nine vetted queries (the sample questions from the brief) and shows the result. The header shows
which mode is running. The model is `claude-opus-5-5` by default (`CT_LLM_MODEL` to change it).

### Signing in and regional views

The page opens on a sign-in screen. Pick your name:

| Who | Sees | Password |
|---|---|---|
| Regional managers (West, South, North, East, Central) | their own region only, with all-India figures beside the headline tiles | none |
| Divya Raghavan, Head of Supply Chain Operations | all India, any region | `raghavan` |
| Rakesh Menon, National Sales Manager | all India, any region | `menon` |

The server enforces the region, not just the page: a regional manager asking for another
region gets a 403. In the ask box, Claude's SQL runs against tables already filtered to the
manager's region, so it cannot read other regions even if asked to. National users can switch
regions in the header or share a link such as `http://localhost:8000/?region=WST`.

Two things in a region view are labelled as such:

- **Freight is allocated.** Invoices carry a warehouse, not a region, and every warehouse ships to
  every region. Each warehouse's quarterly bill is split by the cases it delivered to each region;
  the five regions add up to the all-India total.
- **East and Central have no BazaarPulse cities**, so their price panel shows all-India prices
  with a banner saying so.

## Running pieces individually

```bash
.venv/bin/python -m controltower.build       # curated tables + data-quality register only
.venv/bin/python -m controltower.scrape      # needs the site on :8080
.venv/bin/python -m controltower.freight     # needs the API on :8088; resumes if interrupted
.venv/bin/python -m controltower.pipeline    # all three; a source that is down is skipped, not fatal
.venv/bin/python -m controltower.app         # serve on :8000 (CT_PORT to change)
.venv/bin/python -m unittest discover -s tests -v
```

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `KESTREL_DB` | `data/kestrel_ops.db` | Source database (opened read-only) |
| `CT_BUILD_DIR` | `build/` | Where the derived `control_tower.db` goes |
| `CT_AS_OF` | `2026-06-30` | "Today" for last week / last month / this quarter |
| `BAZAARPULSE_URL` | `http://localhost:8080` | Scrape target |
| `PARTNER_API_URL`, `PARTNER_API_KEY` | `http://localhost:8088`, pack key | Carrier billing API |
| `ANTHROPIC_API_KEY` | unset | Turns on free-form ask-anything |
| `CT_LLM_MODEL` | `claude-opus-5-5` | Model for ask-anything |
| `CT_PASSWORDS` | surnames | Override national users' passwords, e.g. `divya:...,rakesh:...` |
| `CT_SECRET` | random per start | Session signing key; set it to keep people signed in across restarts |

Business thresholds (on-time grace, in-full tolerance, near-expiry window) are in
`controltower/config.py`.

## Layout

```
controltower/
  config.py     thresholds and paths, in one place
  build.py      kestrel_ops.db (read-only) -> curated fact_/dim_ tables in build/control_tower.db
  dq.py         24 data-quality checks, recounted on every build, shown on the dashboard
  scrape.py     BazaarPulse crawler (robots.txt, crawl delay, 4 price markups, broken pagination)
  match.py      listing title -> Kestrel SKU
  freight.py    partner API client (retry, backoff, resumable cursor walk) + leakage flags
  metrics.py    every number on the dashboard
  ask.py        Claude with a read-only run_sql tool (region-locked for managers); offline vetted queries
  auth.py       sign-in: who sees which region, signed session cookie
  app.py        FastAPI: dashboard + JSON API
  static/       the dashboard (plain HTML/JS/CSS, no build step)
tests/          unit tests + checks against the built database
```

## Troubleshooting

- **"kestrel_ops.db not found"**: copy it to `data/` or set `KESTREL_DB`.
- **Port in use**: `run.sh` reuses a site or API that is already running on 8080/8088. Use `CT_PORT` for the dashboard port.
- **A source panel says "not loaded"**: the pipeline could not reach that source. Its log is in `build/`. Rerun `./run.sh`; the freight download resumes where it stopped.
- **Python 3.15**: some dependencies do not ship wheels for it yet; `run.sh` picks an older Python if you have one, or set `PYTHON=python3.12`.
