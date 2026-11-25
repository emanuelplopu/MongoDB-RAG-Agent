"""Compare what happened to the edge corpus with the manifest's expectations.

Two sources of observations:

``check_readers``
    Runs the pipeline's own file filter and reader on every file, without
    MongoDB, chunker or embedder. Fast, and enough for everything that goes
    wrong before chunking. It must run where the readers' tools exist
    (Tesseract, antiword, the Docling models): inside the worker image.

``check_database``
    Reads ``documents``, ``chunks``, ``ingestion_stats`` and
    ``failed_documents`` of a database the corpus was ingested into. This is
    the whole pipeline, including chunking, embedding and duplicate handling.

Both produce one :class:`Observation` per file; :func:`judge` turns them into
verdicts: ``pass`` (the intended behaviour), ``known_gap`` (wrong, but
expected from a build without a named fix) or ``fail``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .. import fsutil
from .build import EDGE_DIR, load_manifest
from .models import (
    OUTCOME_INDEXED,
    OUTCOME_NOT_DISCOVERED,
    EdgeManifest,
    Expectation,
    FileResult,
    ManifestFile,
    Observation,
)

logger = logging.getLogger(__name__)

_WS = re.compile(r"\s+")
_PLACEHOLDER = re.compile(r"^\[(Error|Skipped|Image|Audio|Video|Document|Empty email)\b[^\n]{0,1990}\]$")


def squash(text: str) -> str:
    """Text without any whitespace, NFC-normalised and case-folded (for probe matching)."""
    return _WS.sub("", unicodedata.normalize("NFC", text)).casefold()


def probe_recall(text: str, probes: Iterable[str]) -> tuple[Optional[float], list[str]]:
    """Share of ``probes`` found in ``text`` and the ones that are missing.

    Matching ignores whitespace and case, so a value split over two lines or chunks still counts.
    """
    probes = list(probes)
    if not probes:
        return None, []
    haystack = squash(text)
    missing = [p for p in probes if squash(p) not in haystack]
    return round(1 - len(missing) / len(probes), 3), missing


def _sample(text: str, limit: int = 160) -> str:
    """The first characters of a text on one line, for reading a report."""
    return " ".join((text or "").replace("<!-- image -->", "").split())[:limit]


def is_placeholder(text: str) -> bool:
    """Whether ``text`` is one of the readers' bracketed placeholders rather than content."""
    return bool(_PLACEHOLDER.match(text.strip()))


def _flag_equal(observed: Any, wanted: Any) -> bool:
    if wanted is None or isinstance(wanted, bool):
        return bool(observed) == bool(wanted)
    return observed == wanted


def _dotted(document: dict[str, Any], path: str) -> Any:
    value: Any = document
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _target_problems(entry: ManifestFile, obs: Observation, *, grouped_ok: bool = False) -> list[str]:
    """Why the observation is not the intended behaviour (empty = it is)."""
    expect = entry.expect
    problems: list[str] = []
    if obs.outcome not in expect.outcome and not grouped_ok:
        problems.append(f"outcome {obs.outcome}, expected {' or '.join(expect.outcome)}")
    if obs.outcome == OUTCOME_INDEXED:
        if obs.chunks < expect.min_chunks:
            problems.append(f"{obs.chunks} chunks, expected at least {expect.min_chunks}")
        if obs.probe_recall is not None and obs.probe_recall < expect.min_probe_recall:
            problems.append(f"probe recall {obs.probe_recall}, expected at least {expect.min_probe_recall}; missing {obs.missing_probes}")
        if expect.forbid_placeholder and obs.placeholder:
            problems.append("a reader placeholder was stored as text")
        if obs.forbidden_found:
            problems.append(f"stored text contains {obs.forbidden_found}")
        for field, wanted in expect.document_flags.items():
            if obs.document and not _flag_equal(_dotted(obs.document, field), wanted):
                problems.append(f"document.{field} is {_dotted(obs.document, field)!r}, expected {wanted!r}")
    for field, wanted in expect.stats_flags.items():
        if obs.stats and not _flag_equal(obs.stats.get(field), wanted):
            problems.append(f"ingestion_stats.{field} is {obs.stats.get(field)!r}, expected {wanted!r}")
    if expect.max_seconds is not None and obs.seconds is not None and obs.seconds > expect.max_seconds:
        problems.append(f"took {obs.seconds:.0f} s, budget {expect.max_seconds:.0f} s")
    if expect.error_contains and obs.outcome != OUTCOME_INDEXED and obs.outcome in expect.outcome:
        if expect.error_contains.lower() not in obs.error_message.lower():
            problems.append(f"error message does not name {expect.error_contains!r}: {obs.error_message[:120]!r}")
    return problems


def _matching_gap(entry: ManifestFile, obs: Observation) -> Optional[str]:
    for gap in entry.known_gaps:
        if obs.outcome not in gap.outcome:
            continue
        if obs.outcome == OUTCOME_INDEXED and gap.min_probe_recall is not None and obs.probe_recall is not None \
                and obs.probe_recall < gap.min_probe_recall:
            continue
        return gap.fixed_by
    return None


def current_expectations(manifest: EdgeManifest, registry_dirs: Optional[Iterable[str | Path]] = None) -> EdgeManifest:
    """The manifest with expectations and known gaps taken from the registry of this checkout.

    The manifest freezes what was expected when the corpus was built. The registry moves on: a
    fix is merged and its known gap is deleted, a new finding gets an entry. A check therefore
    judges by the registry it runs with; files of entries the registry no longer has keep the
    expectation they were built with.
    """
    from .registry import load_registry

    cases = {c.id: c for c in load_registry(registry_dirs)}
    files = []
    for entry in manifest.files:
        case = cases.get(entry.case_id)
        if case is None:
            files.append(entry)
            continue
        expect = case.expect.get(entry.role) or (Expectation(outcome=["indexed"]) if entry.role == "control" else entry.expect)
        files.append(entry.model_copy(update={"expect": expect, "known_gaps": [g for g in case.known_gaps if g.role == entry.role]}))
    return manifest.model_copy(update={"files": files})


def rejudge(run_dir: Path, name: str) -> dict[str, Any]:
    """Judge the stored observations of ``edge/check_<name>.json`` again with the current registry.

    Nothing is read or ingested again, so this is how a registry change (a closed gap, a corrected
    expectation) is applied to an earlier check.

    Raises:
        FileNotFoundError: If that check has not been run.
    """
    path = run_dir / EDGE_DIR / f"check_{name}.json"
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found")
    stored = json.loads(path.read_text(encoding="utf-8"))
    observations = {r["path"]: Observation.model_validate(r["observed"]) for r in stored["results"] if r["verdict"] != "not_checked"}
    manifest = current_expectations(load_manifest(run_dir))
    subset = manifest.model_copy(update={"files": [f for f in manifest.files if f.path in observations]})
    for entry in subset.files:  # the forbidden strings may have changed with the expectation
        obs = observations[entry.path]
        if obs.outcome == OUTCOME_INDEXED and obs.forbidden_found:
            obs.forbidden_found = [s for s in obs.forbidden_found if s in entry.expect.forbid_text]
    keep = {k: stored[k] for k in ("read_files", "documents_in_database", "chunks_in_database", "documents_not_in_manifest",
                                   "documents_not_in_manifest_examples") if k in stored}
    report = summarize(subset, judge(subset, observations), source=stored["source"], extra=keep | {"first_checked": stored.get(
        "first_checked", stored["checked"])})
    return report


def merge_check(run_dir: Path, name: str, partial: dict[str, Any]) -> dict[str, Any]:
    """Put the observations of a partial check (``--only``) into the stored check ``name`` and judge the whole again.

    Used to re-check the entries that changed without reading every file again. Without a stored
    check the partial report is returned unchanged.
    """
    path = run_dir / EDGE_DIR / f"check_{name}.json"
    if not path.is_file():
        return partial
    stored = json.loads(path.read_text(encoding="utf-8"))
    observations = {r["path"]: Observation.model_validate(r["observed"]) for r in stored["results"] if r["verdict"] != "not_checked"}
    observations.update({r["path"]: Observation.model_validate(r["observed"]) for r in partial["results"]
                         if r["verdict"] != "not_checked"})
    manifest = current_expectations(load_manifest(run_dir))
    subset = manifest.model_copy(update={"files": [f for f in manifest.files if f.path in observations]})
    keep = {k: stored[k] for k in ("read_files",) if k in stored}
    return summarize(subset, judge(subset, observations), source=stored["source"],
                     extra=keep | {"first_checked": stored.get("first_checked", stored["checked"])})


def judge(manifest: EdgeManifest, observations: dict[str, Observation]) -> list[FileResult]:
    """Verdict per manifest file.

    Args:
        manifest: The edge manifest.
        observations: Observation by manifest path; files without one are ``not_checked``.
    """
    groups: dict[tuple[str, str], list[ManifestFile]] = defaultdict(list)
    for entry in manifest.files:
        if entry.expect.group:
            groups[(entry.case_id, entry.role)].append(entry)
    group_ok: dict[tuple[str, str], bool] = {}
    for key, members in groups.items():
        outcomes = [observations[m.path].outcome for m in members if m.path in observations]
        group_ok[key] = len(outcomes) == len(members) and outcomes.count(OUTCOME_INDEXED) == 1 \
            and outcomes.count("duplicate") == len(members) - 1

    results: list[FileResult] = []
    for entry in manifest.files:
        obs = observations.get(entry.path)
        if obs is None:
            results.append(FileResult(path=entry.path, case_id=entry.case_id, role=entry.role, verdict="not_checked",
                                      expected=entry.expect.outcome, observed=Observation(outcome="not_checked")))
            continue
        key = (entry.case_id, entry.role)
        problems = _target_problems(entry, obs, grouped_ok=group_ok.get(key, False))
        if entry.expect.group and not group_ok[key]:
            problems.insert(0, "the copies were not reduced to one indexed file")
        if not problems:
            verdict, fixed_by = "pass", ""
        else:
            fixed_by = _matching_gap(entry, obs) or ""
            verdict = "known_gap" if fixed_by else "fail"
        results.append(FileResult(path=entry.path, case_id=entry.case_id, role=entry.role, verdict=verdict,
                                  expected=entry.expect.outcome, observed=obs, problems=problems, gap_fixed_by=fixed_by))
    return results


def summarize(manifest: EdgeManifest, results: list[FileResult], *, source: str, extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """The check report: counts, verdict per registry entry, and every file that is not a pass."""
    by_case: dict[str, list[FileResult]] = defaultdict(list)
    for r in results:
        by_case[r.case_id].append(r)
    rank = {"fail": 0, "known_gap": 1, "not_checked": 2, "pass": 3}
    case_verdicts = {case: min((r.verdict for r in rs), key=lambda v: rank[v]) for case, rs in by_case.items()}
    optional = [(r.path, r.observed.optional_probes_found, len(f.optional_probes))
                for r, f in zip(results, manifest.files) if f.optional_probes and r.observed.optional_probes_found is not None]
    return {
        "source": source,
        "checked": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tier": manifest.tier,
        "files": dict(Counter(r.verdict for r in results)),
        "entries": dict(Counter(case_verdicts.values())),
        "observed_outcomes": dict(Counter(r.observed.outcome for r in results)),
        "gaps_by_fix": dict(Counter(r.gap_fixed_by for r in results if r.verdict == "known_gap")),
        "failed": [{"case": r.case_id, "role": r.role, "path": r.path, "observed": r.observed.outcome, "problems": r.problems,
                    "error": r.observed.error_message[:300]} for r in results if r.verdict == "fail"],
        "known_gaps": [{"case": r.case_id, "role": r.role, "observed": r.observed.outcome, "fixed_by": r.gap_fixed_by,
                        "problems": r.problems} for r in results if r.verdict == "known_gap"],
        "optional_probes": [{"path": p, "found": found, "of": total} for p, found, total in optional],
        "slowest": sorted(({"path": r.path, "seconds": round(r.observed.seconds, 1)} for r in results if r.observed.seconds),
                          key=lambda x: -x["seconds"])[:10],
        **(extra or {}),
        "results": [r.model_dump() for r in results],
    }


def write_report(run_dir: Path, name: str, report: dict[str, Any]) -> tuple[Path, Path]:
    """Write ``edge/check_<name>.json`` and a Markdown summary next to it."""
    out = run_dir / EDGE_DIR
    out.mkdir(parents=True, exist_ok=True)
    json_path, md_path = out / f"check_{name}.json", out / f"check_{name}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    lines = [f"# Edge corpus check: {report['source']}", "",
             f"Checked {report['checked']}, tier {report['tier']}.", "",
             "| | pass | known gap | fail | not checked |", "|---|---|---|---|---|"]
    for label, key in (("Files", "files"), ("Registry entries", "entries")):
        c = report[key]
        lines.append(f"| {label} | {c.get('pass', 0)} | {c.get('known_gap', 0)} | {c.get('fail', 0)} | {c.get('not_checked', 0)} |")
    lines += ["", "## Failed", ""]
    if report["failed"]:
        lines += ["| Entry | Role | Observed | Problem |", "|---|---|---|---|"]
        lines += [f"| {f['case']} | {f['role']} | {f['observed']} | {'; '.join(f['problems'])[:300].replace('|', '/')} |" for f in report["failed"]]
    else:
        lines.append("None.")
    lines += ["", "## Known gaps (wrong, but expected from this build)", ""]
    if report["known_gaps"]:
        lines += ["| Entry | Role | Observed | Closed by |", "|---|---|---|---|"]
        lines += [f"| {g['case']} | {g['role']} | {g['observed']} | {g['fixed_by']} |" for g in report["known_gaps"]]
    else:
        lines.append("None.")
    if report["optional_probes"]:
        lines += ["", "## Optional values (reported, not judged)", "", "| File | Found |", "|---|---|"]
        lines += [f"| {o['path'].rsplit('/', 1)[-1]} | {o['found']} of {o['of']} |" for o in report["optional_probes"]]
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, md_path


# ─── reader-level check ──────────────────────────────────────────────────────


def _tiny_image_reason(ingest: Any, path: str) -> Optional[str]:
    """Why the build's image policy would skip the file unread; None when it has no such policy."""
    reason_fn = getattr(ingest, "tiny_image_reason", None)
    is_raster = getattr(ingest, "is_raster_image_file", None)
    resolve = getattr(ingest, "resolve_image_policy", None)
    if not (reason_fn and is_raster and resolve):
        return None
    try:
        policy = resolve()
        if getattr(policy, "active", False) and is_raster(path):
            return reason_fn(path, os.path.getsize(path), policy)
    except Exception as exc:  # noqa: BLE001 - a policy that cannot be evaluated skips nothing
        logger.debug("tiny-image policy not evaluated for %s: %s", path, exc)
    return None


def _read_one(path: str) -> dict[str, Any]:
    """Run the pipeline's reader on one file and name the outcome the ingestion loop would record.

    The loop's rules are applied with the helpers of the checkout under test, where it has them:
    a password-protected file is ``encrypted`` once ``placeholder_error_type`` exists, a file
    without text is ``image_no_text`` or ``empty_file`` once ``no_text_kind`` exists, and an
    image below the image policy is ``tiny_image`` once that policy exists. Older checkouts
    record ``error`` and ``no_chunks`` for the same files. (Worker function; importable for
    process pools.)
    """
    from src.ingestion import ingest, placeholders

    started = time.monotonic()
    tiny = _tiny_image_reason(ingest, path)
    if tiny:
        return {"outcome": getattr(ingest, "TINY_IMAGE", "tiny_image"), "error": tiny, "seconds": time.monotonic() - started}
    try:
        pipeline = ingest.DocumentIngestionPipeline.__new__(ingest.DocumentIngestionPipeline)
        text, _document = pipeline._read_document(path)
    except Exception as exc:  # noqa: BLE001 - every failure is an observation
        return {"outcome": "error", "error": f"{type(exc).__name__}: {exc}"[:500], "seconds": time.monotonic() - started}
    seconds = time.monotonic() - started
    text = text or ""
    kind = placeholders.placeholder_kind(text)
    body = text.replace("<!-- image -->", "").strip()
    if kind == "error":
        error_type = getattr(placeholders, "placeholder_error_type", None)
        return {"outcome": error_type(text) if error_type else "error", "error": text.strip()[:500], "seconds": seconds}
    if kind == "empty" or not body:
        outcome = "no_chunks"
        no_text_kind = getattr(placeholders, "no_text_kind", None)
        if no_text_kind is not None:
            no_text = no_text_kind(text) or ("empty" if not body else None)
            outcome = {"image": "image_no_text", "empty": "empty_file"}.get(no_text or "", "no_chunks")
        if path.lower().endswith(".pdf"):
            try:
                if ingest.is_image_only_pdf(path)[0]:
                    outcome = "image_only_pdf"
            except Exception:  # noqa: BLE001, S110 - an unreadable PDF keeps the outcome above
                pass
        return {"outcome": outcome, "error": text.strip()[:300], "seconds": seconds}
    return {"outcome": OUTCOME_INDEXED, "text": text, "seconds": seconds}


def check_readers(run_dir: Path, *, only: Optional[Iterable[str]] = None, jobs: int = 1,
                  progress: Optional[Callable[[int, int, str], None]] = None) -> dict[str, Any]:
    """Run the file filter and the readers of this checkout on the edge corpus.

    Chunking, embedding and storage are not exercised: a file counts as indexed when its reader returns
    text that is not a placeholder. Copies are judged by content hash, as an incremental run would.

    Args:
        run_dir: Run directory holding ``corpus/`` and ``manifest/edge.json``.
        only: Restrict the check to these registry entries.
        jobs: Reader processes to run in parallel.
        progress: Called with ``(done, total, path)`` after each file.

    Returns:
        The report (see :func:`summarize`).
    """
    from src.ingestion import ingest

    manifest = current_expectations(load_manifest(run_dir))
    corpus_root = run_dir / "corpus"
    wanted = set(only) if only else None
    entries = [e for e in manifest.files if wanted is None or e.case_id in wanted]
    supported = ingest.SUPPORTED_INGESTION_EXTENSIONS
    media = set(ingest.AUDIO_EXTENSIONS) | set(ingest.VIDEO_EXTENSIONS)
    observations: dict[str, Observation] = {}
    to_read: list[ManifestFile] = []
    first_with_hash: dict[str, str] = {}
    copies: list[tuple[ManifestFile, str]] = []
    for entry in sorted(entries, key=lambda e: e.path):
        name = entry.path.rsplit("/", 1)[-1]
        ext = os.path.splitext(name)[1].lower()
        if ingest.is_sidecar_file(name) or ext not in supported:
            observations[entry.path] = Observation(outcome=OUTCOME_NOT_DISCOVERED)
        elif ext in media:
            observations[entry.path] = Observation(outcome="media_deferred")
        elif entry.sha256 in first_with_hash:
            copies.append((entry, first_with_hash[entry.sha256]))
        else:
            first_with_hash[entry.sha256] = entry.path
            to_read.append(entry)

    def record(entry: ManifestFile, raw: dict[str, Any]) -> None:
        text = raw.get("text", "")
        recall, missing = probe_recall(text, entry.probes) if raw["outcome"] == OUTCOME_INDEXED else (None, [])
        optional_found = None
        if raw["outcome"] == OUTCOME_INDEXED and entry.optional_probes:
            optional_found = len(entry.optional_probes) - len(probe_recall(text, entry.optional_probes)[1])
        observations[entry.path] = Observation(
            outcome=raw["outcome"], chunks=1 if raw["outcome"] == OUTCOME_INDEXED else 0, probe_recall=recall,
            text_chars=len(text) if text else None, text_sample=_sample(text),
            missing_probes=missing, optional_probes_found=optional_found, placeholder=is_placeholder(text) if text else False,
            forbidden_found=[s for s in entry.expect.forbid_text if s in text], seconds=round(raw["seconds"], 2),
            error_message=raw.get("error", ""),
        )

    def read_all(batch: list[ManifestFile], offset: int, total: int) -> None:
        paths = [fsutil.fs(corpus_root / e.path) for e in batch]
        if jobs > 1 and len(batch) > 1:
            from concurrent.futures import ProcessPoolExecutor

            with ProcessPoolExecutor(max_workers=jobs) as pool:
                raws = pool.map(_read_one, paths)
                for index, (entry, raw) in enumerate(zip(batch, raws), start=1):
                    record(entry, raw)
                    if progress:
                        progress(offset + index, total, entry.path)
        else:
            for index, (entry, path) in enumerate(zip(batch, paths), start=1):
                record(entry, _read_one(path))
                if progress:
                    progress(offset + index, total, entry.path)

    read_all(to_read, 0, len(to_read) + len(copies))
    # A copy is skipped only when its original was stored; otherwise the pipeline converts the copy itself
    # (the same bytes under another extension go through another reader).
    unread_copies: list[ManifestFile] = []
    for entry, original in copies:
        if observations[original].outcome == OUTCOME_INDEXED:
            observations[entry.path] = Observation(outcome="duplicate", error_message=f"Duplicate of: {original}")
        else:
            unread_copies.append(entry)
    read_all(unread_copies, len(to_read), len(to_read) + len(unread_copies))
    to_read = to_read + unread_copies
    subset = manifest.model_copy(update={"files": entries})
    results = judge(subset, observations)
    return summarize(subset, results, source="readers of this checkout (no chunking, embedding or storage)",
                     extra={"read_files": len(to_read)})


# ─── database-level check ────────────────────────────────────────────────────


def _norm(path: str) -> str:
    return unicodedata.normalize("NFC", path.replace("\\", "/"))


class _PathIndex:
    """Find the record of a manifest file among stored paths of unknown prefix."""

    def __init__(self, records: Iterable[tuple[str, dict[str, Any]]]) -> None:
        self.by_name: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for path, record in records:
            norm = _norm(path)
            self.by_name[norm.rsplit("/", 1)[-1]].append((norm, record))

    def find(self, source: str, corpus_path: str) -> list[dict[str, Any]]:
        source, corpus_path = _norm(source), _norm(corpus_path)
        hits = []
        for stored, record in self.by_name.get(source.rsplit("/", 1)[-1], []):
            if stored == source or stored == corpus_path or stored.endswith("/" + source):
                hits.append(record)
        return hits


def check_database(run_dir: Path, db: Any, *, job_id: Optional[str] = None, only: Optional[Iterable[str]] = None) -> dict[str, Any]:
    """Compare a finished ingestion of the edge corpus with the manifest.

    Args:
        run_dir: Run directory holding ``manifest/edge.json``.
        db: A ``pymongo`` database the corpus was ingested into.
        job_id: Restrict ``ingestion_stats`` and ``failed_documents`` to this job.
        only: Restrict the check to these registry entries.

    Returns:
        The report (see :func:`summarize`).
    """
    manifest = current_expectations(load_manifest(run_dir))
    wanted = set(only) if only else None
    entries = [e for e in manifest.files if wanted is None or e.case_id in wanted]
    job_filter = {"job_id": job_id} if job_id else {}
    documents = _PathIndex((d.get("source", ""), d) for d in db.documents.find(
        {}, {"source": 1, "title": 1, "content_hash": 1, "metadata": 1}))
    stats = _PathIndex((s.get("file_path", ""), s) for s in db.ingestion_stats.find(job_filter, {"_id": 0}))
    failures = _PathIndex((f.get("file_path", ""), f) for f in db.failed_documents.find(
        {**job_filter, "resolved": {"$ne": True}}, {"_id": 0}))
    observations: dict[str, Observation] = {}
    for entry in entries:
        docs = documents.find(entry.source, entry.path)
        stat = max(stats.find(entry.source, entry.path), key=lambda s: str(s.get("completed_at") or ""), default=None)
        failed = max(failures.find(entry.source, entry.path), key=lambda f: str(f.get("failed_at") or ""), default=None)
        seconds = (float(stat.get("processing_time_ms") or 0) / 1000) if stat else None
        stat_view = {k: v for k, v in (stat or {}).items() if k in (
            "error_type", "success", "chunks_created", "image_only_pdf", "ocr_fallback", "classification", "retry_count",
            "chunks_pending")}
        chunk_texts: list[str] = []
        doc_view: dict[str, Any] = {}
        if docs:
            doc = docs[0]
            chunk_texts = [c.get("content") or "" for c in db.chunks.find({"document_id": doc["_id"]}, {"content": 1})]
            doc_view = {"title": doc.get("title"), "source": doc.get("source"),
                        "metadata": {k: v for k, v in (doc.get("metadata") or {}).items()
                                     if k in ("chunks_count", "chunks_pending", "content_truncated", "content_bytes", "word_count")}}
            if len(docs) > 1:
                doc_view["stored_copies_of_this_path"] = len(docs)
        if docs and chunk_texts:
            text = "\n".join(chunk_texts)
            recall, missing = probe_recall(text, entry.probes)
            optional_found = (len(entry.optional_probes) - len(probe_recall(text, entry.optional_probes)[1])) if entry.optional_probes else None
            haystack = text + "\n" + str(doc_view.get("title") or "")
            observations[entry.path] = Observation(
                outcome=OUTCOME_INDEXED, chunks=len(chunk_texts), probe_recall=recall, missing_probes=missing,
                text_chars=len(text), text_sample=_sample(text),
                optional_probes_found=optional_found, placeholder=any(is_placeholder(t) for t in chunk_texts),
                forbidden_found=[s for s in entry.expect.forbid_text if s in haystack], seconds=seconds, stats=stat_view, document=doc_view,
            )
            continue
        if stat and stat.get("error_type"):
            outcome, message = str(stat["error_type"]), str(stat.get("error_message") or "")
        elif failed:
            outcome, message = str(failed.get("error_type") or "error"), str(failed.get("error_message") or "")
        elif docs:
            outcome, message = "no_chunks", "a document is stored without chunks"
        elif stat and stat.get("success"):
            outcome, message = str(stat.get("classification") or "success_without_document"), "a success record without a document"
        else:
            outcome, message = OUTCOME_NOT_DISCOVERED, ""
        observations[entry.path] = Observation(outcome=outcome, seconds=seconds, error_message=message[:500], stats=stat_view,
                                               document=doc_view)
    subset = manifest.model_copy(update={"files": entries})
    results = judge(subset, observations)
    known = {_norm(e.source) for e in manifest.files}
    strangers = sorted(_norm(d.get("source", "")) for d in db.documents.find({}, {"source": 1})
                       if not any(_norm(d.get("source", "")).endswith(k) for k in known))
    return summarize(subset, results, source=f"database {db.name}" + (f", job {job_id}" if job_id else ""),
                     extra={"documents_in_database": db.documents.estimated_document_count(),
                            "chunks_in_database": db.chunks.estimated_document_count(),
                            "documents_not_in_manifest": len(strangers), "documents_not_in_manifest_examples": strangers[:10]})

