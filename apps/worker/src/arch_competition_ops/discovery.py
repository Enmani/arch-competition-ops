"""Collect a bounded window and restart once if the saved position is no longer usable."""

from arch_competition_ops.collectors.pagination import ListingResponseError, track_pages
from arch_competition_ops.http import HttpError, HttpStatusError
from arch_competition_ops.run_errors import error_class
from arch_competition_ops.storage.backlog import reset_cursor


def collect_window(db, source_id, settings, end, cursor, collect, *, closed_day=False):
    if closed_day:
        pages_left, items_left = settings.anac_discovery_page_cap, settings.anac_candidate_cap
    else:
        pages_left, items_left = settings.discovery_page_cap, settings.ai_candidate_cap
    notes = []
    spent_pages = 0
    retained = []
    for attempt in range(2):
        with track_pages(pages_left, items_left, end, cursor) as pages:
            try:
                documents = collect(items_left)
                error = pages.interrupted
            except (HttpError, ListingResponseError, ValueError) as exc:
                documents, error = [], exc
            retained.extend(documents)
            pages.used += spent_pages
            if error is None:
                return retained, pages, notes

            invalid_position = isinstance(error, ValueError) or (
                isinstance(error, HttpStatusError) and error.status_code in {400, 404, 410, 422}
            )
            if closed_day or not cursor or attempt or not invalid_position:
                if attempt and invalid_position:
                    reset_cursor(db, source_id, gap=True)
                if not retained:
                    raise error
                # A later page failed. Commit every completed page before reporting the failure.
                pages.interrupted = error
                pages.unfinished = 1
                return retained, pages, notes

            reset_cursor(db, source_id)
            notes.append(f"cursor_reset={error_class(error)}")
            spent_pages = pages.used
            pages_left -= spent_pages
            items_left -= pages.rows
            if pages_left <= 0 or items_left <= 0:
                # The next run starts from the beginning, using a fresh discovery allowance.
                pages.cursor = ""
                pages.unfinished = 1
                pages.interrupted = None
                return retained, pages, notes
            cursor = ""
