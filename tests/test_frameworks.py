"""Step 14: other frameworks (React + Vite, Vue + Vite, Nuxt, plain HTML).

- Detection, page URL -> files, and "which files does this page import".
- The locator on each fixture: the same markup on two pages must map to the page's own file.
- Build/serve commands per kind, and the static server Ableo uses for single-page apps and HTML.
- Real build in Docker (slow, needs the network): ABLEO_DOCKER_TEST=1.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from locator import RepoIndex, locate
from locator.frameworks import find_apps, kind_of
from locator.jsx import extract_elements
from verifier.sandbox import STATIC, DockerOptions, Sandbox, default_commands, docker_available, serve_static

ROOT = Path(__file__).resolve().parent.parent
F = ROOT / "tests" / "fixtures" / "frameworks"
BASE = "http://localhost:3000"


def line_of(path: Path, needle: str) -> int:
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if needle in line:
            return i
    raise AssertionError(f"{needle!r} not in {path}")


def issue(i: int, rule: str, html: str, page: str, summary: str = "") -> dict:
    return {"id": f"i{i}", "kind": "violation", "rule": rule, "html": html, "selector": "x",
            "pages": [f"{BASE}{page}"], "failure_summary": summary}


class DetectionTests(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(kind_of(F / "vite_react"), "vite-react")
        self.assertEqual(kind_of(F / "vue_app"), "vite-vue")
        self.assertEqual(kind_of(F / "nuxt_app"), "nuxt")
        self.assertEqual(kind_of(F / "html_site"), "html")
        self.assertEqual(kind_of(ROOT / "tests" / "fixtures" / "locator_app"), "next")

    def test_monorepo_finds_every_app(self):
        kinds = sorted(a.kind for a in find_apps(F))
        self.assertEqual(kinds, ["nuxt", "vite-react", "vite-vue"])  # plain HTML only at the repo root


class RouteTests(unittest.TestCase):
    def entries(self, app: str, url: str) -> list[str]:
        return RepoIndex(F / app).route_entries(BASE + url)

    def test_react_router(self):
        self.assertEqual(self.entries("vite_react", "/")[0], "src/pages/Home.jsx")
        self.assertEqual(self.entries("vite_react", "/about")[0], "src/pages/About.jsx")
        self.assertEqual(self.entries("vite_react", "/products/42")[0], "src/pages/Product.jsx")  # :id
        self.assertIn("index.html", self.entries("vite_react", "/"))  # the shell renders every page

    def test_vue_router_with_lazy_route(self):
        self.assertEqual(self.entries("vue_app", "/")[0], "src/views/HomeView.vue")
        self.assertEqual(self.entries("vue_app", "/about")[0], "src/views/AboutView.vue")  # () => import()

    def test_nuxt_pages(self):
        self.assertEqual(self.entries("nuxt_app", "/"), ["pages/index.vue", "app.vue"])
        self.assertEqual(self.entries("nuxt_app", "/blog/hi")[0], "pages/blog/[slug].vue")

    def test_html_files(self):
        self.assertEqual(self.entries("html_site", "/"), ["index.html"])
        self.assertEqual(self.entries("html_site", "/about"), ["about.html"])
        self.assertEqual(self.entries("html_site", "/about.html"), ["about.html"])

    def test_a_page_does_not_import_the_other_pages(self):
        idx = RepoIndex(F / "vite_react")
        reach = idx.reachable(BASE + "/about")
        self.assertIn("src/pages/About.jsx", reach)
        self.assertIn("src/components/Header.jsx", reach)  # shared layout
        self.assertNotIn("src/pages/Home.jsx", reach)

    def test_vue_and_nuxt_components_are_followed(self):
        reach = RepoIndex(F / "vue_app").reachable(BASE + "/about")
        self.assertIn("src/components/BaseButton.vue", reach)  # @/ alias + .vue import
        self.assertNotIn("src/views/HomeView.vue", reach)
        nuxt = RepoIndex(F / "nuxt_app").reachable(BASE + "/")
        self.assertIn("components/SiteFooter.vue", nuxt)  # auto-imported, no import line

    def test_html_follows_linked_css(self):
        self.assertIn("css/site.css", RepoIndex(F / "html_site").reachable(BASE + "/about"))


class VueSyntaxTests(unittest.TestCase):
    def test_bindings_and_directives(self):
        src = '<img :src="p.img" alt="" class="a" :class="{on: x}" v-if="ok" @click="go" />'
        [el] = extract_elements(src, "C.vue")
        self.assertEqual(el.attrs["src"], ("expr", "p.img"))
        self.assertEqual(el.attrs["alt"], ("static", ""))
        self.assertEqual(el.attrs["class"], ("expr", "a {on: x}"))
        self.assertNotIn("v-if", el.attrs)

    def test_kebab_component_and_slot(self):
        [el] = extract_elements('<base-button #default v-bind="$attrs">Go</base-button>', "C.vue")
        self.assertEqual(el.tag, "BaseButton")
        self.assertTrue(el.is_component and el.spread)

    def test_jsx_files_are_unchanged(self):
        [el] = extract_elements('<a xlink:href="#i" />', "C.tsx")
        self.assertEqual(el.attrs["xlink:href"], ("static", "#i"))


class LocateTests(unittest.TestCase):
    """Same markup on two pages: each issue must land in its own page's file."""

    def check(self, app: str, cases: list[tuple[dict, str, str]]) -> dict:
        result = {i["id"]: i["source"] for i in locate({"issues": [c[0] for c in cases]}, F / app)["issues"]}
        for iss, file, needle in cases:
            with self.subTest(app=app, id=iss["id"], rule=iss["rule"]):
                src = result[iss["id"]]
                self.assertEqual(src["status"], "found", src)
                self.assertEqual(src["file"], file, src)
                self.assertEqual(src["line"], line_of(F / app / file, needle), src)
        return result

    def test_vite_react(self):
        btn = '<button class="cta"><svg width="16" height="16"></svg></button>'
        self.check("vite_react", [
            (issue(1, "button-name", btn, "/about"), "src/pages/About.jsx", 'className="cta"'),
            (issue(2, "button-name", btn, "/"), "src/pages/Home.jsx", 'className="cta"'),
            (issue(3, "image-alt", '<img src="/logo.svg" width="40" height="40">', "/about"),
             "src/components/Header.jsx", "<img"),
            (issue(4, "label", '<input type="text" name="qty">', "/products/3"), "src/pages/Product.jsx", "<input"),
            (issue(5, "document-title", "<html>", "/about"), "index.html", "<title>"),
        ])

    def test_vue(self):
        img = '<img class="hero" src="/team.jpg">'
        self.check("vue_app", [
            (issue(1, "image-alt", img, "/about"), "src/views/AboutView.vue", 'class="hero"'),
            (issue(2, "image-alt", '<img class="hero" src="/hero.jpg">', "/"), "src/views/HomeView.vue", 'class="hero"'),
            # shared component: the usage (with the extra class) is where the fix goes
            (issue(3, "button-name", '<button class="btn menu-toggle" type="button"><svg width="20" height="20">'
                   '</svg></button>', "/"), "src/components/AppHeader.vue", "<base-button"),
        ])

    def test_nuxt(self):
        self.check("nuxt_app", [
            (issue(1, "image-alt", '<img class="cover" src="/cover.png">', "/blog/x"), "pages/blog/[slug].vue", "<img"),
            (issue(2, "link-name", '<a href="https://social.example" class="social"><svg width="16" height="16">'
                   '</svg></a>', "/"), "components/SiteFooter.vue", "<a href"),
            (issue(3, "document-title", "<html>", "/blog/x"), "pages/blog/[slug].vue", "useHead"),
        ])

    def test_plain_html(self):
        img = '<img src="img/team.jpg" class="photo">'
        result = self.check("html_site", [
            (issue(1, "image-alt", img, "/about.html"), "about.html", "<img"),
            (issue(2, "image-alt", img, "/"), "index.html", "<img"),
            (issue(3, "html-has-lang", "<html>", "/"), "index.html", "<html>"),
            (issue(4, "color-contrast", '<p class="muted">Founded in 2020.</p>', "/about.html",
                   "foreground color: #aaaaaa, background color: #ffffff"), "about.html", 'class="muted"'),
        ])
        self.assertEqual(result["i4"]["css"]["file"], "css/site.css")  # the CSS line with the color


class CommandTests(unittest.TestCase):
    def test_commands_per_kind(self):
        self.assertEqual(default_commands(F / "vite_react"), ("npm run build", STATIC + "dist"))
        self.assertEqual(default_commands(F / "vue_app"), ("npm run build", STATIC + "dist"))
        self.assertEqual(default_commands(F / "nuxt_app"), ("npm run build", "node .output/server/index.mjs"))
        self.assertEqual(default_commands(F / "html_site"), (None, STATIC + "."))
        self.assertEqual(default_commands(ROOT / "tests" / "fixtures" / "locator_app")[1], "npx --no-install next start -p {port}")

    def test_html_site_needs_no_install_or_build(self):
        build, start = default_commands(F / "html_site")
        sb = Sandbox.in_place(F / "html_site", build, start, docker=DockerOptions())
        self.assertEqual(sb.install(), (True, "no package.json: nothing to install"))
        self.assertEqual(sb.build(), (True, "(no build command)"))


class StaticServerTests(unittest.TestCase):
    def get(self, url: str) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, ""

    def test_html_site_pretty_urls(self):
        with serve_static(F / "html_site") as url:
            self.assertIn("Static site", self.get(url + "/")[1])
            self.assertIn("Founded", self.get(url + "/about")[1])  # /about -> about.html
            self.assertEqual(self.get(url + "/css/site.css")[0], 200)
            self.assertEqual(self.get(url + "/missing.png")[0], 404)

    def test_single_page_app_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "index.html").write_text("<div id=root>spa</div>", encoding="utf-8")
            with serve_static(Path(d)) as url:
                self.assertIn("spa", self.get(url + "/products/7")[1])  # the router shows the page


@unittest.skipUnless(os.environ.get("ABLEO_DOCKER_TEST") == "1" and docker_available()[0],
                     "set ABLEO_DOCKER_TEST=1 and start Docker to build the fixtures for real")
class RealBuildTests(unittest.TestCase):
    """npm install + vite build in the Docker sandbox, then serve the result."""

    def build_and_serve(self, app: str, page: str, expect: str) -> None:
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / app
            shutil.copytree(F / app, repo)
            build, start = default_commands(repo)
            sb = Sandbox.in_place(repo, build, start, docker=DockerOptions())
            ok, log = sb.install()
            self.assertTrue(ok, log)
            ok, log = sb.build()
            self.assertTrue(ok, log)
            with sb.serve() as url, urllib.request.urlopen(url + page, timeout=10) as r:
                self.assertIn(expect, r.read().decode())
            subprocess_rm_volume(sb.volume)

    def test_vite_react(self):
        self.build_and_serve("vite_react", "/about", '<div id="root">')

    def test_vue(self):
        self.build_and_serve("vue_app", "/about", '<div id="app">')


def subprocess_rm_volume(name: str) -> None:
    import subprocess
    subprocess.run(["docker", "volume", "rm", "-f", name], capture_output=True)


if __name__ == "__main__":
    unittest.main()
