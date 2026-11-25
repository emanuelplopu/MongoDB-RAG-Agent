"""``synth edge …`` commands: the edge-case registry, the edge corpus and its checks.

Examples::

    synth edge list
    synth edge build --run-name kanzlei_edge --output-root C:/RecallHub_Synthetic
    synth edge verify --run-name kanzlei_edge --output-root C:/RecallHub_Synthetic
    synth edge check-readers --run-name kanzlei_edge --output-root /corpus --jobs 4     (inside the worker image)
    synth edge check-db --run-name kanzlei_edge --database rag_synth_edge
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Optional

import typer
from rich.console import Console
from rich.table import Table

from ..config import SynthConfig, load_config

edge_app = typer.Typer(help="Edge-case registry: fabricated defective files with expected ingestion outcomes.",
                       no_args_is_help=True)
console = Console()

ConfigOpt = typer.Option(None, "--config", "-c", help="JSON config file(s), merged in order.")
SetOpt = typer.Option(None, "--set", "-s", help="Override: dotted.path=value.")
RunNameOpt = typer.Option(None, "--run-name", help="Shortcut for run.run_name.")
OutputOpt = typer.Option(None, "--output-root", help="Shortcut for run.output_root.")
OnlyOpt = typer.Option(None, "--only", help="Restrict to these registry entries (repeatable).")
RegistryOpt = typer.Option(None, "--registry-dir", help="Extra directory with registry JSON files (repeatable).")


def _cfg(config: Optional[list[Path]], sets: Optional[list[str]], run_name: Optional[str], output_root: Optional[str]) -> SynthConfig:
    overrides = list(sets or [])
    if run_name:
        overrides.append(f"run.run_name={run_name}")
    if output_root:
        overrides.append(f"run.output_root={json.dumps(output_root)}")
    return load_config([str(p) for p in config or []], overrides)


def _print(obj: Any) -> None:
    console.print_json(json.dumps(obj, ensure_ascii=False, default=str))


def _headline(report: dict[str, Any]) -> dict[str, Any]:
    return {k: report[k] for k in ("source", "tier", "files", "entries", "observed_outcomes", "gaps_by_fix") if k in report} | {
        "failed": [{k: f[k] for k in ("case", "role", "observed", "problems")} for f in report.get("failed", [])]}


@edge_app.command("list")
def list_cmd(
    category: Optional[str] = typer.Option(None, "--category", help="Only this category."),
    missing: bool = typer.Option(False, "--missing", help="Only entries without a fabricator."),
    as_json: bool = typer.Option(False, "--json", help="Print the entries as JSON instead of a table."),
    registry_dir: Optional[list[Path]] = RegistryOpt,
) -> None:
    """List the registry: every recorded issue, whether it is fabricated, and its sources."""
    from .registry import coverage, load_registry, validate_registry

    cases = load_registry(registry_dir)
    if as_json:
        rows = [{"id": c.id, "category": c.category, "fabricator": c.fabricator, "tiers": c.tiers if c.fabricator else [],
                 "intended_outcome": sorted({e.outcome[0] for e in c.expect.values()}), "sources": c.sources, "todo": c.todo}
                for c in cases if not (category and c.category != category) and not (missing and c.fabricator)]
        typer.echo(json.dumps(rows, ensure_ascii=False, indent=1))
        return
    table = Table("id", "category", "fabricator", "tiers", "intended outcome", "sources")
    for case in cases:
        if (category and case.category != category) or (missing and case.fabricator):
            continue
        outcome = ", ".join(sorted({e.outcome[0] for e in case.expect.values()})) if case.expect else ""
        table.add_row(case.id, case.category, case.fabricator or "-", ",".join(case.tiers) if case.fabricator else "",
                      outcome, "; ".join(case.sources)[:60])
    console.print(table)
    cov = coverage(cases)
    console.print(f"{len(cases)} entries, {sum(c['fabricated'] for c in cov.values())} fabricated")
    _print(cov)
    problems = validate_registry(cases)
    if problems:
        _print({"problems": problems})
        raise typer.Exit(code=1)


@edge_app.command("show")
def show_cmd(case_id: str, registry_dir: Optional[list[Path]] = RegistryOpt) -> None:
    """Show one registry entry as JSON."""
    from .registry import load_registry

    case = next((c for c in load_registry(registry_dir) if c.id == case_id), None)
    if case is None:
        raise typer.BadParameter(f"unknown entry {case_id}")
    console.print_json(case.model_dump_json())


@edge_app.command("build")
def build_cmd(
    config: Optional[list[Path]] = ConfigOpt, sets: Optional[list[str]] = SetOpt, run_name: Optional[str] = RunNameOpt,
    output_root: Optional[str] = OutputOpt,
    tier: str = typer.Option("smoke", "--tier", help="smoke, standard or scale."),
    matters: int = typer.Option(6, "--matters", help="Case files the documents are spread over."),
    only: Optional[list[str]] = OnlyOpt, registry_dir: Optional[list[Path]] = RegistryOpt,
) -> None:
    """Fabricate the registry entries of a tier into the run's corpus (no language model, no network)."""
    from .build import build_edge_corpus

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for noisy in ("fontTools", "PIL", "faker", "fpdf"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if tier not in ("smoke", "standard", "scale"):
        raise typer.BadParameter("tier must be smoke, standard or scale")
    report = build_edge_corpus(_cfg(config, sets, run_name, output_root), tier, matters=matters, only=only,  # type: ignore[arg-type]
                               registry_dirs=registry_dir)
    _print({k: v for k, v in report.items() if k != "skipped"})
    not_built = {k: v for k, v in report["skipped"].items() if not v.startswith(("no fabricator", "not in tier"))}
    if not_built:
        _print({"skipped": not_built})
    if report["defect_checks"]["failed"]:
        raise typer.Exit(code=1)


@edge_app.command("verify")
def verify_cmd(config: Optional[list[Path]] = ConfigOpt, sets: Optional[list[str]] = SetOpt, run_name: Optional[str] = RunNameOpt,
               output_root: Optional[str] = OutputOpt) -> None:
    """Re-check that every file of an existing edge corpus is present, unchanged and still defective."""
    from .build import verify_corpus

    report = verify_corpus(_cfg(config, sets, run_name, output_root).run.run_dir)
    _print(report)
    if not report["ok"]:
        raise typer.Exit(code=1)


@edge_app.command("check-readers")
def check_readers_cmd(
    config: Optional[list[Path]] = ConfigOpt, sets: Optional[list[str]] = SetOpt, run_name: Optional[str] = RunNameOpt,
    output_root: Optional[str] = OutputOpt, only: Optional[list[str]] = OnlyOpt,
    jobs: int = typer.Option(1, "--jobs", help="Reader processes in parallel."),
    name: str = typer.Option("readers", "--name", help="Report name: edge/check_<name>.json and .md."),
    update: bool = typer.Option(False, "--update", help="With --only: merge the result into the stored report of that name."),
    strict: bool = typer.Option(False, "--strict", help="Exit 1 when any file fails (known gaps do not count)."),
) -> None:
    """Run this checkout's file filter and readers on the edge corpus (no MongoDB, no embedder).

    Run it where the readers' tools are installed (Tesseract, antiword, Docling models): the worker image.
    """
    from .check import check_readers, merge_check, write_report

    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    run_dir = _cfg(config, sets, run_name, output_root).run.run_dir

    def progress(done: int, total: int, path: str) -> None:
        console.print(f"[{done}/{total}] {path.rsplit('/', 1)[-1]}", highlight=False)

    report = check_readers(run_dir, only=only, jobs=jobs, progress=progress)
    if update:
        report = merge_check(run_dir, name, report)
    json_path, md_path = write_report(run_dir, name, report)
    _print(_headline(report))
    console.print(f"wrote {json_path} and {md_path}")
    if strict and report["files"].get("fail"):
        raise typer.Exit(code=1)


@edge_app.command("rejudge")
def rejudge_cmd(
    config: Optional[list[Path]] = ConfigOpt, sets: Optional[list[str]] = SetOpt, run_name: Optional[str] = RunNameOpt,
    output_root: Optional[str] = OutputOpt,
    name: str = typer.Option(..., "--name", help="Report to judge again: edge/check_<name>.json."),
    strict: bool = typer.Option(False, "--strict", help="Exit 1 when any file fails (known gaps do not count)."),
) -> None:
    """Judge a stored check again with the current registry (after a gap was closed or an expectation corrected)."""
    from .check import rejudge, write_report

    run_dir = _cfg(config, sets, run_name, output_root).run.run_dir
    report = rejudge(run_dir, name)
    json_path, md_path = write_report(run_dir, name, report)
    _print(_headline(report))
    console.print(f"wrote {json_path} and {md_path}")
    if strict and report["files"].get("fail"):
        raise typer.Exit(code=1)


@edge_app.command("check-db")
def check_db_cmd(
    config: Optional[list[Path]] = ConfigOpt, sets: Optional[list[str]] = SetOpt, run_name: Optional[str] = RunNameOpt,
    output_root: Optional[str] = OutputOpt, only: Optional[list[str]] = OnlyOpt,
    mongo_uri: str = typer.Option("mongodb://localhost:11017/?directConnection=true", "--mongo-uri"),
    database: str = typer.Option(..., "--database", help="Database the edge corpus was ingested into."),
    job_id: Optional[str] = typer.Option(None, "--job-id", help="Only the records of this ingestion job."),
    name: str = typer.Option("database", "--name", help="Report name: edge/check_<name>.json and .md."),
    strict: bool = typer.Option(False, "--strict", help="Exit 1 when any file fails (known gaps do not count)."),
) -> None:
    """Compare a finished ingestion of the edge corpus with the expected outcomes (read-only on the database).

    Ingest with an incremental run into an empty database (``bench-ingest --incremental``): only incremental
    runs compare content hashes, so only they recognise copies.
    """
    from pymongo import MongoClient

    from .check import check_database, write_report

    run_dir = _cfg(config, sets, run_name, output_root).run.run_dir
    client: MongoClient = MongoClient(mongo_uri, serverSelectionTimeoutMS=8000)
    try:
        report = check_database(run_dir, client[database], job_id=job_id, only=only)
    finally:
        client.close()
    json_path, md_path = write_report(run_dir, name, report)
    _print(_headline(report) | {k: report[k] for k in ("documents_in_database", "chunks_in_database", "documents_not_in_manifest")})
    console.print(f"wrote {json_path} and {md_path}")
    if strict and report["files"].get("fail"):
        raise typer.Exit(code=1)
