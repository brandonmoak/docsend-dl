"""docsend-dl: Download slides from public DocSend decks as PDF or PNG images."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path

from .assembler import assemble_pdf
from .downloader import DownloadResult, download_slides
from .extractor import (
    DeckInfo,
    DocSendError,
    EmailGateError,
    ExtractionError,
    InvalidURLError,
    SpaceDocument,
    SpaceInfo,
    classify_docsend_url,
    extract_slide_urls,
    extract_space,
    parse_docsend_url,
)

__version__ = version("docsend-dl")

__all__ = [
    "__version__",
    "DeckDownloadResult",
    "DeckInfo",
    "DocSendError",
    "DownloadResult",
    "EmailGateError",
    "ExtractionError",
    "InvalidURLError",
    "SpaceDocument",
    "SpaceDownloadResult",
    "SpaceInfo",
    "assemble_pdf",
    "classify_docsend_url",
    "download_deck",
    "download_slides",
    "download_space",
    "extract_slide_urls",
    "extract_space",
    "parse_docsend_url",
]


@dataclass
class DeckDownloadResult:
    """Combined result of extracting and downloading a deck."""

    deck_title: str
    slide_count: int
    successes: int
    failures: int
    total_bytes: int
    failed_slides: list[str]
    output_path: Path


@dataclass
class SpaceDownloadResult:
    """Combined result of downloading all documents in a space."""

    space_title: str
    document_count: int
    document_results: list[DeckDownloadResult] = field(default_factory=list)
    output_dir: Path = field(default_factory=lambda: Path.cwd())

    @property
    def total_successes(self) -> int:
        return sum(r.successes for r in self.document_results)

    @property
    def total_failures(self) -> int:
        return sum(r.failures for r in self.document_results)

    @property
    def total_bytes(self) -> int:
        return sum(r.total_bytes for r in self.document_results)


def _resolve_pdf_path(
    *,
    output: Path | str | None,
    deck_title: str,
) -> Path:
    """Resolve the output PDF file path.

    Rules:
        - ``None`` → ``{cwd}/{deck_title}.pdf``
        - Ends in ``.pdf`` → treated as literal file path
        - Otherwise → treated as directory: ``{path}/{deck_title}.pdf``
    """
    if output is None:
        return Path(f"{deck_title}.pdf").resolve()

    output = Path(output)
    if output.suffix.lower() == ".pdf":
        return output.resolve()

    return (output / f"{deck_title}.pdf").resolve()


async def download_deck(
    url: str,
    output: Path | str | None = None,
    *,
    headless: bool = True,
    concurrency: int = 10,
    max_retries: int = 3,
    images_only: bool = False,
    on_status: Callable[[str], None] | None = None,
    on_slide_done: Callable[[], None] | None = None,
    email: str | None = None,
) -> DeckDownloadResult:
    """Download all slides from a public DocSend deck.

    This is the high-level convenience function that combines URL extraction
    and image downloading into a single call.

    By default the slides are assembled into a single PDF.  Pass
    ``images_only=True`` to save individual PNG files instead.

    Args:
        url: Full DocSend URL (e.g. ``https://docsend.com/view/XXXXXX``
            or ``https://docsend.com/v/SPACE/NAME``).
        output: Output path.  In PDF mode this follows smart resolution:
            omit for ``{title}.pdf`` in the CWD, pass a ``.pdf`` path to use
            it literally, or pass a directory to save ``{title}.pdf`` inside it.
            In images mode this is the output directory (defaults to the deck
            title in the CWD).
        headless: Run the browser in headless mode. Defaults to True.
        concurrency: Maximum number of concurrent image downloads.
        max_retries: Number of retry attempts per image download.
        images_only: Save individual PNG images instead of a PDF.

    Returns:
        A :class:`DeckDownloadResult` summarizing the outcome.

    Raises:
        InvalidURLError: If the URL is not a valid DocSend URL.
        EmailGateError: If the deck requires email verification.
        ExtractionError: If slides cannot be found on the page.

    Example::

        import asyncio
        from docsend_dl import download_deck

        result = asyncio.run(download_deck(
            url="https://docsend.com/view/XXXXXX",
        ))
        print(f"Saved PDF to {result.output_path}")
    """
    deck_info = await extract_slide_urls(
        url=url,
        headless=headless,
        on_status=on_status,
        email=email,
    )

    if images_only:
        resolved_dir = Path(output) if output else Path(deck_info.title)
        resolved_dir = resolved_dir.resolve()

        dl_result = await download_slides(
            urls=deck_info.image_urls,
            output_dir=resolved_dir,
            concurrency=concurrency,
            max_retries=max_retries,
            on_slide_done=on_slide_done,
        )

        return DeckDownloadResult(
            deck_title=deck_info.title,
            slide_count=deck_info.slide_count,
            successes=dl_result.successes,
            failures=dl_result.failures,
            total_bytes=dl_result.total_bytes,
            failed_slides=dl_result.failed_slides,
            output_path=resolved_dir,
        )

    pdf_path = _resolve_pdf_path(output=output, deck_title=deck_info.title)

    with tempfile.TemporaryDirectory(prefix="docsend_") as tmp_dir:
        tmp_path = Path(tmp_dir)

        dl_result = await download_slides(
            urls=deck_info.image_urls,
            output_dir=tmp_path,
            concurrency=concurrency,
            max_retries=max_retries,
            on_slide_done=on_slide_done,
        )

        image_paths = sorted(tmp_path.glob("slide_*.png"))

        if not image_paths:
            return DeckDownloadResult(
                deck_title=deck_info.title,
                slide_count=deck_info.slide_count,
                successes=0,
                failures=dl_result.failures,
                total_bytes=0,
                failed_slides=dl_result.failed_slides,
                output_path=pdf_path,
            )

        pdf_size = assemble_pdf(
            image_paths=image_paths,
            output_path=pdf_path,
        )

    return DeckDownloadResult(
        deck_title=deck_info.title,
        slide_count=deck_info.slide_count,
        successes=dl_result.successes,
        failures=dl_result.failures,
        total_bytes=pdf_size,
        failed_slides=dl_result.failed_slides,
        output_path=pdf_path,
    )


async def download_space(
    url: str,
    output: Path | str | None = None,
    *,
    headless: bool = True,
    concurrency: int = 10,
    max_retries: int = 3,
    images_only: bool = False,
    on_status: Callable[[str], None] | None = None,
    on_slide_done: Callable[[], None] | None = None,
    on_document_start: Callable[[SpaceDocument, int, int], None] | None = None,
    on_document_done: Callable[[DeckDownloadResult], None] | None = None,
    email: str | None = None,
) -> SpaceDownloadResult:
    """Download all documents from a DocSend space (folder).

    Crawls the space to discover every document, then downloads each one
    as a separate PDF (or set of PNGs when *images_only* is ``True``).

    Args:
        url: Space URL (``https://docsend.com/view/s/XXXXXX``).
        output: Output directory.  Defaults to a directory named after
            the space title in the current working directory.  Each
            document becomes ``{output}/{doc_title}.pdf``.
        headless: Run the browser in headless mode.
        concurrency: Max concurrent image downloads per document.
        max_retries: Retry attempts per image download.
        images_only: Save PNGs instead of PDFs.
        on_status: Status-message callback.
        on_slide_done: Called after each slide image is downloaded.
        on_document_start: Called before each document is downloaded,
            with ``(SpaceDocument, index_1based, total)``.
        on_document_done: Called after each document finishes with its
            :class:`DeckDownloadResult`.
        email: Email address for email-gated spaces.

    Returns:
        A :class:`SpaceDownloadResult` summarising the outcome.
    """
    space_info, deck_infos = await extract_space(
        url=url,
        headless=headless,
        on_status=on_status,
        email=email,
    )

    output_dir = Path(output) if output else Path(space_info.title)
    output_dir = output_dir.resolve()

    result = SpaceDownloadResult(
        space_title=space_info.title,
        document_count=len(deck_infos),
        output_dir=output_dir,
    )

    for i, (doc, deck_info) in enumerate(
        zip(space_info.documents, deck_infos), 1,
    ):
        if on_document_start:
            on_document_start(doc, i, len(deck_infos))

        if images_only:
            doc_output = output_dir / deck_info.title
            doc_output = doc_output.resolve()

            dl_result = await download_slides(
                urls=deck_info.image_urls,
                output_dir=doc_output,
                concurrency=concurrency,
                max_retries=max_retries,
                on_slide_done=on_slide_done,
            )

            doc_result = DeckDownloadResult(
                deck_title=deck_info.title,
                slide_count=deck_info.slide_count,
                successes=dl_result.successes,
                failures=dl_result.failures,
                total_bytes=dl_result.total_bytes,
                failed_slides=dl_result.failed_slides,
                output_path=doc_output,
            )
        else:
            pdf_path = (output_dir / f"{deck_info.title}.pdf").resolve()

            with tempfile.TemporaryDirectory(prefix="docsend_") as tmp_dir:
                tmp_path = Path(tmp_dir)

                dl_result = await download_slides(
                    urls=deck_info.image_urls,
                    output_dir=tmp_path,
                    concurrency=concurrency,
                    max_retries=max_retries,
                    on_slide_done=on_slide_done,
                )

                image_paths = sorted(tmp_path.glob("slide_*.png"))

                pdf_size = 0
                if image_paths:
                    pdf_size = assemble_pdf(
                        image_paths=image_paths,
                        output_path=pdf_path,
                    )

            doc_result = DeckDownloadResult(
                deck_title=deck_info.title,
                slide_count=deck_info.slide_count,
                successes=dl_result.successes,
                failures=dl_result.failures,
                total_bytes=pdf_size,
                failed_slides=dl_result.failed_slides,
                output_path=pdf_path,
            )

        result.document_results.append(doc_result)

        if on_document_done:
            on_document_done(doc_result)

    return result
