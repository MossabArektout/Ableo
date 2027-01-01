"""The Ableo scanner.

Opens pages in a real browser (Playwright + Chromium), injects axe-core,
runs it, and returns a clean list of accessibility issues.

Use it from Python:

    import asyncio
    from scanner import scan, ScanOptions
    report = asyncio.run(scan(["http://localhost:3000"], ScanOptions(crawl=True)))

or from the command line:  python -m scanner --help
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from playwright.async_api import BrowserContext, Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import Page, async_playwright

from .urls import matches_any, normalize, same_origin

AXE_PATH = Path(__file__).parent / "vendor" / "axe.min.js"

# Worst first. Used for sorting and for --fail-on.
IMPACT_ORDER = ["critical", "serious", "moderate", "minor"]

# The rules that depend on the theme: the only ones run again in dark mode. The others give the same
# answer in both themes, so running them twice would report the same bug twice.
COLOR_RULES = ["color-contrast", "color-contrast-enhanced", "link-in-text-block"]

# Runs inside the page. Calls axe and sends back only the fields we need,
# which keeps the data small on big pages.
_RUN_AXE_JS = """
async ({ context, options, only }) => {
  if (only) {
    const others = axe.getRules().map((r) => r.ruleId).filter((id) => !only.includes(id));
    options = { ...options, rules: Object.fromEntries(others.map((id) => [id, { enabled: false }])) };
  }
  const result = await axe.run(context || document, options);
  // Landmark issues: also send the element and its parents, with the role axe gives each of them.
  // The cause is often a parent, e.g. a <footer> inside a <section> is not a landmark.
  const parents = (target) => {
    if (target.length !== 1) return null;  // inside an iframe
    let el = null;
    for (const selector of [target[0]].flat()) el = (el ? el.shadowRoot : document).querySelector(selector);
    const out = [];
    for (; el && el !== document.documentElement; el = el.parentElement || el.getRootNode().host) {
      out.push({
        tag: el.localName,
        role_attr: el.getAttribute("role"),
        role: axe.commons.aria.getRole(el),
        html: el.cloneNode(false).outerHTML.slice(0, 500),
      });
    }
    return out;
  };
  const landmark = (id) => id === "region" || id.startsWith("landmark-");
  const found = [...(result.violations || []), ...(result.incomplete || [])].filter((r) => landmark(r.id));
  if (found.length) {
    try {
      axe.setup();
      for (const r of found) for (const n of r.nodes) n.parents = parents(n.target);
    } catch (e) {
      // extra information only: the issues themselves are still reported
    } finally {
      axe.teardown();
    }
  }
  const pick = (rules, kind) => rules.map((r) => ({
    kind,
    rule: r.id,
    impact: r.impact,
    description: r.description,
    help: r.help,
    help_url: r.helpUrl,
    tags: r.tags,
    nodes: r.nodes.map((n) => ({
      html: n.html,
      target: n.target,
      impact: n.impact,
      failure_summary: n.failureSummary || "",
      parents: n.parents || null,
    })),
  }));
  return {
    axe_version: result.testEngine.version,
    violations: pick(result.violations || [], "violation"),
    incomplete: pick(result.incomplete || [], "incomplete"),
  };
}
"""

# Dark mode, step 1: remember every element's colors. Transitions are turned off first, or axe would
# measure colors halfway between the two themes. The toggle button itself does not count as a change.
_REMEMBER_COLORS_JS = """
(toggle) => {
  const style = document.createElement("style");
  style.textContent = "*, *::before, *::after { transition: none !important; }";
  document.documentElement.append(style);
  const button = toggle ? document.querySelector(toggle) : null;
  const colors = (el) => {
    const s = getComputedStyle(el);
    return [s.color, s.backgroundColor, s.backgroundImage, s.fill].join("|");
  };
  const before = new Map();
  for (const el of document.querySelectorAll("*")) {
    if (!button || !button.contains(el)) before.set(el, colors(el));
  }
  window.__ableoThemeChanged = () => {
    for (const [el, old] of before) if (el.isConnected && colors(el) !== old) return true;
    return false;
  };
}
"""

# Step 2: the usual ways a site turns dark (Tailwind and next-themes, daisyUI, Bootstrap).
_SET_DARK_JS = """
() => {
  const root = document.documentElement;
  root.classList.remove("light");
  root.classList.add("dark");
  root.setAttribute("data-theme", "dark");
  root.setAttribute("data-bs-theme", "dark");
}
"""

# Step 3: a page with "color-scheme: dark" and no background of its own gets a dark one from the browser,
# but axe assumes white. Write the real color down so axe measures against it.
_REAL_BACKGROUND_JS = """
() => {
  const empty = (el) => {
    const s = getComputedStyle(el);
    return s.backgroundColor === "rgba(0, 0, 0, 0)" && s.backgroundImage === "none";
  };
  const root = document.documentElement;
  if (empty(root) && (!document.body || empty(document.body))) root.style.backgroundColor = "Canvas";
}
"""

_LINKS_JS = "els => els.map(e => e.href)"


@dataclass
class ScanOptions:
    """Settings for one scan. The defaults work for most sites."""

    # Which axe rules to run, by tag (e.g. ["wcag2a", "wcag2aa"]).
    # None = all of axe's standard rules (WCAG A/AA/AAA + best practices).
    tags: list[str] | None = None
    # Also report "needs review" results (axe could not decide).
    include_incomplete: bool = False
    # CSS selectors to skip, e.g. a cookie banner you don't own.
    exclude_selectors: list[str] = field(default_factory=list)

    # Check the colors a second time in dark mode, on pages that have one.
    dark: bool = True
    # CSS selector of the button that turns dark mode on, for sites where the usual
    # ways (see _SET_DARK_JS) do nothing. It is clicked instead of them.
    dark_toggle: str | None = None

    # Crawling: follow links on the same site, starting from the given URLs.
    crawl: bool = False
    max_pages: int = 50
    # Only crawl URLs whose path contains one of these, e.g. ["/docs/"].
    # Empty = the whole site.
    include_paths: list[str] = field(default_factory=list)
    # Skip URLs whose path contains any of these, e.g. ["/logout", "/admin"].
    exclude_paths: list[str] = field(default_factory=list)

    # Performance and reliability.
    concurrency: int = 4
    nav_timeout_s: float = 30.0
    settle_timeout_s: float = 5.0  # extra wait for the network to go quiet
    axe_timeout_s: float = 120.0
    retries: int = 1  # extra tries when a page fails to load

    # Browser.
    viewport_width: int = 1280
    viewport_height: int = 800
    headed: bool = False
    ignore_https_errors: bool = False


async def scan(
    urls: list[str],
    options: ScanOptions | None = None,
    on_page: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Scan the given URLs (and, if crawl=True, the pages they link to).

    Returns a report dict. `on_page` is called after each page, for progress.
    """
    opts = options or ScanOptions()
    start_urls = []
    for raw in urls:
        url = normalize(raw)
        if url is None:
            raise ValueError(f"Not a valid http(s) page URL: {raw!r}")
        start_urls.append(url)
    if not start_urls:
        raise ValueError("Give at least one URL to scan.")
    if not AXE_PATH.exists():
        raise FileNotFoundError(f"axe-core not found at {AXE_PATH}")

    axe_source = AXE_PATH.read_text(encoding="utf-8")
    started = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    queue: asyncio.Queue[str] = asyncio.Queue()
    seen: set[str] = set()  # every URL ever queued
    scanned_final: set[str] = set()  # final URLs after redirects
    pages: list[dict[str, Any]] = []
    issues: dict[str, dict[str, Any]] = {}
    axe_version: str | None = None

    for url in start_urls:
        if url not in seen:
            seen.add(url)
            queue.put_nowait(url)

    def enqueue_links(links: list[str], page_url: str) -> None:
        for link in links:
            url = normalize(link, base=page_url)
            if url is None or url in seen:
                continue
            if not any(same_origin(url, s) for s in start_urls):
                continue
            if opts.include_paths and not matches_any(url, opts.include_paths):
                continue
            if opts.exclude_paths and matches_any(url, opts.exclude_paths):
                continue
            if len(seen) >= opts.max_pages:
                return
            seen.add(url)
            queue.put_nowait(url)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=not opts.headed)

        async def new_context() -> BrowserContext:
            return await browser.new_context(
                viewport={"width": opts.viewport_width, "height": opts.viewport_height},
                bypass_csp=True,  # lets us inject axe on sites with a strict CSP
                ignore_https_errors=opts.ignore_https_errors,
                reduced_motion="reduce",  # no half-finished animations during checks
                color_scheme="light",  # the first check; dark mode comes after it
            )

        context = await new_context()

        async def worker() -> None:
            nonlocal axe_version
            while True:
                url = await queue.get()
                try:
                    report, raw, links = await _scan_page_with_retries(
                        # A theme button saves its choice in the browser, which would turn the next
                        # pages dark before their first check: give each page its own storage.
                        new_context if opts.dark_toggle else context, url, opts, axe_source
                    )
                    final = report["final_url"]
                    if report["ok"] and final != url and final in scanned_final:
                        report["ok"] = False
                        report["error"] = f"Redirected to {final}, which was already scanned."
                        raw = None
                    if report["ok"]:
                        scanned_final.add(final)
                    if raw is not None:
                        axe_version = axe_version or raw["axe_version"]
                        _merge(issues, raw, final, opts.include_incomplete)
                        if raw.get("dark"):
                            _merge(issues, raw["dark"], final, opts.include_incomplete, theme="dark")
                    pages.append(report)
                    if opts.crawl and links:
                        enqueue_links(links, final)
                    if on_page:
                        on_page(report)
                except Exception as exc:  # never let one page stop the scan
                    report = _page_report(url, error=f"Unexpected error: {exc!r}")
                    report.pop("retryable", None)
                    pages.append(report)
                    if on_page:
                        on_page(report)
                finally:
                    queue.task_done()

        workers = [asyncio.create_task(worker()) for _ in range(max(1, opts.concurrency))]
        try:
            await queue.join()
        finally:
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            await context.close()
            await browser.close()

    return _build_report(
        opts, start_urls, pages, issues, axe_version, started_at, time.monotonic() - started
    )


async def _scan_page_with_retries(
    context: BrowserContext | Callable[[], Awaitable[BrowserContext]], url: str, opts: ScanOptions, axe_source: str
) -> tuple[dict[str, Any], dict[str, Any] | None, list[str]]:
    attempts = 1 + max(0, opts.retries)
    last: tuple[dict[str, Any], dict[str, Any] | None, list[str]] | None = None
    for attempt in range(1, attempts + 1):
        own = await context() if callable(context) else None
        try:
            last = await _scan_page(own or context, url, opts, axe_source)
        finally:
            if own:
                await own.close()
        report = last[0]
        report["attempts"] = attempt
        # Only retry load problems. An HTTP 404 or an axe error won't fix itself.
        if not report.get("retryable"):
            break
    assert last is not None
    last[0].pop("retryable", None)
    return last


async def _scan_page(
    context: BrowserContext, url: str, opts: ScanOptions, axe_source: str
) -> tuple[dict[str, Any], dict[str, Any] | None, list[str]]:
    t0 = time.monotonic()
    page = await context.new_page()
    try:
        # 1. Load the page.
        try:
            response = await page.goto(
                url, wait_until="load", timeout=opts.nav_timeout_s * 1000
            )
        except (PlaywrightTimeout, PlaywrightError) as exc:
            return (
                _page_report(url, error=f"Page did not load: {_short(exc)}",
                             retryable=True, seconds=time.monotonic() - t0),
                None,
                [],
            )
        try:
            # Let client-side apps finish fetching and rendering.
            await page.wait_for_load_state(
                "networkidle", timeout=opts.settle_timeout_s * 1000
            )
        except PlaywrightTimeout:
            pass  # some sites never go quiet (analytics, websockets); scan anyway

        status = response.status if response else None
        final_url = normalize(page.url) or page.url
        title = await _safe_title(page)
        links = await _safe_links(page)

        if status is not None and status >= 400:
            return (
                _page_report(url, final_url=final_url, status=status, title=title,
                             error=f"HTTP {status}", seconds=time.monotonic() - t0),
                None,
                links,
            )

        # 2. Inject axe into the page and every frame (so iframes get checked too).
        await page.main_frame.add_script_tag(content=axe_source)
        for frame in page.frames:
            if frame is page.main_frame or frame.is_detached():
                continue
            try:
                await frame.add_script_tag(content=axe_source)
            except PlaywrightError:
                pass  # frame went away or blocks scripts; axe skips it

        # 3. Run axe.
        axe_options: dict[str, Any] = {
            "resultTypes": ["violations", "incomplete"]
            if opts.include_incomplete else ["violations"],
            "iframes": True,
            "frameWaitTime": 5000,
        }
        if opts.tags:
            axe_options["runOnly"] = {"type": "tag", "values": opts.tags}
        axe_context = (
            {"exclude": [[s] for s in opts.exclude_selectors]}
            if opts.exclude_selectors else None
        )
        try:
            raw = await asyncio.wait_for(
                page.evaluate(_RUN_AXE_JS, {"context": axe_context, "options": axe_options}),
                timeout=opts.axe_timeout_s,
            )
        except asyncio.TimeoutError:
            return (
                _page_report(url, final_url=final_url, status=status, title=title,
                             error=f"axe did not finish in {opts.axe_timeout_s:.0f}s",
                             seconds=time.monotonic() - t0),
                None,
                links,
            )
        except PlaywrightError as exc:
            # Page navigated away mid-scan, etc. A new try usually works.
            return (
                _page_report(url, final_url=final_url, status=status, title=title,
                             error=f"axe failed: {_short(exc)}", retryable=True,
                             seconds=time.monotonic() - t0),
                None,
                links,
            )

        # 4. The colors again, in dark mode. Last, because it changes the page.
        dark, raw["dark"], dark_failed = await _scan_dark(page, opts, axe_context, axe_options)

        both = [raw, raw["dark"]] if raw["dark"] else [raw]
        counts = {
            "violations": sum(len(r["nodes"]) for one in both for r in one["violations"]),
            # With resultTypes, axe still returns a sample of other results, so
            # only count "needs review" when it was asked for.
            "incomplete": sum(len(r["nodes"]) for one in both for r in one["incomplete"])
            if opts.include_incomplete else 0,
        }
        report = _page_report(url, final_url=final_url, status=status, title=title, ok=True,
                              retryable=dark_failed, seconds=time.monotonic() - t0, counts=counts, dark=dark)
        return report, raw, links
    finally:
        await page.close()


async def _scan_dark(
    page: Page, opts: ScanOptions, axe_context: dict | None, axe_options: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any] | None, bool]:
    """Turn the open page dark and check its colors again.

    Returns (status for the report, axe's results, worth a retry). If the page does not change, it was
    NOT tested: saying it passed would be a claim we can't make.
    """
    def not_tested(reason: str, retry: bool = False) -> tuple[dict[str, Any], None, bool]:
        return {"tested": False, "reason": reason}, None, retry

    if not opts.dark:
        return not_tested("turned off")
    toggle = opts.dark_toggle
    try:
        if toggle:
            try:
                await page.wait_for_selector(toggle, state="attached", timeout=opts.settle_timeout_s * 1000)
            except PlaywrightTimeout:
                return not_tested(f"no element matches the toggle {toggle!r}")
        await page.evaluate(_REMEMBER_COLORS_JS, toggle)
        if toggle:
            # Not a mouse click: the pointer would stay on the button and show its hover colors.
            await page.eval_on_selector(toggle, "el => el.click()")
        else:
            await page.emulate_media(color_scheme="dark")
            await page.evaluate(_SET_DARK_JS)
        try:
            await page.wait_for_function("() => window.__ableoThemeChanged()", polling=100,
                                         timeout=2000 if toggle else 500)
        except PlaywrightTimeout:
            return not_tested("the page did not change")
        await page.wait_for_timeout(150)  # let the rest of the page follow
        await page.evaluate(_REAL_BACKGROUND_JS)
        raw = await asyncio.wait_for(
            page.evaluate(_RUN_AXE_JS, {"context": axe_context, "options": axe_options, "only": COLOR_RULES}),
            timeout=opts.axe_timeout_s,
        )
    except asyncio.TimeoutError:
        return not_tested(f"axe did not finish in {opts.axe_timeout_s:.0f}s")
    except PlaywrightError as exc:
        return not_tested(f"error: {_short(exc)}", retry=True)
    return {"tested": True, "reason": None}, raw, False


def _merge(
    issues: dict[str, dict[str, Any]],
    raw: dict[str, Any],
    page_url: str,
    include_incomplete: bool,
    theme: str = "light",
) -> None:
    """Add one page's results. The same element on many pages = one issue.

    We can't match by selector: axe makes the shortest selector that is unique
    on *that* page, so the same header logo is "img" on one page and
    'img[src$="logo.svg"]' on another. Instead we match by rule + the element's
    HTML + which copy it is on the page (1st, 2nd, ...). That keeps 3 identical
    buttons on one page apart, but joins a shared header across pages.
    """
    rules = raw["violations"] + (raw["incomplete"] if include_incomplete else [])
    for rule in rules:
        copies: dict[str, int] = {}
        for node in rule["nodes"]:
            selector = selector_text(node["target"])
            copy = copies.get(node["html"], 0)
            copies[node["html"]] = copy + 1
            issue_id = issue_key(rule["kind"], rule["rule"], node["html"], copy, theme)
            issue = issues.get(issue_id)
            if issue is None:
                issue = issues[issue_id] = {
                    "id": issue_id,
                    "kind": rule["kind"],
                    "theme": theme,
                    "rule": rule["rule"],
                    "impact": node.get("impact") or rule.get("impact"),
                    "help": rule["help"],
                    "description": rule["description"],
                    "help_url": rule["help_url"],
                    "wcag": wcag_criteria(rule["tags"]),
                    "tags": rule["tags"],
                    "selector": selector,
                    "target": node["target"],
                    "html": node["html"],
                    "failure_summary": node["failure_summary"],
                    "pages": [],
                    # Where to find it on each page (selectors differ per page).
                    "locations": [],
                }
            if page_url not in issue["pages"]:
                issue["pages"].append(page_url)
                issue["locations"].append(
                    {"page": page_url, "selector": selector, "target": node["target"],
                     "parents": node.get("parents")}
                )


def issue_key(kind: str, rule: str, html: str, copy: int = 0, theme: str = "light") -> str:
    """A stable id for an issue. The same bug gets the same id on every scan,
    which lets the verifier check if a bug is gone after a fix.
    `copy` = which identical element on the page this is (0 = first).
    An element can fail in both themes: those are two issues, as one can be fixed without the other."""
    text = "\x1f".join([kind, rule, html, str(copy)] + ([theme] if theme != "light" else []))
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def selector_text(target: list[Any]) -> str:
    """Turn axe's target into one readable string.

    axe gives a list: one entry per frame (page > iframe > ...). An entry is a
    list itself when the element is inside a shadow DOM.
    Frames are joined with " >>> ", shadow DOM levels with " >> ".
    """
    parts = []
    for item in target:
        parts.append(" >> ".join(item) if isinstance(item, list) else str(item))
    return " >>> ".join(parts)


_WCAG_SC = re.compile(r"^wcag(\d)(\d)(\d+)$")


def wcag_criteria(tags: list[str]) -> list[str]:
    """['wcag2aa', 'wcag143'] -> ['1.4.3']"""
    out = []
    for tag in tags:
        m = _WCAG_SC.match(tag)
        if m:
            out.append(".".join(m.groups()))
    return out


def impact_rank(impact: str | None) -> int:
    return IMPACT_ORDER.index(impact) if impact in IMPACT_ORDER else len(IMPACT_ORDER)


def _build_report(
    opts: ScanOptions,
    start_urls: list[str],
    pages: list[dict[str, Any]],
    issues: dict[str, dict[str, Any]],
    axe_version: str | None,
    started_at: str,
    seconds: float,
) -> dict[str, Any]:
    for issue in issues.values():
        # Pages finish in random order (they run in parallel), so sort, and take
        # the top-level selector from the first page: same input = same report.
        issue["pages"].sort()
        issue["locations"].sort(key=lambda loc: loc["page"])
        issue["selector"] = issue["locations"][0]["selector"]
        issue["target"] = issue["locations"][0]["target"]
        parents = [loc.pop("parents", None) for loc in issue["locations"]][0]
        if parents:
            issue["parents"] = parents
    issue_list = sorted(
        issues.values(),
        key=lambda i: (i["kind"] != "violation", impact_rank(i["impact"]),
                       i["rule"], i["pages"][0], i["selector"], i["theme"] == "dark"),
    )
    pages.sort(key=lambda p: p["url"])

    by_rule: dict[str, int] = {}
    by_impact: dict[str, int] = {}
    for issue in issue_list:
        if issue["kind"] != "violation":
            continue
        by_rule[issue["rule"]] = by_rule.get(issue["rule"], 0) + 1
        key = issue["impact"] or "unknown"
        by_impact[key] = by_impact.get(key, 0) + 1

    violations = [i for i in issue_list if i["kind"] == "violation"]
    return {
        "tool": {"name": "ableo-scanner", "axe_version": axe_version},
        "started_at": started_at,
        "duration_s": round(seconds, 2),
        "start_urls": start_urls,
        "options": asdict(opts),
        "summary": {
            "pages_scanned": sum(1 for p in pages if p["ok"]),
            "pages_failed": sum(1 for p in pages if not p["ok"]),
            "issues": len(violations),
            "instances": sum(len(i["pages"]) for i in violations),
            "needs_review": sum(1 for i in issue_list if i["kind"] == "incomplete"),
            "dark_mode": {
                "pages_tested": sum(1 for p in pages if p["ok"] and p["dark"]["tested"]),
                "issues": sum(1 for i in violations if i["theme"] == "dark"),  # also counted in "issues"
            },
            "by_impact": dict(sorted(by_impact.items(), key=lambda kv: impact_rank(kv[0]))),
            "by_rule": dict(sorted(by_rule.items(), key=lambda kv: (-kv[1], kv[0]))),
        },
        "pages": pages,
        "issues": issue_list,
    }


def _page_report(
    url: str,
    *,
    final_url: str | None = None,
    status: int | None = None,
    title: str | None = None,
    ok: bool = False,
    error: str | None = None,
    retryable: bool = False,
    seconds: float = 0.0,
    counts: dict[str, int] | None = None,
    dark: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "url": url,
        "final_url": final_url or url,
        "status": status,
        "title": title,
        "ok": ok,
        "error": error,
        "retryable": retryable,
        "violations": (counts or {}).get("violations", 0),
        "incomplete": (counts or {}).get("incomplete", 0),
        "dark": dark or {"tested": False, "reason": "the page was not scanned"},
        "duration_s": round(seconds, 2),
    }


def dark_mode_text(report: dict[str, Any]) -> str:
    """One honest line about dark mode, for the command line and the pull request."""
    pages = [p for p in report.get("pages", []) if p.get("ok")]
    tested = [p for p in pages if (p.get("dark") or {}).get("tested")]
    if pages and len(tested) == len(pages):
        return "tested on every page"
    reasons = sorted({(p.get("dark") or {}).get("reason") or "older scan" for p in pages if p not in tested})
    why = f" ({'; '.join(reasons[:3])})" if reasons else ""
    return f"tested on {len(tested)} of {len(pages)} pages{why}" if tested else f"not tested{why}"


async def _safe_title(page: Any) -> str | None:
    try:
        return await page.title()
    except PlaywrightError:
        return None


async def _safe_links(page: Any) -> list[str]:
    try:
        return await page.eval_on_selector_all("a[href]", _LINKS_JS)
    except PlaywrightError:
        return []


def _short(exc: BaseException) -> str:
    """First line of a Playwright error (they can be very long)."""
    return str(exc).strip().splitlines()[0][:300] if str(exc).strip() else type(exc).__name__
