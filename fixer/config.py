"""The customer's settings: an .ableo.yml file at the root of their repo.

    # .ableo.yml
    rules:
      ignore: [color-contrast]        # never fix these (rule ids or families: name, forms, page, ...)
      only: [name, forms]             # optional: fix only these
    paths:
      ignore: ["legacy/**", "*.min.js"]   # never point at or edit these files
    pages:
      include: ["/", "/pricing", "/blog"]   # start the scan here, stay under these paths
      exclude: ["/admin", "/logout"]
      max: 30
    dark_mode:
      toggle: "#theme-button"         # only if class="dark" / data-theme="dark" do nothing: the button to click
    max_cost: 3                       # USD of Claude per run
    build:
      command: npm run build:web
      start: static:apps/web/dist     # or a command; {port} is filled in

The file lives in a repo we don't control, so it can only NARROW what Ableo does:
max_cost and pages.max can lower our limits but never raise them, the sandbox mode is not a
setting, build commands still run inside the sandbox, and a served folder must stay inside the repo.
Typos are errors (an unknown rule or key), so a setting is never silently ignored.
"""

from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

CONFIG_NAMES = (".ableo.yml", ".ableo.yaml")
_KEYS = {"rules": {"ignore", "only"}, "paths": {"ignore"}, "pages": {"include", "exclude", "max"},
         "dark_mode": {"toggle"}, "max_cost": None, "build": {"command", "start"}}


class ConfigError(ValueError):
    pass


@dataclass
class Config:
    file: str | None = None  # where it was read from (None = no file: defaults)
    ignore_rules: set[str] = field(default_factory=set)
    only_rules: set[str] | None = None  # None = every rule
    ignore_paths: list[str] = field(default_factory=list)
    pages: list[str] = field(default_factory=list)
    exclude_pages: list[str] = field(default_factory=list)
    max_pages: int | None = None
    dark_toggle: str | None = None  # CSS selector of the site's dark mode button
    max_cost: float | None = None
    build_command: str | None = None
    start_command: str | None = None

    def skip_reason(self, rule: str, file: str | None) -> str | None:
        """Why this issue is not Ableo's to fix, or None."""
        if rule in self.ignore_rules:
            return f"rule {rule} is ignored in {self.file}"
        if self.only_rules is not None and rule not in self.only_rules:
            return f"rule {rule} is not in rules.only in {self.file}"
        if file and self.path_ignored(file):
            return f"{file} is ignored in {self.file}"
        return None

    def path_ignored(self, rel: str) -> bool:
        rel = rel.replace("\\", "/").removeprefix("./")
        return any(_glob(rel, pat) for pat in self.ignore_paths)

    def limit(self, ours: float | None, theirs: float | None) -> float | None:
        """The repo's value may only lower ours (None = no limit)."""
        if theirs is None:
            return ours
        return theirs if ours is None else min(ours, theirs)


def _glob(rel: str, pat: str) -> bool:
    pat = pat.replace("\\", "/").removeprefix("./")
    if pat.endswith("/**") or pat.endswith("/"):  # a whole folder
        folder = pat.rstrip("*").rstrip("/")
        return rel == folder or rel.startswith(folder + "/")
    if "/" not in pat:  # "*.min.js": any folder
        return fnmatch.fnmatch(PurePosixPath(rel).name, pat) or fnmatch.fnmatch(rel, pat)
    return fnmatch.fnmatch(rel, pat)


def load_config(repo: Path, policy: dict[str, dict] | None = None) -> Config:
    """Read .ableo.yml from the repo root. No file = defaults. Bad file = ConfigError."""
    for name in CONFIG_NAMES:
        path = repo / name
        if path.is_file():
            break
    else:
        return Config()
    import yaml
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}  # safe_load: data only, never code
    except yaml.YAMLError as exc:
        raise ConfigError(f"{name} is not valid YAML: {exc}") from None
    return parse_config(data, name, policy if policy is not None else _default_policy())


def parse_config(data: Any, name: str, policy: dict[str, dict]) -> Config:
    if not isinstance(data, dict):
        raise ConfigError(f"{name}: expected settings like 'rules:', 'paths:', got {type(data).__name__}")
    errors: list[str] = []
    for key, value in data.items():
        if key not in _KEYS:
            errors.append(f"unknown setting '{key}' (known: {', '.join(_KEYS)})")
        elif _KEYS[key] is not None:
            if not isinstance(value, dict):
                errors.append(f"'{key}' must be a section with {', '.join(sorted(_KEYS[key]))}")
            else:
                errors += [f"unknown setting '{key}.{k}' (known: {', '.join(sorted(_KEYS[key]))})"
                           for k in value if k not in _KEYS[key]]
    if errors:
        raise ConfigError(f"{name}: " + "; ".join(errors))

    cfg = Config(file=name)
    rules, paths, pages, build = (data.get(k) or {} for k in ("rules", "paths", "pages", "build"))
    families = {p.get("family") for p in policy.values() if p.get("family")}

    def rule_list(key: str) -> set[str]:
        out: set[str] = set()
        for item in _str_list(rules.get(key), f"rules.{key}", errors):
            if item in policy:
                out.add(item)
            elif item in families:
                out |= {r for r, p in policy.items() if p.get("family") == item}
            else:
                errors.append(f"rules.{key}: '{item}' is not an axe rule or a family ({', '.join(sorted(families))})")
        return out

    cfg.ignore_rules = rule_list("ignore")
    if "only" in rules:
        cfg.only_rules = rule_list("only")
    cfg.ignore_paths = _str_list(paths.get("ignore"), "paths.ignore", errors)
    for key, target in (("include", "pages"), ("exclude", "exclude_pages")):
        items = _str_list(pages.get(key), f"pages.{key}", errors)
        errors += [f"pages.{key}: '{p}' must be a path starting with /" for p in items if not p.startswith("/")]
        setattr(cfg, target, items)
    if "max" in pages:
        cfg.max_pages = _number(pages["max"], "pages.max", errors, int)
    toggle = (data.get("dark_mode") or {}).get("toggle")
    if toggle is not None:
        if not isinstance(toggle, str) or not toggle.strip():
            errors.append("dark_mode.toggle must be a CSS selector (text, in quotes if it starts with #)")
        else:
            cfg.dark_toggle = toggle.strip()
    if "max_cost" in data:
        cfg.max_cost = _number(data["max_cost"], "max_cost", errors, float)
    for key, attr in (("command", "build_command"), ("start", "start_command")):
        value = build.get(key)
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                errors.append(f"build.{key} must be a command (text)")
            else:
                setattr(cfg, attr, value.strip())
    start = cfg.start_command or ""
    if start.startswith("static:"):
        folder = PurePosixPath(start[len("static:"):].replace("\\", "/") or ".")
        if folder.is_absolute() or ".." in folder.parts or ":" in str(folder):
            errors.append("build.start: static:<folder> must be a folder inside the repo")
    if errors:
        raise ConfigError(f"{name}: " + "; ".join(errors))
    return cfg


def _str_list(value: Any, key: str, errors: list[str]) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, (str, int)) for v in value):
        errors.append(f"{key} must be a list of text")
        return []
    return [str(v).strip() for v in value if str(v).strip()]


def _number(value: Any, key: str, errors: list[str], kind: type) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        errors.append(f"{key} must be a number above 0")
        return None
    return kind(value)


def _default_policy() -> dict[str, dict]:
    data = json.loads((Path(__file__).parent / "rules.json").read_text(encoding="utf-8"))
    return {r["rule"]: r for r in data["rules"]}
