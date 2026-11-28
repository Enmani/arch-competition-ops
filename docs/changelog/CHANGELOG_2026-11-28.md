---
title: Daily ingest recovery
status: done
updated_at: 2026-11-28
related_docs:
  - docs/ARCHITECTURE.md
  - CLOUDFLARE_DEPLOY_RUNBOOK.md
---

## Recovery from interrupted daily collection

### Changed

French notice paging now resumes within a publication day. Interrupted JSON and Atom listings retain earlier pages and the failed page position. A temporary detail failure keeps the original listing for retry. The China listing offers 50 pages and answers later pages with code 804, so a read ends at the last offered page and a saved position beyond it restarts from page 1. Repeated provider request failures stop further submissions. A truncated title translation leaves that group pending and the remaining groups can still run within the existing limit. The cloud job reserves time for publication and backup. Large backups span multiple verified objects. Each backup is a compacted copy, the text of notices that are never read again is cleared at the daily cleanup, and old generations are pruned once the kept backups would pass 5 GiB. Web builds bundle the existing typefaces to avoid depending on a remote font response.

### Why

The daily runs repeatedly lost collection progress. The compressed state was approaching the upload limit. In the 28 November state, the stored text of completed and closed notices was about a third of the 1.6 GB database; clearing it and compacting a copy reduced the compressed backup from 254 MB to 167 MB. The cloud runbook describes restoration and compatibility with older generations.

### Validation

Run `npm run check`. Collector, screening, workflow and backup regressions use local fixtures. The BOAMP records API returned all 2,281 notices in the 21–27 November window during a resumed read. Two live collect-only batches of all 24 sources ran without model calls; the second ended with only the SCP (HTTP 503) and GETS (HTTP 403) failures. The production web build also runs with the malformed remote font response from the historical CI failure simulated locally. The bundled fonts and their licenses come from [Google Fonts](https://github.com/google/fonts/tree/5026800714d07231937d92eb4cceabf06e05d74e/ofl).

### Modified Files

Worker changes are under `apps/worker/src/arch_competition_ops/` and `apps/worker/tests/`. The [daily workflow](../../.github/workflows/daily-ingest.yml), [time calculation](../../scripts/ingest-time-budget.mjs), [backup command](../../scripts/cloud-state.mjs) and [archive handling](../../scripts/lib/state-archive.mjs) have coverage under `tests/`.
