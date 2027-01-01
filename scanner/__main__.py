"""Command line for the scanner.

Examples:
    python -m scanner http://localhost:3000 http://localhost:3000/contact
    python -m scanner http://localhost:3000 --crawl --max-pages 200
    python -m scanner --urls-file urls.txt --tags wcag2a,wcag2aa --out results/site.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .scan import IMPACT_ORDER, ScanOptions, dark_mode_text, impact_rank, scan


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="python -m scanner",
        description="Scan web pages for accessibility issues (Playwright + axe-core).",
    )
    p.add_argument("urls", nargs="*", help="page URLs to scan")
    p.add_argument("--urls-file", type=Path, help="file with one URL per line (# = comment)")
    p.add_argument("--out", type=Path, default=Path("results/scan.json"),
                   help="where to save the JSON report (default: results/scan.json)")

    g = p.add_argument_group("what to check")
    g.add_argument("--tags", help="only run rules with these axe tags, comma separated "
                                  "(e.g. wcag2a,wcag2aa,wcag21aa). Default: all standard rules")
    g.add_argument("--include-incomplete", action="store_true",
                   help="also report 'needs review' results")
    g.add_argument("--exclude-selector", action="append", default=[], metavar="CSS",
                   help="skip this part of the page (repeatable), e.g. '#cookie-banner'")
    g.add_argument("--no-dark", action="store_true", help="don't check the colors again in dark mode")
    g.add_argument("--dark-toggle", metavar="CSS",
                   help="button that turns dark mode on, e.g. '#theme-button' (default: the usual ways, "
                        "such as class=\"dark\")")

    g = p.add_argument_group("crawling")
    g.add_argument("--crawl", action="store_true",
                   help="follow same-site links from the given URLs")
    g.add_argument("--max-pages", type=int, default=50, help="crawl limit (default: 50)")
    g.add_argument("--include-path", action="append", default=[], metavar="TEXT",
                   help="only crawl URLs whose path contains TEXT (repeatable), e.g. /docs/")
    g.add_argument("--exclude-path", action="append", default=[], metavar="TEXT",
                   help="don't crawl URLs whose path contains TEXT (repeatable), e.g. /logout")

    g = p.add_argument_group("performance")
    g.add_argument("--concurrency", type=int, default=4, help="pages at the same time (default: 4)")
    g.add_argument("--timeout", type=float, default=30, help="page load timeout in seconds (default: 30)")
    g.add_argument("--retries", type=int, default=1, help="extra tries when a page fails to load (default: 1)")

    g = p.add_argument_group("browser")
    g.add_argument("--viewport", default="1280x800", help="WIDTHxHEIGHT (default: 1280x800)")
    g.add_argument("--headed", action="store_true", help="show the browser window")
    g.add_argument("--ignore-https-errors", action="store_true",
                   help="accept self-signed certificates")

    g = p.add_argument_group("output")
    g.add_argument("--fail-on", choices=IMPACT_ORDER,
                   help="exit with code 1 if any issue is this bad or worse (for CI)")
    g.add_argument("--quiet", action="store_true", help="only print the summary")

    args = p.parse_args(argv)

    urls = list(args.urls)
    if args.urls_file:
        for line in args.urls_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                urls.append(line)
    if not urls:
        p.error("give at least one URL (or --urls-file)")
    args.urls = urls

    try:
        w, h = args.viewport.lower().split("x")
        args.viewport = (int(w), int(h))
    except ValueError:
        p.error("--viewport must look like 1280x800")
    return args


def main(argv: list[str] | None = None) -> int:
    # Windows terminals may not be UTF-8; never crash on a special character.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    args = parse_args(argv)
    options = ScanOptions(
        tags=[t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else None,
        include_incomplete=args.include_incomplete,
        exclude_selectors=args.exclude_selector,
        dark=not args.no_dark,
        dark_toggle=args.dark_toggle,
        crawl=args.crawl,
        max_pages=args.max_pages,
        include_paths=args.include_path,
        exclude_paths=args.exclude_path,
        concurrency=args.concurrency,
        nav_timeout_s=args.timeout,
        retries=args.retries,
        viewport_width=args.viewport[0],
        viewport_height=args.viewport[1],
        headed=args.headed,
        ignore_https_errors=args.ignore_https_errors,
    )

    done = 0

    def on_page(page: dict) -> None:
        nonlocal done
        done += 1
        if args.quiet:
            return
        if page["ok"]:
            print(f"  [{done:>3}] ok    {page['violations']:>4} issues  "
                  f"{page['duration_s']:>5.1f}s  {page['final_url']}")
        else:
            print(f"  [{done:>3}] FAIL                       {page['url']}  ({page['error']})")

    print(f"Scanning {len(args.urls)} URL(s)" + (" with crawling" if args.crawl else "") + " ...")
    try:
        report = asyncio.run(scan(args.urls, options, on_page=on_page))
    except (ValueError, FileNotFoundError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print_summary(report, args.out)

    s = report["summary"]
    if s["pages_scanned"] == 0:
        return 2
    if args.fail_on:
        limit = impact_rank(args.fail_on)
        if any(impact_rank(k) <= limit for k in s["by_impact"]):
            return 1
    return 0


def print_summary(report: dict, out: Path) -> None:
    s = report["summary"]
    print()
    print(f"axe-core {report['tool']['axe_version'] or '?'}  |  "
          f"{s['pages_scanned']} page(s) scanned, {s['pages_failed']} failed  |  "
          f"{report['duration_s']}s")
    print(f"{s['issues']} unique issue(s), {s['instances']} instance(s) across pages")
    found = f", {s['dark_mode']['issues']} issue(s)" if s["dark_mode"]["pages_tested"] else ""
    print(f"Dark mode: {dark_mode_text(report)}{found}")
    if s["by_impact"]:
        print("By impact: " + ", ".join(f"{k} {v}" for k, v in s["by_impact"].items()))
    if s["by_rule"]:
        print("By rule:")
        for rule, n in s["by_rule"].items():
            print(f"  {n:>4}  {rule}")
    if s["needs_review"]:
        print(f"Needs review: {s['needs_review']}")
    print(f"Report saved to {out}")


if __name__ == "__main__":
    sys.exit(main())
