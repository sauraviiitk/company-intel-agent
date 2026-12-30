import copy

from app import judge
from tests.conftest import GOOD_ANSWER, good_signals


def signals(results=None):
    return [vars(r) for r in (results or good_signals())]


def ground(change=None, sigs=None, inferred=False):
    raw = copy.deepcopy(GOOD_ANSWER)
    if change:
        change(raw)
    return judge.ground(judge.Answer.model_validate(raw), sigs or signals(), inferred)


def test_supported_verdict_passes_untouched():
    v = ground()
    assert (v["fit"], v["confidence"], v["adjustments"]) == ("strong_fit", 75, [])
    assert v["criteria"][0]["evidence"][0]["url"] == "https://example.com/hiring"


def test_invented_quote_is_removed_and_verdict_downgraded():
    def invent(a):
        a["criteria"][0]["evidence"][0]["quote"] = "500 open support roles"

    v = ground(invent)
    assert v["criteria"][0]["rating"] == "unknown"
    assert v["criteria"][0]["evidence"] == []
    assert v["fit"] == "possible_fit"
    assert v["confidence"] < 65


def test_real_quote_on_wrong_or_missing_fact_is_removed():
    def wrong(a):
        a["criteria"][0]["evidence"][0]["fact_id"] = "news.1"
        a["criteria"][1]["evidence"][0]["fact_id"] = "crunchbase.1"

    v = ground(wrong)
    assert v["fit"] == "insufficient_evidence"  # three of four criteria are now unknown


def test_fewer_sources_lower_confidence():
    caps = [judge.confidence_cap(n, True, False) for n in range(5)]
    assert caps == sorted(caps) and caps[1] <= 40
    assert judge.confidence_cap(3, False, True) < judge.confidence_cap(3, True, False)


def test_single_source_caps_overconfident_model():
    def one_source(a):
        a["confidence"] = 98
        for c in a["criteria"][:3]:
            c["evidence"] = [{"fact_id": "hiring.1", "quote": "14 open support roles"}]

    assert ground(one_source)["confidence"] == 40


def test_stale_facts_do_not_raise_the_cap():
    sigs = signals()
    for s in sigs:
        if s["source"] != "hiring":
            s["status"] = "stale"
    assert ground(sigs=sigs)["confidence"] <= 40


def test_not_fit_needs_negative_evidence():
    v = ground(lambda a: a.update(fit="not_fit"))
    assert v["fit"] == "possible_fit"


def test_quote_matching_tolerates_typography_only():
    assert judge.quote_is_real("We’re  hiring – now", "Careers: we're hiring - now!")
    assert not judge.quote_is_real("we are hiring", "we're hiring")
    assert not judge.quote_is_real("a", "a long fact")


def test_dangling_prose_citations_are_removed():
    v = ground(lambda a: a.update(reasoning=a["reasoning"] + " [made.9]"))
    assert "[made.9]" not in v["reasoning"] and "[hiring.1]" in v["reasoning"]


def test_no_facts_means_no_llm_call(monkeypatch):
    monkeypatch.setattr(judge.llm, "complete", lambda *a: 1 / 0)
    verdict, _ = judge.judge("", [{"source": "news", "status": "failed", "facts": []}], False)
    assert (verdict["fit"], verdict["confidence"]) == ("insufficient_evidence", 0)


def _judge_with(monkeypatch, *answers):
    prompts, queue = [], list(answers)

    def complete(system, user, schema, parse):
        prompts.append(user)
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return parse(reply), "stub"

    monkeypatch.setattr(judge.llm, "complete", complete)
    return judge.judge("facts", signals(), False)[0], prompts


UNCITED = {**GOOD_ANSWER, "reasoning": "A well-known company that can certainly afford this."}


def test_good_answer_is_not_retried(monkeypatch):
    assert len(_judge_with(monkeypatch, GOOD_ANSWER)[1]) == 1


def test_uncited_reasoning_is_sent_back_and_corrected(monkeypatch):
    verdict, prompts = _judge_with(monkeypatch, UNCITED, GOOD_ANSWER)
    assert "cites no fact ids" in prompts[1]
    assert (verdict["confidence"], verdict["adjustments"]) == (75, [])


def test_reasoning_that_stays_uncited_limits_confidence(monkeypatch):
    assert _judge_with(monkeypatch, UNCITED, UNCITED)[0]["confidence"] == 40


def test_failed_retry_keeps_the_first_answer(monkeypatch):
    verdict, _ = _judge_with(monkeypatch, UNCITED, judge.llm.LLMUnavailable("429"))
    assert verdict["fit"] == "strong_fit" and verdict["confidence"] == 40


def test_grouped_citations_are_checked_one_by_one():
    facts = {"hiring.1": "", "news.1": ""}
    prose = "Hiring [hiring.1, made.9] and funding [news.1]; invented [made.1]."
    assert judge.clean_citations(prose, facts) == (
        "Hiring [hiring.1] and funding [news.1]; invented .",
        2,
    )
