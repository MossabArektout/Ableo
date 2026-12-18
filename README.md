# Ableo

An AI agent that finds and fixes accessibility issues in websites, then opens a pull request.

- **Scan:** Playwright + axe-core check the site's preview URL.
- **Fix:** Claude reads the code and writes the fixes.
- **Verify:** scan again, run tests, compare screenshots (max 2 retries).
- **Report:** open a GitHub PR with a log of each verified fix.

**For:** small EU web agencies on Next.js (European Accessibility Act).
**Goal:** small version on CV by ~10 Jan 2027, launch 3 Feb 2027.

## Scanner

Opens pages in Chromium (Playwright), runs [axe-core](https://github.com/dequelabs/axe-core) 4.14.1 (bundled in `scanner/vendor/`), and saves a JSON report.

```powershell
python -m scanner http://localhost:3000 http://localhost:3000/contact
python -m scanner http://localhost:3000 --crawl --max-pages 200
python -m scanner https://site.com/docs/ --crawl --include-path /docs/ --exclude-path /logout
python -m scanner --urls-file urls.txt --tags wcag2a,wcag2aa,wcag21aa --fail-on serious
python -m scanner --help
```

- **Crawl:** follows same-site links, with `--max-pages`, `--include-path` and `--exclude-path` limits.
- **Fast:** checks several pages at once (`--concurrency`, default 4).
- **Reliable:** retries pages that fail to load; a broken page is logged, not fatal; works on sites with a strict CSP; checks inside iframes and shadow DOM.
- **Merged:** the same bug on many pages (e.g. in the header) is one issue with a list of `pages` and per-page `locations`.
- **Stable ids:** an issue gets the same `id` on every scan, so you can tell if it is gone after a fix.

Report (`results/scan.json`): `summary` (counts by impact and rule), `pages` (status per page), `issues` (rule, impact, WCAG criteria, html, selector, pages, help link).

Tests: `python -m unittest discover -s tests -t .` (the integration test needs the test site running on localhost:3000).
