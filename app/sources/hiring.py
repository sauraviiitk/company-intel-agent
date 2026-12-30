"""Open roles from the company's own public job board (Greenhouse, Lever or Ashby).

The board is found through links on the company's site, never guessed from its name: guessing
"mercury" can return a different Mercury's jobs.
"""

import re
from collections import Counter

from app import net
from app.sources import Result, Target

BOARDS = [
    (
        "greenhouse",
        re.compile(
            r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/"
            r"(?:embed/job_board(?:/js)?\?(?:.*&)?for=)?([\w-]+)"
        ),
    ),
    ("lever", re.compile(r"jobs\.lever\.co/([\w.-]+)")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([\w.%-]+)")),
]
FUNCTIONS = {
    "customer support / success": r"support|customer (success|experience|service)|onboarding",
    "operations / back office": r"operations|\bops\b|coordinator|administrat|back.?office|"
    r"logistics|procurement|payroll|claims|data entry|compliance analyst",
    "AI / machine learning": r"\bai\b|machine learning|\bml\b|\bllm|artificial intelligence|genai",
    "automation / internal tools": r"automation|internal tools|\brpa\b|business systems",
    "sales": r"\bsales\b|account executive|business development|\bsdr\b|\bbdr\b",
    "engineering": r"engineer|developer|\bsre\b",
}


def find_board(links: list[str]) -> tuple[str, str] | None:
    for link in links:
        for kind, pattern in BOARDS:
            match = pattern.search(link)
            if match and match.group(1) not in ("embed", "api"):
                return kind, match.group(1)
    return None


def _titles(kind: str, slug: str) -> tuple[list[str], str]:
    if kind == "greenhouse":
        response = net.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
        response.raise_for_status()
        return [j["title"] for j in response.json()["jobs"]], f"https://boards.greenhouse.io/{slug}"
    if kind == "lever":
        response = net.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
        response.raise_for_status()
        return [j["text"] for j in response.json()], f"https://jobs.lever.co/{slug}"
    response = net.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    response.raise_for_status()
    jobs = [j for j in response.json()["jobs"] if j.get("isListed", True)]
    return [j["title"] for j in jobs], f"https://jobs.ashbyhq.com/{slug}"


def fetch(target: Target) -> Result:
    result = Result("hiring", "empty")
    board = find_board(target.links)
    if not board:
        result.note = "no supported public job board linked from the site"
        return result
    titles, url = _titles(*board)
    if not titles:
        result.note = "job board has no open roles"
        return result
    result.status = "ok"
    result.add(f"Open roles on the public job board: {len(titles)}", url)
    matches = {
        label: [t for t in titles if re.search(pattern, t, re.I)]
        for label, pattern in FUNCTIONS.items()
    }
    counts = Counter({label: len(found) for label, found in matches.items() if found})
    if counts:
        summary = ", ".join(f"{label}: {n}" for label, n in counts.most_common())
        result.add(f"Open roles by function (a role can count twice): {summary}", url)
    for label in list(FUNCTIONS)[:4]:
        if matches[label]:
            sample = "; ".join(list(dict.fromkeys(matches[label]))[:5])
            result.add(f"Open {label} roles include: {sample}", url)
    return result
