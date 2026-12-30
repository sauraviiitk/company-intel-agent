import os

os.environ["SHEET_BACKEND"] = "csv"
os.environ["SCHEDULER_ENABLED"] = "false"
os.environ["GROQ_API_KEY"] = "test"
os.environ["GEMINI_API_KEY"] = "test"
os.environ["ADMIN_TOKEN"] = "admin"

import pytest  # noqa: E402

from app import db, llm, main, pipeline, sheets  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.sources import Result  # noqa: E402

TEST_DB = os.environ.get("TEST_DATABASE_URL", "")


def facts(source, *texts):
    r = Result(source, "ok")
    for t in texts:
        r.add(t, f"https://example.com/{source}")
    return r


GOOD_ANSWER = {
    "criteria": [
        {
            "name": "need",
            "rating": "met",
            "rationale": "Hiring support staff at volume.",
            "evidence": [{"fact_id": "hiring.1", "quote": "14 open support roles"}],
        },
        {
            "name": "capacity",
            "rating": "met",
            "rationale": "Has staff.",
            "evidence": [{"fact_id": "wikidata.1", "quote": "Reported headcount: 300"}],
        },
        {
            "name": "timing",
            "rating": "met",
            "rationale": "New funding.",
            "evidence": [{"fact_id": "news.1", "quote": "raises $40M"}],
        },
        {"name": "openness", "rating": "unknown", "rationale": "No facts.", "evidence": []},
    ],
    "reasoning": "Volume support hiring [hiring.1] plus fresh funding [news.1] outweigh unknowns.",
    "fit": "strong_fit",
    "confidence": 75,
    "follow_up_question": "Which support tickets take the most agent time today?",
}


def good_signals():
    return [
        facts("website", "Homepage title: Acme", "Homepage text: We ship freight"),
        facts("hiring", "14 open support roles on the board"),
        facts("news", "2026-12-01: Acme raises $40M - Newswire"),
        facts("wikidata", "Reported headcount: 300 employees"),
        Result("github", "empty"),
    ]


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A full pipeline with a CSV sheet, a real database, and stubbed web and LLM calls."""
    url = TEST_DB or f"sqlite:///{tmp_path / 'test.db'}"
    monkeypatch.setattr(get_settings(), "database_url", url)  # app start-up opens this too
    db.init_db(get_settings().sqlalchemy_url)
    if TEST_DB:
        with db.session() as s:
            for table in reversed(db.Base.metadata.sorted_tables):
                s.execute(table.delete())

    sheet = sheets.CsvSheet(str(tmp_path / "sheet.csv"))
    monkeypatch.setattr(sheets, "_sheet", sheet)
    monkeypatch.setattr(main, "run_limit", main.RateLimit(100, 60))
    monkeypatch.setattr(main, "add_limit", main.RateLimit(100, 60))

    class World:
        def __init__(self):
            self.sheet = sheet
            self.enriched, self.llm_calls = [], 0
            self.signals = lambda target: good_signals()
            self.answer = lambda: GOOD_ANSWER

        def write(self, *rows):
            with open(sheet.path, "w", encoding="utf-8") as f:
                f.write("\n".join(["Company,Website", *rows]) + "\n")

        def run(self):
            run_id, _ = pipeline.start_run("test", wait=True)
            with db.session() as s:
                return s.get(db.Run, run_id)

        def rows(self):
            return {r.name: r for r in sheet.read()}

        def count(self, model):
            with db.session() as s:
                return s.query(model).count()

    w = World()

    def enrich(target):
        w.enriched.append(target.name)
        return w.signals(target)

    def complete(system, user, schema, parse):
        w.llm_calls += 1
        answer = w.answer()
        if isinstance(answer, Exception):
            raise answer
        return parse(answer), "stub-model"

    monkeypatch.setattr(pipeline, "enrich", enrich)
    monkeypatch.setattr(pipeline.resolve, "find_domain", lambda name: "")
    monkeypatch.setattr(llm, "complete", complete)
    return w
