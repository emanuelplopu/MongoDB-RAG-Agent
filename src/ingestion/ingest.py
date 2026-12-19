"""
Main ingestion script for processing documents into MongoDB vector database.

This adapts the examples/ingestion/ingest.py pipeline to use MongoDB instead of PostgreSQL,
changing only the database layer while preserving all document processing logic.
"""

import os
import re
import html
import asyncio
import logging
import glob
import hashlib
from pathlib import Path
from typing import List, Dict, Any, Iterator, Optional, Set, Tuple, Callable, Awaitable
from datetime import datetime
import argparse
import concurrent.futures
import contextlib
import contextvars
import time
from dataclasses import dataclass, field, asdict
from dataclasses import replace as dataclasses_replace
from concurrent.futures import ThreadPoolExecutor
import functools
import gc
import shutil
import subprocess
import tempfile
import threading
from collections import deque

from pymongo import AsyncMongoClient
from pymongo.errors import ConnectionFailure, ServerSelectionTimeoutError
from bson import ObjectId
from dotenv import load_dotenv

try:
    import pypdfium2 as pdfium
    PDFIUM_AVAILABLE = True
except ImportError:
    PDFIUM_AVAILABLE = False
    pdfium = None

from src.ingestion.chunker import ChunkingConfig, create_chunker, DocumentChunk, chunk_max_tokens_default
from src.ingestion.embedder import create_embedder
from src.ingestion.chunker import ChunkingDeadlineExceeded
from src.ingestion.ocr_repair import repair_docling_document, repair_ocr_text
from src.ingestion.indexes import ensure_ingestion_indexes
from src.ingestion.office_fallbacks import (
    PptBinaryError,
    TruncatedPackageError,
    WORD2_MAGIC,
    WordBinaryError,
    docx_plain_text,
    has_backslash_member_names,
    is_office_owner_content,
    normalise_ooxml_member_names,
    ole_container_kind,
    ole_embedded_images,
    ooxml_main_part_kind,
    ooxml_media_images,
    ppt_binary_pictures,
    ppt_binary_text,
    truncated_ooxml_text,
    word2_binary_text,
    word_binary_text,
)
from src.ingestion import telemetry_hooks
from src.ingestion.progress import progress_percent_label
from src.settings import load_settings
from src.profile import get_profile_manager

# Load environment variables
load_dotenv()

logger = logging.getLogger(__name__)


def compute_file_hash(file_path: str) -> str:
    """
    Compute SHA256 hash of a file for deduplication.
    
    Args:
        file_path: Path to the file
        
    Returns:
        Hex digest of the file's SHA256 hash
    """
    sha256_hash = hashlib.sha256()
    with open(file_path, "rb") as f:
        # Read in 64KB chunks for memory efficiency
        for chunk in iter(lambda: f.read(65536), b""):
            sha256_hash.update(chunk)
    return sha256_hash.hexdigest()


def is_image_only_pdf(file_path: str, min_text_chars: int = 50, max_pages_to_check: int = 3) -> Tuple[bool, str]:
    """
    Check if a PDF is image-only (no extractable text layer).
    
    This is a fast pre-check to skip PDFs that would produce no chunks.
    Uses pypdfium2 to quickly extract text without OCR.
    
    Args:
        file_path: Path to the PDF file
        min_text_chars: Minimum characters to consider the PDF text-based (default 50)
        max_pages_to_check: Number of pages to check (default 3 for speed)
        
    Returns:
        Tuple of (is_image_only, reason)
        - is_image_only: True if PDF has no extractable text
        - reason: Human-readable explanation
    """
    if not PDFIUM_AVAILABLE:
        # Can't check without pdfium - assume it has text
        return False, "pypdfium2 not available, assuming text-based"
    
    if not file_path.lower().endswith('.pdf'):
        return False, "Not a PDF file"
    
    try:
        pdf = pdfium.PdfDocument(file_path)
        total_pages = len(pdf)
        pages_to_check = min(total_pages, max_pages_to_check)
        
        extracted_text = ""
        for i in range(pages_to_check):
            page = pdf[i]
            textpage = page.get_textpage()
            page_text = textpage.get_text_range()
            extracted_text += page_text
            
            # Early exit if we found enough text
            if len(extracted_text.strip()) >= min_text_chars:
                pdf.close()
                return False, f"Found {len(extracted_text.strip())} chars of text"
        
        pdf.close()
        
        text_len = len(extracted_text.strip())
        if text_len < min_text_chars:
            return True, f"Only {text_len} chars found (threshold: {min_text_chars}), likely image-only"
        
        return False, f"Found {text_len} chars of text"
        
    except Exception as e:
        # If we can't read it, let Docling try
        logger.debug(f"Could not pre-check PDF {file_path}: {e}")
        return False, f"Pre-check failed: {e}"


#: Canonical set of file extensions the ingestion pipeline knows how to read.
#:
#: This is the authoritative filter used by :meth:`DocumentIngestionPipeline._find_document_files`
#: when walking document folders. The pre-ingestion estimator
#: (:mod:`backend.services.ingestion_estimator`) imports this set so its file
#: count matches what a real run would process. Keep it in sync with the glob
#: ``patterns`` in ``backend/routers/ingestion.py`` and the ``TYPE_PRIORITY``
#: map below.
SUPPORTED_INGESTION_EXTENSIONS: frozenset[str] = frozenset({
    ".md", ".markdown", ".txt",  # Text formats
    ".pdf",  # PDF
    ".docx", ".doc", ".wbk", ".dot", ".dotx",  # Word (incl. backup and templates)
    ".rtf",  # Rich Text (letters, Muster templates)
    ".pptx", ".ppt",  # PowerPoint
    ".xlsx", ".xls",  # Excel (legacy .xls via xlrd)
    ".html", ".htm", ".mht", ".mhtml",  # HTML and MHTML web archives
    ".as", ".ass", ".ds", ".eb", ".do", ".dos", ".3", ".dss",  # DOS-era text system files (see LEGACY_TEXT_EXTENSIONS)
    ".wvb", ".mtt",  # jurXpert "weiteres Vorbringen" text/RTF, gzip-packed Muster templates
    ".msg",  # Outlook email
    ".eml",  # RFC 5322 email
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff", ".tif",  # Images
    ".mp3", ".wav", ".m4a", ".flac",  # Audio formats (transcribed; AUDIO_EXTENSIONS)
    ".mp4", ".avi", ".mkv", ".mov", ".webm", ".wmv",  # Video formats (audio track transcribed; VIDEO_EXTENSIONS)
})

#: Raster image files, converted through Docling's image pipeline with OCR; the ones below the
#: run's :class:`ImagePolicy` minimum (web-page furniture, icons, spacers) are skipped
RASTER_IMAGE_EXTENSIONS: frozenset = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff", ".tif"})

#: Audio files, transcribed with Whisper (docs/04, "Media transcription")
AUDIO_EXTENSIONS: frozenset = frozenset({".mp3", ".wav", ".m4a", ".flac", ".ogg"})
#: Video files whose audio track is transcribed (ffmpeg extracts it first)
VIDEO_EXTENSIONS: frozenset = frozenset({".mp4", ".avi", ".mkv", ".mov", ".webm", ".wmv"})
MEDIA_EXTENSIONS: frozenset = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS


def media_kind(file_path: str) -> Optional[str]:
    """``"audio"`` or ``"video"`` for a media file, ``None`` for anything else."""
    ext = os.path.splitext(file_path)[1].lower()
    if ext in AUDIO_EXTENSIONS:
        return "audio"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    return None


def is_media_file(file_path: str) -> bool:
    """Whether ``file_path`` is an audio or video file (transcribed, not converted)."""
    return media_kind(file_path) is not None


def is_raster_image_file(file_path: str) -> bool:
    """Whether ``file_path`` is a raster image file (OCRed through Docling's image pipeline)."""
    return os.path.splitext(file_path)[1].lower() in RASTER_IMAGE_EXTENSIONS


@dataclass
class IngestionConfig:
    """Configuration for document ingestion."""
    chunk_size: int = 1000
    chunk_overlap: int = 200
    max_chunk_size: int = 2000
    max_tokens: int = field(default_factory=lambda: chunk_max_tokens_default())  # CHUNK_MAX_TOKENS, 1024


@dataclass
class IngestionResult:
    """Result of document ingestion."""
    document_id: str
    title: str
    chunks_created: int
    processing_time_ms: float
    errors: List[str]
    #: Chunks of a stored document whose embedding budget ran out (F44): ``chunks_pending``
    #: of them are not in the database yet; the loop embeds them from its embedding backlog
    chunks_pending: int = 0
    pending_chunks: List[Any] = field(default_factory=list, repr=False)
    # PDFs only: which scan-text fallback put OCR text back into the document after the
    # conversion (F35): "picture_children", "full_page" or both joined with "+"; None = none
    ocr_fallback: Optional[str] = None
    # Why a file produced no chunk although it was read: "image" (an image whose OCR found
    # no text), "empty" (a file without any text); None when text was extracted and the
    # chunker still produced nothing (the no_chunks failure), or when chunks were created
    no_text: Optional[str] = None


@dataclass
class IngestionFileStats:
    """Detailed stats for a single file ingestion."""
    file_path: str
    file_name: str
    file_size_bytes: int
    started_at: datetime
    completed_at: Optional[datetime]
    processing_time_ms: float
    chunks_created: int
    success: bool
    # timeout, error, encrypted, none, no_chunks, image_only_pdf, partial, media_deferred,
    # tiny_image, image_no_text, empty_file
    error_type: Optional[str]
    error_message: Optional[str]
    timeout_seconds: float
    profile_key: str
    job_id: Optional[str] = None  # Link to parent ingestion job
    content_hash: Optional[str] = None  # SHA256 hash for change detection
    file_modified_at: Optional[datetime] = None  # Filesystem modification time
    classification: str = "pending"  # FileClassification value
    # PDFs only: True when the file has no text layer (a pure scan), so its text came from
    # OCR (success) or OCR found nothing (error_type image_only_pdf); None = not checked (F9)
    image_only_pdf: Optional[bool] = None
    # Attempt of the file this record describes (0 = first); a timed-out file is recorded
    # at once and every later attempt replaces that record (same record_id) instead of
    # adding a row, so the counters and failed_documents see the timeout immediately (F43)
    retry_count: int = 0
    # Chunks of a stored document still waiting in the embedding backlog (F44)
    chunks_pending: int = 0
    # A timeout whose retry is still queued in this run: not a final failure, so a resumed
    # job attempts the file again instead of skipping it with the other recorded failures
    retry_pending: bool = False
    #: ``_id`` of the ingestion_stats row; shared by every attempt of one file
    record_id: ObjectId = field(default_factory=ObjectId)
    #: Outcome key (error type, or "success") of the record this one replaces; None = first
    supersedes: Optional[str] = None
    # PDFs only: the scan-text fallback that recovered OCR text Docling had left out of the
    # body (F35): "picture_children", "full_page" or "picture_children+full_page"; None = none
    ocr_fallback: Optional[str] = None

    @property
    def outcome(self) -> str:
        """The outcome key this record counts under (its error type, else ``success``)."""
        return self.error_type or "success"

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for MongoDB storage."""
        result = {
            "_id": self.record_id,
            "file_path": self.file_path,
            "file_name": self.file_name,
            "file_size_bytes": self.file_size_bytes,
            "started_at": self.started_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "processing_time_ms": self.processing_time_ms,
            "chunks_created": self.chunks_created,
            "success": self.success,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "timeout_seconds": self.timeout_seconds,
            "profile_key": self.profile_key,
            "content_hash": self.content_hash,
            "file_modified_at": self.file_modified_at.isoformat() if self.file_modified_at else None,
            "classification": self.classification,
            "retry_count": self.retry_count,
        }
        if self.job_id:
            result["job_id"] = self.job_id
        if self.image_only_pdf is not None:
            result["image_only_pdf"] = self.image_only_pdf
        if self.chunks_pending or self.error_type == "partial" or self.supersedes == "partial":
            result["chunks_pending"] = self.chunks_pending
        if self.retry_pending:
            result["retry_pending"] = True
        if self.ocr_fallback:
            result["ocr_fallback"] = self.ocr_fallback
        return result


@dataclass
class TimeoutConfig:
    """Configuration for file processing timeouts."""
    base_timeout: int = 120  # 2 minutes minimum (increased from 60)
    seconds_per_mb: float = 30.0  # 30 seconds per MB (increased from 10)
    max_timeout: int = 1800  # 30 minutes max (increased from 15)
    pdf_multiplier: float = 1.5  # Extra time for PDFs (OCR-heavy)
    complex_pdf_threshold_mb: float = 1.0  # PDFs above this get extra time
    complex_pdf_multiplier: float = 2.0  # Extra multiplier for complex PDFs
    image_multiplier: float = 2.0  # Extra time for images (OCR processing)
    audio_multiplier: float = 3.0  # Extra time for audio (transcription)
    max_retries: int = 2  # Number of retries for timed-out files
    retry_timeout_multiplier: float = 1.5  # Increase timeout on retry


# Global timeout config - can be updated from database
_timeout_config = TimeoutConfig()


def get_timeout_config() -> TimeoutConfig:
    """Get current timeout configuration."""
    return _timeout_config


def update_timeout_config(
    base_timeout: int = None,
    seconds_per_mb: float = None,
    max_timeout: int = None,
    pdf_multiplier: float = None,
    complex_pdf_threshold_mb: float = None,
    complex_pdf_multiplier: float = None,
    max_retries: int = None,
    retry_timeout_multiplier: float = None
) -> TimeoutConfig:
    """
    Update timeout configuration values.
    
    Args:
        base_timeout: Base timeout in seconds
        seconds_per_mb: Seconds to add per MB of file size
        max_timeout: Maximum timeout cap
        pdf_multiplier: Multiplier for PDF files
        complex_pdf_threshold_mb: Size threshold for complex PDF handling
        complex_pdf_multiplier: Extra multiplier for complex PDFs
        max_retries: Number of retries for timed-out files
        retry_timeout_multiplier: Multiplier for timeout on retries
        
    Returns:
        Updated TimeoutConfig
    """
    global _timeout_config
    
    if base_timeout is not None:
        _timeout_config.base_timeout = base_timeout
    if seconds_per_mb is not None:
        _timeout_config.seconds_per_mb = seconds_per_mb
    if max_timeout is not None:
        _timeout_config.max_timeout = max_timeout
    if pdf_multiplier is not None:
        _timeout_config.pdf_multiplier = pdf_multiplier
    if complex_pdf_threshold_mb is not None:
        _timeout_config.complex_pdf_threshold_mb = complex_pdf_threshold_mb
    if complex_pdf_multiplier is not None:
        _timeout_config.complex_pdf_multiplier = complex_pdf_multiplier
    if max_retries is not None:
        _timeout_config.max_retries = max_retries
    if retry_timeout_multiplier is not None:
        _timeout_config.retry_timeout_multiplier = retry_timeout_multiplier
    
    logger.info(
        f"Updated timeout config: base={_timeout_config.base_timeout}s, "
        f"per_mb={_timeout_config.seconds_per_mb}s, max={_timeout_config.max_timeout}s, "
        f"pdf_mult={_timeout_config.pdf_multiplier}, retries={_timeout_config.max_retries}"
    )
    return _timeout_config


def calculate_file_timeout(
    file_size_bytes: int,
    file_path: str = None,
    max_timeout_seconds: int = None,
    config: TimeoutConfig = None,
    retry_attempt: int = 0,
    concurrency_factor: float = 1.0,
) -> float:
    """
    Calculate adaptive timeout for a file based on its size and type.

    Formula: base_timeout + (size_in_mb * seconds_per_mb) * type_multiplier
    - Base timeout: 120 seconds minimum (configurable)
    - Per MB: 30 seconds per megabyte (configurable)
    - PDF multiplier: 1.5x for standard PDFs, 2x+ for complex PDFs
    - Max: 1800 seconds (30 minutes, configurable)
    - Retry multiplier: Each retry increases timeout, and lifts the cap by the same
      factor (a retry with the same 1,800 s cap failed the same way, F43)
    - Concurrency factor: the CPU share of one conversion at the run's concurrency
      (:func:`conversion_budget_factor`); the formula describes a conversion with
      Docling's default 4 threads to itself

    Since 2026-10-28 this is the budget of the conversion alone; chunking, embedding and
    storing have their own (:func:`indexing_budget`).

    Args:
        file_size_bytes: Size of the file in bytes
        file_path: Optional path to determine file type for multiplier
        max_timeout_seconds: Override for maximum timeout
        config: Optional TimeoutConfig (uses global if not provided)
        retry_attempt: Retry attempt number (0 = first try)
        concurrency_factor: Multiplier >= 1 for the concurrency of the run (1 = no scaling);
            applied before the ``max_timeout`` cap, which it never lifts

    Returns:
        Timeout in seconds
    """
    cfg = config or _timeout_config
    max_timeout = max_timeout_seconds or cfg.max_timeout
    if retry_attempt > 0:
        # The cap is absolute for the first attempt; a retry must be allowed more than the
        # attempt that just timed out, or it is the same attempt again
        max_timeout *= cfg.retry_timeout_multiplier ** retry_attempt
    
    size_mb = file_size_bytes / (1024 * 1024)
    calculated_timeout = cfg.base_timeout + (size_mb * cfg.seconds_per_mb)
    
    # Apply type-specific multipliers
    if file_path:
        ext = os.path.splitext(file_path)[1].lower()
        
        if ext == '.pdf':
            # PDFs need more time due to OCR potential
            calculated_timeout *= cfg.pdf_multiplier
            
            # Complex PDFs (larger than threshold) get even more time
            if size_mb >= cfg.complex_pdf_threshold_mb:
                calculated_timeout *= cfg.complex_pdf_multiplier
                logger.debug(
                    f"Complex PDF detected ({size_mb:.1f}MB): "
                    f"timeout={calculated_timeout:.0f}s"
                )
        
        elif ext in ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.tiff', '.tif'):
            # Images need extra time for OCR processing
            calculated_timeout *= cfg.image_multiplier
            logger.debug(
                f"Image file detected ({size_mb:.1f}MB): "
                f"timeout={calculated_timeout:.0f}s (OCR multiplier)"
            )
        
        elif ext in ('.mp3', '.wav', '.m4a', '.flac', '.ogg'):
            # Audio files need extra time for transcription
            calculated_timeout *= cfg.audio_multiplier
            logger.debug(
                f"Audio file detected ({size_mb:.1f}MB): "
                f"timeout={calculated_timeout:.0f}s (transcription multiplier)"
            )
    
    # Apply retry multiplier for subsequent attempts
    if retry_attempt > 0:
        retry_multiplier = cfg.retry_timeout_multiplier ** retry_attempt
        calculated_timeout *= retry_multiplier
        logger.info(
            f"Retry {retry_attempt}: timeout increased to {calculated_timeout:.0f}s "
            f"(multiplier: {retry_multiplier:.1f}x)"
        )

    # Budget for the CPU share of one conversion at this concurrency (conversion_budget_factor)
    if concurrency_factor and concurrency_factor > 1.0:
        calculated_timeout *= concurrency_factor

    return min(calculated_timeout, max_timeout)


@dataclass
class AcceleratorConfig:
    """Configuration for GPU/CUDA acceleration in document processing."""
    device: str = "auto"  # "auto", "cpu", "cuda", "mps"
    cuda_device_id: int = 0  # CUDA device ID when using GPU
    enable_ocr_acceleration: bool = True  # Enable GPU for OCR models
    torch_dtype: str = "float16"  # "float16", "float32", "bfloat16"


# Global accelerator config
_accelerator_config = AcceleratorConfig()


def get_accelerator_config() -> AcceleratorConfig:
    """Get current accelerator configuration."""
    return _accelerator_config


def update_accelerator_config(
    device: str = None,
    cuda_device_id: int = None,
    enable_ocr_acceleration: bool = None,
    torch_dtype: str = None
) -> AcceleratorConfig:
    """
    Update accelerator configuration values.
    
    Args:
        device: Device to use - "auto", "cpu", "cuda", "mps"
        cuda_device_id: CUDA device ID (for multi-GPU systems)
        enable_ocr_acceleration: Whether to use GPU for OCR
        torch_dtype: Torch data type for models
        
    Returns:
        Updated AcceleratorConfig
    """
    global _accelerator_config
    
    if device is not None:
        _accelerator_config.device = device
    if cuda_device_id is not None:
        _accelerator_config.cuda_device_id = cuda_device_id
    if enable_ocr_acceleration is not None:
        _accelerator_config.enable_ocr_acceleration = enable_ocr_acceleration
    if torch_dtype is not None:
        _accelerator_config.torch_dtype = torch_dtype
    
    logger.info(
        f"Updated accelerator config: device={_accelerator_config.device}, "
        f"cuda_id={_accelerator_config.cuda_device_id}, ocr_accel={_accelerator_config.enable_ocr_acceleration}"
    )
    return _accelerator_config


# ---------------------------------------------------------------------------
# Parallel conversions: thread pool size and CPU threads per model
# ---------------------------------------------------------------------------
#
# The pipeline hashes, converts (Docling) and discovers files on one shared thread
# pool. Its size follows the performance config (`thread_pool_workers`, Configuration
# page) and is never smaller than the file concurrency of a run, so `max_concurrent_files`
# conversions really run at once (it was fixed at 2 until 2026-10-23, which capped every
# run at two conversions whatever the config said). The CPU threads of the Docling
# models (layout, TableFormer) and of each Tesseract process are shared across the pool.

MAX_THREAD_POOL_WORKERS = 32
DEFAULT_THREAD_POOL_WORKERS = 4
MAX_DOCLING_THREADS = 4
_pool_workers_in_force: int = 0


def available_cpu_count() -> int:
    """CPUs this process may run on (affinity aware where the platform reports it)."""
    try:
        return len(os.sched_getaffinity(0))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def _positive_int_env(*names: str) -> Optional[int]:
    """The first positive integer among the environment variables ``names``."""
    for name in names:
        raw = os.getenv(name)
        if raw is None or raw.strip() == "":
            continue
        try:
            value = int(raw)
        except ValueError:
            logger.warning(f"Ignoring non-numeric {name}={raw!r}")
            continue
        if value > 0:
            return value
    return None


def _positive_float_env(*names: str) -> Optional[float]:
    """The first positive number among the environment variables ``names``."""
    for name in names:
        raw = os.getenv(name)
        if raw is None or raw.strip() == "":
            continue
        try:
            value = float(raw)
        except ValueError:
            logger.warning(f"Ignoring non-numeric {name}={raw!r}")
            continue
        if value > 0:
            return value
    return None


def default_thread_pool_workers() -> int:
    """Pool size of a run that passes none: ``INGEST_THREAD_POOL_WORKERS`` or 4."""
    return min(
        MAX_THREAD_POOL_WORKERS,
        _positive_int_env("INGEST_THREAD_POOL_WORKERS") or DEFAULT_THREAD_POOL_WORKERS,
    )


def resolve_thread_pool_workers(configured: Optional[int], max_concurrent_files: int = 1) -> int:
    """Pool size for a run: ``configured`` (``thread_pool_workers``), never below the file concurrency.

    Args:
        configured: The performance config's ``thread_pool_workers``; the default when None/0.
        max_concurrent_files: File concurrency of the run.

    Returns:
        The pool size, 1..MAX_THREAD_POOL_WORKERS.
    """
    base = int(configured) if configured else default_thread_pool_workers()
    return max(1, min(MAX_THREAD_POOL_WORKERS, max(base, int(max_concurrent_files or 1))))


class SlotLimiter:
    """File slots of the concurrent loop whose number can change while the run is going.

    Like ``asyncio.Semaphore(max_slots)``, but the number of slots in use at once is
    ``limit()`` (``max_slots`` when no ``limit`` callable is given, never above it and never
    below one), read again whenever a slot is taken or freed. The ingestion load profile
    lowers it during office hours and raises it again afterwards
    (``backend/services/ingestion_schedule.py``): a lowered limit takes effect as running
    files finish, a raised one admits waiting files at the next release or :meth:`kick`.
    Waiters are admitted in order; a cancelled waiter takes no slot.

    Args:
        max_slots: The run's slot count (its thread pool and worker processes are sized for it).
        limit: Returns the number of slots to use right now; a failing callable means ``max_slots``.
    """

    def __init__(self, max_slots: int, limit: Optional[Callable[[], int]] = None) -> None:
        self._max = max(1, int(max_slots))
        self._limit_fn = limit
        self._active = 0
        self._waiters: deque = deque()

    @property
    def active(self) -> int:
        """Slots in use."""
        return self._active

    @property
    def max_slots(self) -> int:
        """The run's slot count."""
        return self._max

    def limit(self) -> int:
        """Slots to use right now: ``limit()`` clamped to ``1..max_slots``."""
        if self._limit_fn is None:
            return self._max
        try:
            value = int(self._limit_fn())
        except Exception as exc:  # the schedule must never stop the run
            logger.warning(f"Slot limit unavailable, using all {self._max} slots: {exc}")
            return self._max
        return max(1, min(self._max, value))

    async def acquire(self) -> None:
        """Take a slot, waiting while ``limit()`` slots are in use."""
        loop = asyncio.get_running_loop()
        while self._active >= self.limit():
            waiter = loop.create_future()
            self._waiters.append(waiter)
            try:
                await waiter
            except asyncio.CancelledError:
                if waiter.done() and not waiter.cancelled():
                    self._wake()  # admitted but cancelled before running: pass the turn on
                else:
                    try:
                        self._waiters.remove(waiter)
                    except ValueError:
                        pass
                raise
        self._active += 1

    def release(self) -> None:
        """Free a slot and admit waiters up to the current limit."""
        if self._active <= 0:
            raise ValueError("SlotLimiter released more often than acquired")
        self._active -= 1
        self._wake()

    def kick(self) -> None:
        """Re-read the limit and admit waiters it allows (after a raised limit)."""
        self._wake()

    def _wake(self) -> None:
        free = self.limit() - self._active
        while free > 0 and self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                free -= 1


def docling_num_threads(pool_workers: Optional[int] = None) -> int:
    """CPU threads per Docling model (layout, TableFormer) for the pool size in force.

    ``INGEST_DOCLING_THREADS`` (or Docling's own ``OMP_NUM_THREADS``) pins it; otherwise
    the cores are shared evenly across the pool, at most Docling's default of 4.

    Args:
        pool_workers: Pool size to size for; the pool in force (or the default) when omitted.

    Returns:
        Threads per model, at least 1.
    """
    pinned = _positive_int_env("INGEST_DOCLING_THREADS", "OMP_NUM_THREADS")
    if pinned:
        return pinned
    pool = pool_workers or _pool_workers_in_force or default_thread_pool_workers()
    return max(1, min(MAX_DOCLING_THREADS, available_cpu_count() // max(1, pool)))


def conversion_budget_factor(
    parallel_conversions: int,
    threads_per_conversion: Optional[int] = None,
    cpu_count: Optional[int] = None,
) -> float:
    """How much longer one conversion may take when ``parallel_conversions`` share the CPU.

    The timeout formula (:func:`calculate_file_timeout`) describes a conversion that has
    Docling's default 4 threads to itself. With 16 conversions on 20 cores each gets one
    thread (:func:`docling_num_threads`, the Tesseract OpenMP limit), and scans that
    converted within their budget at concurrency 2 timed out at 16 (F1 of the 2026-10-24
    prompt-test log). The factor is the thread share lost (4 / threads) times the
    oversubscription of the cores (conversions * threads / cores), never below 1. The
    ``max_timeout`` cap is not scaled.

    Args:
        parallel_conversions: Conversions running at once (``max_concurrent_files``).
        threads_per_conversion: CPU threads each conversion has; the Docling thread count
            for that many parallel conversions when omitted.
        cpu_count: Cores available; detected when omitted.

    Returns:
        A multiplier >= 1.0 for the per-file budget.
    """
    parallel = max(1, int(parallel_conversions))
    threads = max(1, int(threads_per_conversion or docling_num_threads(parallel)))
    cores = max(1, int(cpu_count if cpu_count is not None else available_cpu_count()))
    thin_share = MAX_DOCLING_THREADS / threads
    oversubscription = (parallel * threads) / cores
    return max(1.0, thin_share) * max(1.0, oversubscription)


def docling_accelerator_options(device: Optional[str] = None, num_threads: Optional[int] = None):
    """Docling ``AcceleratorOptions`` for ``device`` (the effective device when omitted).

    Always a real options object: a plain dict assigned to
    ``pipeline_options.accelerator_options`` is not coerced by pydantic, and Docling
    then failed every conversion with ``'dict' object has no attribute 'device'`` as
    soon as a GPU was visible to the container (found 2026-10-23).

    Args:
        device: ``cpu``, ``cuda``, ``mps`` or ``auto``; ``cuda`` honours the configured
            ``cuda_device_id`` (``cuda:N``).
        num_threads: CPU threads per model; :func:`docling_num_threads` when omitted.

    Returns:
        A ``docling.datamodel.accelerator_options.AcceleratorOptions``.
    """
    from docling.datamodel.accelerator_options import AcceleratorOptions

    device = device or get_effective_device()
    if device == "cuda" and _accelerator_config.cuda_device_id > 0:
        device = f"cuda:{_accelerator_config.cuda_device_id}"
    return AcceleratorOptions(device=device, num_threads=num_threads or docling_num_threads())


# ---------------------------------------------------------------------------
# Media transcription (audio files and the audio track of videos; Whisper via Docling)
# ---------------------------------------------------------------------------
#
# A transcription is not a document conversion: it runs for minutes to hours, scales with
# its torch thread count and is an order of magnitude faster on a GPU. With one thread per
# file slot (the Docling thread share) and the model downloaded at runtime, 16 slots of the
# 2026-11-06 live run stalled for an hour on the first lecture recordings. The media config
# (the performance config's ``media`` section, else INGEST_MEDIA_* / the settings) gives
# transcriptions their own thread count and device, limits how many run at once so they
# never take every file slot, sizes their budget from the media duration, and can defer
# media files to a dedicated run (``retry_media``) instead of transcribing them inline.
# The Whisper model is baked into the base image under DOCLING_ARTIFACTS_PATH
# (backend/Dockerfile.base); a model that is not there is an error, never a download.

#: Error type of a media file recorded for a later media run (``retry_media``)
MEDIA_DEFERRED = "media_deferred"
#: Outcome of an image whose OCR found no text (a photo, a logo, a drawing): read fine,
#: nothing to index, counted on its own (``images_without_text``), never retried
IMAGE_NO_TEXT = "image_no_text"
#: Outcome of a file without any text (an empty Outlook attachment stub, a template, a Word
#: file of pictures without text): the same, counted as ``empty_files``
EMPTY_FILE = "empty_file"
#: The two "nothing to index" outcomes: ``success`` stats, no ``failed_documents`` row
NO_TEXT_OUTCOMES: Tuple[str, ...] = (IMAGE_NO_TEXT, EMPTY_FILE)
MEDIA_MAX_CONCURRENT_CAP = 8
MEDIA_MAX_THREADS = 32
MEDIA_DEVICES: Tuple[str, ...] = ("auto", "cpu", "cuda")
MEDIA_ENV_PREFIX = "INGEST_MEDIA_"

#: Outcome of a raster image below the run's :class:`ImagePolicy` minimum (``error_type``,
#: classification and ``failed_documents`` record); counted apart, not a failure
TINY_IMAGE = "tiny_image"
#: First words of the :class:`IngestionResult` error of such a file (the job's final failure
#: count leaves these out, like duplicates; ``backend/services/ingestion_counters.py``)
TINY_IMAGE_RESULT_PREFIX = "Tiny image skipped"
IMAGE_ENV_PREFIX = "INGEST_IMAGE_"
#: Defaults of the policy: 100 x 100 px and 1 KiB. Of the 778 GIFs of one law-firm corpus
#: still unindexed on 2026-11-19, 78 % were below one of the two (spacers, icons, buttons,
#: rules, e-mail signature logos; docs/26-FORMAT_EDGE_AUDIT.md, "Tiny raster images").
IMAGE_MIN_PIXELS_DEFAULT = 10_000
IMAGE_MIN_BYTES_DEFAULT = 1_024


@dataclass
class ImagePolicy:
    """Which raster images a run skips as worthless before converting them.

    Web pages saved next to their ``…-Dateien`` folders, e-mail attachments and
    practice-management exports leave thousands of spacer, icon, button, rule and logo images
    on a corpus's shares. OCR finds nothing in them, but each one costs a Docling conversion
    (model load in a fresh worker, Tesseract, ~3 s) and ends as a ``no_chunks`` failure that
    retry runs pick up again. A file below either minimum is recorded as ``tiny_image``
    instead, without a conversion; ``0`` disables that minimum.

    Attributes:
        min_pixels: Least ``width x height`` of an image worth OCR; the dimensions come from
            the file header (PIL opens it lazily). A file PIL cannot identify is converted.
        min_bytes: Least file size in bytes; applies whether or not the header can be read.
    """

    min_pixels: int = IMAGE_MIN_PIXELS_DEFAULT
    min_bytes: int = IMAGE_MIN_BYTES_DEFAULT

    @property
    def active(self) -> bool:
        """Whether any minimum is in force."""
        return self.min_pixels > 0 or self.min_bytes > 0

    def describe(self) -> str:
        """One log line: ``min 10000 px, min 1024 bytes`` (or ``off``)."""
        if not self.active:
            return "off"
        parts = []
        if self.min_pixels > 0:
            parts.append(f"min {self.min_pixels} px")
        if self.min_bytes > 0:
            parts.append(f"min {self.min_bytes} bytes")
        return ", ".join(parts)


def coerce_image_policy_value(key: str, value: Any) -> Optional[int]:
    """``value`` for the :class:`ImagePolicy` field ``key`` as a non-negative int, else ``None``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return number


def resolve_image_policy(raw: Optional[Dict[str, Any]] = None) -> ImagePolicy:
    """The tiny-image policy of a run.

    ``raw`` (the performance config's ``images`` section) wins over the ``INGEST_IMAGE_*``
    environment, which wins over the ``ingest_image_*`` settings and the defaults. Unknown
    keys and unusable values are ignored with a warning.

    Args:
        raw: The stored ``images`` mapping, or ``None``.
    """
    fields = {f.name for f in ImagePolicy.__dataclass_fields__.values()}
    values: Dict[str, int] = {}
    try:
        configured = load_settings(use_profile=False)
    except Exception:  # settings need MONGODB_URI etc.; the harness has none
        configured = None
    if configured is not None:
        for key in fields:
            coerced = coerce_image_policy_value(key, getattr(configured, f"ingest_image_{key}", None))
            if coerced is not None:
                values[key] = coerced
    for key in fields:
        env_value = os.getenv(IMAGE_ENV_PREFIX + key.upper())
        if env_value is None or env_value.strip() == "":
            continue
        coerced = coerce_image_policy_value(key, env_value)
        if coerced is None:
            logger.warning(f"Ignoring {IMAGE_ENV_PREFIX + key.upper()}={env_value!r}")
            continue
        values[key] = coerced
    for key, value in (raw or {}).items():
        if key not in fields:
            logger.warning(f"Ignoring unknown image policy setting {key!r}")
            continue
        coerced = coerce_image_policy_value(key, value)
        if coerced is None:
            if value not in (None, ""):
                logger.warning(f"Ignoring unusable image policy setting {key}={value!r}")
            continue
        values[key] = coerced
    return ImagePolicy(**values)


def image_dimensions(file_path: str) -> Optional[Tuple[int, int]]:
    """``(width, height)`` from the image header, or ``None`` when PIL cannot identify the file.

    PIL reads only the header here (no frame is decoded), so this costs one small read even
    on a network share; for a multi-frame file (animated GIF, multi-page TIFF) it is the
    size of the first frame.
    """
    try:
        from PIL import Image

        with Image.open(file_path) as img:
            width, height = img.size
            return int(width), int(height)
    except Exception as exc:  # noqa: BLE001 - the converter will report the real error
        logger.debug(f"Could not read the image header of {file_path}: {exc}")
        return None


def tiny_image_reason(file_path: str, size_bytes: int, policy: ImagePolicy) -> Optional[str]:
    """Why ``file_path`` is skipped under ``policy``, or ``None`` when it is worth converting.

    Args:
        file_path: The file; anything but a raster image (:data:`RASTER_IMAGE_EXTENSIONS`)
            is never skipped.
        size_bytes: Its size on disk.
        policy: The run's minimums (``0`` disables one).
    """
    if not policy.active or not is_raster_image_file(file_path):
        return None
    if policy.min_bytes > 0 and size_bytes < policy.min_bytes:
        return f"{size_bytes} bytes, below {policy.min_bytes}"
    if policy.min_pixels > 0:
        dims = image_dimensions(file_path)
        if dims is not None and dims[0] * dims[1] < policy.min_pixels:
            return f"{dims[0]}x{dims[1]} px, below {policy.min_pixels}"
    return None
#: Seconds of media per MB when ffprobe cannot tell the duration (~128 kbit/s audio, ~1 Mbit/s video)
_MEDIA_SECONDS_PER_MB = {"audio": 60.0, "video": 8.0}


@dataclass
class MediaConfig:
    """How a run transcribes audio and video files.

    Attributes:
        max_concurrent: Transcriptions at once (each also holds one file slot), 1..8.
        threads: Torch CPU threads per transcription; 0 = the cores shared among
            ``max_concurrent`` transcriptions, at most ``MEDIA_MAX_THREADS``.
        device: ``auto`` (CUDA when the container sees a GPU, else the CPU), ``cpu`` or ``cuda``.
        model: Whisper model name (``turbo``, ``small``, ...); it must be baked into the image.
        language: ISO 639-1 code of the recordings (``de``); empty lets Whisper detect it
            from the first 30 seconds.
        defer: Record media files as ``media_deferred`` instead of transcribing them; a run
            with ``retry_media`` transcribes them later.
        video: Transcribe the audio track of video files; off records them as skipped.
        budget_per_media_second: Conversion budget per second of media (a CPU transcription
            with a few threads runs near real time, a GPU one 20-40x faster).
        min_budget_seconds: Least budget of a transcription (model load, short clips).
        max_budget_seconds: Cap of the budget.
    """

    max_concurrent: int = 2
    threads: int = 0
    device: str = "auto"
    model: str = "turbo"
    language: str = ""
    defer: bool = False
    video: bool = True
    budget_per_media_second: float = 4.0
    min_budget_seconds: float = 600.0
    max_budget_seconds: float = 14400.0

    def resolved_threads(self, cpu_count: Optional[int] = None) -> int:
        """CPU threads of one transcription: ``threads``, or the cores shared among ``max_concurrent``."""
        if self.threads > 0:
            return max(1, min(MEDIA_MAX_THREADS, int(self.threads)))
        cores = int(cpu_count) if cpu_count is not None else available_cpu_count()
        return max(1, min(MEDIA_MAX_THREADS, cores // max(1, int(self.max_concurrent))))

    def resolved_device(self) -> str:
        """``cpu`` or ``cuda``: the configured device, ``auto`` resolved against the hardware."""
        if self.device in ("cpu", "cuda"):
            return self.device
        return "cuda" if detect_available_device() == "cuda" else "cpu"

    def language_or_none(self) -> Optional[str]:
        """The configured language code, ``None`` for auto-detection."""
        code = (self.language or "").strip().lower()
        return code or None

    def describe(self) -> str:
        """One log line: ``2 at once, device auto, 10 threads, model turbo, language auto``."""
        return (
            f"{self.max_concurrent} at once, device {self.device}, {self.resolved_threads()} threads, "
            f"model {self.model}, language {self.language_or_none() or 'auto'}"
            + (", video off" if not self.video else "")
            + (", deferred to a media run" if self.defer else "")
        )


def _media_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
    return None


def coerce_media_value(key: str, value: Any) -> Any:
    """``value`` for the :class:`MediaConfig` field ``key``, or ``None`` when it is not usable.

    Integers and numbers are clamped to their caps; ``device`` must be one of
    ``MEDIA_DEVICES``; ``model`` is a non-empty name; ``language`` a code or empty.
    """
    if value is None:
        return None
    try:
        if key == "max_concurrent":
            return max(1, min(MEDIA_MAX_CONCURRENT_CAP, int(value)))
        if key == "threads":
            return max(0, min(MEDIA_MAX_THREADS, int(value)))
        if key == "device":
            device = str(value).strip().lower()
            return device if device in MEDIA_DEVICES else None
        if key == "model":
            model = str(value).strip()
            return model or None
        if key == "language":
            return str(value).strip().lower()
        if key in ("defer", "video"):
            return _media_bool(value)
        if key in ("budget_per_media_second", "min_budget_seconds", "max_budget_seconds"):
            number = float(value)
            return number if number > 0 else None
    except (TypeError, ValueError):
        return None
    return None


def resolve_media_config(raw: Optional[Dict[str, Any]] = None) -> MediaConfig:
    """The media config of a run.

    ``raw`` (the performance config's ``media`` section) wins over the ``INGEST_MEDIA_*``
    environment, which wins over the ``ingest_media_*`` settings and the defaults. Unknown
    keys and unusable values are ignored with a warning.

    Args:
        raw: The stored ``media`` mapping, or ``None``.
    """
    fields = {f.name for f in MediaConfig.__dataclass_fields__.values()}
    values: Dict[str, Any] = {}
    try:
        configured = load_settings(use_profile=False)
    except Exception:  # settings need MONGODB_URI etc.; the harness has none
        configured = None
    if configured is not None:
        for key in fields:
            setting = getattr(configured, f"ingest_media_{key}", None)
            if setting is not None:
                coerced = coerce_media_value(key, setting)
                if coerced is not None:
                    values[key] = coerced
    for key in fields:
        env_value = os.getenv(MEDIA_ENV_PREFIX + key.upper())
        if env_value is None or env_value.strip() == "":
            continue
        coerced = coerce_media_value(key, env_value)
        if coerced is None:
            logger.warning(f"Ignoring {MEDIA_ENV_PREFIX + key.upper()}={env_value!r}")
            continue
        values[key] = coerced
    for key, value in (raw or {}).items():
        if key not in fields:
            logger.warning(f"Ignoring unknown media setting {key!r}")
            continue
        coerced = coerce_media_value(key, value)
        if coerced is None:
            if value not in (None, ""):
                logger.warning(f"Ignoring unusable media setting {key}={value!r}")
            continue
        values[key] = coerced
    config = MediaConfig(**values)
    if config.max_budget_seconds < config.min_budget_seconds:
        config.max_budget_seconds = config.min_budget_seconds
    return config


# The media config in force in this process: the run's (set by ingest_documents), or the one a
# conversion worker process received from its parent (WorkerInit.media), else the defaults
_media_config: MediaConfig = MediaConfig()


def get_media_config() -> MediaConfig:
    """The media config in force in this process."""
    return _media_config


def update_media_config(**fields: Any) -> MediaConfig:
    """Replace the media config in force (``fields`` are :class:`MediaConfig` fields)."""
    global _media_config
    known = {f.name for f in MediaConfig.__dataclass_fields__.values()}
    _media_config = MediaConfig(**{k: v for k, v in fields.items() if k in known})
    return _media_config


def media_duration_seconds(file_path: str, timeout: float = 30.0) -> Optional[float]:
    """Length of a media file in seconds from ``ffprobe``; ``None`` when it cannot be told."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        return None
    try:
        completed = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", file_path],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug(f"ffprobe failed for {file_path}: {exc}")
        return None
    try:
        value = float(completed.stdout.strip().splitlines()[0])
    except (IndexError, ValueError):
        return None
    return value if value > 0 else None


def media_budget_seconds(
    file_path: str, size_bytes: int, config: MediaConfig, duration: Optional[float] = None
) -> float:
    """Conversion budget of a media file: its duration times ``budget_per_media_second``, clamped.

    Args:
        file_path: The media file (its kind decides the size-based fallback).
        size_bytes: Its size, for the fallback when the duration is unknown.
        config: The run's media config.
        duration: Seconds of media when already known; probed with ffprobe when ``None``.
    """
    if duration is None:
        duration = media_duration_seconds(file_path)
    if duration is None:
        per_mb = _MEDIA_SECONDS_PER_MB.get(media_kind(file_path) or "audio", 60.0)
        duration = (max(0, size_bytes) / (1024 * 1024)) * per_mb
    budget = duration * config.budget_per_media_second
    return max(config.min_budget_seconds, min(config.max_budget_seconds, budget))


def whisper_checkpoint_path(model: str, artifacts_path: Optional[str]) -> Optional[str]:
    """Where Whisper loads ``model`` from under ``artifacts_path`` (``large-v3-turbo.pt`` for ``turbo``).

    Returns:
        The checkpoint path, or ``None`` when there is no artifacts path or ``model`` is not a
        name openai-whisper knows (a path or Hugging Face id is loaded as given).
    """
    if not artifacts_path:
        return None
    try:
        from whisper import _MODELS  # type: ignore[attr-defined]
    except ImportError:
        return None
    url = _MODELS.get(model)
    if not url:
        return None
    return os.path.join(artifacts_path, url.rsplit("/", 1)[-1])


# Checkpoints this process verified: path -> (size, mtime); a worker process checks each once
_verified_checkpoints: Dict[str, Tuple[int, float]] = {}


def whisper_checkpoint_problem(model: str, artifacts_path: Optional[str]) -> Optional[str]:
    """Why ``model`` cannot be loaded from ``artifacts_path`` without a download, or ``None``.

    openai-whisper re-downloads a checkpoint whose SHA-256 does not match the one it pins
    (the live container of 2026-11-06 held a partial 893 MB ``large-v3-turbo.pt``, so every
    load started the 1.6 GB download again). The hash is checked once per process and file
    (size and mtime); a missing or corrupt checkpoint is reported, never fetched.

    Args:
        model: Whisper model name (``turbo``).
        artifacts_path: ``DOCLING_ARTIFACTS_PATH``; ``None`` means whisper's own cache (no check).

    Returns:
        A sentence for the error placeholder, or ``None`` when the checkpoint is fine or the
        name is not one whisper downloads (a local path or Hugging Face id).
    """
    checkpoint = whisper_checkpoint_path(model, artifacts_path)
    if checkpoint is None:
        return None
    if not os.path.exists(checkpoint):
        return f"Whisper model {model} is not available under {artifacts_path} ({os.path.basename(checkpoint)} is missing)"
    try:
        stat_result = os.stat(checkpoint)
        fingerprint = (stat_result.st_size, stat_result.st_mtime)
        if _verified_checkpoints.get(checkpoint) == fingerprint:
            return None
        from whisper import _MODELS  # type: ignore[attr-defined]

        expected = _MODELS[model].split("/")[-2]
        digest = hashlib.sha256()
        with open(checkpoint, "rb") as handle:
            for block in iter(lambda: handle.read(8 * 1024 * 1024), b""):
                digest.update(block)
    except (OSError, ImportError, KeyError) as exc:
        return f"Whisper model {model} under {artifacts_path} cannot be checked: {exc}"
    if digest.hexdigest() != expected:
        return (
            f"Whisper model {model} under {artifacts_path} is corrupt or a partial download "
            f"({os.path.basename(checkpoint)}, {stat_result.st_size / (1024 * 1024):.0f} MB, SHA-256 mismatch)"
        )
    _verified_checkpoints[checkpoint] = fingerprint
    return None


def extract_audio_track(video_path: str, wav_path: str, timeout: float = 3600.0) -> None:
    """Write the audio track of ``video_path`` to ``wav_path`` as 16 kHz mono PCM (what Whisper wants).

    Raises:
        RuntimeError: ffmpeg is missing, failed or the file has no audio track.
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise RuntimeError("ffmpeg is not installed")
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-i", video_path, "-vn", "-acodec", "pcm_s16le", "-ar", "16000", "-ac", "1", wav_path,
    ]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"ffmpeg did not finish within {timeout:.0f}s") from exc
    if completed.returncode != 0 or not os.path.exists(wav_path) or os.path.getsize(wav_path) == 0:
        detail = (completed.stderr or "").strip().splitlines()
        raise RuntimeError(
            "ffmpeg could not extract the audio track"
            + (f": {detail[-1][:300]}" if detail else " (no audio stream?)")
        )


@contextlib.contextmanager
def torch_thread_limit(threads: Optional[int]) -> Iterator[None]:
    """Run the block with torch limited to ``threads`` CPU threads (``None`` leaves it alone)."""
    if not threads:
        yield
        return
    try:
        import torch
    except ImportError:
        yield
        return
    previous = torch.get_num_threads()
    try:
        torch.set_num_threads(int(threads))
    except (RuntimeError, ValueError):
        yield
        return
    try:
        yield
    finally:
        try:
            torch.set_num_threads(previous)
        except (RuntimeError, ValueError):
            pass


# Dedicated media workers keep their Whisper converter (and so the model) between files;
# every other process loads it per file and drops it (see enable_media_model_cache)
_media_model_cache_enabled: bool = False
_whisper_converters: Dict[Tuple[str, str, int], Any] = {}


def enable_media_model_cache(enabled: bool) -> None:
    """Keep Whisper converters between files in this process (the run's media workers).

    A media file lands on whichever conversion worker is free, and a model cached in each of
    16 worker processes (3.2 GB on the CPU, 1.6 GB of VRAM) would not fit the box, so the
    conversion workers load it per file (about 30 s: 1.6 GB from disk plus the checksum).
    The run therefore starts ``media.max_concurrent`` dedicated media worker processes
    (:meth:`DocumentIngestionPipeline._start_conversion_pool`), which only transcribe and
    cache the converter; a media run pays the load once per worker.
    """
    global _media_model_cache_enabled
    _media_model_cache_enabled = bool(enabled)
    if not enabled:
        _whisper_converters.clear()


def media_model_cache_enabled() -> bool:
    """Whether this process keeps Whisper converters between files."""
    return _media_model_cache_enabled


def release_torch_memory() -> None:
    """Drop what a transcription left behind (the model is loaded per file, see MediaConfig)."""
    gc.collect()
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:  # noqa: BLE001 - best effort
        pass


# ---------------------------------------------------------------------------
# OCR engine configuration (Docling; scanned PDFs and image files)
# ---------------------------------------------------------------------------

OCR_ENGINE_AUTO = "auto"
SUPPORTED_OCR_ENGINES: Tuple[str, ...] = (OCR_ENGINE_AUTO, "rapidocr", "tesseract", "easyocr")
DEFAULT_OCR_ENGINE = "tesseract"
DEFAULT_OCR_LANGUAGES = "deu,eng"
# Resolution (dots per inch) at which PDF pages are rasterised for the OCR engine.
# Docling's own default is ``scale=3.0`` = 216 dpi; Tesseract is trained on ~300 dpi text.
DEFAULT_OCR_SCAN_DPI = 216
# Megapixel budget of the OCR bitmap for image files (JPG/PNG/TIF). Docling renders
# images at 3x their size in points, i.e. a phone photo without a DPI tag at 3x its
# pixel size (~140 Mpx for a 12 Mpx photo, 20-60 s of Tesseract time). ``0`` = no cap.
DEFAULT_OCR_IMAGE_MAX_MPX = 8
_DOCLING_DEFAULT_OCR_SCALE = 3.0
# Tesseract page segmentation mode per OCR rectangle; ``None`` = Tesseract's default (3).
DEFAULT_OCR_PSM: Optional[int] = None
# Minimum Tesseract OSD "Orientation confidence" before a detected rotation is applied
# to an OCR rectangle outright; below it the rotation is verified by OCRing both ways
# (src/ingestion/ocr_tesseract.py). ``0`` = apply any (Docling's behaviour). On the
# 2026-10-16 scale sample every rotation proposed below 1 on upright pages was wrong, an
# upright Courier page was flipped at 3.99, genuine rotations score >= 10.
DEFAULT_OCR_OSD_MIN_CONFIDENCE = 10.0
# Dilation (page points) Docling applies to the layout clusters before merging the ones that
# touch into one OCR rectangle. Docling's 20 merges stacked tables (gaps of ~24 pt) into one
# crop, on which Tesseract's segmentation drops whole columns of dates and amounts.
DEFAULT_OCR_RECT_DILATION = 20
_OCR_SCALE_MIN, _OCR_SCALE_MAX = 0.25, 8.0
_DOCLING_POINTS_PER_INCH = 72.0
# Image files whose OCR output is noise (a photo of a car, a building site) are stored
# without text instead of polluting the index with letter soup. The gate is a plausibility
# check on the words plus Docling's OCR confidence; photographed documents pass it.
DEFAULT_OCR_IMAGE_NOISE_GATE = True
_NOISE_MIN_WORD_RATIO = 0.45  # share of tokens that look like words (>= 3 letters, a vowel)
_NOISE_SURE_WORD_RATIO = 0.25  # below this the output is soup whatever the confidence says
_NOISE_MAX_OCR_SCORE = 0.65  # Docling per-page OCR confidence below which soup is dropped
_WORDLIKE_TOKEN_RE = re.compile(r"[A-Za-zÄÖÜäöüß]+")
_VOWEL_RE = re.compile(r"[aeiouyäöüAEIOUYÄÖÜ]")


def image_noise_gate_enabled() -> bool:
    """Whether image OCR output is checked for noise (``OCR_IMAGE_NOISE_GATE``, default on)."""
    raw = os.environ.get("OCR_IMAGE_NOISE_GATE")
    if raw is None:
        try:
            raw = str(load_settings(use_profile=False).ocr_image_noise_gate)
        except Exception:  # settings need MONGODB_URI etc.; the harness has none
            raw = None
    if raw is None:
        return DEFAULT_OCR_IMAGE_NOISE_GATE
    return raw.strip().lower() in ("1", "true", "yes", "on")


def image_text_quality(text: str) -> Tuple[int, float]:
    """Token count and the share of tokens that look like words.

    Args:
        text: OCR output of an image.

    Returns:
        ``(tokens, wordlike_ratio)``; the ratio is 0 for an empty text.
    """
    tokens = _WORDLIKE_TOKEN_RE.findall(text or "")
    if not tokens:
        return 0, 0.0
    wordlike = sum(1 for t in tokens if len(t) >= 3 and _VOWEL_RE.search(t))
    return len(tokens), wordlike / len(tokens)


def image_text_is_noise(text: str, ocr_score: Optional[float]) -> bool:
    """Decide whether an image's OCR output is letter soup rather than text.

    Calibrated on 141 phone photos of the 2026-10-16 scale sample: photos without text
    come back with a word-like token ratio below ~0.4 and an OCR confidence below ~0.5,
    photographed letters, forms and screenshots above 0.6 on both.

    Args:
        text: OCR output (Markdown) of the image.
        ocr_score: Docling's OCR confidence for the page (0-1), ``None`` if unknown.

    Returns:
        ``True`` when the text should not be indexed.
    """
    tokens, ratio = image_text_quality(text)
    if tokens == 0:
        return True
    if ratio < _NOISE_SURE_WORD_RATIO:
        return True
    low_score = ocr_score is None or ocr_score < _NOISE_MAX_OCR_SCORE
    return ratio < _NOISE_MIN_WORD_RATIO and low_score


def conversion_ocr_score(result: Any) -> Optional[float]:
    """Mean of Docling's per-page OCR confidence scores of a conversion result, if any."""
    try:
        scores = [float(p.ocr_score) for p in result.confidence.pages.values()]
        scores = [s for s in scores if s == s]  # drop NaN
        return sum(scores) / len(scores) if scores else None
    except Exception:  # noqa: BLE001
        return None


# Docling's table-structure stage (TableFormer) turns detected tables into Markdown tables
# but consumes the OCR cells inside the table region and drops whatever it cannot place in
# a cell; on OCRed Honorarnote / Grundbuch tables that loses dates and amounts. With the
# stage off, table text is kept as plain text lines (row by row), nothing is dropped.
DEFAULT_INGEST_TABLE_STRUCTURE = True


def table_structure_enabled() -> bool:
    """Whether Docling's table-structure stage runs (``INGEST_TABLE_STRUCTURE``)."""
    raw = os.environ.get("INGEST_TABLE_STRUCTURE")
    if raw is None:
        try:
            raw = str(load_settings(use_profile=False).ingest_table_structure)
        except Exception:  # settings need MONGODB_URI etc.; the harness has none
            raw = None
    if raw is None:
        return DEFAULT_INGEST_TABLE_STRUCTURE
    return raw.strip().lower() in ("1", "true", "yes", "on")


# Image-only PDFs (pure scans, no text layer) are OCRed like every other PDF. The skip is the
# legacy pre-check of the concurrent loop: it dropped ~30% of the diejuristin PDFs before OCR
# ran (docs/26-FORMAT_EDGE_AUDIT.md). It stays available for text-only profiles, where a scan
# can only cost OCR time.
DEFAULT_INGEST_SKIP_IMAGE_ONLY_PDF = False


def skip_image_only_pdf_enabled() -> bool:
    """Whether the concurrent loop skips image-only PDFs before OCR (``INGEST_SKIP_IMAGE_ONLY_PDF``)."""
    raw = os.environ.get("INGEST_SKIP_IMAGE_ONLY_PDF")
    if raw is None:
        try:
            raw = str(load_settings(use_profile=False).ingest_skip_image_only_pdf)
        except Exception:  # settings need MONGODB_URI etc.; the harness has none
            raw = None
    if raw is None:
        return DEFAULT_INGEST_SKIP_IMAGE_ONLY_PDF
    return raw.strip().lower() in ("1", "true", "yes", "on")


# Convert files in killable worker processes (src/ingestion/conversion_workers.py). The
# performance config's `process_isolation_enabled` (Configuration page) is the switch; the
# API and the ingestion worker pass the stored value, the CLI falls back to the environment
# and the settings. Off, conversions run on the thread pool, where a timed-out conversion
# cannot be stopped and keeps its slot reserved until it ends.
DEFAULT_INGEST_PROCESS_ISOLATION = True


def process_isolation_enabled(configured: Optional[bool] = None) -> bool:
    """Whether the concurrent loop converts in worker processes it can kill on a timeout.

    Args:
        configured: The performance config's ``process_isolation_enabled`` when the caller has
            it; otherwise ``INGEST_PROCESS_ISOLATION``, then the settings default (on).

    Returns:
        True for process isolation, False for the thread pool.
    """
    if configured is not None:
        return bool(configured)
    raw = os.environ.get("INGEST_PROCESS_ISOLATION")
    if raw is None:
        try:
            raw = str(load_settings(use_profile=False).ingest_process_isolation)
        except Exception:  # settings need MONGODB_URI etc.; the harness has none
            raw = None
    if raw is None:
        return DEFAULT_INGEST_PROCESS_ISOLATION
    return raw.strip().lower() in ("1", "true", "yes", "on")


# Per-file stats (`ingestion_stats`, `failed_documents`) are written in batches during a run:
# every N recorded files or every M seconds, whichever comes first, and once more at the end.
DEFAULT_STATS_FLUSH_FILES = 25
DEFAULT_STATS_FLUSH_SECONDS = 60.0


#: ``documents.content`` is capped at this many UTF-8 bytes. MongoDB rejects a document
#: over 16 MB (BSON); the chunks carry the whole text, ``content`` only feeds the document
#: viewer's text fallback and the title/metadata extraction.
DEFAULT_MAX_DOCUMENT_CONTENT_BYTES = 8 * 1024 * 1024


def max_document_content_bytes() -> int:
    """The cap on ``documents.content`` in bytes (``INGEST_MAX_DOCUMENT_CONTENT_MB``, default 8)."""
    raw = os.environ.get("INGEST_MAX_DOCUMENT_CONTENT_MB", "").strip()
    if raw:
        try:
            return max(1, min(15, int(float(raw)))) * 1024 * 1024
        except ValueError:
            logger.warning(f"Ignoring non-numeric INGEST_MAX_DOCUMENT_CONTENT_MB={raw!r}")
    return DEFAULT_MAX_DOCUMENT_CONTENT_BYTES


def cap_document_content(content: str, limit: int) -> Tuple[str, Optional[int]]:
    """Cut ``content`` to at most ``limit`` UTF-8 bytes for storage in ``documents.content``.

    Three law commentaries of one corpus (12-30 MB of text) were converted, chunked and
    embedded for four to five and a half hours each and then failed at the insert with
    "BSON document too large" (``docs/27-POST_INGESTION_VALIDATION.md``). The cut is made at
    a line end when one is near; the chunks are not affected.

    Args:
        content: The document's full text.
        limit: Maximum size in bytes.

    Returns:
        ``(stored_content, full_size_in_bytes)``; the size is ``None`` when nothing was cut.
    """
    if len(content) * 4 <= limit:  # a character is at most four bytes
        return content, None
    encoded = content.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return content, None
    cut = encoded[:limit].decode("utf-8", errors="ignore")
    line_end = cut.rfind(chr(10))
    if line_end > len(cut) - 4096:
        cut = cut[:line_end]
    return cut, len(encoded)


class EmbeddingFailedError(Exception):
    """No chunk of a document could be embedded: nothing is stored, the file is recorded as failed.

    Until 2026-11-11 such a document was stored without chunks and counted as ingested:
    while the embedder was degraded on 2026-11-01, 50 e-mails and Word files of one corpus
    ended up in ``documents`` with ``chunks_count`` 0, invisible to search and skipped by
    every later run (``docs/27-POST_INGESTION_VALIDATION.md``).
    """


class UnreadableFileError(Exception):
    """A reader could not read the file: nothing is stored and the file is recorded as failed.

    Until 2026-10-26 the readers' ``[Error: Could not read file …]`` placeholder was stored,
    chunked and embedded as the document's content (F26 of the prompt-test log), so the file
    counted as ingested and a question naming it got the error string as its source.

    ``error_type`` is what ``failed_documents`` records: ``"error"`` (retried with
    ``retry_errors``) or ``"encrypted"`` for a password-protected file, which no retry can
    read (:func:`placeholder_error_type`).
    """

    def __init__(self, message: str, error_type: str = "error") -> None:
        super().__init__(message)
        self.error_type = error_type


# The placeholder table lives in a module without heavy imports (the purge and the search
# path use it too); the names stay importable from here.
from src.ingestion.placeholders import (  # noqa: E402,F401
    EMPTY_PLACEHOLDER_PREFIX,
    EMPTY_PLACEHOLDER_PREFIXES,
    ENCRYPTED_ERROR_TYPE,
    ENCRYPTED_MARKER,
    ERROR_PLACEHOLDER_PREFIXES,
    MEDIA_PLACEHOLDER_PREFIXES,
    PLACEHOLDER_PREFIXES,
    no_text_kind,
    placeholder_error_type,
    placeholder_kind,
)


#: Selective-retry flags of an ingestion request -> the recorded error type they ask to retry
RETRY_FLAG_ERROR_TYPES: Dict[str, str] = {
    "retry_timeouts": "timeout",
    "retry_errors": "error",
    "retry_no_chunks": "no_chunks",
    "retry_image_only_pdfs": "image_only_pdf",
    "retry_media": "media_deferred",  # audio/video deferred to a media run (MEDIA_DEFERRED)
    "retry_tiny_images": "tiny_image",  # raster images skipped under the ImagePolicy (TINY_IMAGE)
}


def retry_error_types(config: Optional[Dict[str, Any]]) -> frozenset:
    """The error types a job's config asks to retry (its ``retry_*`` flags)."""
    if not config:
        return frozenset()
    return frozenset(error_type for flag, error_type in RETRY_FLAG_ERROR_TYPES.items() if config.get(flag))


def complete_documents_filter() -> Dict[str, Any]:
    """Query clause for stored documents that have all their chunks.

    A document stored with part of its chunks (its embedding budget ran out, F44) carries
    ``metadata.chunks_pending > 0`` until the run's embedding backlog appends the rest. The
    backlog lives in memory, so after a restart (or when the backlog gave up on the
    document) nothing would finish it; the incremental filters therefore treat such a
    document as not ingested, and the file is converted again and replaces it.
    """
    return {"metadata.chunks_pending": {"$not": {"$gt": 0}}}


async def failed_paths_of_job(db: Any, job_id: Optional[str], retry_types: frozenset = frozenset()) -> Dict[str, str]:
    """``file_path -> error_type`` of the failures a job recorded that its resume must not redo.

    A resumed job knows only the ``documents`` collection, so every file that timed out,
    errored or produced no chunks before the restart looked new and was processed again
    (F23: 553 timeouts on 451 files in the first 4 h after a resume). The failures the run
    wrote to ``failed_documents`` (F2) are skipped unless the job's ``retry_*`` flags ask for
    that error type or the record was resolved. A timeout whose retry was still queued when
    the run ended (``retry_pending``) is not a final failure and is attempted again.

    A file with several open records (an October ``no_chunks`` row and the
    ``image_only_pdf`` row its retry wrote) is judged by its newest record (``failed_at``):
    that is the outcome of the last attempt, the one a ``retry_*`` flag names. Until
    2026-11-19 any open record of a non-retried type kept the file out of the queue, and
    the image-only retry of one corpus skipped 55 of its targets that way.

    Args:
        db: The profile's database (``failed_documents`` collection), or ``None``.
        job_id: The job being resumed.
        retry_types: Error types the job's config asks to retry (:func:`retry_error_types`).
    """
    if db is None or not job_id:
        return {}
    newest: Dict[str, Tuple[str, str]] = {}  # file_path -> (failed_at, error_type) of the latest record
    cursor = db["failed_documents"].find(
        {"job_id": job_id, "resolved": {"$ne": True}, "retry_pending": {"$ne": True}},
        {"file_path": 1, "error_type": 1, "failed_at": 1},
    )
    async for doc in cursor:
        path = doc.get("file_path")
        if not path:
            continue
        stamp = str(doc.get("failed_at") or "")
        if path not in newest or stamp >= newest[path][0]:
            newest[path] = (stamp, doc.get("error_type") or "error")
    return {path: error_type for path, (_, error_type) in newest.items() if error_type not in retry_types}


def stats_flush_config() -> Tuple[int, float]:
    """``(files, seconds)`` between flushes of the per-file stats of a run.

    ``INGEST_STATS_FLUSH_FILES`` / ``INGEST_STATS_FLUSH_SECONDS`` win, then the settings
    (``ingest_stats_flush_files`` / ``ingest_stats_flush_seconds``), then 25 files / 60 s.

    Returns:
        Files per batch (>= 1) and seconds between time-based flushes (>= 1).
    """
    files = _positive_int_env("INGEST_STATS_FLUSH_FILES")
    seconds = _positive_float_env("INGEST_STATS_FLUSH_SECONDS")
    if files is None or seconds is None:
        try:
            configured = load_settings(use_profile=False)
        except Exception:  # settings need MONGODB_URI etc.; the harness has none
            configured = None
        if configured is not None:
            files = files or getattr(configured, "ingest_stats_flush_files", None)
            seconds = seconds or getattr(configured, "ingest_stats_flush_seconds", None)
    return (
        max(1, int(files or DEFAULT_STATS_FLUSH_FILES)),
        max(1.0, float(seconds or DEFAULT_STATS_FLUSH_SECONDS)),
    )


# ---------------------------------------------------------------------------
# Budget of the steps after the conversion (chunking, embedding, storing), F44
# ---------------------------------------------------------------------------
#
# Until 2026-10-28 the per-file budget (calculate_file_timeout) wrapped the whole file:
# conversion, chunking, embedding and the MongoDB writes. While the embedder was slow, a
# document whose conversion had finished within its budget timed out in the embedder queue,
# was not stored, and its 20 minutes of conversion were re-queued for a retry that failed
# the same way (46 of 49 timeouts in 12 h). The conversion now has that budget to itself;
# the steps after it get one derived from the amount of work.

DEFAULT_EMBED_BUDGET_FLOOR_SECONDS = 600.0
DEFAULT_EMBED_BUDGET_MARGIN = 3.0
DEFAULT_EMBED_BUDGET_MAX_SECONDS = 14400.0
#: Assumed until the embedder has measured anything: ~500 tokens/s as seen by one file.
DEFAULT_EMBED_SECONDS_PER_1K_TOKENS = 2.0
#: Passes the embedding backlog gives one document before its remainder is left as partial.
MAX_EMBEDDING_BACKLOG_PASSES = 3
#: The hard cap on a task after its conversion is this many embedding budgets plus a grace; a safety
#: net for a task that hangs, never reached by an embedding that merely runs late (the cooperative
#: deadline overshoots by at most one batch, which the same throughput measurement predicts).
INDEXING_HARD_CAP_BUDGETS = 3
INDEXING_HARD_CAP_GRACE_SECONDS = 300.0
#: Budget of a file's OCR repair and chunking, counted from the end of its conversion
#: (``INGEST_CHUNK_BUDGET_SECONDS``); chunking a 2,000-page book takes seconds, so a file
#: still chunking after this is spinning (a pathological table) and is recorded as a timeout.
DEFAULT_CHUNK_BUDGET_SECONDS = 600.0
#: Threads of the pool that runs OCR repair and chunking off the event loop. Chunking is
#: Python code under the GIL, so more threads would only share the same core.
POST_CONVERSION_THREADS = 2


@dataclass(frozen=True)
class EmbeddingBudgetConfig:
    """How the budget of a document's chunking + embedding + storing phase is derived.

    Attributes:
        floor_seconds: Least budget, whatever the work.
        margin: Multiplier on the time the embedder's recent throughput predicts.
        max_seconds: Cap; a document that needs more is stored partially and finished
            from the embedding backlog.
        default_seconds_per_1k_tokens: Assumed throughput before the embedder measured any.
    """

    floor_seconds: float = DEFAULT_EMBED_BUDGET_FLOOR_SECONDS
    margin: float = DEFAULT_EMBED_BUDGET_MARGIN
    max_seconds: float = DEFAULT_EMBED_BUDGET_MAX_SECONDS
    default_seconds_per_1k_tokens: float = DEFAULT_EMBED_SECONDS_PER_1K_TOKENS


def embedding_budget_config() -> EmbeddingBudgetConfig:
    """The embedding budget settings of this process.

    ``INGEST_EMBED_BUDGET_FLOOR_SECONDS`` / ``INGEST_EMBED_BUDGET_MARGIN`` /
    ``INGEST_EMBED_BUDGET_MAX_SECONDS`` win, then the settings fields of the same names,
    then 600 s / 3 / 4 h.
    """
    floor = _positive_float_env("INGEST_EMBED_BUDGET_FLOOR_SECONDS")
    margin = _positive_float_env("INGEST_EMBED_BUDGET_MARGIN")
    cap = _positive_float_env("INGEST_EMBED_BUDGET_MAX_SECONDS")
    if floor is None or margin is None or cap is None:
        try:
            configured = load_settings(use_profile=False)
        except Exception:  # settings need MONGODB_URI etc.; the harness has none
            configured = None
        if configured is not None:
            floor = floor or getattr(configured, "ingest_embed_budget_floor_seconds", None)
            margin = margin or getattr(configured, "ingest_embed_budget_margin", None)
            cap = cap or getattr(configured, "ingest_embed_budget_max_seconds", None)
    floor = float(floor or DEFAULT_EMBED_BUDGET_FLOOR_SECONDS)
    cap = float(cap or DEFAULT_EMBED_BUDGET_MAX_SECONDS)
    return EmbeddingBudgetConfig(
        floor_seconds=floor,
        margin=float(margin or DEFAULT_EMBED_BUDGET_MARGIN),
        max_seconds=max(floor, cap),
    )


def chunking_budget_seconds() -> float:
    """Seconds a file's OCR repair and chunking may take after its conversion.

    ``INGEST_CHUNK_BUDGET_SECONDS`` wins, then the settings field of the same name, then
    :data:`DEFAULT_CHUNK_BUDGET_SECONDS`.
    """
    seconds = _positive_float_env("INGEST_CHUNK_BUDGET_SECONDS")
    if seconds is None:
        try:
            configured = load_settings(use_profile=False)
        except Exception:  # settings need MONGODB_URI etc.; the harness has none
            configured = None
        if configured is not None:
            seconds = getattr(configured, "ingest_chunk_budget_seconds", None)
    return float(seconds or DEFAULT_CHUNK_BUDGET_SECONDS)


@dataclass
class IndexingBudget:
    """The budget of one document's steps after its conversion, counted from chunking's end.

    Attributes:
        tokens: Tokens of the chunks to embed.
        seconds: Budget in seconds (:func:`indexing_budget`).
        seconds_per_1k_tokens: Embedder throughput the budget was derived from.
        started_at: ``time.monotonic()`` when the embedding started.
    """

    tokens: int
    seconds: float
    seconds_per_1k_tokens: float
    started_at: float = field(default_factory=time.monotonic)

    @property
    def deadline(self) -> float:
        """When the embedding stops starting new batches (cooperative, checked between batches)."""
        return self.started_at + self.seconds

    @property
    def hard_deadline(self) -> float:
        """When the loop cancels a task that is still running after its conversion: a safety net."""
        return self.started_at + INDEXING_HARD_CAP_BUDGETS * self.seconds + INDEXING_HARD_CAP_GRACE_SECONDS


def indexing_budget(
    tokens: int,
    seconds_per_1k_tokens: Optional[float],
    config: Optional[EmbeddingBudgetConfig] = None,
) -> IndexingBudget:
    """Budget for chunking + embedding + storing ``tokens`` tokens of chunks.

    ``margin`` times the time the embedder's recent throughput predicts (as one file sees
    it, queueing behind the other files included), never below the floor and never above the
    cap. A slow embedder therefore stretches the allowance; only when even the cap runs out
    is the document stored with the chunks embedded so far (F44).

    Args:
        tokens: Tokens to embed (sum of the chunks' token counts).
        seconds_per_1k_tokens: Recent wall seconds per 1,000 tokens
            (``EmbeddingGenerator.recent_seconds_per_1k_tokens``); the default when ``None``.
        config: Floor, margin and cap; :func:`embedding_budget_config` when omitted.
    """
    cfg = config or embedding_budget_config()
    rate = seconds_per_1k_tokens if seconds_per_1k_tokens and seconds_per_1k_tokens > 0 else cfg.default_seconds_per_1k_tokens
    predicted = max(0, int(tokens)) / 1000.0 * rate
    seconds = min(cfg.max_seconds, max(cfg.floor_seconds, predicted * cfg.margin))
    return IndexingBudget(tokens=max(0, int(tokens)), seconds=seconds, seconds_per_1k_tokens=rate)


@dataclass(frozen=True)
class ConversionOptions:
    """Per-attempt options of one conversion (picklable: they travel to the worker process).

    Attributes:
        table_structure: Run Docling's table-structure stage (TableFormer) for this file;
            ``None`` keeps the run's setting. The last retry of a timed-out PDF turns it
            off: TableFormer on the CPU is what pushes table-heavy PDFs past the budget
            (F43), and a document without Markdown tables beats no document at all.
    """

    table_structure: Optional[bool] = None

    def to_dict(self) -> Dict[str, Any]:
        """The options that differ from the run's defaults, as keyword arguments."""
        return {key: value for key, value in asdict(self).items() if value is not None}

    def describe(self) -> str:
        """Short log form (``"table structure off"``), empty when nothing differs."""
        parts = []
        if self.table_structure is False:
            parts.append("table structure off")
        elif self.table_structure is True:
            parts.append("table structure on")
        return ", ".join(parts)


def retry_conversion_options(file_path: str, retry_attempt: int, max_retries: int) -> Optional[ConversionOptions]:
    """What a retry of a timed-out conversion does differently.

    Every retry gets a larger budget (:func:`calculate_file_timeout` lifts its cap per
    attempt); the last allowed attempt of a PDF also drops the table-structure stage.

    Args:
        file_path: The file being retried.
        retry_attempt: Attempt number (0 = first try; retries start at 1).
        max_retries: The run's retry count (``TimeoutConfig.max_retries``).

    Returns:
        The options of that attempt, or ``None`` for the run's defaults.
    """
    if retry_attempt <= 0 or retry_attempt < max_retries:
        return None
    if not file_path.lower().endswith(".pdf"):
        return None
    return ConversionOptions(table_structure=False)


# Keep page headers and footers (Docling's "furniture" content layer) in the stored content
# and in the chunks. Docling drops them by default, which loses the Geschäftszahl header of
# court documents, ERV delivery stamps and the bank details in letter footers.
DEFAULT_INGEST_PAGE_FURNITURE = True


def include_page_furniture() -> bool:
    """Whether page headers/footers are kept (``INGEST_PAGE_FURNITURE``, default on)."""
    raw = os.environ.get("INGEST_PAGE_FURNITURE")
    if raw is None:
        try:
            raw = str(load_settings(use_profile=False).ingest_page_furniture)
        except Exception:  # settings need MONGODB_URI etc.; the harness has none
            raw = None
    if raw is None:
        return DEFAULT_INGEST_PAGE_FURNITURE
    return raw.strip().lower() in ("1", "true", "yes", "on")


def document_content_layers():
    """Docling content layers to export/chunk, or ``None`` for Docling's default (body only)."""
    if not include_page_furniture():
        return None
    from docling_core.types.doc import ContentLayer

    return {ContentLayer.BODY, ContentLayer.FURNITURE}


def export_document_markdown(document: Any, with_furniture: bool = False) -> str:
    """Export a DoclingDocument to Markdown the way the ingestion pipeline stores it.

    Args:
        document: Converted ``DoclingDocument``.
        with_furniture: Include page headers/footers whatever ``INGEST_PAGE_FURNITURE`` says
            (the reader's last resort for a page whose only text is its header).

    Returns:
        Markdown including page headers/footers when ``INGEST_PAGE_FURNITURE`` is on.
    """
    layers = document_content_layers()
    if with_furniture and layers is None:
        from docling_core.types.doc import ContentLayer

        layers = {ContentLayer.BODY, ContentLayer.FURNITURE}
    if layers is None:
        return document.export_to_markdown()
    return document.export_to_markdown(included_content_layers=layers)


# ---------------------------------------------------------------------------
# Email (.msg/.eml) attachment extraction
# ---------------------------------------------------------------------------
# By default emails store only the body, headers and a list of attachment filenames; the
# attached PDFs/scans/documents - which in a law-firm corpus routinely carry the substantive
# content - are not opened. When MSG_EXTRACT_ATTACHMENTS is on, each substantive attachment is
# written to a temp file and run back through the normal document reader (PDF -> OCR,
# .doc -> antiword, .docx -> Docling, images -> OCR) and its text appended to the email content.

DEFAULT_MSG_EXTRACT_ATTACHMENTS = False
DEFAULT_MSG_ATTACHMENT_MAX_MB = 25
DEFAULT_MSG_ATTACHMENT_MAX_COUNT = 20

# Attachment names/extensions that never carry substantive content.
_EMAIL_ATTACHMENT_NOISE_NAME = re.compile(r"(?:smime\.p7[sm]|winmail\.dat)$", re.I)
_EMAIL_ATTACHMENT_SKIP_EXT = frozenset({".p7s", ".p7m", ".p7c", ".asc", ".sig", ".ics", ".vcf"})
# Nested emails and media are not extracted from attachments (recursion / size / broken paths).
_EMAIL_ATTACHMENT_AUDIO_VIDEO = frozenset({
    ".mp3", ".wav", ".m4a", ".flac", ".mp4", ".avi", ".mkv", ".mov", ".webm", ".wmv",
})
_EMAIL_INLINE_IMAGE_EXT = frozenset({".png", ".gif", ".jpg", ".jpeg", ".bmp", ".webp"})
_EMAIL_INLINE_IMAGE_MIN_BYTES = 50 * 1024  # smaller images are treated as logos/signatures
_EMAIL_ATTACHMENT_PLACEHOLDER_RE = re.compile(r"^\s*\[(?:Video|Image|Skipped|Error|Empty email):", re.I)


def email_attachment_text_extensions() -> frozenset:
    """Attachment extensions whose text is extracted (documents + images, not email/media)."""
    return frozenset(SUPPORTED_INGESTION_EXTENSIONS) - {".msg", ".eml"} - _EMAIL_ATTACHMENT_AUDIO_VIDEO


def resolve_msg_attachment_config() -> Tuple[bool, int, int]:
    """Resolve ``(enabled, max_bytes, max_count)`` for email attachment extraction.

    Resolution order per value: environment (``MSG_EXTRACT_ATTACHMENTS``,
    ``MSG_ATTACHMENT_MAX_MB``, ``MSG_ATTACHMENT_MAX_COUNT``), then ``src.settings.Settings``,
    then the module defaults. A bad number is logged and replaced by its default.

    Returns:
        ``(enabled, max_bytes, max_count)``; ``max_bytes``/``max_count`` of 0 means no cap.
    """
    enabled_raw = os.environ.get("MSG_EXTRACT_ATTACHMENTS")
    mb_raw = os.environ.get("MSG_ATTACHMENT_MAX_MB")
    count_raw = os.environ.get("MSG_ATTACHMENT_MAX_COUNT")
    if enabled_raw is None or mb_raw is None or count_raw is None:
        try:
            settings = load_settings(use_profile=False)
            if enabled_raw is None:
                enabled_raw = str(settings.msg_extract_attachments)
            if mb_raw is None:
                mb_raw = str(settings.msg_attachment_max_mb)
            if count_raw is None:
                count_raw = str(settings.msg_attachment_max_count)
        except Exception:  # settings need MONGODB_URI etc.; the harness has none
            pass
    enabled = (enabled_raw or str(DEFAULT_MSG_EXTRACT_ATTACHMENTS)).strip().lower() in (
        "1", "true", "yes", "on",
    )
    max_mb = _parse_optional_int(mb_raw, "MSG_ATTACHMENT_MAX_MB")
    max_mb = DEFAULT_MSG_ATTACHMENT_MAX_MB if max_mb is None or max_mb < 0 else max_mb
    max_count = _parse_optional_int(count_raw, "MSG_ATTACHMENT_MAX_COUNT")
    max_count = DEFAULT_MSG_ATTACHMENT_MAX_COUNT if max_count is None or max_count < 0 else max_count
    return enabled, max_mb * 1024 * 1024, max_count


def extract_email_attachment_text(
    attachments: List[Tuple[str, bytes]],
    reader: Callable[[str], Tuple[str, Any]],
    max_bytes: int,
    max_count: int,
) -> List[str]:
    """Extract text from email attachments by reusing the document reader.

    Each attachment is written to a temporary file with its own extension and passed to
    ``reader`` (normally :meth:`DocumentIngestionPipeline._read_document`), so PDFs are OCRed,
    ``.doc`` goes through antiword, ``.docx`` through Docling and images through OCR. Noise
    attachments (``smime.p7s``, ``winmail.dat``, signatures, calendar/contact files, tiny inline
    logo images), nested emails, audio/video, unsupported types and oversized files are skipped.
    One bad attachment never fails the email: each is isolated in a ``try``/``except``.

    Args:
        attachments: ``(filename, data)`` pairs; empty/non-bytes data is skipped.
        reader: Callable returning ``(markdown_text, docling_doc)`` for a file path.
        max_bytes: Skip attachments whose data exceeds this size (0 = no limit).
        max_count: Extract from at most this many attachments (0 = no limit).

    Returns:
        Markdown blocks (``### Attachment: <name>`` + text), one per attachment with usable text.
    """
    import tempfile

    blocks: List[str] = []
    allowed = email_attachment_text_extensions()
    processed = 0
    for name, data in attachments:
        if max_count and processed >= max_count:
            break
        name = name or "unnamed"
        ext = os.path.splitext(name)[1].lower()
        if not isinstance(data, (bytes, bytearray)) or not data:
            continue
        if _EMAIL_ATTACHMENT_NOISE_NAME.search(name) or ext in _EMAIL_ATTACHMENT_SKIP_EXT:
            continue
        if ext not in allowed:
            continue
        if ext in _EMAIL_INLINE_IMAGE_EXT and len(data) < _EMAIL_INLINE_IMAGE_MIN_BYTES:
            continue  # logo / signature image, not a document scan
        if max_bytes and len(data) > max_bytes:
            logger.info(
                f"Skipping large email attachment {name} "
                f"({len(data) / 1024 / 1024:.1f}MB exceeds cap)"
            )
            continue
        processed += 1
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(suffix=ext, prefix="recallhub-att-")
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            text, _doc = reader(tmp)
            stripped = (text or "").strip()
            if stripped and len(stripped) > 10 and not _EMAIL_ATTACHMENT_PLACEHOLDER_RE.match(stripped):
                blocks.append(f"### Attachment: {name}\n\n{stripped}")
            else:
                logger.debug(f"Email attachment {name} produced no usable text")
        except Exception as exc:  # noqa: BLE001 - one bad attachment must not fail the email
            logger.warning(f"Failed to extract email attachment {name}: {exc}")
        finally:
            if tmp and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    return blocks


# ISO 639-2/T codes (= Tesseract traineddata names) -> EasyOCR two-letter codes.
# Two-letter input is accepted as well and normalised to the three-letter form.
_OCR_LANGUAGE_CODES: Dict[str, str] = {
    "deu": "de", "eng": "en", "fra": "fr", "ita": "it", "spa": "es", "nld": "nl",
    "por": "pt", "pol": "pl", "ces": "cs", "slk": "sk", "slv": "sl", "hrv": "hr",
    "hun": "hu", "ron": "ro", "tur": "tr", "rus": "ru", "ukr": "uk", "dan": "da",
    "swe": "sv", "nor": "no", "fin": "fi", "ell": "el", "bul": "bg", "srp": "rs_latin",
    "lat": "la",
}
_OCR_LANGUAGE_ALIASES: Dict[str, str] = {
    **{two: three for three, two in _OCR_LANGUAGE_CODES.items() if len(two) == 2},
    "ger": "deu", "german": "deu", "english": "eng", "fre": "fra", "french": "fra",
    "dut": "nld", "cze": "ces", "rum": "ron", "gre": "ell", "scc": "srp",
}


@dataclass(frozen=True)
class OcrConfig:
    """Resolved OCR engine selection for Docling's PDF/image pipelines.

    Attributes:
        engine: One of ``SUPPORTED_OCR_ENGINES``. ``auto`` keeps Docling's own
            ``OcrAutoOptions`` behaviour (today that resolves to RapidOCR).
        languages: ISO 639-2 codes in priority order, e.g. ``("deu", "eng")``.
            Mapped to the engine's own codes by :func:`build_ocr_options`.
    """

    engine: str = DEFAULT_OCR_ENGINE
    languages: Tuple[str, ...] = ("deu", "eng")
    scan_dpi: int = DEFAULT_OCR_SCAN_DPI
    image_max_mpx: int = DEFAULT_OCR_IMAGE_MAX_MPX
    psm: Optional[int] = DEFAULT_OCR_PSM
    tessdata_path: Optional[str] = None
    osd_min_confidence: float = DEFAULT_OCR_OSD_MIN_CONFIDENCE
    rect_dilation: int = DEFAULT_OCR_RECT_DILATION

    def describe(self) -> str:
        """Short human-readable form for logs."""
        if self.engine == OCR_ENGINE_AUTO:
            return "auto (Docling default)"
        extras: List[str] = []
        if self.scan_dpi != DEFAULT_OCR_SCAN_DPI:
            extras.append(f"scan_dpi={self.scan_dpi}")
        if self.image_max_mpx != DEFAULT_OCR_IMAGE_MAX_MPX:
            extras.append(f"image_max_mpx={self.image_max_mpx}")
        if self.psm is not None:
            extras.append(f"psm={self.psm}")
        if self.tessdata_path:
            extras.append(f"tessdata={self.tessdata_path}")
        if self.osd_min_confidence != DEFAULT_OCR_OSD_MIN_CONFIDENCE:
            extras.append(f"osd_min_conf={self.osd_min_confidence:g}")
        if self.rect_dilation != DEFAULT_OCR_RECT_DILATION:
            extras.append(f"rect_dilation={self.rect_dilation}")
        suffix = (" " + " ".join(extras)) if extras else ""
        if self.engine == "rapidocr":
            return f"rapidocr (languages not configurable){suffix}"
        return f"{self.engine} lang={'+'.join(self.languages)}{suffix}"

    def pdf_scale(self) -> float:
        """Docling ``ocr_options.scale`` for PDF pages (points -> OCR pixels)."""
        return _clamp_scale(self.scan_dpi / _DOCLING_POINTS_PER_INCH)

    def image_scale(self, width_px: int, height_px: int, dpi: Optional[float]) -> Optional[float]:
        """Docling ``ocr_options.scale`` for an image file, or ``None`` to keep Docling's default.

        Docling sizes an image page in points from its DPI tag (72 dpi when the tag is
        missing) and renders the OCR bitmap at ``scale`` (3.0) pixels per point, so a
        12 Mpx phone photo without a DPI tag becomes a ~140 Mpx bitmap and costs 20-60 s
        of Tesseract time. The scale returned here keeps Docling's 3.0 unless the bitmap
        would exceed ``image_max_mpx`` megapixels, in which case it is reduced so the
        bitmap lands on that budget. A 300-dpi A4 scan image (4.5 Mpx at scale 3) is not
        affected; scan images are measurably worse at other scales.

        Args:
            width_px: Image width in pixels.
            height_px: Image height in pixels.
            dpi: DPI tag of the image, if any.

        Returns:
            Scale factor, or ``None`` when ``image_max_mpx`` is 0 (no cap).
        """
        if self.image_max_mpx <= 0:
            return None
        effective_dpi = dpi if dpi and dpi > 1 else _DOCLING_POINTS_PER_INCH
        width_pt = max(width_px, 1) * _DOCLING_POINTS_PER_INCH / effective_dpi
        height_pt = max(height_px, 1) * _DOCLING_POINTS_PER_INCH / effective_dpi
        budget_scale = (self.image_max_mpx * 1_000_000 / (width_pt * height_pt)) ** 0.5
        return _clamp_scale(min(_DOCLING_DEFAULT_OCR_SCALE, budget_scale))


def _clamp_scale(scale: float) -> float:
    return round(min(max(scale, _OCR_SCALE_MIN), _OCR_SCALE_MAX), 4)


def prepare_image_for_docling(image_path: str) -> Tuple[str, Optional[str]]:
    """Return a path Docling's image backend can load, re-saving the file when it cannot.

    Docling rejects two kinds of files that phones and cameras produce routinely: JPEGs
    whose DPI tag is ``(0, 0)`` (screenshots, some Apple exports; ``_validate_dpi`` raises)
    and MPO multi-picture containers (Canon). Both are re-saved as a plain PNG without a DPI
    tag in a temporary file. An animated GIF is re-saved the same way, as its first frame:
    Docling's image backend turns every frame into a page, so a 75-frame web icon cost 78 s
    of OCR and a 27-frame banner repeated its text 27 times (docs/26, "Tiny raster images").
    Everything else is passed through untouched; multi-page TIFFs have their own reader.

    Args:
        image_path: The image file about to be converted.

    Returns:
        ``(path_to_convert, temp_path)``; ``temp_path`` is ``None`` when the original is used
        and must otherwise be removed by the caller after the conversion.

    Raises:
        NotARasterImageError: PIL opened the file but found no image format in it (a CSS or
            JavaScript file under a ``.gif`` name): Docling would sniff it as a CSV table.
    """
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError:
        return image_path, None
    try:
        with Image.open(image_path) as img:
            dpi = img.info.get("dpi")
            # TIFF DPI tags are PIL IFDRational values: coerce instead of rejecting the type
            # (every TIFF used to be re-saved needlessly, docs/26)
            values = [_dpi_number(v) for v in dpi] if isinstance(dpi, tuple) and len(dpi) == 2 else None
            bad_dpi = dpi is not None and (values is None or any(v is None or v <= 0 or v != v for v in values))
            animated = img.format == "GIF" and int(getattr(img, "n_frames", 1)) > 1
            if img.format != "MPO" and not bad_dpi and not animated:
                return image_path, None
            import tempfile

            fd, tmp = tempfile.mkstemp(suffix=".png", prefix="recallhub-img-")
            os.close(fd)
            if animated:
                img.seek(0)
            frame = img.convert("RGB") if img.mode not in ("L", "RGB") else img.copy()
            frame.save(tmp, "PNG")
            if animated:
                logger.info(
                    f"Re-saved the first of {img.n_frames} frames of {os.path.basename(image_path)} for OCR: "
                    "Docling would OCR every frame of an animated GIF as a page"
                )
            else:
                logger.info(
                    f"Re-saved {os.path.basename(image_path)} for OCR ({img.format}, dpi tag {dpi}): "
                    "Docling cannot load it as is"
                )
            return tmp, tmp
    except UnidentifiedImageError as exc:
        raise NotARasterImageError(f"PIL cannot identify the file under its image name: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - let Docling report the real problem
        logger.debug(f"Image pre-check failed for {image_path}: {exc}")
        return image_path, None


class NotARasterImageError(ValueError):
    """A file under an image extension that no image format matches (CSS saved as ``site.gif``)."""


def _dpi_number(value: Any) -> Optional[float]:
    """A DPI tag component as a float (``IFDRational`` included), or ``None`` when not numeric."""
    try:
        return float(value)
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None


def image_frame_count(image_path: str) -> int:
    """Number of frames (pages) of an image file; 1 for single-frame formats or on error."""
    try:
        from PIL import Image

        with Image.open(image_path) as img:
            return max(1, int(getattr(img, "n_frames", 1)))
    except Exception as exc:  # noqa: BLE001 - the converter will report the real error
        logger.debug(f"Could not count frames of {image_path}: {exc}")
        return 1


def rtf_code_page(raw: bytes) -> str:
    """The Python codec of an RTF document's ``\\ansicpg`` code page (``cp1252`` when absent)."""
    match = re.search(rb"\\ansicpg(\d+)", raw[:2048])
    if match:
        return f"cp{match.group(1).decode('ascii')}"
    return "cp1252"


def markdown_table(rows: List[List[Any]]) -> str:
    """Render rows of cells as a Markdown table (first row = header); empty for no rows."""
    if not rows:
        return ""

    def cell(value: Any) -> str:
        text = "" if value is None else str(value)
        return text.replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()

    width = max(len(row) for row in rows)
    lines = []
    for index, row in enumerate(rows):
        cells = [cell(v) for v in row] + [""] * (width - len(row))
        lines.append("| " + " | ".join(cells) + " |")
        if index == 0:
            lines.append("|" + "---|" * width)
    return "\n".join(lines)


#: Files of the DOS-era text system behind the ``Pittner Archiv`` / ``M U S T E R`` folders of
#: Austrian law practices (docs/26): cp437 letters inside ``\xe1`` markers, inline formatting
#: bytes and HP PCL printer escapes. ``.dss`` is also Olympus dictation audio, detected by magic.
LEGACY_TEXT_EXTENSIONS: frozenset[str] = frozenset({".as", ".ass", ".ds", ".eb", ".do", ".dos", ".3", ".dss"})
_DSS_AUDIO_MAGIC = b"\x02dss"
#: OLE2 compound file (Word 97-2003 .doc, Outlook .msg) and zip container (.docx)
_OLE2_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
_ZIP_MAGIC = bytes.fromhex("504b0304")
#: The Word family: the content decides the reader (docs/26, follow-up 2026-11-19)
WORD_EXTENSIONS: frozenset = frozenset({".doc", ".docx", ".dot", ".dotx", ".wbk"})
#: Image signatures and the extension the image reader expects for them
_IMAGE_SIGNATURES: Tuple[Tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"II*\x00", ".tif"),
    (b"MM\x00*", ".tif"),
    (b"BM", ".bmp"),
)


def sniff_container(head: bytes, size: int) -> Optional[str]:
    """What a file's first bytes say it is, for the readers that go by content.

    Returns ``"ole2"``, ``"zip"``, ``"pdf"``, ``"word2"`` (Word 1.x/2.x for Windows),
    ``"owner"`` (an Office owner file under another name, by size and layout), an image
    extension (``".jpg"``, ``".png"``, ``".gif"``, ``".tif"``, ``".bmp"``) or ``None`` for
    anything else (RTF, HTML and text are told apart by :func:`sniff_text_bytes`).

    Args:
        head: The first bytes of the file (at least 8; 162 to recognise an owner file).
        size: The file's size.
    """
    if head[:8] == _OLE2_MAGIC:
        return "ole2"
    if head[:4] == _ZIP_MAGIC:
        return "zip"
    if head[:4] == b"%PDF":
        return "pdf"
    if head[:2] == WORD2_MAGIC:
        return "word2"
    if size == 162 and is_office_owner_content(head[:162]):
        return "owner"
    for signature, suffix in _IMAGE_SIGNATURES:
        if head.startswith(signature):
            return suffix
    return None


def strip_markdown_images(markdown: Optional[str]) -> str:
    """The Markdown without Docling's picture placeholders (``<!-- image -->``)."""
    return (markdown or "").replace("<!-- image -->", "")


def markdown_has_text(markdown: Optional[str]) -> bool:
    """Whether a converted document has text besides picture placeholders (``<!-- image -->``)."""
    return len(strip_markdown_images(markdown).strip()) > 20


_MARKDOWN_HEADING_LINE = re.compile(r"^\s{0,3}#{1,6}\s.*$", re.MULTILINE)
_HTML_DROP_BLOCKS = re.compile(r"<(script|style|noscript|template)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_HTML_TAG = re.compile(r"<[^>]+>")
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def html_visible_text(file_path: str) -> str:
    """The visible text of an HTML file (scripts, styles and comments dropped), whitespace folded.

    The reader's fallback for a page Docling exports as nothing; the title counts as text.
    """
    try:
        with open(file_path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return ""
    for encoding in ("utf-8", "cp1252"):
        try:
            markup = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        markup = raw.decode("latin-1", "replace")
    markup = _HTML_COMMENT.sub(" ", _HTML_DROP_BLOCKS.sub(" ", markup))
    text = html.unescape(_HTML_TAG.sub(" ", markup))
    return re.sub(r"\s+", " ", text).strip()


def markdown_has_prose(markdown: Optional[str]) -> bool:
    """Whether a converted document has text besides picture placeholders *and* headings.

    A Word file of photographed exhibits often carries one heading (``Lichtbildkonvolut``, a
    date) above its pictures: the heading alone is no content, the text is in the pictures.
    """
    return len(_MARKDOWN_HEADING_LINE.sub("", strip_markdown_images(markdown)).strip()) > 20


def pdf_open_problem(path: str) -> Optional[str]:
    """Why a PDF cannot be opened at all, when that is known: ``"password-protected PDF"``.

    Docling reports such a file as "could not load document"; pdfium names the reason.
    22 of 30 unreadable PDFs sampled from one corpus were password-protected
    (docs/27-POST_INGESTION_VALIDATION.md).
    """
    try:
        import pypdfium2 as pdfium

        pdfium.PdfDocument(path).close()
    except ImportError:
        return None
    except Exception as exc:  # noqa: BLE001 - only the reason matters
        return "password-protected PDF" if "password" in str(exc).lower() else None
    return None


def _antiword_output(data: Any) -> str:
    """antiword's stdout/stderr as text (bytes from ``subprocess``, str from tests' stubs)."""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data or ""


def read_error_cause(exc: BaseException, limit: int = 240) -> str:
    """One line naming why a read failed, for the ``[Error: …]`` placeholder and ``failed_documents``.

    Until 2026-11-11 the readers recorded "Could not read file <name>" without the cause:
    508 Word files of one corpus failed that way and the reason (package members named with
    backslashes) was only in the conversion worker's log (docs/27-POST_INGESTION_VALIDATION.md).
    """
    text = " ".join(str(exc).split())
    text = text.replace("[", "(").replace("]", ")")  # the placeholder is bracketed
    return f"{type(exc).__name__}: {text}"[:limit] if text else type(exc).__name__
_APPLEDOUBLE_PREFIX = "._"  # macOS resource forks copied onto SMB shares; never documents
_OFFICE_OWNER_PREFIX = "~$"  # Word/Excel/PowerPoint owner (lock) files: 162 bytes naming who has the document open


def is_sidecar_file(filename: str) -> bool:
    """Whether ``filename`` is a companion file that is never a document.

    Two kinds exist on office shares: macOS AppleDouble resource forks (``._name``) and
    Office owner files (``~$name.docx``, written while a document is open and left behind
    after a crash). One law firm's shares held 2,500 of them; until 2026-11-11 the owner
    files were read as documents and ended as failed files ("legacy .doc format requires
    antiword", "Could not read file"): 724 of that corpus's 1,980 read errors
    (``docs/27-POST_INGESTION_VALIDATION.md``).
    """
    return filename.startswith((_APPLEDOUBLE_PREFIX, _OFFICE_OWNER_PREFIX))


def walk_document_files(folder: str, extensions: frozenset) -> Iterator[Tuple[str, int]]:
    """Yield ``(path, size)`` for every supported file below ``folder`` in one pass.

    Uses ``os.scandir`` and takes each file's size right after its directory was listed:
    on CIFS/SMB mounts the kernel fills the attribute cache from the directory query, so
    that ``stat`` is answered locally, while sizing the files after the whole walk (as the
    pipeline did until 2026-10-24) sent one network round trip per file, ~20 min for 400K
    files on every start and resume. AppleDouble ``._`` forks, Office ``~$`` owner files and symlinks are skipped;
    unreadable directories are logged and skipped.

    Args:
        folder: Root directory (an existing path).
        extensions: Lower-case extensions to include, with the dot.

    Yields:
        The file path and its size in bytes (0 when it cannot be read).
    """
    stack = [folder]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    if is_sidecar_file(entry.name):
                        continue
                    if os.path.splitext(entry.name)[1].lower() not in extensions:
                        continue
                    try:
                        size = entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        size = 0
                    yield entry.path, size
        except OSError as exc:
            logger.warning(f"Cannot list {current}: {exc}")


def legacy_dos_text(raw: bytes) -> str:
    """Readable text of a DOS word-processor file of the ``Pittner Archiv`` kind.

    Rules derived from the files on a law firm's NAS (docs/26): non-ASCII letters are
    cp437 bytes wrapped in ``\\xe1`` markers (``f\\xe1\\x81\\xe1r`` = ``für``), ``\\xa9``
    joins hyphenated names, ``ESC`` starts an HP PCL printer command (parameterised ones
    end with a capital letter), and every other byte above 0x7E or control byte except
    tab, CR and LF is formatting and dropped.

    Args:
        raw: The file's bytes.

    Returns:
        The text with runs of blank lines collapsed; empty when nothing readable is left.
    """
    parts: List[str] = []
    i, n = 0, len(raw)
    while i < n:
        b = raw[i]
        if b == 0x1B:
            j = i + 1
            if j < n and 0x21 <= raw[j] <= 0x2F:  # parameterised PCL command: ends with A..Z
                while j < n and j - i < 32 and not (0x41 <= raw[j] <= 0x5A):
                    j += 1
            i = j + 1
            continue
        if b == 0xE1 and i + 2 < n and raw[i + 2] == 0xE1:
            parts.append(bytes([raw[i + 1]]).decode("cp437", errors="replace"))
            i += 3
            continue
        if b == 0xA9:
            parts.append("-")
        elif b in (0x09, 0x0A, 0x0D) or 0x20 <= b <= 0x7E:
            parts.append(chr(b))
        i += 1
    text = "".join(parts).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def sniff_text_bytes(raw: bytes, prefer_legacy: bool = False) -> Tuple[str, str]:
    """Classify a text-like file's bytes: ``("rtf"|"html"|"text"|"legacy", decoded text)``.

    ``rtf`` and ``html`` return the raw text (the caller converts it), ``text`` the UTF-8
    (BOM aware) or cp1252 decoding, ``legacy`` the :func:`legacy_dos_text` rendering. A file
    is ``legacy`` when it carries printer escapes or ``\\xe1`` letter markers, when more
    than 2 % of its bytes are control bytes, or when ``prefer_legacy`` is set (files of the
    DOS text system that happen to be plain ASCII decode the same way).

    Args:
        raw: The file's bytes.
        prefer_legacy: Treat anything that is not RTF or HTML as the DOS text format.

    Returns:
        The kind and the decoded text.
    """
    head = raw.lstrip()[:16]
    if head.startswith(b"{\\rtf"):
        return "rtf", raw.decode("latin-1")
    if head[:1] == b"<":
        return "html", decode_html_bytes(raw)
    sample = raw[:8192]
    controls = sum(1 for b in sample if (b < 0x20 and b not in (0x09, 0x0A, 0x0D)) or b == 0x7F)
    legacy = (
        prefer_legacy
        or b"\x1b" in sample
        or re.search(rb"\xe1[\x80-\xff]\xe1", sample) is not None
        or (sample and controls / len(sample) > 0.02)
    )
    if legacy:
        return "legacy", legacy_dos_text(raw)
    try:
        return "text", raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "text", raw.decode("cp1252", errors="replace")


#: Office template containers and the document content type Docling recognises them by.
_OOXML_TEMPLATE_TYPES: Dict[str, Tuple[str, str]] = {
    ".dotx": ("wordprocessingml.template.main+xml", "wordprocessingml.document.main+xml"),
    ".xltx": ("spreadsheetml.template.main+xml", "spreadsheetml.sheet.main+xml"),
    ".potx": ("presentationml.template.main+xml", "presentationml.presentation.main+xml"),
}


def ooxml_template_as_document(src: str, dst: str, template_ext: Optional[str] = None) -> None:
    """Write the Office template ``src`` (.dotx/.xltx/.potx) to ``dst`` as the matching document.

    A template is the same zip as the document except for the main part's content type in
    ``[Content_Types].xml``, which Docling uses to recognise the format (a renamed copy is
    rejected as an unknown format). Only that entry is rewritten.

    Args:
        src: The template file.
        dst: Destination path (``.docx``/``.xlsx``/``.pptx``).
        template_ext: The template kind (``.dotx``, ``.xltx``, ``.potx``) when the file's
            own extension does not say it (a template saved as ``Brief.doc``,
            :func:`ooxml_main_part_kind`); the extension of ``src`` by default.
    """
    import zipfile

    template_type, document_type = _OOXML_TEMPLATE_TYPES[template_ext or os.path.splitext(src)[1].lower()]
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                data = data.replace(template_type.encode("utf-8"), document_type.encode("utf-8"))
            zout.writestr(item, data)


def decode_text_payload(payload: bytes, declared: Optional[str]) -> str:
    """Decode a MIME text payload: valid UTF-8 wins, then the declared charset, then cp1252.

    Saved web pages often declare ``iso-8859-1`` in the MIME header while their bytes are
    UTF-8 (the page's own ``<meta charset>``); decoding with the declared charset turns
    every umlaut into ``Ã¤``.

    Args:
        payload: The decoded-transfer-encoding bytes of the part.
        declared: The part's ``charset`` parameter, if any.

    Returns:
        The text.
    """
    try:
        return payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    if declared:
        try:
            return payload.decode(declared)
        except (UnicodeDecodeError, LookupError):
            pass
    return payload.decode("cp1252", errors="replace")


_HTML_CHARSET_META = re.compile(r"<meta\b[^>]*charset[^>]*>", re.IGNORECASE)
_HTML_CHARSET_VALUE = re.compile(rb"charset=[\"']?\s*([A-Za-z0-9_.:-]+)", re.IGNORECASE)


def decode_html_bytes(raw: bytes) -> str:
    """Decode an HTML file's bytes: valid UTF-8, else the page's ``<meta charset>``, else cp1252."""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    match = _HTML_CHARSET_VALUE.search(raw[:4096])
    if match:
        try:
            return raw.decode(match.group(1).decode("ascii"))
        except (UnicodeDecodeError, LookupError):
            pass
    return raw.decode("cp1252", errors="replace")


def html_as_utf8(html: str) -> str:
    """Return ``html`` with its charset declaration replaced by ``<meta charset="utf-8">``.

    The temporary files handed to Docling are written as UTF-8, but its HTML reader lets
    the page's own ``<meta charset>`` / ``http-equiv`` tag win over the bytes, so a page
    saved as windows-1252 came back as ``Ã¤`` mojibake. The tag is inserted at the top
    (readers honour the first declaration).
    """
    cleaned = _HTML_CHARSET_META.sub("", html)
    return '<meta charset="utf-8">' + cleaned


def read_image_dimensions(image_path: str) -> Optional[Tuple[int, int, Optional[float]]]:
    """Width, height and DPI tag of an image file (header only), or ``None`` if unreadable."""
    try:
        from PIL import Image

        with Image.open(image_path) as img:
            dpi = img.info.get("dpi")
            dpi_x = float(dpi[0]) if dpi and dpi[0] else None
            return img.width, img.height, dpi_x
    except Exception as exc:  # noqa: BLE001 - the converter will report the real error
        logger.debug(f"Could not read image dimensions of {image_path}: {exc}")
        return None


def _parse_optional_int(value: Optional[str], name: str) -> Optional[int]:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        logger.error(f"Invalid {name} '{value}' (expected an integer); ignoring it")
        return None


def _parse_float(value: Optional[str], name: str, default: float) -> float:
    text = (value or "").strip()
    if not text:
        return default
    try:
        return float(text)
    except ValueError:
        logger.error(f"Invalid {name} '{value}' (expected a number); using {default}")
        return default


def parse_ocr_languages(value: Optional[str]) -> Tuple[str, ...]:
    """Parse ``OCR_LANGUAGES`` into normalised ISO 639-2 codes.

    Accepts comma/semicolon/plus/space separated codes in either two- or
    three-letter form (``de``, ``deu``, ``ger``); unknown codes are kept as
    given (lower-cased) so uncommon Tesseract packs still work. An empty value
    falls back to ``DEFAULT_OCR_LANGUAGES``.

    Args:
        value: Raw setting value.

    Returns:
        Tuple of codes without duplicates, order preserved.
    """
    raw = (value or "").strip() or DEFAULT_OCR_LANGUAGES
    out: List[str] = []
    for token in [t for t in re.split(r"[,;+\s]+", raw) if t]:
        code = token.strip().lower()
        code = _OCR_LANGUAGE_ALIASES.get(code, code)
        if code not in out:
            out.append(code)
    return tuple(out)


def resolve_ocr_config(
    engine: Optional[str] = None,
    languages: Optional[str] = None,
) -> OcrConfig:
    """Resolve the OCR configuration from explicit values, settings or the environment.

    Resolution order per value: explicit argument, ``src.settings.Settings``
    (``OCR_*`` from the environment or ``.env``), then the module defaults. An
    unknown engine name or an unparsable number is logged and replaced by the
    default rather than raising, so a typo in ``.env`` cannot take the ingestion
    worker down.

    Args:
        engine: Engine name override.
        languages: Language list override (raw string).

    Returns:
        Validated :class:`OcrConfig`.
    """
    env = os.environ
    scan_dpi_raw = env.get("OCR_SCAN_DPI")
    image_px_raw = env.get("OCR_IMAGE_MAX_MPX")
    psm_raw = env.get("OCR_PSM")
    tessdata_raw = env.get("OCR_TESSDATA_PATH")
    osd_raw = env.get("OCR_OSD_MIN_CONFIDENCE")
    dilation_raw = env.get("OCR_RECT_DILATION")
    if engine is None or languages is None:
        try:
            settings = load_settings(use_profile=False)
            engine = settings.ocr_engine if engine is None else engine
            languages = settings.ocr_languages if languages is None else languages
            scan_dpi_raw = str(settings.ocr_scan_dpi) if scan_dpi_raw is None else scan_dpi_raw
            image_px_raw = str(settings.ocr_image_max_mpx) if image_px_raw is None else image_px_raw
            psm_raw = settings.ocr_psm if psm_raw is None else psm_raw
            tessdata_raw = settings.ocr_tessdata_path if tessdata_raw is None else tessdata_raw
            osd_raw = str(settings.ocr_osd_min_confidence) if osd_raw is None else osd_raw
            dilation_raw = str(settings.ocr_rect_dilation) if dilation_raw is None else dilation_raw
        except Exception as exc:  # settings need MONGODB_URI etc.; the harness has none
            logger.debug(f"OCR settings not available via src.settings ({exc}); using environment")
            engine = env.get("OCR_ENGINE", DEFAULT_OCR_ENGINE) if engine is None else engine
            languages = env.get("OCR_LANGUAGES", DEFAULT_OCR_LANGUAGES) if languages is None else languages

    engine_name = (engine or DEFAULT_OCR_ENGINE).strip().lower()
    if engine_name not in SUPPORTED_OCR_ENGINES:
        logger.error(
            f"Unknown OCR_ENGINE '{engine}' (supported: {', '.join(SUPPORTED_OCR_ENGINES)}); "
            f"falling back to '{DEFAULT_OCR_ENGINE}'"
        )
        engine_name = DEFAULT_OCR_ENGINE
    scan_dpi = _parse_optional_int(scan_dpi_raw, "OCR_SCAN_DPI")
    if scan_dpi is None or scan_dpi < 72:
        if scan_dpi is not None:
            logger.error(f"OCR_SCAN_DPI={scan_dpi} is below 72; using {DEFAULT_OCR_SCAN_DPI}")
        scan_dpi = DEFAULT_OCR_SCAN_DPI
    image_px = _parse_optional_int(image_px_raw, "OCR_IMAGE_MAX_MPX")
    image_px = DEFAULT_OCR_IMAGE_MAX_MPX if image_px is None or image_px < 0 else image_px
    psm = _parse_optional_int(psm_raw, "OCR_PSM")
    if psm is not None and not 0 <= psm <= 13:
        logger.error(f"OCR_PSM={psm} is not a Tesseract page segmentation mode (0-13); ignoring it")
        psm = None
    tessdata = (tessdata_raw or "").strip() or None
    osd_min_conf = max(_parse_float(osd_raw, "OCR_OSD_MIN_CONFIDENCE", DEFAULT_OCR_OSD_MIN_CONFIDENCE), 0.0)
    dilation = _parse_optional_int(dilation_raw, "OCR_RECT_DILATION")
    dilation = DEFAULT_OCR_RECT_DILATION if dilation is None or dilation < 0 else dilation
    return OcrConfig(
        engine=engine_name,
        languages=parse_ocr_languages(languages),
        scan_dpi=scan_dpi,
        image_max_mpx=image_px,
        psm=psm,
        tessdata_path=tessdata,
        osd_min_confidence=osd_min_conf,
        rect_dilation=dilation,
    )


def build_ocr_options(config: OcrConfig, scale: Optional[float] = None):
    """Translate an :class:`OcrConfig` into Docling ``ocr_options``.

    Args:
        config: Resolved OCR configuration.
        scale: ``ocr_options.scale`` (OCR pixels per page point) to apply; ``None``
            keeps Docling's default of 3.0.

    Returns:
        A Docling ``OcrOptions`` instance, or ``None`` for ``auto`` (leave the
        pipeline's default ``OcrAutoOptions`` untouched).

    Raises:
        ImportError: If Docling is not installed.
    """
    from docling.datamodel import pipeline_options as po

    if config.engine == OCR_ENGINE_AUTO:
        return None
    if config.engine == "rapidocr":
        # Docling's RapidOCR wrapper does not take a language list.
        options = po.RapidOcrOptions()
    elif config.engine == "tesseract":
        # The `tesseract` binary (apt tesseract-ocr + tesseract-ocr-<lang>), not tesserocr.
        kwargs: Dict[str, Any] = {"lang": list(config.languages)}
        if config.psm is not None:
            kwargs["psm"] = config.psm
        if config.tessdata_path:
            kwargs["path"] = config.tessdata_path
        try:
            from src.ingestion.ocr_tesseract import tesseract_command

            # Wrapper that caps the OpenMP threads of each Tesseract process (OCR_OMP_THREAD_LIMIT)
            kwargs["tesseract_cmd"] = tesseract_command()
        except ImportError:  # older Docling without docling.models.stages: plain `tesseract`
            pass
        options = None
        if config.osd_min_confidence > 0:
            try:
                from src.ingestion.ocr_tesseract import RecallHubTesseractCliOcrOptions, register_tesseract_model

                register_tesseract_model()
                options = RecallHubTesseractCliOcrOptions(
                    osd_min_confidence=config.osd_min_confidence, rect_dilation=config.rect_dilation, **kwargs
                )
            except ImportError as exc:  # older Docling without docling.models.stages: stock model
                _warn_once(
                    "orientation-guard",
                    f"Docling's Tesseract model cannot be extended here ({exc}); orientation guard off",
                )
        if options is None:
            options = po.TesseractCliOcrOptions(**kwargs)
    elif config.engine == "easyocr":
        options = po.EasyOcrOptions(lang=[_OCR_LANGUAGE_CODES.get(code, code) for code in config.languages])
    else:
        raise ValueError(f"Unsupported OCR engine: {config.engine}")
    if scale is not None and "scale" in type(options).model_fields:
        options.scale = scale  # RapidOcrOptions carries no scale in some Docling versions
    return options


_ocr_engine_logged: bool = False
_warned: Set[str] = set()


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.warning(message)


def apply_ocr_options(pipeline_options, config: Optional[OcrConfig] = None, scale: Optional[float] = None) -> OcrConfig:
    """Apply the configured OCR engine to Docling pipeline options (logged once per process).

    Args:
        pipeline_options: A Docling ``PdfPipelineOptions`` (shared by PDF and image pipelines).
        config: Resolved configuration; resolved from settings when omitted.
        scale: OCR bitmap scale to apply (see :func:`build_ocr_options`).

    Returns:
        The configuration that was applied.
    """
    global _ocr_engine_logged
    config = config or resolve_ocr_config()
    options = build_ocr_options(config, scale=scale)
    if options is not None:
        pipeline_options.ocr_options = options
    if not _ocr_engine_logged:
        logger.info(f"Docling OCR engine: {config.describe()}")
        _ocr_engine_logged = True
    return config


# Converters are cached per thread and (configuration, OCR scale): Docling caches its
# initialised pipeline (layout model, OCR engine probe) per DocumentConverter instance,
# so building one per file - as process_file used to - reloads the models for every
# scanned file. The cache is thread-local because the ingestion executor converts on
# more than one thread and a Docling converter is not documented as thread-safe.
_converter_cache_local = threading.local()
_CONVERTER_CACHE_MAX = 8


def _cached_converter(key: Tuple[Any, ...], factory: Callable[[], Any]) -> Any:
    cache: Dict[Tuple[Any, ...], Any] = getattr(_converter_cache_local, "converters", None) or {}
    _converter_cache_local.converters = cache
    converter = cache.get(key)
    if converter is None:
        if len(cache) >= _CONVERTER_CACHE_MAX:
            cache.pop(next(iter(cache)))
        converter = factory()
        cache[key] = converter
    return converter


def clear_converter_cache() -> None:
    """Drop this thread's cached Docling converters (tests, or after a configuration change)."""
    _converter_cache_local.converters = {}


def detect_available_device() -> str:
    """
    Detect the best available device for processing.
    
    Returns:
        Device string: "cuda", "mps", or "cpu"
    """
    try:
        import torch
        
        if torch.cuda.is_available():
            device_name = torch.cuda.get_device_name(0)
            logger.info(f"CUDA available: {device_name}")
            return "cuda"
        
        if hasattr(torch.backends, 'mps') and torch.backends.mps.is_available():
            logger.info("MPS (Apple Silicon) available")
            return "mps"
        
        logger.info("No GPU detected, using CPU")
        return "cpu"
        
    except ImportError:
        logger.warning("PyTorch not available, falling back to CPU")
        return "cpu"
    except Exception as e:
        logger.warning(f"Error detecting device: {e}, falling back to CPU")
        return "cpu"


def get_effective_device() -> str:
    """
    Get the effective device to use based on configuration.
    
    Returns:
        Device string for torch/docling
    """
    # INGEST_DOCLING_DEVICE pins the Docling models' device whatever the stored accelerator
    # config says. docker-compose.media-gpu.yml sets it to cpu: the GPU it attaches is for
    # Whisper (MediaConfig resolves its own device), and with "auto" every conversion worker
    # process would load its layout/table models onto that GPU and exhaust the VRAM.
    pinned = (os.getenv("INGEST_DOCLING_DEVICE") or "").strip().lower()
    if pinned in ("cpu", "cuda", "mps"):
        return pinned

    cfg = _accelerator_config
    
    if cfg.device == "auto":
        return detect_available_device()
    
    return cfg.device


def full_page_ocr_reader(ocr_config: OcrConfig) -> Optional[Callable[[Any], str]]:
    """The one-pass Tesseract reader of the ``full_page`` scan-text fallback (F35).

    Reads a rendered page image with ``deu+eng`` (the configured languages), the configured
    page segmentation mode and tessdata, through the ``OCR_OMP_THREAD_LIMIT`` wrapper of
    :mod:`src.ingestion.ocr_tesseract`.

    Args:
        ocr_config: The pipeline's OCR configuration.

    Returns:
        The reader, or ``None`` when no Tesseract binary is available (the fallback then only
        recovers picture children).
    """
    try:
        from src.ingestion.ocr_tesseract import ocr_pil_image, tesseract_available
    except ImportError:  # Docling without the Tesseract stages
        return None
    if not tesseract_available():
        return None

    def read(image: Any) -> str:
        return ocr_pil_image(
            image, ocr_config.languages, psm=ocr_config.psm, tessdata_path=ocr_config.tessdata_path
        )

    return read


def create_document_converter(ocr_config: Optional[OcrConfig] = None, table_structure: Optional[bool] = None):
    """
    Create (or reuse) a DocumentConverter with optimal settings for the current environment.

    Configures GPU acceleration when available and enabled, and the OCR engine
    from ``OCR_ENGINE`` / ``OCR_LANGUAGES`` (see :func:`resolve_ocr_config`); PDF
    pages are rasterised for OCR at ``OCR_SCAN_DPI``. The converter is cached per
    thread and configuration so Docling's models are loaded once, not per file.

    Args:
        ocr_config: OCR engine selection; resolved from settings when omitted.
        table_structure: Run the table-structure stage (TableFormer); the run's setting
            (``INGEST_TABLE_STRUCTURE``) when omitted. The retry of a timed-out PDF passes
            ``False`` (:func:`retry_conversion_options`); that converter is cached too.

    Returns:
        Configured DocumentConverter instance
    """
    ocr_config = ocr_config or resolve_ocr_config()
    tables = table_structure_enabled() if table_structure is None else bool(table_structure)
    key = (
        "pdf", ocr_config, get_effective_device(), _accelerator_config.enable_ocr_acceleration,
        docling_num_threads(),  # a resized pool rebuilds the converters with the new thread count
        tables,
    )
    return _cached_converter(key, lambda: _build_document_converter(ocr_config, tables))


def _build_document_converter(ocr_config: OcrConfig, table_structure: Optional[bool] = None):
    try:
        from docling.document_converter import DocumentConverter, PdfFormatOption
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.datamodel.base_models import InputFormat

        # Get effective device
        device = get_effective_device()
        cfg = _accelerator_config

        # Configure pipeline options for PDF processing
        pipeline_options = PdfPipelineOptions()

        # Accelerator: always a real AcceleratorOptions (see docling_accelerator_options)
        pipeline_options.accelerator_options = docling_accelerator_options(device)
        if device in ["cuda", "mps"]:
            logger.info(
                f"Docling converter using GPU acceleration: {pipeline_options.accelerator_options.device}"
            )
        else:
            logger.info(
                f"Docling converter using CPU ({pipeline_options.accelerator_options.num_threads} threads per model)"
            )

        # Enable OCR with acceleration if configured
        if cfg.enable_ocr_acceleration:
            pipeline_options.do_ocr = True
        pipeline_options.do_table_structure = (
            table_structure_enabled() if table_structure is None else bool(table_structure)
        )

        # Select the OCR engine (tesseract deu+eng by default; auto keeps Docling's choice)
        # and the OCR raster resolution for PDF pages (OCR_SCAN_DPI).
        apply_ocr_options(pipeline_options, ocr_config, scale=ocr_config.pdf_scale())

        # Create format options
        format_options = {
            InputFormat.PDF: PdfFormatOption(
                pipeline_options=pipeline_options
            )
        }

        converter = DocumentConverter(format_options=format_options)
        return converter
        
    except ImportError as e:
        logger.warning(f"Could not configure advanced Docling options: {e}")
        # Fall back to basic converter
        from docling.document_converter import DocumentConverter
        return DocumentConverter()
    except Exception as e:
        logger.error(f"Error creating DocumentConverter: {e}")
        from docling.document_converter import DocumentConverter
        return DocumentConverter()


def create_image_converter(ocr_config: Optional[OcrConfig] = None, image_path: Optional[str] = None):
    """
    Create (or reuse) the DocumentConverter used for image files (PNG, JPG, TIFF, ...).

    Images go through Docling's PDF pipeline with OCR forced on; the OCR engine
    and languages come from ``OCR_ENGINE`` / ``OCR_LANGUAGES`` exactly as for
    scanned PDFs (:func:`create_document_converter`). With ``OCR_IMAGE_MAX_MPX``
    set and an ``image_path`` given, the OCR bitmap scale is chosen per image so
    its long side lands on that many pixels (see :meth:`OcrConfig.image_scale`);
    converters are cached per thread, configuration and (rounded) scale.

    Args:
        ocr_config: OCR engine selection; resolved from settings when omitted.
        image_path: The image about to be converted (for the per-image scale).

    Returns:
        Configured DocumentConverter instance for ``InputFormat.IMAGE``.

    Raises:
        ImportError: If Docling image support is not installed.
    """
    ocr_config = ocr_config or resolve_ocr_config()
    scale: Optional[float] = None
    if image_path and ocr_config.image_max_mpx > 0:
        dims = read_image_dimensions(image_path)
        if dims is not None:
            scale = ocr_config.image_scale(*dims)
    key = ("image", ocr_config, get_effective_device(), docling_num_threads())
    converter = _cached_converter(key, lambda: _build_image_converter(ocr_config, None))
    if scale is not None:
        set_image_ocr_scale(converter, scale)
    return converter


def set_image_ocr_scale(converter: Any, scale: float) -> bool:
    """Set the OCR bitmap scale on a converter's live image pipeline.

    Docling fixes ``scale`` on the OCR model when the pipeline is created and keys its
    pipeline cache on the options, so changing ``ocr_options.scale`` per image would
    rebuild the pipeline (layout model included) for every distinct photo size. The
    model only reads ``self.scale`` per call, so it is set on the initialised model
    instead; the converter is per thread, so no concurrent conversion sees the change.

    Args:
        converter: A ``DocumentConverter`` built by :func:`create_image_converter`.
        scale: OCR pixels per page point.

    Returns:
        ``True`` if the scale was applied, ``False`` if the pipeline exposes no OCR model.
    """
    try:
        from docling.datamodel.base_models import InputFormat

        pipeline = converter._get_pipeline(InputFormat.IMAGE)  # initialises it on first use
        model = getattr(pipeline, "ocr_model", None)
        if model is None or not hasattr(model, "scale"):
            return False
        model.scale = float(scale)
        return True
    except Exception as exc:  # noqa: BLE001 - keep Docling's default scale rather than failing the file
        logger.warning(f"Could not set the per-image OCR scale ({exc}); using the pipeline default")
        return False


def image_ocr_scale(converter: Any) -> Optional[float]:
    """The OCR scale the converter's image pipeline currently uses (diagnostics)."""
    try:
        from docling.datamodel.base_models import InputFormat

        pipeline = converter.initialized_pipelines.get(
            next(k for k in converter.initialized_pipelines if k[0] is converter.format_to_options[InputFormat.IMAGE].pipeline_cls)
        )
        return float(getattr(pipeline.ocr_model, "scale"))
    except Exception:  # noqa: BLE001
        return None


def _build_image_converter(ocr_config: OcrConfig, scale: Optional[float]):
    from docling.document_converter import DocumentConverter, ImageFormatOption
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.datamodel.base_models import InputFormat

    # Configure OCR pipeline for images
    pipeline_options = PdfPipelineOptions()
    pipeline_options.do_ocr = True
    pipeline_options.do_table_structure = table_structure_enabled()

    # Accelerator: always a real AcceleratorOptions (see docling_accelerator_options)
    pipeline_options.accelerator_options = docling_accelerator_options(get_effective_device())

    apply_ocr_options(pipeline_options, ocr_config, scale=scale)

    format_options = {
        InputFormat.IMAGE: ImageFormatOption(
            pipeline_options=pipeline_options
        )
    }
    return DocumentConverter(format_options=format_options)


def get_file_size_safe(file_path: str) -> int:
    """Get file size safely, returning 0 if file not found."""
    try:
        return os.path.getsize(file_path)
    except OSError:
        return 0


def get_file_modified_time_safe(file_path: str) -> datetime:
    """Get file modification time safely, returning current time if not accessible."""
    try:
        mtime = os.path.getmtime(file_path)
        return datetime.fromtimestamp(mtime)
    except OSError:
        return datetime.now()


def map_error_type_to_classification(error_type: Optional[str], chunks_created: int) -> str:
    """
    Map error_type and chunks_created to FileClassification value.
    
    Args:
        error_type: Error type from processing (timeout, error, no_chunks, image_only_pdf, duplicate)
        chunks_created: Number of chunks created
        
    Returns:
        FileClassification value string
    """
    if error_type == "timeout":
        return "timeout"
    elif error_type in ("error", ENCRYPTED_ERROR_TYPE):
        return "error"
    elif error_type == "image_only_pdf":
        return "image_only_pdf"
    elif error_type == "no_chunks":
        return "no_chunks"
    elif error_type in NO_TEXT_OUTCOMES:
        return error_type  # image_no_text / empty_file: read fine, nothing to index
    elif error_type == "duplicate":
        return "normal"  # Duplicates are considered normal (already processed)
    elif error_type == MEDIA_DEFERRED:
        return MEDIA_DEFERRED
    elif error_type == TINY_IMAGE:
        return TINY_IMAGE
    elif chunks_created > 0:
        return "normal"
    else:
        return "no_chunks"


class IndexingTimeoutError(RuntimeError):
    """A file task kept running long after its conversion, past three times its embedding budget.

    Not an ``asyncio.TimeoutError``: the conversion succeeded, so re-queueing the file for
    another conversion would only redo that work. The loop records it as an error.
    """


class ChunkingTimeoutError(IndexingTimeoutError):
    """A file's OCR repair or chunking ran past its budget (:func:`chunking_budget_seconds`).

    Raised by :meth:`DocumentIngestionPipeline._run_post_conversion` on the loop while the
    thread doing the work stops itself at the same deadline. The loop records it as a
    ``timeout`` (``failed_documents``, retried on resume with ``retry_timeouts``), not
    retried within the run: the chunker is deterministic, a bigger budget would only spin
    longer.
    """


@dataclass
class ConversionHandle:
    """What the concurrent loop needs to know about one file's steps.

    ``started`` is set when the conversion actually begins (a pool thread picked it up, or a
    conversion worker process acknowledged it): the conversion budget starts there, not when
    the file was queued, and it ends when ``converted`` is set (the conversion returned).
    ``thread_future`` is the pool future of a thread-mode conversion; after a timeout it
    tells the loop whether the thread is still running (a thread cannot be interrupted, so
    its slot stays reserved until it ends). ``options`` are this attempt's conversion
    options (a retry of a timed-out PDF drops the table-structure stage). After the
    conversion the task sets ``indexing_budget`` once chunking is done, so the loop's hard
    cap follows the work-derived embedding budget (F44). ``notes`` are the facts the
    reader recorded about the conversion with :func:`note_conversion` (today: which scan-text
    fallback fired), brought back from the pool thread or the worker process (F35).
    """

    started: asyncio.Event = field(default_factory=asyncio.Event)
    started_at: Optional[float] = None
    thread_future: Optional[concurrent.futures.Future] = None
    converted: asyncio.Event = field(default_factory=asyncio.Event)
    converted_at: Optional[float] = None
    options: Optional[ConversionOptions] = None
    indexing_budget: Optional[IndexingBudget] = None
    budget_known: asyncio.Event = field(default_factory=asyncio.Event)
    notes: Dict[str, Any] = field(default_factory=dict)

    def mark_started(self) -> None:
        if self.started_at is None:
            self.started_at = time.monotonic()
            self.started.set()

    def mark_converted(self) -> None:
        """The conversion returned: the conversion budget stops here."""
        if self.converted_at is None:
            self.converted_at = time.monotonic()
            self.converted.set()

    def set_indexing_budget(self, budget: IndexingBudget) -> None:
        """Chunking is done and the embedding budget is known (lets the loop extend its cap)."""
        self.indexing_budget = budget
        self.budget_known.set()

    def hard_deadline(self, floor_seconds: float) -> float:
        """When the loop gives up on a task that is still running after its conversion.

        ``INDEXING_HARD_CAP_BUDGETS`` embedding budgets plus a grace once the budget is known;
        until then (the task is chunking) the same multiple of the floor from the end of the
        conversion.
        """
        if self.indexing_budget is not None:
            return self.indexing_budget.hard_deadline
        base = self.converted_at if self.converted_at is not None else time.monotonic()
        return base + INDEXING_HARD_CAP_BUDGETS * floor_seconds + INDEXING_HARD_CAP_GRACE_SECONDS


# Facts a reader records about the conversion it is running (``note_conversion``), collected
# per thread by ``conversion_notes``: the thread-pool reader and the conversion worker process
# both wrap ``_read_document`` in it and hand the notes back to the loop on the ConversionHandle.
_conversion_notes_local = threading.local()


@contextlib.contextmanager
def conversion_notes() -> Iterator[Dict[str, Any]]:
    """Collect the :func:`note_conversion` facts of the conversions run in this thread inside the block.

    Yields:
        The dict the notes land in (read it after the block).
    """
    previous = getattr(_conversion_notes_local, "notes", None)
    notes: Dict[str, Any] = {}
    _conversion_notes_local.notes = notes
    try:
        yield notes
    finally:
        _conversion_notes_local.notes = previous


def note_conversion(**facts: Any) -> None:
    """Record facts about the conversion running in this thread; a no-op outside :func:`conversion_notes`."""
    notes = getattr(_conversion_notes_local, "notes", None)
    if notes is not None:
        notes.update(facts)


# The concurrent loop sets the handle of the file it is about to process; the per-file task
# (and the conversion step inside it) inherits the context, so ``_ingest_single_document``
# keeps its signature and subclasses that override it (tests) keep working.
_conversion_handle_var: contextvars.ContextVar[Optional[ConversionHandle]] = contextvars.ContextVar(
    "ingest_conversion_handle", default=None
)


@dataclass
class EmbeddingBacklogEntry:
    """A document stored with part of its chunks; the rest is embedded after the round (F44).

    Attributes:
        file_path: The source file.
        document_id: The stored document (``_id`` as a string).
        pending: Its chunks not embedded yet (no embedding).
        result: The file's :class:`IngestionResult` in the run's results; its counts are
            updated as chunks are appended.
        stat: The file's ``partial`` record; the final record replaces it.
        passes: Backlog passes made so far (at most :data:`MAX_EMBEDDING_BACKLOG_PASSES`).
        embedded: Chunks appended by the backlog so far.
    """

    file_path: str
    document_id: str
    pending: List[DocumentChunk]
    result: IngestionResult
    stat: IngestionFileStats
    passes: int = 0
    embedded: int = 0


class IngestionStatsRecorder:
    """Buffers the per-file stats of a run and writes them in batches while it is running.

    Until 2026-10-24 the concurrent loop wrote ``ingestion_stats`` and ``failed_documents``
    only after its last file: for a weeks-long job the failed-documents page, the analytics
    endpoints and the retry options had nothing to work with, and a restart lost everything
    held in memory (F2 of the prompt-test log). Stats are now flushed every
    ``flush_every_files`` recorded files (``add`` schedules the write) or every
    ``flush_every_seconds`` (:meth:`timer_loop`), and once more when the run ends.

    Args:
        save: Coroutine function writing one batch (``_save_ingestion_stats``). ``False``
            means the batch was not written; it is kept for the next flush. Any other return
            value counts as written.
        flush_every_files: Recorded files that trigger a flush.
        flush_every_seconds: Seconds between time-based flushes.
        on_flush: Called after every successful write with :meth:`snapshot` (the cumulative
            counts of the stats written so far), e.g. to update job status counters.
    """

    COUNTED: Tuple[str, ...] = (
        "timeout", "no_chunks", "error", "image_only_pdf", "duplicate", "partial", "success",
        IMAGE_NO_TEXT, EMPTY_FILE, TINY_IMAGE,
    )
    #: Stats kept in memory while the database refuses writes; the oldest are dropped beyond it.
    MAX_PENDING = 10_000

    def __init__(
        self,
        save: Callable[[List[IngestionFileStats]], Awaitable[Any]],
        flush_every_files: int = DEFAULT_STATS_FLUSH_FILES,
        flush_every_seconds: float = DEFAULT_STATS_FLUSH_SECONDS,
        on_flush: Optional[Callable[[Dict[str, int]], None]] = None,
    ) -> None:
        self._save = save
        self.flush_every_files = max(1, int(flush_every_files))
        self.flush_every_seconds = max(1.0, float(flush_every_seconds))
        self._on_flush = on_flush
        self._pending: List[IngestionFileStats] = []
        self._lock = threading.Lock()  # add() runs under the loop's results lock; keep it cheap
        self._flush_lock: Optional[asyncio.Lock] = None
        self._flush_task: Optional[asyncio.Task] = None
        self.counts: Dict[str, int] = {}  # of every recorded stat, by error type ("success" if none)
        self.written_counts: Dict[str, int] = {}  # of the stats written to the database
        self.recorded = 0
        self.written = 0
        self.flushes = 0
        self.failed_flushes = 0
        self.dropped = 0

    @staticmethod
    def _count(counter: Dict[str, int], stat: IngestionFileStats) -> None:
        if stat.supersedes is not None:
            # A later attempt (or the backlog finishing a partial document) replaces the
            # earlier record of the same file: the file moves from that outcome to this one
            counter[stat.supersedes] = max(0, counter.get(stat.supersedes, 0) - 1)
        key = stat.outcome
        counter[key] = counter.get(key, 0) + 1
        if stat.success and stat.image_only_pdf and stat.supersedes is None:
            # Pure scans whose OCR produced text (F9): shown next to the skipped/empty ones
            counter["image_only_ocr"] = counter.get("image_only_ocr", 0) + 1

    @property
    def pending(self) -> int:
        """Stats recorded but not yet written."""
        with self._lock:
            return len(self._pending)

    def add(self, stat: IngestionFileStats) -> None:
        """Record one file's stats; schedules a flush once a batch is full.

        A stat that ``supersedes`` an earlier record of the same file (same ``record_id``)
        replaces it in the database and moves the file between the outcome counts; the
        file is counted once in ``recorded``.
        """
        with self._lock:
            self._pending.append(stat)
            if stat.supersedes is None:
                self.recorded += 1
            self._count(self.counts, stat)
            due = len(self._pending) >= self.flush_every_files
        if due:
            self.schedule_flush()

    def schedule_flush(self) -> None:
        """Start a flush in the background unless one is already running."""
        if self._flush_task is not None and not self._flush_task.done():
            return
        try:
            self._flush_task = asyncio.get_running_loop().create_task(self.flush())
        except RuntimeError:  # no running loop: the next explicit flush() writes the batch
            self._flush_task = None

    def snapshot(self) -> Dict[str, int]:
        """Cumulative counts of the stats written so far, plus ``written``."""
        counts = {key: self.written_counts.get(key, 0) for key in self.COUNTED}
        counts["written"] = self.written
        return counts

    async def flush(self) -> int:
        """Write the buffered stats.

        Returns:
            Number of stats written (0 when there was nothing, or the write failed and the
            batch was kept).
        """
        if self._flush_lock is None:
            self._flush_lock = asyncio.Lock()
        async with self._flush_lock:
            with self._lock:
                batch, self._pending = self._pending, []
            if not batch:
                return 0
            try:
                outcome = await self._save(batch)
            except Exception as exc:  # noqa: BLE001 - keep the batch, report, carry on
                logger.error(f"Ingestion stats flush failed ({len(batch)} files kept for the next flush): {exc}")
                outcome = False
            if outcome is False:
                self.failed_flushes += 1
                with self._lock:
                    self._pending[0:0] = batch
                    overflow = len(self._pending) - self.MAX_PENDING
                    if overflow > 0:
                        del self._pending[:overflow]
                        self.dropped += overflow
                        logger.error(f"Ingestion stats buffer full: dropped the oldest {overflow} unwritten file stats")
                return 0
            self.flushes += 1
            self.written += len(batch)
            for stat in batch:
                self._count(self.written_counts, stat)
            logger.info(f"Saved {len(batch)} file stats to database ({self.written} this run)")
            if self._on_flush is not None:
                try:
                    self._on_flush(self.snapshot())
                except Exception:  # noqa: BLE001 - a status update must not end the run
                    logger.exception("Ingestion stats callback failed")
            return len(batch)

    async def timer_loop(self) -> None:
        """Flush every ``flush_every_seconds`` until cancelled (time-based flushes)."""
        while True:
            await asyncio.sleep(self.flush_every_seconds)
            if self.pending:
                await self.flush()


class DocumentIngestionPipeline:
    """Pipeline for ingesting documents into MongoDB vector database."""

    # Thread pool for the CPU-bound steps (hashing, Docling conversion, folder discovery),
    # shared across instances. Sized per run by configure_executor() from the performance
    # config; see resolve_thread_pool_workers().
    _executor: Optional[ThreadPoolExecutor] = None
    _executor_workers: int = 0
    # Conversion worker processes of the run in progress (process isolation); None = thread pool
    _conversion_pool: Optional[Any] = None
    # How this run transcribes audio/video (resolved by ingest_documents; see MediaConfig)
    media_config: MediaConfig = MediaConfig()
    # Which raster images this run skips unconverted (resolved by ingest_documents; see ImagePolicy)
    image_policy: ImagePolicy = ImagePolicy()
    # Dedicated media worker processes of the run (process isolation, media files present);
    # None = media files convert in the conversion pool or on the thread pool
    _media_pool: Optional[Any] = None

    @classmethod
    def get_executor(cls) -> ThreadPoolExecutor:
        """The shared thread pool, created at its default size on first use."""
        if cls._executor is None:
            cls.configure_executor(default_thread_pool_workers())
        return cls._executor

    @classmethod
    def configure_executor(cls, workers: int) -> ThreadPoolExecutor:
        """Size the shared pool to ``workers`` threads and share the CPU threads accordingly.

        A pool of another size is replaced; the old one finishes its running tasks in the
        background. Runs never overlap within one process (the API refuses a second job,
        the worker takes one at a time), so a run reconfigures an idle pool. The Tesseract
        thread limit (``OCR_OMP_THREAD_LIMIT``) follows the new size unless pinned, and
        converters built for the old size are rebuilt on their next use (their cache key
        carries the Docling thread count).

        Args:
            workers: Requested pool size; clamped to 1..MAX_THREAD_POOL_WORKERS.

        Returns:
            The pool in force.
        """
        global _pool_workers_in_force
        workers = max(1, min(MAX_THREAD_POOL_WORKERS, int(workers)))
        if cls._executor is not None and cls._executor_workers == workers:
            return cls._executor
        previous = cls._executor
        cls._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ingest_")
        cls._executor_workers = workers
        _pool_workers_in_force = workers
        if previous is not None:
            previous.shutdown(wait=False)
        try:
            from src.ingestion.ocr_tesseract import configure_tesseract_threads
        except ImportError:  # Docling not installed (unit tests without it): no Tesseract either
            tesseract_threads: Optional[int] = None
        else:
            tesseract_threads = configure_tesseract_threads(workers)
        logger.info(
            f"Ingestion thread pool: {workers} workers; Docling threads per model: "
            f"{docling_num_threads(workers)}; Tesseract OpenMP threads per process: "
            f"{tesseract_threads if tesseract_threads else 'unlimited'}"
        )
        return cls._executor

    @classmethod
    def reader_only(cls) -> "DocumentIngestionPipeline":
        """A pipeline that only reads documents, for the conversion worker processes.

        ``_read_document`` and the format readers need ``settings`` only; there is no
        database, chunker or embedder behind this instance.
        """
        reader = cls.__new__(cls)
        reader.settings = load_settings()
        reader.config = None
        reader.clean_before_ingest = False
        reader.documents_folders = []
        reader.documents_folder = ""
        reader.mongo_client = None
        reader.db = None
        reader.chunker = None
        reader.embedder = None
        reader._initialized = False
        return reader

    def __init__(
        self,
        config: IngestionConfig,
        documents_folder: Optional[str] = None,
        documents_folders: Optional[List[str]] = None,
        clean_before_ingest: bool = True,
        use_profile: bool = True
    ):
        """
        Initialize ingestion pipeline.

        Args:
            config: Ingestion configuration
            documents_folder: Single folder containing documents (legacy support)
            documents_folders: List of folders containing documents
            clean_before_ingest: Whether to clean existing data before ingestion
            use_profile: Whether to use profile settings for folders
        """
        self.config = config
        self.clean_before_ingest = clean_before_ingest

        # Load settings
        self.settings = load_settings()
        
        # Determine document folders
        if documents_folders:
            self.documents_folders = documents_folders
        elif documents_folder:
            self.documents_folders = [documents_folder]
        elif use_profile:
            # Use profile's document folders
            profile_manager = get_profile_manager(self.settings.profiles_path)
            self.documents_folders = profile_manager.get_all_document_folders()
        else:
            self.documents_folders = ["documents"]
        
        # Legacy support - primary folder
        self.documents_folder = self.documents_folders[0] if self.documents_folders else "documents"

        # Initialize MongoDB client and database references
        self.mongo_client: Optional[AsyncMongoClient] = None
        self.db: Optional[Any] = None

        # Initialize components
        self.chunker_config = ChunkingConfig(
            chunk_size=config.chunk_size,
            chunk_overlap=config.chunk_overlap,
            max_chunk_size=config.max_chunk_size,
            max_tokens=config.max_tokens
        )

        self.chunker = create_chunker(self.chunker_config)
        self.embedder = create_embedder()

        self._initialized = False

    async def initialize(self) -> None:
        """
        Initialize MongoDB connections.

        Raises:
            ConnectionFailure: If MongoDB connection fails
            ServerSelectionTimeoutError: If MongoDB server selection times out
        """
        if self._initialized:
            return

        logger.info("Initializing ingestion pipeline...")

        try:
            # Initialize MongoDB client
            self.mongo_client = AsyncMongoClient(
                self.settings.mongodb_uri,
                serverSelectionTimeoutMS=5000
            )
            self.db = self.mongo_client[self.settings.mongodb_database]

            # Verify connection
            await self.mongo_client.admin.command("ping")
            logger.info(
                f"Connected to MongoDB database: {self.settings.mongodb_database}"
            )

        except (ConnectionFailure, ServerSelectionTimeoutError) as e:
            logger.exception(f"mongodb_connection_failed: {str(e)}")
            raise

        # Ordinary indexes the run and the document endpoints query by: without them every
        # stored file scans ``documents`` once (src/ingestion/indexes.py). Idempotent; the
        # first build on a large collection takes a few minutes.
        started = time.monotonic()
        ensured = await ensure_ingestion_indexes(
            self.db, self.settings.mongodb_collection_documents, self.settings.mongodb_collection_chunks
        )
        logger.info(f"Ingestion indexes in place: {len(ensured)} ({time.monotonic() - started:.1f}s)")

        self._initialized = True
        logger.info("Ingestion pipeline initialized")

    async def close(self) -> None:
        """Close MongoDB connections."""
        if self._initialized and self.mongo_client:
            await self.mongo_client.close()
            self.mongo_client = None
            self.db = None
            self._initialized = False
            logger.info("MongoDB connection closed")

    def _find_document_files(self) -> List[str]:
        """
        Find all supported document files in all document folders.
        
        Uses os.walk() for single-pass directory traversal instead of multiple
        glob calls, which is much faster on network filesystems (17x faster).
        
        Files are sorted for optimal processing order:
        1. Text files first (fastest to process)
        2. Then PDF, DOCX, Excel, etc.
        3. Images
        4. Audio files (slowest)
        5. Large files (>5MB) are processed last within each category

        Returns:
            List of file paths in optimal processing order
        """
        # Supported extensions (shared with the pre-ingestion estimator).
        extensions = SUPPORTED_INGESTION_EXTENSIONS

        all_files: List[str] = []
        sizes: Dict[str, int] = {}

        for folder in self.documents_folders:
            if not os.path.exists(folder):
                logger.warning(f"Documents folder not found: {folder}")
                continue

            # Single pass with the sizes taken while each directory listing is fresh
            # (see walk_document_files); sizing afterwards cost ~20 min for 400K files
            for path, size in walk_document_files(folder, extensions):
                all_files.append(path)
                sizes[path] = size

        if not all_files:
            logger.error(f"No document files found in folders: {self.documents_folders}")
            return []

        # Sort files for optimal processing order
        all_files = self._sort_files_for_processing(all_files, sizes)

        return all_files

    def _sort_files_for_processing(self, files: List[str], sizes: Optional[Dict[str, int]] = None) -> List[str]:
        """
        Sort files for optimal processing order:
        1. Small text files first (fastest)
        2. PDF, DOCX, Excel (medium speed)
        3. Images (can be slower due to OCR)
        4. Audio files (slowest - require transcription)
        5. Video files (very slow)
        6. Large files (>5MB) at the end within each category
        
        Args:
            files: List of file paths
            sizes: File sizes in bytes collected during discovery; files missing from it
                are sized with one ``stat`` each (slow on network shares).

        Returns:
            Sorted list of file paths
        """
        # Define file type priorities (lower = processed first)
        TYPE_PRIORITY = {
            # Text files - fastest
            '.txt': 1, '.md': 1, '.markdown': 1,
            '.as': 1, '.ass': 1, '.ds': 1, '.eb': 1, '.do': 1, '.dos': 1, '.3': 1, '.dss': 1, '.wvb': 1, '.mtt': 1,
            # HTML - also fast
            '.html': 2, '.htm': 2, '.mht': 2, '.mhtml': 2,
            # Office documents - medium
            '.pdf': 3,
            '.docx': 4, '.doc': 4, '.wbk': 4, '.dot': 4, '.dotx': 4, '.rtf': 4,
            '.xlsx': 5, '.xls': 5,
            '.pptx': 6, '.ppt': 6,
            '.msg': 4,  # Outlook email - similar priority to Office docs
            '.eml': 4,  # RFC 5322 email
            # Images - can need OCR
            '.png': 7, '.jpg': 7, '.jpeg': 7, '.gif': 7, '.webp': 7, '.bmp': 7, '.tiff': 7, '.tif': 7, '.svg': 7,
            # Audio - requires transcription
            '.mp3': 8, '.wav': 8, '.m4a': 8, '.flac': 8, '.ogg': 8,
            # Video - slowest
            '.mp4': 9, '.avi': 9, '.mkv': 9, '.mov': 9, '.webm': 9, '.wmv': 9,
        }
        
        SIZE_THRESHOLD = 5 * 1024 * 1024  # 5MB
        known_sizes = sizes or {}

        def file_size(file_path: str) -> int:
            size = known_sizes.get(file_path)
            if size is None:
                size = get_file_size_safe(file_path)
            return size

        def get_sort_key(file_path: str) -> tuple:
            """Return (is_large, type_priority, size, filename) for sorting."""
            ext = os.path.splitext(file_path)[1].lower()
            type_priority = TYPE_PRIORITY.get(ext, 100)  # Unknown types last
            size = file_size(file_path)
            is_large = size > SIZE_THRESHOLD

            # Sort by: is_large (False first), type_priority, size, filename
            return (is_large, type_priority, size, os.path.basename(file_path).lower())

        keyed = [(get_sort_key(f), f) for f in files]
        keyed.sort(key=lambda item: item[0])
        sorted_files = [f for _, f in keyed]

        # Log the processing order summary (from the keys: no second stat per file)
        large_count = sum(1 for key, _ in keyed if key[0])
        small_count = len(sorted_files) - large_count
        
        if large_count > 0:
            logger.info(
                f"File processing order: {small_count} small files first, "
                f"{large_count} large files (>5MB) last"
            )
        
        return sorted_files

    def _recover_scan_text(self, document: Any, file_path: str) -> Optional[Any]:
        """Put the OCR text of scanned pages Docling left out of the body back into ``document`` (F35).

        Runs :func:`src.ingestion.scan_text_fallback.recover_scan_text` on a converted PDF:
        pages with body text are untouched; a page whose text hangs below a ``PictureItem``
        gets it copied into the body (``picture_children``), a page without any item that is
        a scan is read with one full-page Tesseract pass at the pipeline's OCR scale
        (``full_page``). What fired is logged once per file and recorded for the file's stats
        through :func:`note_conversion`. A failure inside the fallback never fails the file.

        Args:
            document: The converted ``DoclingDocument`` (modified in place).
            file_path: The source PDF.

        Returns:
            The ``ScanTextRecovery``, or ``None`` when nothing was recovered.
        """
        if document is None:
            return None
        try:
            from src.ingestion.scan_text_fallback import recover_scan_text

            ocr_config = resolve_ocr_config()
            recovery = recover_scan_text(
                document,
                file_path,
                ocr_page=full_page_ocr_reader(ocr_config),
                scale=ocr_config.pdf_scale(),
            )
        except Exception as exc:  # noqa: BLE001 - the conversion result stands as Docling returned it
            logger.warning(f"Scan text fallback failed for {os.path.basename(file_path)}: {exc}")
            return None
        if recovery is None:
            return None
        logger.info(f"OCR fallback for {os.path.basename(file_path)} ({recovery.describe()})")
        if recovery.error:
            # the picture-children text is in the document; only the full-page pass failed
            logger.warning(
                f"Scan text fallback: full-page pass failed for {os.path.basename(file_path)} "
                f"after {recovery.characters:,} characters were recovered: {recovery.error}"
            )
        note_conversion(ocr_fallback=recovery.fallback)
        return recovery

    def _recover_image_text(self, document: Any, image_path: str) -> Optional[Any]:
        """The scan-text fallback for an image conversion (docs/26, the no_chunks audit).

        Runs :func:`src.ingestion.scan_text_fallback.recover_image_text`: OCR lines below the
        picture that covers the image are copied into the body (``picture_children``); when
        the document still has no body text, the image is read with a plain Tesseract pass at
        its own size (capped at ``OCR_IMAGE_MAX_MPX``) and at lower scales (``full_page``).
        A failure inside the fallback never fails the file.

        Args:
            document: The converted ``DoclingDocument`` (modified in place).
            image_path: The image file the converter read (a format PIL opens).

        Returns:
            The ``ScanTextRecovery``, or ``None`` when nothing was recovered.
        """
        if document is None:
            return None
        try:
            from src.ingestion.scan_text_fallback import recover_image_text

            ocr_config = resolve_ocr_config()
            recovery = recover_image_text(
                document,
                image_path,
                ocr_page=full_page_ocr_reader(ocr_config),
                max_pixels=max(0, int(ocr_config.image_max_mpx)) * 1_000_000,
            )
        except Exception as exc:  # noqa: BLE001 - the conversion result stands as Docling returned it
            logger.warning(f"Image text fallback failed for {os.path.basename(image_path)}: {exc}")
            return None
        if recovery is None:
            return None
        logger.info(f"OCR fallback for {os.path.basename(image_path)} ({recovery.describe()})")
        if recovery.error:
            logger.warning(
                f"Image text fallback: Tesseract pass failed for {os.path.basename(image_path)} "
                f"after {recovery.characters:,} characters were recovered: {recovery.error}"
            )
        note_conversion(ocr_fallback=recovery.fallback)
        return recovery

    def _read_document(
        self, file_path: str, options: Optional[ConversionOptions] = None
    ) -> tuple[str, Optional[Any]]:
        """
        Read document content from file - supports multiple formats via Docling.

        Args:
            file_path: Path to the document file
            options: Per-attempt conversion options (the last retry of a timed-out PDF turns
                the table-structure stage off); ``None`` for the run's defaults

        Returns:
            Tuple of (markdown_content, docling_document).
            docling_document is None only for text files.
        """
        file_ext = os.path.splitext(file_path)[1].lower()
        options = options or ConversionOptions()
        basename = os.path.basename(file_path)

        # A zero-byte file has nothing to read: an empty document, not a failed one
        try:
            if os.path.getsize(file_path) == 0:
                logger.info(f"{basename} is empty (0 bytes)")
                return (f"[Document: {basename} - empty file (0 bytes)]", None)
        except OSError:
            pass  # the reader below reports why the file cannot be opened

        # Word names hide PDFs, pictures, owner files and Word binaries named .docx: the
        # content picks the reader (docs/26, follow-up 2026-11-19)
        if file_ext in WORD_EXTENSIONS:
            routed = self._read_word_file_by_content(file_path, file_ext)
            if routed is not None:
                return routed

        # Word backups (.wbk) and Word 97 templates (.dot) are the same OLE2 format as .doc
        if file_ext in ('.wbk', '.dot'):
            file_ext = '.doc'

        # Word 2007+ templates (.dotx): a .docx container under another name
        if file_ext == '.dotx':
            return self._read_renamed_office_file(file_path, '.docx')

        # RTF letters and templates
        if file_ext == '.rtf':
            return self._read_rtf_file(file_path)

        # MHTML web archives (saved web pages, some e-mail exports)
        if file_ext in ('.mht', '.mhtml'):
            return self._read_mhtml_file(file_path)

        # Legacy Excel: Docling reads .xlsx only
        if file_ext == '.xls':
            return self._read_xls_file(file_path)

        # DOS-era text system files (Pittner Archiv, M U S T E R), Olympus .dss dictations
        if file_ext in LEGACY_TEXT_EXTENSIONS:
            return self._read_legacy_text_file(file_path)

        # jurXpert "weiteres Vorbringen" (.wvb: text or RTF) and gzip-packed templates (.mtt)
        if file_ext == '.wvb':
            return self._read_sniffed_text_file(file_path)
        if file_ext == '.mtt':
            return self._read_gzipped_text_file(file_path)

        # Outlook .msg files - extract email content
        if file_ext == '.msg':
            return self._read_msg_file(file_path)

        # RFC 5322 .eml files - parse with the standard library
        if file_ext == '.eml':
            return self._read_eml_file(file_path)

        # Legacy .doc files - use antiword (Docling doesn't support .doc)
        if file_ext == '.doc':
            return self._read_doc_file(file_path)

        # PowerPoint 97-2003: Docling reads .pptx only (docs/26, PowerPoint follow-up)
        if file_ext == '.ppt':
            return self._read_ppt_file(file_path)

        # Audio formats - transcribe with Whisper ASR (docs/04, "Media transcription")
        if file_ext in AUDIO_EXTENSIONS:
            # Returns tuple: (markdown_content, docling_document)
            return self._transcribe_audio(file_path)

        # Video formats - transcribe the audio track (ffmpeg extracts it) unless media.video is off
        if file_ext in VIDEO_EXTENSIONS:
            return self._transcribe_video(file_path)

        # Image formats - convert via Docling with OCR
        if file_ext in RASTER_IMAGE_EXTENSIONS:
            # Multi-page TIFF scans: OCR every page, not only the first (docs/26)
            if file_ext in ('.tif', '.tiff'):
                frames = image_frame_count(file_path)
                if frames > 1:
                    return self._read_multipage_tiff(file_path, frames)
            try:
                logger.info(
                    f"Processing image with OCR via Docling: "
                    f"{os.path.basename(file_path)}"
                )

                convert_path, temp_copy = prepare_image_for_docling(file_path)
                try:
                    converter = create_image_converter(image_path=convert_path)
                    result = converter.convert(convert_path)
                    # OCR lines hanging below the picture that covers the image, or text
                    # Docling's layout pass dropped, go back into the body before the
                    # export (docs/26, the no_chunks audit of 2026-11-19)
                    self._recover_image_text(result.document, convert_path)
                finally:
                    if temp_copy and os.path.exists(temp_copy):
                        os.remove(temp_copy)

                markdown_content = export_document_markdown(result.document)

                if image_noise_gate_enabled():
                    ocr_score = conversion_ocr_score(result)
                    if image_text_is_noise(markdown_content, ocr_score):
                        tokens, ratio = image_text_quality(markdown_content)
                        logger.info(
                            f"OCR output of {os.path.basename(file_path)} looks like noise "
                            f"({tokens} tokens, word-like ratio {ratio:.2f}, OCR score "
                            f"{ocr_score if ocr_score is None else round(ocr_score, 2)}); storing no text"
                        )
                        return (
                            f"[Image: {os.path.basename(file_path)} - no readable text]",
                            None
                        )

                # Text besides the picture placeholder: "<!-- image -->" alone (14 characters)
                # passed the former "> 10 characters" check and was stored as content that
                # then produced no chunk (3,145 no_chunks images of one corpus)
                if markdown_has_text(markdown_content):
                    logger.info(
                        f"Successfully extracted {len(markdown_content)} chars from image "
                        f"via OCR: {os.path.basename(file_path)}"
                    )
                    return (markdown_content, result.document)
                else:
                    # A photo, logo or drawing: expected, recorded as image_no_text (not a failure)
                    logger.info(f"No text in image {os.path.basename(file_path)}: OCR found nothing")
                    return (
                        f"[Image: {os.path.basename(file_path)} - OCR extracted minimal text]",
                        None
                    )
            except NotARasterImageError as e:
                # A web page's CSS or JavaScript saved as site.gif / script.gif: Docling's
                # format sniffing would read it as a CSV table and index the stylesheet
                logger.warning(f"Not a raster image: {file_path} ({e})")
                return (
                    f"[Error: {os.path.basename(file_path)} is not a raster image ({e})]",
                    None
                )
            except ImportError as e:
                logger.warning(f"Docling image support not available: {e}")
                return (
                    f"[Image: {os.path.basename(file_path)} - OCR not available]",
                    None
                )
            except Exception as e:
                logger.error(f"Failed to OCR image {file_path}: {e}")
                return (
                    f"[Image: {os.path.basename(file_path)} - OCR failed: {str(e)}]",
                    None
                )

        # Docling-supported formats (convert to markdown); legacy .xls is read above
        docling_formats = [
            '.pdf', '.docx', '.pptx',
            '.xlsx', '.html', '.htm',
            '.md', '.markdown'  # Markdown files for HybridChunker
        ]

        if file_ext in docling_formats:
            try:
                # Use GPU-accelerated converter when available
                logger.info(
                    f"Converting {file_ext} file using Docling: "
                    f"{os.path.basename(file_path)}"
                    + (f" ({options.describe()})" if options.describe() else "")
                )

                converter = create_document_converter(table_structure=options.table_structure)
                convert_path = file_path
                repaired_copy: Optional[str] = None
                if file_ext == '.docx' and ooxml_main_part_kind(file_path) == '.dotx':
                    # A template package saved as .docx: python-docx refuses the content type
                    logger.info(f"{basename} is a Word template package under a .docx name")
                    return self._read_renamed_office_file(file_path, '.docx')
                if file_ext in ('.docx', '.xlsx', '.pptx') and has_backslash_member_names(file_path):
                    # Packages written with backslashes in their member names (a practice-management
                    # system's letters and fee notes): Word opens them, a zip reader finds no parts
                    fd, repaired_copy = tempfile.mkstemp(suffix=file_ext, prefix="recallhub-ooxml-")
                    os.close(fd)
                    renamed = normalise_ooxml_member_names(file_path, repaired_copy)
                    logger.info(f"{os.path.basename(file_path)}: {renamed} package members renamed to forward slashes")
                    note_conversion(ooxml_repair="member_names")
                    convert_path = repaired_copy
                try:
                    result = converter.convert(convert_path)
                finally:
                    if repaired_copy and os.path.exists(repaired_copy):
                        os.remove(repaired_copy)

                # Scanned pages whose OCR text Docling attached to a picture, or returned
                # empty, get their text back into the document before export/chunking (F35)
                if file_ext == '.pdf':
                    self._recover_scan_text(result.document, file_path)

                # Export to markdown for consistent processing
                markdown_content = export_document_markdown(result.document)
                logger.info(
                    f"Successfully converted {os.path.basename(file_path)} "
                    f"to markdown"
                )

                # A photo exhibit whose only text is its page header (the court's filing
                # stamp and the exhibit number "./41"): keep that text rather than nothing.
                # The chunker ignores the furniture layer, so the Markdown fallback of the
                # chunker makes the chunk (docs/26, 2026-11-19)
                if file_ext == '.pdf' and not markdown_has_text(markdown_content):
                    with_furniture = export_document_markdown(result.document, with_furniture=True)
                    if markdown_has_text(with_furniture):
                        logger.info(
                            f"{os.path.basename(file_path)}: only page headers/footers carry text; keeping them"
                        )
                        note_conversion(furniture_text=True)
                        markdown_content = with_furniture

                # A web page Docling exports as nothing: its visible text (a saved ad frame
                # with a title, a page of links) is taken from the markup directly; one
                # without visible text (Outlook's ATT0000x.htm stubs, frameset pages) is an
                # empty file, not a failure
                if file_ext in ('.html', '.htm') and not markdown_has_text(markdown_content):
                    visible = html_visible_text(file_path)
                    if len(visible) > 20:
                        logger.info(f"{os.path.basename(file_path)}: Docling exported no text; using the page's visible text")
                        note_conversion(html_fallback="visible_text")
                        return (visible, None)
                    logger.info(f"No text in {os.path.basename(file_path)}: no visible text in the markup")
                    return (f"[Document: {os.path.basename(file_path)} - no text content]", None)

                # A Word file or a slide deck that holds only pictures (photographed exhibits,
                # tickets, screenshots, photo decks), with at most a heading above them: the
                # text is in the pictures
                if file_ext in ('.docx', '.pptx') and not markdown_has_prose(markdown_content):
                    picture_text = self._ocr_office_pictures(file_path)
                    headings = strip_markdown_images(markdown_content).strip()
                    if picture_text:
                        return ((f"{headings}\n\n{picture_text}" if headings else picture_text), None)
                    if not headings:
                        # Nothing at all, or pictures without any text: not a failure (empty_file)
                        pictures = ooxml_media_images(file_path, max_images=1)
                        reason = "only pictures without text" if pictures else "no text content"
                        logger.info(f"No text in {os.path.basename(file_path)}: {reason}")
                        return (f"[Document: {os.path.basename(file_path)} - {reason}]", None)

                # Return both markdown and DoclingDocument for HybridChunker
                return (markdown_content, result.document)

            except Exception as e:
                logger.error(f"Failed to convert {file_path} with Docling: {e}")
                # A Word package Docling rejects for a reason of its own (a list definition
                # with an empty start value) still has its paragraphs in document.xml
                if file_ext == '.docx':
                    fallback = self._docx_text_fallback(file_path, basename, e)
                    if fallback is not None:
                        return fallback
                # Fall back to raw text if Docling fails
                # Raw text is a fallback for the text formats only: an ASCII-only PDF or a
                # .pptx that Docling rejects must not be stored as its file source
                if file_ext in ('.md', '.markdown', '.html', '.htm'):
                    logger.warning(f"Falling back to raw text extraction for {file_path}")
                    try:
                        with open(file_path, 'r', encoding='utf-8') as f:
                            return (f.read(), None)
                    except Exception:  # noqa: BLE001 - reported with the conversion's cause below
                        pass
                # A package cut off by an interrupted copy: the parts before the cut still read
                if file_ext in ('.pptx', '.docx'):
                    salvaged = self._salvage_truncated_package(file_path, e)
                    if salvaged is not None:
                        return (salvaged, None)
                cause = (pdf_open_problem(file_path) if file_ext == '.pdf' else None) or read_error_cause(e)
                return (
                    f"[Error: Could not read file {os.path.basename(file_path)} ({cause})]",
                    None
                )

        # Text-based formats (read directly)
        else:
            try:
                with open(file_path, 'r', encoding='utf-8') as f:
                    return (f.read(), None)
            except UnicodeDecodeError:
                # Try with different encoding
                with open(file_path, 'r', encoding='latin-1') as f:
                    return (f.read(), None)

    def _read_word_file_by_content(self, file_path: str, file_ext: str) -> Optional[tuple[str, Optional[Any]]]:
        """Route a Word-named file by its first bytes; ``None`` when the extension's reader applies.

        On one law firm's shares (docs/26, follow-up 2026-11-19) ``.doc`` names covered PDFs,
        JPEG scans and Outlook messages, ``.docx`` names Word 97 binaries and encrypted
        packages, and two owner files had lost their ``~$`` prefix. A PDF or a picture goes
        to its own reader through a temporary copy with the right suffix; an OLE2 or Word 2
        file named ``.docx``/``.dotx`` goes to the ``.doc`` reader, which tells the container
        kinds apart; a zip named ``.doc`` is handled by that reader already.

        Args:
            file_path: The file.
            file_ext: Its lower-case extension (one of :data:`WORD_EXTENSIONS`).
        """
        basename = os.path.basename(file_path)
        try:
            size = os.path.getsize(file_path)
            with open(file_path, "rb") as handle:
                head = handle.read(162)
        except OSError:
            return None  # the extension's reader reports why the file cannot be opened
        kind = sniff_container(head, size)
        if kind == "owner":
            logger.info(f"{basename} is an Office owner file without its ~$ prefix")
            return (f"[Document: {basename} - Office owner file, no document]", None)
        if kind == "pdf":
            logger.info(f"{basename} is a PDF under a Word name")
            return self._read_as_renamed(file_path, ".pdf")
        if kind in {suffix for _, suffix in _IMAGE_SIGNATURES}:
            logger.info(f"{basename} is a {kind[1:].upper()} picture under a Word name")
            return self._read_as_renamed(file_path, kind)
        if file_ext in (".docx", ".dotx") and kind != "zip":
            logger.info(f"{basename} is not an Office package ({kind or 'unknown content'}); reading it like a .doc")
            return self._read_doc_file(file_path)
        return None

    def _read_as_renamed(self, file_path: str, suffix: str) -> tuple[str, Optional[Any]]:
        """Read a file through a temporary copy named with ``suffix`` (the readers go by extension).

        The placeholder of a failed read names the original file, not the copy.
        """
        basename = os.path.basename(file_path)
        fd, tmp = tempfile.mkstemp(suffix=suffix, prefix="recallhub-renamed-")
        os.close(fd)
        try:
            shutil.copyfile(file_path, tmp)
            content, document = self._read_document(tmp)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        if placeholder_kind(content) is not None:
            content = content.replace(os.path.basename(tmp), basename)
        return (content, document)

    def _docx_text_fallback(self, package_path: str, basename: str, error: BaseException) -> Optional[tuple[str, Optional[Any]]]:
        """The paragraphs of a Word package Docling failed on (:func:`docx_plain_text`), or ``None``."""
        try:
            text = docx_plain_text(package_path)
        except Exception as exc:  # noqa: BLE001 - the conversion error is reported instead
            logger.warning(f"document.xml of {basename} could not be read either: {exc}")
            return None
        if not text:
            return None
        logger.warning(
            f"{basename}: Docling failed ({read_error_cause(error)}); {len(text)} characters read from document.xml instead"
        )
        note_conversion(doc_reader="docx_xml")
        return (text, None)

    def _ocr_office_pictures(self, file_path: str) -> str:
        """OCR text of the pictures embedded in an Office package, in the order of their names.

        Used when the document itself has no text (``docs/27-POST_INGESTION_VALIDATION.md``:
        229 Word files of one corpus held only pasted scans and photos). Each picture goes
        through the image reader, so the noise gate and the OCR settings apply.

        Args:
            file_path: The ``.docx`` / ``.pptx`` file.

        Returns:
            The pictures' text separated by rules; empty when no picture has text.
        """
        return self._ocr_pictures(ooxml_media_images(file_path), os.path.basename(file_path), "office_pictures")

    def _ocr_picture_blobs(self, basename: str, pictures: List[tuple[str, bytes]]) -> str:
        """OCR text of ``pictures`` (``(name, bytes)``) of the document ``basename``, in that order.

        Each picture goes through the image reader, so the noise gate and the OCR settings
        apply. Pictures without text (photos, logos) add nothing.

        Args:
            basename: The document's file name, for the log.
            pictures: The pictures' names (their suffix picks the image reader) and bytes.

        Returns:
            The pictures' text separated by rules; empty when no picture has text.
        """
        return self._ocr_pictures(pictures, basename, "office_pictures")

    def _ocr_pictures(self, images: List[Tuple[str, bytes]], basename: str, fallback: str) -> str:
        """OCR text of ``images`` (``(name, bytes)`` pairs); ``fallback`` is recorded as ``ocr_fallback``."""
        parts: List[str] = []
        for name, data in images:
            fd, tmp = tempfile.mkstemp(suffix=os.path.splitext(name)[1].lower(), prefix="recallhub-picture-")
            os.close(fd)
            try:
                with open(tmp, "wb") as handle:
                    handle.write(data)
                text, _ = self._read_document(tmp)
            except Exception as exc:  # noqa: BLE001 - one unreadable picture must not fail the document
                logger.warning(f"Could not OCR {name} of {basename}: {exc}")
                continue
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
            text = (text or "").replace("<!-- image -->", "").strip()
            if text and placeholder_kind(text) is None:
                parts.append(text)
        if parts:
            logger.info(f"{basename}: text of {len(parts)} embedded picture(s) read with OCR")
            note_conversion(ocr_fallback=fallback)
        return "\n\n---\n\n".join(parts)

    def _salvage_truncated_package(self, file_path: str, error: BaseException) -> Optional[str]:
        """Text of the parts that survive in a cut-off Office package; ``None`` when it is not one.

        Called when Docling rejects a ``.pptx`` / ``.docx``. A package with a central
        directory is not truncated, so its rejection keeps its own cause.

        Args:
            file_path: The rejected file.
            error: Docling's exception, for the log.

        Returns:
            The salvaged text, or ``None`` when the file is a complete zip or nothing survived.
        """
        import zipfile

        if zipfile.is_zipfile(file_path):
            return None
        basename = os.path.basename(file_path)
        try:
            text, note = truncated_ooxml_text(file_path)
        except TruncatedPackageError as exc:
            logger.warning(f"{basename} is a cut-off package and nothing could be salvaged: {exc}")
            return None
        except Exception as exc:  # noqa: BLE001 - the salvage must not hide the conversion's cause
            logger.warning(f"{basename}: salvage of the cut-off package failed: {exc}")
            return None
        logger.warning(f"{basename} is a cut-off package (Docling: {read_error_cause(error)}); salvaged {note}")
        note_conversion(ooxml_repair="truncated")
        return text

    # -- Legacy and container formats (law-firm corpora, docs/26) ------------------------

    def _read_rtf_file(self, file_path: str) -> tuple[str, Optional[Any]]:
        """Plain text of an RTF file (letters and ``Muster`` templates of legal practices).

        Uses ``striprtf``. RTF is 7-bit ASCII whose ``\\'xx`` escapes are bytes of the
        document's ``\\ansicpg`` code page, so the file is read as latin-1 and the parser
        decodes the escapes with that code page (``cp1252`` when none is declared).

        Args:
            file_path: Path to the .rtf file.

        Returns:
            Tuple of (text, None); an ``[Error: …]`` placeholder when it cannot be read.
        """
        basename = os.path.basename(file_path)
        try:
            from striprtf.striprtf import rtf_to_text
        except ImportError:
            logger.error(f"striprtf is not installed; cannot read RTF file {basename}")
            return (f"[Error: Could not read file {basename} (no RTF reader installed)]", None)
        try:
            with open(file_path, "rb") as handle:
                raw = handle.read()
            text = rtf_to_text(raw.decode("latin-1"), encoding=rtf_code_page(raw), errors="replace")
        except Exception as exc:  # noqa: BLE001 - one unreadable file must not stop the run
            logger.error(f"Failed to read RTF {basename}: {exc}")
            return (f"[Error: Could not read file {basename}]", None)
        text = text.strip()
        if not text:
            logger.warning(f"RTF file has no text content: {basename}")
            return (f"[Document: {basename} - no text content]", None)
        logger.info(f"Extracted {len(text)} chars from RTF: {basename}")
        return (text, None)

    def _read_xls_file(self, file_path: str) -> tuple[str, Optional[Any]]:
        """Legacy Excel (.xls) as one Markdown table per sheet (pandas + xlrd).

        Files with an ``.xls`` name that are really HTML or XML exports (common with
        bookkeeping software) are handed to Docling's HTML reader instead.

        Args:
            file_path: Path to the .xls file.

        Returns:
            Tuple of (markdown, None); an ``[Error: …]`` placeholder when it cannot be read.
        """
        basename = os.path.basename(file_path)
        try:
            with open(file_path, "rb") as handle:
                head = handle.read(512).lstrip()
        except OSError as exc:
            logger.error(f"Failed to open {basename}: {exc}")
            return (f"[Error: Could not read file {basename}]", None)
        if head[:1] == b"<":
            logger.info(f"{basename} is an HTML/XML export named .xls; reading it as HTML")
            return self._read_renamed_office_file(file_path, ".html")
        try:
            import pandas as pd

            sheets = pd.read_excel(file_path, sheet_name=None, header=None, engine="xlrd")
        except ImportError as exc:
            logger.error(f"xlrd/pandas not installed; cannot read legacy .xls {basename}: {exc}")
            return (f"[Error: Could not read file {basename} (no .xls reader installed)]", None)
        except Exception as exc:  # noqa: BLE001 - one unreadable file must not stop the run
            logger.error(f"Failed to read legacy .xls {basename}: {exc}")
            return (f"[Error: Could not read file {basename}]", None)
        parts: List[str] = []
        for sheet_name, frame in sheets.items():
            frame = frame.dropna(how="all").dropna(axis=1, how="all")
            if frame.empty:
                continue
            rows = frame.astype(object).where(frame.notna(), "").values.tolist()
            parts.append(f"## {sheet_name}\n\n{markdown_table(rows)}")
        if not parts:
            logger.warning(f"Legacy .xls has no cell content: {basename}")
            return (f"[Document: {basename} - no cell content]", None)
        logger.info(f"Extracted {len(parts)} sheet(s) from legacy .xls: {basename}")
        return ("\n\n".join(parts), None)

    def _read_mhtml_file(self, file_path: str) -> tuple[str, Optional[Any]]:
        """MHTML web archive (.mht): its HTML part is converted by Docling's HTML reader.

        Args:
            file_path: Path to the .mht/.mhtml file.

        Returns:
            Tuple of (markdown, DoclingDocument); an ``[Error: …]`` placeholder when unreadable.
        """
        import email
        import email.policy
        import tempfile

        basename = os.path.basename(file_path)
        try:
            with open(file_path, "rb") as handle:
                message = email.message_from_binary_file(handle, policy=email.policy.default)
            html_part = next((p for p in message.walk() if p.get_content_type() == "text/html"), None)
            if html_part is None:
                text_part = next((p for p in message.walk() if p.get_content_type() == "text/plain"), None)
                if text_part is None:
                    logger.warning(f"MHTML archive has no HTML or text part: {basename}")
                    return (f"[Document: {basename} - no readable part]", None)
                payload = text_part.get_payload(decode=True) or b""
                return (decode_text_payload(payload, text_part.get_content_charset()), None)
            payload = html_part.get_payload(decode=True) or b""
            html = decode_text_payload(payload, html_part.get_content_charset())
        except Exception as exc:  # noqa: BLE001 - one unreadable file must not stop the run
            logger.error(f"Failed to parse MHTML {basename}: {exc}")
            return (f"[Error: Could not read file {basename}]", None)
        fd, tmp = tempfile.mkstemp(suffix=".html", prefix="recallhub-mht-")
        os.close(fd)
        try:
            with open(tmp, "w", encoding="utf-8") as out:
                out.write(html_as_utf8(html))
            converter = create_document_converter()
            result = converter.convert(tmp)
            logger.info(f"Converted MHTML archive via its HTML part: {basename}")
            return (export_document_markdown(result.document), result.document)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Failed to convert the HTML part of {basename}: {exc}")
            return (f"[Error: Could not read file {basename}]", None)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    def _read_legacy_text_file(self, file_path: str) -> tuple[str, Optional[Any]]:
        """Text of a DOS-era word-processor file (:data:`LEGACY_TEXT_EXTENSIONS`).

        Olympus ``.dss`` dictation audio (same extension) is recognised by its magic and
        stored as a placeholder; RTF content under these extensions goes to the RTF reader.

        Args:
            file_path: Path to the file.

        Returns:
            Tuple of (text, None).
        """
        basename = os.path.basename(file_path)
        try:
            with open(file_path, "rb") as handle:
                raw = handle.read()
        except OSError as exc:
            logger.error(f"Failed to open {basename}: {exc}")
            return (f"[Error: Could not read file {basename}]", None)
        if raw.startswith(_DSS_AUDIO_MAGIC):
            logger.info(f"Skipping Olympus DSS dictation (no DSS transcription): {basename}")
            return (f"[Audio: {basename} - Olympus DSS dictation, not transcribed]", None)
        return self._text_from_sniffed_bytes(raw, basename, prefer_legacy=True)

    def _read_sniffed_text_file(self, file_path: str) -> tuple[str, Optional[Any]]:
        """Text of a file that is plain text, RTF or HTML under a custom extension (``.wvb``)."""
        basename = os.path.basename(file_path)
        try:
            with open(file_path, "rb") as handle:
                raw = handle.read()
        except OSError as exc:
            logger.error(f"Failed to open {basename}: {exc}")
            return (f"[Error: Could not read file {basename}]", None)
        return self._text_from_sniffed_bytes(raw, basename)

    def _read_gzipped_text_file(self, file_path: str) -> tuple[str, Optional[Any]]:
        """Text of a gzip-packed template (``.mtt``): the packed bytes are sniffed like ``.wvb``."""
        import gzip

        basename = os.path.basename(file_path)
        try:
            with open(file_path, "rb") as handle:
                raw = gzip.decompress(handle.read())
        except (OSError, EOFError, gzip.BadGzipFile) as exc:
            logger.error(f"Failed to unpack {basename}: {exc}")
            return (f"[Error: Could not read file {basename}]", None)
        return self._text_from_sniffed_bytes(raw, basename)

    def _text_from_sniffed_bytes(
        self, raw: bytes, basename: str, prefer_legacy: bool = False
    ) -> tuple[str, Optional[Any]]:
        """Dispatch sniffed bytes (:func:`sniff_text_bytes`) to the RTF, HTML or text path."""
        import tempfile

        kind, text = sniff_text_bytes(raw, prefer_legacy=prefer_legacy)
        if kind == "rtf":
            try:
                from striprtf.striprtf import rtf_to_text

                text = rtf_to_text(text, encoding=rtf_code_page(raw), errors="replace")
            except ImportError:
                logger.error(f"striprtf is not installed; cannot read RTF content of {basename}")
                return (f"[Error: Could not read file {basename} (no RTF reader installed)]", None)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Failed to read RTF content of {basename}: {exc}")
                return (f"[Error: Could not read file {basename}]", None)
        elif kind == "html":
            fd, tmp = tempfile.mkstemp(suffix=".html", prefix="recallhub-sniffed-")
            os.close(fd)
            try:
                with open(tmp, "w", encoding="utf-8") as out:
                    out.write(html_as_utf8(text))
                result = create_document_converter().convert(tmp)
                logger.info(f"Converted HTML content of {basename}")
                return (export_document_markdown(result.document), result.document)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Failed to convert HTML content of {basename}: {exc}")
                return (f"[Error: Could not read file {basename}]", None)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
        text = text.strip()
        if not text:
            logger.warning(f"No readable text in {basename}")
            return (f"[Document: {basename} - no text content]", None)
        logger.info(f"Extracted {len(text)} chars ({kind}) from {basename}")
        return (text, None)

    def _read_renamed_office_file(self, file_path: str, suffix: str) -> tuple[str, Optional[Any]]:
        """Convert a file whose content is a Docling format under another extension.

        Docling picks its reader from the file name and, for Office zips, from the main
        part's content type (``.dotx`` templates are ``.docx`` containers, some ``.xls``
        exports are HTML), so a temporary copy with the right suffix - and for templates
        the document content type - is converted instead.

        Args:
            file_path: Path to the file.
            suffix: Extension Docling should see, e.g. ``.docx``.

        Returns:
            Tuple of (markdown, DoclingDocument); an ``[Error: …]`` placeholder when unreadable.
        """
        import shutil
        import tempfile

        basename = os.path.basename(file_path)
        fd, tmp = tempfile.mkstemp(suffix=suffix, prefix="recallhub-renamed-")
        os.close(fd)
        normalised: Optional[str] = None
        source = file_path
        try:
            if suffix in ('.docx', '.xlsx', '.pptx') and has_backslash_member_names(file_path):
                # The practice software's packages under a .doc name have the same backslash
                # member names as its .docx files
                fd, normalised = tempfile.mkstemp(suffix=suffix, prefix="recallhub-ooxml-")
                os.close(fd)
                renamed = normalise_ooxml_member_names(file_path, normalised)
                logger.info(f"{basename}: {renamed} package members renamed to forward slashes")
                note_conversion(ooxml_repair="member_names")
                source = normalised
            # A template is told by its content type, not by its name (Brief.doc may be a .dotx)
            template_ext = os.path.splitext(file_path)[1].lower()
            if template_ext not in _OOXML_TEMPLATE_TYPES:
                package_kind = ooxml_main_part_kind(source) if suffix in ('.docx', '.xlsx', '.pptx') else None
                template_ext = package_kind if package_kind in _OOXML_TEMPLATE_TYPES else ""
            if template_ext:
                ooxml_template_as_document(source, tmp, template_ext)
            else:
                shutil.copyfile(source, tmp)
            converter = create_document_converter()
            result = converter.convert(tmp)
            logger.info(f"Converted {basename} as {suffix}")
            return (export_document_markdown(result.document), result.document)
        except Exception as exc:  # noqa: BLE001 - one unreadable file must not stop the run
            logger.error(f"Failed to convert {basename} as {suffix}: {exc}")
            if suffix == '.docx':
                fallback = self._docx_text_fallback(tmp if os.path.exists(tmp) else source, basename, exc)
                if fallback is not None:
                    return fallback
            return (f"[Error: Could not read file {basename} ({read_error_cause(exc)})]", None)
        finally:
            for path in (tmp, normalised):
                if path and os.path.exists(path):
                    os.remove(path)

    def _read_multipage_tiff(self, file_path: str, frames: int) -> tuple[str, Optional[Any]]:
        """OCR every page of a multi-page TIFF scan; pages are separated by a rule.

        Each frame is written to a temporary PNG (with the TIFF's DPI when it is usable)
        and converted like a single image. The result carries no DoclingDocument, so the
        chunker works from the Markdown.

        Args:
            file_path: Path to the .tif/.tiff file.
            frames: Number of frames (from :func:`image_frame_count`).

        Returns:
            Tuple of (markdown, None).
        """
        import tempfile
        from PIL import Image, ImageSequence

        basename = os.path.basename(file_path)
        logger.info(f"Processing multi-page TIFF with OCR via Docling: {basename} ({frames} pages)")
        pages: List[str] = []
        failed = 0
        try:
            with Image.open(file_path) as img:
                dpi = img.info.get("dpi")
                values = [_dpi_number(v) for v in dpi] if isinstance(dpi, tuple) and len(dpi) == 2 else None
                save_dpi = tuple(values) if values and all(v and v > 0 for v in values) else None
                for index, frame in enumerate(ImageSequence.Iterator(img), start=1):
                    fd, tmp = tempfile.mkstemp(suffix=".png", prefix="recallhub-tiff-")
                    os.close(fd)
                    try:
                        page = frame.convert("RGB") if frame.mode not in ("L", "RGB") else frame.copy()
                        page.save(tmp, "PNG", dpi=save_dpi) if save_dpi else page.save(tmp, "PNG")
                        converter = create_image_converter(image_path=tmp)
                        result = converter.convert(tmp)
                        self._recover_image_text(result.document, tmp)
                        # "<!-- image -->" alone is no page text
                        text = strip_markdown_images(export_document_markdown(result.document)).strip()
                    except Exception as exc:  # noqa: BLE001 - keep the other pages
                        failed += 1
                        logger.warning(f"OCR failed for page {index} of {basename}: {exc}")
                        text = ""
                    finally:
                        if os.path.exists(tmp):
                            os.remove(tmp)
                    if text:
                        pages.append(text)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Failed to read multi-page TIFF {basename}: {exc}")
            return (f"[Image: {basename} - OCR failed: {exc}]", None)
        if not pages:
            logger.warning(f"OCR produced no text for any page of {basename}")
            return (f"[Image: {basename} - OCR extracted minimal text]", None)
        logger.info(
            f"OCRed {len(pages)} of {frames} pages of {basename}"
            + (f" ({failed} failed)" if failed else "")
        )
        return ("\n\n---\n\n".join(pages), None)

    def _read_doc_file(self, file_path: str) -> tuple[str, Optional[Any]]:
        """
        Extract text from a ``.doc`` / ``.wbk`` / ``.dot`` file, by content rather than by name.

        Docling does not read the Word 97-2003 binary format, so an OLE2 container goes to
        ``antiword``. Files under these extensions are not always that format: on one law
        firm's shares they were also ``.docx`` containers, RTF, HTML, plain text and DOS-era
        text (``docs/27-POST_INGESTION_VALIDATION.md``); each goes to its own reader. When
        ``antiword`` cannot read the file, its reason is part of the error.

        Args:
            file_path: Path to the file

        Returns:
            Tuple of (text_content, None) or of (markdown, DoclingDocument) for a ``.docx``
            container; an ``[Error: …]`` placeholder when unreadable.
        """
        import subprocess
        import shutil

        basename = os.path.basename(file_path)
        try:
            with open(file_path, "rb") as handle:
                magic = handle.read(8)
        except OSError as exc:
            logger.error(f"Failed to open {basename}: {exc}")
            return (f"[Error: Could not read file {basename} ({read_error_cause(exc)})]", None)

        if magic[:4] == _ZIP_MAGIC:
            logger.info(f"{basename} is a .docx container under a .doc name")
            return self._read_renamed_office_file(file_path, ".docx")
        if magic[:2] == WORD2_MAGIC:
            # Word 1.x/2.x for Windows: no OLE container; antiword returns nothing for them
            try:
                text = word2_binary_text(file_path)
            except WordBinaryError as exc:
                logger.warning(f"{basename} looks like a Word 2 file but cannot be read: {exc}")
                return (f"[Error: Could not read file {basename} (Word 2 file: {exc})]", None)
            if not text:
                return (f"[Document: {basename} - no text content]", None)
            logger.info(f"Read {basename} as a Word 2 for Windows file ({len(text)} characters)")
            note_conversion(doc_reader="word2_binary")
            return (text, None)
        if magic != _OLE2_MAGIC:
            # RTF, HTML, plain or DOS-era text saved as .doc
            content, document = self._read_sniffed_text_file(file_path)
            if document is None and placeholder_kind(content) is None:
                # A binary format of another word processor decodes to a few stray letters
                tokens, wordlike = image_text_quality(content)
                try:
                    size = os.path.getsize(file_path)
                except OSError:
                    size = 0
                too_little = size > 512 and len(content.strip()) < size * 0.05
                if too_little or (tokens >= 3 and wordlike < 0.5):
                    logger.warning(f"{basename} is neither a Word document nor readable text ({tokens} tokens, {wordlike:.2f} word-like)")
                    return (f"[Error: Could not read file {basename} (not a Word document and not text)]", None)
            return (content, document)

        # The OLE2 container may hold something other than a Word document (docs/26)
        container_kind, detail = ole_container_kind(file_path)
        if container_kind == "encrypted_package":
            logger.warning(f"{basename} is a password-protected Office package")
            return (f"[Error: Could not read file {basename} ({ENCRYPTED_MARKER} Office package)]", None)
        if container_kind == "word_encrypted":
            logger.warning(f"{basename} is a password-protected Word document")
            return (f"[Error: Could not read file {basename} ({ENCRYPTED_MARKER} Word document)]", None)
        if container_kind == "msg":
            logger.info(f"{basename} is an Outlook message under a Word name")
            return self._read_msg_file(file_path)
        if container_kind == "excel":
            logger.info(f"{basename} is an Excel workbook under a Word name")
            return self._read_xls_file(file_path)
        if container_kind == "damaged":
            logger.warning(f"{basename} is a damaged or truncated OLE2 file: {detail}")
            return (f"[Error: Could not read file {basename} (damaged or truncated OLE2 file: {detail})]", None)
        if container_kind != "word":
            logger.warning(f"{basename} is an OLE2 file of another application ({container_kind}: {detail})")
            return (f"[Error: Could not read file {basename} (OLE2 file of another application, streams: {detail or container_kind})]", None)

        if not shutil.which('antiword'):
            logger.warning("antiword not installed; Word 97-2003 files cannot be read (apt-get install antiword)")
            return (f"[Error: Could not read file {basename} (antiword is not installed)]", None)
        try:
            result = subprocess.run(
                ['antiword', '-w', '0', file_path],
                capture_output=True, timeout=60
            )
        except subprocess.TimeoutExpired:
            logger.warning(f"antiword timed out for {basename}")
            return (f"[Error: Could not read file {basename} (antiword timed out after 60 s)]", None)
        except Exception as e:  # noqa: BLE001 - one unreadable file must not stop the run
            logger.warning(f"antiword failed for {basename}: {e}")
            return (f"[Error: Could not read file {basename} ({read_error_cause(e)})]", None)
        # antiword writes UTF-8 but lets an unmapped character through as a raw byte (11 of
        # 391 files of one corpus): decode with replacement instead of failing the file
        stdout = _antiword_output(result.stdout)
        stderr = _antiword_output(result.stderr)
        if result.returncode == 0 and stdout.strip():
            logger.info(f"Successfully extracted .doc with antiword: {basename}")
            return (stdout.strip(), None)
        if result.returncode == 0:
            # No body text: a form or letterhead whose words sit in text boxes or headers,
            # or pasted scans and photos (docs/26, follow-up 2026-11-19)
            return self._read_doc_without_body_text(file_path, basename)
        reason = " ".join(stderr.split())[:200] or f"exit code {result.returncode}"
        reason = reason.replace("[", "(").replace("]", ")")
        # antiword rejects small Word 6/95 files ("the text stream of this file is too small
        # to handle"): read the text from the WordDocument stream instead
        try:
            text = word_binary_text(file_path)
        except WordBinaryError as exc:
            logger.warning(f"antiword could not read {basename}: {reason}; Word binary reader: {exc}")
            return (f"[Error: Could not read file {basename} (antiword: {reason}; {exc})]", None)
        except Exception as exc:  # noqa: BLE001 - a damaged container must not stop the run
            logger.warning(f"antiword could not read {basename}: {reason}; Word binary reader failed: {exc}")
            return (f"[Error: Could not read file {basename} (antiword: {reason}; {read_error_cause(exc)})]", None)
        if not text:
            return (f"[Document: {basename} - no text content]", None)
        logger.info(f"Read {basename} with the Word binary reader (antiword: {reason})")
        note_conversion(doc_reader="word_binary")
        return (text, None)

    def _read_doc_without_body_text(self, file_path: str, basename: str) -> tuple[str, Optional[Any]]:
        """Text of a Word binary whose main story is empty: its text boxes and its pictures.

        Of the 66 such files of one corpus (antiword exit 0, no output) 15 held JPEG or PNG
        scans and photos, others were forms laid out in text boxes (docs/26, follow-up
        2026-11-19); the rest are empty templates and letterheads. Both sources are read
        and joined; the headers (page numbers, letterheads) are not.
        """
        try:
            text = word_binary_text(file_path)
        except Exception as exc:  # noqa: BLE001 - the pictures may still carry the text
            logger.debug(f"Word binary reader found no text in {basename}: {exc}")
            text = ""
        if text:
            logger.info(f"Read {basename} from its text boxes ({len(text)} characters)")
            note_conversion(doc_reader="word_binary_stories")
        picture_text = self._ocr_pictures(ole_embedded_images(file_path), basename, "word_binary_pictures")
        parts = [part for part in (text, picture_text) if part]
        if parts:
            return ("\n\n---\n\n".join(parts), None)
        return (f"[Document: {basename} - no text content]", None)

    def _read_ppt_file(self, file_path: str) -> tuple[str, Optional[Any]]:
        """Text of a PowerPoint 97-2003 ``.ppt`` file, by content rather than by name.

        Docling reads ``.pptx`` only, so an OLE2 deck goes to the record-stream reader
        (``ppt_binary_text``); a ``.pptx`` package under a ``.ppt`` name goes to Docling
        through a renamed copy. A deck without any text (photo decks of a client's
        ``Fotos`` folder) has its pictures read with OCR, like a picture-only ``.docx``.

        Args:
            file_path: Path to the file.

        Returns:
            Tuple of (text, None), or of (markdown, DoclingDocument) for a ``.pptx``
            package; an ``[Error: …]`` placeholder when unreadable.
        """
        basename = os.path.basename(file_path)
        try:
            with open(file_path, "rb") as handle:
                magic = handle.read(8)
        except OSError as exc:
            logger.error(f"Failed to open {basename}: {exc}")
            return (f"[Error: Could not read file {basename} ({read_error_cause(exc)})]", None)
        if magic[:4] == _ZIP_MAGIC:
            logger.info(f"{basename} is a .pptx package under a .ppt name")
            return self._read_renamed_office_file(file_path, ".pptx")
        if magic != _OLE2_MAGIC:
            logger.warning(f"{basename} is neither a PowerPoint 97-2003 file nor a .pptx package")
            return (f"[Error: Could not read file {basename} (not a PowerPoint file)]", None)
        try:
            text = ppt_binary_text(file_path)
        except PptBinaryError as exc:
            logger.warning(f"PowerPoint binary reader could not read {basename}: {exc}")
            return (f"[Error: Could not read file {basename} ({exc})]", None)
        except Exception as exc:  # noqa: BLE001 - a damaged container must not stop the run
            logger.warning(f"PowerPoint binary reader failed for {basename}: {exc}")
            return (f"[Error: Could not read file {basename} ({read_error_cause(exc)})]", None)
        note_conversion(doc_reader="ppt_binary")
        if text:
            logger.info(f"Read {basename} with the PowerPoint binary reader ({len(text)} characters)")
            return (text, None)
        picture_text = self._ocr_picture_blobs(basename, ppt_binary_pictures(file_path))
        if picture_text:
            return (picture_text, None)
        logger.warning(f"PowerPoint file has no text content: {basename}")
        return (f"[Document: {basename} - no text content]", None)

    def _read_msg_file(self, file_path: str) -> tuple[str, Optional[Any]]:
        """
        Extract text content from Outlook .msg email files.

        Extracts subject, sender, date, recipients, and body text. Attachment filenames are
        always listed; when ``MSG_EXTRACT_ATTACHMENTS`` is on, the text of substantive
        attachments (PDF/doc/docx/images) is also extracted and appended
        (:func:`extract_email_attachment_text`).
        
        Args:
            file_path: Path to the .msg file
            
        Returns:
            Tuple of (markdown_content, None)
        """
        try:
            import extract_msg
            
            msg = extract_msg.Message(file_path)
            
            parts = []
            
            # Email header metadata
            if msg.subject:
                parts.append(f"# {msg.subject}")
            
            header_lines = []
            if msg.sender:
                header_lines.append(f"**From:** {msg.sender}")
            if msg.to:
                header_lines.append(f"**To:** {msg.to}")
            if msg.cc:
                header_lines.append(f"**CC:** {msg.cc}")
            if msg.date:
                header_lines.append(f"**Date:** {msg.date}")
            
            if header_lines:
                parts.append("\n".join(header_lines))
                parts.append("---")
            
            # Email body
            body = msg.body
            if body:
                parts.append(body.strip())
            else:
                # Try HTML body as fallback
                html_body = msg.htmlBody
                if html_body:
                    # Basic HTML stripping - Docling can handle HTML properly
                    # but for .msg we just need the text
                    import re
                    text = re.sub(r'<[^>]+>', ' ', html_body if isinstance(html_body, str) else html_body.decode('utf-8', errors='replace'))
                    text = re.sub(r'\s+', ' ', text).strip()
                    parts.append(text)
            
            # List attachments (always) and, when enabled, extract their text
            if msg.attachments:
                parts.append("\n---\n**Attachments:**")
                att_pairs: List[Tuple[str, bytes]] = []
                for att in msg.attachments:
                    att_name = getattr(att, 'longFilename', None) or getattr(att, 'shortFilename', None) or 'unnamed'
                    parts.append(f"- {att_name}")
                    data = getattr(att, 'data', None)
                    if isinstance(data, (bytes, bytearray)):
                        att_pairs.append((att_name, bytes(data)))
                enabled, max_bytes, max_count = resolve_msg_attachment_config()
                if enabled and att_pairs:
                    blocks = extract_email_attachment_text(
                        att_pairs, self._read_document, max_bytes, max_count
                    )
                    if blocks:
                        parts.append("\n---\n## Attachment contents")
                        parts.extend(blocks)

            msg.close()
            
            content = "\n\n".join(parts)
            if not content.strip():
                content = f"[Empty email: {os.path.basename(file_path)}]"
            
            logger.info(f"Successfully extracted email: {os.path.basename(file_path)}")
            return (content, None)
            
        except ImportError:
            logger.error("extract-msg package not installed. Install with: pip install extract-msg")
            return (f"[Error: extract-msg package required for .msg files]", None)
        except Exception as e:
            logger.error(f"Failed to extract .msg file {file_path}: {e}")
            return (f"[Error: Could not read email {os.path.basename(file_path)}: {e}]", None)

    def _read_eml_file(self, file_path: str) -> tuple[str, Optional[Any]]:
        """
        Extract text content from RFC 5322 email files (.eml).

        Mirrors :meth:`_read_msg_file`: subject as heading, sender, recipients and
        date as header lines, then the plain-text body (HTML body as fallback).
        Attachment filenames are listed; when ``MSG_EXTRACT_ATTACHMENTS`` is on, the
        text of substantive attachments is extracted and appended too.

        Args:
            file_path: Path to the .eml file

        Returns:
            Tuple of (markdown_content, None)
        """
        import re
        from email import policy
        from email.parser import BytesParser

        try:
            with open(file_path, "rb") as fh:
                magic = fh.read(8)
            if magic == _OLE2_MAGIC:
                # An Outlook message saved as .eml: the RFC 5322 parser finds no headers and
                # takes the binary file for a text body, which was indexed as text
                logger.info(f"{os.path.basename(file_path)} is an Outlook (OLE2) message; reading it as .msg")
                return self._read_msg_file(file_path)
            with open(file_path, "rb") as fh:
                msg = BytesParser(policy=policy.default).parse(fh)
            if not msg.keys():
                return (f"[Error: Could not read email {os.path.basename(file_path)}: no message headers (not an RFC 5322 file)]", None)

            parts = []
            if msg["subject"]:
                parts.append(f"# {msg['subject']}")
            header_lines = []
            for label, key in (("From", "from"), ("To", "to"), ("CC", "cc"), ("Date", "date")):
                if msg[key]:
                    header_lines.append(f"**{label}:** {msg[key]}")
            if header_lines:
                parts.append("\n".join(header_lines))
                parts.append("---")

            body_part = msg.get_body(preferencelist=("plain", "html"))
            if body_part is not None:
                body = body_part.get_content()
                if body_part.get_content_subtype() == "html":
                    body = re.sub(r"<[^>]+>", " ", body)
                    body = re.sub(r"\s+", " ", body)
                if body and body.strip():
                    parts.append(body.strip())

            att_pairs: List[Tuple[str, bytes]] = []
            attachments = []
            for a in msg.iter_attachments():
                name = a.get_filename() or "unnamed"
                attachments.append(name)
                payload = a.get_payload(decode=True)
                if isinstance(payload, (bytes, bytearray)):
                    att_pairs.append((name, bytes(payload)))
            if attachments:
                parts.append("\n---\n**Attachments:**")
                parts.extend(f"- {name}" for name in attachments)
                enabled, max_bytes, max_count = resolve_msg_attachment_config()
                if enabled and att_pairs:
                    blocks = extract_email_attachment_text(
                        att_pairs, self._read_document, max_bytes, max_count
                    )
                    if blocks:
                        parts.append("\n---\n## Attachment contents")
                        parts.extend(blocks)

            content = "\n\n".join(parts)
            if not content.strip():
                content = f"[Empty email: {os.path.basename(file_path)}]"
            logger.info(f"Successfully extracted email: {os.path.basename(file_path)}")
            return (content, None)
        except Exception as e:
            logger.error(f"Failed to extract .eml file {file_path}: {e}")
            return (f"[Error: Could not read email {os.path.basename(file_path)}: {e}]", None)

    def _transcribe_video(self, file_path: str) -> tuple[str, Optional[Any]]:
        """Transcribe the audio track of a video file.

        ffmpeg writes the track to a temporary 16 kHz mono WAV named after the video, which
        then goes through :meth:`_transcribe_audio` like a recording. With the media
        config's ``video`` off the file is recorded as skipped (never stored as a stub).

        Args:
            file_path: The video file.

        Returns:
            ``(markdown_content, docling_document)``, or an error/skip placeholder.
        """
        name = os.path.basename(file_path)
        if not get_media_config().video:
            logger.info(f"Skipping video (media.video is off): {name}")
            return (f"[Skipped: video transcription is off ({name})]", None)
        with tempfile.TemporaryDirectory(prefix="recallhub_video_") as tmp_dir:
            wav_path = os.path.join(tmp_dir, Path(file_path).stem + ".wav")
            try:
                extract_audio_track(file_path, wav_path)
            except Exception as exc:  # noqa: BLE001 - recorded as a failed read
                logger.warning(f"Could not extract the audio track of {name}: {exc}")
                return (f"[Error: Could not extract the audio track of {name}: {exc}]", None)
            return self._transcribe_audio(wav_path, display_name=name)

    def _transcribe_audio(self, file_path: str, display_name: Optional[str] = None) -> tuple[str, Optional[Any]]:
        """
        Transcribe audio file using the best available method.
        
        Priority:
        1. If offline mode enabled with audio model configured -> Use local Ollama Whisper
        2. If OpenAI API key available -> Use cloud Whisper API (faster)
        3. Fallback to local Docling Whisper (slower but works offline)
        
        For large files (>25MB), splits audio into chunks and processes in parallel.

        Args:
            file_path: Path to the audio file
            display_name: Name to log and record (the video a WAV was extracted from)

        Returns:
            Tuple of (markdown_content, None) - no DoclingDocument for API transcription
        """
        # Check if offline mode is enabled with audio model configured
        offline_audio_enabled = self._check_offline_audio_mode()
        
        if offline_audio_enabled:
            logger.info("Offline mode enabled - using local Whisper transcription")
            return self._transcribe_audio_local(file_path, display_name=display_name)
        
        # Try cloud-based transcription
        try:
            from pathlib import Path
            from openai import OpenAI
            import os as os_module

            audio_path = Path(file_path).resolve()
            logger.info(
                f"Transcribing audio via OpenAI Whisper API: {audio_path.name}"
            )

            # Verify file exists
            if not audio_path.exists():
                raise FileNotFoundError(f"Audio file not found: {audio_path}")

            # Check file size (OpenAI limit is 25MB)
            file_size_mb = audio_path.stat().st_size / (1024 * 1024)
            
            # For large files, use chunked transcription
            if file_size_mb > 25:
                logger.info(
                    f"Audio file {file_size_mb:.1f}MB exceeds 25MB limit, "
                    "using chunked transcription for optimal speed"
                )
                return self._transcribe_audio_chunked(file_path)

            # Initialize OpenAI client (use LLM API key which is OpenAI key)
            client = OpenAI(api_key=self.settings.llm_api_key)

            # Transcribe with OpenAI Whisper API
            with open(audio_path, "rb") as audio_file:
                transcription = client.audio.transcriptions.create(
                    model="whisper-1",
                    file=audio_file,
                    response_format="verbose_json",  # Get timestamps
                    timestamp_granularities=["segment"]
                )

            # Format as markdown with timestamps
            markdown_lines = [f"# {audio_path.stem}\n"]
            markdown_lines.append(f"**Source**: {audio_path.name}\n")
            markdown_lines.append(f"**Language**: {transcription.language}\n")
            markdown_lines.append(f"**Duration**: {transcription.duration:.1f}s\n")
            markdown_lines.append("\n---\n\n")

            # Add segments with timestamps
            if hasattr(transcription, 'segments') and transcription.segments:
                for segment in transcription.segments:
                    start_time = segment.get('start', 0)
                    end_time = segment.get('end', 0)
                    text = segment.get('text', '').strip()
                    
                    # Format timestamp as [MM:SS]
                    start_min, start_sec = divmod(int(start_time), 60)
                    end_min, end_sec = divmod(int(end_time), 60)
                    
                    markdown_lines.append(
                        f"[{start_min:02d}:{start_sec:02d} - {end_min:02d}:{end_sec:02d}] {text}\n\n"
                    )
            else:
                # Fallback to plain text if no segments
                markdown_lines.append(transcription.text)

            markdown_content = "".join(markdown_lines)
            logger.info(
                f"Successfully transcribed {audio_path.name} "
                f"(language: {transcription.language}, duration: {transcription.duration:.1f}s)"
            )

            return (markdown_content, None)

        except Exception as e:
            logger.error(f"OpenAI Whisper API failed for {file_path}: {e}")
            logger.info("Falling back to chunked transcription...")
            try:
                return self._transcribe_audio_chunked(file_path)
            except Exception as e2:
                logger.error(f"Chunked transcription also failed: {e2}")
                logger.info("Falling back to local Whisper transcription...")
                return self._transcribe_audio_local(file_path, display_name=display_name)

    def _check_offline_audio_mode(self) -> bool:
        """
        Check if offline mode is enabled with audio model configured.
        
        Reads the offline config from MongoDB if available.
        
        Returns:
            True if should use local audio transcription
        """
        try:
            # Try to read offline config from environment or check MongoDB
            import os
            
            # Quick check - if no API key or explicitly offline
            if not self.settings.llm_api_key:
                logger.info("No OpenAI API key - will use local transcription")
                return True
            
            # Check for offline mode environment variable
            if os.environ.get('OFFLINE_MODE', '').lower() == 'true':
                logger.info("OFFLINE_MODE environment variable set")
                return True
            
            # TODO: Could also check MongoDB for offline config, but that would
            # require async call. For now, rely on env var or missing API key.
            
            return False
            
        except Exception as e:
            logger.warning(f"Error checking offline mode: {e}")
            return False

    def _transcribe_audio_chunked(self, file_path: str) -> tuple[str, Optional[Any]]:
        """
        Transcribe large audio file by splitting into chunks and processing in parallel.
        
        This is MUCH faster than local Whisper for large files (2 hour audio in 3-5 min).

        Args:
            file_path: Path to the audio file

        Returns:
            Tuple of (markdown_content, None)
        """
        import tempfile
        import concurrent.futures
        from pathlib import Path
        from openai import OpenAI
        
        audio_path = Path(file_path).resolve()
        logger.info(f"Starting chunked transcription for: {audio_path.name}")
        
        try:
            from pydub import AudioSegment
        except ImportError:
            logger.warning("pydub not installed, falling back to local Whisper")
            return self._transcribe_audio_local(file_path)
        
        # Load audio file
        file_ext = audio_path.suffix.lower()
        if file_ext == '.mp3':
            audio = AudioSegment.from_mp3(str(audio_path))
        elif file_ext == '.wav':
            audio = AudioSegment.from_wav(str(audio_path))
        elif file_ext in ['.m4a', '.mp4']:
            audio = AudioSegment.from_file(str(audio_path), format="m4a")
        elif file_ext == '.flac':
            audio = AudioSegment.from_file(str(audio_path), format="flac")
        else:
            audio = AudioSegment.from_file(str(audio_path))
        
        total_duration = len(audio) / 1000  # Duration in seconds
        logger.info(f"Audio duration: {total_duration/60:.1f} minutes")
        
        # Split into ~10 minute chunks (keeps each under 25MB for most formats)
        chunk_duration_ms = 10 * 60 * 1000  # 10 minutes in ms
        chunks = []
        chunk_files = []
        
        for i in range(0, len(audio), chunk_duration_ms):
            chunk = audio[i:i + chunk_duration_ms]
            chunk_start_time = i / 1000  # Convert to seconds
            chunks.append((chunk, chunk_start_time))
        
        logger.info(f"Split audio into {len(chunks)} chunks for parallel processing")
        
        # Export chunks to temporary files
        temp_dir = tempfile.mkdtemp(prefix="whisper_chunks_")
        try:
            for idx, (chunk, _) in enumerate(chunks):
                chunk_path = Path(temp_dir) / f"chunk_{idx:04d}.mp3"
                chunk.export(str(chunk_path), format="mp3", bitrate="64k")
                chunk_files.append(chunk_path)
            
            # Initialize OpenAI client
            client = OpenAI(api_key=self.settings.llm_api_key)
            
            # Process chunks in parallel (max 4 concurrent to respect rate limits)
            def transcribe_chunk(args):
                chunk_path, chunk_start = args
                with open(chunk_path, "rb") as audio_file:
                    result = client.audio.transcriptions.create(
                        model="whisper-1",
                        file=audio_file,
                        response_format="verbose_json",
                        timestamp_granularities=["segment"]
                    )
                return (chunk_start, result)
            
            results = []
            chunk_args = list(zip(chunk_files, [c[1] for c in chunks]))
            
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
                future_to_chunk = {
                    executor.submit(transcribe_chunk, args): args 
                    for args in chunk_args
                }
                for future in concurrent.futures.as_completed(future_to_chunk):
                    try:
                        results.append(future.result())
                    except Exception as e:
                        logger.error(f"Chunk transcription failed: {e}")
            
            # Sort by start time and combine results
            results.sort(key=lambda x: x[0])
            
            # Format as markdown with timestamps
            markdown_lines = [f"# {audio_path.stem}\n"]
            markdown_lines.append(f"**Source**: {audio_path.name}\n")
            if results:
                markdown_lines.append(f"**Language**: {results[0][1].language}\n")
            markdown_lines.append(f"**Duration**: {total_duration:.1f}s ({total_duration/60:.1f} min)\n")
            markdown_lines.append(f"**Processed**: {len(results)} chunks in parallel\n")
            markdown_lines.append("\n---\n\n")
            
            for chunk_start, transcription in results:
                if hasattr(transcription, 'segments') and transcription.segments:
                    for segment in transcription.segments:
                        # Adjust timestamps by chunk start time
                        start_time = segment.get('start', 0) + chunk_start
                        end_time = segment.get('end', 0) + chunk_start
                        text = segment.get('text', '').strip()
                        
                        start_min, start_sec = divmod(int(start_time), 60)
                        end_min, end_sec = divmod(int(end_time), 60)
                        
                        markdown_lines.append(
                            f"[{start_min:02d}:{start_sec:02d} - {end_min:02d}:{end_sec:02d}] {text}\n\n"
                        )
                else:
                    markdown_lines.append(transcription.text + "\n\n")
            
            markdown_content = "".join(markdown_lines)
            logger.info(
                f"Successfully transcribed {audio_path.name} using chunked processing "
                f"({len(chunks)} chunks, {total_duration/60:.1f} min)"
            )
            
            return (markdown_content, None)
            
        finally:
            # Clean up temp files
            import shutil
            try:
                shutil.rmtree(temp_dir)
            except Exception:
                pass

    def _transcribe_audio_local(
        self, file_path: str, display_name: Optional[str] = None
    ) -> tuple[str, Optional[Any]]:
        """Transcribe ``file_path`` with Whisper through Docling's ASR pipeline.

        The media config (:func:`get_media_config`) gives the model, the device and the CPU
        thread count. The model is loaded from ``DOCLING_ARTIFACTS_PATH`` for every file and
        released afterwards: the file lands on whichever conversion worker is free, and a
        cached model in each of 16 worker processes would not fit the box. A model that is not
        under the artifacts path is an error (the image bakes it, nothing downloads at run
        time). A failure on the GPU (out of memory next to the embedders and the chat model)
        is retried once on the CPU.

        Args:
            file_path: The audio file (or the WAV extracted from a video).
            display_name: Name to log and record; the file's own name when omitted.

        Returns:
            ``(markdown_content, docling_document)``, or an ``[Error: ...]`` placeholder.
        """
        config = get_media_config()
        name = display_name or os.path.basename(file_path)
        if not os.path.exists(file_path):
            return (f"[Error: Audio file not found: {name}]", None)

        artifacts_path = os.getenv("DOCLING_ARTIFACTS_PATH") or None
        problem = whisper_checkpoint_problem(config.model, artifacts_path)
        if problem is not None:
            logger.error(
                f"{problem}; bake it into backend/Dockerfile.base (WHISPER_MODELS) - nothing is downloaded at run time"
            )
            return (f"[Error: {problem} (bake it into the image); cannot transcribe {name}]", None)

        device = config.resolved_device()
        threads = config.resolved_threads()
        try:
            return self._run_whisper(file_path, name, config, device, threads)
        except Exception as exc:  # noqa: BLE001 - one retry on the CPU, then a failed read
            if device != "cuda":
                logger.error(f"Local Whisper failed for {name}: {exc}")
                return (f"[Error: Could not transcribe audio file {name}: {exc}]", None)
            logger.warning(f"Whisper failed on the GPU for {name} ({exc}); retrying on the CPU with {threads} threads")
            try:
                return self._run_whisper(file_path, name, config, "cpu", threads)
            except Exception as cpu_exc:  # noqa: BLE001
                logger.error(f"Local Whisper failed for {name}: {cpu_exc}")
                return (f"[Error: Could not transcribe audio file {name}: {cpu_exc}]", None)

    def _run_whisper(
        self, file_path: str, name: str, config: MediaConfig, device: str, threads: int
    ) -> tuple[str, Optional[Any]]:
        """One transcription through Docling's ``AsrPipeline`` on ``device`` with ``threads``.

        Records ``media_seconds``, ``media_device`` and ``media_realtime`` (seconds of media
        per second of wall clock) with :func:`note_conversion`.

        Raises:
            RuntimeError: The pipeline reported a failure.
        """
        from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
        from docling.datamodel.base_models import ConversionStatus, InputFormat
        from docling.datamodel.pipeline_options import AsrPipelineOptions
        from docling.datamodel.pipeline_options_asr_model import (
            InferenceAsrFramework,
            InlineAsrNativeWhisperOptions,
        )
        from docling.document_converter import AudioFormatOption, DocumentConverter
        from docling.pipeline.asr_pipeline import AsrPipeline

        asr_options = InlineAsrNativeWhisperOptions(
            repo_id=config.model,
            language=config.language_or_none(),
            timestamps=True,
            word_timestamps=False,  # the chunker needs segments, not word alignment (slower)
            verbose=False,
            temperature=0.0,
            max_new_tokens=256,
            max_time_chunk=30.0,
            inference_framework=InferenceAsrFramework.WHISPER,
            supported_devices=[AcceleratorDevice.CPU, AcceleratorDevice.CUDA],
        )
        pipeline_options = AsrPipelineOptions()
        pipeline_options.asr_options = asr_options
        pipeline_options.accelerator_options = AcceleratorOptions(device=device, num_threads=threads)

        duration = media_duration_seconds(file_path)
        logger.info(
            f"Transcribing {name} with Whisper {config.model} on {device} "
            f"({threads} CPU threads, language {config.language_or_none() or 'auto'}"
            + (f", {duration / 60:.1f} min" if duration else "")
            + ")"
        )
        started = time.monotonic()
        cache_key = (config.model, device, threads)
        cached = media_model_cache_enabled()
        converter: Optional[Any] = _whisper_converters.get(cache_key) if cached else None
        try:
            with torch_thread_limit(threads if device == "cpu" else None):
                if converter is None:
                    converter = DocumentConverter(
                        format_options={
                            InputFormat.AUDIO: AudioFormatOption(
                                pipeline_cls=AsrPipeline,
                                pipeline_options=pipeline_options,
                            )
                        }
                    )
                    if cached:
                        _whisper_converters[cache_key] = converter
                result = converter.convert(Path(file_path), raises_on_error=False)
            elapsed = time.monotonic() - started
            if result.status == ConversionStatus.FAILURE:
                _whisper_converters.pop(cache_key, None)
                detail = "; ".join(err.error_message for err in result.errors if getattr(err, "error_message", None))
                raise RuntimeError(f"Docling's ASR pipeline failed on {device}" + (f": {detail}" if detail else " (see the log)"))
            markdown_content = export_document_markdown(result.document)
            realtime = (duration / elapsed) if duration and elapsed > 0 else None
            note_conversion(media_seconds=duration, media_device=device, media_realtime=realtime)
            logger.info(
                f"Transcribed {name} in {elapsed:.0f}s on {device}"
                + (f" ({realtime:.1f}x real time)" if realtime else "")
                + f": {len(markdown_content)} characters"
            )
            return (markdown_content, result.document)
        except BaseException:
            _whisper_converters.pop(cache_key, None)
            raise
        finally:
            converter = None
            if not cached:
                release_torch_memory()

    def _extract_title(self, content: str, file_path: str) -> str:
        """
        Extract title from document content or filename.

        Args:
            content: Document content
            file_path: Path to the document file

        Returns:
            Document title
        """
        # Try to find markdown title
        lines = content.split('\n')
        for line in lines[:10]:  # Check first 10 lines
            line = line.strip()
            if line.startswith('# '):
                return line[2:].strip()

        # Fallback to filename
        return os.path.splitext(os.path.basename(file_path))[0]

    def _extract_document_metadata(
        self,
        content: str,
        file_path: str
    ) -> Dict[str, Any]:
        """
        Extract metadata from document content.

        Args:
            content: Document content
            file_path: Path to the document file

        Returns:
            Document metadata dictionary
        """
        metadata = {
            "file_path": file_path,
            "file_size": len(content),
            "ingestion_date": datetime.now().isoformat()
        }

        # Try to extract YAML frontmatter
        if content.startswith('---'):
            try:
                import yaml
                end_marker = content.find('\n---\n', 4)
                if end_marker != -1:
                    frontmatter = content[4:end_marker]
                    yaml_metadata = yaml.safe_load(frontmatter)
                    if isinstance(yaml_metadata, dict):
                        metadata.update(yaml_metadata)
            except ImportError:
                logger.warning(
                    "PyYAML not installed, skipping frontmatter extraction"
                )
            except Exception as e:
                logger.warning(f"Failed to parse frontmatter: {e}")

        # Extract some basic metadata from content
        lines = content.split('\n')
        metadata['line_count'] = len(lines)
        metadata['word_count'] = len(content.split())

        return metadata

    async def _delete_existing_document(self, source: str, keep_id: Any = None) -> int:
        """
        Delete existing document and its chunks by source path.
        
        This prevents duplicate documents when re-ingesting the same file.
        Chunks are deleted first to respect foreign key relationships.
        
        Args:
            source: Document source path to match against
            keep_id: ``_id`` of the document to keep (the version just stored)
            
        Returns:
            Number of documents deleted (0 or 1)
        """
        documents_collection = self.db[
            self.settings.mongodb_collection_documents
        ]
        chunks_collection = self.db[self.settings.mongodb_collection_chunks]
        
        # Find existing document(s) with this source
        existing_docs = []
        query: Dict[str, Any] = {"source": source}
        if keep_id is not None:
            query["_id"] = {"$ne": keep_id}
        cursor = documents_collection.find(query, {"_id": 1})
        async for doc in cursor:
            existing_docs.append(doc["_id"])
        
        if not existing_docs:
            return 0
        
        # Delete chunks for these documents first
        chunks_result = await chunks_collection.delete_many(
            {"document_id": {"$in": existing_docs}}
        )
        
        # Delete the document(s)
        docs_result = await documents_collection.delete_many(
            {"_id": {"$in": existing_docs}}
        )
        
        logger.info(
            f"Replaced existing document '{source}': "
            f"deleted {docs_result.deleted_count} doc(s), "
            f"{chunks_result.deleted_count} chunk(s)"
        )
        
        return docs_result.deleted_count

    async def _save_to_mongodb(
        self,
        title: str,
        source: str,
        content: str,
        chunks: List[DocumentChunk],
        metadata: Dict[str, Any],
        content_hash: Optional[str] = None,
        pending_chunks: int = 0,
    ) -> str:
        """
        Save document and chunks to MongoDB.

        The new version is stored first (document, then chunks); only then is an older
        document with the same source path deleted, so a failed save keeps the version
        that was there (until 2026-11-11 the old version was deleted before the insert).
        A save that fails after the document row was written removes that row and its
        chunks again. ``content`` is capped (:func:`cap_document_content`): the chunks
        carry the whole text, ``metadata.content_truncated`` / ``content_bytes`` record
        the cut.

        Args:
            title: Document title
            source: Document source path
            content: Document content
            chunks: List of document chunks with embeddings
            metadata: Document metadata
            content_hash: SHA256 hash of original file for deduplication
            pending_chunks: Chunks of the document not embedded yet (its embedding budget
                ran out, F44); counted in ``metadata.chunks_count`` and recorded as
                ``metadata.chunks_pending`` until the embedding backlog appends them

        Returns:
            Document ID (ObjectId as string)

        Raises:
            EmbeddingFailedError: There is no chunk to store and none pending
            Exception: If MongoDB operations fail
        """
        if not chunks and pending_chunks <= 0:
            raise EmbeddingFailedError(f"no embedded chunk to store for {source}")

        # Get collection references
        documents_collection = self.db[
            self.settings.mongodb_collection_documents
        ]
        chunks_collection = self.db[self.settings.mongodb_collection_chunks]

        # Insert document
        document_metadata = {
            **metadata,
            "chunks_count": len(chunks) + max(0, pending_chunks),  # Store chunks count for efficient retrieval
        }
        if pending_chunks > 0:
            document_metadata["chunks_pending"] = pending_chunks
        stored_content, full_bytes = cap_document_content(content, max_document_content_bytes())
        if full_bytes is not None:
            document_metadata["content_truncated"] = True
            document_metadata["content_bytes"] = full_bytes
            logger.warning(
                f"Text of '{source}' is {full_bytes / 1e6:.1f} MB: documents.content keeps the first "
                f"{len(stored_content.encode('utf-8')) / 1e6:.1f} MB, all {len(chunks) + max(0, pending_chunks)} chunks are stored"
            )
        document_dict = {
            "title": title,
            "source": source,
            "content": stored_content,
            "content_hash": content_hash,  # Store hash for deduplication
            "metadata": document_metadata,
            "created_at": datetime.now()
        }

        document_result = await documents_collection.insert_one(document_dict)
        document_id = document_result.inserted_id

        logger.info(f"Inserted document with ID: {document_id}")

        try:
            # Insert chunks with embeddings as Python lists
            chunk_dicts = self._chunk_documents(document_id, chunks)

            # Batch insert with ordered=False for partial success
            if chunk_dicts:
                await chunks_collection.insert_many(chunk_dicts, ordered=False)
                logger.info(f"Inserted {len(chunk_dicts)} chunks")
        except BaseException:
            # A document row without its chunks would count as ingested and never be found
            await self._discard_torn_document(document_id)
            raise

        # The new version is complete: replace any older document of the same source
        await self._delete_existing_document(source, keep_id=document_id)

        return str(document_id)

    async def _discard_torn_document(self, document_id: Any) -> None:
        """Remove a document row (and the chunks stored so far) whose save failed half-way."""
        try:
            await asyncio.shield(self._delete_document_rows(document_id))
        except Exception as exc:  # noqa: BLE001 - the original error is the one to report
            logger.error(f"Could not remove the half-stored document {document_id}: {exc}")

    async def _delete_document_rows(self, document_id: Any) -> None:
        await self.db[self.settings.mongodb_collection_chunks].delete_many({"document_id": document_id})
        await self.db[self.settings.mongodb_collection_documents].delete_one({"_id": document_id})

    @staticmethod
    def _chunk_documents(document_id: Any, chunks: List[DocumentChunk]) -> List[Dict[str, Any]]:
        """The ``chunks`` collection documents of ``chunks`` (embeddings as Python lists)."""
        return [
            {
                "document_id": document_id,
                "content": chunk.content,
                "embedding": chunk.embedding,  # Python list, NOT string!
                "chunk_index": chunk.index,
                "metadata": chunk.metadata,
                "token_count": chunk.token_count,
                "created_at": datetime.now(),
            }
            for chunk in chunks
        ]

    async def _append_chunks_to_document(
        self, document_id: str, chunks: List[DocumentChunk], remaining: int
    ) -> None:
        """Add embedded ``chunks`` to a stored document and update its pending count.

        The embedding backlog calls this after each of its passes over a document that was
        stored with part of its chunks (F44).

        Args:
            document_id: The stored document (``_id`` as a string).
            chunks: Newly embedded chunks to insert.
            remaining: Chunks still not embedded; 0 clears ``metadata.chunks_pending``.
        """
        if self.db is None:
            return
        oid = ObjectId(document_id)
        if chunks:
            chunks_collection = self.db[self.settings.mongodb_collection_chunks]
            # Idempotent: a pass whose insert partly succeeded before an error is redone by the
            # next pass, so drop whatever it left for these chunk indexes first
            await chunks_collection.delete_many(
                {"document_id": oid, "chunk_index": {"$in": [chunk.index for chunk in chunks]}}
            )
            await chunks_collection.insert_many(self._chunk_documents(oid, chunks), ordered=False)
        update: Dict[str, Any] = (
            {"$set": {"metadata.chunks_pending": remaining}}
            if remaining > 0
            else {"$unset": {"metadata.chunks_pending": ""}, "$set": {"metadata.embedding_completed_at": datetime.now()}}
        )
        await self.db[self.settings.mongodb_collection_documents].update_one({"_id": oid}, update)

    async def _clean_databases(self) -> None:
        """Clean existing data from MongoDB collections."""
        logger.warning("Cleaning existing data from MongoDB...")

        # Get collection references
        documents_collection = self.db[
            self.settings.mongodb_collection_documents
        ]
        chunks_collection = self.db[self.settings.mongodb_collection_chunks]

        # Delete all chunks first (to respect FK relationships)
        chunks_result = await chunks_collection.delete_many({})
        logger.info(f"Deleted {chunks_result.deleted_count} chunks")

        # Delete all documents
        docs_result = await documents_collection.delete_many({})
        logger.info(f"Deleted {docs_result.deleted_count} documents")

    # -- Conversion step: thread pool or worker processes --------------------------------

    def _start_conversion_pool(self, size: int, media_workers: int = 0) -> Any:
        """Create this run's conversion worker processes (started on their first file).

        The CPU threads (Docling models, Tesseract) are shared across the ``size`` worker
        processes instead of the thread pool, which then only hashes and discovers files.
        With ``media_workers`` the run also gets that many dedicated media worker processes
        (:attr:`_media_pool`): audio/video files convert there, each worker keeps its Whisper
        model loaded between files (:func:`enable_media_model_cache`), and the document
        workers never load it.

        Args:
            size: Number of worker processes, one per file slot (``max_concurrent_files``).
            media_workers: Dedicated media workers (the media config's ``max_concurrent``), 0 = none.

        Returns:
            The ``ConversionProcessPool`` now set as :attr:`_conversion_pool`.
        """
        from src.ingestion.conversion_workers import ConversionProcessPool, WorkerInit

        try:
            from src.ingestion.ocr_tesseract import configure_tesseract_threads
        except ImportError:  # Docling not installed: no Tesseract either
            pass
        else:
            configure_tesseract_threads(size)
        init = WorkerInit(
            pool_workers=size,
            accelerator=asdict(_accelerator_config),
            media=asdict(get_media_config()),
            log_level=logging.getLogger().getEffectiveLevel() or logging.INFO,
        )
        self._conversion_pool = ConversionProcessPool(size, init=init)
        logger.info(
            f"Process isolation on: {size} conversion worker processes (each started on its first "
            f"file), Docling threads per model: {docling_num_threads(size)}"
        )
        if media_workers > 0:
            media_init = dataclasses_replace(init, media_worker=True, warm_up=False)
            self._media_pool = ConversionProcessPool(int(media_workers), init=media_init)
            logger.info(
                f"{int(media_workers)} dedicated media worker process(es) for audio/video "
                f"(Whisper {get_media_config().model} cached per worker)"
            )
        return self._conversion_pool

    async def _stop_conversion_pool(self) -> None:
        """End this run's conversion worker processes, if any (off the event loop)."""
        media_pool = self._media_pool
        self._media_pool = None
        if media_pool is not None:
            await asyncio.get_running_loop().run_in_executor(None, media_pool.shutdown)
        pool = self._conversion_pool
        self._conversion_pool = None
        if pool is None:
            return
        await asyncio.get_running_loop().run_in_executor(None, pool.shutdown)
        if pool.kills:
            logger.info(f"Conversion workers killed during the run: {pool.kills} (processes started: {pool.starts})")

    async def _convert_document(
        self, file_path: str, handle: Optional[ConversionHandle] = None
    ) -> tuple[str, Optional[Any]]:
        """Run :meth:`_read_document` off the event loop.

        In this run's conversion worker process when process isolation is on, otherwise on
        the shared thread pool. ``handle`` learns when the conversion starts and, on the
        thread pool, which future keeps running after a cancel.

        Args:
            file_path: Document to convert.
            handle: The loop's view of this conversion; the one the concurrent loop put in
                the task's context (``_conversion_handle_var``) when omitted, else a private one.

        Returns:
            ``(markdown_content, docling_document)`` as :meth:`_read_document` returns it.
        """
        handle = handle or _conversion_handle_var.get() or ConversionHandle()
        options = handle.options.to_dict() if handle.options is not None else None
        # Audio/video go to the run's dedicated media workers when it has them
        pool = self._media_pool if self._media_pool is not None and is_media_file(file_path) else self._conversion_pool
        if pool is not None:
            content, document, notes = await pool.convert_with_notes(
                file_path, on_started=handle.mark_started, options=options
            )
            handle.notes.update(notes)
            handle.mark_converted()
            return content, document
        loop = asyncio.get_running_loop()

        def read() -> tuple[str, Optional[Any]]:
            try:
                loop.call_soon_threadsafe(handle.mark_started)
            except RuntimeError:  # loop already closed: nothing waits for this conversion
                pass
            with conversion_notes() as notes:
                # Readers with the plain signature (subclasses, tests) are called as before
                if options:
                    outcome = self._read_document(file_path, handle.options)
                else:
                    outcome = self._read_document(file_path)
            handle.notes.update(notes)
            return outcome

        future = self.get_executor().submit(read)
        handle.thread_future = future
        converted = await asyncio.wrap_future(future, loop=loop)
        handle.mark_converted()
        return converted

    @staticmethod
    async def _cancel(task: asyncio.Task) -> None:
        task.cancel()
        with contextlib.suppress(BaseException):
            await task

    @classmethod
    async def _run_with_budget(
        cls,
        coro: Awaitable[Any],
        handle: ConversionHandle,
        timeout_seconds: float,
        floor_seconds: float = DEFAULT_EMBED_BUDGET_FLOOR_SECONDS,
    ) -> Any:
        """Await ``coro`` with ``timeout_seconds`` for its conversion, counted from its start.

        Waiting for a pool thread or for a conversion worker's warm-up is not charged to the
        file: once the conversion starts, it has the whole budget from that moment, and the
        clock stops when the conversion returns (``handle.converted``). A file whose
        conversion has not started within one budget times out all the same, so a step stuck
        before the conversion cannot hold a slot forever. Like ``asyncio.wait_for``, a
        conversion timeout cancels the inner task first (which kills a conversion worker
        process) and raises ``asyncio.TimeoutError``.

        The steps after the conversion (chunking, embedding, storing) are not under this
        budget: the task gives them their own, derived from the amount of work
        (:func:`indexing_budget`) and enforced cooperatively, so a slow embedder stretches the
        allowance and a document whose embedding runs late is stored with the chunks embedded
        so far instead of being thrown away (F44). What remains here is a safety net: a task
        still running past three times that budget (``handle.hard_deadline``) is cancelled
        with :class:`IndexingTimeoutError`, which the loop records as an error, not as a
        timeout to retry.

        Args:
            coro: The per-file coroutine (``_ingest_single_document``).
            handle: The conversion handle of that file; it is put in the context the task
                inherits, so the conversion step finds it without a parameter.
            timeout_seconds: Conversion budget from the conversion start.
            floor_seconds: Embedding budget floor, for the hard cap while the budget is unknown.

        Returns:
            The coroutine's result.
        """
        token = _conversion_handle_var.set(handle)
        try:
            task = asyncio.ensure_future(coro)  # copies the context: the handle travels with the task
        finally:
            _conversion_handle_var.reset(token)

        async def wait_stage(event: Optional[asyncio.Event], timeout: Optional[float]) -> bool:
            """Wait for the task or ``event``; True when the task is done, False on ``event``."""
            waiter = asyncio.ensure_future(event.wait()) if event is not None else None
            waiting = {task, waiter} if waiter is not None else {task}
            try:
                done, _ = await asyncio.wait(waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            except asyncio.CancelledError:
                await cls._cancel(task)
                raise
            finally:
                if waiter is not None:
                    waiter.cancel()
            if task in done:
                return True
            if not done:
                raise asyncio.TimeoutError()
            return False

        try:
            # Stage 1: the conversion must start within one budget
            if await wait_stage(handle.started, timeout_seconds):
                return task.result()
            # Stage 2: the conversion itself, with the budget from its start
            remaining = max(0.0, (handle.started_at or time.monotonic()) + timeout_seconds - time.monotonic())
            if await wait_stage(handle.converted, remaining):
                return task.result()
        except asyncio.TimeoutError:
            await cls._cancel(task)
            raise

        # Stage 3: chunking, embedding and storing under the task's own budget; only the hard cap here
        while True:
            deadline = handle.hard_deadline(floor_seconds)
            pending_event = None if handle.budget_known.is_set() else handle.budget_known
            try:
                if await wait_stage(pending_event, max(0.0, deadline - time.monotonic())):
                    return task.result()
            except asyncio.TimeoutError:
                if handle.hard_deadline(floor_seconds) > deadline:
                    continue  # the budget became known meanwhile and extended the cap
                await cls._cancel(task)
                raise IndexingTimeoutError(
                    f"still chunking/embedding/storing {deadline - (handle.converted_at or deadline):.0f}s "
                    f"after the conversion finished (hard cap, {INDEXING_HARD_CAP_BUDGETS}x the embedding budget)"
                )
            # The budget became known: loop once more with the extended cap

    async def _ingest_single_document(
        self,
        file_path: str,
        content_hash: Optional[str] = None
    ) -> IngestionResult:
        """
        Ingest a single document.

        Emits ``file.start`` / ``file.end`` telemetry (with per-step timings) through
        :mod:`src.ingestion.telemetry_hooks`; a no-op unless a host process registered a sink.
        The concurrent loop watches the conversion step through the :class:`ConversionHandle`
        it put in the task's context (see :meth:`_convert_document`).

        Args:
            file_path: Path to the document file
            content_hash: Pre-computed SHA256 hash of the file (for deduplication)

        Returns:
            Ingestion result
        """
        with telemetry_hooks.file_scope(file_path) as trace:
            result = await self._ingest_single_document_impl(file_path, content_hash)
            if result.errors:
                trace.outcome = "empty" if result.errors == ["No chunks created"] else "error"
            telemetry_hooks.note(chunks=result.chunks_created)
            return result

    async def _ingest_single_document_impl(
        self,
        file_path: str,
        content_hash: Optional[str] = None
    ) -> IngestionResult:
        """Body of :meth:`_ingest_single_document`, with each step timed for telemetry."""
        start_time = datetime.now()

        # Compute hash if not provided
        if content_hash is None:
            loop = asyncio.get_running_loop()
            with telemetry_hooks.step("hash"):
                content_hash = await loop.run_in_executor(
                    self.get_executor(),
                    compute_file_hash,
                    file_path
                )

        # Convert off the event loop (thread pool, or this run's conversion worker process),
        # so API requests (login, status checks) are served during ingestion. The reader's
        # notes about the conversion (which scan-text fallback fired, F35) come back on the
        # ConversionHandle the loop put in the task's context; a sequential or direct call
        # gets a private one here.
        handle = _conversion_handle_var.get()
        handle_token: Optional[contextvars.Token] = None
        if handle is None:
            handle = ConversionHandle()
            handle_token = _conversion_handle_var.set(handle)
        try:
            with telemetry_hooks.step("convert"):
                document_content, docling_doc = await self._convert_document(file_path)
        finally:
            if handle_token is not None:
                _conversion_handle_var.reset(handle_token)
        ocr_fallback: Optional[str] = handle.notes.get("ocr_fallback") or None
        pages = getattr(docling_doc, "pages", None)
        telemetry_hooks.note(
            pages=len(pages) if isinstance(pages, (dict, list)) else None,
            chars=len(document_content) if document_content else 0,
            ocr_fallback=ocr_fallback,
        )

        # Post-OCR repair of statute references ("$ 94 ÄrzteG" -> "§ 94 ÄrzteG"); the Docling
        # document is repaired too because the chunker builds chunk text from its items.
        # A reader placeholder is never stored: "[Error: …]" / "[Skipped: …]" is a failed read
        # (F26), "[Document: … - no text content]" an empty file (no chunks, no warning)
        kind = placeholder_kind(document_content)
        if kind == "error":
            raise UnreadableFileError(
                document_content.strip().strip("[]"), error_type=placeholder_error_type(document_content)
            )
        if kind == "empty":
            logger.info(f"No text in {os.path.basename(file_path)}: {document_content.strip()}")
            return IngestionResult(
                document_id="",
                title=os.path.basename(file_path),
                chunks_created=0,
                processing_time_ms=(datetime.now() - start_time).total_seconds() * 1000,
                errors=["No chunks created"],
                ocr_fallback=ocr_fallback,
                no_text=no_text_kind(document_content),
            )

        # OCR repair and chunking run on a thread under the post-conversion budget: the
        # event loop keeps serving /health and the job endpoints, a pathological document
        # ends as a timeout instead of freezing the process (2026-11-02/03)
        deadline = self._post_conversion_deadline(handle)
        with telemetry_hooks.step("ocr_repair"):
            repaired_items, repaired_content = await self._run_post_conversion(
                lambda: (repair_docling_document(docling_doc), repair_ocr_text(document_content)),
                deadline, file_path, "OCR repair",
            )
        if repaired_items or repaired_content != document_content:
            logger.info(
                f"OCR repair: restored § references in {os.path.basename(file_path)} "
                f"({repaired_items} document items)"
            )
            document_content = repaired_content

        # Yield control after heavy operation
        await asyncio.sleep(0)
        
        document_title = self._extract_title(document_content, file_path)
        
        # Find which documents folder this file belongs to for relative path
        document_source = os.path.basename(file_path)
        for folder in self.documents_folders:
            if os.path.abspath(file_path).startswith(os.path.abspath(folder)):
                document_source = os.path.relpath(file_path, folder)
                break

        # Extract metadata from content
        document_metadata = self._extract_document_metadata(
            document_content,
            file_path
        )

        logger.info(f"Processing document: {document_title}")

        # Chunk the document - pass DoclingDocument for HybridChunker
        with telemetry_hooks.step("chunk"):
            chunks = await self._chunk_within_budget(
                file_path,
                deadline,
                content=document_content,
                title=document_title,
                source=document_source,
                metadata=document_metadata,
                docling_doc=docling_doc,  # Pass DoclingDocument for HybridChunker
            )

        if not chunks:
            # An empty file is expected (Outlook ATT0000x.txt placeholders, frameset pages,
            # pictures without text): recorded as empty_file, no warning. A file whose text
            # produced no chunk is the no_chunks failure (F9), with a warning
            no_text = "empty" if not strip_markdown_images(document_content).strip() else None
            log = logger.info if no_text else logger.warning
            log(f"No chunks created for {document_title}")
            return IngestionResult(
                document_id="",
                title=document_title,
                chunks_created=0,
                processing_time_ms=(
                    datetime.now() - start_time
                ).total_seconds() * 1000,
                errors=["No chunks created"],
                ocr_fallback=ocr_fallback,
                no_text=no_text,
            )

        logger.info(f"Created {len(chunks)} chunks")

        # Yield control to allow API requests between chunking and embedding
        await asyncio.sleep(0)

        # Generate embeddings, within a budget derived from the work (F44): the conversion
        # budget stopped when the conversion returned; a slow embedder stretches this one,
        # and when it still runs out the document is stored with the chunks embedded so far
        budget = self._indexing_budget(chunks)
        handle = _conversion_handle_var.get()
        if handle is not None:
            handle.set_indexing_budget(budget)
        logger.debug(
            f"Embedding budget for {os.path.basename(file_path)}: {budget.seconds:.0f}s for "
            f"{budget.tokens} tokens ({budget.seconds_per_1k_tokens:.2f} s per 1k tokens recently)"
        )
        with telemetry_hooks.step("embed"):
            embedded_chunks, pending_chunks, rejected_chunks = await self._embed_chunks_detailed(chunks, budget.deadline)
        if not embedded_chunks and not pending_chunks:
            raise EmbeddingFailedError(
                f"none of the {len(chunks)} chunks of {os.path.basename(file_path)} could be embedded "
                "(is the embedding server healthy?)"
            )
        if rejected_chunks:
            # stored with ``chunks_pending``; the embedding backlog tries them again
            logger.warning(
                f"The embedder rejected {len(rejected_chunks)} of {len(chunks)} chunks of "
                f"{os.path.basename(file_path)}; they go to the embedding backlog"
            )
            pending_chunks = pending_chunks + rejected_chunks
        if pending_chunks:
            logger.warning(
                f"Embedding budget of {budget.seconds:.0f}s ran out for {os.path.basename(file_path)}: "
                f"storing {len(embedded_chunks)} of {len(chunks)} chunks now, "
                f"{len(pending_chunks)} go to the embedding backlog"
            )
        else:
            logger.info(f"Generated embeddings for {len(embedded_chunks)} chunks")

        # Save to MongoDB
        with telemetry_hooks.step("save"):
            if pending_chunks:
                document_id = await self._save_to_mongodb(
                    document_title,
                    document_source,
                    document_content,
                    embedded_chunks,
                    document_metadata,
                    content_hash,
                    pending_chunks=len(pending_chunks),
                )
            else:
                document_id = await self._save_to_mongodb(
                    document_title,
                    document_source,
                    document_content,
                    embedded_chunks,
                    document_metadata,
                    content_hash
                )

        logger.info(f"Saved document to MongoDB with ID: {document_id}")

        # Calculate processing time
        processing_time = (
            datetime.now() - start_time
        ).total_seconds() * 1000

        return IngestionResult(
            document_id=document_id,
            title=document_title,
            chunks_created=len(chunks) - len(pending_chunks),
            processing_time_ms=processing_time,
            errors=[],
            chunks_pending=len(pending_chunks),
            pending_chunks=pending_chunks,
            ocr_fallback=ocr_fallback,
        )

    def _indexing_budget(self, chunks: List[DocumentChunk]) -> IndexingBudget:
        """The budget of embedding ``chunks``, from the embedder's recent throughput."""
        tokens = 0
        for chunk in chunks:
            count = getattr(chunk, "token_count", None)
            if count is None:
                count = len(getattr(chunk, "content", "") or "") // 4
            tokens += max(1, int(count))
        recent = getattr(self.embedder, "recent_seconds_per_1k_tokens", None)
        seconds_per_1k = recent() if callable(recent) else None
        return indexing_budget(tokens, seconds_per_1k, self._embedding_budget_config())

    def _embedding_budget_config(self) -> EmbeddingBudgetConfig:
        """This run's embedding budget settings, resolved once."""
        config = getattr(self, "_embed_budget_config", None)
        if config is None:
            config = embedding_budget_config()
            self._embed_budget_config = config
        return config

    # Pool for the steps between a file's conversion and its embedding (OCR repair, chunking):
    # off the event loop, shared across instances like the conversion pool
    _post_conversion_executor: Optional[ThreadPoolExecutor] = None

    @classmethod
    def get_post_conversion_executor(cls) -> ThreadPoolExecutor:
        """The thread pool that runs OCR repair and chunking (``POST_CONVERSION_THREADS``)."""
        if cls._post_conversion_executor is None:
            cls._post_conversion_executor = ThreadPoolExecutor(
                max_workers=POST_CONVERSION_THREADS, thread_name_prefix="ingest_chunk_"
            )
        return cls._post_conversion_executor

    @staticmethod
    def _post_conversion_deadline(handle: Optional[ConversionHandle]) -> float:
        """When this file's OCR repair and chunking must be done: the budget from its conversion's end."""
        base = handle.converted_at if handle is not None and handle.converted_at is not None else None
        return (base if base is not None else time.monotonic()) + chunking_budget_seconds()

    async def _run_post_conversion(
        self, work: Callable[[], Any], deadline: float, file_path: str, what: str
    ) -> Any:
        """Run ``work`` on the post-conversion pool, giving up at ``deadline``.

        The thread cannot be interrupted, so the loop stops waiting at the deadline (the
        file's slot moves on) while the work stops itself: the chunker checks the same
        deadline at every token count (``src.ingestion.chunker.chunking_deadline``), and
        :class:`ChunkingTimeoutError` is raised here either way.

        Args:
            work: The synchronous step (OCR repair, chunking).
            deadline: ``time.monotonic()`` value from :meth:`_post_conversion_deadline`.
            file_path: The file, for the error message.
            what: The step's name, for the error message.

        Returns:
            What ``work`` returned.

        Raises:
            ChunkingTimeoutError: ``deadline`` passed before ``work`` returned.
        """
        loop = asyncio.get_running_loop()
        context = contextvars.copy_context()  # the chunking deadline travels with the task
        future = loop.run_in_executor(self.get_post_conversion_executor(), context.run, work)
        try:
            return await asyncio.wait_for(future, timeout=max(0.0, deadline - time.monotonic()))
        except (asyncio.TimeoutError, ChunkingDeadlineExceeded) as exc:
            raise ChunkingTimeoutError(
                f"{what} of {os.path.basename(file_path)} ran past the post-conversion budget "
                f"of {chunking_budget_seconds():.0f}s"
            ) from exc

    async def _chunk_within_budget(self, file_path: str, deadline: float, **kwargs: Any) -> List[DocumentChunk]:
        """Chunk a document before ``deadline``: on the post-conversion pool, or awaited for stub chunkers.

        A chunker with ``chunk_document_sync`` (the pipeline's :class:`DoclingHybridChunker`)
        runs on the pool with the deadline; chunkers without it (older stubs) are awaited
        on the loop under the same timeout.
        """
        sync = getattr(self.chunker, "chunk_document_sync", None)
        if sync is not None:
            return await self._run_post_conversion(
                lambda: sync(deadline=deadline, **kwargs), deadline, file_path, "chunking"
            )
        try:
            return await asyncio.wait_for(
                self.chunker.chunk_document(**kwargs), timeout=max(0.0, deadline - time.monotonic())
            )
        except asyncio.TimeoutError as exc:
            raise ChunkingTimeoutError(
                f"chunking of {os.path.basename(file_path)} ran past the post-conversion budget "
                f"of {chunking_budget_seconds():.0f}s"
            ) from exc

    async def _embed_chunks(
        self, chunks: List[DocumentChunk], deadline: Optional[float]
    ) -> Tuple[List[DocumentChunk], List[DocumentChunk]]:
        """Embed ``chunks`` until ``deadline``; ``(embedded, not attempted)``.

        Embedders without ``embed_chunks_within`` (older stubs) embed everything.
        """
        embedded, pending, rejected = await self._embed_chunks_detailed(chunks, deadline)
        return embedded, pending + rejected

    async def _embed_chunks_detailed(
        self, chunks: List[DocumentChunk], deadline: Optional[float]
    ) -> Tuple[List[DocumentChunk], List[DocumentChunk], List[DocumentChunk]]:
        """Embed ``chunks`` until ``deadline``; ``(embedded, not attempted, rejected)``.

        The embedder drops a chunk the server rejects (it retries a failed batch chunk by
        chunk). Those chunks come back as ``rejected`` so the caller keeps them for the
        embedding backlog instead of storing a document that silently lacks part of its
        text - or, when nothing at all was embedded, fails the file.
        """
        within = getattr(self.embedder, "embed_chunks_within", None)
        if within is None:
            embedded = list(await self.embedder.embed_chunks(chunks))
            pending: List[DocumentChunk] = []
        else:
            result = await within(chunks, deadline=deadline)
            embedded, pending = list(result[0]), list(result[1])
        if len(embedded) + len(pending) >= len(chunks):
            return embedded, pending, []
        embedded_indexes = {c.index for c in embedded}
        pending_ids = {id(c) for c in pending}
        rejected = [c for c in chunks if c.index not in embedded_indexes and id(c) not in pending_ids]
        return embedded, pending, rejected

    async def _embed_backlog_chunks(
        self, document_id: str, chunks: List[DocumentChunk]
    ) -> Tuple[int, List[DocumentChunk]]:
        """One embedding-backlog pass over the pending ``chunks`` of a stored document.

        Embeds within a fresh work-derived budget, appends the embedded chunks to the
        document and updates its ``metadata.chunks_pending``.

        Args:
            document_id: The stored document.
            chunks: Its chunks not yet embedded.

        Returns:
            ``(embedded_count, still_pending)``.
        """
        budget = self._indexing_budget(chunks)
        embedded, pending = await self._embed_chunks(chunks, budget.deadline)
        await self._append_chunks_to_document(document_id, embedded, remaining=len(pending))
        return len(embedded), pending

    async def _get_existing_sources(self) -> set:
        """
        Get set of already-ingested document sources from MongoDB.
        
        Returns:
            Set of source paths that are already in the database
        """
        documents_collection = self.db[
            self.settings.mongodb_collection_documents
        ]

        # Get all existing sources; a partially embedded document is not "ingested" (F44)
        cursor = documents_collection.find(complete_documents_filter(), {"source": 1})
        existing = set()
        async for doc in cursor:
            if "source" in doc:
                existing.add(doc["source"])

        return existing

    async def _get_existing_hashes(self) -> Dict[str, str]:
        """
        Get mapping of content hashes to document sources from MongoDB.
        
        Used for content-based deduplication to detect identical files
        at different paths.
        
        Returns:
            Dict mapping content_hash to source path
        """
        documents_collection = self.db[
            self.settings.mongodb_collection_documents
        ]
        
        # Get all existing content hashes; a partially embedded document is not "ingested" (F44)
        cursor = documents_collection.find(
            {"content_hash": {"$exists": True, "$ne": None}, **complete_documents_filter()},
            {"content_hash": 1, "source": 1}
        )
        existing = {}
        async for doc in cursor:
            if doc.get("content_hash"):
                existing[doc["content_hash"]] = doc.get("source", "unknown")
        
        return existing

    async def ingest_documents(
        self,
        progress_callback: Optional[callable] = None,
        incremental: bool = True,
        max_concurrent_files: int = 1,
        job_id: Optional[str] = None,
        pause_checkpoint: Optional[Callable[[], Awaitable[None]]] = None,
        thread_pool_workers: Optional[int] = None,
        process_isolation: Optional[bool] = None,
        stats_callback: Optional[Callable[[Dict[str, int]], None]] = None,
        retry_failed_types: Optional[frozenset] = None,
        queue_callback: Optional[Callable[[List[str]], None]] = None,
        slot_limit: Optional[Callable[[], int]] = None,
        media_config: Optional[Dict[str, Any]] = None,
        media_only: bool = False,
        image_policy: Optional[Dict[str, Any]] = None,
    ) -> List[IngestionResult]:
        """Ingest all documents; see :meth:`_ingest_documents_impl` for the arguments.

        Binds ``job_id`` for :mod:`src.ingestion.telemetry_hooks`, so every per-file event of
        this run (including concurrent file tasks) carries it.
        """
        token = telemetry_hooks.bind_job(job_id) if job_id is not None else None
        try:
            return await self._ingest_documents_impl(
                progress_callback=progress_callback,
                incremental=incremental,
                max_concurrent_files=max_concurrent_files,
                job_id=job_id,
                pause_checkpoint=pause_checkpoint,
                thread_pool_workers=thread_pool_workers,
                process_isolation=process_isolation,
                stats_callback=stats_callback,
                retry_failed_types=retry_failed_types,
                queue_callback=queue_callback,
                slot_limit=slot_limit,
                media_config=media_config,
                media_only=media_only,
                image_policy=image_policy,
            )
        finally:
            if token is not None:
                telemetry_hooks.reset_job(token)

    async def _ingest_documents_impl(
        self,
        progress_callback: Optional[callable] = None,
        incremental: bool = True,
        max_concurrent_files: int = 1,
        job_id: Optional[str] = None,
        pause_checkpoint: Optional[Callable[[], Awaitable[None]]] = None,
        thread_pool_workers: Optional[int] = None,
        process_isolation: Optional[bool] = None,
        stats_callback: Optional[Callable[[Dict[str, int]], None]] = None,
        retry_failed_types: Optional[frozenset] = None,
        queue_callback: Optional[Callable[[List[str]], None]] = None,
        slot_limit: Optional[Callable[[], int]] = None,
        media_config: Optional[Dict[str, Any]] = None,
        media_only: bool = False,
        image_policy: Optional[Dict[str, Any]] = None,
    ) -> List[IngestionResult]:
        """
        Ingest all documents from the documents folder.

        Args:
            media_config: The performance config's ``media`` section (how audio/video files
                are transcribed: transcriptions at once, threads, device, model, language,
                ``defer``); :func:`resolve_media_config` fills the rest from INGEST_MEDIA_*
                and the settings.
            media_only: A media run (``retry_media``): only audio/video files are
                processed, and they are transcribed even when the media config defers them.
            image_policy: The performance config's ``images`` section (``min_pixels``,
                ``min_bytes``: raster images below either are recorded as ``tiny_image``
                without a conversion); :func:`resolve_image_policy` fills the rest from
                INGEST_IMAGE_* and the settings.
            retry_failed_types: Error types the job asks to retry (:func:`retry_error_types`).
                In incremental mode with a ``job_id``, files the same job already recorded in
                ``failed_documents`` are skipped unless their error type is listed here (F23).
            queue_callback: Called once with the final list of files this run will process
                (after the incremental and failed-file filters), e.g. for the per-extension ETA.
            slot_limit: Returns how many of the ``max_concurrent_files`` slots the concurrent
                loop may use right now (the load profile's ``ConcurrencyController.current``,
                ``backend/services/ingestion_schedule.py``); read before every file. The pool
                and the worker processes stay sized for ``max_concurrent_files``.
            progress_callback: Optional callback for progress updates
            incremental: If True, skip already-ingested files (default: True)
            max_concurrent_files: Number of files to process concurrently (default: 1)
            job_id: Optional job ID to link stats to
            pause_checkpoint: Optional coroutine function awaited before each file
                starts. It may block to pause the run between files, or raise
                ``asyncio.CancelledError`` to abort it. The synchronous
                ``progress_callback`` cannot do either without blocking the event loop.
            thread_pool_workers: Size of the shared thread pool for this run (the
                performance config's ``thread_pool_workers``); ``INGEST_THREAD_POOL_WORKERS``
                or 4 when omitted, and never below ``max_concurrent_files``.
            process_isolation: Convert in killable worker processes (the performance
                config's ``process_isolation_enabled``); :func:`process_isolation_enabled`
                resolves the environment/settings default when omitted. Only the concurrent
                loop (``max_concurrent_files > 1``) has per-file timeouts and uses it.
            stats_callback: Called after every flush of per-file stats with the cumulative
                counts written so far (see :class:`IngestionStatsRecorder`); the API and the
                worker update the job's status counters from it.

        Returns:
            List of ingestion results
        """
        if not self._initialized:
            await self.initialize()

        # Size the shared pool for this run: conversions, hashing and discovery run on it
        self.configure_executor(resolve_thread_pool_workers(thread_pool_workers, max_concurrent_files))

        # How this run transcribes audio/video; the readers (pool threads, worker processes)
        # read the module-level config, the loop reads the attribute
        self.media_config = resolve_media_config(media_config)
        update_media_config(**asdict(self.media_config))
        # Which raster images are skipped unconverted (both loops read the attribute)
        self.image_policy = resolve_image_policy(image_policy)
        if self.image_policy.active:
            logger.info(f"Tiny-image policy: {self.image_policy.describe()} (recorded as {TINY_IMAGE})")
        # Media files are deferred to a media run unless this is one or the job retries them
        defer_media = (
            self.media_config.defer and not media_only
            and MEDIA_DEFERRED not in (retry_failed_types or frozenset())
        )

        # Clean existing data if requested
        if self.clean_before_ingest:
            await self._clean_databases()
            existing_sources = set()  # Nothing exists after cleaning
            existing_hashes = {}  # No hashes after cleaning
        elif incremental:
            # Yield to event loop before potentially slow DB query
            await asyncio.sleep(0)
            # Get existing sources for incremental mode
            existing_sources = await self._get_existing_sources()
            logger.info(f"Found {len(existing_sources)} already-ingested documents")
            # Get existing hashes for content-based deduplication
            existing_hashes = await self._get_existing_hashes()
            logger.info(f"Found {len(existing_hashes)} content hashes for deduplication")
            # Yield again after DB query
            await asyncio.sleep(0)
        else:
            existing_sources = set()
            existing_hashes = {}

        # Find all supported document files - run in thread pool to avoid blocking
        # glob.glob with recursive=True can be slow on large directory structures
        loop = asyncio.get_running_loop()
        document_files = await loop.run_in_executor(
            self.get_executor(),
            self._find_document_files
        )

        if not document_files:
            logger.warning(
                f"No supported document files found in {self.documents_folders}"
            )
            return []

        logger.info(f"Found {len(document_files)} document files to process")

        if media_only:
            before = len(document_files)
            document_files = [f for f in document_files if is_media_file(f)]
            logger.info(f"Media run: {len(document_files)} audio/video file(s) of {before}")

        # Filter out already-ingested files in incremental mode
        if incremental and existing_sources:
            original_count = len(document_files)
            document_files_to_process = []
            
            for file_path in document_files:
                # Calculate the source path as stored in DB
                document_source = os.path.basename(file_path)
                for folder in self.documents_folders:
                    if os.path.abspath(file_path).startswith(os.path.abspath(folder)):
                        document_source = os.path.relpath(file_path, folder)
                        break
                
                if document_source not in existing_sources:
                    document_files_to_process.append(file_path)
            
            skipped_count = original_count - len(document_files_to_process)
            if skipped_count > 0:
                logger.info(
                    f"Incremental mode: Skipping {skipped_count} already-ingested files"
                )
            document_files = document_files_to_process

        # A resumed job does not redo the failures it already recorded (F23)
        if incremental and job_id and document_files:
            skip_failed = await failed_paths_of_job(self.db, job_id, retry_failed_types or frozenset())
            if skip_failed:
                before = len(document_files)
                document_files = [f for f in document_files if f not in skip_failed]
                if before > len(document_files):
                    logger.info(
                        f"Skipping {before - len(document_files)} file(s) that already failed in job "
                        f"{job_id} (use the retry options to process them again)"
                    )

        if queue_callback is not None:
            try:
                queue_callback(list(document_files))
            except Exception as exc:  # noqa: BLE001 - a display hook must not stop the run
                logger.warning(f"queue_callback failed: {exc}")

        if not document_files:
            logger.info("No new documents to ingest")
            return []

        logger.info(f"Processing {len(document_files)} new documents")

        results = []
        duplicates_skipped = 0
        
        # Use concurrent processing if max_concurrent_files > 1
        if max_concurrent_files > 1:
            # Killable conversions (process isolation) for the loop with per-file timeouts
            use_processes = process_isolation_enabled(process_isolation)
            if use_processes:
                # Media files get their own workers (model cached per worker) unless deferred
                media_workers = 0
                if not defer_media and any(is_media_file(f) for f in document_files):
                    media_workers = min(int(self.media_config.max_concurrent), max_concurrent_files)
                self._start_conversion_pool(max_concurrent_files, media_workers=media_workers)
            try:
                results, duplicates_skipped = await self._ingest_documents_concurrent(
                    document_files=document_files,
                    existing_hashes=existing_hashes,
                    incremental=incremental,
                    max_concurrent=max_concurrent_files,
                    progress_callback=progress_callback,
                    job_id=job_id,
                    pause_checkpoint=pause_checkpoint,
                    stats_callback=stats_callback,
                    slot_limit=slot_limit,
                    defer_media=defer_media,
                )
            finally:
                if use_processes:
                    await self._stop_conversion_pool()
        else:
            # Sequential processing (original behavior)
            results, duplicates_skipped = await self._ingest_documents_sequential(
                document_files=document_files,
                existing_hashes=existing_hashes,
                incremental=incremental,
                progress_callback=progress_callback,
                pause_checkpoint=pause_checkpoint,
                defer_media=defer_media,
            )

        # Log summary
        total_chunks = sum(r.chunks_created for r in results)
        total_errors = sum(1 for r in results if r.errors and "Duplicate of:" not in r.errors[0])

        logger.info(
            f"Ingestion complete: {len(results)} documents, "
            f"{total_chunks} chunks, {total_errors} errors, "
            f"{duplicates_skipped} duplicates skipped"
        )

        return results
    
    async def _ingest_documents_sequential(
        self,
        document_files: List[str],
        existing_hashes: Dict[str, str],
        incremental: bool,
        progress_callback: Optional[callable] = None,
        pause_checkpoint: Optional[Callable[[], Awaitable[None]]] = None,
        defer_media: bool = False,
    ) -> Tuple[List[IngestionResult], int]:
        """
        Process documents sequentially (original behavior).

        Args:
            document_files: List of file paths to process
            existing_hashes: Dict of content hashes to source paths
            incremental: Whether to skip duplicates
            progress_callback: Optional progress callback
            pause_checkpoint: Optional coroutine function awaited before each file
            defer_media: Skip audio/video files (left to a media run, ``retry_media``)

        Returns:
            Tuple of (results list, duplicates skipped count)
        """
        results = []
        duplicates_skipped = 0

        for i, file_path in enumerate(document_files):
            # Pause point between files: blocks while the caller holds the run paused
            if pause_checkpoint:
                await pause_checkpoint()

            # Give API requests priority - small delay between documents
            await asyncio.sleep(0.05)
            
            # Call progress callback BEFORE processing
            if progress_callback:
                progress_callback(i, len(document_files), file_path)

            if defer_media and is_media_file(file_path):
                logger.info(f"Deferring media file to a media run (media.defer): {file_path}")
                results.append(IngestionResult(
                    document_id="", title=os.path.basename(file_path), chunks_created=0,
                    processing_time_ms=0, errors=["Deferred to a media run (retry_media)"],
                ))
                if progress_callback:
                    progress_callback(i + 1, len(document_files), file_path, 0)
                continue

            loop = asyncio.get_running_loop()
            # Raster images below the run's ImagePolicy minimum: skipped unconverted (no stats
            # recorder on this path, so the file is attempted again by the next run)
            if self.image_policy.active and is_raster_image_file(file_path):
                tiny_reason = await loop.run_in_executor(
                    self.get_executor(), tiny_image_reason, file_path, get_file_size_safe(file_path), self.image_policy
                )
                if tiny_reason:
                    logger.info(f"Skipping tiny image ({tiny_reason}): {file_path}")
                    results.append(IngestionResult(
                        document_id="", title=os.path.basename(file_path), chunks_created=0,
                        processing_time_ms=0, errors=[f"{TINY_IMAGE_RESULT_PREFIX} ({tiny_reason})"],
                    ))
                    if progress_callback:
                        progress_callback(i + 1, len(document_files), file_path, 0)
                    continue

            try:
                # Compute file hash for content-based deduplication
                content_hash = await loop.run_in_executor(
                    self.get_executor(),
                    compute_file_hash,
                    file_path
                )
                
                # Check if this content already exists
                if incremental and content_hash in existing_hashes:
                    original_source = existing_hashes[content_hash]
                    logger.info(
                        f"Skipping duplicate content: {file_path} "
                        f"(identical to: {original_source})"
                    )
                    duplicates_skipped += 1
                    results.append(IngestionResult(
                        document_id="",
                        title=os.path.basename(file_path),
                        chunks_created=0,
                        processing_time_ms=0,
                        errors=[f"Duplicate of: {original_source}"]
                    ))
                    if progress_callback:
                        progress_callback(i + 1, len(document_files), file_path, 0)
                    continue
                
                logger.info(
                    f"Processing file {i+1}/{len(document_files)} "
                    f"({progress_percent_label(i + 1, len(document_files))}): {file_path}"
                )
                
                result = await self._ingest_single_document(file_path, content_hash)
                results.append(result)
                
                # Add hash to catch duplicates within same batch
                if content_hash and result.document_id:
                    existing_hashes[content_hash] = os.path.basename(file_path)
                
                # Progress callback AFTER processing
                if progress_callback:
                    progress_callback(
                        i + 1, 
                        len(document_files), 
                        file_path,
                        result.chunks_created if result else 0
                    )
                    
            except Exception as e:
                logger.exception(f"Failed to process {file_path}: {e}")
                results.append(IngestionResult(
                    document_id="",
                    title=os.path.basename(file_path),
                    chunks_created=0,
                    processing_time_ms=0,
                    errors=[str(e)]
                ))
                if progress_callback:
                    progress_callback(i + 1, len(document_files), file_path, 0)
        
        return results, duplicates_skipped
    
    async def _ingest_documents_concurrent(
        self,
        document_files: List[str],
        existing_hashes: Dict[str, str],
        incremental: bool,
        max_concurrent: int,
        progress_callback: Optional[callable] = None,
        job_id: Optional[str] = None,
        pause_checkpoint: Optional[Callable[[], Awaitable[None]]] = None,
        stats_callback: Optional[Callable[[Dict[str, int]], None]] = None,
        slot_limit: Optional[Callable[[], int]] = None,
        defer_media: bool = False,
    ) -> Tuple[List[IngestionResult], int]:
        """
        Process documents concurrently using a semaphore with timeout and failure tracking.

        Audio/video files (:func:`is_media_file`) take one of the media config's
        ``max_concurrent`` media slots before a file slot, so transcriptions never occupy
        every slot, and their budget is :func:`media_budget_seconds` (duration based). With
        ``defer_media`` they are recorded as ``media_deferred`` for a later media run instead.

        Each file takes one of ``max_concurrent`` slots. Its conversion budget
        (:func:`calculate_file_timeout`, scaled by :func:`conversion_budget_factor` for the CPU
        share of one conversion at this concurrency) starts when its conversion actually starts,
        not when it was queued, and stops when the conversion returns. On a timeout the
        conversion is stopped: with process isolation the worker process is killed; on the
        thread pool the thread cannot be interrupted, so the slot stays reserved until it ends
        and the pool never runs more conversions than there are slots (F1 of
        ``docs/system-validation/INGESTION_PROMPT_TEST_LOG_2026-10-24.md``). The timeout is
        recorded at once (``retry_count`` 0) and every later attempt replaces that record (F43);
        timed-out files are retried in later rounds with a larger budget (``max_retries``), the
        last retry of a PDF without the table-structure stage (:func:`retry_conversion_options`).

        Chunking, embedding and storing have their own budget, derived from the amount of work
        and the embedder's recent throughput (:func:`indexing_budget`). When it runs out the
        document is stored with the chunks embedded so far, recorded as ``partial`` with the
        number of chunks pending, and the rest is embedded after the round from the run's
        embedding backlog (F44) instead of the file being reconverted.

        Per-file stats go to ``ingestion_stats`` / ``failed_documents`` in batches while the run
        is going (:class:`IngestionStatsRecorder`, :func:`stats_flush_config`), not only at the
        end (F2). The hash of every stored file is added to ``existing_hashes``; a copy of a file
        that is still in flight is deferred until that file's outcome is known and then skipped
        as a duplicate (F4).

        Args:
            document_files: List of file paths to process
            existing_hashes: Dict of content hashes to source paths; the hashes of files stored
                during this run are added to it
            incremental: Whether to skip duplicates
            max_concurrent: Maximum concurrent files to process (the run's slot count)
            slot_limit: Returns how many of those slots to use right now (the load
                profile's ``ConcurrencyController.current``); read before every file by
                :class:`SlotLimiter`. None uses every slot.
            progress_callback: Optional progress callback
            job_id: Optional job ID to link stats to
            pause_checkpoint: Optional coroutine function awaited before each file
            stats_callback: Called after every stats flush with the cumulative counts of the
                stats written so far (``timeout``, ``no_chunks``, ``error``, ``image_only_pdf``,
                ``duplicate``, ``success``, ``written``)

        Returns:
            Tuple of (results list, duplicates skipped count)

        Raises:
            asyncio.CancelledError: A file task was cancelled by a stop/shutdown check. Files
                already in progress finish first; stats of processed files are still saved.
        """
        slots = SlotLimiter(max_concurrent, slot_limit)
        results: List[IngestionResult] = []
        duplicates_skipped = 0
        processed_count = 0
        results_lock = threading.Lock()
        loop = asyncio.get_running_loop()

        total_files = len(document_files)
        profile_key = os.getenv("PROFILE", "default")
        timeout_cfg = get_timeout_config()
        # Resolved once per run; scans are OCRed unless INGEST_SKIP_IMAGE_ONLY_PDF is set
        skip_image_only_pdfs = skip_image_only_pdf_enabled()
        # Media slots: transcriptions at once (each also takes a file slot below)
        media_cfg = self.media_config
        # Raster images below these minimums are recorded as tiny_image, not converted
        image_policy = self.image_policy
        media_slots = asyncio.Semaphore(max(1, int(media_cfg.max_concurrent)))
        media_files = sum(1 for f in document_files if is_media_file(f))
        if media_files:
            logger.info(
                f"{media_files} audio/video file(s): "
                + ("deferred to a media run (retry_media)" if defer_media else f"transcription {media_cfg.describe()}")
            )
        pool = self._conversion_pool
        # Budget scaling for the CPU share of one conversion: worker processes share the cores
        # among themselves, pool threads according to the pool size in force
        threads_per_conversion = docling_num_threads(max_concurrent) if pool is not None else docling_num_threads()
        budget_factor = conversion_budget_factor(max_concurrent, threads_per_conversion)
        if budget_factor > 1.0:
            logger.info(
                f"Per-file budgets x{budget_factor:.1f}: {max_concurrent} conversions at once with "
                f"{threads_per_conversion} CPU thread(s) each"
            )

        flush_files, flush_seconds = stats_flush_config()
        recorder = IngestionStatsRecorder(
            self._save_ingestion_stats,
            flush_every_files=flush_files,
            flush_every_seconds=flush_seconds,
            on_flush=stats_callback,
        )

        # Timed-out files waiting for a retry round:
        # (index, file_path, content_hash, next attempt, the timeout record of the last attempt)
        timed_out_files: List[Tuple[int, str, Optional[str], int, IngestionFileStats]] = []
        # Documents stored with part of their chunks; the rest is embedded after the round (F44)
        embedding_backlog: List[EmbeddingBacklogEntry] = []
        embed_floor_seconds = self._embedding_budget_config().floor_seconds
        # Content hash of every file being processed right now -> its path (same-run copies, F4)
        in_flight_hashes: Dict[str, str] = {}
        # Copies of a file in flight, processed once its outcome is known: (index, path, hash)
        deferred_copies: List[Tuple[int, str, str]] = []
        # Thread-pool conversions still running after their timeout; each keeps its slot, and a
        # retry of the same file waits for it (retrying alongside it would only double its load)
        orphan_threads: Set[concurrent.futures.Future] = set()
        orphan_by_file: Dict[str, concurrent.futures.Future] = {}

        async def process_file_with_retry(
            index: int,
            file_path: str,
            retry_attempt: int = 0,
            prev_content_hash: Optional[str] = None,
            prev_stat: Optional[IngestionFileStats] = None,
        ) -> None:
            """Process a file once; timed-out and deferred files are queued for a later round.

            ``prev_stat`` is the timeout record of the previous attempt of this file: the
            records of this attempt replace it (same ``record_id``) instead of adding rows.
            """
            nonlocal duplicates_skipped, processed_count

            # A transcription waits for a media slot first, holding no file slot meanwhile
            kind = media_kind(file_path)
            media_slot_held = False
            if kind and not defer_media:
                await media_slots.acquire()
                media_slot_held = True
            try:
                await slots.acquire()
            except BaseException:
                if media_slot_held:
                    media_slots.release()
                raise
            release_slot = True
            claimed_hash: Optional[str] = None
            handle: Optional[ConversionHandle] = None
            try:
                # Pause point after taking a slot: every file task is created up front,
                # so a check before the semaphore would let queued tasks slip past a pause
                if pause_checkpoint:
                    await pause_checkpoint()

                file_start_time = datetime.now()
                file_size = get_file_size_safe(file_path)
                file_modified_at = get_file_modified_time_safe(file_path)
                # Adaptive budget: file size and type, retry round, CPU share at this concurrency;
                # a media file's budget follows its duration (its threads and device are its own)
                if kind:
                    media_duration = await loop.run_in_executor(
                        self.get_executor(), media_duration_seconds, file_path
                    )
                    timeout_seconds = media_budget_seconds(file_path, file_size, media_cfg, media_duration)
                    if retry_attempt > 0:
                        timeout_seconds *= timeout_cfg.retry_timeout_multiplier ** retry_attempt
                else:
                    timeout_seconds = calculate_file_timeout(
                        file_size,
                        file_path=file_path,
                        retry_attempt=retry_attempt,
                        concurrency_factor=budget_factor,
                    )

                # Initialize content_hash before try block to avoid NameError
                # in exception handlers if hash computation itself times out
                content_hash: Optional[str] = prev_content_hash or None

                def stat(**overrides: Any) -> IngestionFileStats:
                    """This file's stats record; ``overrides`` set outcome fields.

                    On a retry the record keeps the ``record_id`` of the previous attempt's
                    timeout record and names it in ``supersedes``, so the database row is
                    replaced and the counters move the file to the new outcome.
                    """
                    completed = datetime.now()
                    values: Dict[str, Any] = dict(
                        file_path=file_path,
                        file_name=os.path.basename(file_path),
                        file_size_bytes=file_size,
                        started_at=file_start_time,
                        completed_at=completed,
                        processing_time_ms=(completed - file_start_time).total_seconds() * 1000,
                        chunks_created=0,
                        success=False,
                        error_type=None,
                        error_message=None,
                        timeout_seconds=timeout_seconds,
                        profile_key=profile_key,
                        job_id=job_id,
                        content_hash=content_hash,
                        file_modified_at=file_modified_at,
                        classification="error",
                        retry_count=retry_attempt,
                    )
                    if prev_stat is not None:
                        values["record_id"] = prev_stat.record_id
                        values["supersedes"] = prev_stat.outcome
                    values.update(overrides)
                    return IngestionFileStats(**values)

                def failed_result(error: str, processing_time_ms: float) -> IngestionResult:
                    return IngestionResult(
                        document_id="",
                        title=os.path.basename(file_path),
                        chunks_created=0,
                        processing_time_ms=processing_time_ms,
                        errors=[error],
                    )

                # Progress callback before processing
                if progress_callback:
                    progress_callback(processed_count, total_files, file_path)

                if kind and defer_media:
                    # Left to a media run (performance config media.defer): recorded so the
                    # resumed job skips it and a run with retry_media picks it up
                    logger.info(f"Deferring {kind} file to a media run (media.defer): {file_path}")
                    with results_lock:
                        processed_count += 1
                        results.append(failed_result("Deferred to a media run (retry_media)", 0))
                        recorder.add(stat(
                            success=False,
                            error_type=MEDIA_DEFERRED,
                            error_message=(
                                f"Deferred: {kind} transcription is off for this run (performance config "
                                f"media.defer); start a run with retry_media to transcribe it"
                            ),
                            classification=MEDIA_DEFERRED,
                        ))
                    if progress_callback:
                        progress_callback(processed_count, total_files, file_path, 0)
                    return

                if image_policy.active and is_raster_image_file(file_path):
                    # A raster image below the policy's minimum (web-page furniture, icons,
                    # e-mail signature logos): recorded as tiny_image without a conversion,
                    # so the resumed job skips it and only retry_tiny_images picks it up
                    tiny_reason = await loop.run_in_executor(
                        self.get_executor(), tiny_image_reason, file_path, file_size, image_policy
                    )
                    if tiny_reason:
                        logger.info(f"Skipping tiny image ({tiny_reason}): {file_path}")
                        with results_lock:
                            processed_count += 1
                            results.append(failed_result(f"{TINY_IMAGE_RESULT_PREFIX} ({tiny_reason})", 0))
                            recorder.add(stat(
                                success=False,
                                error_type=TINY_IMAGE,
                                error_message=(
                                    f"Tiny image skipped unconverted: {tiny_reason} (performance config "
                                    f"images.min_pixels / images.min_bytes); a run with retry_tiny_images "
                                    f"converts it"
                                ),
                                classification=TINY_IMAGE,
                            ))
                        if progress_callback:
                            progress_callback(processed_count, total_files, file_path, 0)
                        return

                try:
                    # Compute file hash with timeout (reuse from previous attempt if retrying)
                    if not content_hash:
                        content_hash = await asyncio.wait_for(
                            loop.run_in_executor(self.get_executor(), compute_file_hash, file_path),
                            timeout=60,  # 1 minute timeout for hash computation
                        )

                    # Duplicate check (thread-safe). A copy of a file that is being processed right
                    # now is deferred until that file's outcome is known: both used to start together
                    # (identical files sort next to each other) and both were stored.
                    original_source: Optional[str] = None
                    with results_lock:
                        if incremental and content_hash in existing_hashes:
                            original_source = existing_hashes[content_hash]
                        elif incremental and content_hash in in_flight_hashes:
                            deferred_copies.append((index, file_path, content_hash))
                            logger.info(
                                f"Deferring {file_path}: identical to {in_flight_hashes[content_hash]}, "
                                f"which is being processed"
                            )
                            return
                        elif content_hash:
                            in_flight_hashes[content_hash] = file_path
                            claimed_hash = content_hash
                    if original_source is not None:
                        logger.info(f"Skipping duplicate: {file_path} (identical to: {original_source})")
                        with results_lock:
                            duplicates_skipped += 1
                            results.append(failed_result(f"Duplicate of: {original_source}", 0))
                            processed_count += 1
                            # Track stats for duplicates too
                            recorder.add(stat(
                                success=True,
                                error_type="duplicate",
                                error_message=f"Duplicate of: {original_source}",
                                classification="normal",  # Duplicates mean file was already processed
                            ))
                        if progress_callback:
                            progress_callback(processed_count, total_files, file_path, 0)
                        return

                    # Pre-check (INGEST_SKIP_IMAGE_ONLY_PDF, off by default): skip image-only
                    # PDFs for text-only profiles. Otherwise they go through Docling + OCR below,
                    # exactly like the sequential path; a blank scan ends up as no_chunks.
                    if skip_image_only_pdfs and file_path.lower().endswith('.pdf'):
                        is_image_only, check_reason = is_image_only_pdf(file_path)
                        if is_image_only:
                            logger.info(f"Skipping image-only PDF: {file_path} ({check_reason})")
                            with results_lock:
                                processed_count += 1
                                recorder.add(stat(
                                    success=True,  # Not an error, just no content
                                    error_type="image_only_pdf",
                                    error_message=check_reason,
                                    classification="image_only_pdf",
                                ))
                            if progress_callback:
                                progress_callback(processed_count, total_files, file_path, 0)
                            return

                    size_mb = file_size / (1024 * 1024)
                    options = retry_conversion_options(file_path, retry_attempt, timeout_cfg.max_retries)
                    logger.info(
                        f"Processing file ({processed_count+1}/{total_files}, "
                        f"{progress_percent_label(processed_count + 1, total_files)}): {file_path} "
                        f"({size_mb:.1f}MB, timeout={timeout_seconds:.0f}s"
                        + (f", attempt {retry_attempt + 1}" if retry_attempt else "")
                        + (f", {options.describe()}" if options is not None and options.describe() else "")
                        + ")"
                    )

                    # Convert with a budget counted from the start of the conversion to its end;
                    # chunking, embedding and storing run under the task's own work-derived budget
                    handle = ConversionHandle(options=options)
                    result = await self._run_with_budget(
                        self._ingest_single_document(file_path, content_hash),
                        handle,
                        timeout_seconds,
                        floor_seconds=embed_floor_seconds,
                    )

                    chunks_created = result.chunks_created if result else 0
                    chunks_pending = getattr(result, "chunks_pending", 0) if result else 0
                    is_no_chunks = chunks_created == 0 and chunks_pending == 0 and result and not result.document_id
                    # Pure scans are recorded as such (F9): OCRed ones carry the flag, ones
                    # whose OCR found nothing count as image_only_pdf instead of no_chunks
                    image_only: Optional[bool] = None
                    image_only_reason = ""
                    if file_path.lower().endswith('.pdf') and (is_no_chunks or result.document_id):
                        try:
                            image_only, image_only_reason = await loop.run_in_executor(
                                self.get_executor(), is_image_only_pdf, file_path
                            )
                        except Exception as exc:  # noqa: BLE001 - the stat is written either way
                            logger.debug(f"image-only check failed for {file_path}: {exc}")
                            image_only = None

                    with results_lock:
                        results.append(result)
                        if content_hash and result.document_id:
                            existing_hashes[content_hash] = os.path.basename(file_path)
                        processed_count += 1

                        # Track stats - mark as failure if no chunks created. A file the
                        # reader found no text in (a photo, an empty attachment) is an
                        # expected outcome, counted on its own and never retried
                        no_text = getattr(result, "no_text", None) if result else None
                        if is_no_chunks and image_only:
                            error_type = "image_only_pdf"
                            error_message = f"Image-only PDF: OCR found no text ({image_only_reason})"
                        elif is_no_chunks and no_text == "image":
                            error_type = IMAGE_NO_TEXT
                            error_message = "Image without text: OCR found nothing (a photo, logo or drawing)"
                        elif is_no_chunks and no_text == "empty":
                            error_type = EMPTY_FILE
                            error_message = "File without text: nothing to index"
                        elif is_no_chunks:
                            error_type = "no_chunks"
                            error_message = "No content extracted from document"
                        elif chunks_pending > 0:
                            # Stored with part of its chunks (F44); the backlog embeds the rest
                            error_type = "partial"
                            error_message = (
                                f"Embedding budget ran out: {chunks_created} of "
                                f"{chunks_created + chunks_pending} chunks stored, "
                                f"{chunks_pending} pending in the embedding backlog"
                            )
                        else:
                            error_type = None
                            error_message = None
                        file_stat = stat(
                            chunks_created=chunks_created,
                            success=not is_no_chunks or error_type in NO_TEXT_OUTCOMES,
                            error_type=error_type,
                            error_message=error_message,
                            classification=map_error_type_to_classification(error_type, chunks_created),
                            image_only_pdf=image_only,
                            chunks_pending=chunks_pending,
                            ocr_fallback=getattr(result, "ocr_fallback", None) if result else None,
                        )
                        recorder.add(file_stat)
                        if chunks_pending > 0:
                            embedding_backlog.append(EmbeddingBacklogEntry(
                                file_path=file_path,
                                document_id=result.document_id,
                                pending=list(result.pending_chunks),
                                result=result,
                                stat=file_stat,
                            ))

                    if progress_callback:
                        progress_callback(
                            processed_count,
                            total_files,
                            file_path,
                            result.chunks_created if result else 0,
                        )

                except asyncio.TimeoutError:
                    # Timeout - check if we should retry or record as failure
                    processing_time = (datetime.now() - file_start_time).total_seconds() * 1000
                    size_mb = file_size / (1024 * 1024)

                    thread_future = handle.thread_future if handle is not None else None
                    if thread_future is not None and not thread_future.done():
                        # A pool thread cannot be interrupted (process isolation would have killed
                        # the worker). Keep its slot until it ends, so the pool never runs more
                        # conversions than there are slots; the file's retry waits for a later round.
                        release_slot = False
                        orphan_threads.add(thread_future)
                        orphan_by_file[file_path] = thread_future

                        def thread_ended(done_future: concurrent.futures.Future, _path: str = file_path) -> None:
                            orphan_threads.discard(done_future)
                            if orphan_by_file.get(_path) is done_future:
                                orphan_by_file.pop(_path, None)
                            try:
                                loop.call_soon_threadsafe(slots.release)
                            except RuntimeError:  # loop closed: no slot left to free
                                pass

                        thread_future.add_done_callback(thread_ended)
                        logger.warning(
                            f"Conversion thread of {file_path} keeps running after its "
                            f"{timeout_seconds:.0f}s budget; its slot stays reserved until it ends "
                            f"({len(orphan_threads)} such thread(s)). Process isolation stops them instead."
                        )

                    # Check if we should retry
                    if retry_attempt < timeout_cfg.max_retries:
                        next_timeout = calculate_file_timeout(
                            file_size,
                            file_path=file_path,
                            retry_attempt=retry_attempt + 1,
                            concurrency_factor=budget_factor,
                        )
                        next_options = retry_conversion_options(file_path, retry_attempt + 1, timeout_cfg.max_retries)
                        next_describe = next_options.describe() if next_options is not None else ""
                        logger.warning(
                            f"TIMEOUT (attempt {retry_attempt + 1}/{timeout_cfg.max_retries + 1}) "
                            f"converting {file_path}: {timeout_seconds:.0f}s elapsed. "
                            f"Will retry with {next_timeout:.0f}s timeout"
                            + (f" ({next_describe})" if next_describe else "")
                            + "."
                        )
                        # Record the timeout now (F43), so the counters and failed_documents see
                        # it; the retry's record replaces this one. Queue for retry with increased
                        # timeout; not counted as processed yet
                        with results_lock:
                            attempt_stat = stat(
                                processing_time_ms=processing_time,
                                error_type="timeout",
                                error_message=(
                                    f"Conversion timeout after {timeout_seconds:.0f}s "
                                    f"(attempt {retry_attempt + 1}/{timeout_cfg.max_retries + 1}, "
                                    f"file size: {size_mb:.1f}MB); retry queued with {next_timeout:.0f}s"
                                    + (f", {next_describe}" if next_describe else "")
                                ),
                                classification="timeout",
                                retry_pending=True,
                            )
                            recorder.add(attempt_stat)
                            timed_out_files.append((index, file_path, content_hash, retry_attempt + 1, attempt_stat))
                        return

                    # Max retries exceeded - record as final failure
                    error_msg = (
                        f"Conversion timeout after {timeout_seconds:.0f}s "
                        f"(file size: {size_mb:.1f}MB, retries exhausted: {retry_attempt + 1}/{timeout_cfg.max_retries + 1})"
                    )
                    logger.error(f"TIMEOUT (final) converting {file_path}: {error_msg}")

                    with results_lock:
                        results.append(failed_result(error_msg, processing_time))
                        processed_count += 1
                        # Track timeout stats
                        recorder.add(stat(
                            processing_time_ms=processing_time,
                            error_type="timeout",
                            error_message=error_msg,
                            classification="timeout",
                        ))

                    if progress_callback:
                        progress_callback(processed_count, total_files, file_path, 0)

                except ChunkingTimeoutError as e:
                    # OCR repair or chunking ran past the post-conversion budget: a timeout
                    # (failed_documents, retried on resume with retry_timeouts), not retried
                    # here since the conversion succeeded and the chunker is deterministic
                    processing_time = (datetime.now() - file_start_time).total_seconds() * 1000
                    error_msg = str(e)
                    logger.error(f"TIMEOUT after the conversion of {file_path}: {error_msg}")

                    with results_lock:
                        results.append(failed_result(error_msg, processing_time))
                        processed_count += 1
                        recorder.add(stat(
                            processing_time_ms=processing_time,
                            error_type="timeout",
                            error_message=error_msg[:500],
                            classification="timeout",
                        ))

                    if progress_callback:
                        progress_callback(processed_count, total_files, file_path, 0)

                except Exception as e:
                    # General error - log and continue with others
                    processing_time = (datetime.now() - file_start_time).total_seconds() * 1000
                    error_msg = str(e)
                    logger.exception(f"Failed to process {file_path}: {error_msg}")

                    with results_lock:
                        results.append(failed_result(error_msg, processing_time))
                        processed_count += 1
                        # Track error stats; a password-protected file is "encrypted", which
                        # no retry flag redoes (UnreadableFileError.error_type)
                        recorder.add(stat(
                            processing_time_ms=processing_time,
                            error_type=getattr(e, "error_type", None) or "error",
                            error_message=error_msg[:500],  # Truncate long error messages
                            classification="error",
                        ))

                    if progress_callback:
                        progress_callback(processed_count, total_files, file_path, 0)
            finally:
                if claimed_hash is not None:
                    with results_lock:
                        if in_flight_hashes.get(claimed_hash) == file_path:
                            del in_flight_hashes[claimed_hash]
                if release_slot:
                    slots.release()
                if media_slot_held:
                    media_slots.release()

        def raise_if_cancelled(outcomes: List[Any]) -> None:
            # gather(return_exceptions=True) keeps one failing file from ending the run, but it
            # also returns the CancelledError a stop/shutdown raises inside a file task (from
            # pause_checkpoint or progress_callback) instead of raising it. Every remaining task
            # has already ended at its next check, so re-raise to end the run as cancelled.
            for outcome in outcomes:
                if isinstance(outcome, asyncio.CancelledError):
                    raise outcome

        async def run_round(tasks: List[asyncio.Task]) -> None:
            if tasks:
                raise_if_cancelled(await asyncio.gather(*tasks, return_exceptions=True))

        async def drain_entry(entry: EmbeddingBacklogEntry, slot: asyncio.Semaphore) -> None:
            """One backlog pass over a partially embedded document."""
            async with slot:
                if pause_checkpoint:
                    await pause_checkpoint()
                entry.passes += 1
                try:
                    embedded_now, still_pending = await self._embed_backlog_chunks(entry.document_id, entry.pending)
                except Exception as exc:  # noqa: BLE001 - the document stays partial, with its record
                    logger.error(f"Embedding backlog pass failed for {entry.file_path}: {exc}")
                    embedded_now, still_pending = 0, entry.pending
                entry.pending = still_pending
                entry.embedded += embedded_now
                done = not still_pending
                give_up = not done and entry.passes >= MAX_EMBEDDING_BACKLOG_PASSES
                with results_lock:
                    entry.result.chunks_created += embedded_now
                    entry.result.chunks_pending = len(still_pending)
                    if done or give_up:
                        completed = datetime.now()
                        recorder.add(dataclasses_replace(
                            entry.stat,
                            completed_at=completed,
                            processing_time_ms=(completed - entry.stat.started_at).total_seconds() * 1000,
                            chunks_created=entry.result.chunks_created,
                            chunks_pending=len(still_pending),
                            error_type=None if done else "partial",
                            error_message=None if done else (
                                f"Embedding backlog gave up after {entry.passes} passes: "
                                f"{len(still_pending)} chunks not embedded"
                            ),
                            supersedes="partial",
                        ))
                    else:
                        embedding_backlog.append(entry)
                if done:
                    logger.info(
                        f"Embedding backlog completed {entry.file_path}: {entry.embedded} chunks appended "
                        f"in {entry.passes} pass(es)"
                    )
                elif give_up:
                    logger.error(
                        f"Embedding backlog gave up on {entry.file_path} after {entry.passes} passes: "
                        f"{len(still_pending)} chunks stay unembedded (documents.metadata.chunks_pending)"
                    )

        async def drain_embedding_backlog() -> None:
            """Embed the pending chunks of partially stored documents, after the round (F44)."""
            while True:
                with results_lock:
                    entries, embedding_backlog[:] = list(embedding_backlog), []
                if not entries:
                    return
                logger.info(
                    f"Embedding backlog: {len(entries)} partially embedded document(s), "
                    f"{sum(len(e.pending) for e in entries)} chunks to embed"
                )
                slot = asyncio.Semaphore(max(1, min(4, max_concurrent)))
                await run_round([asyncio.create_task(drain_entry(entry, slot)) for entry in entries])

        flush_timer = asyncio.create_task(recorder.timer_loop())
        try:
            # First round: every file once
            await run_round([
                asyncio.create_task(process_file_with_retry(i, file_path, retry_attempt=0))
                for i, file_path in enumerate(document_files)
            ])
            await drain_embedding_backlog()

            # Later rounds: copies deferred behind a file in flight (first attempts), then timed-out
            # files (next attempt, larger budget). Every round settles at least one copy per hash
            # and retries are bounded by max_retries, so the loop ends.
            retry_round = 0
            while True:
                with results_lock:
                    copies, deferred_copies[:] = list(deferred_copies), []
                    retries, timed_out_files[:] = list(timed_out_files), []
                if not copies and not retries:
                    break
                if copies:
                    logger.info(f"Processing {len(copies)} deferred copies of files converted in this run")
                    await run_round([
                        asyncio.create_task(process_file_with_retry(idx, fpath, retry_attempt=0, prev_content_hash=chash))
                        for idx, fpath, chash in copies
                    ])
                if retries:
                    retry_round += 1
                    still_running = [
                        orphan_by_file[fpath] for _, fpath, _, _, _ in retries
                        if fpath in orphan_by_file and not orphan_by_file[fpath].done()
                    ]
                    if still_running:
                        logger.info(
                            f"Waiting for {len(still_running)} conversion thread(s) of timed-out files to end "
                            f"before retrying them"
                        )
                        await asyncio.gather(
                            *(asyncio.wrap_future(f) for f in still_running), return_exceptions=True
                        )
                    logger.info(
                        f"Retry round {retry_round}/{timeout_cfg.max_retries}: "
                        f"Processing {len(retries)} timed-out files with increased timeout"
                    )
                    await run_round([
                        asyncio.create_task(
                            process_file_with_retry(
                                idx, fpath, retry_attempt=attempt, prev_content_hash=chash, prev_stat=last_stat
                            )
                        )
                        for idx, fpath, chash, attempt, last_stat in retries
                    ])
                await drain_embedding_backlog()

            # Log retry summary
            if timeout_cfg.max_retries > 0:
                timeout_failures = recorder.counts.get("timeout", 0)
                if timeout_failures > 0:
                    logger.warning(
                        f"Retry summary: {timeout_failures} files still timed out after "
                        f"{timeout_cfg.max_retries} retries"
                    )
            if orphan_threads:
                logger.warning(
                    f"{len(orphan_threads)} conversion thread(s) of timed-out files are still running "
                    f"after the run; they end on their own (process isolation would have stopped them)"
                )
        finally:
            if embedding_backlog:
                logger.warning(
                    f"{len(embedding_backlog)} partially embedded document(s) with "
                    f"{sum(len(e.pending) for e in embedding_backlog)} pending chunks were left when the run "
                    f"ended (documents.metadata.chunks_pending marks them)"
                )
            # Save stats to database - also when the run is stopped, for the files already processed
            flush_timer.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await flush_timer
            await recorder.flush()
            if recorder.pending:
                logger.error(f"{recorder.pending} file stats of this run could not be written to the database")

        return results, duplicates_skipped

    async def _save_ingestion_stats(self, file_stats: List[IngestionFileStats]) -> bool:
        """Write a batch of per-file stats to ``ingestion_stats`` and its failures to ``failed_documents``.

        Called by :class:`IngestionStatsRecorder` during and at the end of a concurrent run.

        Args:
            file_stats: The batch.

        Returns:
            True when the stats were written (or there was nothing to write, or no database);
            False when the ``ingestion_stats`` write failed, so the recorder keeps the batch
            for its next flush.
        """
        if self.db is None or not file_stats:
            return True

        try:
            # Save all stats to ingestion_stats collection: new records are inserted, the record
            # of a later attempt (or of the backlog finishing a partial document) replaces the
            # earlier row of the same file (same _id), so a file keeps one row (F43)
            stats_collection = self.db["ingestion_stats"]
            new_docs = [stat.to_dict() for stat in file_stats if stat.supersedes is None]
            if new_docs:
                await stats_collection.insert_many(new_docs)
            for stat in file_stats:
                if stat.supersedes is not None:
                    await stats_collection.replace_one({"_id": stat.record_id}, stat.to_dict(), upsert=True)
        except Exception as e:
            logger.error(f"Failed to save ingestion stats: {e}")
            return False

        try:
            failed_collection = self.db["failed_documents"]
            recorded = 0
            # In recording order, so the retry of a file whose first timeout is in the same
            # batch finds the row it updates (the first attempt's row is written first)
            for stat in file_stats:
                open_timeout: Dict[str, Any] = {"file_path": stat.file_path, "error_type": "timeout", "resolved": False}
                if stat.job_id:
                    open_timeout["job_id"] = stat.job_id
                failed_at = stat.completed_at.isoformat() if stat.completed_at else datetime.now().isoformat()

                if stat.supersedes == "timeout":
                    # A later attempt of a timed-out file updates its open timeout row: still a
                    # timeout -> retry_count and the new message; any other outcome -> resolved
                    if stat.error_type == "timeout":
                        update = {"$set": {
                            "retry_count": stat.retry_count,
                            "error_message": stat.error_message,
                            "timeout_seconds": stat.timeout_seconds,
                            "processing_time_ms": stat.processing_time_ms,
                            "failed_at": failed_at,
                            "retry_pending": stat.retry_pending,
                        }}
                    else:
                        update = {"$set": {
                            "retry_count": stat.retry_count,
                            "resolved": True,
                            "resolved_at": failed_at,
                            "resolution": f"retry {stat.retry_count} ended as {stat.outcome}",
                            "retry_pending": False,
                        }}
                    await failed_collection.update_one(open_timeout, update)
                    if stat.success or stat.error_type == "timeout":
                        continue
                    # A retry that failed in a new way gets a row of its own below

                if stat.success:
                    continue
                doc = {
                    "file_path": stat.file_path,
                    "file_name": stat.file_name,
                    "file_size_bytes": stat.file_size_bytes,
                    "error_type": stat.error_type,
                    "error_message": stat.error_message,
                    "timeout_seconds": stat.timeout_seconds,
                    "processing_time_ms": stat.processing_time_ms,
                    "failed_at": failed_at,
                    "profile_key": stat.profile_key,
                    "resolved": False,
                    "retry_count": stat.retry_count,
                    "retry_pending": stat.retry_pending,
                }
                if stat.job_id:
                    doc["job_id"] = stat.job_id
                if stat.error_type == "timeout":
                    # One open timeout row per (job, file): a resumed run's new first attempt
                    # merges into the row its earlier run left pending instead of adding one
                    await failed_collection.update_one(open_timeout, {"$set": doc}, upsert=True)
                else:
                    # One open row per (file, error type): a retry that fails the same way
                    # updates it (and moves it to the current job) instead of adding a row
                    await failed_collection.update_one(
                        {"file_path": stat.file_path, "error_type": stat.error_type, "resolved": {"$ne": True}},
                        {"$set": doc, "$inc": {"attempts": 1}},
                        upsert=True,
                    )
                # The file's open rows of other types describe earlier attempts: a no_chunks
                # row left open next to the image_only_pdf row its retry wrote kept the file
                # out of the next retry run (2026-11-19, 55 files). The newest record is the
                # outcome of the last attempt; the older ones are closed with that outcome.
                await failed_collection.update_many(
                    {"file_path": stat.file_path, "error_type": {"$ne": stat.error_type}, "resolved": {"$ne": True}},
                    {"$set": {"resolved": True, "resolved_at": failed_at,
                              "resolution": f"a later attempt ended as {stat.error_type}", "retry_pending": False}},
                )
                recorded += 1
            # A file that is in the index now (stored, or a copy of a stored file) has no open
            # failure any more, whichever run or error type recorded it. Until 2026-11-11 only
            # a retry inside the same run resolved a timeout row: 136 of the 155 open timeout
            # records of one corpus belonged to files a later run had indexed
            # (docs/27-POST_INGESTION_VALIDATION.md).
            succeeded = sorted({
                stat.file_path for stat in file_stats
                if stat.success and stat.file_path and stat.error_type not in NO_TEXT_OUTCOMES
            })
            if succeeded:
                await failed_collection.update_many(
                    {"file_path": {"$in": succeeded}, "resolved": {"$ne": True}},
                    {"$set": {"resolved": True, "resolved_at": datetime.now().isoformat(),
                              "resolution": "a later attempt indexed the file", "retry_pending": False}},
                )
            # A file read again and found to hold no text (a photo, an empty attachment) is
            # not a failure either: its open no_chunks rows (a retry_no_chunks run, or the
            # rows the placeholder purge wrote) are closed the same way
            without_text = sorted({
                stat.file_path for stat in file_stats
                if stat.success and stat.file_path and stat.error_type in NO_TEXT_OUTCOMES
            })
            if without_text:
                await failed_collection.update_many(
                    {"file_path": {"$in": without_text}, "resolved": {"$ne": True}},
                    {"$set": {"resolved": True, "resolved_at": datetime.now().isoformat(),
                              "resolution": "a later attempt found no text in the file", "retry_pending": False}},
                )
            if recorded:
                logger.warning(f"Recorded {recorded} failed documents to database")
        except Exception as e:
            # The stats are in; do not write them twice for the sake of the failure list
            logger.error(f"Failed to record failed documents: {e}")
        return True


async def main() -> None:
    """Main function for running ingestion."""
    parser = argparse.ArgumentParser(
        description="Ingest documents into MongoDB vector database"
    )
    parser.add_argument(
        "--documents", "-d",
        default=None,
        help="Documents folder path (overrides profile setting)"
    )
    parser.add_argument(
        "--profile", "-p",
        default=None,
        help="Profile to use for ingestion"
    )
    parser.add_argument(
        "--no-profile",
        action="store_true",
        help="Don't use profile settings, use defaults"
    )
    parser.add_argument(
        "--no-clean",
        action="store_true",
        help="Skip cleaning existing data before ingestion (enables incremental mode)"
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Force full re-ingestion, don't skip existing files"
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=1000,
        help="Chunk size for splitting documents"
    )
    parser.add_argument(
        "--chunk-overlap",
        type=int,
        default=200,
        help="Chunk overlap size"
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=512,
        help="Maximum tokens per chunk for embeddings"
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable verbose logging"
    )

    args = parser.parse_args()

    # Configure logging
    log_level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )

    # Switch profile if specified
    if args.profile:
        profile_manager = get_profile_manager()
        if not profile_manager.switch_profile(args.profile):
            print(f"Error: Profile '{args.profile}' not found")
            print(f"Available profiles: {list(profile_manager.list_profiles().keys())}")
            return
        print(f"Using profile: {args.profile}")

    # Create ingestion configuration
    config = IngestionConfig(
        chunk_size=args.chunk_size,
        chunk_overlap=args.chunk_overlap,
        max_chunk_size=args.chunk_size * 2,
        max_tokens=args.max_tokens
    )

    # Determine document folder
    documents_folder = args.documents if args.documents else None
    use_profile = not args.no_profile and documents_folder is None

    # Create and run pipeline
    pipeline = DocumentIngestionPipeline(
        config=config,
        documents_folder=documents_folder,
        clean_before_ingest=not args.no_clean,
        use_profile=use_profile
    )
    
    # Show which folders will be processed
    print(f"Document folders: {pipeline.documents_folders}")
    print(f"Database: {pipeline.settings.mongodb_database}")

    def progress_callback(current: int, total: int) -> None:
        print(f"Progress: {current}/{total} documents processed")

    try:
        start_time = datetime.now()

        results = await pipeline.ingest_documents(
            progress_callback,
            incremental=not args.full  # Incremental by default unless --full
        )

        end_time = datetime.now()
        total_time = (end_time - start_time).total_seconds()

        # Print summary
        print("\n" + "="*50)
        print("INGESTION SUMMARY")
        print("="*50)
        print(f"Documents processed: {len(results)}")
        print(f"Total chunks created: {sum(r.chunks_created for r in results)}")
        print(f"Total errors: {sum(len(r.errors) for r in results)}")
        print(f"Total processing time: {total_time:.2f} seconds")
        print()

        # Print individual results
        for result in results:
            status = "[OK]" if not result.errors else "[FAILED]"
            print(f"{status} {result.title}: {result.chunks_created} chunks")

            if result.errors:
                for error in result.errors:
                    print(f"  Error: {error}")

        # Print next steps
        print("\n" + "="*50)
        print("NEXT STEPS")
        print("="*50)
        print("1. Create vector search index in Atlas UI:")
        print("   - Index name: vector_index")
        print("   - Collection: chunks")
        print("   - Field: embedding")
        print("   - Dimensions: 1536 (for text-embedding-3-small)")
        print()
        print("2. Create text search index in Atlas UI:")
        print("   - Index name: text_index")
        print("   - Collection: chunks")
        print("   - Field: content")
        print()
        print("See .claude/reference/mongodb-patterns.md for detailed instructions")

    except KeyboardInterrupt:
        print("\nIngestion interrupted by user")
    except Exception as e:
        logger.exception(f"Ingestion failed: {e}")
        raise
    finally:
        await pipeline.close()


if __name__ == "__main__":
    asyncio.run(main())
