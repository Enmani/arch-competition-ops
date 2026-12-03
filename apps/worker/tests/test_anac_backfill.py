from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from arch_competition_ops import clock
from arch_competition_ops.bootstrap import initialize_database
from arch_competition_ops.cli import main
from arch_competition_ops.collectors import anac
from arch_competition_ops.http import HttpStatusError
from arch_competition_ops.settings import Settings
from arch_competition_ops.storage.backlog import collection_progress
from arch_competition_ops.storage.connection import connect, write_transaction

SOURCE = "anac_bdncp_contracts"
ROOT = Path(__file__).resolve().parents[3]
OLD = "2026-11-13"
NEXT = "2026-11-14"


def test_anac_cli_rewinds_old_gap_resumes_after_error_and_advances_atomically(
    tmp_path, monkeypatch
):
    cfg = Settings(
        root=ROOT,
        db=tmp_path / "test.sqlite",
        ingest_lock=tmp_path / "ingest.lock",
        anac_candidate_cap=2,
        ai_candidate_cap=1,
        anac_discovery_page_cap=10,
        ai_enabled=False,
    )
    db = initialize_database(cfg)
    monkeypatch.setattr("arch_competition_ops.cli.Settings", lambda: cfg)
    clock.set_today_provider(lambda: date(2026, 11, 15))
    with write_transaction(db) as cx:
        cx.execute(
            "INSERT INTO collection_resume(source_id,date_from,date_to,read_limit,cursor) "
            "VALUES(?,?,?,10,'[9, 3]')",
            (SOURCE, NEXT, "2026-11-15"),
        )
        cx.execute("INSERT INTO collection_coverage_gaps VALUES(?,?,?)", (SOURCE, OLD, NEXT))
        cx.execute("INSERT INTO collection_coverage_gaps VALUES('other',?,?)", (OLD, NEXT))

    calls = []
    interrupt = True

    def fake_fetch(url):
        q = parse_qs(urlsplit(url).query)
        start, end = q["dataPubblicazioneStart"][0], q["dataPubblicazioneEnd"][0]
        page = int(q["page"][0])
        calls.append((start, end, page))
        if start == "13/11/2026" and page == 1 and interrupt:
            raise HttpStatusError("ANAC rejects this page", url=url, status_code=400)
        day = date.fromisoformat(OLD if start.startswith("13") else NEXT)
        rows = ["first", "second"] if page == 0 else ["tail"]
        if day.isoformat() == NEXT:
            rows = []
        return {
            "content": [
                {"idAvviso": key, "dataPubblicazione": f"{day}T08:30:00+00:00"} for key in rows
            ],
            "number": page,
            "last": (page == 1 or not rows),
            "totalPages": 2 if rows else 0,
        }

    monkeypatch.setattr(anac, "_default_fetch_json", fake_fetch)
    assert main(["backfill-anac", "--from", OLD]) == 0
    assert collection_progress(db, SOURCE) == (OLD, "[1, 0]")
    assert main(["backfill-anac"]) == 1
    assert collection_progress(db, SOURCE) == (OLD, "[1, 0]")

    interrupt = False
    assert main(["backfill-anac"]) == 0
    assert collection_progress(db, SOURCE) == (NEXT, "")
    with connect(db) as cx:
        assert [
            tuple(row)
            for row in cx.execute(
                "SELECT source_id,date_from,date_through FROM collection_coverage_gaps "
                "ORDER BY source_id"
            )
        ] == [(SOURCE, NEXT, NEXT), ("other", OLD, NEXT)]
    assert main(["backfill-anac", "--passes", "3"]) == 0
    assert collection_progress(db, SOURCE) == ("2026-11-15", "")
    assert main(["ingest-source", "--source-id", SOURCE, "--collect-only"]) == 0
    assert collection_progress(db, SOURCE) == ("2026-11-15", "")
    assert calls == [
        ("13/11/2026", "13/11/2026", 0),
        ("13/11/2026", "13/11/2026", 1),
        ("13/11/2026", "13/11/2026", 1),
        ("14/11/2026", "14/11/2026", 0),
    ]
    with connect(db) as cx:
        assert (
            cx.execute("SELECT COUNT(*) FROM items WHERE source_id=?", (SOURCE,)).fetchone()[0] == 3
        )
        assert (
            cx.execute(
                "SELECT COUNT(*) FROM collection_coverage_gaps WHERE source_id=?", (SOURCE,)
            ).fetchone()[0]
            == 0
        )
