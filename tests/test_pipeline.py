import threading
from datetime import timedelta

from sqlalchemy import update

from app import db, pipeline
from app.db import Company, Run, Signal, Verdict, now
from app.llm import LLMUnavailable
from app.sources import Result
from tests.conftest import facts, good_signals


def make_due():
    with db.session() as s:
        s.execute(update(Company).values(next_check_at=now() - timedelta(minutes=1)))


def test_new_row_becomes_a_verdict_in_the_sheet(world):
    world.write("Acme,acme.com")
    assert world.run().status == "succeeded"
    out = world.rows()["Acme"].outputs
    assert (out["Status"], out["Fit"], out["Confidence"]) == ("Done", "Strong fit", "75%")
    assert "14 open support roles" in out["Evidence"] and "[hiring.1]" in out["Evidence"]
    assert out["Follow-up question"]


def test_rerun_adds_no_rows_and_spends_no_llm_calls(world):
    world.write("Acme,acme.com")
    world.run()
    make_due()
    world.run()
    assert world.enriched == ["Acme", "Acme"]  # signals were refreshed
    assert world.llm_calls == 1  # same evidence, same verdict
    assert [world.count(m) for m in (Company, Signal, Verdict)] == [1, 5, 1]
    assert len(world.rows()) == 1


def test_changed_evidence_gets_a_new_verdict(world):
    world.write("Acme,acme.com")
    world.run()
    world.signals = lambda t: [*good_signals()[:4], facts("github", "9 public GitHub repositories")]
    make_due()
    world.run()
    assert (world.llm_calls, world.count(Verdict), world.count(Signal)) == (2, 2, 5)


def test_duplicate_rows_share_one_company(world):
    world.write("Acme,acme.com", "ACME Inc,https://www.acme.com/about")
    world.run()
    assert world.count(Company) == 1 and world.enriched == ["Acme"]
    assert all(r.outputs["Fit"] == "Strong fit" for r in world.rows().values())


def test_one_bad_company_does_not_stop_the_run(world):
    def signals(target):
        if target.name == "Bad":
            raise RuntimeError("boom")
        return good_signals()

    world.signals = signals
    world.write("Bad,bad.com", "Acme,acme.com")
    run = world.run()
    assert run.status == "partial" and run.counts == {"done": 1, "waiting_llm": 0, "failed": 1}
    rows = world.rows()
    assert rows["Acme"].outputs["Status"] == "Done"
    assert "boom" in rows["Bad"].outputs["Status"]


def test_one_bad_source_is_isolated():
    def explode(target):
        raise ValueError("bad payload")

    result = pipeline._safely("news", explode, pipeline.Target("Acme", "acme.com"))
    assert result.status == "failed" and "bad payload" in result.note


def test_llm_limit_keeps_signals_and_resumes_without_rescraping(world):
    world.write("Acme,acme.com")
    world.answer = lambda: LLMUnavailable("429")
    assert world.run().counts["waiting_llm"] == 1
    assert world.count(Signal) == 5
    assert "waiting for LLM" in world.rows()["Acme"].outputs["Status"]

    from tests.conftest import GOOD_ANSWER

    world.answer = lambda: GOOD_ANSWER
    make_due()
    world.run()
    assert world.enriched == ["Acme"]
    assert world.rows()["Acme"].outputs["Fit"] == "Strong fit"


def test_failed_refresh_keeps_old_facts_as_stale(world):
    world.write("Acme,acme.com")
    world.run()
    world.signals = lambda t: [Result("website", "failed", note="timeout"), *good_signals()[1:]]
    make_due()
    world.run()
    with db.session() as s:
        row = s.query(Signal).filter_by(source="website").one()
    assert row.status == "stale" and row.facts
    assert "unavailable: website" in world.rows()["Acme"].outputs["Status"]


def test_row_added_during_a_run_is_picked_up_by_it(world):
    world.write("Acme,acme.com")

    def signals(target):
        if target.name == "Acme":
            world.sheet.add("Late", "late.com")
        return good_signals()

    world.signals = signals
    world.run()
    assert world.enriched == ["Acme", "Late"]


def test_row_moved_during_a_run_still_gets_its_own_verdict(world):
    world.write("Acme,acme.com")

    def signals(target):
        world.write("Other,http://localhost", "Acme,acme.com")
        return good_signals()

    world.signals = signals
    world.run()
    rows = world.rows()
    assert rows["Acme"].outputs["Fit"] == "Strong fit"
    assert "not a valid website" in rows["Other"].outputs["Status"]


def test_failed_sheet_write_is_repaired(world, monkeypatch):
    world.write("Acme,acme.com")
    real = world.sheet.reconcile
    calls = []

    def flaky(wanted):
        calls.append(1)
        if len(calls) <= 2:
            raise ConnectionError("sheets down")
        return real(wanted)

    monkeypatch.setattr(world.sheet, "reconcile", flaky)
    assert world.run().status == "succeeded"
    assert world.rows()["Acme"].outputs["Fit"] == "Strong fit"


def test_runs_do_not_overlap(world):
    world.write("Acme,acme.com")
    inside, go = threading.Event(), threading.Event()

    def signals(target):
        inside.set()
        go.wait(10)
        return good_signals()

    world.signals = signals
    first, started = pipeline.start_run("test")
    assert started and inside.wait(10)
    assert pipeline.start_run("test") == (first, False)
    go.set()
    for _ in range(100):
        if db.acquire_lock(pipeline.LOCK, "x"):
            break
        threading.Event().wait(0.05)
    else:
        raise AssertionError("lock was not released")


def test_crashed_run_is_recovered(world):
    world.write("Acme,acme.com")
    with db.session() as s:
        s.add(Run(trigger="test"))
        s.add(
            Company(key="acme.com", name="Acme", domain="acme.com", status="processing", attempts=1)
        )
        s.add(db.Lock(name=pipeline.LOCK, owner="dead", expires_at=now() - timedelta(seconds=1)))
    world.run()
    with db.session() as s:
        assert s.query(Run).order_by(Run.id).first().status == "interrupted"
    assert world.rows()["Acme"].outputs["Status"] == "Done"


def test_company_that_keeps_crashing_the_process_is_parked(world):
    world.write("Killer,killer.com")
    with db.session() as s:
        s.add(
            Company(
                key="killer.com",
                name="Killer",
                domain="killer.com",
                status="processing",
                attempts=3,
            )
        )
    world.run()
    assert world.enriched == []
    assert "interrupted repeatedly" in world.rows()["Killer"].outputs["Status"]


def test_quiet_poll_does_not_start_a_run(world):
    world.write("Acme,acme.com")
    poller = pipeline.Poller()
    poller.tick()
    poller.tick()
    assert world.count(Run) == 1
    world.sheet.add("Beta", "beta.com")
    poller.tick()
    assert world.count(Run) == 2 and world.rows()["Beta"].outputs["Status"] == "Done"


def test_row_added_as_a_scheduled_run_ends_is_not_missed(world, monkeypatch):
    world.write("Acme,acme.com")
    real = pipeline.start_run

    def then_add(*args, **kwargs):
        result = real(*args, **kwargs)
        world.sheet.add("Late", "late.com")
        return result

    poller = pipeline.Poller()
    monkeypatch.setattr(pipeline, "start_run", then_add)
    poller.tick()
    monkeypatch.setattr(pipeline, "start_run", real)
    poller.tick()
    assert world.rows()["Late"].outputs["Status"] == "Done"
