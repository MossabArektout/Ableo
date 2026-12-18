# Ableo

An AI agent that finds and fixes accessibility issues in websites, then opens a pull request.

- **Scan:** Playwright + axe-core check the site's preview URL.
- **Fix:** Claude reads the code and writes the fixes.
- **Verify:** scan again, run tests, compare screenshots (max 2 retries).
- **Report:** open a GitHub PR with a log of each verified fix.

**For:** small EU web agencies on Next.js (European Accessibility Act).
**Goal:** small version on CV by ~10 Jan 2027, launch 3 Feb 2027.
