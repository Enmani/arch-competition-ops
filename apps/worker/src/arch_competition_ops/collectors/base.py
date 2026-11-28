from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from arch_competition_ops.http import HttpError, HttpTransportError
from arch_competition_ops.http.client import RETRY_STATUSES
from arch_competition_ops.run_errors import error_class, log_url

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CollectedSourceDocument:
    source_url: str
    payload: str


def deferred_detail(
    error: HttpError, source_url: str, listing, *, detail_url=None
) -> CollectedSourceDocument:
    """Keep the original listing when its detail GET is temporarily unavailable."""
    if not isinstance(error, HttpTransportError) and error.status_code not in RETRY_STATUSES | {
        403
    }:
        raise error
    logger.warning(
        "Deferred notice detail %s: %s", log_url(detail_url or source_url), error_class(error)
    )
    return CollectedSourceDocument(
        source_url,
        json.dumps(
            {"rawNotice": listing, "pendingDetailUrl": detail_url or source_url},
            ensure_ascii=False,
            default=str,
        ),
    )
