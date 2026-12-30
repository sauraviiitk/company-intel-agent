"""Find a website for rows that only give a company name. Always treated as a guess."""

import re

from app import net
from app.sources import wikidata


def _plain(name: str) -> str:
    return re.sub(r"\W+", "", name.lower())


def find_domain(name: str) -> str:
    # Autocomplete ranks by relevance; accept its first hit only if the name matches exactly.
    try:
        response = net.get(
            "https://autocomplete.clearbit.com/v1/companies/suggest",
            params={"query": name},
            tries=2,
        )
        response.raise_for_status()
        hits = response.json()
        if hits and _plain(hits[0]["name"]) == _plain(name):
            return net.normalize_domain(hits[0]["domain"])
    except Exception:  # noqa: BLE001 - best effort; Wikidata is the second opinion
        pass
    try:
        for entity in wikidata._candidates(name):
            label = entity.get("labels", {}).get("en", {}).get("value", "")
            if _plain(label) == _plain(name) and (domains := wikidata._domains(entity)):
                return domains[0]
    except Exception:  # noqa: BLE001
        pass
    return ""
