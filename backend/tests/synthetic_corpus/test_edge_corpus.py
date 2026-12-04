"""Edge-case registry: containers, fabricators, the build and the checks (no network, no language model)."""

from __future__ import annotations

import io
import json
import random
from pathlib import Path
from typing import Any, Optional

import pytest

from backend.evaluation.synthetic_corpus.config import SynthConfig, load_config
from backend.evaluation.synthetic_corpus.edge import check
from backend.evaluation.synthetic_corpus.edge.build import (
    build_edge_corpus,
    expected_discovered,
    load_manifest,
    verify_corpus,
)
from backend.evaluation.synthetic_corpus.edge.cfb import build_cfb
from backend.evaluation.synthetic_corpus.edge.fab_office import (
    biff5_workbook,
    rtf_bytes,
    word6_stream,
    word97_streams,
)
from backend.evaluation.synthetic_corpus.edge.fab_text_mail import (
    dos_text_bytes,
    msg_bytes,
)
from backend.evaluation.synthetic_corpus.edge.models import (
    EdgeManifest,
    Expectation,
    KnownGap,
    ManifestFile,
    Observation,
)
from backend.evaluation.synthetic_corpus.edge.registry import (
    load_fabricators,
    load_registry,
    validate_registry,
)

#: Entries whose fabricators need neither fonts nor page rendering (fast builds for most tests).
TEXT_ENTRIES = [
    "txt_utf8_control", "txt_cp1252", "txt_utf16", "rtf_letter", "wvb_text", "dos_text_cp437_pcl", "unsupported_extensions",
    "doc_named_rtf", "doc_unknown_binary", "media_deferred_backlog", "eml_plain_control", "legacy_text_mac_roman",
    "doc_word6_95_tiny_text_stream", "msg_outlook_control", "xls_legacy_binary",
]


def _cfg(root: Path, name: str = "edge") -> SynthConfig:
    return load_config(overrides=[f"run.output_root={json.dumps(str(root))}", f"run.run_name={name}"])


# ─── containers and encoders ─────────────────────────────────────────────────


def test_compound_file_round_trips_through_olefile() -> None:
    olefile = pytest.importorskip("olefile")
    rng = random.Random(7)
    streams = {
        "WordDocument": bytes(rng.randrange(256) for _ in range(5000)),  # regular sectors
        "1Table": b"x" * 100,  # mini stream
        "\x05SummaryInformation": b"y" * 300,
        "__attach_version1.0_#00000000/__substg1.0_37010102": bytes(rng.randrange(256) for _ in range(9000)),
        "__attach_version1.0_#00000000/__properties_version1.0": b"p" * 40,
        "__recip_version1.0_#00000000/__substg1.0_3001001F": "Anna".encode("utf-16-le"),
        "empty": b"",
    }
    streams.update({f"s{i:02d}": bytes([i]) * (i * 70 + 1) for i in range(13)})
    data = build_cfb(streams)
    assert olefile.isOleFile(io.BytesIO(data))
    ole = olefile.OleFileIO(io.BytesIO(data), raise_defects=olefile.DEFECT_INCORRECT)
    assert {"/".join(p) for p in ole.listdir(streams=True, storages=False)} == set(streams)
    for name, content in streams.items():
        assert ole.openstream(name.split("/")).read() == content, name


def test_compound_file_rejects_what_it_cannot_describe() -> None:
    with pytest.raises(ValueError, match="too large"):
        build_cfb({"big": b"\x00" * (8 * 1024 * 1024)})
    with pytest.raises(ValueError, match="too long"):
        build_cfb({"n" * 40: b"x"})


def test_word_streams_are_read_by_the_pipelines_word_reader(tmp_path: Path) -> None:
    pytest.importorskip("olefile")
    from src.ingestion.office_fallbacks import WordBinaryError, word_binary_text

    text = "Sehr geehrte Frau Mag. Huber,\nder Betrag von EUR 4.812,37 ist fällig.\nMit freundlichen Grüßen"
    word6 = tmp_path / "brief6.doc"
    word6.write_bytes(build_cfb({"WordDocument": word6_stream(text)}))
    assert word_binary_text(str(word6)) == text

    cut = text.index("\n") + 1
    word97 = tmp_path / "brief97.doc"
    word97.write_bytes(build_cfb(word97_streams([(text[:cut], False), (text[cut:], True)])))
    assert word_binary_text(str(word97)) == text

    locked = tmp_path / "geheim.doc"
    locked.write_bytes(build_cfb(word97_streams([("x" * 300, False)], encrypted=True)))
    with pytest.raises(WordBinaryError, match="encrypted"):
        word_binary_text(str(locked))


def test_dos_text_is_decoded_by_the_pipelines_decoder() -> None:
    from src.ingestion.ingest import legacy_dos_text, sniff_text_bytes

    raw = dos_text_bytes("Klage für Müller\nStraße 5, Kennzahl 4839 2761")
    assert b"\x1b" in raw and b"\xe1\x81\xe1" in raw  # printer escapes and a marked cp437 letter
    assert legacy_dos_text(raw) == "Klage für Müller\nStraße 5, Kennzahl 4839 2761"
    assert sniff_text_bytes(raw)[0] == "legacy"


def test_rtf_escapes_survive_striprtf() -> None:
    striprtf = pytest.importorskip("striprtf.striprtf")
    raw = rtf_bytes("Gebühr {netto} für Ärzte\nzweite Zeile")
    assert b"\\'fc" in raw and raw.isascii()
    assert striprtf.rtf_to_text(raw.decode("latin-1"), encoding="cp1252").strip() == "Gebühr {netto} für Ärzte\nzweite Zeile"


def test_excel5_workbook_is_read_by_xlrd(tmp_path: Path) -> None:
    pd = pytest.importorskip("pandas")
    pytest.importorskip("xlrd")
    path = tmp_path / "kosten.xls"
    path.write_bytes(build_cfb({"Book": biff5_workbook([("Kosten", [["Leistung", "Betrag"], ["Klage für Müller", 4812.37]]), ("Leer", [])])}))
    sheets = pd.read_excel(path, sheet_name=None, header=None, engine="xlrd")
    assert sheets["Kosten"].values.tolist() == [["Leistung", "Betrag"], ["Klage für Müller", 4812.37]]
    assert sheets["Leer"].empty


def test_outlook_message_is_read_by_extract_msg(tmp_path: Path) -> None:
    extract_msg = pytest.importorskip("extract_msg")
    from datetime import datetime, timezone

    path = tmp_path / "nachricht.msg"
    path.write_bytes(msg_bytes(subject="Frist Müller", sender=("Dr. Eva Kern", "e.kern@kanzlei.example"),
                               recipients=[("Josef Wagner", "wagner@example.at")], body="Die Frist endet am 12.03.2025.",
                               sent=datetime(2025, 3, 1, 9, 30, tzinfo=timezone.utc),
                               attachments=[("Klage.pdf", b"%PDF-1.4 test", "application/pdf")]))
    msg = extract_msg.Message(str(path))
    try:
        assert msg.subject == "Frist Müller"
        assert "Eva Kern" in msg.sender and "Josef Wagner" in msg.to
        assert msg.body.strip() == "Die Frist endet am 12.03.2025."
        assert [(a.longFilename, a.data) for a in msg.attachments] == [("Klage.pdf", b"%PDF-1.4 test")]
    finally:
        msg.close()


# ─── registry ────────────────────────────────────────────────────────────────


def test_registry_is_consistent() -> None:
    cases = load_registry()
    fabricators = load_fabricators()
    assert len(cases) >= 150 and len({c.id for c in cases}) == len(cases)
    assert validate_registry(cases) == []
    fabricated = [c for c in cases if c.fabricator]
    assert len(fabricated) >= 100 and all(c.fabricator in fabricators for c in fabricated)
    assert all(c.sources and c.defect for c in cases)
    assert not [c.id for c in cases if not c.fabricator and not c.todo]
    # every recorded outcome of an open fix is named as the target, with the build's present behaviour as a gap
    targets = {o for c in fabricated for e in c.expect.values() for o in e.outcome}
    assert {"indexed", "not_discovered", "duplicate", "image_only_pdf", "media_deferred", "error", "empty_file", "encrypted"} <= targets


def test_registry_rejects_a_duplicate_id(tmp_path: Path) -> None:
    extra = tmp_path / "more"
    extra.mkdir()
    (extra / "dup.json").write_text(json.dumps({"category": "x", "cases": [
        {"id": "rtf_letter", "title": "t", "defect": "d", "sources": ["s"], "todo": "later"}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate edge case id"):
        load_registry([extra])


# ─── build ───────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def smoke_run(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, Any]]:
    """The whole smoke tier, built once."""
    pytest.importorskip("fpdf")
    root = tmp_path_factory.mktemp("edge_smoke")
    report = build_edge_corpus(_cfg(root), "smoke")
    return root / "edge", report


def test_smoke_build_fabricates_every_entry_with_its_defect(smoke_run: tuple[Path, dict[str, Any]]) -> None:
    run_dir, report = smoke_run
    assert report["defect_checks"]["failed"] == []
    assert report["name_collisions"] == 0
    assert not {k: v for k, v in report["skipped"].items() if not v.startswith(("no fabricator", "not in tier"))}
    manifest = load_manifest(run_dir)
    assert len(manifest.files) == report["files"] >= 140
    assert set(manifest.cases_built) == {f.case_id for f in manifest.files}
    assert all((run_dir / "corpus" / f.path).is_file() or len(f.path) > 200 for f in manifest.files)
    assert verify_corpus(run_dir) == {"files": len(manifest.files), "problems": [], "ok": True}
    by_case = {f.case_id: f for f in manifest.files if f.role == "main"}
    assert by_case["office_owner_lock_file"].path.rsplit("/", 1)[-1].startswith("~$")
    assert by_case["office_owner_lock_file"].expect.outcome == ["not_discovered"]
    assert by_case["docx_backslash_member_names"].defect_verified is True
    assert by_case["pdf_image_only_scan"].expect.stats_flags == {"image_only_pdf": True}
    assert len(by_case["long_deep_path"].source) > 260
    assert expected_discovered(run_dir) == sum(1 for f in manifest.files if f.expect.outcome[0] != "not_discovered")


def test_smoke_build_spreads_documents_over_the_firm_tree(smoke_run: tuple[Path, dict[str, Any]]) -> None:
    run_dir, _ = smoke_run
    manifest = load_manifest(run_dir)
    top = {f.source.split("/", 1)[0] for f in manifest.files}
    assert top == {"Akten", "Archiv", "Kanzleiorganisation", "Literatur", "Vorlagen"}
    matters = {f.source.split("/")[1] for f in manifest.files if f.source.startswith("Akten/")}
    assert len(matters) == 6 and all(m.startswith("AKT-") for m in matters)
    copies = [f for f in manifest.files if f.case_id == "same_run_copies"]
    assert len(copies) == 3 and len({f.sha256 for f in copies}) == 1 and len({f.path.rsplit("/", 2)[-2] for f in copies}) == 3
    assert len(manifest.retrieval) >= 8 and {q["kind"] for q in manifest.retrieval} >= {"identifier", "exact", "negative", "question"}


def test_verify_notices_changed_and_missing_files(smoke_run: tuple[Path, dict[str, Any]], tmp_path: Path) -> None:
    import shutil

    run_dir, _ = smoke_run
    copy = tmp_path / "copy"
    shutil.copytree(run_dir, copy)
    manifest = load_manifest(copy)
    changed = next(f for f in manifest.files if f.case_id == "txt_utf8_control")
    missing = next(f for f in manifest.files if f.case_id == "rtf_letter")
    (copy / "corpus" / changed.path).write_text("anderer Inhalt", encoding="utf-8")
    (copy / "corpus" / missing.path).unlink()
    problems = {p["path"]: p["problem"] for p in verify_corpus(copy)["problems"]}
    assert problems == {changed.path: "content changed since the build", missing.path: "file is missing"}


def test_same_seed_gives_the_same_bytes(tmp_path: Path) -> None:
    pytest.importorskip("fpdf")
    only = ["docx_plain_control", "pdf_born_digital_control", "image_scan_jpg_control", "eml_attachments_not_opened",
            "xls_legacy_binary", "pptx_text_control", "mht_archive", "pdf_image_only_scan", "xlsx_wide_table_small"]
    hashes = []
    for name in ("a", "b"):
        build_edge_corpus(_cfg(tmp_path, name), "smoke", only=only)
        hashes.append({f.path: f.sha256 for f in load_manifest(tmp_path / name).files})
    assert hashes[0] == hashes[1] and len(hashes[0]) == len(only)


def test_a_rebuild_replaces_the_previous_files(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    first = build_edge_corpus(cfg, "smoke", only=["txt_utf8_control", "rtf_letter"])
    second = build_edge_corpus(cfg, "smoke", only=["txt_utf8_control"])
    assert (first["files"], second["files"], second["removed_from_previous_build"], second["name_collisions"]) == (2, 1, 2, 0)
    assert sum(1 for p in (tmp_path / "edge" / "corpus").rglob("*") if p.is_file()) == 1


def test_unknown_entry_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown edge case ids"):
        build_edge_corpus(_cfg(tmp_path), "smoke", only=["gibt_es_nicht"])


# ─── judging ─────────────────────────────────────────────────────────────────


def _file(path: str, expect: Expectation, *, case_id: str = "c", role: str = "main", probes: Optional[list[str]] = None,
          gaps: Optional[list[KnownGap]] = None) -> ManifestFile:
    return ManifestFile(path=path, source=path, case_id=case_id, role=role, fabricator="f", size=1, sha256="0" * 64,
                        probes=probes or [], expect=expect, known_gaps=gaps or [])


def _manifest(files: list[ManifestFile]) -> EdgeManifest:
    return EdgeManifest(tier="smoke", seed=1, firm="F", firm_folder="F", created="2026-11-20T00:00:00+00:00", files=files, cases_built=[])


def test_probe_matching_ignores_whitespace_case_and_unicode_form() -> None:
    import unicodedata

    text = "Kennzahl 4839\n2761, Betrag EUR 4.812,37; " + unicodedata.normalize("NFD", "GRÜẞEN")
    assert check.probe_recall(text, ["4839 2761", "4.812,37", "grüẞen"]) == (1.0, [])
    assert check.probe_recall(text, ["4839 2761", "9.999,99"]) == (0.5, ["9.999,99"])
    assert check.probe_recall(text, []) == (None, [])
    assert check.is_placeholder("[Error: Could not read file a.pdf (password-protected PDF)]")
    assert check.is_placeholder(" [Image: logo.png - OCR extracted minimal text]\n")
    assert not check.is_placeholder("[Entwurf] Sehr geehrte Damen und Herren")


def test_verdicts_pass_known_gap_and_fail() -> None:
    indexed = Expectation(outcome=["indexed"], stats_flags={"image_only_pdf": True}, forbid_text=["\\rtf1"], max_seconds=30)
    files = [
        _file("ok.pdf", indexed, probes=["11", "22"]),
        _file("lost.pdf", indexed, probes=["11", "22"]),
        _file("slow.pdf", indexed),
        _file("raw.rtf", indexed),
        _file("locked.docx", Expectation(outcome=["encrypted"]), gaps=[KnownGap(outcome=["error"], fixed_by="PR #44")]),
        _file("locked2.docx", Expectation(outcome=["encrypted"]), gaps=[KnownGap(outcome=["error"], fixed_by="PR #44")]),
        _file("mac.txt", Expectation(outcome=["indexed"]), probes=["a", "b", "c", "d"],
              gaps=[KnownGap(outcome=["indexed"], min_probe_recall=0.5, fixed_by="open (F39)")]),
        _file("mac2.txt", Expectation(outcome=["indexed"]), probes=["a", "b", "c", "d"],
              gaps=[KnownGap(outcome=["indexed"], min_probe_recall=0.5, fixed_by="open (F39)")]),
        _file("pw.pdf", Expectation(outcome=["error"], error_contains="password")),
        _file("pw2.pdf", Expectation(outcome=["error"], error_contains="password")),
        _file("unseen.pdf", indexed),
    ]
    stats = {"image_only_pdf": True}
    observed = {
        "ok.pdf": Observation(outcome="indexed", chunks=2, probe_recall=1.0, seconds=3, stats=stats),
        "lost.pdf": Observation(outcome="indexed", chunks=1, probe_recall=0.5, missing_probes=["22"], stats=stats),
        "slow.pdf": Observation(outcome="indexed", chunks=1, seconds=95, stats={"image_only_pdf": False}),
        "raw.rtf": Observation(outcome="indexed", chunks=1, forbidden_found=["\\rtf1"], stats=stats),
        "locked.docx": Observation(outcome="error", error_message="ConversionError"),
        "locked2.docx": Observation(outcome="no_chunks"),
        "mac.txt": Observation(outcome="indexed", chunks=1, probe_recall=0.5, missing_probes=["c", "d"]),
        "mac2.txt": Observation(outcome="indexed", chunks=1, probe_recall=0.25, missing_probes=["b", "c", "d"]),
        "pw.pdf": Observation(outcome="error", error_message="Could not read file x.pdf (password-protected PDF)"),
        "pw2.pdf": Observation(outcome="error", error_message="Could not read file x.pdf"),
    }
    results = {r.path: r for r in check.judge(_manifest(files), observed)}
    assert {p: r.verdict for p, r in results.items()} == {
        "ok.pdf": "pass", "lost.pdf": "fail", "slow.pdf": "fail", "raw.rtf": "fail", "locked.docx": "known_gap",
        "locked2.docx": "fail", "mac.txt": "known_gap", "mac2.txt": "fail", "pw.pdf": "pass", "pw2.pdf": "fail",
        "unseen.pdf": "not_checked",
    }
    assert results["locked.docx"].gap_fixed_by == "PR #44"
    assert any("budget 30" in p for p in results["slow.pdf"].problems) and any("image_only_pdf" in p for p in results["slow.pdf"].problems)
    report = check.summarize(_manifest(files), list(results.values()), source="test")
    assert report["files"] == {"pass": 2, "fail": 6, "known_gap": 2, "not_checked": 1}
    assert report["entries"] == {"fail": 1} and report["gaps_by_fix"] == {"PR #44": 1, "open (F39)": 1}


def test_copies_are_judged_as_a_group() -> None:
    expect = Expectation(outcome=["indexed", "duplicate"], group="one_indexed")
    gap = [KnownGap(role="copy", outcome=["indexed"], fixed_by="run mode")]
    files = [_file(f"{n}.pdf", expect, role="copy", gaps=gap) for n in "abc"]

    def verdicts(*outcomes: str) -> list[str]:
        observed = {f.path: Observation(outcome=o, chunks=1) for f, o in zip(files, outcomes)}
        return [r.verdict for r in check.judge(_manifest(files), observed)]

    assert verdicts("duplicate", "indexed", "duplicate") == ["pass", "pass", "pass"]
    assert verdicts("indexed", "indexed", "indexed") == ["known_gap", "known_gap", "known_gap"]
    assert verdicts("duplicate", "duplicate", "duplicate") == ["fail", "fail", "fail"]
    assert verdicts("indexed", "error", "duplicate") == ["known_gap", "fail", "fail"]


# ─── database check ──────────────────────────────────────────────────────────


class _Collection:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def find(self, query: Optional[dict[str, Any]] = None, projection: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
        def matches(row: dict[str, Any]) -> bool:
            for key, wanted in (query or {}).items():
                if isinstance(wanted, dict) and "$ne" in wanted:
                    if row.get(key) == wanted["$ne"]:
                        return False
                elif row.get(key) != wanted:
                    return False
            return True

        return [r for r in self.rows if matches(r)]

    def estimated_document_count(self) -> int:
        return len(self.rows)


class _Database:
    name = "rag_synth_edge_test"

    def __init__(self, **collections: list[dict[str, Any]]) -> None:
        for name in ("documents", "chunks", "ingestion_stats", "failed_documents"):
            setattr(self, name, _Collection(collections.get(name, [])))


def test_database_check_reads_outcomes_from_the_pipelines_collections(tmp_path: Path) -> None:
    only = ["txt_utf8_control", "rtf_letter", "doc_unknown_binary", "unsupported_extensions", "txt_utf16", "wvb_text"]
    build_edge_corpus(_cfg(tmp_path), "smoke", only=only)
    run_dir = tmp_path / "edge"
    manifest = load_manifest(run_dir)
    by_case = {f.case_id: f for f in manifest.files}
    txt, rtf, bad, utf16, wvb = (by_case[c] for c in ("txt_utf8_control", "rtf_letter", "doc_unknown_binary", "txt_utf16", "wvb_text"))
    mount = "/app/mounts/kanzlei/"
    db = _Database(
        documents=[
            {"_id": 1, "source": txt.source, "title": "Aktenvermerk", "metadata": {"chunks_count": 2}},
            {"_id": 2, "source": rtf.source, "title": "Brief", "metadata": {}},
            {"_id": 3, "source": utf16.source, "title": "x", "metadata": {}},
            {"_id": 4, "source": wvb.source, "title": "ohne Chunks", "metadata": {}},
            {"_id": 9, "source": "Akten/fremd/anderes.pdf", "title": "nicht aus dem Manifest", "metadata": {}},
        ],
        chunks=[
            {"document_id": 1, "content": f"Kennzahl {txt.probes[0][:4]}\n{txt.probes[0][5:]} Betrag"},
            {"document_id": 1, "content": " ".join(txt.probes[1:])},
            {"document_id": 2, "content": "{\\rtf1\\ansi " + " ".join(rtf.probes)},
            {"document_id": 3, "content": "S\x00e\x00h\x00r\x00"},
        ],
        ingestion_stats=[
            {"file_path": mount + txt.source, "processing_time_ms": 1500, "success": True, "error_type": None, "job_id": "j1"},
            {"file_path": mount + bad.source, "processing_time_ms": 20, "success": False, "error_type": "error", "job_id": "j1",
             "error_message": "Error: Could not read file x.doc (not a Word document and not text)"},
            {"file_path": mount + txt.source, "processing_time_ms": 9, "success": False, "error_type": "timeout", "job_id": "older"},
        ],
        failed_documents=[{"file_path": mount + bad.source, "error_type": "error", "job_id": "j1", "resolved": False}],
    )
    report = check.check_database(run_dir, db, job_id="j1")
    results = {(r["case_id"], r["role"]): r for r in report["results"]}
    assert results[("txt_utf8_control", "main")]["verdict"] == "pass"
    assert results[("txt_utf8_control", "main")]["observed"]["chunks"] == 2
    assert results[("txt_utf8_control", "main")]["observed"]["seconds"] == 1.5
    assert results[("rtf_letter", "main")]["verdict"] == "fail"  # raw markup was stored
    assert results[("doc_unknown_binary", "main")]["verdict"] == "pass"
    assert results[("txt_utf16", "main")]["verdict"] == "known_gap"
    assert results[("wvb_text", "main")]["observed"]["outcome"] == "no_chunks"  # a document without chunks
    assert {r["verdict"] for (case, _), r in results.items() if case == "unsupported_extensions"} == {"pass"}
    assert report["documents_not_in_manifest"] == 1 and report["documents_in_database"] == 5
    json_path, md_path = check.write_report(run_dir, "database", report)
    assert json_path.is_file() and "| rtf_letter | main | indexed |" in md_path.read_text(encoding="utf-8")


# ─── reader check and command line ───────────────────────────────────────────


def test_reader_check_runs_the_pipelines_readers(tmp_path: Path) -> None:
    pytest.importorskip("striprtf")
    pytest.importorskip("extract_msg")
    pytest.importorskip("xlrd")
    build_edge_corpus(_cfg(tmp_path), "smoke", only=[e for e in TEXT_ENTRIES if e != "doc_word6_95_tiny_text_stream"])
    seen: list[str] = []
    report = check.check_readers(tmp_path / "edge", progress=lambda done, total, path: seen.append(path))
    verdicts = {(r["case_id"], r["role"]): r["verdict"] for r in report["results"]}
    assert report["files"].get("fail", 0) == 0, report["failed"]
    assert verdicts[("txt_utf16", "main")] == "known_gap"  # stored with NULs
    assert verdicts[("legacy_text_mac_roman", "main")] == "known_gap"  # umlauts lost
    assert verdicts[("msg_outlook_control", "main")] == verdicts[("xls_legacy_binary", "main")] == "pass"
    assert report["observed_outcomes"]["not_discovered"] == 10 and report["observed_outcomes"]["media_deferred"] == 3
    assert len(seen) == report["read_files"]

    # a stored check is judged again with the current registry, and a partial check merges into it
    run_dir = tmp_path / "edge"
    check.write_report(run_dir, "readers", report)
    assert check.rejudge(run_dir, "readers")["files"] == report["files"]
    partial = check.check_readers(run_dir, only=["txt_utf16"])
    assert partial["files"] == {"known_gap": 1}
    merged = check.merge_check(run_dir, "readers", partial)
    assert merged["files"] == report["files"] and len(merged["results"]) == len(report["results"])
    assert check.merge_check(run_dir, "noch_nie_gelaufen", partial) is partial


def test_edge_commands(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from backend.evaluation.synthetic_corpus.cli import app

    runner = CliRunner()
    assert runner.invoke(app, ["edge", "list", "--category", "discovery"]).exit_code == 0
    listed = runner.invoke(app, ["edge", "list", "--category", "discovery", "--json"])
    rows = {row["id"]: row for row in json.loads(listed.output)}
    assert rows["office_owner_lock_file"]["intended_outcome"] == ["indexed", "not_discovered"]
    assert rows["resume_requeues_known_failures"]["fabricator"] is None and rows["resume_requeues_known_failures"]["todo"]
    built = runner.invoke(app, ["edge", "build", "--output-root", str(tmp_path), "--run-name", "cli", "--only", "txt_utf8_control"])
    assert built.exit_code == 0, built.output
    verified = runner.invoke(app, ["edge", "verify", "--output-root", str(tmp_path), "--run-name", "cli"])
    assert verified.exit_code == 0 and '"ok": true' in verified.output
    assert runner.invoke(app, ["edge", "build", "--output-root", str(tmp_path), "--tier", "riesig"]).exit_code != 0
