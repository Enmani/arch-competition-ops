"""Network side of the GGZY collector: listing search, detail pages, original-site probes."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import date, timedelta
from http.client import IncompleteRead
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from arch_competition_ops.collectors.common import fetch_text_get, fetch_text_post
from arch_competition_ops.collectors.ggzy.html_text import (
    normalize_space,
)
from arch_competition_ops.collectors.pagination import (
    bounded_pages,
    current_pages,
    listing_rows,
    observe_page,
    page_limit,
    read_listing_page,
    unfinished_page,
)
from arch_competition_ops.http import HttpError, HttpStatusError, HttpTransportError
from arch_competition_ops.models import SourceDefinition
from arch_competition_ops.normalizers.dates import parse_date_string
from arch_competition_ops.run_errors import error_class, log_url

logger = logging.getLogger(__name__)

LIST_API_URL = "https://www.ggzy.gov.cn/information/pubTradingInfo/getTradList"
BASE_URL = "https://www.ggzy.gov.cn"
LIST_FETCH_ATTEMPTS = 3
DEFAULT_LOOKBACK_DAYS = 45
LISTING_PAGE_SIZE = 20
# The listing offers at most ``data.pages`` pages (50 pages of 20 on 2026-11-28) and answers a
# later page with this code and no data, so a position beyond the end can never be read.
LISTING_END_CODE = "804"

ListFetcher = Callable[[str, dict[str, Any]], str]
PageFetcher = Callable[[str], str]

# The listing search is a POST, which the shared client never retries on its own (a POST may not
# be idempotent). This endpoint is a read-only search, so retrying it here is safe.
_RETRYABLE_LIST_ERRORS = (TimeoutError, IncompleteRead, HttpTransportError, HttpStatusError)
# Detail/original pages are GETs: the shared client already retried them, so one failure here is
# final and simply degrades the record to listing-level evidence.
_PAGE_FETCH_ERRORS = (HttpError, TimeoutError, OSError)


def default_fetch_list(url: str, data: dict[str, Any]) -> str:
    return fetch_text_post(url, data)


def make_page_fetcher(archive_dir: Path | None) -> PageFetcher:
    """GET fetcher that keeps every raw response under ``archive_dir`` (sha1-named) as evidence."""

    def fetch(url: str) -> str:
        return fetch_text_get(url, archive_dir=archive_dir)

    return fetch


def fetch_list_with_retries(
    url: str,
    data: dict[str, Any],
    *,
    fetch_list: ListFetcher,
    attempts: int = LIST_FETCH_ATTEMPTS,
) -> str:
    for attempt in range(1, attempts + 1):
        try:
            return fetch_list(url, data)
        except _RETRYABLE_LIST_ERRORS as exc:
            if attempt == attempts:
                raise
            logger.warning(
                "GGZY list fetch attempt %d/%d failed: %s", attempt, attempts, error_class(exc)
            )
    raise AssertionError("unreachable")  # pragma: no cover


def fetch_page_or_none(url: str, *, fetch_page: PageFetcher) -> str | None:
    try:
        return fetch_page(url)
    except _PAGE_FETCH_ERRORS as exc:
        if isinstance(exc, HttpError) and exc.status_code in {403, 429}:
            raise
        logger.warning("GGZY page %s could not be fetched: %s", log_url(url), error_class(exc))
        return None


def detail_url_from_listing(source: SourceDefinition, raw_url: str | None) -> str:
    relative_url = (raw_url or "").strip()
    if not relative_url:
        return source.base_url
    return urljoin(BASE_URL, relative_url.replace("/html/a/", "/html/b/"))


def iter_candidate_rows(
    *,
    publication_date_from: str | None,
    today: date,
    fetch_list: ListFetcher,
) -> list[dict[str, Any]]:
    """Listing rows from every search strategy, de-duplicated and best-title-first."""
    start_date = (
        publication_date_from or (today - timedelta(days=DEFAULT_LOOKBACK_DAYS)).isoformat()
    )
    window = current_pages()
    end_date = window.end if window and window.end else today.isoformat()
    page, skip = map(int, (window.cursor if window and window.cursor else "1:0").split(":"))
    seen_ids: set[str] = set()
    candidates: list[dict[str, Any]] = []

    def fetch_page(page_number):
        raw = fetch_list_with_retries(
            LIST_API_URL,
            {
                "SOURCE_TYPE": "1",
                "DEAL_TIME": "02",
                "TIMEBEGIN": start_date,
                "TIMEEND": end_date,
                "FINDTXT": "",
                "PAGENUMBER": str(page_number),
            },
            fetch_list=fetch_list,
        )
        body = json.loads(raw)
        if isinstance(body, dict) and str(body.get("code")) == LISTING_END_CODE:
            # collect_window drops a saved position that raises this and reads page 1 again.
            raise ValueError("GGZY page is beyond the listing limit")
        return listing_rows(body, "data", "records"), body["data"].get("pages")

    for page_number in bounded_pages(range(page, page + page_limit(200))):
        result = read_listing_page(fetch_page, page_number)
        if result is None:
            break
        records, last_page = result

        before = len(seen_ids)
        if not observe_page(r.get("id") or r for r in records if isinstance(r, dict)):
            break
        for index, record in enumerate(records[skip:], start=skip):
            if not isinstance(record, dict):
                continue
            notice_id = str(record.get("id") or "").strip()
            if not notice_id or notice_id in seen_ids:
                continue
            if publication_date_from:
                published_at = parse_date_string(
                    normalize_space(str(record.get("publishTime") or ""))
                )
                if published_at and published_at < publication_date_from:
                    continue
            if not str(record.get("title") or "").strip() or not record.get("url"):
                continue
            seen_ids.add(notice_id)
            candidates.append(record)
            if window:
                window.rows = len(candidates)
            if window and len(candidates) >= window.items:
                window.cursor = (
                    f"{page_number}:{index + 1}"
                    if index + 1 < len(records)
                    else f"{page_number + 1}:0"
                )
                unfinished_page()
                return candidates
        skip = 0
        if window:
            window.cursor = f"{page_number + 1}:0"

        if isinstance(last_page, int) and page_number >= last_page:
            logger.warning("GGZY listing ends at page %d; older notices are not offered", last_page)
            break
        if len(records) < LISTING_PAGE_SIZE:
            break
        if before == len(seen_ids):
            unfinished_page()
            break

    else:
        unfinished_page()

    candidates.sort(
        key=lambda record: normalize_space(str(record.get("publishTime") or "")),
        reverse=True,
    )
    return candidates
