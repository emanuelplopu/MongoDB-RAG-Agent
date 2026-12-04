"""Build the edge corpus: fabricate every registry entry of a tier into the firm's folder tree.

Output inside the run directory::

    corpus/<Kanzlei>/Akten/<Akt>/…      the fabricated files, next to any generated case files
    corpus/<Kanzlei>/Vorlagen|Archiv|…  firm-level folders
    edge/manifest.json                  every file with its expectation, probes and defect facts
    edge/build.json                     what was built, skipped and which defect checks failed
    edge/check_<name>.json|md           reports of the checks (see ``check``)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from .. import fsutil
from ..config import SynthConfig
from ..identities import IdentityFactory, _seed_int
from ..models import Firm
from ..text_utils import safe_filename
from .fab import FABRICATORS, FabContext, verify_defect
from .models import (
    EdgeCase,
    EdgeManifest,
    Expectation,
    FabricatedFile,
    ManifestFile,
    Tier,
)
from .registry import (
    coverage,
    load_fabricators,
    load_registry,
    missing_modules,
    validate_registry,
)
from .texts import Matter, TextFactory

logger = logging.getLogger(__name__)

EDGE_DIR = "edge"

#: Placement keys of registry entries -> folder below the firm folder. ``{matter}`` is the Akt folder.
PLACEMENTS: dict[str, str] = {
    "akten": "Akten/{matter}/04_Beweismittel",
    "akten:korrespondenz": "Akten/{matter}/01_Korrespondenz",
    "akten:schriftsatz": "Akten/{matter}/02_Schriftsätze",
    "akten:gericht": "Akten/{matter}/03_Gericht",
    "akten:beweis": "Akten/{matter}/04_Beweismittel",
    "akten:kosten": "Akten/{matter}/05_Kosten",
    "akten:intern": "Akten/{matter}/06_Intern",
    "akten:ablage": "Akten/{matter}/_Ablage",
    "akten:posteingang": "Akten/{matter}/Posteingang",
    "vorlagen": "Vorlagen/Muster",
    "archiv": "Archiv/Altakten 1994-2003",
    "literatur": "Literatur/Kommentare",
    "organisation": "Kanzleiorganisation",
}


def load_firm(cfg: SynthConfig) -> Firm:
    """The run's firm; created the same way the generator pipeline creates it."""
    from ..pipeline import Pipeline

    return Pipeline(cfg).firm()


def manifest_path(run_dir: Path) -> Path:
    """Where the edge manifest of a run lives."""
    return run_dir / EDGE_DIR / "manifest.json"


def load_manifest(run_dir: Path) -> EdgeManifest:
    """The edge manifest of a run.

    Raises:
        FileNotFoundError: If the run has no edge corpus yet.
    """
    path = manifest_path(run_dir)
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found; run 'edge build' first")
    return EdgeManifest.model_validate_json(path.read_text(encoding="utf-8"))


def _remove_previous(run_dir: Path, corpus_root: Path) -> int:
    """Delete the files of an earlier edge build (and the folders that become empty)."""
    path = manifest_path(run_dir)
    if not path.is_file():
        return 0
    removed = 0
    folders: set[Path] = set()
    for entry in EdgeManifest.model_validate_json(path.read_text(encoding="utf-8")).files:
        target = corpus_root / entry.path
        if fsutil.is_file(target):
            os.remove(fsutil.fs(target))
            removed += 1
            folders.add(target.parent)
    for folder in sorted(folders, key=lambda p: -len(p.parts)):
        current = folder
        while current != corpus_root and fsutil.is_dir(current) and not os.listdir(fsutil.fs(current)):
            os.rmdir(fsutil.fs(current))
            current = current.parent
    return removed


def _expectation(case: EdgeCase, role: str) -> Expectation:
    if role in case.expect:
        return case.expect[role]
    if role == "control":
        return Expectation(outcome=["indexed"])
    raise ValueError(f"{case.id}: the registry entry has no expectation for role {role!r}")


def _fabricate(case: EdgeCase, ctx: FabContext) -> list[FabricatedFile]:
    """Run the entry's fabricator with ``SOURCE_DATE_EPOCH`` set.

    Font subsetting (fontTools, used for every PDF) stamps the current time into the embedded font
    unless that variable is set; with it, two builds of the same seed are byte-identical.
    """
    previous = os.environ.get("SOURCE_DATE_EPOCH")
    os.environ["SOURCE_DATE_EPOCH"] = "946684800"
    try:
        return FABRICATORS[case.fabricator or ""](ctx)
    finally:
        if previous is None:
            os.environ.pop("SOURCE_DATE_EPOCH", None)
        else:
            os.environ["SOURCE_DATE_EPOCH"] = previous


def _folder(firm_folder: Path, placement: str, matter: Matter, subfolder: Optional[str]) -> Path:
    if placement not in PLACEMENTS:
        raise ValueError(f"unknown placement {placement!r}; known: {sorted(PLACEMENTS)}")
    folder = firm_folder / PLACEMENTS[placement].format(matter=matter.folder_name)
    return folder / subfolder if subfolder else folder


def build_edge_corpus(
    cfg: SynthConfig,
    tier: Tier = "smoke",
    *,
    matters: int = 6,
    only: Optional[Iterable[str]] = None,
    registry_dirs: Optional[Iterable[str | Path]] = None,
) -> dict[str, Any]:
    """Fabricate the registry entries of ``tier`` into the run's corpus.

    Args:
        cfg: Run configuration (run directory, random seed, PDF and scan settings).
        tier: Which entries to build; an entry lists the tiers it belongs to.
        matters: Number of code-made case files the documents are spread over.
        only: Restrict the build to these entry ids.
        registry_dirs: Extra directories with registry files.

    Returns:
        The build report (also written to ``reports/edge_build.json``).

    Raises:
        ValueError: If the registry itself is inconsistent.
    """
    load_fabricators()
    cases = load_registry(registry_dirs)
    problems = validate_registry(cases)
    if problems:
        raise ValueError("edge-case registry is inconsistent:\n  " + "\n  ".join(problems))
    wanted = set(only) if only else None
    unknown = (wanted or set()) - {c.id for c in cases}
    if unknown:
        raise ValueError(f"unknown edge case ids: {sorted(unknown)}")

    run_dir = cfg.run.run_dir
    corpus_root = run_dir / "corpus"
    firm = load_firm(cfg)
    firm_folder = corpus_root / safe_filename(firm.name)
    removed = _remove_previous(run_dir, corpus_root)
    seed = cfg.corpus.random_seed
    identities = IdentityFactory(seed, cfg.corpus.locale)
    for person in firm.staff:
        identities.used_names.add(person.name.lower())
        identities.used_surnames.add(person.name.split(" ")[-1].lower())
    texts = TextFactory(seed, firm, identities)
    matter_list = [texts.matter(i) for i in range(matters)]

    files: list[ManifestFile] = []
    retrieval: list[dict[str, Any]] = []
    built: list[str] = []
    skipped: dict[str, str] = {}
    defect_failures: list[dict[str, str]] = []
    collisions = 0
    for case in cases:
        if wanted is not None and case.id not in wanted:
            continue
        if tier not in case.tiers:
            skipped[case.id] = f"not in tier {tier}"
            continue
        if case.fabricator is None:
            skipped[case.id] = f"no fabricator: {case.todo}"
            continue
        missing = missing_modules(case)
        if missing:
            skipped[case.id] = f"missing modules: {', '.join(missing)}"
            continue
        matter = matter_list[_seed_int(seed, "matter-of", case.id) % len(matter_list)]
        ctx = FabContext(case=case, seed=seed, rng=random.Random(_seed_int(seed, "edge", case.id)), texts=texts, matter=matter,
                         firm=firm, pdf_cfg=cfg.corpus.pdf, scan_cfg=cfg.corpus.scan)
        produced: list[FabricatedFile] = _fabricate(case, ctx)
        groups: dict[str, set[str]] = {}
        for item in produced:
            folder = _folder(firm_folder, item.placement or case.placement, matter, item.subfolder)
            target = folder / item.name
            attempt = 1
            while fsutil.is_file(target):  # another entry wrote the same name here
                attempt += 1
                collisions += 1
                target = folder / f"Teil {attempt}" / item.name
            fsutil.write_bytes(target, item.data)
            if item.mtime_iso:
                stamp = datetime.fromisoformat(item.mtime_iso).replace(hour=9 + len(files) % 9, minute=len(files) % 60)
                fsutil.utime(target, stamp.timestamp())
            rel = target.relative_to(corpus_root).as_posix()
            source = target.relative_to(firm_folder).as_posix()
            digest = hashlib.sha256(item.data).hexdigest()
            ok, problem = verify_defect(item.data, rel, item.facts)
            if "min_path_length" in item.facts and len(source) < item.facts["min_path_length"]:
                ok, problem = False, f"path has {len(source)} characters, expected at least {item.facts['min_path_length']}"
            if "exact_name" in item.facts and item.facts["exact_name"] not in os.listdir(fsutil.fs(target.parent)):
                ok, problem = False, "the file system changed the name"
            if "copy_group" in item.facts:
                groups.setdefault(item.facts["copy_group"], set()).add(digest)
            if ok is False:
                defect_failures.append({"case": case.id, "path": rel, "problem": problem})
            queries = item.facts.get("queries", [])
            for query in queries:
                retrieval.append({"case_id": case.id, "expected_source": source, **query})
            facts = {k: v for k, v in item.facts.items() if k != "queries"}
            files.append(ManifestFile(
                path=rel, source=source, case_id=case.id, role=item.role, fabricator=case.fabricator, size=len(item.data),
                sha256=digest, probes=item.probes, optional_probes=item.optional_probes, expect=_expectation(case, item.role),
                known_gaps=[g for g in case.known_gaps if g.role == item.role], facts=facts,
                defect_verified=ok, defect_problem=problem,
            ))
        for name, digests in groups.items():
            if len(digests) != 1:
                defect_failures.append({"case": case.id, "path": f"copy group {name}", "problem": "copies differ"})
        for probe in case.retrieval:
            match = next((f for f in files if f.case_id == case.id and f.role == probe.role), None)
            if match:
                retrieval.append({"case_id": case.id, "expected_source": match.source, "query": probe.query, "kind": probe.kind,
                                  "note": probe.note})
        built.append(case.id)

    manifest = EdgeManifest(tier=tier, seed=seed, firm=firm.name, firm_folder=firm_folder.relative_to(corpus_root).as_posix(),
                            created=datetime.now(timezone.utc).isoformat(timespec="seconds"), files=files, cases_built=built,
                            cases_skipped=skipped, retrieval=retrieval)
    out = manifest_path(run_dir)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(manifest.model_dump_json(indent=1), encoding="utf-8")
    report = {
        "tier": tier,
        "run_dir": str(run_dir.resolve()),
        "firm_folder": str(firm_folder.resolve()),
        "registry_entries": len(cases),
        "built_entries": len(built),
        "files": len(files),
        "bytes": sum(f.size for f in files),
        "removed_from_previous_build": removed,
        "name_collisions": collisions,
        "skipped": skipped,
        "defect_checks": {"verified": sum(1 for f in files if f.defect_verified), "failed": defect_failures,
                          "without_check": sum(1 for f in files if f.defect_verified is None)},
        "coverage_by_category": coverage(cases),
        "retrieval_probes": len(retrieval),
    }
    report_path = run_dir / EDGE_DIR / "build.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return report


def expected_discovered(run_dir: Path) -> int:
    """How many edge files the pipeline's file filter should let through (0 without an edge corpus)."""
    path = manifest_path(run_dir)
    if not path.is_file():
        return 0
    manifest = EdgeManifest.model_validate_json(path.read_text(encoding="utf-8"))
    return sum(1 for f in manifest.files if f.expect.outcome[0] != "not_discovered")


def verify_corpus(run_dir: Path) -> dict[str, Any]:
    """Re-run the defect checks on the files of an existing edge corpus (they may have been copied or synced).

    Returns:
        Counts and the list of files that are missing, changed or no longer defective.
    """
    load_fabricators()
    manifest = load_manifest(run_dir)
    corpus_root = run_dir / "corpus"
    problems: list[dict[str, str]] = []
    for entry in manifest.files:
        target = corpus_root / entry.path
        if not fsutil.is_file(target):
            problems.append({"path": entry.path, "problem": "file is missing"})
            continue
        data = fsutil.read_bytes(target)
        if hashlib.sha256(data).hexdigest() != entry.sha256:
            problems.append({"path": entry.path, "problem": "content changed since the build"})
            continue
        ok, problem = verify_defect(data, entry.path, entry.facts)
        if ok is False:
            problems.append({"path": entry.path, "problem": problem})
    return {"files": len(manifest.files), "problems": problems, "ok": not problems}
