"""Models of the edge-case registry, the fabricated files and the check report.

Outcome vocabulary
------------------
An outcome names what the ingestion did with one file. The values are the ones
the pipeline itself records, plus two for files without a failure record:

``indexed``
    A document with at least one chunk is stored.
``not_discovered``
    The file filter dropped the file; no record of any kind exists.
``duplicate`` · ``no_chunks`` · ``image_only_pdf`` · ``error`` · ``timeout`` · ``partial`` · ``media_deferred``
    The ``error_type`` values of ``ingestion_stats`` / ``failed_documents``.

Outcomes introduced by a fix that is not merged yet (for example
``encrypted``, ``image_no_text``, ``empty_file``) are plain strings too, so the
registry can name the target behaviour before the build under test knows it.
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

Tier = Literal["smoke", "standard", "scale"]
Verdict = Literal["pass", "known_gap", "fail", "not_checked"]

OUTCOME_INDEXED = "indexed"
OUTCOME_NOT_DISCOVERED = "not_discovered"
BASE_OUTCOMES = (
    OUTCOME_INDEXED,
    OUTCOME_NOT_DISCOVERED,
    "duplicate",
    "no_chunks",
    "image_only_pdf",
    "error",
    "timeout",
    "partial",
    "media_deferred",
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Expectation(_Strict):
    """What the pipeline should do with one fabricated file."""

    outcome: list[str] = Field(description="Accepted outcomes; the first one is the intended behaviour.")
    min_chunks: int = Field(default=1, ge=0, description="Chunks an indexed file must have at least.")
    min_probe_recall: float = Field(
        default=1.0, ge=0, le=1,
        description="Share of the file's probe values that must be found in its stored text (lower for OCR).",
    )
    forbid_placeholder: bool = Field(
        default=True, description="Stored text must not be a reader placeholder such as '[Error: …]' or '[Image: …]'.",
    )
    stats_flags: dict[str, Any] = Field(
        default_factory=dict, description="Fields of the file's ingestion_stats record that must have these values.",
    )
    document_flags: dict[str, Any] = Field(
        default_factory=dict, description="Dotted fields of the stored document that must have these values.",
    )
    max_seconds: Optional[float] = Field(default=None, gt=0, description="Processing-time budget for the file.")
    forbid_text: list[str] = Field(
        default_factory=list, description="Strings that must not occur in the stored title or text (raw markup, NUL …).",
    )
    error_contains: Optional[str] = Field(
        default=None, description="A failed file's error message must contain this (case-insensitive).",
    )
    group: Optional[Literal["one_indexed"]] = Field(
        default=None,
        description="Judge all files of this role together: 'one_indexed' = exactly one is indexed, the others are "
                    "duplicates (which copy the pipeline reads first is not defined).",
    )
    note: str = ""


class KnownGap(_Strict):
    """An outcome that is wrong but expected from builds that lack a named fix."""

    role: str = "main"
    outcome: list[str]
    min_probe_recall: Optional[float] = Field(
        default=None, ge=0, le=1,
        description="For an indexed file: the probe recall the gap still requires (None = the text may be lost).",
    )
    fixed_by: str = Field(description="The change that closes the gap, e.g. 'PR #45', or 'open (F39)'.")
    note: str = ""


class RetrievalProbe(_Strict):
    """A search query whose answer is one fabricated file (used by retrieval checks)."""

    query: str
    role: str = "main"
    kind: Literal["identifier", "exact", "keywords", "question", "negative"] = "exact"
    note: str = ""


class EdgeCase(_Strict):
    """One registry entry: a defect the project has met, how to fabricate it and what to expect."""

    id: str = Field(pattern=r"^[a-z0-9_]+$")
    category: str = ""
    title: str
    defect: str = Field(description="The concrete file property that triggers the issue.")
    history: str = Field(default="", description="What the pipeline did when the issue was found.")
    sources: list[str] = Field(default_factory=list, description="Where the issue is documented.")
    frequency: str = Field(default="", description="How often the real corpus showed it, if known.")
    fabricator: Optional[str] = Field(default=None, description="Name of the fabricator function; null = not built yet.")
    params: dict[str, Any] = Field(default_factory=dict)
    placement: str = Field(default="akten", description="Where in the firm tree the files go (see build.PLACEMENTS).")
    tiers: list[Tier] = Field(default_factory=lambda: ["smoke", "standard", "scale"])
    expect: dict[str, Expectation] = Field(
        default_factory=dict, description="Expectation per file role; 'main' is the defective file.",
    )
    known_gaps: list[KnownGap] = Field(default_factory=list)
    retrieval: list[RetrievalProbe] = Field(default_factory=list)
    requires: list[str] = Field(
        default_factory=list, description="Python modules the fabricator needs (the case is skipped without them).",
    )
    todo: str = Field(default="", description="Why there is no fabricator yet.")


class RegistryFile(_Strict):
    """One JSON file under ``data/edge_cases``."""

    category: str
    description: str = ""
    cases: list[EdgeCase]


class FabricatedFile(BaseModel):
    """A file a fabricator returns, before it is placed in the corpus tree."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    data: bytes
    role: str = "main"
    probes: list[str] = Field(default_factory=list)
    optional_probes: list[str] = Field(
        default_factory=list, description="Values reported but not judged, e.g. text of an e-mail attachment.",
    )
    text: str = ""
    placement: Optional[str] = Field(default=None, description="Overrides the entry's placement for this file.")
    subfolder: Optional[str] = Field(default=None, description="Extra folder levels below the placement folder.")
    mtime_iso: Optional[str] = None
    facts: dict[str, Any] = Field(default_factory=dict, description="Properties the defect verifier checks.")


class ManifestFile(_Strict):
    """One written file with its expectation."""

    path: str = Field(description="POSIX path relative to the corpus root.")
    source: str = Field(description="POSIX path relative to the firm folder (what the pipeline stores as 'source').")
    case_id: str
    role: str
    fabricator: str
    size: int
    sha256: str
    probes: list[str] = Field(default_factory=list)
    optional_probes: list[str] = Field(default_factory=list)
    expect: Expectation
    known_gaps: list[KnownGap] = Field(default_factory=list)
    facts: dict[str, Any] = Field(default_factory=dict)
    defect_verified: Optional[bool] = None
    defect_problem: str = ""


class EdgeManifest(_Strict):
    """Everything ``build`` wrote."""

    version: int = 1
    tier: Tier
    seed: int
    firm: str
    firm_folder: str
    created: str
    files: list[ManifestFile]
    cases_built: list[str]
    cases_skipped: dict[str, str] = Field(default_factory=dict, description="Case id -> why it was not built.")
    retrieval: list[dict[str, Any]] = Field(default_factory=list)


class Observation(_Strict):
    """What a check found for one file."""

    outcome: str
    chunks: int = 0
    text_chars: Optional[int] = None
    text_sample: str = ""
    probe_recall: Optional[float] = None
    missing_probes: list[str] = Field(default_factory=list)
    optional_probes_found: Optional[int] = None
    placeholder: bool = False
    forbidden_found: list[str] = Field(default_factory=list)
    seconds: Optional[float] = None
    error_message: str = ""
    stats: dict[str, Any] = Field(default_factory=dict)
    document: dict[str, Any] = Field(default_factory=dict)


class FileResult(_Strict):
    """Verdict for one file."""

    path: str
    case_id: str
    role: str
    verdict: Verdict
    expected: list[str]
    observed: Observation
    problems: list[str] = Field(default_factory=list)
    gap_fixed_by: str = ""
