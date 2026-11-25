"""Fabricators for what surrounds the documents: sidecar files, copies, file names and folders."""

from __future__ import annotations

import dataclasses
import io
import struct
import unicodedata
import zipfile

from ..render import Block
from .cfb import build_cfb
from .fab import (
    FabContext,
    fabricator,
    images_pdf,
    letter_docx,
    letter_pdf,
    letter_text,
    page_images,
    scan_look,
    stable_zip,
)
from .fab_office import word6_stream
from .models import FabricatedFile


def owner_file_bytes(user: str) -> bytes:
    """The 162-byte owner file Word writes next to an open document.

    Layout: a length byte, the user name in the ANSI code page padded with zeros to 54 bytes, then
    the length again, a zero byte and the name as UTF-16, padded with zeros.
    """
    ansi = user.encode("cp1252", "replace")[:53]
    wide = ansi.decode("cp1252").encode("utf-16-le")
    return bytes([len(ansi)]) + ansi.ljust(53, b"\x00") + bytes([len(ansi), 0]) + wide.ljust(106, b"\x00")


@fabricator("office_lock_file")
def office_lock_file(ctx: FabContext) -> list[FabricatedFile]:
    """A Word document and the ``~$`` owner file left behind after a crash."""
    letter = ctx.letter("control", "schriftsatz")
    name = f"{letter.filename_stem}.docx"
    return [
        FabricatedFile(name=name, data=letter_docx(letter, ctx.matter.lawyer.name), role="control", probes=letter.probes,
                       text=letter_text(letter), mtime_iso=letter.doc_date.isoformat()),
        FabricatedFile(name="~$" + name[2:], data=owner_file_bytes(ctx.matter.lawyer.name), role="main",
                       facts={"check": "name_prefix", "prefix": "~$"}),
    ]


@fabricator("owner_content_plain_name")
def owner_content_plain_name(ctx: FabContext) -> list[FabricatedFile]:
    """Owner-file content under an ordinary document name (the ``~$`` prefix was lost in a copy)."""
    return [FabricatedFile(name=f"Entwurf Vergleich {ctx.matter.number}.docx", data=owner_file_bytes(ctx.matter.lawyer.name),
                           facts={"check": "size", "equals": 162})]


@fabricator("appledouble_fork")
def appledouble_fork(ctx: FabContext) -> list[FabricatedFile]:
    """A PDF copied from a Mac together with its ``._`` resource fork."""
    letter = ctx.letter("control")
    name = f"{letter.filename_stem}.pdf"
    fork = (bytes.fromhex("00051607000200004d6163204f5320582020202020202020") + struct.pack(">H", 2)
            + struct.pack(">III", 9, 50, 32) + struct.pack(">III", 2, 82, 286) + b"\x00" * 32 + b"\x00" * 286)
    return [
        FabricatedFile(name=name, data=letter_pdf(ctx, letter), role="control", probes=letter.probes, mtime_iso=letter.doc_date.isoformat()),
        FabricatedFile(name="._" + name, data=fork, role="main", facts={"check": "name_prefix", "prefix": "._"}),
    ]


@fabricator("unsupported_files")
def unsupported_files(ctx: FabContext) -> list[FabricatedFile]:
    """Files of types the pipeline does not read; each carries text that must not reach the index."""
    letter = ctx.letter()
    text = letter_text(letter)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("Beilage.txt", text)
    erv = "\r\n".join(f'"{i:04d}";"ERV";"{ctx.matter.case_number}";"{letter.kennzahl}"' for i in range(40)).encode("cp1252")
    files = {
        "Thumbs.db": build_cfb({"Catalog": b"\x10\x00\x07\x00" + b"\x00" * 60, "1": b"\xff\xd8\xff\xe0" + b"\x00" * 600}),
        "Akt.lnk": bytes.fromhex("4c0000000114020000000000c000000000000046") + b"\x00" * 200,
        f"Beilagen {ctx.matter.number}.zip": stable_zip(archive.getvalue()),
        f"ERV_{ctx.rng.randint(100000, 999999)}.dat": erv,
        f"Diktat {ctx.matter.number}.dra": build_cfb({"Dragon Speech": bytes(ctx.rng.randrange(256) for _ in range(6000))}),
        "inhalt.herunterladen": b"function init(){document.title='" + letter.kennzahl.encode("ascii") + b"';}\n" * 20,
        "desktop.ini": "[.ShellClassInfo]\r\nIconResource=shell32.dll,4\r\n".encode("utf-16"),
        "Sprachnachricht.opus": b"OggS" + bytes(ctx.rng.randrange(256) for _ in range(3000)),
        f"Vertrag {ctx.matter.number}.odt": b"PK\x03\x04" + text.encode("utf-8"),
        f"Postfach {ctx.matter.number}.pst": b"!BDN" + bytes(ctx.rng.randrange(256) for _ in range(3000)),
    }
    return [FabricatedFile(name=name, data=data, role="main",
                           facts={"check": "extension", "extension": name[name.rfind("."):]}) for name, data in files.items()]


# ─── copies ──────────────────────────────────────────────────────────────────


@fabricator("exact_copies")
def exact_copies(ctx: FabContext) -> list[FabricatedFile]:
    """The same file in several folders of one matter (``params.copies``, default 3)."""
    letter = ctx.letter("main", "beschluss")
    data = letter_pdf(ctx, letter)
    name = f"{letter.filename_stem}.pdf"
    placements = ["akten:gericht", "akten:ablage", "akten:posteingang", "akten:korrespondenz", "akten:intern"]
    return [FabricatedFile(name=name if i < 3 else f"Kopie von {name}", data=data, role="copy_set", probes=letter.probes,
                           placement=placements[i % len(placements)], mtime_iso=letter.doc_date.isoformat(),
                           facts={"copy_group": "a"})
            for i in range(int(ctx.param("copies", 3)))]


@fabricator("draft_and_final")
def draft_and_final(ctx: FabContext) -> list[FabricatedFile]:
    """A final letter and its draft, which differs in one amount only."""
    letter = ctx.letter("main", "mahnschreiben")
    other_amount = ctx.letter("draft-amount", "mahnschreiben").amount
    draft_blocks = [Block("header", "ENTWURF")] + [Block(b.kind, b.text.replace(letter.amount, other_amount), b.rows) for b in letter.blocks]
    draft = dataclasses.replace(letter, blocks=draft_blocks)
    return [
        FabricatedFile(name=f"{letter.filename_stem}.docx", data=letter_docx(letter), role="final", probes=letter.probes,
                       mtime_iso=letter.doc_date.isoformat()),
        FabricatedFile(name=f"{letter.filename_stem} - Entwurf.docx", data=letter_docx(draft), role="draft",
                       probes=[letter.kennzahl, other_amount.replace("EUR ", "")], mtime_iso=letter.doc_date.isoformat()),
    ]


@fabricator("word_backup_copy")
def word_backup_copy(ctx: FabContext) -> list[FabricatedFile]:
    """A Word 6 document and the automatic backup Word keeps beside it (``Sicherungskopie von ….wbk``)."""
    letter = ctx.letter("main", "schriftsatz")
    text = letter_text(letter)
    earlier = text.replace("ausgedehnt", "eingeschraenkt")
    return [
        FabricatedFile(name=f"{letter.filename_stem}.doc", data=build_cfb({"WordDocument": word6_stream(text)}), role="document",
                       probes=letter.probes, mtime_iso=letter.doc_date.isoformat()),
        FabricatedFile(name=f"Sicherungskopie von {letter.filename_stem}.wbk", data=build_cfb({"WordDocument": word6_stream(earlier)}),
                       role="backup", probes=letter.probes, mtime_iso=letter.doc_date.isoformat()),
    ]


# ─── names, paths, identifiers ───────────────────────────────────────────────


@fabricator("difficult_names")
def difficult_names(ctx: FabContext) -> list[FabricatedFile]:
    """Documents whose names are legal on a file server and awkward everywhere else."""
    names = [
        "Klage § 1295 ABGB – Müller & Söhne (Fassung 2).pdf",
        "Stellungnahme 100% #final+korr, 'neu'.pdf",
        unicodedata.normalize("NFD", "Äußerung zur Gebührenbemessung.pdf"),  # decomposed umlauts, as macOS writes them
        "TKG 2021 Auszug.pdf",  # no-break space
        "BESCHLUSS OGH.PDF",
        "Scan  mit   Leerzeichen .pdf",
    ]
    out = []
    for index, name in enumerate(names):
        letter = ctx.letter(f"name{index}")
        out.append(FabricatedFile(name=name, data=letter_pdf(ctx, letter), role="main", probes=letter.probes,
                                  mtime_iso=letter.doc_date.isoformat(), facts={"exact_name": name}))
    return out


@fabricator("long_path")
def long_path(ctx: FabContext) -> list[FabricatedFile]:
    """A document so deep in the tree that its path passes 260 characters."""
    letter = ctx.letter()
    levels = ["Korrespondenz mit der Gegenseite und deren Rechtsvertretung", "Vergleichsverhandlungen samt Entwürfen und Anmerkungen",
              "Unterlagen der Mandantschaft zur Schadensberechnung (ungeprüft)", "Fassungen vor der Tagsatzung zur mündlichen Streitverhandlung"]
    name = f"{letter.filename_stem} - Fassung nach Rücksprache mit der Mandantschaft und dem Sachverständigen.docx"
    return [FabricatedFile(name=name, data=letter_docx(letter), probes=letter.probes, subfolder="/".join(levels),
                           mtime_iso=letter.doc_date.isoformat(), facts={"min_path_length": 261})]


@fabricator("identifier_in_file_name")
def identifier_in_file_name(ctx: FabContext) -> list[FabricatedFile]:
    """A company-register extract whose number survives only in the file name.

    The extract is a scan whose text does not contain the ``FN`` number. Several letters of other
    matters carry the number in their address block, so a search for it finds those first unless the
    file name is searched too.
    """
    company = ctx.matter.opponent if ctx.matter.opponent.kind == "legal" else ctx.matter.client
    fn = company.company_register_no or f"FN {ctx.rng.randint(100000, 699999)}{ctx.rng.choice('abdfghikm')}"
    extract = ctx.letter("extract", "beschluss")
    blocks = [Block("header", "Auszug mit aktuellen Daten"), Block("title", "FIRMENBUCH"),
              Block("para", f"Firma: {company.name}. Sitz in politischer Gemeinde {company.city}. Geschäftsanschrift: {company.address}."),
              Block("para", f"Kapital EUR 35.000,00. Stichtag für Jahresabschluss 31. Dezember. Kennzahl {extract.kennzahl}."),
              Block("para", "Vertretungsbefugnis: selbständig seit Eintragung. Vollzugsübersicht: Antrag auf Neueintragung eingelangt.")]
    scan = images_pdf([scan_look(p, ctx.rng, ctx.scan_cfg) for p in page_images(ctx, blocks, max_pages=1)])
    out = [FabricatedFile(name=f"Firmenbuchauszug {fn}.pdf", data=scan, role="extract", probes=[extract.kennzahl],
                          facts={"check": "pdf", "text_layer": False, "queries": [{"query": fn, "kind": "identifier"},
                                                                                 {"query": f"Firmenbuchauszug {fn}", "kind": "identifier"}]})]
    for index in range(int(ctx.param("distractors", 3))):
        letter = ctx.letter(f"distractor{index}", "mahnschreiben")
        blocks = [Block("header", f"{company.name}, {fn}, {company.address}")] + letter.blocks
        with_fn = dataclasses.replace(letter, blocks=blocks)
        out.append(FabricatedFile(name=f"{letter.filename_stem} ({index + 1}).docx", data=letter_docx(with_fn), role="distractor",
                                  probes=letter.probes, placement="akten:korrespondenz", mtime_iso=letter.doc_date.isoformat()))
    return out


@fabricator("case_number_in_file_name")
def case_number_in_file_name(ctx: FabContext) -> list[FabricatedFile]:
    """A court decision named after its case number, with an underscore where the slash is."""
    letter = ctx.letter("main", "beschluss")
    number = ctx.matter.case_number
    name = "Beschluss " + number.replace("/", "_").replace(" ", "") + ".pdf"
    compact = number.replace(" ", "")
    return [FabricatedFile(name=name, data=letter_pdf(ctx, letter), probes=letter.probes, mtime_iso=letter.doc_date.isoformat(),
                           facts={"queries": [{"query": number, "kind": "identifier"}, {"query": compact, "kind": "identifier"}]})]


@fabricator("search_probes")
def search_probes(ctx: FabContext) -> list[FabricatedFile]:
    """One ordinary letter that carries the search queries which used to break or mislead retrieval."""
    letter = ctx.letter("main", "mahnschreiben", paragraphs=4)
    text = letter_text(letter)
    sentence = next(b.text for b in letter.blocks if b.kind == "para" and letter.amount in b.text)
    long_question = (f"Welcher Betrag wird im Aufforderungsschreiben der Kanzlei an die Gegenseite in der Sache {ctx.matter.client.name} "
                     f"gegen {ctx.matter.opponent.name} wegen {ctx.matter.subject} unter Hinweis auf § 1333 Abs 2 ABGB samt Zinsen "
                     "gefordert und bis wann ist er auf das Konto der Kanzlei zu überweisen?")
    queries = [
        {"query": sentence, "kind": "exact", "note": "an exact sentence of the document (RRF tie)"},
        {"query": long_question, "kind": "question", "note": "more than 25 terms around a statute citation"},
        {"query": f"Kennzahl {letter.kennzahl}", "kind": "identifier"},
        {"query": ctx.matter.number, "kind": "identifier", "note": "the matter code exists as a folder name"},
        {"query": "FN 987654z Firmenbuchauszug", "kind": "negative", "note": "an identifier no document has"},
        {"query": "Wie hoch ist der Luftdruck auf dem Mount Everest?", "kind": "negative", "note": "off topic"},
    ]
    return [FabricatedFile(name=f"{letter.filename_stem}.docx", data=letter_docx(letter), probes=letter.probes, text=text,
                           mtime_iso=letter.doc_date.isoformat(), facts={"queries": queries})]
