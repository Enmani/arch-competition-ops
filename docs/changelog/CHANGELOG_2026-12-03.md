---
title: ANAC date and pagination recovery
status: done
updated_at: 2026-12-03
related_docs:
  - CLOUDFLARE_DEPLOY_RUNBOOK.md
---

# 2026-12-03

## ANAC BDNCP recovery

**Changed:** Send both date bounds. Collect one closed day per window and retain the page
and row checkpoint through page limits or errors. Add a bounded, collect-only recovery to
the existing Daily ingest workflow; it updates private worker state without model calls or
D1 publication.

**Why:** ANAC returned HTTP 400 for start-only requests. The same API accepted both bounds;
a single sampled day had 56 pages, so both a date fix and durable pagination are needed.

**Validation:** `uv run pytest -q apps/worker/tests/test_collector_anac.py apps/worker/tests/test_anac_backfill.py`
and `node --test tests/daily-ingest-workflow.test.mjs`. Tests exercise page 56, page and row
resumption, retryable failures, empty days and gap accounting using an isolated SQLite
database. No production recovery has been run.

**Modified files:** ANAC collector, worker discovery/queue/checkpoint code, CLI and settings,
Daily ingest workflow and its guards, recovery tests, and `CLOUDFLARE_DEPLOY_RUNBOOK.md`.
