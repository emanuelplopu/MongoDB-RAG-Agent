"""Fabricators for Word, Excel and PowerPoint files and their legacy relatives."""

from __future__ import annotations

import io
import struct
from typing import Any

from .cfb import build_cfb
from .fab import (
    FabContext,
    fabricator,
    letter_docx,
    letter_text,
    page_images,
    png_bytes,
    rezip,
    scan_look,
    stable_zip,
)
from .models import FabricatedFile
from .texts import Letter

_OOXML_DOCUMENT = b"wordprocessingml.document.main+xml"
_OOXML_TEMPLATE = b"wordprocessingml.template.main+xml"


# ─── Word binary streams ─────────────────────────────────────────────────────


def word6_stream(text: str) -> bytes:
    """A Word 6/95 ``WordDocument`` stream: one run of cp1252 text between ``fcMin`` and ``fcMac``."""
    body = text.replace("\n", "\r").encode("cp1252", "replace")
    fc_min = 0x300
    header = bytearray(fc_min)
    struct.pack_into("<HH", header, 0, 0xA5DC, 101)
    struct.pack_into("<II", header, 0x18, fc_min, fc_min + len(body))
    struct.pack_into("<I", header, 0x34, len(body))
    return bytes(header) + body + b"\x00" * 64


def word97_streams(pieces: list[tuple[str, bool]], *, encrypted: bool = False) -> dict[str, bytes]:
    """A Word 97 ``WordDocument`` + ``1Table`` pair with one text piece per ``(text, as_unicode)`` entry."""
    fc_min = 0x800
    data = bytearray(fc_min)
    struct.pack_into("<HH", data, 0, 0xA5EC, 193)
    struct.pack_into("<H", data, 0x0A, 0x0200 | (0x0100 if encrypted else 0))  # table stream is 1Table
    positions, descriptors, cp = [0], [], 0
    for text, as_unicode in pieces:
        text = text.replace("\n", "\r")
        offset = len(data)
        if as_unicode:
            data += text.encode("utf-16-le")
            fc = offset
        else:
            data += text.encode("cp1252", "replace")
            fc = (offset * 2) | 0x40000000
        cp += len(text)
        positions.append(cp)
        descriptors.append(struct.pack("<HIH", 0, fc, 0))
    plc = struct.pack(f"<{len(positions)}I", *positions) + b"".join(descriptors)
    clx = b"\x02" + struct.pack("<I", len(plc)) + plc
    struct.pack_into("<II", data, 0x18, fc_min, len(data))
    struct.pack_into("<I", data, 0x4C, cp)
    struct.pack_into("<II", data, 0x01A2, 16, len(clx))
    return {"WordDocument": bytes(data), "1Table": b"\x00" * 16 + clx}


def _comp_obj(user_type: str) -> bytes:
    name = user_type.encode("cp1252") + b"\x00"
    return b"\x01\x00\xfe\xff\x03\x0a\x00\x00\xff\xff\xff\xff" + b"\x00" * 16 + struct.pack("<I", len(name)) + name


def _doc_file(name: str, letter: Letter, streams: dict[str, bytes], role: str = "main", **facts: Any) -> FabricatedFile:
    streams = {**streams, "\x01CompObj": _comp_obj("Microsoft Word-Dokument")}
    return FabricatedFile(
        name=name, data=build_cfb(streams), role=role, probes=letter.probes, text=letter_text(letter),
        mtime_iso=letter.doc_date.isoformat(),
        facts={"check": "ole_streams", "streams": ["WordDocument"], **facts},
    )


@fabricator("doc_word6")
def doc_word6(ctx: FabContext) -> list[FabricatedFile]:
    """A small Word 6 document; ``params.extension`` selects ``.doc``, ``.dot`` or ``.wbk``."""
    letter = ctx.letter(kind=ctx.param("kind"))
    ext = ctx.param("extension", ".doc")
    stem = letter.filename_stem if ext != ".dot" else f"Muster {letter.title}"
    return [_doc_file(f"{stem}{ext}", letter, {"WordDocument": word6_stream(letter_text(letter))})]


@fabricator("doc_word97_pieces")
def doc_word97_pieces(ctx: FabContext) -> list[FabricatedFile]:
    """A Word 97 document whose text is split into an 8-bit and a UTF-16 piece.

    With ``params.empty`` the document holds two paragraph marks and nothing else.
    """
    letter = ctx.letter()
    if ctx.param("empty", False):
        f = _doc_file("Dokument1.doc", letter, word97_streams([("\n\n", False)]))
        f.probes, f.text = [], ""
        return [f]
    text = letter_text(letter)
    cut = text.index("\n", len(text) // 2) + 1
    return [_doc_file(f"{letter.filename_stem}.doc", letter, word97_streams([(text[:cut], False), (text[cut:], True)]))]


@fabricator("ole_truncated")
def ole_truncated(ctx: FabContext) -> list[FabricatedFile]:
    """A Word binary cut off at 32,768 bytes (an interrupted copy from a floppy or a share)."""
    letter = ctx.letter(paragraphs=4)
    text = "\n".join([letter_text(letter)] * 40)
    data = build_cfb({"WordDocument": word6_stream(text), "\x01CompObj": _comp_obj("Microsoft Word-Dokument")})[:32_768]
    return [FabricatedFile(name=f"{letter.filename_stem} (unvollständig).doc", data=data, mtime_iso=letter.doc_date.isoformat(),
                           facts={"check": "size", "equals": 32_768})]


@fabricator("doc_word97_encrypted")
def doc_word97_encrypted(ctx: FabContext) -> list[FabricatedFile]:
    """A Word 97 document with the ``fEncrypted`` flag set and scrambled text."""
    letter = ctx.letter()
    noise = bytes(ctx.rng.randrange(256) for _ in range(900)).decode("latin-1")
    f = _doc_file(f"{letter.filename_stem} (vertraulich).doc", letter, word97_streams([(noise, False)], encrypted=True))
    f.probes, f.text = [], ""
    return [f]


@fabricator("doc_other_content")
def doc_other_content(ctx: FabContext) -> list[FabricatedFile]:
    """Files named ``.doc`` whose content is another format; ``params.content`` picks it."""
    content = ctx.param("content", "docx")
    letter = ctx.letter()
    text = letter_text(letter)
    name = f"{letter.filename_stem}.doc"
    base = {"role": "main", "mtime_iso": letter.doc_date.isoformat()}
    if content == "docx":
        return [FabricatedFile(name=name, data=letter_docx(letter), probes=letter.probes, text=text,
                               facts={"check": "magic", "hex": "504b0304"}, **base)]
    if content == "rtf":
        return [FabricatedFile(name=name, data=rtf_bytes(text), probes=letter.probes, text=text,
                               facts={"check": "magic", "hex": b"{\\rtf".hex()}, **base)]
    if content == "html":
        html = "<html><head><meta charset=\"windows-1252\"><title>%s</title></head><body>%s</body></html>" % (
            letter.title, "".join(f"<p>{line}</p>" for line in text.splitlines() if line.strip()))
        return [FabricatedFile(name=name, data=html.encode("cp1252", "replace"), probes=letter.probes, text=text,
                               facts={"check": "magic", "hex": b"<html>".hex()}, **base)]
    if content == "text":
        return [FabricatedFile(name=name, data=text.replace("\n", "\r\n").encode("cp1252", "replace"),
                               probes=letter.probes, text=text, facts={"check": "not_utf8"}, **base)]
    if content == "garbage":
        data = b"\xffWPC" + bytes(ctx.rng.randrange(256) for _ in range(6000))
        return [FabricatedFile(name=name, data=data, facts={"check": "magic", "hex": "ff575043"}, **base)]
    if content == "pdf":
        from .fab import letter_pdf

        return [FabricatedFile(name=name, data=letter_pdf(ctx, letter), probes=letter.probes, text=text,
                               facts={"check": "magic", "hex": b"%PDF".hex()}, **base)]
    if content == "jpeg":
        from .fab import jpeg_bytes

        scan = scan_look(page_images(ctx, letter.blocks, max_pages=1)[0], ctx.rng, ctx.scan_cfg)
        return [FabricatedFile(name=name, data=jpeg_bytes(scan), probes=letter.probes, text=text,
                               facts={"check": "magic", "hex": "ffd8ff"}, **base)]
    raise ValueError(f"unknown content {content!r}")


# ─── RTF ─────────────────────────────────────────────────────────────────────


def rtf_bytes(text: str) -> bytes:
    """An RTF file with cp1252 ``\\'xx`` escapes, as Word 97 wrote it."""
    out = ["{\\rtf1\\ansi\\ansicpg1252\\deff0{\\fonttbl{\\f0\\fswiss Arial;}}\\f0\\fs22 "]
    for ch in text:
        if ch == "\n":
            out.append("\\par\n")
        elif ch in "\\{}":
            out.append("\\" + ch)
        elif ord(ch) < 128:
            out.append(ch)
        else:
            raw = ch.encode("cp1252", "replace")
            out.append("".join(f"\\'{b:02x}" for b in raw))
    out.append("}")
    return "".join(out).encode("ascii")


@fabricator("rtf_letter")
def rtf_letter(ctx: FabContext) -> list[FabricatedFile]:
    """An RTF letter with escaped umlauts."""
    letter = ctx.letter()
    text = letter_text(letter)
    return [FabricatedFile(name=f"{letter.filename_stem}.rtf", data=rtf_bytes(text), probes=letter.probes, text=text,
                           mtime_iso=letter.doc_date.isoformat(), facts={"check": "contains", "hex": b"\\'fc".hex()})]


# ─── OOXML ───────────────────────────────────────────────────────────────────


@fabricator("docx_plain")
def docx_plain(ctx: FabContext) -> list[FabricatedFile]:
    """An ordinary Word document (control)."""
    letter = ctx.letter(paragraphs=ctx.param("paragraphs", 3))
    return [FabricatedFile(name=f"{letter.filename_stem}.docx", data=letter_docx(letter, ctx.matter.lawyer.name),
                           probes=letter.probes, text=letter_text(letter), mtime_iso=letter.doc_date.isoformat())]


@fabricator("ooxml_backslash_members")
def ooxml_backslash_members(ctx: FabContext) -> list[FabricatedFile]:
    """A Word package whose zip member names use backslashes (written by practice-management software)."""
    letter = ctx.letter("main", "mahnschreiben")
    data = rezip(letter_docx(letter, ctx.matter.lawyer.name), lambda n: n.replace("/", "\\"))
    return [FabricatedFile(name=f"{letter.filename_stem}.docx", data=data, probes=letter.probes, text=letter_text(letter),
                           mtime_iso=letter.doc_date.isoformat(), facts={"check": "zip_backslash_members"})]


@fabricator("ooxml_truncated")
def ooxml_truncated(ctx: FabContext) -> list[FabricatedFile]:
    """An Office package cut off before its central directory (interrupted copy)."""
    letter = ctx.letter(paragraphs=8)
    ext = ctx.param("extension", ".docx")
    full = pptx_text_bytes(ctx, letter) if ext == ".pptx" else letter_docx(letter)
    data = full[: int(len(full) * ctx.param("keep", 0.6))]
    return [FabricatedFile(name=f"{letter.filename_stem}{ext}", data=data, mtime_iso=letter.doc_date.isoformat(),
                           facts={"check": "zip_broken"})]


@fabricator("dotx_template")
def dotx_template(ctx: FabContext) -> list[FabricatedFile]:
    """A Word template: the document package with the template content type."""
    letter = ctx.letter("main", "vollmacht")
    data = rezip(letter_docx(letter), lambda n: n)
    out = io.BytesIO()
    import zipfile

    with zipfile.ZipFile(io.BytesIO(data)) as zin, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            payload = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                payload = payload.replace(_OOXML_DOCUMENT, _OOXML_TEMPLATE)
            zout.writestr(item, payload)
    return [FabricatedFile(name=f"Muster {letter.title}.dotx", data=out.getvalue(), probes=letter.probes,
                           text=letter_text(letter), facts={"check": "contains", "hex": b"PK\x03\x04".hex()})]


@fabricator("docx_pictures_only")
def docx_pictures_only(ctx: FabContext) -> list[FabricatedFile]:
    """A Word file that holds only pasted pictures.

    By default the pictures are page scans, so the text exists in them alone. ``params.heading`` puts one
    heading line above them; ``params.photos`` pastes photos without any text instead.
    """
    from docx import Document
    from docx.shared import Cm

    letter = ctx.letter("main", "beschluss")
    document = Document()
    facts: dict[str, Any] = {"check": "docx_pictures_only"}
    if ctx.param("heading", False):
        document.add_heading(f"Beilage ./A zu {ctx.matter.number} - Beschluss des Gerichts samt Zustellnachweis und Rückschein", level=1)
        facts = {"check": "magic", "hex": "504b0304"}
    if ctx.param("photos", False):
        from .fab_pdf_images import photo_image

        for _ in range(3):
            buf = io.BytesIO()
            photo_image(ctx.rng, 1600, 1200).save(buf, "JPEG", quality=80)
            document.add_picture(io.BytesIO(buf.getvalue()), width=Cm(15))
        out = io.BytesIO()
        document.save(out)
        return [FabricatedFile(name=f"Fotos Lokalaugenschein {ctx.matter.number}.docx", data=stable_zip(out.getvalue()), facts=facts)]
    for img in page_images(ctx, letter.blocks, dpi=150, max_pages=2):
        document.add_picture(io.BytesIO(png_bytes(scan_look(img, ctx.rng, ctx.scan_cfg))), width=Cm(16))
    buf = io.BytesIO()
    document.save(buf)
    return [FabricatedFile(name=f"{letter.filename_stem} (eingescannt).docx", data=stable_zip(buf.getvalue()), probes=letter.probes,
                           text=letter_text(letter), mtime_iso=letter.doc_date.isoformat(), facts=facts)]


@fabricator("docx_empty")
def docx_empty(ctx: FabContext) -> list[FabricatedFile]:
    """A Word file without any text (a template that was saved untouched)."""
    from docx import Document

    buf = io.BytesIO()
    Document().save(buf)
    return [FabricatedFile(name="Neues Microsoft Word-Dokument.docx", data=stable_zip(buf.getvalue()), facts={"check": "magic", "hex": "504b0304"})]


@fabricator("ooxml_encrypted")
def ooxml_encrypted(ctx: FabContext) -> list[FabricatedFile]:
    """A password-protected Office 2007+ file: an OLE2 container holding the encrypted package."""
    letter = ctx.letter()
    info = (b"\x04\x00\x04\x00\x40\x00\x00\x00<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
            b"<encryption xmlns=\"http://schemas.microsoft.com/office/2006/encryption\"><keyData saltSize=\"16\" "
            b"blockSize=\"16\" keyBits=\"256\" hashSize=\"64\" cipherAlgorithm=\"AES\" cipherChaining=\"ChainingModeCBC\" "
            b"hashAlgorithm=\"SHA512\"/></encryption>")
    package = struct.pack("<Q", 9000) + bytes(ctx.rng.randrange(256) for _ in range(9008))
    ext = ctx.param("extension", ".docx")
    data = build_cfb({"EncryptionInfo": info, "EncryptedPackage": package,
                      "\x06DataSpaces/Version": b"\x3c\x00\x00\x00" + "Microsoft.Container.DataSpaces".encode("utf-16-le")})
    return [FabricatedFile(name=f"{letter.filename_stem} (Passwort){ext}", data=data, mtime_iso=letter.doc_date.isoformat(),
                           facts={"check": "ole_streams", "streams": ["EncryptedPackage", "EncryptionInfo"]})]


# ─── Excel ───────────────────────────────────────────────────────────────────


def _record(op: int, data: bytes = b"") -> bytes:
    return struct.pack("<HH", op, len(data)) + data


def biff5_workbook(sheets: list[tuple[str, list[list[Any]]]]) -> bytes:
    """An Excel 5.0/95 workbook stream (``Book``) with text and number cells.

    Args:
        sheets: ``(name, rows)`` per sheet; a cell is a string, a number or None.
    """
    bodies = []
    for _name, rows in sheets:
        ncols = max((len(r) for r in rows), default=0)
        body = _record(0x0809, struct.pack("<HHHH", 0x0500, 0x0010, 0x0DBB, 0x07CC))
        body += _record(0x0200, struct.pack("<HHHHH", 0, len(rows), 0, ncols, 0))
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                if value is None:
                    continue
                if isinstance(value, (int, float)):
                    body += _record(0x0203, struct.pack("<HHHd", r, c, 0, float(value)))
                else:
                    raw = str(value).encode("cp1252", "replace")[:255]
                    body += _record(0x0204, struct.pack("<HHHH", r, c, 0, len(raw)) + raw)
        bodies.append(body + _record(0x000A))
    head = _record(0x0809, struct.pack("<HHHH", 0x0500, 0x0005, 0x0DBB, 0x07CC)) + _record(0x0042, struct.pack("<H", 1252))
    eof = _record(0x000A)
    offset = len(head) + sum(4 + 7 + len(n.encode("cp1252")) for n, _ in sheets) + len(eof)
    bound = b""
    for (name, _rows), body in zip(sheets, bodies):
        raw = name.encode("cp1252")
        bound += _record(0x0085, struct.pack("<IHB", offset, 0, len(raw)) + raw)
        offset += len(body)
    return head + bound + eof + b"".join(bodies)


def _cost_rows(ctx: FabContext, letter: Letter, rows: int) -> list[list[Any]]:
    out: list[list[Any]] = [["Datum", "Leistung", "Tarifpost", "Betrag"],
                            [letter.doc_date.strftime("%d.%m.%Y"), f"Kennzahl {letter.kennzahl}", "TP3A", letter.amount]]
    services = ["Klage", "Tagsatzung", "Schriftsatz", "Kommission", "Brief", "Telefonat", "Vollmacht"]
    for i in range(rows):
        out.append([f"{1 + i % 28:02d}.{1 + i % 12:02d}.{letter.doc_date.year}", f"{services[i % len(services)]} für {ctx.matter.client.name}",
                    f"TP{1 + i % 3}", round(40 + ctx.rng.random() * 900, 2)])
    return out


@fabricator("xls_biff5")
def xls_biff5(ctx: FabContext) -> list[FabricatedFile]:
    """A legacy Excel 5.0/95 cost sheet (binary ``.xls``)."""
    letter = ctx.letter("main", "aktenvermerk")
    data = build_cfb({"Book": biff5_workbook([("Kostenverzeichnis", _cost_rows(ctx, letter, 24)), ("Tabelle2", [])])})
    return [FabricatedFile(name=f"Kostenverzeichnis {ctx.matter.number}.xls", data=data, probes=letter.probes,
                           mtime_iso=letter.doc_date.isoformat(), facts={"check": "ole_streams", "streams": ["Book"]})]


@fabricator("xls_html_export")
def xls_html_export(ctx: FabContext) -> list[FabricatedFile]:
    """An HTML table saved under an ``.xls`` name (exports of bookkeeping software)."""
    letter = ctx.letter("main", "aktenvermerk")
    rows = _cost_rows(ctx, letter, 12)
    html = ("<html><head><meta http-equiv=\"Content-Type\" content=\"text/html; charset=windows-1252\"></head><body><table>"
            + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows) + "</table></body></html>")
    return [FabricatedFile(name=f"Offene Posten {ctx.matter.number}.xls", data=html.encode("cp1252", "replace"),
                           probes=letter.probes, mtime_iso=letter.doc_date.isoformat(), facts={"check": "magic", "hex": b"<html>".hex()})]


@fabricator("xlsx_wide_table")
def xlsx_wide_table(ctx: FabContext) -> list[FabricatedFile]:
    """One very large sheet (``params.rows`` x ``params.cols``); probes sit in the first and the last row."""
    from openpyxl import Workbook

    rows, cols = int(ctx.param("rows", 2670)), int(ctx.param("cols", 32))
    first, last = ctx.letter("first", "aktenvermerk"), ctx.letter("last", "aktenvermerk")
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Leistungen")
    ws.append([f"Spalte {c + 1}" for c in range(cols)])
    ws.append([f"Kennzahl {first.kennzahl}", first.amount] + [None] * (cols - 2))
    words = ["Brief", "Telefonat", "Klage", "Tagsatzung", "Frist", "Urkunde", "Honorar", "Vergleich"]
    for r in range(rows - 3):
        ws.append([(words[(r + c) % len(words)] if c % 3 else round(ctx.rng.random() * 1000, 2)) for c in range(cols)])
    ws.append([f"Kennzahl {last.kennzahl}", last.amount] + [None] * (cols - 2))
    buf = io.BytesIO()
    wb.save(buf)
    return [FabricatedFile(name=f"Leistungsverzeichnis {ctx.matter.number}.xlsx", data=stable_zip(buf.getvalue()),
                           probes=first.probes + last.probes, mtime_iso=first.doc_date.isoformat(),
                           facts={"check": "xlsx_shape", "rows": rows, "cols": cols})]


# ─── PowerPoint ──────────────────────────────────────────────────────────────


def pptx_text_bytes(ctx: FabContext, letter: Letter) -> bytes:
    """A deck with a title slide and one bullet slide per paragraph."""
    from pptx import Presentation

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[0])
    slide.shapes.title.text = letter.title
    slide.placeholders[1].text = ctx.firm.name
    paragraphs = [b.text for b in letter.blocks if b.kind == "para"]
    for i, para in enumerate(paragraphs, start=1):
        s = prs.slides.add_slide(prs.slide_layouts[1])
        s.shapes.title.text = f"Punkt {i}"
        s.placeholders[1].text = para
    buf = io.BytesIO()
    prs.save(buf)
    return stable_zip(buf.getvalue())


@fabricator("xlsx_empty")
def xlsx_empty(ctx: FabContext) -> list[FabricatedFile]:
    """A workbook without any cell content."""
    from openpyxl import Workbook

    buf = io.BytesIO()
    Workbook().save(buf)
    return [FabricatedFile(name="Mappe1.xlsx", data=stable_zip(buf.getvalue()), facts={"check": "magic", "hex": "504b0304"})]


@fabricator("pptx_text")
def pptx_text(ctx: FabContext) -> list[FabricatedFile]:
    """An ordinary text deck (control); ``params.extension`` ``.ppt`` stores the same package under the legacy name."""
    letter = ctx.letter("main", "protokoll")
    return [FabricatedFile(name=f"Präsentation {letter.filename_stem}{ctx.param('extension', '.pptx')}",
                           data=pptx_text_bytes(ctx, letter), probes=letter.probes, mtime_iso=letter.doc_date.isoformat(),
                           facts={"check": "magic", "hex": "504b0304"})]


@fabricator("pptx_pictures_only")
def pptx_pictures_only(ctx: FabContext) -> list[FabricatedFile]:
    """A deck whose slides are only pictures of text pages."""
    from pptx import Presentation
    from pptx.util import Cm

    letter = ctx.letter("main", "schriftsatz")
    prs = Presentation()
    for img in page_images(ctx, letter.blocks, dpi=120, max_pages=2):
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        slide.shapes.add_picture(io.BytesIO(png_bytes(img)), Cm(1), Cm(0.5), height=Cm(18))
    buf = io.BytesIO()
    prs.save(buf)
    return [FabricatedFile(name=f"Beilagen {ctx.matter.number}.pptx", data=stable_zip(buf.getvalue()), probes=letter.probes,
                           mtime_iso=letter.doc_date.isoformat(), facts={"check": "magic", "hex": "504b0304"})]


def _ppt_atom(rec_type: int, data: bytes, instance: int = 0, version: int = 0) -> bytes:
    return struct.pack("<HHI", (instance << 4) | version, rec_type, len(data)) + data


@fabricator("ppt_legacy")
def ppt_legacy(ctx: FabContext) -> list[FabricatedFile]:
    """A PowerPoint 97-2003 file: text atoms inside the ``PowerPoint Document`` stream."""
    letter = ctx.letter("main", "protokoll")
    atoms = b""
    for i, block in enumerate(b for b in letter.blocks if b.kind in ("title", "para")):
        atoms += _ppt_atom(0x0F9F, struct.pack("<I", 0 if i == 0 else 1))  # TextHeaderAtom: title / body
        if i % 2:
            atoms += _ppt_atom(0x0FA8, block.text.encode("latin-1", "replace"))  # TextBytesAtom
        else:
            atoms += _ppt_atom(0x0FA0, block.text.encode("utf-16-le"))  # TextCharsAtom
    slide_list = _ppt_atom(0x0FF0, _ppt_atom(0x03F3, struct.pack("<IIIII", 2, 0, 0, 256, 0)) + atoms, version=0xF)
    document = _ppt_atom(0x03E8, _ppt_atom(0x03E9, b"\x00" * 40) + slide_list, version=0xF)
    current_user = _ppt_atom(0x0FF6, struct.pack("<IIIHHBBH", 20, 0xE391C05F, 0, 4, 0x03F4, 3, 0, 0) + b"Kanzlei")
    data = build_cfb({"PowerPoint Document": document, "Current User": current_user})
    return [FabricatedFile(name=f"Vortrag {letter.filename_stem}.ppt", data=data, probes=letter.probes,
                           mtime_iso=letter.doc_date.isoformat(),
                           facts={"check": "ole_streams", "streams": ["PowerPoint Document", "Current User"]})]

