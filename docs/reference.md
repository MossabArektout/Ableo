# Ableo: technical reference

How each part works, with its commands and options. For an overview, start with the [README](../README.md).

`test-site` in the examples is a local Next.js site with planted bugs. It is not in this repo: use your own project's folder.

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
- **Dark mode:** after the normal check, each page is turned dark (`prefers-color-scheme`, `class="dark"`, `data-theme="dark"`, `data-bs-theme="dark"`) and its color rules run again. These issues have `"theme": "dark"`. If no color on the page changes, the report says "not tested", never "passed". For a site with its own theme button, use `--dark-toggle "#theme-button"`. `--no-dark` skips this check.

Report (`results/scan.json`): `summary` (counts by impact and rule), `pages` (status per page), `issues` (rule, impact, WCAG criteria, html, selector, pages, help link).

Tests: `python -m unittest discover -s tests -t .` (the integration test needs the test site running on localhost:3000).

## What Ableo fixes

Ableo has a decision for **all 100 axe-core rules** (axe 4.14.1). The full list, with the fix strategy for each rule, is in [`fixer/rules.json`](../fixer/rules.json).

**The rule: fix everything the AI can fix. Flag only what it truly cannot.**

| Decision | Rules | What happens in the PR |
|---|---|---|
| **Fix** | 71 | Fixed, verified by re-scanning. |
| **Fix + visual check** | 25 | Fixed and verified, but the fix changes how the page looks (colors, headings, layout), so the PR asks for a quick look. |
| **Flag** | 4 | Not fixed. Listed with the reason. |

### Fix, by family (built in this order)

1. **Name**: give elements an accessible name or text alternative. `image-alt`, `input-image-alt`, `svg-img-alt`, `role-img-alt`, `area-alt`, `object-alt`, `image-redundant-alt`, `button-name`, `input-button-name`, `link-name`, `summary-name`, `frame-title`, `frame-title-unique`, `aria-command-name`, `aria-input-field-name`, `aria-toggle-field-name`, `aria-meter-name`, `aria-progressbar-name`, `aria-tooltip-name`, `aria-treeitem-name`, `aria-dialog-name`, `aria-tab-name`, `label-content-name-mismatch`
2. **Forms**: `label`, `select-name`, `form-field-multiple-labels`, `label-title-only`*, `autocomplete-valid`
3. **Page**: `html-has-lang`, `html-lang-valid`, `html-xml-lang-mismatch`, `valid-lang`, `document-title`, `bypass`, `skip-link`, `duplicate-id-aria`, `meta-viewport`*, `meta-viewport-large`*, `meta-refresh`*, `meta-refresh-no-exceptions`*
4. **ARIA**: `aria-allowed-attr`, `aria-allowed-role`, `aria-braille-equivalent`, `aria-conditional-attr`, `aria-deprecated-role`, `aria-hidden-body`, `aria-hidden-focus`*, `aria-prohibited-attr`, `aria-required-attr`, `aria-required-children`, `aria-required-parent`, `aria-roles`, `aria-text`, `aria-valid-attr`, `aria-valid-attr-value`, `presentation-role-conflict`, `nested-interactive`*, `focus-order-semantics`, `frame-focusable-content`, `scrollable-region-focusable`, `tabindex`*, `accesskeys`
5. **Structure**: `empty-heading`*, `heading-order`*, `page-has-heading-one`*, `p-as-heading`*, `region`*, `landmark-one-main`*, `landmark-no-duplicate-main`*, `landmark-no-duplicate-banner`*, `landmark-no-duplicate-contentinfo`*, `landmark-banner-is-top-level`*, `landmark-contentinfo-is-top-level`*, `landmark-main-is-top-level`*, `landmark-unique`, `list`, `listitem`, `definition-list`, `dlitem`, `empty-table-header`, `scope-attr-valid`, `table-duplicate-name`, `table-fake-caption`, `td-has-header`, `td-headers-attr`, `th-has-data-cells`, `identical-links-same-purpose`
6. **Visual**: `color-contrast`*, `color-contrast-enhanced`*, `link-in-text-block`*, `target-size`*, `css-orientation-lock`*, `avoid-inline-spacing`, `blink`, `marquee`
7. **Media**: `no-autoplay-audio`

\* = fix + visual check

### Flag (the AI truly cannot fix these)

| Rule | Why |
|---|---|
| `video-caption` | Captions must come from what is said in the video. The AI can't hear it. |
| `server-side-image-map` | The click areas live on the server, not in the page code. |
| `frame-tested` | Not a page bug: axe couldn't run inside a cross-origin frame. |
| `hidden-content` | Not a bug: hidden content axe couldn't check. Needs a manual test. |

### When a fixable rule is still flagged

Some single issues get flagged even when their rule is fixable:

- **The code isn't in the repo**: third-party widgets (chat, cookie banners, embeds), CMS content, files in `node_modules`.
- **The fix didn't verify**: still failing, a new issue appeared, or the build broke, after 2 retries. The PR says what was tried.

## Locator

Maps each scanner issue to the source file and line that made it, so the fixer knows where to edit.

```powershell
python -m locator results/scan.json --repo test-site        # saves results/located.json
```

- **Fingerprint matching:** reads axe's HTML (tag, classes, attributes, text) and scores every JSX/HTML element in the repo. Rare clues count more than common ones (a class used once beats `flex` used 900 times).
- **Uses the page:** maps the URL to the files that render it, follows imports (incl. `@/` aliases) and looks in those files first. See [Frameworks](#frameworks).
- **Real-app patterns:** shared components (points at the usage, e.g. `<Button className="close-btn">`, and keeps the definition), `next/image` and `next/link`, CSS modules, Tailwind, the viewport setting, page metadata.
- **Color bugs:** also finds the CSS line that sets the failing color (CSS, SCSS nesting, CSS variables), or the utility class on the element.
- **Honest:** every match has a confidence (high, medium, low, none) and its reasons. If nothing specific matches (third-party widget, CMS content), it says "not found" instead of guessing.
- **Grouped:** `locations` lists each source line once, e.g. 3 product cards = 1 line to fix.
- **Scale:** tested on a generated repo with 3,000 files and 123,000 elements: 3 s to index, a few ms per issue with a unique clue.

## Fixer

Claude fixes each located issue using tools. One conversation per source line (3 product cards = 1 fix).

```powershell
python -m fixer results/located.json --repo test-site --dry-run          # see the plan and the exact prompt, no API call
python -m fixer results/located.json --repo test-site --family name      # fix one family
python -m fixer results/located.json --repo test-site --limit 3          # try it cheaply
```

- **Tools Claude can call:** Anthropic's predefined **text editor** tool (`view`, `str_replace`, `insert`, `create`), plus three Ableo tools: `search_code`, `check_contrast` and `flag_issue` (only when the code truly can't fix it). Predefined tools are used wherever one fits, because Claude is trained on them.
- **Exact contrast** (`fixer/contrast.py`): code computes the WCAG ratios, not Claude. The task lists the measured backgrounds and the closest color that passes on all of them. The `check_contrast` tool (Fixer and Reviewer) checks any other color: hex, `rgb()`, `hsl()`, `oklch()`, CSS variables of the repo and Tailwind 3 / 4 colors. A color it can't read for sure (e.g. a variable with a different value per theme) is an error, never a guess.
- **Parents for landmark issues** (`locator/landmarks.py`): the scanner saves the parents of the element as the browser sees them, with axe's own roles. If a `<header>` or `<footer>` is not a landmark because of a parent (e.g. a `<footer>` inside a `<section>`), the task names that parent and its likely file and line. The Orchestrator, Fixer, Reviewer and the MCP `locate` tool all get this.
- **Safe:** tools only read source files inside the repo (never `.env` or keys) and write to an in-memory copy. **The repo is never changed**; the output is a diff.
- **Input per task:** the issue, its location and confidence from the locator, and the fix strategy from `fixer/rules.json`.
- **Output** (`results/fixes/`): `fixes.json` (status per location: fixed / flagged / failed, summary, tool calls, tokens, cost), one `.patch` per fix, and `all.patch`.
- **Model:** Claude Opus 5.5 (`--model`), effort `medium` (`--effort`), max 12 turns per location, prompt caching for the system prompt and tools, and server-side fallback if a request is declined (`--no-fallbacks` to turn it off).
- **Budget:** `python -m pipeline ... --max-cost 2` stops calling Claude once the run has spent $2 (default $5, `0` = no limit). One budget is shared by all agents (`fixer/budget.py`), in parts: first fixes may use up to 55%, first reviews up to 80%, and the last 20% is only for second attempts. What a step doesn't use goes to the next one. A second attempt (new fix + review) starts only if there is enough money to finish it, and the fixes that solve the most issues go first. Locations left when it runs out are marked failed ("budget reached"); the fixes made before still go to the PR.
- **Credentials:** `ant auth login`, or `ANTHROPIC_API_KEY=...` in `.env`.

## Verifier

Checks every fix before it can go in a PR. Plain code judges; Claude only retries.

```powershell
python -m verifier results/fixes/fixes.json --repo test-site              # verify, retry failures with Claude
python -m verifier results/fixes/fixes.json --repo test-site --no-retry   # only judge, no Claude calls
```

A fix is **verified** only if: the build passes, its issue is gone, and no new issue appeared, in the light theme and in dark mode if the site has one. A fix that stops dark mode from working also fails.

1. Copies the project to a temp sandbox (your repo is never changed), builds and scans it: the baseline.
2. Applies all fixes together: one build + scan. If all pass, done.
3. Otherwise checks the failing fixes one by one. A failed fix goes back to Claude with its diff and the reason (build error, issue still there, new issue): max 2 retries, then **failed + reason**.
4. If fixes pass alone but clash together, adds them one at a time. The fix that breaks the set goes back to Claude, with the other fixes already in the files; if it still fails: **failed + "together with the fixes at ..."**.

Output: `results/verified.json` (status, reason and every attempt per fix) and `results/verified.patch` (only verified fixes).
Build and start commands come from `package.json`; override with `--build` / `--start "... {port}"`.

## Reporter and one command

Repo in, pull request out:

```powershell
python -m pipeline https://github.com/you/your-app                       # clone, scan, locate, fix, verify, PR
python -m pipeline you/your-app --family name --limit 5                  # try it small
python -m pipeline you/your-app --dry-run                                # everything except the PR (see results/<repo>/pr.md)
python -m pipeline you/your-app --env-file work/app.env                  # settings the build needs (public keys)
python -m pipeline you/your-app --fixes my-fixes.json                    # skip Claude, use existing fixes
```

The reporter makes a new `ableo/a11y-...` branch from the default branch, commits only the verified fixes,
pushes, and opens a PR with one section per fix (problem, fix, proof, diff), plus "needs a human" and "not fixed".

**Safety:** only repos owned by the token's user, with push access. Never pushes to the default branch,
never force-pushes. The token (`GITHUB_TOKEN` in `.env`) is used per command and never saved in the clone.
Clones live in `work/` (gitignored).

**GitHub App login** (`reporter/app_auth.py`): with `GITHUB_APP_ID` and `GITHUB_APP_KEY_PATH` in `.env`, `installation_token(id, repo)`
gets a 1-hour token for one repo of one customer. Keep the `.pem` key outside the project.
`python -m pipeline you/app --installation <id>` then clones and opens the PR as the App's bot instead of you.
`python -m api.installations` copies the installations into Postgres; the API links each run to its owner's
installation, and refuses a real run (not `dry_run`) when the App is not installed.

**Webhook** (`api/webhooks.py`): GitHub calls `POST /webhooks/github` when the App is installed, suspended or
uninstalled. Messages must be signed with `GITHUB_WEBHOOK_SECRET` (`.env`). On your PC, forward them with
`npx smee-client -u https://smee.io/<channel> -t http://127.0.0.1:8000/webhooks/github`.

## Reviewer

A second Claude agent judges each fix before it is verified: the Verifier checks that a fix **works**,
the Reviewer checks that it is **good** (true, useful names and alt text; no hiding things from axe;
minimal; follows the project's patterns).

```powershell
python -m reviewer results/fixes/fixes.json --repo test-site --dry-run   # see its prompt
python -m reviewer results/fixes/fixes.json --repo test-site             # -> results/fixes/reviewed.json
```

- **Tools:** Anthropic's text editor in **read-only** mode (`view` only, enforced in code), `search_code`, `check_contrast`,
  and `submit_review` (approve / reject + reason + suggestion). It sees the files with the fix applied.
- **Rejected fix:** goes back to the Fixer with the reason and suggestion, max 2 rounds. Still rejected: not in the PR.
- The Verifier's retries are reviewed too. The PR shows the verdict for each fix.
- In the pipeline it is step 6/8; skip it with `--no-review`.

## Orchestrator

Plans the work, then runs several fixers at the same time. It replaces `python -m fixer` in the pipeline.

```powershell
python -m orchestrator results/located.json --repo test-site --dry-run      # lanes + Claude's planning prompt
python -m orchestrator results/located.json --repo test-site                # Claude plans, fixers run in parallel
python -m orchestrator results/located.json --repo test-site --no-ai-plan   # simple plan, still parallel
```

1. **Claude plans** (`submit_plan`): groups tasks with one root cause or one feature (e.g. all fields of a form),
   orders them (shared components first), and may skip a task only if no code change can fix it.
   It can view and search the code, read-only.
2. **Code checks the plan:** every task exactly once, unknown ids dropped, missing ones added, groups capped at 8.
   If planning fails, the simple plan (one group per location) is used.
3. **Lanes:** groups that touch the same file share a lane, so two fixers never edit one file at the same time.
4. **Parallel:** lanes run at the same time (`--workers 4`); inside a lane, groups run in order.

The Reviewer also reviews in parallel (`--workers`).

## Sandbox (safety)

A stranger's repo runs its own code during `install` and `build`. Ableo keeps that code away from your computer and your keys (`verifier/sandbox.py`):

- **Docker (default, `--sandbox docker`):** install, build and start run in a `node:22` container that only sees the project folder. Limits: 4 GB memory, 2 CPUs, 1024 processes, no Linux capabilities, no root, no new privileges. The site is published on `127.0.0.1` only. `node_modules` lives in a Docker volume (`ableo-nm-...`), so Linux packages never mix with the host's, and the verifier's copies reuse it.
- **No secrets:** `ANTHROPIC_API_KEY`, `GITHUB_TOKEN` and the rest of your environment never reach the repo's commands. A container gets only the `--env-file` settings (by name, so values are not in the process list); a local run gets a short allowlist (`PATH`, `TEMP`...). Only Ableo's own Python talks to Claude and GitHub.
- **Local (`--sandbox local`):** for repos you trust, e.g. the test site. Still no secrets.

Needs Docker Desktop running. Real container test: `$env:ABLEO_DOCKER_TEST=1; python -m unittest tests.test_sandbox`.

## Frameworks

`locator/frameworks.py` detects the kind of project from `package.json` and maps a page URL to its files:

| Kind | Page URL -> file | Build and serve |
|---|---|---|
| Next.js | `app/` and `pages/` routers (route groups, `[id]`, catch-all) | `next build` + `next start` |
| Nuxt | `pages/*.vue` + `app.vue` + `layouts/default.vue`; auto-imported `components/` | `nuxt build` + `node .output/server/index.mjs` |
| React (Vite, CRA) | React Router table: `<Route path element={<X/>}>` or `{ path, element / Component / lazy }` | build, then Ableo serves `dist/` (`build/` for CRA) |
| Vue (Vite, Vue CLI) | Vue Router table: `{ path, component: X }` or `() => import("./X.vue")` | build, then Ableo serves `dist/` |
| Plain HTML | `/about` -> `about.html` or `about/index.html` (root, `public/`, `src/`, `docs/`...) | no build; Ableo serves the files |

- **Single-page apps:** the app shell (`index.html`, `main.*`, `App`) renders every page, but each page only "imports" its own route component, so the same markup on two pages maps to the right file.
- **Static serving:** built single-page apps and HTML sites are only files, so Ableo serves them itself on 127.0.0.1 (pretty URLs, single-page fallback to `index.html`): no repo code runs while scanning.
- **Vue templates:** `:alt="x"` / `v-bind:` are dynamic values, `@click` / `v-if` / slots are ignored, `<base-button>` = `BaseButton`, and a parent's `class` lands on a component's root (the fix goes to the usage, like React's `className`).
- **Fixer:** the prompt tells Claude to write in the file's own syntax (JSX, Vue template, HTML) and where each framework keeps the page title.
- Tests: `tests/test_frameworks.py` with a small project per kind in `tests/fixtures/frameworks/`. Real builds: `$env:ABLEO_DOCKER_TEST=1; python -m unittest tests.test_frameworks`.

## Settings (.ableo.yml)

A customer can put an `.ableo.yml` at the root of their repo (`fixer/config.py`):

```yaml
rules:
  ignore: [color-contrast]        # never fix these (axe rule ids or families: name, forms, page, aria, structure, visual, media)
  only: [name, forms]             # optional: fix only these
paths:
  ignore: ["legacy/**", "*.min.js"]   # never point at or edit these files
pages:
  include: ["/", "/pricing"]      # start the scan here and stay under these paths
  exclude: ["/admin"]
  max: 30
dark_mode:
  toggle: "#theme-button"         # only for a site with its own theme switch: the button Ableo clicks
max_cost: 3                       # USD of Claude per run
build:
  command: npm run build:web      # for unusual projects; still runs in the sandbox
  start: static:apps/web/dist     # a command, or static:<folder> to serve built files
```

- **Applied once, in the locator:** skipped issues move to `ignored` in `located.json` with the reason, so the fixer, reviewer and verifier never see them. The PR shows how many were skipped.
- **Ignored paths are read-only for Claude:** it can view them for context but every edit is refused.
- **It can only narrow:** the file comes from a repo we don't control, so `max_cost` and `pages.max` can lower our limits but never raise them, the sandbox mode is not a setting, and `static:` folders must be inside the repo.
- **Mistakes are errors:** an unknown setting or rule name stops the run with a clear message, instead of being silently ignored. Read with `yaml.safe_load` (data only, never code).

## MCP server

`mcp_server/` lets AI apps (Claude Code, Cursor...) use Ableo on a site running on your PC. Three read-only tools:
`scan` (what is wrong), `locate` (which file and line, and how to fix it), `verify` (scan again and compare).
The app's own AI edits the code, so Ableo makes no Claude call.

```powershell
claude mcp add ableo -- C:\path\to\ableo\.venv\Scripts\python.exe C:\path\to\ableo\mcp_server
```

Then, in your project, start your site and ask: "Use Ableo to fix the accessibility issues on http://localhost:3000".

## Backend (API + worker)

```powershell
docker compose up -d                                   # Postgres (127.0.0.1:5433) + Redis (127.0.0.1:6379)
.venv\Scripts\python -m uvicorn api.app:app --reload   # the API: http://127.0.0.1:8000/docs
.venv\Scripts\arq api.worker.WorkerSettings            # a worker (start more for more runs at once)
```

- **API** (`api/app.py`): `POST /runs {"repo": "owner/name", "dry_run": true}` saves the run in Postgres, puts it in the Redis queue and answers 202 at once. `GET /runs`, `GET /runs/{id}` show the status: queued → running → done / failed.
- **Worker** (`api/worker.py`): takes runs from the queue and runs the pipeline **in its own process** (own Claude budget, own log, can be stopped completely). Each run keeps `data/runs/<id>/` (`pipeline.log`, `results/`, `summary.json`); the clone and its Docker volume are deleted at the end.
- **Results** (`api/results.py`): `GET /runs/{id}/results` (pages, issues found / located / ignored, fixes, verification, how many issues ended in each outcome), `/issues` (each issue with its file, line and outcome: fixed, fix_failed, needs_human, not_located, ignored, open; `?outcome=` filter and paging), `/log` (end of the pipeline log), `/pr` (the PR text, also for dry runs). They work on partial results while a run is going.
- **Safe by default:** a run is never done twice (atomic `queued → running`), never retried automatically (a retry could open a second PR), stopped after 30 minutes (containers included), and marked failed with the reason when something goes wrong.
- **Resume** (LangGraph, `pipeline/graph.py`): the pipeline's steps are the nodes of a graph (`prepare → install → scan → locate → fix → review → verify → report`; `fix → verify` directly with `--no-review`). The worker saves a checkpoint in Postgres after each step (thread = run id). `POST /runs/{id}/resume` puts a failed run back in the queue: it goes on after its last finished step, so the clone, scan and Claude fixes already paid for are kept, and its budget is what is left. A step that failed halfway runs again from its start. A failed run keeps its clone and packages for this; a done run deletes them.
- **See the graph:** `python -m pipeline.graph` prints it as a Mermaid diagram. Or open it in LangGraph Studio: `docker compose --profile studio up studio`, then https://smith.langchain.com/studio/?baseUrl=http://127.0.0.1:2024 (Studio's server runs in Docker: Windows Smart App Control can block it).
- `ABLEO_FAKE_JOB=1` makes the worker do a 3-second fake run (try the queue without Docker or Claude). `ABLEO_RUN_MAX_COST` sets the Claude budget per run (default $5).
