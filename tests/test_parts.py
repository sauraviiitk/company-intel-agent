"""Input handling, parsers, the LLM fallback chain and the HTTP API."""

import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import llm, main, net
from app.config import get_settings
from app.sheets import company_key, parse_rows
from app.sources import Target, github, hiring, news, website, wikidata


@pytest.mark.parametrize(
    "raw", ["acme.com", "https://www.ACME.com/about?x=1", " http://acme.com. "]
)
def test_domains_normalise_to_one_key(raw):
    assert company_key("Whatever", raw) == "acme.com"


@pytest.mark.parametrize(
    "raw",
    ["localhost", "http://127.0.0.1", "http://169.254.169.254/x", "file:///etc/passwd", "a b"],
)
def test_bad_websites_are_rejected(raw):
    with pytest.raises(ValueError):
        net.normalize_domain(raw)


def test_private_addresses_are_refused(monkeypatch):
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *a: [(0, 0, 0, "", ("10.0.0.5", 0))])
    net._is_public.cache_clear()
    with pytest.raises(net.UnsafeURL):
        net.check_url("https://looks-public.example.com")
    net._is_public.cache_clear()


def test_sheet_columns_can_be_reordered():
    rows = parse_rows([["Notes", "Website", "Company"], ["x", "acme.com", "Acme"], ["", "", ""]])
    assert [(r.number, r.name, r.key) for r in rows] == [(2, "Acme", "acme.com")]


@pytest.mark.parametrize(
    ("link", "expected"),
    [
        ("https://boards.greenhouse.io/acme/jobs/1", ("greenhouse", "acme")),
        ("https://boards.greenhouse.io/embed/job_board/js?for=acme", ("greenhouse", "acme")),
        ("https://jobs.lever.co/acme", ("lever", "acme")),
        ("https://jobs.ashbyhq.com/acme/123", ("ashby", "acme")),
        ("https://acme.com/careers", None),
    ],
)
def test_job_board_detection(link, expected):
    assert hiring.find_board([link]) == expected


def test_github_org_detection_ignores_repos_and_site_pages():
    links = [
        "https://github.com/features",
        "https://github.com/acme/repo",
        "https://github.com/acme",
    ]
    assert github.find_org(links) == "acme"


def test_news_keeps_only_headlines_naming_the_company():
    item = "<item><title>{}</title><link>https://n/1</link>"
    item += "<pubDate>Tue, 01 Dec 2026 10:00:00 GMT</pubDate></item>"
    xml = (
        "<rss><channel>"
        + item.format("Acme raises $4M - Wire")
        + item.format("Acmeology is fun - Acme Times")
    )
    assert news.parse(xml + "</channel></rss>", "Acme") == [
        ("2026-12-01", "Acme raises $4M - Wire", "https://n/1")
    ]


def _reply(status, content=None, **headers):
    body = {"choices": [{"message": {"content": content}}]}
    return httpx.Response(
        status, json=body, headers=headers, request=httpx.Request("POST", "http://x")
    )


def _chain(monkeypatch, replies):
    seen, slept = [], []

    def post(url, json, **_):
        seen.append(json["model"])
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(llm.httpx, "post", post)
    monkeypatch.setattr(llm.time, "sleep", slept.append)
    return seen, slept


def test_llm_falls_through_limits_errors_and_bad_json(monkeypatch):
    seen, slept = _chain(
        monkeypatch,
        [_reply(429, **{"retry-after": "9"}), _reply(200, "not json"), _reply(200, '{"a": 1}')],
    )
    answer, model = llm.complete("s", "u", {}, dict)
    assert answer == {"a": 1} and model == seen[2] and len(set(seen)) == 3 and not slept


def test_llm_waits_out_a_short_limit_once(monkeypatch):
    limited = [_reply(429, **{"retry-after": "9"}) for _ in range(3)]
    _, slept = _chain(monkeypatch, [*limited, _reply(200, json.dumps({"a": 1}))])
    assert llm.complete("s", "u", {}, dict)[0] == {"a": 1}
    assert slept == [9.5]


def test_llm_does_not_wait_for_a_daily_limit(monkeypatch):
    _, slept = _chain(monkeypatch, [_reply(429, **{"retry-after": "4000"}) for _ in range(3)])
    with pytest.raises(llm.LLMUnavailable):
        llm.complete("s", "u", {}, dict)
    assert not slept


def test_api_end_to_end(world):
    with TestClient(main.app) as client:
        added = client.post("/api/companies", json={"name": "Acme", "website": "acme.com"})
        assert added.status_code == 202 and added.json()["added"]
        for _ in range(100):
            run = client.get(f"/api/runs/{added.json()['run_id']}").json()
            if run["status"] != "running":
                break
            time.sleep(0.05)
        assert run["status"] == "succeeded"

        company = client.get("/api/companies", params={"fit": "strong_fit"}).json()[0]
        detail = client.get(f"/api/companies/{company['id']}").json()
        assert detail["verdict"]["criteria"] and len(detail["signals"]) == 5
        assert "Strong fit" in client.get("/").text
        assert "14 open support roles" in client.get(f"/companies/{company['id']}").text

        again = client.post("/api/companies", json={"name": "ACME", "website": "www.acme.com"})
        assert again.json()["added"] is False
        assert (
            client.post("/api/companies", json={"name": "x", "website": "localhost"}).status_code
            == 422
        )
        refresh = f"/api/companies/{company['id']}/refresh"
        assert client.post(refresh).status_code == 401
        assert client.get("/api/companies/999999").status_code == 404
        assert client.get("/healthz").json() == {"ok": True}


def _claim(value, **qualifiers):
    claim = {"rank": "normal", "mainsnak": {"datavalue": {"value": value}}}
    if qualifiers:
        claim["qualifiers"] = {
            k: [{"datavalue": {"value": {"time": v}}}] for k, v in qualifiers.items()
        }
    return claim


def test_wikidata_uses_only_the_entry_with_our_website(monkeypatch):
    def entity(id, site, staff):
        return {
            "id": id,
            "descriptions": {"en": {"value": f"company {id}"}},
            "claims": {
                "P856": [_claim(site)],
                "P1128": [
                    _claim({"amount": "+90"}, P585="+2019-01-01T00:00:00Z"),
                    _claim({"amount": staff}, P585="+2025-01-01T00:00:00Z"),
                ],
            },
        }

    both = [entity("Q1", "https://acme.org", "+5"), entity("Q2", "https://www.acme.com/", "+300")]
    monkeypatch.setattr(wikidata, "_candidates", lambda name: both)
    texts = [f["text"] for f in wikidata.fetch(Target("Acme", "acme.com")).facts]
    assert texts == ["Described as: company Q2", "Reported headcount: 300 employees (as of 2025)"]


def test_wikidata_is_not_called_without_a_contact(monkeypatch):
    monkeypatch.setattr(wikidata.net, "get", lambda *a, **k: 1 / 0)
    monkeypatch.setattr(get_settings(), "bot_contact", "")
    assert "BOT_CONTACT" in wikidata.fetch(Target("Acme", "acme.com")).note


def test_a_tool_vendor_is_not_mistaken_for_its_own_customer():
    assert website._tools_on("static.zdassets.com", "acme.com") == ["Zendesk (customer support)"]
    assert website._tools_on("www.zendesk.com", "zendesk.com") == []
