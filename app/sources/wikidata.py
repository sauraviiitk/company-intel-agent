"""Structured facts from Wikidata, used only when the entry's official website matches ours."""

from app import net
from app.config import get_settings
from app.sources import Result, Target

API = "https://www.wikidata.org/w/api.php"


class NotConfigured(Exception):
    pass


def _call(**params) -> dict:
    if not get_settings().bot_contact:
        # Wikimedia policy: bots must say how to reach their operator.
        raise NotConfigured
    response = net.get(API, params={"format": "json", **params})
    response.raise_for_status()
    return response.json()


def _values(entity: dict, prop: str) -> list:
    claims = [c for c in entity.get("claims", {}).get(prop, []) if c.get("rank") != "deprecated"]
    claims.sort(key=lambda c: c.get("rank") != "preferred")
    return [
        c["mainsnak"]["datavalue"]["value"] for c in claims if "datavalue" in c.get("mainsnak", {})
    ]


def _domains(entity: dict) -> list[str]:
    out = []
    for url in _values(entity, "P856"):
        try:
            out.append(net.normalize_domain(url))
        except ValueError:
            continue
    return out


def _candidates(name: str) -> list[dict]:
    hits = _call(action="wbsearchentities", search=name, language="en", limit=7)["search"]
    if not hits:
        return []
    ids = [h["id"] for h in hits]
    found = _call(
        action="wbgetentities",
        ids="|".join(ids),
        props="claims|descriptions|labels",
        languages="en",
    )["entities"]
    return [found[i] for i in ids if i in found]


def _headcount(entity: dict) -> str:
    best = ("", "")
    for claim in entity.get("claims", {}).get("P1128", []):
        value = claim.get("mainsnak", {}).get("datavalue", {}).get("value")
        when = claim.get("qualifiers", {}).get("P585", [{}])[0].get("datavalue", {}).get("value")
        if value:
            year = when["time"][1:5] if when else ""
            best = max(best, (year, value["amount"].lstrip("+")))
    year, amount = best
    return f"{amount} employees" + (f" (as of {year})" if year else "") if amount else ""


def fetch(target: Target) -> Result:
    result = Result("wikidata", "empty", note="no entry with a matching official website")
    if not target.domain:
        return result
    try:
        candidates = _candidates(target.name)
    except NotConfigured:
        result.note = "not checked: BOT_CONTACT is not set"
        return result
    entity = next((e for e in candidates if target.domain in _domains(e)), None)
    if not entity:
        return result

    url = f"https://www.wikidata.org/wiki/{entity['id']}"
    description = entity.get("descriptions", {}).get("en", {}).get("value")
    if description:
        result.add(f"Described as: {description}", url)
    if founded := _values(entity, "P571"):
        result.add(f"Founded in {founded[0]['time'][1:5]}", url)
    if headcount := _headcount(entity):
        result.add(f"Reported headcount: {headcount}", url)

    refs = {
        label: [v["id"] for v in _values(entity, prop)[:3]]
        for label, prop in (("Industry", "P452"), ("Headquarters", "P159"), ("Owned by", "P749"))
    }
    ids = [i for group in refs.values() for i in group]
    if ids:
        names = _call(action="wbgetentities", ids="|".join(ids), props="labels", languages="en")
        for label, group in refs.items():
            labels = [
                names["entities"][i].get("labels", {}).get("en", {}).get("value") for i in group
            ]
            if text := ", ".join(x for x in labels if x):
                result.add(f"{label}: {text}", url)
    if result.facts:
        result.status, result.note = "ok", ""
    return result
