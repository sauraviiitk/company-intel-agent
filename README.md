# Company intelligence agent

Add a company to a Google Sheet. A few minutes later the same row shows whether it is a good fit, how confident that call is, the quotes behind it, and the one question worth asking next.

- **Live app:** https://company-intel-juho.onrender.com
- **Google Sheet:** https://docs.google.com/spreadsheets/d/1u1abpOaUa3nBHTAb3pEpsSoUGbIEyR9fiWSTJnBnmAo/edit
- **Demo video:** https://drive.google.com/file/d/1P4-xrqSmIAc97WGpZEAJVjcNv_urRfZt/view?usp=sharing

## What "fit" means

**Fit = a good prospective client for a small team that builds custom AI agents and workflow automation.** The brief leaves the definition open, so this is an assumption. It lives in one place, `CRITERIA` in [app/judge.py](app/judge.py).

| Criterion | Question | Typical evidence |
| --- | --- | --- |
| Need | Is there repetitive, high-volume work to automate? | Hiring for support or operations |
| Capacity | Can they pay for and adopt a project? | Headcount, funding, steady hiring |
| Timing | Is there a reason to act in the next six months? | Funding, launches, expansion in the news |
| Openness | Would they use an outside partner? | Counts against: they sell AI automation, or have a large in-house AI team |

The call is one of:

- **Strong fit:** need is met, capacity is at least partial, and nothing counts against them.
- **Possible fit:** there is a real case, but an important criterion is weak or unknown.
- **Not a fit:** evidence points against them. Missing information alone never leads here.
- **Insufficient evidence:** too little to decide. The agent is told to prefer this to guessing.

## Architecture

```mermaid
flowchart LR
  Sheet[(Google Sheet)] -->|new rows| Run[Pipeline run]
  Triggers["In-app schedule<br>GitHub Actions<br>API or button"] --> Run
  Run --> Browser["Website<br>(Chromium)"]
  Browser -->|job board and GitHub links| Others["Hiring, news,<br>Wikidata, GitHub"]
  Browser --> DB[(Postgres)]
  Others --> DB
  DB --> LLM[LLM verdict] --> Check[Evidence check in code] --> DB
  DB -->|write back| Sheet
  DB --> App[Dashboard and API]
```

### Signals

| Source | How | What it adds |
| --- | --- | --- |
| Website | Real Chromium through Playwright | Home, careers and about pages after JavaScript runs, plus the support and CRM tools the site loads |
| Hiring | Greenhouse, Lever and Ashby public APIs | Open roles by function |
| News | Google News RSS, last 180 days | Dated events |
| Wikidata | Public API | Headcount, founding year, industry |
| GitHub | Public API | Engineering activity |

Identity matters more than volume. The job board and GitHub organisation are followed from links on the company's own site, never guessed from its name, and a Wikidata entry counts only if its official website matches. News can only be matched by name, so the model is warned about that.

The browser follows `robots.txt`. If a site shows a CAPTCHA or bot check, the source is marked `blocked` and left alone.

### How verdicts stay grounded

The LLM argues and code checks ([app/judge.py](app/judge.py)):

1. Every signal is stored as numbered facts with a source URL. The model may use only those facts.
2. Each rating needs a fact id and an exact quote. Code looks the quote up in that fact and removes it if it isn't there.
3. A criterion with no surviving evidence becomes `unknown`, and the fit call is lowered if it no longer follows.
4. Confidence is capped by how many independent sources are cited: 40% for one, 65% for two, 80% for three, 90% for four or more. It drops further if the website couldn't be read or was guessed.
5. If a quote is wrong or the reasoning cites nothing, the model gets one chance to correct itself. Reasoning that still cites nothing limits confidence to 40%.
6. Every correction is shown on the company's page.

This proves that quotes are real, not that the model drew the right conclusion from them.

### What happens when things fail

| Problem | Result |
| --- | --- |
| A site is down, blocks bots or never finishes loading | That source is marked failed; the other sources still produce a verdict, with lower confidence |
| An LLM is rate limited | The next model is tried. If all are exhausted, signals are kept and only the verdict is retried 20 minutes later |
| Google Sheets is unavailable | Results are safe in Postgres and the next run repairs the Sheet |
| The app crashes mid-run | Its lock expires after two minutes and the company is requeued. After three crashes it is parked for a day |
| Two triggers fire together | A database lock allows one run; the second caller gets the id of the active run |
| The pipeline is rerun | Unique constraints prevent duplicates. Unchanged evidence reuses the old verdict and costs no LLM call |
| Rows are sorted or inserted mid-run | Rows are matched by company, not row number |

The Sheet is publicly editable, so its content is untrusted: addresses on private networks are refused, scraped text is written as plain text and never as a formula, and the prompt tells the model to ignore instructions found in web pages.

## Why these tools

| Choice | Reason | Trade-off |
| --- | --- | --- |
| Python and FastAPI | Good Playwright, Sheets and Postgres libraries; API docs for free | |
| Playwright | Sees JavaScript content and network traffic | Heavy, so images, fonts and video are blocked |
| Neon Postgres | Free, doesn't expire, sleeps when idle | First query after a sleep is slower |
| Groq `gpt-oss-120b` | Free, and guarantees output that matches a schema | 100 requests a day per model, hence the fallbacks and verdict reuse |
| Gemini Flash-Lite as fallback | A separate free quota from another provider | Google may use free-tier data to improve its products; only public data is sent |
| Render | Free Docker hosting with a public URL | 0.1 CPU, 512 MB, sleeps after 15 idle minutes |
| GitHub Actions schedule | Wakes the sleeping host | Scheduled jobs can start late |

There is no agent framework or task queue. The flow is a fixed sequence, and Postgres already provides the state and the lock.

## Setup

### Run locally without a Google account

```bash
cp .env.example .env            # set SHEET_BACKEND=csv and GROQ_API_KEY
cp companies.example.csv companies.csv
pip install -r requirements-dev.txt
playwright install --only-shell chromium
uvicorn app.main:app            # http://localhost:8000
```

Or use `docker compose up --build` to run with Postgres and the real Sheet.

### Deploy

1. **Google Sheet.** Create a Sheet with `Company` and `Website` in row 1. Output columns are added automatically.
2. **Service account.** In Google Cloud, create a project, enable the **Google Sheets API**, create a service account and download a JSON key. Share the Sheet with the service account's email as **Editor**.
3. **Database.** Create a free project at [neon.com](https://neon.com) and copy the connection string.
4. **LLM keys.** Create one at [console.groq.com](https://console.groq.com) and, for the fallback, one at [aistudio.google.com](https://aistudio.google.com).
5. **Host.** Push this repo to GitHub. In Render choose **New > Blueprint**, pick the repo and fill in the values it asks for. [.env.example](.env.example) explains each one.
6. **Schedule.** In the GitHub repo, open **Settings > Secrets and variables > Actions > Variables** and add `APP_URL` with your Render URL.
7. **Optional.** Install [scripts/sheet_trigger.gs](scripts/sheet_trigger.gs) in the Sheet to start a run seconds after an edit.

### When a new row is picked up

- App awake: within 5 minutes, or at once with the **Check for new rows** button.
- App asleep: at the next GitHub Actions run, scheduled every 30 minutes, or as soon as someone opens the app.
- With the optional Sheet script: within about a minute.

## API

Interactive docs are at `/docs`.

| Request | Purpose |
| --- | --- |
| `POST /api/run` | Start a run; returns its id |
| `GET /api/runs/{id}` | Progress and result of a run |
| `POST /api/companies` | Add a company to the Sheet and start a run |
| `GET /api/companies?fit=strong_fit` | List verdicts |
| `GET /api/companies/{id}` | Verdict, signals and history |
| `POST /api/companies/{id}/refresh` | Force a re-check; needs `Authorization: Bearer $ADMIN_TOKEN` |

`POST /api/run` is open so reviewers can try it. It is rate limited, runs never overlap, and it only does outstanding work.

## Tests

```bash
ruff check . && pytest
```

The tests cover the evidence check, reruns, crash recovery, rate limits and the API. The browser tests drive a real Chromium against a local site. On every push, [ci.yml](.github/workflows/ci.yml) runs them on Postgres and checks that the container starts. [pipeline.yml](.github/workflows/pipeline.yml) starts the pipeline on a schedule.

## Known limits and what I'd change next

- **Judgment quality isn't measured yet.** First I'd label about 30 companies by hand and score every prompt change against them.
- **News is matched by name,** so companies with common names pick up unrelated headlines.
- **Some job boards aren't covered,** such as Workday. Those companies show no hiring signal.
- **Memory is tight.** Companies are processed one at a time, and a six-company test peaked at 468 MB of the 512 MB limit. With a paid host I'd move the browser to its own worker.
- **Tables are created at start-up.** I'd add Alembic migrations before the first schema change.
- **Website lookup for name-only rows is a guess.** It is labelled as one and lowers confidence.
- **Google News RSS is offered for personal, non-commercial use.** A commercial version needs a licensed news API.
