# Development notes

- Use Python 3.12 or later. Run `python -m unittest discover -s tests -v` after changes to data handling, backfills, calculations, or launchers. Tests use temporary accounts and mocked market responses.
- `portfolio.json` is the local account; `data/daily.jsonl` contains original daily records. `reports/` is generated output. Never infer historical holdings or trades from current shares.
- Back up existing account/data files with `record_store.backup_file` before a migration or correction. Preserve every revision and use the existing file lock and atomic-write helpers.
- A market backfill must not apply automatic investments or turn missing balances/prices into zero. Confirmed NAVs and intraday estimates need distinct labels and dates.
- Public commits contain code, sample configuration, tests and general documentation. Keep actual accounts, research journals, reports, backups and credentials out of commits.
- Review changes against a clean checkout. Do not run a real `close` command as a smoke test: it writes private account snapshots. Use temporary data or mocks.
- Keep the macOS `.command` launchers and Bash `.sh` launchers consistent. Existing working Python environments should be reused; broken ones should be backed up before replacement.
- Confirmed ledger events and materialized balances must remain in one atomic account document. Quotes and pending investment plans must never create fills. Validate the entire batch before applying, deduplicate by source/id, and preserve reversals as events.
- Accounts without a real ledger retain scheduled off-exchange estimates at close. Record each provisional addition in the same account document, reconcile only with its exact-date confirmed NAV, and preserve the invested cost basis. This is a simulation, never a confirmed broker fill; real-ledger accounts skip it. Viewing quotes may reconcile existing additions but cannot create new ones. Never reconstruct legacy additions without per-event records.
- Use Chinese commit titles and numbered Chinese bodies explaining concrete behavior changes and validation results.
- Keep direct dependency constraints and CI checks aligned when updating requirements.
