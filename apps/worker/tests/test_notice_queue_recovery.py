import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from support import write_source_catalog
from test_ai_screening import (  # noqa: F401
    NOTICE,
    ai_workspace,
    decision_payload,
    mock_client,
    response,
)

from arch_competition_ops import clock
from arch_competition_ops.bootstrap import initialize_database
from arch_competition_ops.collectors.base import CollectedSourceDocument
from arch_competition_ops.http import HttpStatusError, HttpTransportError
from arch_competition_ops.ingest import IngestError, ingest_source
from arch_competition_ops.locking import LockHeldError
from arch_competition_ops.screening import service
from arch_competition_ops.screening.client import ScreeningError, ScreeningPaused
from arch_competition_ops.settings import Settings
from arch_competition_ops.storage import backlog
from arch_competition_ops.storage.connection import connect

URL = "https://city.example/n/1?token=PRIVATE#PRIVATE"
DOC = CollectedSourceDocument(URL, NOTICE)


@pytest.fixture
def workspace(ai_workspace, monkeypatch):  # noqa: F811
    settings, source = ai_workspace
    settings.ai_enabled = True
    (settings.root / "config/sources.yml").write_text(
        yaml.safe_dump({"sources": [source.model_dump()]}), encoding="utf-8"
    )
    monkeypatch.setattr("arch_competition_ops.ingest.enrich_record_geocode", lambda r, **kw: r)
    monkeypatch.setattr(
        service, "create_client", lambda _: mock_client(lambda _: response(decision_payload()))
    )
    return settings, source, initialize_database(settings)


@pytest.mark.parametrize(
    ("error", "specific"),
    [
        *[
            (ScreeningError(code), True)
            for code in (
                "invalid_schema",
                "missing_text",
                "max_tokens",
                "refusal",
                "timeout",
                "http_413",
            )
        ],
        *[
            (ScreeningError(code), False)
            for code in ("http_400", "http_500", "http_529", "transport_error", "api_error")
        ],
        (ScreeningPaused("http_429"), False),
        (ScreeningPaused("insufficient_quota"), False),
        (LockHeldError(Path("private"), None), False),
        (HttpTransportError("PRIVATE", url=URL), False),
        *[(HttpStatusError("PRIVATE", url=URL, status_code=code), False) for code in (403, 429)],
    ],
)
def test_notice_attempts_and_transient_backoff(workspace, monkeypatch, error, specific):
    settings, source, db = workspace
    now = datetime(2026, 11, 24, tzinfo=UTC)
    monkeypatch.setattr(clock, "now_utc", lambda: now)
    calls = []

    def fail(*a, **kw):
        calls.append(1)
        raise error

    monkeypatch.setattr(service, "assess_document", fail)

    def run():
        return ingest_source(settings, source_id=source.source_id, collected_documents=[DOC])

    result = run()
    with connect(db) as cx:
        assert tuple(cx.execute("SELECT attempts,status FROM items").fetchone()) == (
            int(specific),
            "queued",
        )
    if not specific:
        assert any("deferred" in n for n in result.notes)
        run()
        assert len(calls) == 1
        now += timedelta(days=2)
        run()
        assert len(calls) == 2


@pytest.mark.parametrize("fails", [False, True])
def test_prior_hash_is_finished_by_row_id(workspace, monkeypatch, fails):
    settings, source, db = workspace
    ingest_source(
        settings, source_id=source.source_id, collected_documents=[DOC], collect_only=True
    )
    with connect(db) as cx:
        cx.execute("UPDATE items SET content_hash='old-hash'")
    if fails:

        def fail(*args, **kw):
            raise ScreeningError("invalid_schema")

        monkeypatch.setattr(service, "assess_document", fail)
    ingest_source(settings, source_id=source.source_id, collected_documents=[])
    with connect(db) as cx:
        assert tuple(cx.execute("SELECT status,attempts FROM items").fetchone()) == (
            "queued" if fails else "done",
            1,
        )
        if not fails:
            assert (
                cx.execute("SELECT content_hash FROM items WHERE status='done'").fetchone()[0]
                == "old-hash"
            )


def test_source_groups_keep_notice_order(tmp_path, monkeypatch):
    from arch_competition_ops import automation
    from arch_competition_ops.ingest import IngestResult

    ids = ["ted_design_notices", "simap_public_design_notices"]
    write_source_catalog(tmp_path, *ids)
    (tmp_path / "config/automation.yml").write_text(
        "batches:\n  - batch_id: all\n    max_workers: 1\n"
    )
    settings = Settings(root=tmp_path, ai_enabled=True)
    db = initialize_database(settings)
    for i, source in enumerate(ids * 2):
        backlog.enqueue(
            db,
            source,
            [CollectedSourceDocument(f"https://city.example/{i}", str(i))],
            None,
            unfinished=0,
            cap=10,
        )
    calls = []

    def read(settings, source_id, **kwargs):
        if "queued_row_ids" in kwargs:
            calls.append((source_id, kwargs["queued_row_ids"]))
        return IngestResult(source_id, "success")

    monkeypatch.setattr(automation, "ingest_source", read)
    automation.run_automation_batch(settings, batch_id="all")
    assert calls == [(ids[1], [2, 4]), (ids[0], [1, 3])]


def test_terminal_payload_retention_preserves_reason_and_pending_text(tmp_path):
    from arch_competition_ops.storage.screening import shrink_old_screening_runs

    db = initialize_database(Settings(root=tmp_path))
    states = ["failed", "aged_out", "expired_unread", "queued"]
    with connect(db) as cx:
        for state in states:
            cx.execute(
                "INSERT INTO items(source_id,source_url,content_hash,payload,"
                "first_seen,status,last_error) VALUES('city','https://city.example',?,"
                "'private text','2026-01-01',?,'reason')",
                (state, state),
            )
    shrink_old_screening_runs(db, started_before=date(2026, 2, 1))
    with connect(db) as cx:
        rows = list(cx.execute("SELECT status,payload,last_error FROM items ORDER BY rowid"))
    assert [tuple(r) for r in rows] == [
        (s, "private text" if s == "queued" else "", "reason") for s in states
    ]


def test_recent_text_is_kept_only_where_a_requeue_reads_it(tmp_path):
    from arch_competition_ops.storage.screening import shrink_old_screening_runs

    db = initialize_database(Settings(root=tmp_path))
    states = ["done", "closed_lifecycle", "aged_out", "expired_unread"]
    kept = ["queued", "failed", "no_readable_text"]
    with connect(db) as cx:
        for state in states + kept:
            cx.execute(
                "INSERT INTO items(source_id,source_url,content_hash,payload,"
                "first_seen,terminal_at,status) VALUES('city','https://city.example',?,"
                "'notice text','2026-01-30','2026-01-31',?)",
                (state, state),
            )
    shrink_old_screening_runs(db, started_before=date(2026, 1, 1))
    with connect(db) as cx:
        rows = dict(cx.execute("SELECT status,payload FROM items"))
    assert rows == {s: "" for s in states} | {s: "notice text" for s in kept}


def test_public_run_logs_hide_credentials_and_exception_body(
    workspace, monkeypatch, caplog, capsys
):
    from arch_competition_ops.cli import _print_ingest_result

    settings, source, db = workspace

    def fail(*a, **kw):
        raise HttpStatusError("PRIVATE", url=URL, status_code=403)

    monkeypatch.setattr(service, "assess_document", fail)
    result = ingest_source(settings, source_id=source.source_id, collected_documents=[DOC])
    _print_ingest_result(result)
    monkeypatch.setattr("arch_competition_ops.ingest.collect_source_documents", fail)
    with pytest.raises(IngestError) as exc:
        ingest_source(settings, source_id=source.source_id)
    logged = caplog.text + capsys.readouterr().out + str(exc.value)
    assert "PRIVATE" not in logged and "?token=" not in logged
    assert "http_403" in logged


@pytest.mark.parametrize("repeated", [False, True])
def test_invalid_cursor_and_repeated_pages_recover_first_page(tmp_path, monkeypatch, repeated):
    from arch_competition_ops.collectors import ted

    write_source_catalog(tmp_path, "ted_design_notices")
    settings = Settings(root=tmp_path, ai_candidate_cap=1, ai_enabled=False)
    calls = []

    def fetch(url, body):
        token = body.get("iterationNextToken")
        calls.append(token)
        if token and not repeated:
            raise HttpStatusError("expired PRIVATE", url=url, status_code=400)
        number = "one" if len(calls) < 3 else "new"
        return {
            "notices": [{"publication-number": number, "notice-title": {"eng": number}}],
            "iterationNextToken": f"page{len(calls)}",
        }

    monkeypatch.setattr(ted, "_default_fetch_json", fetch)

    def run():
        return ingest_source(settings, source_id="ted_design_notices", collect_only=True)

    run()
    recovered = run()
    if repeated:
        assert any("paging_reset=repeated_page" in line for line in recovered.notes)
        assert any("unavailable_windows=1" in line for line in recovered.notes)
        run()
    else:
        assert any("cursor_reset=http_400" in line for line in recovered.notes)
    assert calls == [None, "page1", None]
    with connect(settings.resolve_path(settings.db)) as cx:
        assert cx.execute("SELECT count(*) FROM items").fetchone()[0] == 2


def test_changed_model_reopens_failed_with_fresh_attempts_during_discovery_outage(
    workspace, monkeypatch
):
    settings, source, db = workspace
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        raise ScreeningError("invalid_schema")

    monkeypatch.setattr(service, "assess_document", fail)
    for _ in range(4):
        ingest_source(settings, source_id=source.source_id, collected_documents=[DOC])
    assert len(calls) == 3
    settings.ai_reasoning_effort = "medium"

    def offline(*args, **kwargs):
        raise HttpTransportError("unavailable", url=URL)

    monkeypatch.setattr("arch_competition_ops.ingest.collect_source_documents", offline)
    with pytest.raises(IngestError):
        ingest_source(settings, source_id=source.source_id)
    row = backlog.queued(db, source.source_id, 1)[0]
    for _ in range(4):
        ingest_source(settings, source_id=source.source_id, queued_row_ids=[row.row_id])
    assert len(calls) == 6
    with connect(db) as cx:
        assert tuple(cx.execute("SELECT status,attempts FROM items").fetchone()) == (
            "failed",
            3,
        )


def test_cursor_restart_shares_item_cap_and_reports_failed_restart(tmp_path, monkeypatch):
    from arch_competition_ops.collectors import ted

    write_source_catalog(tmp_path, "ted_design_notices")
    settings = Settings(root=tmp_path, ai_candidate_cap=1, ai_enabled=False)
    monkeypatch.setattr(ted, "TED_PAGE_SIZE", 1)
    calls = []
    offline = False

    def fetch(url, body):
        token = body.get("iterationNextToken")
        calls.append(token)
        if offline or token == "next2":
            raise HttpStatusError("expired PRIVATE", url=url, status_code=400)
        number = 1 if token is None else 2
        return {
            "notices": [{"publication-number": str(number)}],
            "iterationNextToken": f"next{number}",
        }

    monkeypatch.setattr(ted, "_default_fetch_json", fetch)

    def run():
        return ingest_source(settings, source_id="ted_design_notices", collect_only=True)

    run()
    settings.ai_candidate_cap = 2
    result = run()
    assert calls == [None, "next1", "next2", None]
    assert any("cursor_reset=http_400" in note for note in result.notes)
    with connect(settings.resolve_path(settings.db)) as cx:
        assert cx.execute("SELECT count(*) FROM items").fetchone()[0] == 2
    offline = True
    with pytest.raises(IngestError, match="unavailable_windows=1"):
        run()
    assert calls[-2:] == ["next1", None]
    with connect(settings.resolve_path(settings.db)) as cx:
        assert not cx.execute("SELECT * FROM collection_resume").fetchall()


def test_enrichment_warning_omits_remote_identifier_and_error_text(monkeypatch, caplog):
    from arch_competition_ops.postprocess import anac

    def fail(*args, **kwargs):
        raise HttpStatusError("PRIVATE", url=URL, status_code=503)

    monkeypatch.setattr(anac, "fetch_json_get", fail)
    assert anac.fetch_notice_detail("notice?token=PRIVATE") is None
    assert "PRIVATE" not in caplog.text
    assert "http_503" in caplog.text


@pytest.mark.parametrize(
    "error",
    [HttpTransportError("timeout", url=URL), HttpStatusError("down", url=URL, status_code=503)],
)
def test_outage_does_not_discard_a_resumable_window(tmp_path, monkeypatch, error):
    from arch_competition_ops.collectors import ted

    write_source_catalog(tmp_path, "ted_design_notices")
    settings = Settings(root=tmp_path, ai_candidate_cap=1, ai_enabled=False)
    calls = []
    offline = False

    def fetch(url, body):
        token = body.get("iterationNextToken")
        calls.append(token)
        if offline:
            raise error
        return {
            "notices": [{"publication-number": "two" if token else "one"}],
            "iterationNextToken": "next" if not token else None,
        }

    monkeypatch.setattr(ted, "_default_fetch_json", fetch)

    def run():
        return ingest_source(settings, source_id="ted_design_notices", collect_only=True)

    run()
    offline = True
    with pytest.raises(IngestError):
        run()
    offline = False
    run()
    assert calls == [None, "next", "next"]
    with connect(settings.resolve_path(settings.db)) as cx:
        assert cx.execute("SELECT count(*) FROM items").fetchone()[0] == 2


@pytest.mark.parametrize(
    ("family", "malformed_json"),
    [
        ("ggzy_public_notices", False),
        ("boamp_design_notices", False),
        ("ggzy_public_notices", True),
    ],
)
def test_invalid_later_listing_keeps_prior_rows_and_retries_the_failed_page(
    tmp_path, monkeypatch, family, malformed_json
):
    from support import REPO_ROOT

    from arch_competition_ops.collectors import boamp
    from arch_competition_ops.collectors.ggzy import collect as ggzy
    from arch_competition_ops.config_loader import load_source_catalog

    source = next(
        s for s in load_source_catalog(Settings(root=REPO_ROOT)).sources if s.source_id == family
    )
    write_source_catalog(tmp_path)
    (tmp_path / "config/sources.yml").write_text(
        yaml.safe_dump({"sources": [source.model_dump()]}), encoding="utf-8"
    )
    settings = Settings(root=tmp_path, ai_enabled=False)
    bad_page = True
    calls = []
    if family == "ggzy_public_notices":
        from arch_competition_ops.collectors.ggzy import fetch

        monkeypatch.setattr(fetch, "LISTING_PAGE_SIZE", 1)

        def listing(url, data):
            page = int(data["PAGENUMBER"])
            calls.append(page)
            if page == 2 and bad_page:
                return '{"data":' if malformed_json else '{"code":500,"data":null}'
            rows = [{"id": str(page), "title": "Project", "url": f"/{page}"}] if page <= 2 else []
            return json.dumps({"code": 200, "data": {"records": rows}})

        monkeypatch.setattr(ggzy, "default_fetch_list", listing)
        monkeypatch.setattr(ggzy, "make_page_fetcher", lambda _: lambda url: "Project")
    else:
        from urllib.parse import parse_qs, urlsplit

        monkeypatch.setattr(boamp, "PAGE_SIZE", 1)

        def records(url):
            page = int(parse_qs(urlsplit(url).query)["offset"][0]) + 1
            calls.append(page)
            if page == 2 and bad_page:
                return {"error_code": "service_unavailable"}
            rows = (
                [
                    {
                        "idweb": str(page),
                        "dateparution": clock.today().isoformat(),
                        "objet": "Project",
                    }
                ]
                if page <= 2
                else []
            )
            return {"results": rows}

        monkeypatch.setattr(boamp, "_default_fetch_json", records)

    def run():
        return ingest_source(settings, source_id=family, collect_only=True)

    with pytest.raises(IngestError, match="ListingResponseError|JSONDecodeError"):
        run()
    with connect(settings.resolve_path(settings.db)) as cx:
        assert cx.execute("SELECT count(*) FROM items").fetchone()[0] == 1
    with pytest.raises(IngestError, match="ListingResponseError|JSONDecodeError"):
        run()
    bad_page = False
    run()
    assert calls == [1, 2, 2, 2, 3]
    with connect(settings.resolve_path(settings.db)) as cx:
        assert cx.execute("SELECT count(*) FROM items").fetchone()[0] == 2


@pytest.mark.parametrize("saved_cursor", ["", "3:0"])
def test_ggzy_stops_at_the_listing_limit_and_restarts_a_position_beyond_it(
    tmp_path, monkeypatch, saved_cursor
):
    from support import REPO_ROOT

    from arch_competition_ops.collectors.ggzy import collect as ggzy
    from arch_competition_ops.collectors.ggzy import fetch
    from arch_competition_ops.config_loader import load_source_catalog

    catalog = load_source_catalog(Settings(root=REPO_ROOT)).sources
    source = next(s for s in catalog if s.source_id == "ggzy_public_notices")
    write_source_catalog(tmp_path)
    (tmp_path / "config/sources.yml").write_text(
        yaml.safe_dump({"sources": [source.model_dump()]}), encoding="utf-8"
    )
    settings = Settings(root=tmp_path, ai_enabled=False)
    calls = []

    def listing(url, data):
        page = int(data["PAGENUMBER"])
        calls.append(page)
        if page > 2:
            # The live answer to page 51 when the query reports 50 pages.
            return '{"code":804,"message":"refine the query","data":null}'
        row = {
            "id": str(page),
            "title": "Project",
            "url": f"/{page}",
            "publishTime": clock.today().isoformat(),
        }
        return json.dumps({"code": 200, "data": {"records": [row], "pages": 2}})

    monkeypatch.setattr(fetch, "LISTING_PAGE_SIZE", 1)
    monkeypatch.setattr(ggzy, "default_fetch_list", listing)
    monkeypatch.setattr(ggzy, "make_page_fetcher", lambda _: lambda url: "Project")
    db = initialize_database(settings)
    if saved_cursor:
        backlog.collection_window(db, "ggzy_public_notices", clock.today().isoformat(), 9, 7, True)
        with connect(db) as cx:
            cx.execute("UPDATE collection_resume SET cursor=?", (saved_cursor,))
            cx.commit()

    ingest_source(settings, source_id="ggzy_public_notices", collect_only=True)

    assert calls == ([3, 1, 2] if saved_cursor else [1, 2])
    with connect(db) as cx:
        assert cx.execute("SELECT count(*) FROM items").fetchone()[0] == 2
        assert not cx.execute("SELECT * FROM collection_resume").fetchall()


@pytest.mark.parametrize("code", ["http_400", "http_404"])
def test_invalid_model_or_request_pauses_the_batch_and_reports_a_failure(
    workspace, monkeypatch, code
):
    settings, source, db = workspace

    def rejected(*args, **kwargs):
        raise ScreeningPaused(code)

    monkeypatch.setattr(service, "assess_document", rejected)
    result = ingest_source(settings, source_id=source.source_id, collected_documents=[DOC])
    assert result.batch_paused
    assert [failure.error for failure in result.failures] == [code]
    with connect(db) as cx:
        assert tuple(cx.execute("SELECT status,attempts FROM items").fetchone()) == ("queued", 0)


@pytest.mark.parametrize("format_name", ["uk_ocds", "pcsp_atom", "ted"])
def test_linked_listings_return_completed_pages_when_a_later_fetch_fails(format_name):
    from arch_competition_ops.collectors import pcsp, ted, uk_ocds
    from arch_competition_ops.collectors.pagination import track_pages

    first, second = "https://source.example/first", "https://source.example/second"
    calls = []
    failure = HttpTransportError("unavailable", url=second)

    def fetch(page, body=None):
        if body is not None:
            page = body.get("iterationNextToken") or first
        calls.append(page)
        if page == second:
            raise failure
        if format_name == "pcsp_atom":
            return (
                '<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>one</id></entry>'
                f'<link rel="next" href="{second}"/></feed>'
            )
        if format_name == "ted":
            return {"notices": [{"publication-number": "one"}], "iterationNextToken": second}
        return {"releases": [{"id": "one"}], "links": {"next": second}}

    def read():
        if format_name == "pcsp_atom":
            return list(pcsp._feed_entries(fetch, first, "2026-11-15"))
        if format_name == "ted":
            return ted._search(fetch, "example", page_size=1)
        return list(uk_ocds.iter_ocds_releases(first, fetch))

    with track_pages(5, 10, None, "") as progress:
        assert len(read()) == 1
        assert progress.interrupted is failure
        assert progress.unfinished
    with track_pages(5, 10, None, progress.cursor), pytest.raises(HttpTransportError):
        read()
    assert calls == [first, second, second]
