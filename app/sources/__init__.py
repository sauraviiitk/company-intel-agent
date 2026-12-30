"""Signal sources. Each returns facts with a URL, so every later claim has something to cite."""

from dataclasses import dataclass, field

MAX_FACT = 320


@dataclass
class Target:
    name: str
    domain: str
    links: list[str] = field(default_factory=list)  # filled in by the browser source


@dataclass
class Result:
    source: str
    status: str  # ok | empty | blocked | failed
    facts: list[dict] = field(default_factory=list)
    note: str = ""

    def add(self, text: str, url: str) -> None:
        text = " ".join(text.split())
        if len(text) > MAX_FACT:
            text = text[: MAX_FACT - 1].rstrip() + "…"
        if text and all(f["text"] != text for f in self.facts):
            self.facts.append(
                {"id": f"{self.source}.{len(self.facts) + 1}", "text": text, "url": url}
            )
