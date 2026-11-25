"""Deterministic filler texts for fabricated files.

The edge corpus needs no language model: what matters is the container and
its defect, not the prose. Each text is a short piece of Austrian legal
writing built from templates, with names from the seeded identity factory and
two **probe values** that occur nowhere else in the corpus:

* a *Kennzahl* (eight digits, written as ``Kennzahl 4839 2761``), and
* an amount in the Austrian format (``EUR 4.812,37``).

A check finds a file's text after ingestion by looking for its probes, so a
probe that is missing means the content was lost on the way (reader, OCR,
chunker), whatever the reason.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

from ..identities import IdentityFactory, _seed_int
from ..models import Firm, Identity
from ..render import Block
from ..text_utils import format_date_de, format_eur, safe_filename

_COURTS = [
    ("Bezirksgericht Innere Stadt Wien", "C"),
    ("Bezirksgericht Favoriten", "C"),
    ("Handelsgericht Wien", "Cg"),
    ("Landesgericht für Zivilrechtssachen Wien", "Cg"),
    ("Arbeits- und Sozialgericht Wien", "Cga"),
    ("Bezirksgericht Mödling", "E"),
    ("Landesgericht Wiener Neustadt", "Cg"),
]
_SUBJECTS = [
    "offener Werklohn", "rückständiger Mietzins", "Gewährleistung aus Kaufvertrag", "Schadenersatz nach Verkehrsunfall",
    "Honorarforderung", "Rückzahlung der Kaution", "Kündigungsentschädigung", "Mängelbehebung am Dachausbau",
]


@dataclass
class Matter:
    """A code-made case file (Akt) that hosts fabricated documents."""

    number: str
    client: Identity
    opponent: Identity
    lawyer: Identity
    court: str
    case_number: str
    subject: str
    opened: date
    folder_name: str


@dataclass
class Letter:
    """A generated text with its probes."""

    title: str
    blocks: list[Block]
    probes: list[str]
    kennzahl: str
    amount: str
    doc_date: date
    filename_stem: str
    matter: Optional[Matter] = None
    extra: dict[str, str] = field(default_factory=dict)


def _short(identity: Identity) -> str:
    return identity.name.split(" ")[-1] if identity.kind == "natural" else " ".join(identity.name.split(" ")[:2])


class TextFactory:
    """Creates matters and letters; every call with the same scope gives the same result.

    Args:
        seed: Random seed of the corpus.
        firm: The fictional firm.
        identities: Shared identity factory, so names stay unique across matters.
    """

    def __init__(self, seed: int, firm: Firm, identities: IdentityFactory) -> None:
        self.seed = seed
        self.firm = firm
        self.identities = identities
        self._kennzahlen: set[str] = set()
        self._amounts: set[str] = set()

    def matter(self, index: int) -> Matter:
        """The ``index``-th matter of the corpus."""
        rng = random.Random(_seed_int(self.seed, "matter", index))
        scope = f"edge-matter-{index}"
        client_legal = rng.random() < 0.4
        client = self.identities.person("P1", "mandant", "Mandant", scope=scope, kind="legal" if client_legal else "natural",
                                        vienna=rng.random() < 0.6)
        opponent = self.identities.person("P2", "gegner", "Gegner", scope=scope,
                                          kind="legal" if rng.random() < 0.5 else "natural")
        lawyers = [s for s in self.firm.staff if s.role in ("kanzlei_partner", "kanzlei_associate")]
        court, register = rng.choice(_COURTS)
        year = rng.choice([2023, 2024, 2025, 2026])
        opened = date(year, rng.randint(1, 12), rng.randint(1, 28))
        number = f"AKT-{year}-{100 + index * 7 + rng.randint(0, 6):04d}"
        case_number = f"{rng.randint(1, 60)} {register} {rng.randint(10, 990)}/{year % 100:02d}{rng.choice('abdfghikmpstvwxyz')}"
        folder = safe_filename(f"{number} {_short(client)} gegen {_short(opponent)}", max_len=64)
        return Matter(number=number, client=client, opponent=opponent, lawyer=rng.choice(lawyers), court=court,
                      case_number=case_number, subject=rng.choice(_SUBJECTS), opened=opened, folder_name=folder)

    def _kennzahl(self, rng: random.Random) -> str:
        # Digits 2-9 only: 0 and 1 are the digits OCR most often turns into letters.
        while True:
            digits = "".join(rng.choice("23456789") for _ in range(8))
            if digits not in self._kennzahlen:
                self._kennzahlen.add(digits)
                return f"{digits[:4]} {digits[4:]}"

    def _amount(self, rng: random.Random) -> str:
        while True:
            value = format_eur(f"{rng.randint(1200, 98000)}.{rng.randint(11, 99)}")
            if value not in self._amounts:
                self._amounts.add(value)
                return value

    def letter(self, scope: str, matter: Matter, kind: Optional[str] = None, *, paragraphs: int = 3) -> Letter:
        """A short document of ``matter``.

        Args:
            scope: Anything that makes the text unique, usually ``<case id>/<role>``.
            matter: The matter the document belongs to.
            kind: ``mahnschreiben``, ``aktenvermerk``, ``schriftsatz``, ``beschluss``, ``vollmacht`` or
                ``protokoll``; None picks one.
            paragraphs: How many body paragraphs to write (the probes are in the first two).
        """
        rng = random.Random(_seed_int(self.seed, "letter", scope))
        kind = kind or rng.choice(["mahnschreiben", "aktenvermerk", "schriftsatz", "beschluss", "protokoll"])
        kennzahl, amount = self._kennzahl(rng), self._amount(rng)
        doc_date = matter.opened + timedelta(days=rng.randint(3, 400))
        d = format_date_de(doc_date.isoformat())
        due = format_date_de((doc_date + timedelta(days=14)).isoformat())
        client, opponent, lawyer = matter.client, matter.opponent, matter.lawyer
        client_name = client.full_name if client.kind == "natural" else client.name
        opponent_name = opponent.full_name if opponent.kind == "natural" else opponent.name
        ref = f"Unser Zeichen: {matter.number} · Kennzahl {kennzahl}"
        head = [Block("header", self.firm.name), Block("header", f"{self.firm.address} · Tel. {self.firm.phone}")]
        closing = [Block("closing", "Mit freundlichen Grüßen"), Block("closing", lawyer.full_name)]

        if kind == "mahnschreiben":
            title = f"Aufforderungsschreiben {matter.subject}"
            body = [
                f"Sehr geehrte Damen und Herren, in der Sache {client_name} gegen {opponent_name} wegen {matter.subject} "
                f"vertreten wir die rechtlichen Interessen unserer Mandantschaft. {ref}.",
                f"Der aushaftende Betrag beläuft sich auf {amount} zuzüglich 4 % Zinsen seit {d}. Wir fordern Sie auf, "
                f"diesen Betrag bis längstens {due} auf das Konto unserer Kanzlei zu überweisen.",
                "Sollte die Zahlung nicht fristgerecht einlangen, sind wir beauftragt, ohne weitere Ankündigung die Mahnklage "
                "einzubringen. Die damit verbundenen Kosten hätten Sie gemäß § 1333 Abs 2 ABGB zu ersetzen.",
            ]
        elif kind == "aktenvermerk":
            title = f"Aktenvermerk vom {d}"
            head = [Block("header", f"{self.firm.name} · intern")]
            closing = [Block("closing", f"{lawyer.full_name}, {d}")]
            body = [
                f"Telefonat mit {client_name} zur Sache gegen {opponent_name} ({matter.subject}). {ref}.",
                f"Mandantschaft beziffert den Anspruch nunmehr mit {amount}; Unterlagen werden bis {due} nachgereicht. "
                "Verjährung gemäß § 1489 ABGB geprüft, Frist läuft noch.",
                "Weiteres Vorgehen: Aufforderungsschreiben mit vierzehntägiger Frist, danach Klage. Kostenrisiko wurde "
                "besprochen, Rechtsschutzdeckung wird angefragt.",
            ]
        elif kind == "schriftsatz":
            title = "Vorbereitender Schriftsatz"
            head = [Block("header", f"An das {matter.court}"), Block("header", f"GZ {matter.case_number}"),
                    Block("header", f"Klagende Partei: {client_name}, vertreten durch {self.firm.name}"),
                    Block("header", f"Beklagte Partei: {opponent_name}")]
            closing = [Block("closing", f"{client_name}"), Block("closing", f"Wien, am {d}")]
            body = [
                f"In umseits bezeichneter Rechtssache erstattet die klagende Partei nachstehendes Vorbringen. {ref}.",
                f"Das Klagebegehren wird auf {amount} samt 4 % Zinsen seit {d} ausgedehnt. Die Forderung gründet sich auf "
                "§ 1167 ABGB in Verbindung mit § 932 ABGB; die Mängelrüge erfolgte rechtzeitig.",
                "Zum Beweis werden die Einvernahme der Parteien, die vorgelegten Urkunden sowie die Einholung eines "
                "Sachverständigengutachtens aus dem Fachgebiet Bauwesen beantragt.",
            ]
        elif kind == "beschluss":
            title = "Beschluss"
            head = [Block("header", "REPUBLIK ÖSTERREICH"), Block("header", matter.court),
                    Block("header", f"GZ {matter.case_number}")]
            closing = [Block("closing", matter.court), Block("closing", f"Wien, {d}")]
            body = [
                f"Das {matter.court} fasst in der Rechtssache der klagenden Partei {client_name} wider die beklagte "
                f"Partei {opponent_name} wegen {matter.subject} den Beschluss: ({ref})",
                f"Der beklagten Partei wird aufgetragen, der klagenden Partei die mit {amount} bestimmten Kosten binnen "
                f"14 Tagen zu ersetzen. Die Tagsatzung wird auf den {due} anberaumt.",
                "Begründung: Die Kostenentscheidung gründet sich auf § 41 ZPO. Gegen diesen Beschluss ist der Rekurs "
                "binnen 14 Tagen zulässig (§ 521 ZPO).",
            ]
        elif kind == "vollmacht":
            title = "Vollmacht"
            closing = [Block("closing", f"{client_name}"), Block("closing", f"{client.city}, am {d}")]
            body = [
                f"Ich bevollmächtige die {self.firm.name}, mich in der Angelegenheit gegen {opponent_name} wegen "
                f"{matter.subject} gerichtlich und außergerichtlich zu vertreten (§ 8 RAO, § 31 ZPO). {ref}.",
                f"Der Streitwert wird einvernehmlich mit {amount} festgelegt. Die Vollmacht umfasst die Empfangnahme "
                "von Geld und Geldeswert sowie den Abschluss von Vergleichen.",
                "Es gelten die Allgemeinen Auftragsbedingungen für Rechtsanwälte in der geltenden Fassung.",
            ]
        else:
            title = f"Protokoll der Besprechung vom {d}"
            head = [Block("header", self.firm.name)]
            closing = [Block("closing", f"Für das Protokoll: {lawyer.full_name}")]
            body = [
                f"Anwesend: {client_name}, {lawyer.full_name}. Gegenstand: Vorgehen gegen {opponent_name} wegen "
                f"{matter.subject}. {ref}.",
                f"Die Gegenseite hat einen Vergleich über {amount} angeboten, zahlbar in drei Raten, erste Rate am {due}. "
                "Mandantschaft erbittet Bedenkzeit von einer Woche.",
                "Vereinbart wird, das Angebot schriftlich bestätigen zu lassen und bis dahin keine Klage einzubringen.",
            ]
        filler = [
            "Zur Vermeidung von Missverständnissen halten wir fest, dass sämtliche bisherigen Vereinbarungen aufrecht "
            "bleiben und dieses Schreiben kein Anerkenntnis darstellt.",
            "Allfällige Einwendungen sind schriftlich zu erheben; mündliche Nebenabreden bestehen nicht.",
            "Die Zustellung erfolgt im elektronischen Rechtsverkehr; für Rückfragen steht die Kanzlei zu den "
            "üblichen Bürozeiten zur Verfügung.",
            "Die Kosten dieses Einschreitens werden nach dem Rechtsanwaltstarifgesetz verzeichnet und gesondert "
            "bekannt gegeben.",
        ]
        while len(body) < paragraphs:
            body.append(filler[(len(body) + rng.randint(0, 3)) % len(filler)])
        blocks = [*head, Block("spacer"), Block("title", title), *(Block("para", p) for p in body[:max(2, paragraphs)]),
                  Block("spacer"), *closing]
        stem = safe_filename(f"{doc_date.isoformat()} {title}", max_len=70)
        # Probes are the bare numbers: "Kennzahl" and "EUR" are words a reader may legitimately reformat.
        return Letter(title=title, blocks=blocks, probes=[kennzahl, amount.replace("EUR ", "")], kennzahl=kennzahl,
                      amount=amount, doc_date=doc_date, filename_stem=stem, matter=matter)
