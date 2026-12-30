"""The pipeline: Sheet -> signals -> database -> verdict -> Sheet.

Every step commits before the next begins, so a crash at any point resumes instead of restarting.
"""

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from sqlalchemy import select, update

from app import db, judge
from app.config import get_settings
from app.db import Company, Run, Signal, Verdict, now
from app.llm import LLMUnavailable
from app.sheets import get_sheet
from app.sources import Result, Target, github, hiring, news, resolve, website, wikidata

log = logging.getLogger(__name__)

LOCK = "pipeline"
FIT_LABELS = {
    "strong_fit": "Strong fit",
    "possible_fit": "Possible fit",
    "not_fit": "Not a fit",
    "insufficient_evidence": "Insufficient evidence",
}


# --- 1. Source -------------------------------------------------------------------------------


def sync_companies(rows) -> None:
    """Mirror the Sheet into the companies table. Safe to repeat: keyed on company identity."""
    wanted = {}
    for row in rows:
        if not row.error:
            wanted.setdefault(row.key, row)
    with db.session() as s:
        known = {c.key: c for c in s.scalars(select(Company))}
        for key, row in wanted.items():
            company = known.get(key)
            if company is None:
                domain = "" if key.startswith("name:") else key
                s.add(Company(key=key, name=row.name, domain=domain))
            else:
                company.active = True
                company.name = row.name
        for key, company in known.items():
            if key not in wanted:
                company.active = False


# --- 2. Enrich and 3. Persist ----------------------------------------------------------------


def _safely(source: str, fetch, target: Target) -> Result:
    try:
        return fetch(target)
    except Exception as exc:  # noqa: BLE001 - one bad source must never stop the others
        log.warning("%s failed for %s: %s", source, target.name, exc)
        return Result(
            source,
            "failed",
            note=f"{type(exc).__name__}: {str(exc).splitlines()[0][:150] if str(exc) else ''}",
        )


def enrich(target: Target) -> list[Result]:
    # The browser goes first: it finds the job board and GitHub links the other sources need.
    results = [_safely("website", website.fetch, target)]
    rest = {
        "hiring": hiring.fetch,
        "news": news.fetch,
        "wikidata": wikidata.fetch,
        "github": github.fetch,
    }
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_safely, name, fetch, target) for name, fetch in rest.items()]
        results += [f.result() for f in futures]
    website_result = results[0]
    if website_result.status in ("failed", "blocked"):
        for r in results:
            # These depend on links from the site: "didn't look" is not "found nothing".
            if r.source in ("hiring", "github") and r.status == "empty":
                r.note = "not checked: the website could not be read"
    return results


def save_signals(company_id: int, results: list[Result]) -> None:
    with db.session() as s:
        existing = {
            x.source: x for x in s.scalars(select(Signal).where(Signal.company_id == company_id))
        }
        for r in results:
            row = existing.get(r.source)
            if row is None:
                row = Signal(company_id=company_id, source=r.source)
                s.add(row)
            elif r.status in ("failed", "blocked") and row.facts:
                # Keep what we knew, but mark it so it can't support high confidence.
                row.status = "stale"
                row.note = f"last refresh failed ({r.note}); facts from {row.fetched_at:%Y-%m-%d}"
                continue
            row.status, row.facts, row.note, row.fetched_at = r.status, r.facts, r.note, now()


def load_signals(company_id: int) -> list[dict]:
    with db.session() as s:
        rows = s.scalars(
            select(Signal).where(Signal.company_id == company_id).order_by(Signal.source)
        )
        return [
            {
                "source": r.source,
                "status": r.status,
                "facts": r.facts,
                "note": r.note,
                "fetched_at": r.fetched_at,
            }
            for r in rows
        ]


# --- 4. Judge --------------------------------------------------------------------------------


def judge_company(company: Company) -> int:
    """Return the id of the verdict for the current evidence, reusing it if nothing changed."""
    signals = load_signals(company.id)
    text = judge.build_input(company.name, company.domain, company.domain_inferred, signals)
    digest = judge.input_hash(text)
    same = select(Verdict.id).where(Verdict.company_id == company.id, Verdict.input_hash == digest)
    with db.session() as s:
        if found := s.scalar(same):
            return found
    verdict, model = judge.judge(text, signals, company.domain_inferred)
    with db.session() as s:
        row = Verdict(
            company_id=company.id,
            input_hash=digest,
            fit=verdict["fit"],
            confidence=verdict["confidence"],
            detail=verdict,
            model=model,
        )
        s.add(row)
        s.flush()
        return row.id


# --- 5. Sync back ----------------------------------------------------------------------------


def sheet_outputs(company: Company, verdict: Verdict | None, signals: list[Signal]) -> dict:
    """What the Sheet should show for this company, computed from the database alone."""
    status = {
        "queued": "Queued",
        "processing": "Processing…",
        "waiting_llm": "Signals saved; waiting for LLM quota",
        "failed": f"Failed, will retry: {company.error[:120]}",
        "done": "Done",
    }[company.status]
    problems = sorted(x.source for x in signals if x.status in ("failed", "blocked", "stale"))
    if company.status == "done" and problems:
        status = f"Done (unavailable: {', '.join(problems)})"
    if company.domain_inferred:
        status += f" (website guessed: {company.domain})"
    out = {"Status": status}
    if verdict:
        d = verdict.detail
        evidence = [
            f'{c["name"]} ({c["rating"].replace("_", " ")}): "{e["quote"]}" '
            f"[{e['fact_id']}] {e['url']}"
            for c in d["criteria"]
            if c["rating"] != "unknown"
            for e in c["evidence"][:2]
        ]
        out |= {
            "Fit": FIT_LABELS[verdict.fit],
            "Confidence": f"{verdict.confidence}%",
            "Reasoning": d["reasoning"],
            "Evidence": "\n".join(evidence) or "None that could be verified",
            "Follow-up question": d["follow_up_question"],
        }
    if company.last_checked_at:
        out["Last checked (UTC)"] = f"{company.last_checked_at:%Y-%m-%d %H:%M}"
    return out


def sync_sheet(company_ids: list[int] | None = None) -> None:
    with db.session() as s:
        query = select(Company).where(Company.active)
        if company_ids is not None:
            query = query.where(Company.id.in_(company_ids))
        companies = list(s.scalars(query))
        ids = [c.id for c in companies]
        verdicts = {
            v.id: v
            for v in s.scalars(
                select(Verdict).where(Verdict.id.in_([c.verdict_id for c in companies]))
            )
        }
        signals: dict[int, list[Signal]] = {}
        for x in s.scalars(select(Signal).where(Signal.company_id.in_(ids))):
            signals.setdefault(x.company_id, []).append(x)
        wanted = {
            c.key: sheet_outputs(c, verdicts.get(c.verdict_id), signals.get(c.id, []))
            for c in companies
        }
    get_sheet().reconcile(wanted)


def try_sync_sheet(company_ids: list[int]) -> None:
    try:
        sync_sheet(company_ids)
    except Exception as exc:  # noqa: BLE001 - results are in the database; a later sync repairs it
        log.warning("Sheet write failed, will be repaired by a later sync: %s", exc)


# --- One company -----------------------------------------------------------------------------


def _set(company_id: int, **values) -> Company:
    with db.session() as s:
        s.execute(update(Company).where(Company.id == company_id).values(**values))
        return s.get_one(Company, company_id, populate_existing=True)


def process(company_id: int) -> str:
    """Take one company from queued to a verdict. Returns its final status."""
    settings = get_settings()
    with db.session() as s:
        company = s.get_one(Company, company_id)
    reuse_signals = company.status == "waiting_llm"
    # Counted before the work starts, so a site that kills the process can't be retried forever.
    company = _set(company_id, status="processing", attempts=company.attempts + 1, error="")
    try_sync_sheet([company_id])
    try:
        if not reuse_signals:
            if not company.domain:
                if domain := resolve.find_domain(company.name):
                    company = _set(company_id, domain=domain, domain_inferred=True)
            save_signals(company_id, enrich(Target(company.name, company.domain)))
        verdict_id = judge_company(company)
        degraded = any(
            x["status"] in ("failed", "blocked", "stale") for x in load_signals(company_id)
        )
        wait = timedelta(days=1 if degraded else settings.refresh_days)
        _set(
            company_id,
            status="done",
            attempts=0,
            verdict_id=verdict_id,
            last_checked_at=now(),
            next_check_at=now() + wait,
        )
        outcome = "done"
    except LLMUnavailable as exc:
        # Not the company's fault: keep the signals, don't count the attempt, judge later.
        _set(
            company_id,
            status="waiting_llm",
            attempts=0,
            error=str(exc)[:500],
            next_check_at=now() + timedelta(minutes=20),
        )
        outcome = "waiting_llm"
    except Exception as exc:
        log.exception("Processing %s failed", company.name)
        exhausted = company.attempts >= settings.max_attempts
        _set(
            company_id,
            status="failed",
            attempts=0 if exhausted else company.attempts,
            error=f"{type(exc).__name__}: {str(exc)[:300]}",
            next_check_at=now() + (timedelta(days=1) if exhausted else timedelta(minutes=10)),
        )
        outcome = "failed"
    try_sync_sheet([company_id])
    return outcome


# --- 6. Runs ---------------------------------------------------------------------------------


def _recover() -> None:
    """Clean up after a process that died mid-run (we hold the lock, so nobody else is working)."""
    settings = get_settings()
    with db.session() as s:
        s.execute(
            update(Run)
            .where(Run.status == "running")
            .values(status="interrupted", finished_at=now(), error="process stopped mid-run")
        )
        for company in s.scalars(select(Company).where(Company.status == "processing")):
            if company.attempts >= settings.max_attempts:
                company.status, company.attempts = "failed", 0
                company.error = "processing was interrupted repeatedly"
                company.next_check_at = now() + timedelta(days=1)
            else:
                company.status, company.next_check_at = "queued", now()


def _next_due(done: set[int]) -> int | None:
    with db.session() as s:
        return s.scalar(
            select(Company.id)
            .where(Company.active, Company.next_check_at <= now(), Company.id.not_in(done))
            # New rows first, then the longest overdue.
            .order_by(Company.verdict_id.is_not(None), Company.next_check_at)
            .limit(1)
        )


def _finish(run_id: int, status: str, counts: dict, error: str = "") -> None:
    with db.session() as s:
        s.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(status=status, counts=counts, error=error[:1000], finished_at=now())
        )


def _execute(run_id: int, owner: str) -> None:
    stop = threading.Event()

    def heartbeat():
        while not stop.wait(30):
            try:
                db.renew_lock(LOCK, owner)
            except Exception as exc:  # noqa: BLE001
                log.warning("Lock renewal failed: %s", exc)

    threading.Thread(target=heartbeat, daemon=True).start()
    counts = {"done": 0, "waiting_llm": 0, "failed": 0}
    handled: set[int] = set()
    try:
        while True:
            # Re-read each time: a row added while we work is picked up in this same run.
            sync_companies(get_sheet().read())
            company_id = _next_due(handled)
            if company_id is None or len(handled) >= get_settings().max_companies_per_run:
                break
            handled.add(company_id)
            counts[process(company_id)] += 1
            _progress(run_id, counts)
        sync_sheet()  # repairs anything a failed write or a human edit left out of date
        _finish(run_id, "succeeded" if counts["done"] == len(handled) else "partial", counts)
    except Exception as exc:
        log.exception("Run %s failed", run_id)
        _finish(run_id, "failed", counts, f"{type(exc).__name__}: {exc}")
    finally:
        stop.set()
        db.release_lock(LOCK, owner)


def _progress(run_id: int, counts: dict) -> None:
    with db.session() as s:
        s.execute(update(Run).where(Run.id == run_id).values(counts=dict(counts)))


def start_run(trigger: str, wait: bool = False) -> tuple[int | None, bool]:
    """Start a run. Returns (run id, started). If one is active, returns that one instead."""
    owner = uuid.uuid4().hex
    if not db.acquire_lock(LOCK, owner):
        with db.session() as s:
            active = s.scalar(
                select(Run.id).where(Run.status == "running").order_by(Run.id.desc()).limit(1)
            )
        return active, False
    try:
        _recover()
        with db.session() as s:
            run = Run(trigger=trigger, counts={})
            s.add(run)
            s.flush()
            run_id = run.id
    except Exception:
        db.release_lock(LOCK, owner)
        raise
    if wait:
        _execute(run_id, owner)
    else:
        threading.Thread(target=_execute, args=(run_id, owner), daemon=True).start()
    return run_id, True


class Poller:
    """The in-app schedule. Quiet ticks read only the Sheet, so an idle database can sleep."""

    def __init__(self) -> None:
        self._rows = None
        self._due: datetime | None = None

    def tick(self) -> None:
        try:
            rows = self._snapshot()
            if rows == self._rows and self._due and now() < self._due:
                return
            self._rows = None
            _, started = start_run("schedule", wait=True)
            if not started:
                return  # someone else's run; look again next tick
            rows = self._snapshot()
            with db.session() as s:
                known = dict(
                    s.execute(
                        select(Company.key, Company.next_check_at).where(Company.active)
                    ).all()
                )
            # A row added in the last moments of the run isn't known yet, so don't go quiet.
            if all(key in known for key, *_ in rows if key):
                self._rows = rows
                self._due = min(known.values(), default=now() + timedelta(hours=6))
        except Exception as exc:  # noqa: BLE001 - the next tick tries again
            log.warning("Scheduled tick failed: %s", exc)
            self._rows = None

    @staticmethod
    def _snapshot() -> list[tuple]:
        return [(r.key, r.name, tuple(r.outputs.items())) for r in get_sheet().read()]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    started = time.time()
    db.init_db()
    print(start_run("cli", wait=True), f"{time.time() - started:.0f}s")
