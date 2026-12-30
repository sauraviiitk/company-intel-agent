"""Company website, read in a real Chromium browser.

A browser earns its cost here: many company sites are empty HTML until JavaScript runs, careers
pages embed their job board in script, and the third-party tools a site loads (help desk, CRM)
are only visible by watching its network traffic.
"""

import asyncio
import re
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, async_playwright

from app import net
from app.config import get_settings
from app.sources import Result, Target
from app.sources.hiring import find_board

# Hosts that reveal which business systems a company runs.
TOOLS = {
    "HubSpot (marketing/CRM)": ("hs-scripts.com", "hsforms.", "hubspot.com"),
    "Salesforce (CRM)": ("salesforce.com", "force.com", "pardot.com"),
    "Marketo (marketing automation)": ("marketo.",),
    "Intercom (customer support chat)": ("intercom.io", "intercomcdn.com"),
    "Zendesk (customer support)": ("zendesk.com", "zdassets.com"),
    "Drift (sales chat)": ("drift.com", "driftt.com"),
    "Freshworks (support/CRM)": ("freshworks.com", "freshchat.com", "freshdesk.com"),
    "Segment (customer data)": ("segment.com", "segment.io"),
    "Shopify (e-commerce)": ("cdn.shopify.com",),
    "Calendly (scheduling)": ("calendly.com",),
}
SUBPAGES = {
    "Careers page": r"\b(careers?|jobs|join[- ]us|we.?re hiring|open roles)\b",
    "About page": r"\b(about([- ]us)?|our[- ]story|company)\b",
}
OPEN_ROLES = r"open[- ](roles|positions|jobs)|all[- ](jobs|roles)|job[- ]openings|positions"
BLOCKED_TYPES = {"image", "media", "font"}
CHALLENGE = re.compile(
    r"verify(ing)? (that )?you are (a )?human|just a moment\.\.\.|checking your browser|"
    r"attention required|access denied|enable javascript and cookies to continue|are you a robot",
    re.I,
)
NOISE = re.compile(r"\bcookies?\b|privacy (policy|notice)|all rights reserved", re.I)
EXTRACT = """() => {
  const text = e => (e.innerText || '').trim();
  const meta = document.querySelector('meta[name="description"], meta[property="og:description"]');
  return {
    title: document.title,
    description: meta ? meta.content : '',
    headings: [...document.querySelectorAll('h1, h2')].map(text).filter(Boolean).slice(0, 25),
    body: (document.body ? document.body.innerText : '').slice(0, 20000),
    links: [
      ...[...document.querySelectorAll('a[href]')].map(a => [a.href, text(a).slice(0, 60)]),
      ...[...document.querySelectorAll('iframe[src], script[src]')].map(f => [f.src, '']),
    ].slice(0, 600),
  };
}"""


class Blocked(Exception):
    pass


def allowed_by_robots(base: str, url: str) -> bool:
    try:
        response = net.get_untrusted(urljoin(base, "/robots.txt"))
    except net.UnsafeURL:
        raise
    except (httpx.HTTPError, httpx.InvalidURL):
        return True  # unreachable robots.txt: the page load itself will tell us more
    if response.status_code != 200 or "<html" in response.text[:500].lower():
        return True
    parser = RobotFileParser()
    parser.parse(response.text.splitlines())
    return parser.can_fetch(get_settings().user_agent, url)


async def _visit(page: Page, url: str) -> dict:
    net.check_url(url)
    response = await page.goto(url, wait_until="domcontentloaded")
    # The route guard doesn't see redirect hops, so check where we actually ended up.
    net.check_url(page.url)
    try:
        await page.wait_for_load_state("networkidle", timeout=6_000)
    except PlaywrightError:
        pass  # chat widgets and analytics can keep the network busy forever
    data = await page.evaluate(EXTRACT)
    data["url"] = page.url
    status = response.status if response else 200
    if CHALLENGE.search(data["title"] + " " + data["body"][:600]) and len(data["body"]) < 2_500:
        raise Blocked("the site shows a bot check; it was left alone")
    if status in (401, 403, 429):
        raise Blocked(f"the site refused the visit (HTTP {status})")
    if status >= 400:
        raise RuntimeError(f"HTTP {status}")
    return data


def _snippets(body: str, limit: int, seen: set[str]) -> list[str]:
    """Longer lines of visible text, minus cookie banners and lines already taken."""
    out = []
    for line in body.splitlines():
        line = " ".join(line.split())
        if len(line) >= 50 and line not in seen and not NOISE.search(line):
            seen.add(line)
            out.append(line)
        if len(out) == limit:
            break
    return out


def _subpage(home: dict, domain: str, pattern: str) -> str | None:
    for href, label in home["links"]:
        parts = urlsplit(href)
        host = (parts.hostname or "").removeprefix("www.")
        same_site = host == domain or host.endswith("." + domain)
        if same_site and re.search(pattern, f"{parts.path} {label}", re.I):
            return href
    return None


def _tools_on(host: str, own_domain: str) -> list[str]:
    if host == own_domain or host.endswith("." + own_domain):
        return []  # zendesk.com loading zendesk.com is just its website
    return [tool for tool, marks in TOOLS.items() if any(m in host for m in marks)]


def _in_frame(request) -> bool:
    try:
        return request.frame.parent_frame is not None
    except PlaywrightError:
        return False  # the frame isn't known yet for some top-level navigations


async def _collect(target: Target, result: Result, base: str) -> None:
    seen_hosts: set[str] = set()

    async def guard(route):
        request = route.request
        host = urlsplit(request.url).hostname or ""
        seen_hosts.add(host)
        # Noting that a widget or frame was requested is enough; running it only costs memory.
        unwanted = (
            request.resource_type in BLOCKED_TYPES
            or _tools_on(host, target.domain)
            or _in_frame(request)
        )
        # The DNS lookup is blocking, so keep it off the event loop.
        if unwanted or not await asyncio.to_thread(net.is_public_host, host):
            await route.abort()
        else:
            await route.continue_()

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            args=[
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--renderer-process-limit=1",
                # Sized for a 512 MB host: a huge page crashes its own tab, not the app.
                "--js-flags=--max-old-space-size=160",
            ]
        )
        try:
            context = await browser.new_context(locale="en-US", service_workers="block")
            context.set_default_timeout(get_settings().browser_timeout_ms)
            await context.route("**/*", guard)

            async def visit(url: str) -> dict:
                page = await context.new_page()  # a fresh tab each time, so memory is returned
                try:
                    return await _visit(page, url)
                finally:
                    await page.close()

            try:
                home = await visit(base)
            except PlaywrightError:
                await asyncio.sleep(1)  # some sites only answer on www.
                home = await visit(f"https://www.{target.domain}")

            result.add(f"Homepage title: {home['title']}", home["url"])
            if home["description"]:
                result.add(f"Homepage description: {home['description']}", home["url"])
            headings = " | ".join(dict.fromkeys(home["headings"]))
            if headings:
                result.add(f"Homepage headings: {headings}", home["url"])
            seen_text: set[str] = set()
            for line in _snippets(home["body"], 5, seen_text):
                result.add(f"Homepage text: {line}", home["url"])
            target.links = [href for href, _ in home["links"]]

            final_domain = (urlsplit(home["url"]).hostname or "").removeprefix("www.")
            for label, pattern in SUBPAGES.items():
                url = _subpage(home, final_domain, pattern)
                if not url:
                    continue
                try:  # a broken subpage must not cost us the homepage
                    sub = await visit(url)
                    for line in _snippets(sub["body"], 4, seen_text):
                        result.add(f"{label}: {line}", sub["url"])
                    target.links += [href for href, _ in sub["links"]]
                    if label == "Careers page" and not find_board(target.links):
                        # Job boards often sit one click further, behind "See open roles".
                        deeper = _subpage(sub, final_domain, OPEN_ROLES)
                        if deeper and deeper.rstrip("/") != sub["url"].rstrip("/"):
                            more = await visit(deeper)
                            target.links += [href for href, _ in more["links"]]
                except (Blocked, PlaywrightError, RuntimeError, net.UnsafeURL):
                    continue

            tools = sorted({tool for host in seen_hosts for tool in _tools_on(host, target.domain)})
            if tools:
                result.add("Tools loaded by the website: " + ", ".join(tools), home["url"])
        finally:
            await asyncio.wait_for(browser.close(), 20)


def fetch(target: Target) -> Result:
    result = Result("website", "empty")
    if not target.domain:
        result.note = "no website known"
        return result
    base = f"https://{target.domain}"
    # Playwright's own timeouts don't cover page.evaluate(), so a page stuck in an endless script
    # loop would block the pipeline forever without an overall deadline.
    limit = get_settings().browser_deadline_seconds
    try:
        net.check_url(base)
        if not allowed_by_robots(base, base + "/"):
            raise Blocked("robots.txt asks bots not to visit")
        asyncio.run(asyncio.wait_for(_collect(target, result, base), limit))
        result.status = "ok" if len(result.facts) > 1 else "empty"
    except TimeoutError:
        # Facts gathered before a slow subpage stalled are still good.
        result.status = "ok" if len(result.facts) > 1 else "failed"
        result.note = f"gave up after {limit} seconds"
    except Blocked as exc:
        result.status, result.note = "blocked", str(exc)
    except (net.UnsafeURL, PlaywrightError, RuntimeError) as exc:
        result.status, result.note = "failed", str(exc).splitlines()[0][:200]
    return result
