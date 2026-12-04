#!/usr/bin/env python3
"""Generate `frontend/src/data/credits.json` from the dependency manifests.

The credits page is a commitment: if it lists a project, it should be one the
app actually depends on, and its license should be the one the package records.
So the data is generated, never hand-written, and a test fails when the
committed file is stale.

Sources:
  frontend/package.json   runtime + dev dependencies (npm)
  pyproject.toml          [project].dependencies (Python)
  docker-compose*.yml     container images the stack runs
  SERVICES                projects with no manifest (Ollama, SQLite, Docker)

Licenses are read from `node_modules/<pkg>/package.json` and the installed Python
metadata. Where neither records one, the entry says "unknown" — the page must
never invent a license.

Usage:
  scripts/generate_credits.py            # write the committed JSON
  scripts/generate_credits.py --check    # exit 1 if the committed JSON is stale
"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "frontend" / "src" / "generated" / "credits.json"
COMPOSE = ["docker-compose.yml", "docker-compose.prod.yml", "docker-compose.test.yml"]

# Images carry no license metadata inside the compose file. These are the
# projects behind the images the stack actually runs.
IMAGE_META = {
    "caddy": ("Apache-2.0", "https://caddyserver.com"),
    "searxng/searxng": ("AGPL-3.0", "https://github.com/searxng/searxng"),
    "willfarrell/autoheal": ("MIT", "https://github.com/willfarrell/docker-autoheal"),
}

# Projects with no manifest entry: a local daemon, an embedded library, the host.
SERVICES = [
    {
        "name": "Ollama",
        "version": "local daemon",
        "license": "MIT",
        "url": "https://github.com/ollama/ollama",
    },
    {
        "name": "SQLite",
        "version": "bundled",
        "license": "Public domain",
        "url": "https://sqlite.org",
    },
    {
        "name": "Docker",
        "version": "host",
        "license": "Apache-2.0",
        "url": "https://www.docker.com",
    },
]

_DEP_NAME = re.compile(r"[<>=!~\[\s;]")


def _dep_name(spec: str) -> str:
    return _DEP_NAME.split(spec.strip(), 1)[0]


def _npm_license(name: str) -> str:
    meta_path = ROOT / "frontend" / "node_modules" / name / "package.json"
    try:
        pkg = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "unknown"
    license_field = pkg.get("license")
    if isinstance(license_field, str) and license_field.strip():
        return license_field.strip()
    if isinstance(license_field, dict) and license_field.get("type"):
        return str(license_field["type"])
    return "unknown"


def _python_license(name: str) -> str:
    try:
        meta = importlib.metadata.metadata(name)
    except importlib.metadata.PackageNotFoundError:
        return "unknown"
    # Newer distributions carry the SPDX expression; older ones a License body
    # or a classifier. Read them in that order and never invent a value.
    expression = (meta.get("License-Expression") or "").strip()
    if expression:
        return expression
    licenses = meta.get_all("License") or []
    text = (licenses[0] if licenses else "").strip()
    # A full license body is not a label; prefer the classifier in that case.
    if text and len(text) <= 60:
        return text
    for classifier in meta.get_all("Classifier") or []:
        if classifier.startswith("License ::"):
            return classifier.split("::")[-1].strip()
    return "unknown"


def _frontend() -> list[dict]:
    pkg = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    sections = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
    entries = []
    for name, version in sorted(sections.items()):
        entries.append(
            {
                "name": name,
                "version": str(version),
                "license": _npm_license(name),
                "url": f"https://www.npmjs.com/package/{name}",
            }
        )
    return entries


def _backend() -> list[dict]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data.get("project", {}).get("dependencies", [])
    entries = []
    for spec in sorted(deps):
        name = _dep_name(spec)
        version = spec[len(name):].strip()
        # `uvicorn[standard]>=0.27` — the extras are not part of the version.
        version = re.sub(r"^\[[^\]]*\]", "", version).strip() or "any"
        entries.append(
            {
                "name": name,
                "version": version,
                "license": _python_license(name),
                "url": f"https://pypi.org/project/{name}/",
            }
        )
    return entries


def _images() -> list[dict]:
    found: set[str] = set()
    for compose in COMPOSE:
        path = ROOT / compose
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("image:"):
                found.add(stripped.split(":", 1)[1].strip())
    entries = []
    for image in sorted(found):
        repo = image.rsplit(":", 1)[0]  # drop the tag
        license_name, url = IMAGE_META.get(repo, ("unknown", ""))
        entries.append(
            {
                "name": repo,
                "version": image.rsplit(":", 1)[1] if ":" in image else "latest",
                "license": license_name,
                "url": url,
            }
        )
    return entries


def build() -> dict:
    return {
        "frontend": _frontend(),
        "backend": _backend(),
        "images": _images(),
        "services": sorted(SERVICES, key=lambda e: e["name"]),
    }


def render(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="compare the committed file to a fresh generation; exit 1 on drift",
    )
    args = parser.parse_args(argv)

    fresh = render(build())
    if args.check:
        try:
            committed = OUT.read_text(encoding="utf-8")
        except OSError:
            print(f"credits: {OUT} is missing", file=sys.stderr)
            return 1
        if committed != fresh:
            print(
                "credits: the committed file is stale — run scripts/generate_credits.py",
                file=sys.stderr,
            )
            return 1
        print("credits: up to date")
        return 0

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(fresh, encoding="utf-8")
    print(f"credits: wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
