"""Fabricator framework: registration, the per-case context, shared renderers and defect checks.

A *fabricator* turns one registry entry into files. A *defect check* proves
that a written file really has the property the entry is about (a zip whose
member names contain backslashes, a PDF without a text layer, …), so a library
update that silently "repairs" the fabricated defect is noticed at build time.
"""

from __future__ import annotations

import io
import random
import re
import time
import zipfile
from dataclasses import dataclass
from typing import Any, Callable, Optional

from ..config import PdfConfig, ScanConfig
from ..models import Firm
from ..render import Block, canonical_text, docx_bytes, pdf_bytes
from .models import EdgeCase, FabricatedFile
from .texts import Letter, Matter, TextFactory

Fabricator = Callable[["FabContext"], list[FabricatedFile]]
DefectCheck = Callable[[bytes, str, dict[str, Any]], Optional[str]]

FABRICATORS: dict[str, Fabricator] = {}
DEFECT_CHECKS: dict[str, DefectCheck] = {}


def fabricator(name: str) -> Callable[[Fabricator], Fabricator]:
    """Register a fabricator under ``name`` (the value of ``EdgeCase.fabricator``)."""

    def register(fn: Fabricator) -> Fabricator:
        if name in FABRICATORS:
            raise ValueError(f"duplicate fabricator {name}")
        FABRICATORS[name] = fn
        return fn

    return register


def defect_check(name: str) -> Callable[[DefectCheck], DefectCheck]:
    """Register a defect check; a file selects it with ``facts={"check": name, ...}``."""

    def register(fn: DefectCheck) -> DefectCheck:
        if name in DEFECT_CHECKS:
            raise ValueError(f"duplicate defect check {name}")
        DEFECT_CHECKS[name] = fn
        return fn

    return register


@dataclass
class FabContext:
    """Everything a fabricator may use for one registry entry."""

    case: EdgeCase
    seed: int
    rng: random.Random
    texts: TextFactory
    matter: Matter
    firm: Firm
    pdf_cfg: PdfConfig
    scan_cfg: ScanConfig

    def param(self, key: str, default: Any = None) -> Any:
        """A value from the entry's ``params``."""
        return self.case.params.get(key, default)

    def letter(self, role: str = "main", kind: Optional[str] = None, *, paragraphs: int = 3) -> Letter:
        """A text for this entry; ``role`` keeps several texts of one entry apart."""
        return self.texts.letter(f"{self.case.id}/{role}", self.matter, kind, paragraphs=paragraphs)


# ─── renderers shared by the fabricators ─────────────────────────────────────


def letter_docx(letter: Letter, author: str = "") -> bytes:
    """The letter as a DOCX file."""
    return stable_zip(docx_bytes(letter.blocks, title=letter.title, author=author, doc_date=letter.doc_date.isoformat()))


def letter_pdf(ctx: FabContext, letter: Letter, *, page_numbers: bool = True) -> bytes:
    """The letter as a PDF with a text layer."""
    return pdf_bytes(letter.blocks, ctx.pdf_cfg, title=letter.title, author=ctx.firm.name, page_numbers=page_numbers)


def letter_text(letter: Letter) -> str:
    """The letter's canonical plain text."""
    return canonical_text(letter.blocks)


def page_images(ctx: FabContext, blocks: list[Block], *, dpi: int = 150, max_pages: int = 6) -> list[Any]:
    """Clean greyscale page images of the blocks (PIL images)."""
    import pypdfium2 as pdfium

    data = pdf_bytes(blocks, ctx.pdf_cfg, title="", author="", page_numbers=False)
    pdf = pdfium.PdfDocument(data)
    return [pdf[i].render(scale=dpi / 72).to_pil().convert("L") for i in range(min(len(pdf), max_pages))]


def scan_look(img: Any, rng: random.Random, cfg: ScanConfig, *, rotate: Optional[float] = None) -> Any:
    """Degrade a clean page image the way a flatbed scan looks: slight skew, noise, blur."""
    from PIL import Image, ImageFilter

    angle = rng.uniform(-cfg.max_rotation_deg, cfg.max_rotation_deg) if rotate is None else rotate
    out = img.rotate(angle, resample=Image.BICUBIC, expand=False, fillcolor=255)
    if cfg.noise > 0:
        out = Image.blend(out, noise_image(out.size, 255 * cfg.noise * 4, rng), cfg.noise)
    if cfg.blur_radius > 0:
        out = out.filter(ImageFilter.GaussianBlur(cfg.blur_radius))
    return out


def noise_image(size: tuple[int, int], sigma: float, rng: random.Random) -> Any:
    """Gaussian noise around mid-grey as an ``L`` image, reproducible from ``rng``.

    ``PIL.Image.effect_noise`` draws from a generator that cannot be seeded, which would make every
    build of the corpus differ byte by byte.
    """
    import numpy as np
    from PIL import Image

    values = np.random.default_rng(rng.getrandbits(32)).normal(128.0, sigma, (size[1], size[0]))
    return Image.fromarray(np.clip(values, 0, 255).astype("uint8"), "L")


def umlaut_probe(text: str) -> list[str]:
    """One word of ``text`` that contains an umlaut or sharp s (a probe for encoding damage); empty if none."""
    match = re.search(r"[A-Za-zÄÖÜäöüß]*[ÄÖÜäöüß][A-Za-zÄÖÜäöüß]*", text)
    return [match.group(0)] if match and len(match.group(0)) >= 3 else []


def jpeg_bytes(img: Any, quality: int = 72, dpi: int = 150) -> bytes:
    """JPEG bytes of a PIL image."""
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality, dpi=(dpi, dpi))
    return buf.getvalue()


def png_bytes(img: Any) -> bytes:
    """PNG bytes of a PIL image."""
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def images_pdf(images: list[Any], dpi: int = 150, keep_mode: bool = False) -> bytes:
    """A PDF whose pages are only the given images (no text layer): a pure scan.

    With ``keep_mode`` the images keep their mode; 1-bit images are then stored with
    CCITT fax compression, as fax machines and some multifunction devices write them.
    """
    buf = io.BytesIO()
    pages = list(images) if keep_mode else [i.convert("L") for i in images]
    pages[0].save(buf, "PDF", save_all=True, append_images=pages[1:], resolution=float(dpi), title="Scan",
                  creationDate=_FIXED_TIME, modDate=_FIXED_TIME)
    return buf.getvalue()


_FIXED_TIME = time.gmtime(946_684_800)  # 2000-01-01: every container timestamp, so builds are reproducible
_ZIP_TIME = (2000, 1, 1, 0, 0, 0)
_CORE_DATES = re.compile(rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:(?:created|modified)>)")


def rezip(data: bytes, rename: Callable[[str], str]) -> bytes:
    """Copy a zip, storing each member under ``rename(name)`` exactly as given.

    ``zipfile`` normalises path separators when a name is passed to ``ZipInfo``;
    assigning ``filename`` afterwards keeps backslashes on every platform. Member
    timestamps and the save dates in ``docProps/core.xml`` are set to a fixed day,
    because the Office libraries stamp the current time into both.
    """
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as zin, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            payload = zin.read(item.filename)
            if item.filename == "docProps/core.xml":
                payload = _CORE_DATES.sub(rb"\g<1>2000-01-01T00:00:00Z\g<2>", payload)
            info = zipfile.ZipInfo(item.filename, date_time=_ZIP_TIME)
            info.filename = rename(item.filename)
            info.compress_type = zipfile.ZIP_DEFLATED
            zout.writestr(info, payload)
    return out.getvalue()


def stable_zip(data: bytes) -> bytes:
    """The same Office package with fixed timestamps (see :func:`rezip`)."""
    return rezip(data, lambda name: name)


# ─── defect checks ───────────────────────────────────────────────────────────


@defect_check("name_prefix")
def _check_name_prefix(data: bytes, path: str, facts: dict[str, Any]) -> Optional[str]:
    name = path.rsplit("/", 1)[-1]
    return None if name.startswith(facts["prefix"]) else f"name does not start with {facts['prefix']!r}"


@defect_check("extension")
def _check_extension(data: bytes, path: str, facts: dict[str, Any]) -> Optional[str]:
    name = path.rsplit("/", 1)[-1]
    suffix = "." + name.rsplit(".", 1)[-1] if "." in name else ""
    return None if suffix == facts["extension"] else f"extension is {suffix!r}, not {facts['extension']!r}"


@defect_check("size")
def _check_size(data: bytes, path: str, facts: dict[str, Any]) -> Optional[str]:
    if "equals" in facts and len(data) != facts["equals"]:
        return f"size is {len(data)}, not {facts['equals']}"
    if "min" in facts and len(data) < facts["min"]:
        return f"size {len(data)} is below {facts['min']}"
    if "max" in facts and len(data) > facts["max"]:
        return f"size {len(data)} is above {facts['max']}"
    return None


@defect_check("magic")
def _check_magic(data: bytes, path: str, facts: dict[str, Any]) -> Optional[str]:
    magic = bytes.fromhex(facts["hex"])
    return None if data.startswith(magic) else f"file does not start with {facts['hex']}"


@defect_check("contains")
def _check_contains(data: bytes, path: str, facts: dict[str, Any]) -> Optional[str]:
    needle = bytes.fromhex(facts["hex"])
    return None if needle in data else f"bytes {facts['hex']} not found"


@defect_check("zip_backslash_members")
def _check_zip_backslash(data: bytes, path: str, facts: dict[str, Any]) -> Optional[str]:
    # The central directory is read raw: zipfile turns backslashes into slashes on Windows.
    return None if b"word\\document.xml" in data or b"xl\\workbook.xml" in data or b"ppt\\presentation.xml" in data \
        else "no member name with a backslash"


@defect_check("zip_broken")
def _check_zip_broken(data: bytes, path: str, facts: dict[str, Any]) -> Optional[str]:
    try:
        zipfile.ZipFile(io.BytesIO(data)).testzip()
    except zipfile.BadZipFile:
        return None
    return "the zip container still opens"


@defect_check("ole_streams")
def _check_ole_streams(data: bytes, path: str, facts: dict[str, Any]) -> Optional[str]:
    import olefile

    if not olefile.isOleFile(io.BytesIO(data)):
        return "not an OLE2 container"
    ole = olefile.OleFileIO(io.BytesIO(data))
    missing = [s for s in facts.get("streams", []) if not ole.exists(s)]
    return f"streams missing: {missing}" if missing else None


@defect_check("not_utf8")
def _check_not_utf8(data: bytes, path: str, facts: dict[str, Any]) -> Optional[str]:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return "the bytes are valid UTF-8"


@defect_check("pdf")
def _check_pdf(data: bytes, path: str, facts: dict[str, Any]) -> Optional[str]:
    import pypdfium2 as pdfium

    try:
        pdf = pdfium.PdfDocument(data)
    except Exception as exc:  # noqa: BLE001 - the reason is what is checked
        if facts.get("opens") is False:
            wanted = facts.get("error_contains", "")
            return None if wanted.lower() in str(exc).lower() else f"fails to open, but not with {wanted!r}: {exc}"
        return f"does not open: {exc}"
    if facts.get("opens") is False:
        return "the PDF still opens"
    if "contains_filter" in facts and facts["contains_filter"].encode("ascii") not in data:
        return f"no {facts['contains_filter']} stream in the PDF"
    if "pages" in facts and len(pdf) != facts["pages"]:
        return f"{len(pdf)} pages, not {facts['pages']}"
    chars = [len(pdf[i].get_textpage().get_text_bounded().strip()) for i in range(len(pdf))]
    if facts.get("text_layer") is False and sum(chars) > 0:
        return f"the PDF has a text layer ({sum(chars)} characters)"
    if facts.get("text_layer") is True and sum(chars) < 50:
        return "the PDF has no text layer"
    for index in facts.get("pages_without_text", []):
        if chars[index] > 0:
            return f"page {index + 1} has a text layer"
    return None


@defect_check("image")
def _check_image(data: bytes, path: str, facts: dict[str, Any]) -> Optional[str]:
    from PIL import Image

    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as exc:  # noqa: BLE001 - any failure means "not a readable image"
        return None if facts.get("opens") is False else f"does not open: {exc}"
    if facts.get("opens") is False:
        return "the image still opens"
    if "frames" in facts and getattr(img, "n_frames", 1) != facts["frames"]:
        return f"{getattr(img, 'n_frames', 1)} frames, not {facts['frames']}"
    if "max_side" in facts and max(img.size) > facts["max_side"]:
        return f"image is {img.size}, larger than {facts['max_side']} px"
    if "min_side" in facts and min(img.size) < facts["min_side"]:
        return f"image is {img.size}, smaller than {facts['min_side']} px"
    return None


@defect_check("docx_pictures_only")
def _check_docx_pictures_only(data: bytes, path: str, facts: dict[str, Any]) -> Optional[str]:
    from docx import Document

    doc = Document(io.BytesIO(data))
    text = "".join(p.text for p in doc.paragraphs).strip()
    if text:
        return f"the document has body text ({len(text)} characters)"
    return None if len(doc.inline_shapes) >= 1 else "the document has no picture"


@defect_check("xlsx_shape")
def _check_xlsx_shape(data: bytes, path: str, facts: dict[str, Any]) -> Optional[str]:
    from openpyxl import load_workbook

    sheet = load_workbook(io.BytesIO(data), read_only=True).worksheets[0]
    rows, cols = 0, 0  # counted: a sheet written in streaming mode records no dimensions
    for row in sheet.iter_rows(values_only=True):
        rows += 1
        cols = max(cols, len(row))
    if rows < facts["rows"] or cols < facts["cols"]:
        return f"sheet is {rows} x {cols}, expected at least {facts['rows']} x {facts['cols']}"
    return None


def verify_defect(data: bytes, path: str, facts: dict[str, Any]) -> tuple[Optional[bool], str]:
    """Run the defect check a file names in its facts.

    Returns:
        ``(None, "")`` when the file names no check, else ``(ok, problem)``.
    """
    name = facts.get("check")
    if not name:
        return None, ""
    check = DEFECT_CHECKS.get(name)
    if check is None:
        return False, f"unknown defect check {name!r}"
    try:
        problem = check(data, path, facts)
    except Exception as exc:  # noqa: BLE001 - a crashing check is a failed check
        return False, f"{name} raised {type(exc).__name__}: {exc}"
    return (problem is None), (problem or "")
