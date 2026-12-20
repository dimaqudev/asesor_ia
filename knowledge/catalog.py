"""Edit how an asset is classified (sector, industry, risk level) in config/assets.yaml and rebuild knowledge.db.

The YAML stays the only source of truth: it is versioned, so `git diff` shows who raised a risk level and why, and
knowledge.db is never edited by hand (SPEC-company-db). Only the lines of the changed fields are rewritten, which
keeps the file's comments; the result is parsed again and must differ in those fields alone. If the rebuild fails,
the YAML goes back to what it was.

Adding or removing an asset is not here: it needs documents, XBRL figures and a new index, i.e. the ingestion.
"""
from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Callable
from pathlib import Path

import yaml

from common.paths import CONFIG
from knowledge.build import BuildResult, build

FIELDS = ("sector", "industry", "risk_level", "risk_basis")
_lock = threading.Lock()


class CatalogError(ValueError):
    """The change is not admissible (message in Spanish)."""


def _assets(text: str) -> dict:
    return yaml.safe_load(text)["assets"]


def _replace(lines: list[str], ticker: str, field: str, value: str | int) -> list[str]:
    start = lines.index(f"  {ticker}:")
    end = next((i for i in range(start + 1, len(lines)) if re.match(r" {0,2}\S", lines[i])), len(lines))
    new = f"    {field}: {json.dumps(value, ensure_ascii=False)}"          # a JSON scalar is also YAML
    at = next((i for i in range(start + 1, end) if lines[i].startswith(f"    {field}:")), None)
    if at is None:
        return [*lines[:start + 1], new, *lines[start + 1:]]
    stop = at + 1
    while stop < end and lines[stop].startswith("     "):                  # folded text continues further indented
        stop += 1
    return [*lines[:at], new, *lines[stop:]]


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def edit_asset(ticker: str, changes: dict[str, str | int], *, config_dir: Path = CONFIG,
               rebuild: Callable[[], BuildResult] = build) -> BuildResult | None:
    """Apply `changes` (keys: FIELDS) to one asset and rebuild. Returns None when nothing changes."""
    if unknown := set(changes) - set(FIELDS):
        raise CatalogError(f"campos no editables: {', '.join(sorted(unknown))}")
    path = config_dir / "assets.yaml"
    with _lock:
        before = path.read_text(encoding="utf-8")
        assets = _assets(before)
        if ticker not in assets:
            raise KeyError(ticker)
        changes = {k: v for k, v in changes.items() if assets[ticker].get(k) != v}
        if not changes:
            return None
        if "sector" in changes and changes["sector"] not in {a["sector"] for a in assets.values()}:
            # the sector limit adds up positions by this name: a typo would silently split a sector in two
            raise CatalogError("el sector debe ser uno de los que ya usa el catálogo")
        if "risk_level" in changes and "risk_basis" not in changes:
            raise CatalogError("al cambiar el nivel de riesgo hay que actualizar su sustento")
        lines = before.split("\n")
        for field, value in changes.items():
            lines = _replace(lines, ticker, field, value)
        after = "\n".join(lines)
        try:
            same = _assets(after) == {**assets, ticker: {**assets[ticker], **changes}}
        except yaml.YAMLError:
            same = False
        if not same:
            raise CatalogError("el texto tiene caracteres que no se pueden guardar en el catálogo")
        _write(path, after)
        try:
            return rebuild()
        except BaseException:
            _write(path, before)
            raise
