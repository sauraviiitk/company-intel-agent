"""Recent headlines from Google News RSS (last 180 days)."""

import re
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree

from app import net
from app.sources import Result, Target


def parse(xml: str, name: str) -> list[tuple[str, str, str]]:
    """Return (date, headline, url), newest first, keeping only headlines that name the company."""
    mentions = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)", re.I)
    items = []
    for item in ElementTree.fromstring(xml).iter("item"):
        title = item.findtext("title") or ""
        headline = title.rsplit(" - ", 1)[0]  # the suffix is the publisher
        if mentions.search(headline) and "obituary" not in title.lower():
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
            items.append((published.date().isoformat(), title, item.findtext("link") or ""))
    return sorted(items, reverse=True)


def fetch(target: Target) -> Result:
    result = Result("news", "empty")
    response = net.get(
        "https://news.google.com/rss/search",
        params={"q": f'"{target.name}" when:180d', "hl": "en-US", "gl": "US", "ceid": "US:en"},
    )
    response.raise_for_status()
    for date, title, url in parse(response.text, target.name)[:8]:
        result.add(f"{date}: {title}", url)
    result.status = "ok" if result.facts else "empty"
    result.note = "matched by name only" if result.facts else "no recent headlines"
    return result
