"""Loading and validating the edge-case registry (``data/edge_cases/*.json``)."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Iterable, Optional

from ..config import DATA_DIR
from .models import EdgeCase, RegistryFile

REGISTRY_DIR = DATA_DIR / "edge_cases"


def load_fabricators() -> dict[str, object]:
    """Import every fabricator module and return the name -> function table."""
    from . import fab, fab_layout, fab_office, fab_pdf_images, fab_text_mail  # noqa: F401 - imported for registration

    return dict(fab.FABRICATORS)


def load_registry(extra_dirs: Optional[Iterable[str | Path]] = None) -> list[EdgeCase]:
    """All registry entries, sorted by id.

    Args:
        extra_dirs: Further directories with registry JSON files (an entry there may not reuse an id).

    Raises:
        ValueError: On a duplicate id.
    """
    cases: dict[str, EdgeCase] = {}
    for directory in [REGISTRY_DIR, *(Path(d) for d in extra_dirs or [])]:
        for path in sorted(Path(directory).glob("*.json")):
            data = RegistryFile.model_validate(json.loads(path.read_text(encoding="utf-8")))
            for case in data.cases:
                if case.id in cases:
                    raise ValueError(f"duplicate edge case id {case.id!r} in {path}")
                case.category = case.category or data.category
                cases[case.id] = case
    return [cases[key] for key in sorted(cases)]


def missing_modules(case: EdgeCase) -> list[str]:
    """Modules the entry needs that cannot be imported here."""
    missing = []
    for name in case.requires:
        try:
            importlib.import_module(name)
        except ImportError:
            missing.append(name)
    return missing


def validate_registry(cases: list[EdgeCase]) -> list[str]:
    """Static problems of the registry: unknown fabricators, entries without expectation or source."""
    fabricators = load_fabricators()
    problems: list[str] = []
    for case in cases:
        if case.fabricator is not None and case.fabricator not in fabricators:
            problems.append(f"{case.id}: unknown fabricator {case.fabricator!r}")
        if case.fabricator is not None and not case.expect:
            problems.append(f"{case.id}: a fabricated entry needs at least one expectation")
        if case.fabricator is None and not case.todo:
            problems.append(f"{case.id}: an entry without fabricator must say why (todo)")
        if not case.sources:
            problems.append(f"{case.id}: no source")
        for gap in case.known_gaps:
            if case.expect and gap.role not in case.expect:
                problems.append(f"{case.id}: known gap for role {gap.role!r} without an expectation")
    return problems


def coverage(cases: list[EdgeCase]) -> dict[str, dict[str, int]]:
    """Entries and fabricated entries per category."""
    out: dict[str, dict[str, int]] = {}
    for case in cases:
        row = out.setdefault(case.category, {"entries": 0, "fabricated": 0})
        row["entries"] += 1
        row["fabricated"] += int(case.fabricator is not None)
    return out
