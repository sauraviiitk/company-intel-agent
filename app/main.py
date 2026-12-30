"""HTTP API, dashboard and in-app scheduler."""

import logging
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text, update

from app import db, pipeline
from app.config import get_settings
from app.db import Company, Run, Verdict, now
from app.judge import CRITERIA
from app.sheets import company_key, get_sheet

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)
templates = Jinja2Templates(Path(__file__).parent / "templates")
templates.env.globals["fit_labels"] = pipeline.FIT_LABELS


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    settings = get_settings()
    scheduler = BackgroundScheduler(timezone="UTC")
    if settings.scheduler_enabled:
        poller = pipeline.Poller()
        scheduler.add_job(
            poller.tick,
            "interval",
            minutes=settings.poll_minutes,
            next_run_time=now(),  # also run at start-up: a free host may have been asleep
            max_instances=1,
            coalesce=True,
        )
        scheduler.start()
    yield
    if scheduler.running:
        scheduler.shutdown(wait=False)


app = FastAPI(title="Company intelligence agent", version="1.0", lifespan=lifespan)


class RateLimit:
    """Small global limiter for the public write endpoints."""

    def __init__(self, calls: int, seconds: int) -> None:
        self.calls, self.seconds, self.hits = calls, seconds, []
        self.mutex = threading.Lock()

    def check(self) -> None:
        with self.mutex:
            cutoff = time.monotonic() - self.seconds
            self.hits = [t for t in self.hits if t > cutoff]
            if len(self.hits) >= self.calls:
                raise HTTPException(429, "Too many requests, try again in a minute")
            self.hits.append(time.monotonic())


run_limit = RateLimit(20, 60)
add_limit = RateLimit(10, 60)


def _company(c: Company, v: Verdict | None) -> dict:
    return {
        "id": c.id,
        "name": c.name,
        "domain": c.domain,
        "domain_inferred": c.domain_inferred,
        "status": c.status,
        "error": c.error,
        "last_checked_at": c.last_checked_at,
        "next_check_at": c.next_check_at,
        "fit": v.fit if v else None,
        "confidence": v.confidence if v else None,
        "reasoning": v.detail["reasoning"] if v else None,
        "follow_up_question": v.detail["follow_up_question"] if v else None,
    }


def _run(r: Run) -> dict:
    fields = ("id", "trigger", "status", "counts", "error", "started_at", "finished_at")
    return {f: getattr(r, f) for f in fields}


def _list_companies() -> list[dict]:
    with db.session() as s:
        rows = s.execute(
            select(Company, Verdict)
            .outerjoin(Verdict, Verdict.id == Company.verdict_id)
            .where(Company.active)
            .order_by(Company.id.desc())
            .limit(500)
        )
        return [_company(c, v) for c, v in rows]


def _list_runs(limit: int) -> list[dict]:
    with db.session() as s:
        return [_run(r) for r in s.scalars(select(Run).order_by(Run.id.desc()).limit(limit))]


def _detail(company_id: int) -> dict:
    with db.session() as s:
        c = s.get(Company, company_id)
        if c is None:
            raise HTTPException(404, "No such company")
        v = s.get(Verdict, c.verdict_id) if c.verdict_id else None
        history = s.scalars(
            select(Verdict).where(Verdict.company_id == c.id).order_by(Verdict.id.desc()).limit(20)
        )
        past = [
            {"fit": x.fit, "confidence": x.confidence, "model": x.model, "created_at": x.created_at}
            for x in history
        ]
    return {
        **_company(c, v),
        "verdict": {**v.detail, "model": v.model, "created_at": v.created_at} if v else None,
        "signals": pipeline.load_signals(company_id),
        "verdict_history": past,
    }


@app.exception_handler(ValueError)
async def bad_value(_: Request, exc: ValueError):
    return JSONResponse({"detail": str(exc)}, status_code=422)


# --- Pages ---


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard(request: Request):
    context = {
        "companies": _list_companies(),
        "runs": _list_runs(8),
        "sheet_url": get_settings().sheet_url,
    }
    return templates.TemplateResponse(request, "index.html", context)


@app.get("/companies/{company_id}", response_class=HTMLResponse, include_in_schema=False)
def company_page(request: Request, company_id: int):
    context = {
        "c": _detail(company_id),
        "criteria": CRITERIA,
        "sheet_url": get_settings().sheet_url,
    }
    return templates.TemplateResponse(request, "company.html", context)


# --- API ---


@app.get("/healthz")
def healthz():
    """Liveness only: touching the database here would stop it from ever sleeping."""
    return {"ok": True}


@app.get("/readyz")
def readyz():
    with db.session() as s:
        s.execute(text("select 1"))
    return {"ok": True, "database": True}


@app.get("/api/status")
def status():
    """Cheap change marker the dashboard polls."""
    with db.session() as s:
        states = s.execute(
            select(Company.status, func.count()).where(Company.active).group_by(Company.status)
        ).all()
        run = s.scalar(select(Run).order_by(Run.id.desc()).limit(1))
        return {"companies": {k: n for k, n in states}, "latest_run": _run(run) if run else None}


@app.get("/api/companies")
def list_companies(fit: str | None = None, status: str | None = None):
    return [
        c
        for c in _list_companies()
        if (fit is None or c["fit"] == fit) and (status is None or c["status"] == status)
    ]


@app.get("/api/companies/{company_id}")
def get_company(company_id: int):
    return _detail(company_id)


class NewCompany(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    website: str = Field(default="", max_length=300)


@app.post("/api/companies", status_code=202)
def add_company(body: NewCompany):
    """Add a row to the Sheet (still the single source of truth) and start a run."""
    add_limit.check()
    if company_key(body.name, body.website) == "name:":
        raise ValueError("Enter a company name")
    added = get_sheet().add(body.name.strip(), body.website.strip())
    run_id, _ = pipeline.start_run("app")
    return {"added": added, "run_id": run_id}


@app.post("/api/run", status_code=202)
def trigger_run(trigger: str = "api"):
    """Start a run. Safe to call at any time: runs never overlap and only do outstanding work."""
    run_limit.check()
    allowed = {"api", "app", "github-actions", "sheet-edit"}
    run_id, started = pipeline.start_run(trigger if trigger in allowed else "api")
    return {"run_id": run_id, "started": started}


@app.post("/api/companies/{company_id}/refresh", status_code=202)
def refresh(company_id: int, authorization: str = Header(default="")):
    """Force a full re-check. Needs ADMIN_TOKEN because it spends LLM quota."""
    token = get_settings().admin_token
    if not token or not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "Admin token required")
    with db.session() as s:
        found = s.execute(
            update(Company)
            .where(Company.id == company_id, Company.status != "processing")
            .values(status="queued", next_check_at=now())
        )
        if not found.rowcount:
            raise HTTPException(409, "No such company, or it is being processed right now")
    run_id, _ = pipeline.start_run("api")
    return {"run_id": run_id}


@app.get("/api/runs")
def list_runs(limit: int = 20):
    return _list_runs(max(1, min(limit, 100)))


@app.get("/api/runs/{run_id}")
def get_run(run_id: int):
    with db.session() as s:
        run = s.get(Run, run_id)
        if run is None:
            raise HTTPException(404, "No such run")
        return _run(run)
