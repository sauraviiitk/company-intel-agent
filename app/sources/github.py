"""Engineering activity from the GitHub organisation linked on the company's own site."""

import re
from collections import Counter

from app import net
from app.config import get_settings
from app.sources import Result, Target

ORG = re.compile(r"^https?://(?:www\.)?github\.com/([\w-]+)/?(?:[?#].*)?$", re.I)
NOT_ORGS = {"login", "signup", "features", "pricing", "about", "topics", "marketplace", "orgs"}


def find_org(links: list[str]) -> str | None:
    for link in links:
        match = ORG.match(link)
        if match and match.group(1).lower() not in NOT_ORGS:
            return match.group(1)
    return None


def fetch(target: Target) -> Result:
    result = Result("github", "empty")
    org = find_org(target.links)
    if not org:
        result.note = "no GitHub organisation linked from the site"
        return result
    headers = {"Accept": "application/vnd.github+json"}
    if token := get_settings().github_token:
        headers["Authorization"] = f"Bearer {token}"
    profile = net.get(f"https://api.github.com/orgs/{org}", headers=headers)
    if profile.status_code == 404:
        result.note = "linked GitHub account is not an organisation"
        return result
    profile.raise_for_status()
    info = profile.json()
    result.add(f"{info['public_repos']} public GitHub repositories", info["html_url"])

    repos = net.get(
        f"https://api.github.com/orgs/{org}/repos",
        params={"sort": "pushed", "per_page": 30, "type": "sources"},
        headers=headers,
    )
    repos.raise_for_status()
    active = [r for r in repos.json() if not r["archived"]]
    languages = Counter(r["language"] for r in active if r["language"])
    if languages:
        top = ", ".join(name for name, _ in languages.most_common(4))
        result.add(f"Main languages in recently active repositories: {top}", info["html_url"])
    for repo in active[:4]:
        about = repo["description"] or "no description"
        result.add(
            f"Repository {repo['name']}: {about} (last push {repo['pushed_at'][:7]})",
            repo["html_url"],
        )
    result.status = "ok"
    return result
