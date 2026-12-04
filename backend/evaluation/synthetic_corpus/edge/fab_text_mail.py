"""Fabricators for e-mail, DOS-era and plain-text files, web pages and media stubs."""

from __future__ import annotations

import gzip
import io
import struct
import wave
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Optional

from .cfb import build_cfb
from .fab import (
    FabContext,
    fabricator,
    jpeg_bytes,
    letter_pdf,
    letter_text,
    page_images,
    scan_look,
    umlaut_probe,
)
from .fab_office import rtf_bytes
from .models import FabricatedFile
from .texts import Letter

# ─── Outlook .msg ────────────────────────────────────────────────────────────

_PT_LONG, _PT_SYSTIME, _PT_UNICODE, _PT_BINARY = 0x0003, 0x0040, 0x001F, 0x0102


def _filetime(moment: datetime) -> int:
    return int((moment - datetime(1601, 1, 1, tzinfo=timezone.utc)).total_seconds() * 10_000_000)


class _MapiObject:
    """Collects the properties of one MAPI object (message, recipient or attachment)."""

    def __init__(self, prefix: str, header: bytes) -> None:
        self.prefix = prefix
        self.header = header
        self.entries: list[bytes] = []
        self.streams: dict[str, bytes] = {}

    def text(self, prop_id: int, value: str, *, keep_nul: bool = False) -> None:
        raw = value.encode("utf-16-le") + (b"\x00\x00" if keep_nul else b"")
        self.streams[f"{self.prefix}__substg1.0_{prop_id:04X}001F"] = raw
        self.entries.append(struct.pack("<IIII", (prop_id << 16) | _PT_UNICODE, 6, len(raw) + 2, 0))

    def binary(self, prop_id: int, value: bytes) -> None:
        self.streams[f"{self.prefix}__substg1.0_{prop_id:04X}0102"] = value
        self.entries.append(struct.pack("<IIII", (prop_id << 16) | _PT_BINARY, 6, len(value), 0))

    def long(self, prop_id: int, value: int) -> None:
        self.entries.append(struct.pack("<IIII", (prop_id << 16) | _PT_LONG, 6, value, 0))

    def time(self, prop_id: int, moment: datetime) -> None:
        self.entries.append(struct.pack("<IIQ", (prop_id << 16) | _PT_SYSTIME, 6, _filetime(moment)))

    def finish(self) -> dict[str, bytes]:
        return {**self.streams, f"{self.prefix}__properties_version1.0": self.header + b"".join(self.entries)}


def msg_bytes(
    *,
    subject: str,
    sender: tuple[str, str],
    recipients: list[tuple[str, str]],
    body: str,
    sent: datetime,
    attachments: Optional[list[tuple[str, bytes, str]]] = None,
    subject_keeps_terminator: bool = False,
    with_property_stream: bool = True,
) -> bytes:
    """An Outlook ``.msg`` file (MS-OXMSG): Unicode properties, recipients and by-value attachments.

    Args:
        subject: Subject line.
        sender: ``(display name, address)``.
        recipients: ``(display name, address)`` of the To recipients.
        body: Plain-text body.
        sent: Time the message was sent (timezone-aware).
        attachments: ``(file name, content, MIME type)`` each.
        subject_keeps_terminator: Store the subject with its NUL terminator inside the stream, as some
            exporters do.
        with_property_stream: False leaves the top-level property stream out (a damaged export).
    """
    attachments = attachments or []
    top = _MapiObject("", b"\x00" * 8 + struct.pack("<IIII", len(recipients), len(attachments), len(recipients),
                                                       len(attachments)) + b"\x00" * 8)
    top.text(0x001A, "IPM.Note")
    top.text(0x0037, subject, keep_nul=subject_keeps_terminator)
    top.text(0x0070, subject)
    top.text(0x0E1D, subject)
    top.text(0x0C1A, sender[0])
    top.text(0x0C1E, "SMTP")
    top.text(0x0C1F, sender[1])
    top.text(0x5D01, sender[1])
    top.text(0x0E04, "; ".join(name for name, _ in recipients))
    top.text(0x1000, body)
    top.time(0x0039, sent)
    top.time(0x0E06, sent)
    top.long(0x0E07, 0x01)  # read, sent
    top.long(0x340D, 0x00040000)  # the store keeps strings as Unicode
    top.long(0x3FDE, 65001)
    streams = top.finish()
    if not with_property_stream:
        del streams["__properties_version1.0"]
    for index, (name, address) in enumerate(recipients):
        recipient = _MapiObject(f"__recip_version1.0_#{index:08X}/", b"\x00" * 8)
        recipient.long(0x0C15, 1)
        recipient.long(0x3000, index)
        recipient.text(0x3001, name)
        recipient.text(0x3002, "SMTP")
        recipient.text(0x3003, address)
        recipient.text(0x39FE, address)
        streams.update(recipient.finish())
    for index, (filename, data, mime) in enumerate(attachments):
        attachment = _MapiObject(f"__attach_version1.0_#{index:08X}/", b"\x00" * 8)
        attachment.long(0x3705, 1)  # attached by value
        attachment.long(0x0E21, index)
        attachment.long(0x370B, 0xFFFFFFFF)
        attachment.binary(0x3701, data)
        attachment.text(0x3707, filename)
        attachment.text(0x3704, filename[:8] + filename[filename.rfind("."):])
        attachment.text(0x3703, filename[filename.rfind("."):])
        attachment.text(0x370E, mime)
        attachment.text(0x3001, filename)
        streams.update(attachment.finish())
    name = "Kanzlei-Akt".encode("utf-16-le")
    streams["__nameid_version1.0/__substg1.0_00020102"] = bytes.fromhex("0820060000000000C000000000000046")
    streams["__nameid_version1.0/__substg1.0_00030102"] = struct.pack("<IHH", 0, (3 << 1) | 1, 0)
    streams["__nameid_version1.0/__substg1.0_00040102"] = struct.pack("<I", len(name)) + name + b"\x00" * (-len(name) % 4)
    return build_cfb(streams, root_clsid=bytes.fromhex("0b0d020000000000c000000000000046"))


def _mail_parts(ctx: FabContext, letter: Letter) -> tuple[str, tuple[str, str], list[tuple[str, str]], str, datetime]:
    lawyer, client = ctx.matter.lawyer, ctx.matter.client
    body = "\n\n".join(b.text for b in letter.blocks if b.kind in ("para", "closing"))
    sent = datetime(letter.doc_date.year, letter.doc_date.month, letter.doc_date.day, ctx.rng.randint(8, 17),
                    ctx.rng.randint(0, 59), tzinfo=timezone.utc)
    subject = f"{ctx.matter.number} - {letter.title}"
    return subject, (lawyer.full_name, lawyer.email), [(client.name, client.email)], body, sent


def _eml(subject: str, sender: tuple[str, str], recipients: list[tuple[str, str]], body: Optional[str], sent: datetime,
         *, html: Optional[str] = None, attachments: Optional[list[tuple[str, bytes, str]]] = None) -> bytes:
    msg = EmailMessage()
    msg["From"] = f"{sender[0]} <{sender[1]}>"
    msg["To"] = ", ".join(f"{n} <{a}>" for n, a in recipients)
    msg["Subject"] = subject
    msg["Date"] = format_datetime(sent)
    if body is not None:
        msg.set_content(body, charset="utf-8")
        if html is not None:
            msg.add_alternative(html, subtype="html")
    elif html is not None:
        msg.set_content(html, subtype="html", charset="utf-8")
    for name, data, mime in attachments or []:
        maintype, subtype = mime.split("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return _mime_bytes(msg)


def _mime_bytes(msg: EmailMessage) -> bytes:
    """Serialise with fixed multipart boundaries (the library draws random ones)."""
    for index, part in enumerate(msg.walk()):
        if part.is_multipart():
            part.set_boundary(f"=_Part_{index:03d}_Kanzlei_Edge")
    return bytes(msg)


def _attachment_set(ctx: FabContext) -> tuple[list[tuple[str, bytes, str]], list[str]]:
    """A typed PDF and a scanned page to attach, with the probes only they contain."""
    typed, scanned = ctx.letter("attachment-pdf", "schriftsatz"), ctx.letter("attachment-scan", "beschluss")
    scan = scan_look(page_images(ctx, scanned.blocks, max_pages=1)[0], ctx.rng, ctx.scan_cfg)
    return ([(f"{typed.filename_stem}.pdf", letter_pdf(ctx, typed), "application/pdf"),
             (f"{scanned.filename_stem}.jpg", jpeg_bytes(scan), "image/jpeg")], typed.probes + scanned.probes)


@fabricator("mail")
def mail(ctx: FabContext) -> list[FabricatedFile]:
    """One e-mail. ``params``: ``container`` (``eml`` or ``msg``), ``extension`` (default = container),
    ``body`` (``plain``, ``html`` or ``none``), ``attachments`` (bool), ``subject_nul`` (bool),
    ``property_stream`` (bool, ``.msg`` only)."""
    container = ctx.param("container", "eml")
    extension = ctx.param("extension", f".{container}")
    body_kind = ctx.param("body", "plain")
    letter = ctx.letter("main", "mahnschreiben")
    subject, sender, recipients, body, sent = _mail_parts(ctx, letter)
    attachments, attachment_probes = _attachment_set(ctx) if ctx.param("attachments", False) else ([], [])
    html = "<html><body>" + "".join(f"<p>{p}</p>" for p in body.split("\n\n")) + "</body></html>"
    probes = list(letter.probes)
    if container == "msg":
        data = msg_bytes(subject=subject, sender=sender, recipients=recipients, body="" if body_kind == "none" else body,
                         sent=sent, attachments=attachments, subject_keeps_terminator=bool(ctx.param("subject_nul", False)),
                         with_property_stream=bool(ctx.param("property_stream", True)))
        facts = {"check": "ole_streams", "streams": ["__substg1.0_0037001F"]}
    else:
        data = _eml(subject, sender, recipients, body if body_kind == "plain" else None, sent,
                    html=html if body_kind == "html" else None, attachments=attachments)
        facts = {"check": "contains", "hex": b"Subject:".hex()}
    if body_kind == "none":
        probes = []
    name = f"{letter.doc_date.isoformat()} {subject}"[:80].replace("/", "-") + extension
    return [FabricatedFile(name=name, data=data, probes=probes, optional_probes=attachment_probes, text=body,
                           mtime_iso=letter.doc_date.isoformat(), facts=facts)]


@fabricator("mail_empty")
def mail_empty(ctx: FabContext) -> list[FabricatedFile]:
    """E-mails without any content: an ``.eml`` with a technical header only and a ``.msg`` with empty properties."""
    eml = b"X-Mailer: Microsoft Outlook 16.0\r\nMIME-Version: 1.0\r\n\r\n"
    msg = _MapiObject("", b"\x00" * 32)
    msg.text(0x001A, "IPM.Note")
    rtf = rb"{\rtf1\ansi\ansicpg1252\deff0{\fonttbl{\f0\fswiss Arial;}}\pard\plain\f0\fs20\par}"
    # An RTF body without text, stored uncompressed (the "MELA" container of MS-OXRTFCP)
    msg.binary(0x1009, struct.pack("<IIII", len(rtf) + 12, len(rtf), 0x414C454D, 0) + rtf)
    streams = msg.finish()
    streams["__nameid_version1.0/__substg1.0_00020102"] = b"\x00" * 16
    streams["__nameid_version1.0/__substg1.0_00030102"] = struct.pack("<IHH", 0, 7, 0)
    streams["__nameid_version1.0/__substg1.0_00040102"] = struct.pack("<I", 2) + b"a\x00\x00\x00"
    return [FabricatedFile(name="Unbenannt.eml", data=eml, role="eml", facts={"check": "size", "max": 200}),
            FabricatedFile(name="Unbenannt.msg", data=build_cfb(streams), role="msg",
                           facts={"check": "ole_streams", "streams": ["__properties_version1.0"]})]


@fabricator("mail_not_a_message")
def mail_not_a_message(ctx: FabContext) -> list[FabricatedFile]:
    """A ``.msg`` name over bytes that are not an Outlook container."""
    return [FabricatedFile(name=f"Nachricht {ctx.matter.number}.msg", data=bytes(ctx.rng.randrange(256) for _ in range(5000)),
                           facts={"check": "size", "min": 4000})]


@fabricator("mail_attachment_also_saved")
def mail_attachment_also_saved(ctx: FabContext) -> list[FabricatedFile]:
    """An e-mail with a PDF attachment, and the same PDF saved next to it as its own file."""
    letter = ctx.letter("main", "mahnschreiben")
    subject, sender, recipients, body, sent = _mail_parts(ctx, letter)
    attached = ctx.letter("attachment", "schriftsatz")
    pdf = letter_pdf(ctx, attached)
    name = f"{attached.filename_stem}.pdf"
    eml = _eml(subject, sender, recipients, body, sent, attachments=[(name, pdf, "application/pdf")])
    return [FabricatedFile(name=f"{letter.doc_date.isoformat()} {subject}"[:80] + ".eml", data=eml, role="mail",
                           probes=letter.probes, optional_probes=attached.probes, mtime_iso=letter.doc_date.isoformat()),
            FabricatedFile(name=name, data=pdf, role="saved", probes=attached.probes, subfolder="Anhänge",
                           mtime_iso=attached.doc_date.isoformat())]


# ─── DOS-era and custom text formats ─────────────────────────────────────────


def dos_text_bytes(text: str) -> bytes:
    """Text as the DOS word processor of old Austrian practices stored it.

    ASCII as is, every other letter as its cp437 byte between ``0xE1`` markers, HP PCL printer
    escapes at the start and the end, CR LF line ends and a few formatting bytes.
    """
    out = bytearray(b"\x1bE\x1b&l0O\x1b(10U\x1b(s0p10h12v0s0b3T")
    for index, line in enumerate(text.replace("§", "Par.").replace("·", "-").split("\n")):
        if index == 0:
            out += b"\x02"  # bold on
        for ch in line:
            if 0x20 <= ord(ch) <= 0x7E:
                out.append(ord(ch))
            else:
                try:
                    out += b"\xe1" + ch.encode("cp437") + b"\xe1"
                except UnicodeEncodeError:
                    out += b"?"
        if index == 0:
            out += b"\x03"
        out += b"\r\n"
    return bytes(out + b"\x0c\x1bE")


@fabricator("legacy_text")
def legacy_text(ctx: FabContext) -> list[FabricatedFile]:
    """A file of a discontinued text system. ``params.format``: ``dos`` (with ``extension`` such as ``.as``),
    ``dss_audio``, ``wvb_text``, ``wvb_rtf``, ``mtt`` or ``mac_roman``."""
    fmt = ctx.param("format", "dos")
    letter = ctx.letter(kind=ctx.param("kind"))
    text = letter_text(letter)
    stem = f"{ctx.matter.client.name.split(' ')[-1][:8].upper()}{ctx.rng.randint(1, 99):02d}"
    probes = list(letter.probes)
    if fmt == "dos":
        out = []
        for index, extension in enumerate(ctx.param("extensions", [".as"])):
            one = ctx.letter(f"dos{index}")
            one_text = letter_text(one)
            out.append(FabricatedFile(name=f"{stem[:6]}{index + 1:02d}{extension}", data=dos_text_bytes(one_text),
                                      probes=one.probes + umlaut_probe(one_text), text=one_text, mtime_iso=f"{1994 + index}-03-14",
                                      facts={"check": "contains", "hex": "e181e1"}))
        return out
    if fmt == "dss_audio":
        return [FabricatedFile(name=f"DS{ctx.rng.randint(100000, 999999)}.dss", data=b"\x02dss" + bytes(ctx.rng.randrange(256) for _ in range(20_000)),
                               facts={"check": "magic", "hex": "02647373"})]
    if fmt == "wvb_text":
        return [FabricatedFile(name=f"{stem}.wvb", data=text.replace("\n", "\r\n").encode("cp1252", "replace"), probes=probes + umlaut_probe(text),
                               text=text, facts={"check": "not_utf8"})]
    if fmt == "wvb_rtf":
        return [FabricatedFile(name=f"{stem}.wvb", data=rtf_bytes(text), probes=probes + umlaut_probe(text), text=text,
                               facts={"check": "magic", "hex": b"{\\rtf".hex()})]
    if fmt == "mtt":
        html = ("<html><head><meta http-equiv=\"Content-Type\" content=\"text/html; charset=iso-8859-1\"><title>%s</title></head>"
                "<body><h1>%s</h1>%s</body></html>") % (letter.title, letter.title, "".join(f"<p>{line}</p>" for line in text.split("\n") if line.strip()))
        return [FabricatedFile(name=f"Muster {letter.title}.mtt"[:60], data=gzip.compress(html.encode("latin-1", "replace"), mtime=0),
                               probes=probes, text=text, facts={"check": "magic", "hex": "1f8b"})]
    if fmt == "mac_roman":
        return [FabricatedFile(name=f"{letter.filename_stem} (Mac).txt", data=text.replace("\n", "\r").encode("mac_roman", "replace"),
                               probes=probes + umlaut_probe(text) + ["Grüßen"], text=text, facts={"check": "not_utf8"})]
    raise ValueError(f"unknown format {fmt!r}")


# ─── plain text and web pages ────────────────────────────────────────────────


@fabricator("text_file")
def text_file(ctx: FabContext) -> list[FabricatedFile]:
    """A text file. ``params.kind``: ``utf8``, ``cp1252``, ``utf16``, ``markdown`` or ``huge`` (``megabytes``)."""
    kind = ctx.param("kind", "utf8")
    letter = ctx.letter("main", "aktenvermerk")
    text = letter_text(letter)
    base = {"probes": letter.probes + umlaut_probe(text), "text": text, "mtime_iso": letter.doc_date.isoformat()}
    if kind == "utf8":
        return [FabricatedFile(name=f"{letter.filename_stem}.txt", data=text.encode("utf-8"), **base)]
    if kind == "cp1252":
        return [FabricatedFile(name=f"{letter.filename_stem} (ANSI).txt", data=text.replace("\n", "\r\n").encode("cp1252", "replace"),
                               facts={"check": "not_utf8"}, **base)]
    if kind == "utf16":
        return [FabricatedFile(name=f"{letter.filename_stem} (Unicode).txt", data=b"\xff\xfe" + text.encode("utf-16-le"),
                               facts={"check": "magic", "hex": "fffe"}, **base)]
    if kind == "markdown":
        md = f"# {letter.title}\n\n" + "\n\n".join(b.text for b in letter.blocks if b.kind == "para")
        return [FabricatedFile(name=f"{letter.filename_stem}.md", data=md.encode("utf-8"), **base | {"probes": letter.probes})]
    if kind == "huge":
        tail = ctx.letter("tail", "beschluss")
        filler = ("Die Rechtsprechung des Obersten Gerichtshofs zu dieser Frage ist einheitlich; auf die bereits zitierten "
                  "Entscheidungen wird verwiesen. Die Lehre stimmt dem überwiegend zu.\n")
        target = int(float(ctx.param("megabytes", 9)) * 1_000_000)
        body = text + "\n" + filler * (target // len(filler.encode("utf-8"))) + "\n" + letter_text(tail)
        return [FabricatedFile(name="Kommentar zum ABGB Gesamtausgabe.txt", data=body.encode("utf-8"), probes=letter.probes + tail.probes,
                               mtime_iso=letter.doc_date.isoformat(), facts={"check": "size", "min": target})]
    raise ValueError(f"unknown kind {kind!r}")


@fabricator("empty_files")
def empty_files(ctx: FabContext) -> list[FabricatedFile]:
    """Files without content: zero bytes under several extensions and the stubs Outlook leaves behind."""
    out = [FabricatedFile(name=f"Leer {i + 1}{ext}", data=b"", role="zero_bytes", facts={"check": "size", "equals": 0})
           for i, ext in enumerate([".pdf", ".docx", ".doc", ".txt", ".jpg", ".msg", ".xlsx"])]
    out.append(FabricatedFile(name="ATT00001.txt", data=b"\r\n", role="stub", facts={"check": "size", "max": 6}))
    out.append(FabricatedFile(name="Notiz.md", data=b"\n", role="stub", facts={"check": "size", "max": 6}))
    out.append(FabricatedFile(name="ATT00002.htm", role="stub", facts={"check": "size", "max": 500},
                              data=b"<html><head><meta http-equiv=\"Content-Type\" content=\"text/html; charset=us-ascii\"></head><body></body></html>"))
    return out


@fabricator("web_page")
def web_page(ctx: FabContext) -> list[FabricatedFile]:
    """A saved web page. ``params.kind``: ``latin1`` (page in ISO-8859-1), ``frameset`` (no text of its own),
    ``mht`` (MHTML archive) or ``binary`` (not HTML at all)."""
    kind = ctx.param("kind", "latin1")
    letter = ctx.letter("main", "protokoll")
    text = letter_text(letter)
    body = "".join(f"<p>{line}</p>" for line in text.split("\n") if line.strip())
    html = f"<html><head><meta http-equiv=\"Content-Type\" content=\"text/html; charset=iso-8859-1\"><title>{letter.title}</title></head><body>{body}</body></html>"
    if kind == "latin1":
        return [FabricatedFile(name=f"{letter.filename_stem}.htm", data=html.encode("latin-1", "replace"), probes=letter.probes + umlaut_probe(text),
                               text=text, mtime_iso=letter.doc_date.isoformat(), facts={"check": "not_utf8"})]
    if kind == "frameset":
        frames = ("<html><head><title>Rechtsdatenbank</title></head><frameset cols=\"20%,80%\"><frame src=\"menu.htm\">"
                  "<frame src=\"inhalt.htm\"></frameset></html>")
        return [FabricatedFile(name="index.htm", data=frames.encode("ascii"), facts={"check": "contains", "hex": b"<frameset".hex()})]
    if kind == "mht":
        msg = EmailMessage()
        msg["From"] = "<Saved by Microsoft Internet Explorer 5>"
        msg["Subject"] = letter.title
        msg["MIME-Version"] = "1.0"
        msg.set_content(html, subtype="html", charset="iso-8859-1", cte="quoted-printable")
        msg.make_related()
        gif = io.BytesIO()
        from PIL import Image

        Image.new("P", (1, 1), 0).save(gif, "GIF")
        msg.add_related(gif.getvalue(), maintype="image", subtype="gif", cid="<spacer>")
        return [FabricatedFile(name=f"{letter.filename_stem}.mht", data=_mime_bytes(msg), probes=letter.probes, text=text,
                               mtime_iso=letter.doc_date.isoformat(), facts={"check": "contains", "hex": b"multipart/related".hex()})]
    if kind == "binary":
        data = bytes(0x80 | ctx.rng.randrange(128) for _ in range(40_000))
        return [FabricatedFile(name="suchergebnis.htm", data=data, facts={"check": "not_utf8"})]
    raise ValueError(f"unknown kind {kind!r}")


@fabricator("rtf_picture_first_truncated")
def rtf_picture_first_truncated(ctx: FabContext) -> list[FabricatedFile]:
    """An RTF letter that starts with an embedded picture and was cut off inside it (32,768 bytes)."""
    letter = ctx.letter()
    picture = "{\\pict\\wmetafile8\\picw5000\\pich3000 " + "".join(f"{ctx.rng.randrange(256):02x}" for _ in range(30_000)) + "}"
    full = rtf_bytes(letter_text(letter)).decode("ascii")
    head, _, tail = full.partition("\\fs22 ")
    data = (head + "\\fs22 " + picture + tail).encode("ascii")[:32_768]
    return [FabricatedFile(name=f"{letter.filename_stem} (unvollständig).rtf", data=data, mtime_iso=letter.doc_date.isoformat(),
                           facts={"check": "size", "equals": 32_768})]


# ─── media ───────────────────────────────────────────────────────────────────


@fabricator("media_stub")
def media_stub(ctx: FabContext) -> list[FabricatedFile]:
    """Media files that carry no speech: a silent WAV, a 3GPP-branded ``.m4a`` and a tiny ``.mp4``."""
    wav = io.BytesIO()
    with wave.open(wav, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16_000)
        handle.writeframes(b"\x00\x00" * 16_000 * 3)

    def box(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", 8 + len(payload)) + kind + payload

    m4a = box(b"ftyp", b"3gp4\x00\x00\x00\x003gp4isom") + box(b"mdat", bytes(ctx.rng.randrange(256) for _ in range(4000)))
    mp4 = box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41") + box(b"mdat", bytes(ctx.rng.randrange(256) for _ in range(4000)))
    return [FabricatedFile(name="Diktat Besprechung.wav", data=wav.getvalue(), role="silence", facts={"check": "magic", "hex": b"RIFF".hex()}),
            FabricatedFile(name="Sprachmemo 014.m4a", data=m4a, role="m4a_3gpp", facts={"check": "contains", "hex": b"ftyp3gp4".hex()}),
            FabricatedFile(name="VID_20240312.mp4", data=mp4, role="video", facts={"check": "contains", "hex": b"ftypisom".hex()})]
