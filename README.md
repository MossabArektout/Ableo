<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/ableo-logo-white.svg">
    <img src="docs/ableo-logo-black.svg" alt="Ableo" width="280">
  </picture>
</h1>

[![tests](https://github.com/MossabArektout/Ableo/actions/workflows/tests.yml/badge.svg)](https://github.com/MossabArektout/Ableo/actions/workflows/tests.yml)

Ableo is an AI agent that helps web agencies make their clients' sites accessible. Give it a GitHub repo: it finds the accessibility issues, fixes them in the source code, checks that each fix really works, and opens a pull request.

## Demo

A [real pull request](https://github.com/MossabArektout/tailwind-nextjs-starter-blog/pull/1), opened by Ableo's GitHub App on a fork of an open-source Next.js blog:

![Pull request opened by ableo-dev, with a table of what was fixed, rejected, and left for a human](docs/pull-request.png)

One of its two changes is a single line of CSS that fixes 32 issues:

```diff
 .token.comment,
 .token.prolog,
 .token.cdata {
-  color: rgb(99, 119, 119);
+  color: rgb(165, 185, 185);
```

## The problem

Since June 2025, the European Accessibility Act requires many websites sold or used in the EU, such as online shops, to be accessible. Small agencies often have dozens of client sites and no accessibility specialist.

Scanners like [axe-core](https://github.com/dequelabs/axe-core) find many issues, but they report the HTML in the browser, not the file to change. Someone still has to find the right component, write the fix, and check that nothing else broke. Ableo does those steps and leaves the final decision to a person, in a normal pull request.

## Results

First real run, on that blog (30 pages, Claude Sonnet 5.5, budget of $1):

| | |
|---|---|
| Issues found | 232 |
| Linked to a source line | 230 (17 places in the code) |
| **Fixed and verified** | **33, with 2 changes** |
| Not in the PR: rejected by the Reviewer agent | 197, from 3 changes |
| Left for a human | 2 |
| Claude cost | $0.98 |

The budget ran out before the 3 rejected changes could be redone and approved, so most issues are still open. I prefer that to a pull request with weak fixes.

"Verified" means that the project builds, the issue is gone in a new scan, and no new issue appeared.

Since this run, I have made four improvements:

- **Dark mode is scanned too**, and a fix that adds a color issue in either theme is rejected.
- **Contrast ratios are calculated in code**, not estimated by the AI.
- **Second attempts have their own part of the budget**, and one starts only if there is enough money to finish it.
- **Landmark issues name the real cause**, for example the `<section>` that stops a `<footer>` from being a landmark.

I haven't repeated the run yet, so the numbers above don't include these changes.

This is one repo, not a benchmark. To try the same kind of run on your own fork, without opening a PR:

```bash
python -m pipeline you/your-fork --model claude-sonnet-5-5 --max-cost 1 --dry-run
```

## How it works

![GitHub repo, build in Docker, scan, locate, plan and fix, review, verify, pull request. Fixes rejected by the review or failed by the verification go back to plan and fix.](docs/how-it-works.png)

1. **Scan:** opens each page in Chromium and runs axe-core, then checks the colors again in dark mode.
2. **Locate:** matches the HTML of each issue to the line that produced it. No AI here.
3. **Fix:** an Orchestrator groups related issues, then several Fixers work in parallel.
4. **Review:** another agent rejects fixes that pass the scanner but are bad, such as useless alt text.
5. **Verify:** normal code decides, not the AI. Failed fixes go back to Claude, at most twice.
6. **Report:** opens a PR with the reason, the proof and the diff of each fix.

The steps are a LangGraph graph. With the backend, its state is saved in Postgres after each step, so a failed run can resume without paying for the same Claude work again.

It supports Next.js, Nuxt, React and Vue (Vite, Create React App, Vue CLI) and plain HTML.

## Quickstart

You need Python 3.12 and Git. Docker is needed for the full pipeline.

```bash
git clone https://github.com/MossabArektout/Ableo.git
cd Ableo
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium      # Linux: add --with-deps
```

### Try it for free (no API key)

Serve the small example site:

```bash
python -m http.server 8080 -d tests/fixtures/frameworks/html_site
```

In a second terminal, with the same environment activated, scan it and find the source lines:

```bash
python -m scanner http://localhost:8080 --crawl
python -m locator results/scan.json --repo tests/fixtures/frameworks/html_site
```

It finds 10 issues and links them to 5 lines:

```
  low     image-alt              about.html:8
  high    color-contrast         about.html:9   css css/site.css:1
  medium  html-has-lang          index.html:2
  ...
Located 10/10 issues -> 5 source line(s) to fix
```

### Run the full pipeline

Start Docker, copy `.env.example` to `.env`, and add your keys. This calls Claude, so it costs money: `--max-cost` sets the limit in dollars.

```bash
python -m pipeline you/your-app --max-cost 1 --dry-run   # writes the PR text, pushes nothing
python -m pipeline you/your-app --max-cost 1             # opens the pull request
```

### Use it from Claude Code (MCP)

Ableo is also an MCP server with three tools: `scan`, `locate` and `verify`. Your own AI assistant edits the code, so no API key is needed.

```bash
claude mcp add ableo -- /path/to/Ableo/.venv/bin/python /path/to/Ableo/mcp_server
```

On Windows, use `.venv\Scripts\python.exe`. Then start your site and ask: "Use Ableo to fix the accessibility issues on http://localhost:3000".

## Configuration

| Variable | Needed for |
|---|---|
| `ANTHROPIC_API_KEY` | writing and reviewing fixes |
| `GITHUB_TOKEN` | opening pull requests on your own repos |
| `GITHUB_APP_ID`, `GITHUB_APP_KEY_PATH` | working as a GitHub App |
| `GITHUB_WEBHOOK_SECRET` | receiving GitHub's webhooks |

A repo can also have an `.ableo.yml` file to ignore rules, files or pages, or to lower the budget. See the [reference](docs/reference.md#settings-ableoyml).

## Tests and CI

```bash
docker compose up -d                          # Postgres and Redis
python -m unittest discover -s tests -t .
```

There are 264 tests, and none of them calls Claude. GitHub Actions runs them on Linux on every push and pull request. There, 16 are skipped: they need a local test site or real Docker builds. Nothing is deployed automatically.

## Project structure

```
scanner/        opens pages and runs axe-core
locator/        from an issue to its file and line
orchestrator/   plans the work and runs fixers in parallel
fixer/          the agent that writes fixes, its rules and its budget
reviewer/       the agent that judges fixes
verifier/       Docker sandbox, rebuild and rescan
reporter/       branch, commit, pull request, GitHub App login
pipeline/       all the steps in one command (LangGraph)
api/            FastAPI, job queue, worker, GitHub webhook
mcp_server/     Ableo as tools for AI assistants
tests/          tests and small example projects
docs/           technical reference
```

## Decisions

- **Code finds the source line, not the AI.** It's fast and free, and it gives a confidence level. The downside is one more part to maintain for each framework.
- **A scan decides if a fix works, not the AI.** A model can be wrong about its own work. The downside is time: every check needs a build and a new scan.
- **A second agent reviews every fix.** A fix can satisfy the scanner and still be useless to people. In the first run, reviewing cost more ($0.55) than fixing ($0.43), which I want to reduce.
- **Repos build inside Docker.** Installing a project runs its code, so it never sees API keys or the rest of the computer. The downside is that Docker is required.
- **A strict budget for each run.** Costs stay predictable, but a run can stop before everything is fixed.

## Backend

A FastAPI service accepts runs, a Redis queue passes them to workers, and Postgres stores their status, cost and errors. Each run keeps its full log, and the API shows the outcome of every issue.

It runs locally and isn't deployed yet. The API has no login, so don't put it online as it is. Commands are in the [reference](docs/reference.md#backend-api--worker).

## Limitations

- **Automated checks find only part of accessibility problems.** A clean scan doesn't mean that a site meets the law. People still need to test with a keyboard and a screen reader.
- **Tested on one real project so far**, plus small example projects.
- **It only fixes what is in the repo**, not third-party widgets or content stored in a CMS.
- **Color and layout fixes need a human eye.** The PR marks them.

## Next

1. Test on four more open-source projects
2. Review only the risky fixes, to lower the cost
3. A web dashboard with login

## License

[AGPL-3.0](LICENSE). You can use, change and share Ableo. If you distribute it, or offer a modified version as an online service, you must share your source code under the same license.

axe-core, in `scanner/vendor/`, keeps its own license: [MPL-2.0](scanner/vendor/AXE_LICENSE).
