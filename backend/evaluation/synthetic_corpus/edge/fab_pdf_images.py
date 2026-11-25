"""Fabricators for PDFs, scans and images."""

from __future__ import annotations

import io
import random
from typing import Any, Optional

from ..render import PDF_EPOCH, _find_fonts
from .cfb import build_cfb
from .fab import (
    FabContext,
    fabricator,
    images_pdf,
    jpeg_bytes,
    letter_pdf,
    letter_text,
    noise_image,
    page_images,
    png_bytes,
    scan_look,
)
from .fab_office import word6_stream
from .models import FabricatedFile
from .texts import Letter


def _paragraphs(letter: Letter) -> list[str]:
    return [b.text for b in letter.blocks if b.kind in ("header", "title", "para", "closing") and b.text]


def composed_pdf(
    ctx: FabContext,
    paragraphs: list[str],
    *,
    header: Optional[str] = None,
    footer: Optional[str] = None,
    logo: Any = None,
    image_pages: Optional[list[Any]] = None,
    user_password: Optional[str] = None,
    two_columns: bool = False,
) -> bytes:
    """A born-digital PDF assembled from parts the standard renderer does not offer.

    Args:
        ctx: Fabrication context (fonts).
        paragraphs: Body text, one paragraph each.
        header: Running page header (PDF page furniture).
        footer: Running page footer.
        logo: PIL image placed small in the top-right corner of page 1.
        image_pages: Full-page images appended after the text (scanned enclosures).
        user_password: Encrypt the file; it then opens only with this password.
        two_columns: Lay the body out in two justified columns.
    """
    from fpdf import FPDF
    from fpdf.enums import XPos, YPos

    regular, bold = _find_fonts(ctx.pdf_cfg)

    class _PDF(FPDF):
        def header(self) -> None:  # noqa: D401 - fpdf hook
            if header and not getattr(self, "_image_page", False):
                self.set_font("Body", size=8)
                self.cell(0, 5, header, align="R", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
                self.ln(4)

        def footer(self) -> None:  # noqa: D401 - fpdf hook
            if footer and not getattr(self, "_image_page", False):
                self.set_y(-12)
                self.set_font("Body", size=8)
                self.cell(0, 6, footer, align="C")

    pdf = _PDF(format="A4")
    pdf.set_creation_date(PDF_EPOCH)
    pdf.set_margins(20, 18, 20)
    pdf.set_auto_page_break(True, margin=18)
    pdf.add_font("Body", "", regular)
    pdf.add_font("Body", "B", bold)
    if user_password:
        pdf.set_encryption(owner_password="kanzlei-owner", user_password=user_password)
    pdf.add_page()
    if logo is not None:
        pdf.image(logo, x=160, y=10, w=28)
    pdf.set_font("Body", size=ctx.pdf_cfg.font_size)
    line_h = ctx.pdf_cfg.font_size * 0.5
    if two_columns:
        with pdf.text_columns(ncols=2, gutter=8, text_align="J") as cols:
            for p in paragraphs:
                cols.write(p)
                cols.ln()
                cols.ln()
    else:
        for p in paragraphs:
            pdf.multi_cell(0, line_h, p, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.ln(line_h * 0.4)
    for img in image_pages or []:
        pdf._image_page = True  # type: ignore[attr-defined]
        pdf.add_page()
        pdf.image(img, x=0, y=0, w=210)
    return bytes(pdf.output())


def photo_image(rng: random.Random, width: int, height: int) -> Any:
    """A picture without any text: sky gradient, ground, a few coloured shapes and sensor noise."""
    from PIL import Image, ImageDraw, ImageFilter

    small_w, small_h = max(64, width // 8), max(48, height // 8)
    sky = Image.linear_gradient("L").resize((small_w, small_h))
    img = Image.merge("RGB", (sky.point(lambda v: 90 + v // 3), sky.point(lambda v: 120 + v // 3), sky.point(lambda v: 170 + v // 4)))
    draw = ImageDraw.Draw(img)
    horizon = int(small_h * rng.uniform(0.5, 0.7))
    draw.rectangle([0, horizon, small_w, small_h], fill=(rng.randint(60, 110), rng.randint(90, 130), rng.randint(40, 80)))
    for _ in range(rng.randint(4, 9)):
        x, y = rng.randint(0, small_w), rng.randint(horizon - small_h // 4, small_h)
        w, h = rng.randint(small_w // 12, small_w // 4), rng.randint(small_h // 10, small_h // 3)
        colour = (rng.randint(40, 220), rng.randint(40, 200), rng.randint(40, 200))
        (draw.ellipse if rng.random() < 0.5 else draw.rectangle)([x, y - h, x + w, y], fill=colour)
    img = img.resize((width, height), Image.BICUBIC).filter(ImageFilter.GaussianBlur(max(1.0, width / 900)))
    return Image.blend(img, noise_image((width, height), 18, rng).convert("RGB"), 0.08)


def phone_photo(ctx: FabContext, page: Any, long_side: int = 3264) -> Any:
    """A page photographed by hand: perspective, a desk around it, uneven light."""
    from PIL import Image, ImageFilter

    rng = ctx.rng
    scale = long_side / max(page.size) * 0.86
    sheet = page.convert("RGB").resize((int(page.width * scale), int(page.height * scale)), Image.BICUBIC)
    w, h = int(sheet.width / 0.86), int(sheet.height / 0.9)
    desk = Image.new("RGB", (w, h), (rng.randint(95, 130), rng.randint(70, 95), rng.randint(45, 70)))
    desk.paste(sheet, ((w - sheet.width) // 2, (h - sheet.height) // 2))
    dx, dy = int(w * rng.uniform(0.02, 0.05)), int(h * rng.uniform(0.01, 0.03))
    quad = (dx, dy, 0, h, w, h - dy, w - dx, 0)  # corners of the source seen by the camera
    shot = desk.transform((w, h), Image.QUAD, quad, resample=Image.BICUBIC)
    shade = Image.linear_gradient("L").rotate(rng.choice([0, 90, 180, 270])).resize((w, h)).point(lambda v: 150 + v * 105 // 255)
    shot = Image.composite(shot, Image.new("RGB", (w, h), (20, 18, 15)), shade)
    return shot.filter(ImageFilter.GaussianBlur(1.1))


def firm_logo(ctx: FabContext, width: int = 194, height: int = 109) -> Any:
    """A small letterhead logo with the firm's initials."""
    from PIL import Image, ImageDraw, ImageFont

    _regular, bold = _find_fonts(ctx.pdf_cfg)
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([4, 4, width - 5, height - 5], outline=(20, 50, 110), width=3)
    initials = "".join(part[0] for part in ctx.firm.name.replace("&", " ").split()[:2]).upper()
    draw.text((width // 2, height // 2), initials, font=ImageFont.truetype(bold, int(height * 0.5)), fill=(20, 50, 110), anchor="mm")
    return img


def _scan_pages(ctx: FabContext, letter: Letter, *, dpi: int = 150, rotate: Optional[float] = None, max_pages: int = 4) -> list[Any]:
    return [scan_look(img, ctx.rng, ctx.scan_cfg, rotate=rotate) for img in page_images(ctx, letter.blocks, dpi=dpi, max_pages=max_pages)]


# ─── PDFs ────────────────────────────────────────────────────────────────────


@fabricator("pdf_text")
def pdf_text(ctx: FabContext) -> list[FabricatedFile]:
    """A born-digital PDF (control)."""
    letter = ctx.letter(kind=ctx.param("kind"), paragraphs=ctx.param("paragraphs", 3))
    return [FabricatedFile(name=f"{letter.filename_stem}.pdf", data=letter_pdf(ctx, letter), probes=letter.probes,
                           text=letter_text(letter), mtime_iso=letter.doc_date.isoformat(), facts={"check": "pdf", "text_layer": True})]


@fabricator("pdf_image_only")
def pdf_image_only(ctx: FabContext) -> list[FabricatedFile]:
    """A pure scan: every page is one image, there is no text layer.

    ``params``: ``rotate`` (degrees, e.g. 180 for a page fed upside down), ``dpi``, ``bilevel`` (1-bit fax
    scan, stored with CCITT compression), ``kind`` and ``paragraphs`` of the letter.
    """
    letter = ctx.letter(kind=ctx.param("kind", "beschluss"), paragraphs=ctx.param("paragraphs", 4))
    dpi = int(ctx.param("dpi", 150))
    rotate = ctx.param("rotate")
    pages = page_images(ctx, letter.blocks, dpi=dpi, max_pages=int(ctx.param("max_pages", 4)))
    if rotate in (90, 180, 270):
        pages = [scan_look(p, ctx.rng, ctx.scan_cfg).rotate(rotate, expand=True) for p in pages]
    else:
        pages = [scan_look(p, ctx.rng, ctx.scan_cfg) for p in pages]
    bilevel = bool(ctx.param("bilevel", False))
    if bilevel:
        pages = [p.point(lambda v: 255 if v > 150 else 0).convert("1") for p in pages]
    data = images_pdf(pages, dpi=dpi, keep_mode=bilevel)
    suffix = " (Fax)" if bilevel else " (Scan)"
    return [FabricatedFile(name=f"{letter.filename_stem}{suffix}.pdf", data=data, probes=letter.probes, text=letter_text(letter),
                           mtime_iso=letter.doc_date.isoformat(),
                           facts={"check": "pdf", "text_layer": False, "pages": len(pages),
                                  **({"contains_filter": "CCITTFaxDecode"} if bilevel else {})})]


@fabricator("pdf_blank_scan")
def pdf_blank_scan(ctx: FabContext) -> list[FabricatedFile]:
    """A scan without any text: empty back sides of a duplex scan, or photos (``params.photos``)."""
    from PIL import Image

    if ctx.param("photos", False):
        pages = [photo_image(ctx.rng, 1600, 1200) for _ in range(3)]
        return [FabricatedFile(name=f"Lichtbilder {ctx.matter.number}.pdf", data=images_pdf(pages, keep_mode=True),
                               facts={"check": "pdf", "text_layer": False, "pages": 3})]
    pages = [scan_look(Image.new("L", (1240, 1754), 250), ctx.rng, ctx.scan_cfg) for _ in range(2)]
    return [FabricatedFile(name=f"Scan {ctx.matter.number} Rückseiten.pdf", data=images_pdf(pages),
                           facts={"check": "pdf", "text_layer": False, "pages": 2})]


@fabricator("pdf_password")
def pdf_password(ctx: FabContext) -> list[FabricatedFile]:
    """A PDF that opens only with a password."""
    letter = ctx.letter()
    data = composed_pdf(ctx, _paragraphs(letter), user_password="nur-fuer-mandant")
    return [FabricatedFile(name=f"{letter.filename_stem} (geschützt).pdf", data=data, mtime_iso=letter.doc_date.isoformat(),
                           facts={"check": "pdf", "opens": False, "error_contains": "password"})]


@fabricator("pdf_corrupt")
def pdf_corrupt(ctx: FabContext) -> list[FabricatedFile]:
    """A damaged PDF; ``params.kind``: ``truncated`` (cut off), ``noise`` (binary noise), ``header_only`` (a
    PDF header over garbage) or ``word`` (a Word binary under a ``.pdf`` name)."""
    kind = ctx.param("kind", "truncated")
    letter = ctx.letter(paragraphs=8)
    full = letter_pdf(ctx, letter)
    if kind == "truncated":
        data = full[: len(full) // 3]
    elif kind == "noise":
        data = bytes(ctx.rng.randrange(256) for _ in range(40_000))
    elif kind == "header_only":
        data = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n" + bytes(ctx.rng.randrange(256) for _ in range(40_000))
    elif kind == "word":
        data = build_cfb({"WordDocument": word6_stream(letter_text(letter))})
    else:
        raise ValueError(f"unknown kind {kind!r}")
    return [FabricatedFile(name=f"{letter.filename_stem} ({kind}).pdf", data=data, mtime_iso=letter.doc_date.isoformat(),
                           facts={"check": "pdf", "opens": False})]


@fabricator("pdf_mixed_text_scan")
def pdf_mixed_text_scan(ctx: FabContext) -> list[FabricatedFile]:
    """A typed cover letter followed by a scanned enclosure in one PDF."""
    cover, enclosure = ctx.letter("cover", "mahnschreiben"), ctx.letter("enclosure", "beschluss")
    data = composed_pdf(ctx, _paragraphs(cover), image_pages=_scan_pages(ctx, enclosure, max_pages=2))
    return [FabricatedFile(name=f"{cover.filename_stem} samt Beilage.pdf", data=data, probes=cover.probes + enclosure.probes,
                           text=letter_text(cover), mtime_iso=cover.doc_date.isoformat(),
                           facts={"check": "pdf", "pages_without_text": [1]})]


@fabricator("pdf_logo_bitmap")
def pdf_logo_bitmap(ctx: FabContext) -> list[FabricatedFile]:
    """A born-digital letter with a small bitmap logo in the corner."""
    letter = ctx.letter("main", "mahnschreiben")
    data = composed_pdf(ctx, _paragraphs(letter), logo=firm_logo(ctx))
    return [FabricatedFile(name=f"{letter.filename_stem}.pdf", data=data, probes=letter.probes, text=letter_text(letter),
                           mtime_iso=letter.doc_date.isoformat(), facts={"check": "pdf", "text_layer": True})]


@fabricator("pdf_page_furniture")
def pdf_page_furniture(ctx: FabContext) -> list[FabricatedFile]:
    """A court filing whose case number and filing stamp exist only in the running header and footer."""
    letter = ctx.letter("main", "schriftsatz", paragraphs=14)
    stamp = f"Hinterlegt am {letter.doc_date.strftime('%d.%m.%Y')} - {ctx.rng.randint(10, 99)}:{ctx.rng.randint(10, 59)}"
    iban = ctx.matter.client.iban
    data = composed_pdf(ctx, [p for p in _paragraphs(letter) if "GZ " not in p], header=f"GZ {ctx.matter.case_number}",
                        footer=f"{stamp} · IBAN {iban}")
    return [FabricatedFile(name=f"{letter.filename_stem}.pdf", data=data, probes=letter.probes,
                           optional_probes=[ctx.matter.case_number, stamp.split(" - ")[0]], text=letter_text(letter),
                           mtime_iso=letter.doc_date.isoformat(), facts={"check": "pdf", "text_layer": True})]


@fabricator("pdf_two_columns")
def pdf_two_columns(ctx: FabContext) -> list[FabricatedFile]:
    """A born-digital filing with a justified two-column body."""
    letter = ctx.letter("main", "schriftsatz", paragraphs=10)
    data = composed_pdf(ctx, _paragraphs(letter), two_columns=True)
    # A phrase of consecutive words is lost when the two columns are read line by line across the page.
    phrase = " ".join(next(b.text for b in letter.blocks if b.kind == "para" and "Zum Beweis" in b.text).split()[:9])
    return [FabricatedFile(name=f"{letter.filename_stem} (zweispaltig).pdf", data=data, probes=letter.probes + [phrase],
                           text=letter_text(letter), mtime_iso=letter.doc_date.isoformat(), facts={"check": "pdf", "text_layer": True})]


@fabricator("pdf_long_scan")
def pdf_long_scan(ctx: FabContext) -> list[FabricatedFile]:
    """A long pure scan (``params.pages`` pages); the probes sit on the first and the last page."""
    pages_wanted = int(ctx.param("pages", 60))
    first, last = ctx.letter("first", "schriftsatz"), ctx.letter("last", "beschluss")
    filler = ctx.letter("filler", "protokoll", paragraphs=6)
    filler_page = _scan_pages(ctx, filler, max_pages=1)[0]
    pages = _scan_pages(ctx, first, max_pages=1) + [filler_page] * max(0, pages_wanted - 2) + _scan_pages(ctx, last, max_pages=1)
    return [FabricatedFile(name=f"Akt {ctx.matter.number} gesamt (Scan).pdf", data=images_pdf(pages), probes=first.probes + last.probes,
                           mtime_iso=last.doc_date.isoformat(), facts={"check": "pdf", "text_layer": False, "pages": len(pages)})]


# ─── images ──────────────────────────────────────────────────────────────────


@fabricator("image_scan_page")
def image_scan_page(ctx: FabContext) -> list[FabricatedFile]:
    """One scanned page as an image file; ``params.format``: jpg, png, bmp, webp, tif or gif."""
    fmt = ctx.param("format", "jpg")
    letter = ctx.letter(kind=ctx.param("kind"))
    dpi = int(ctx.param("dpi", 150))
    img = _scan_pages(ctx, letter, dpi=dpi, max_pages=1)[0]
    buf = io.BytesIO()
    if fmt == "jpg":
        data = jpeg_bytes(img, ctx.scan_cfg.jpeg_quality, dpi)
    else:
        pil_format = {"png": "PNG", "bmp": "BMP", "webp": "WEBP", "tif": "TIFF", "gif": "GIF"}[fmt]
        img.save(buf, pil_format)
        data = buf.getvalue()
    return [FabricatedFile(name=f"{letter.filename_stem}.{fmt}", data=data, probes=letter.probes, text=letter_text(letter),
                           mtime_iso=letter.doc_date.isoformat(), facts={"check": "image", "min_side": 600})]


@fabricator("image_scan_with_phrases")
def image_scan_with_phrases(ctx: FabContext) -> list[FabricatedFile]:
    """A scanned page carrying phrases OCR is known to damage (``params.phrases``); each phrase is a probe.

    ``params.heading`` sets the phrases as bold headings instead of running text.
    """
    from ..render import Block

    letter = ctx.letter("main", "schriftsatz")
    phrases = [str(p) for p in ctx.param("phrases", [])]
    if ctx.param("heading", False):
        extra = [Block("heading", p) for p in phrases]
    else:
        extra = [Block("para", "Rechtsgrundlagen und Angaben: " + "; ".join(phrases) + ".")]
    blocks = letter.blocks[:-3] + extra + letter.blocks[-3:]
    dpi = int(ctx.param("dpi", 200))
    img = scan_look(page_images(ctx, blocks, dpi=dpi, max_pages=1)[0], ctx.rng, ctx.scan_cfg)
    return [FabricatedFile(name=f"{letter.filename_stem} ({ctx.case.id}).jpg", data=jpeg_bytes(img, 75, dpi),
                           probes=letter.probes + phrases, mtime_iso=letter.doc_date.isoformat(), facts={"check": "image", "min_side": 600})]


@fabricator("image_tiny")
def image_tiny(ctx: FabContext) -> list[FabricatedFile]:
    """Page furniture saved as files: a letterhead logo, a spacer line and a 16-pixel button."""
    from PIL import Image

    spacer = io.BytesIO()
    Image.new("P", (1200, 25), 0).save(spacer, "GIF")
    button = io.BytesIO()
    Image.new("RGB", (16, 16), (200, 30, 30)).save(button, "PNG")
    return [
        FabricatedFile(name="image001.png", data=png_bytes(firm_logo(ctx)), facts={"check": "image", "max_side": 200}),
        FabricatedFile(name="spacer.gif", data=spacer.getvalue(), facts={"check": "size", "max": 1024}),
        FabricatedFile(name="button_pdf.png", data=button.getvalue(), facts={"check": "image", "max_side": 16}),
    ]


@fabricator("image_photo_no_text")
def image_photo_no_text(ctx: FabContext) -> list[FabricatedFile]:
    """Photos without any text: a small one and a 12-megapixel one."""
    small, large = photo_image(ctx.rng, 640, 480), photo_image(ctx.rng, 4000, 3000)
    return [
        FabricatedFile(name=f"IMG_{ctx.rng.randint(1000, 9999)}.jpg", data=jpeg_bytes(small, 80, 72), facts={"check": "image", "min_side": 480}),
        FabricatedFile(name=f"IMG_{ctx.rng.randint(1000, 9999)}.JPG", data=jpeg_bytes(large, 82, 72), facts={"check": "image", "min_side": 3000}),
    ]


@fabricator("image_phone_photo_letter")
def image_phone_photo_letter(ctx: FabContext) -> list[FabricatedFile]:
    """A letter photographed with a phone: 8 megapixels, perspective, uneven light."""
    letter = ctx.letter("main", "mahnschreiben")
    shot = phone_photo(ctx, page_images(ctx, letter.blocks, dpi=200, max_pages=1)[0])
    return [FabricatedFile(name=f"WhatsApp Image {letter.doc_date.isoformat()} at 14.{ctx.rng.randint(10, 59)}.jpeg",
                           data=jpeg_bytes(shot, 70, 72), probes=letter.probes, text=letter_text(letter),
                           mtime_iso=letter.doc_date.isoformat(), facts={"check": "image", "min_side": 2000})]


@fabricator("image_container_quirk")
def image_container_quirk(ctx: FabContext) -> list[FabricatedFile]:
    """A readable scan in a container Docling refuses; ``params.kind``: ``mpo`` (multi-picture JPEG) or
    ``zero_dpi`` (a 0 x 0 DPI tag)."""
    kind = ctx.param("kind", "mpo")
    letter = ctx.letter()
    img = _scan_pages(ctx, letter, max_pages=1)[0].convert("RGB")
    buf = io.BytesIO()
    if kind == "mpo":
        img.save(buf, "MPO", save_all=True, append_images=[img.resize((320, 452))], quality=75)
        facts: dict[str, Any] = {"check": "image", "frames": 2}
    else:
        img.save(buf, "JPEG", quality=75, dpi=(0, 0))
        facts = {"check": "image", "min_side": 600}
    return [FabricatedFile(name=f"{letter.filename_stem} ({kind}).jpg", data=buf.getvalue(), probes=letter.probes,
                           text=letter_text(letter), mtime_iso=letter.doc_date.isoformat(), facts=facts)]


@fabricator("tiff_multipage")
def tiff_multipage(ctx: FabContext) -> list[FabricatedFile]:
    """A multi-page TIFF scan; every page carries its own probes."""
    letters = [ctx.letter(f"page{i}", kind) for i, kind in enumerate(["mahnschreiben", "beschluss", "vollmacht"], start=1)]
    pages = [_scan_pages(ctx, letter, dpi=200, max_pages=1)[0] for letter in letters]
    buf = io.BytesIO()
    pages[0].save(buf, "TIFF", save_all=True, append_images=pages[1:], compression="tiff_lzw", dpi=(200, 200))
    return [FabricatedFile(name=f"Scan {ctx.matter.number} Beilagen A-C.tif", data=buf.getvalue(),
                           probes=[p for letter in letters for p in letter.probes], mtime_iso=letters[0].doc_date.isoformat(),
                           facts={"check": "image", "frames": 3})]


@fabricator("gif_animated")
def gif_animated(ctx: FabContext) -> list[FabricatedFile]:
    """An animated GIF whose every frame is the same text page (a saved web animation)."""
    from PIL import ImageDraw

    letter = ctx.letter("main", "protokoll")
    base = page_images(ctx, letter.blocks, dpi=100, max_pages=1)[0].convert("P")
    frames = []
    for i in range(int(ctx.param("frames", 12))):
        frame = base.copy()
        ImageDraw.Draw(frame).rectangle([20 + i * 30, 20, 60 + i * 30, 40], fill=0)
        frames.append(frame)
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=120, loop=0)
    return [FabricatedFile(name=f"{letter.filename_stem}.gif", data=buf.getvalue(), probes=letter.probes,
                           mtime_iso=letter.doc_date.isoformat(), facts={"check": "image", "frames": len(frames)})]


@fabricator("image_not_an_image")
def image_not_an_image(ctx: FabContext) -> list[FabricatedFile]:
    """Web-page debris under an image name: a style sheet and a script saved as ``.gif``, and a cut-off JPEG."""
    css = ("body{font-family:Arial,Helvetica,sans-serif;margin:0;padding:0}\n"
           + "\n".join(f".nav{i} a:hover{{color:#{i * 37 % 4096:03x};text-decoration:underline}}" for i in range(40))).encode("ascii")
    js = ("function trackClick(id){var img=new Image();img.src='/count?id='+id+'&t='+(new Date()).getTime();}\n" * 12).encode("ascii")
    letter = ctx.letter()
    jpg = jpeg_bytes(_scan_pages(ctx, letter, max_pages=1)[0])
    return [
        FabricatedFile(name="style.gif", data=css, role="css", facts={"check": "image", "opens": False}),
        FabricatedFile(name="counter.gif", data=js, role="script", facts={"check": "image", "opens": False}),
        FabricatedFile(name=f"{letter.filename_stem} (abgebrochen).jpg", data=jpg[: len(jpg) // 4], role="truncated",
                       facts={"check": "image", "opens": False}),
    ]
