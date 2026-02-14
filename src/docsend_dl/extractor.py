"""Playwright-based extraction of slide image URLs from DocSend decks."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from playwright.async_api import (
    Page,
    async_playwright,
    TimeoutError as PlaywrightTimeout,
)


# ---------------------------------------------------------------------------
# URL patterns
# ---------------------------------------------------------------------------

# Matches space URLs: /view/s/{space_slug} (with optional /f/{folder} suffix)
DOCSEND_SPACE_PATTERN = re.compile(
    r"https?://(?:dbx\.)?docsend\.com/view/s/([a-zA-Z0-9]+)"
)

# Matches single-document URLs: /view/{slug}  and  /v/{space}/{name}
DOCSEND_URL_PATTERN = re.compile(
    r"https?://(?:dbx\.)?docsend\.com/"
    r"(?:view/([a-zA-Z0-9]+)|v/[a-zA-Z0-9]+/[a-zA-Z0-9-]+)"
)

_VIEW_SLUG_PATTERN = re.compile(r"/view/([a-zA-Z0-9]+)")

# URL patterns for classifying space navigation targets.
_SPACE_FOLDER_URL_RE = re.compile(r"/view/s/[a-zA-Z0-9]+/f/[a-zA-Z0-9]+")
_SPACE_DOC_URL_RE = re.compile(r"/view/[a-zA-Z0-9]+/d/[a-zA-Z0-9]+")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_PAGE_DATA_BATCH_SIZE = 10

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# ---------------------------------------------------------------------------
# JavaScript snippets
# ---------------------------------------------------------------------------

# Fetch slide image URLs for a single batch.  Uses *basePath* (e.g.
# ``/view/SLUG`` or ``/view/SPACE/d/DOC``) so it works for both
# standalone documents and documents inside spaces.
_EXTRACT_BATCH_JS = """
async (args) => {
    const { basePath, batchStart, batchEnd } = args;
    const ts = Math.floor(Date.now() / 1000);
    const promises = [];

    for (let i = batchStart; i < batchEnd; i++) {
        promises.push(
            fetch(`${basePath}/page_data/${i + 1}?timezoneOffset=-21600&viewLoadTime=${ts}`)
                .then(r => {
                    if (!r.ok) throw new Error('HTTP ' + r.status);
                    return r.json();
                })
                .then(data => ({ index: i, url: data.directImageUrl || null }))
                .catch(e => ({ index: i, url: null, error: `Slide ${i + 1}: ${e.message}` }))
        );
    }

    const results = await Promise.all(promises);
    const urls = [], errors = [];
    for (const r of results) {
        urls.push({ index: r.index, url: r.url });
        if (r.error) errors.push(r.error);
    }
    return { urls, errors };
}
"""

# Extract slide count, title, and the base path for page_data API calls.
_EXTRACT_INFO_JS = """
() => {
    const items = document.querySelectorAll('.carousel-inner .item');
    const slideCount = items.length;

    let title = '';

    const ogTitle = document.querySelector('meta[property="og:title"]');
    if (ogTitle) {
        const og = ogTitle.getAttribute('content') || '';
        if (og && !og.toLowerCase().includes('docsend')) {
            title = og;
        }
    }

    if (!title) {
        const dt = document.title
            .replace(/\\s*[-\\u2013|]\\s*DocSend.*/i, '')
            .trim();
        if (dt && !dt.toLowerCase().includes('docsend')) {
            title = dt;
        }
    }

    if (!title) {
        const viewMatch = window.location.pathname.match(/\\/view\\/([a-zA-Z0-9]+)/);
        if (viewMatch) {
            title = 'docsend-' + viewMatch[1];
        } else {
            const vMatch = window.location.pathname.match(/\\/v\\/[^/]+\\/([a-zA-Z0-9-]+)/);
            if (vMatch) title = 'docsend-' + vMatch[1];
        }
    }

    // Determine the base path for page_data API calls.
    // For docs in a space the URL looks like /view/{space}/d/{doc}.
    let pageDataBase = '';
    const pathname = window.location.pathname;
    const docInSpaceMatch = pathname.match(/^(\\/view\\/[a-zA-Z0-9]+\\/d\\/[a-zA-Z0-9]+)/);
    if (docInSpaceMatch) {
        pageDataBase = docInSpaceMatch[1];
    } else {
        const viewMatch = pathname.match(/^(\\/view\\/[a-zA-Z0-9]+)/);
        if (viewMatch) pageDataBase = viewMatch[1];
    }

    return { slideCount, title, pageDataBase };
}
"""

# Extract the space title from the page.
_EXTRACT_SPACE_TITLE_JS = """
() => {
    const ogTitle = document.querySelector('meta[property="og:title"]');
    if (ogTitle) {
        const og = (ogTitle.getAttribute('content') || '').trim();
        if (og && !og.toLowerCase().includes('docsend')) return og;
    }
    const h2 = document.querySelector('h2');
    if (h2) {
        const t = h2.textContent.trim();
        if (t && !t.toLowerCase().includes('docsend')) return t;
    }
    const dt = document.title
        .replace(/\\s*[-\\u2013|]\\s*DocSend.*/i, '').trim();
    if (dt && !dt.toLowerCase().includes('docsend')) return dt;
    return '';
}
"""

# Count the clickable content items in the main content area of a space
# page.  Each item is a ``index-module__contentContainer_*`` div.
# Items with ``folderStyling`` in their thumbnail class are folders;
# the rest are documents.
_COUNT_SPACE_ITEMS_JS = """
() => {
    const items = document.querySelectorAll('[class*="contentContainer_"]');
    const results = [];
    for (const item of items) {
        const thumb = item.querySelector('[class*="thumbnailContainer_"]');
        const isFolder = thumb
            ? /folderStyling/.test(thumb.className)
            : false;
        const nameEl = item.querySelector('[data-testid="digTruncateTooltipTrigger"]');
        const title = nameEl ? nameEl.textContent.trim() : '';
        results.push({ isFolder, title });
    }
    return results;
}
"""

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class DocSendError(Exception):
    """Base exception for docsend-dl errors."""


class InvalidURLError(DocSendError):
    """Raised when the provided URL is not a valid DocSend URL."""


class EmailGateError(DocSendError):
    """Raised when the deck requires email verification to view."""


class ExtractionError(DocSendError):
    """Raised when slide content cannot be found or extracted."""


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class DeckInfo:
    """Information extracted from a DocSend deck."""

    title: str
    slide_count: int
    image_urls: list[str | None]
    warnings: list[str] = field(default_factory=list)


@dataclass
class SpaceDocument:
    """A document discovered inside a DocSend space."""

    title: str
    url: str


@dataclass
class SpaceInfo:
    """Information about a DocSend space and its documents."""

    title: str
    documents: list[SpaceDocument]


# ---------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------


def _extract_view_slug(url: str) -> str | None:
    """Extract the ``/view/`` slug from a URL, or ``None`` if not found."""
    match = _VIEW_SLUG_PATTERN.search(url)
    return match.group(1) if match else None


def classify_docsend_url(url: str) -> tuple[str, str | None]:
    """Classify a DocSend URL as ``"space"`` or ``"document"``.

    Returns:
        A ``(url_type, slug)`` tuple.  *url_type* is ``"space"`` or
        ``"document"``.  *slug* is the space or document identifier
        extracted from the URL, or ``None`` for ``/v/`` short-links
        whose canonical slug is only known after redirect.

    Raises:
        InvalidURLError: If the URL is not a recognised DocSend URL.
    """
    # Space pattern is more specific — check it first so that
    # ``/view/s/SLUG`` is not accidentally matched as ``/view/s``.
    space_match = DOCSEND_SPACE_PATTERN.match(url)
    if space_match:
        return ("space", space_match.group(1))

    doc_match = DOCSEND_URL_PATTERN.match(url)
    if doc_match:
        return ("document", doc_match.group(1))

    raise InvalidURLError(
        f"Invalid DocSend URL: {url}\n"
        "Expected format: https://docsend.com/view/XXXXXX, "
        "https://dbx.docsend.com/view/XXXXXX, "
        "https://docsend.com/v/SPACE/NAME, "
        "or https://docsend.com/view/s/XXXXXX (space)"
    )


def parse_docsend_url(url: str) -> str | None:
    """Validate a DocSend URL and return the document slug when available.

    For ``/view/SLUG`` URLs the slug is returned directly.  For
    ``/v/SPACE/NAME`` URLs the canonical slug is only known after the
    browser follows any redirects, so ``None`` is returned.  For space
    URLs (``/view/s/SLUG``) the space slug is returned.

    Raises:
        InvalidURLError: If the URL doesn't match any known DocSend pattern.
    """
    _url_type, slug = classify_docsend_url(url)
    return slug


# ---------------------------------------------------------------------------
# Browser helpers (private)
# ---------------------------------------------------------------------------

async def _setup_browser(
    playwright,
    *,
    headless: bool = True,
):
    """Launch Chromium with anti-detection tweaks.

    Returns:
        ``(browser, context, page)`` tuple.
    """
    browser = await playwright.chromium.launch(
        headless=headless,
        args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
    )
    context = await browser.new_context(
        user_agent=_USER_AGENT,
        viewport={"width": 1920, "height": 1080},
    )
    page = await context.new_page()
    await page.add_init_script(
        'Object.defineProperty(navigator, "webdriver", { get: () => undefined });'
    )
    return browser, context, page


async def _navigate(
    page: Page,
    url: str,
    *,
    on_status: Callable[[str], None] | None = None,
) -> None:
    """Navigate to *url* with ``networkidle`` → ``domcontentloaded`` fallback."""
    if on_status:
        on_status("Loading page (this may take a while)...")
    try:
        await page.goto(url, wait_until="networkidle", timeout=30_000)
    except PlaywrightTimeout:
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)


async def _handle_email_gate(
    page: Page,
    *,
    email: str | None,
    on_status: Callable[[str], None] | None = None,
    content_selector: str | None = ".carousel-inner .item",
) -> None:
    """Wait for content to appear, passing through the email gate if needed.

    When *content_selector* is given the function first waits for that
    selector.  If it times out the email gate check runs.  When
    *content_selector* is ``None`` (used for space pages) the gate check
    runs immediately after a short render delay.

    Raises:
        EmailGateError: If the gate is found but *email* is ``None``.
        ExtractionError: If neither content nor the gate is detected.
    """
    if content_selector is not None:
        if on_status:
            on_status("Waiting for slides...")
        try:
            await page.wait_for_selector(content_selector, timeout=15_000)
            return
        except PlaywrightTimeout:
            pass
    else:
        # Space pages: give the page a moment to render.
        await page.wait_for_timeout(2_000)

    # Look for the email gate.  Single-document pages use one set of
    # selectors; space pages (React/DIG components) use another.
    email_input = await page.query_selector("#link_auth_form_email")
    if not email_input:
        email_input = await page.query_selector("input.js-auth-form_email-field")
    if not email_input:
        email_input = await page.query_selector('input#email[type="email"]')

    if email_input and email:
        if on_status:
            on_status("Email gate detected \u2014 submitting email...")
        await email_input.click()
        await email_input.fill(email)
        # Try the various submit button labels used across page types.
        submit_btn = await page.query_selector('button:has-text("Continue")')
        if not submit_btn:
            submit_btn = await page.query_selector('button:has-text("Confirm")')
        if submit_btn:
            await submit_btn.click()
        else:
            await email_input.press("Enter")

        # Wait for the page to settle after submission.
        try:
            await page.wait_for_load_state("networkidle", timeout=30_000)
        except PlaywrightTimeout:
            pass

        if content_selector is not None:
            try:
                await page.wait_for_selector(content_selector, timeout=30_000)
            except PlaywrightTimeout:
                raise ExtractionError(
                    "Submitted email but content did not load. "
                    "The deck may require additional verification."
                )
        else:
            await page.wait_for_timeout(2_000)
        return

    if email_input:
        raise EmailGateError(
            "This content requires email verification to view. "
            "Pass --email to provide an email address."
        )

    if content_selector is not None:
        raise ExtractionError(
            "Could not find slide content on the page. "
            "The page may have changed structure or failed to load."
        )
    # For space pages without a content_selector we fall through —
    # the caller will handle empty results from the link extraction.


async def _extract_slides_from_page(
    page: Page,
    *,
    on_status: Callable[[str], None] | None = None,
) -> DeckInfo:
    """Extract slide info and image URLs from a loaded document page.

    The page must already be showing the document (slides visible).
    """
    info = await page.evaluate(_EXTRACT_INFO_JS)
    slide_count: int = info["slideCount"]
    deck_title: str = info["title"] or "DocSend Deck"
    base_path: str = info.get("pageDataBase", "")

    if slide_count == 0:
        raise ExtractionError("No slides found in this deck.")

    if not base_path:
        raise ExtractionError(
            "Could not determine the page_data base path. "
            f"Browser URL: {page.url}"
        )

    all_urls: list[str | None] = [None] * slide_count
    all_warnings: list[str] = []
    total_batches = -(-slide_count // _PAGE_DATA_BATCH_SIZE)

    for batch_idx in range(total_batches):
        batch_start = batch_idx * _PAGE_DATA_BATCH_SIZE
        batch_end = min(batch_start + _PAGE_DATA_BATCH_SIZE, slide_count)

        if on_status:
            on_status(f"Extracting URLs ({batch_end}/{slide_count})...")

        batch_result = await page.evaluate(
            _EXTRACT_BATCH_JS,
            {
                "basePath": base_path,
                "batchStart": batch_start,
                "batchEnd": batch_end,
            },
        )

        for entry in batch_result["urls"]:
            all_urls[entry["index"]] = entry["url"]
        all_warnings.extend(batch_result["errors"])

    valid_count = sum(1 for u in all_urls if u)
    if valid_count == 0:
        raise ExtractionError(
            "Could not retrieve any image URLs from page_data endpoints."
        )

    return DeckInfo(
        title=deck_title,
        slide_count=slide_count,
        image_urls=all_urls,
        warnings=all_warnings,
    )


# ---------------------------------------------------------------------------
# Public API — single document
# ---------------------------------------------------------------------------


async def extract_slide_urls(
    url: str,
    *,
    headless: bool = True,
    on_status: Callable[[str], None] | None = None,
    email: str | None = None,
) -> DeckInfo:
    """Navigate to a DocSend deck and extract S3 image URLs for all slides.

    Uses a headless Chromium browser via Playwright to load the page, then
    fetches each slide's ``page_data`` endpoint from within the browser
    context (same-origin request, bypasses bot detection). Returns the
    ``directImageUrl`` (S3 signed URL) for each slide.

    Args:
        url: Full DocSend URL (e.g. ``https://docsend.com/view/XXXXXX``
            or ``https://docsend.com/v/SPACE/NAME``).
        headless: Run browser in headless mode. Defaults to True.
        email: Email address for email-gated decks. When provided the
            email is submitted automatically. Defaults to None.

    Returns:
        A :class:`DeckInfo` with the deck title, slide count, and image URLs.

    Raises:
        InvalidURLError: If the URL is not a valid DocSend URL.
        EmailGateError: If the deck requires email verification and no
            *email* was supplied.
        ExtractionError: If slides cannot be found on the page.
    """
    def _report(message: str) -> None:
        if on_status is not None:
            on_status(message)

    parse_docsend_url(url=url)

    async with async_playwright() as p:
        _report("Launching browser...")
        browser, _context, page = await _setup_browser(p, headless=headless)

        try:
            await _navigate(page, url, on_status=on_status)
            await _handle_email_gate(
                page,
                email=email,
                on_status=on_status,
                content_selector=".carousel-inner .item",
            )
            deck_info = await _extract_slides_from_page(
                page, on_status=on_status,
            )
        finally:
            await browser.close()

        return deck_info


# ---------------------------------------------------------------------------
# Public API — space (folder with multiple documents)
# ---------------------------------------------------------------------------


async def extract_space(
    url: str,
    *,
    headless: bool = True,
    on_status: Callable[[str], None] | None = None,
    on_document: Callable[[SpaceDocument], None] | None = None,
    email: str | None = None,
) -> tuple[SpaceInfo, list[DeckInfo]]:
    """Crawl a DocSend space and extract slides for every document.

    Uses a single browser session so that the email gate (if any) only
    needs to be passed once.

    Args:
        url: Space URL (``https://docsend.com/view/s/XXXXXX``).
        headless: Run the browser in headless mode.
        on_status: Status-message callback.
        on_document: Called with each :class:`SpaceDocument` before its
            slides are extracted.
        email: Email address for email-gated spaces.

    Returns:
        A ``(SpaceInfo, list[DeckInfo])`` tuple.  The *DeckInfo* list is
        in the same order as ``SpaceInfo.documents``.

    Raises:
        InvalidURLError: If the URL is not a space URL.
        EmailGateError: If the space requires email verification and no
            *email* was supplied.
        ExtractionError: If documents cannot be found or extracted.
    """
    def _report(message: str) -> None:
        if on_status is not None:
            on_status(message)

    url_type, _slug = classify_docsend_url(url)
    if url_type != "space":
        raise InvalidURLError(
            f"Expected a space URL (/view/s/...) but got: {url}"
        )

    async with async_playwright() as p:
        _report("Launching browser...")
        browser, context, page = await _setup_browser(p, headless=headless)

        try:
            # -- Navigate to the space and pass the email gate ----------
            await _navigate(page, url, on_status=on_status)
            await _handle_email_gate(
                page,
                email=email,
                on_status=on_status,
                content_selector='[class*="contentContainer_"]',
            )

            # -- Discover documents by clicking through the SPA ---------
            # The DocSend space page is a React SPA — folders and
            # documents are rendered as clickable divs, not <a> links.
            # Clicking a folder changes the page URL.  Clicking a
            # document opens a **new tab** whose URL contains the
            # document path.
            _report("Discovering documents in space...")
            space_title = await page.evaluate(_EXTRACT_SPACE_TITLE_JS) or ""
            all_documents: list[SpaceDocument] = []
            folder_urls_to_visit: list[str] = []
            visited_folder_urls: set[str] = {url}

            async def _discover_items_on_page(page_url: str) -> None:
                """Click each content item on the current page."""
                items = await page.evaluate(_COUNT_SPACE_ITEMS_JS)
                _report(
                    f"Found {len(items)} item(s), "
                    "clicking to discover URLs..."
                )

                for idx in range(len(items)):
                    # Re-query after each round-trip navigation.
                    containers = await page.query_selector_all(
                        '[class*="contentContainer_"]'
                    )
                    if idx >= len(containers):
                        break

                    item_info = items[idx]
                    container = containers[idx]

                    if item_info["isFolder"]:
                        # Folders navigate in the same tab.
                        old_url = page.url
                        await container.click()
                        try:
                            await page.wait_for_url(
                                lambda u: u != old_url, timeout=10_000,
                            )
                        except PlaywrightTimeout:
                            continue
                        new_url = page.url
                        if (
                            _SPACE_FOLDER_URL_RE.search(new_url)
                            and new_url not in visited_folder_urls
                        ):
                            folder_urls_to_visit.append(new_url)
                            visited_folder_urls.add(new_url)
                        # Navigate back for the next item.
                        await _navigate(page, page_url, on_status=None)
                        await page.wait_for_selector(
                            '[class*="contentContainer_"]', timeout=15_000,
                        )
                    else:
                        # Documents open in a new tab.
                        async with context.expect_page(
                            timeout=15_000,
                        ) as new_page_info:
                            await container.click()
                        new_page = await new_page_info.value
                        await new_page.wait_for_load_state("domcontentloaded")
                        doc_url = new_page.url
                        await new_page.close()

                        if _SPACE_DOC_URL_RE.search(doc_url):
                            if not any(
                                d.url == doc_url for d in all_documents
                            ):
                                all_documents.append(
                                    SpaceDocument(
                                        title=item_info["title"],
                                        url=doc_url,
                                    )
                                )

            # Process the root space page, then any sub-folders.
            await _discover_items_on_page(url)

            while folder_urls_to_visit:
                folder_url = folder_urls_to_visit.pop(0)
                _report(f"Entering sub-folder...")
                await _navigate(page, folder_url, on_status=None)
                await page.wait_for_timeout(2_000)
                await _discover_items_on_page(folder_url)

            if not space_title:
                space_title = "DocSend Space"

            space_info = SpaceInfo(
                title=space_title,
                documents=all_documents,
            )

            _report(
                f"Found {len(all_documents)} document(s) in space "
                f'"{space_title}"'
            )

            if not all_documents:
                raise ExtractionError(
                    "No documents found in this space. The page structure "
                    "may have changed or the space may be empty."
                )

            # -- Extract slides for each document ----------------------
            deck_infos: list[DeckInfo] = []
            for i, doc in enumerate(all_documents, 1):
                _report(
                    f"Processing document {i}/{len(all_documents)}: "
                    f"{doc.title or 'Untitled'}..."
                )
                if on_document:
                    on_document(doc)

                await _navigate(page, doc.url, on_status=on_status)
                await _handle_email_gate(
                    page,
                    email=email,
                    on_status=on_status,
                    content_selector=".carousel-inner .item",
                )
                deck_info = await _extract_slides_from_page(
                    page, on_status=on_status,
                )
                # Prefer the title discovered from the space page over
                # the generic slug-based fallback from the document page.
                if doc.title:
                    deck_info.title = doc.title
                deck_infos.append(deck_info)

        finally:
            await browser.close()

    return space_info, deck_infos
