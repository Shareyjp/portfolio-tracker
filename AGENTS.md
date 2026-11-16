# Development notes

- Use Python 3.12 or later. Run `python -m unittest discover -s tests -v` after changes to data handling, backfills, calculations, or launchers. Tests use temporary accounts and mocked market responses.
- `portfolio.json` is the local account; `data/daily.jsonl` contains original daily records. `reports/` is generated output. Never infer historical holdings or trades from current shares.
- Back up existing account/data files with `record_store.backup_file` before a migration or correction. Preserve every revision and use the existing file lock and atomic-write helpers.
- A market backfill must not apply automatic investments or turn missing balances/prices into zero. Confirmed NAVs and intraday estimates need distinct labels and dates.
- Public commits contain code, sample configuration, tests and general documentation. Keep actual accounts, research journals, reports, backups and credentials out of commits.
- Review changes against a clean checkout. Do not run a real `close` command as a smoke test: it can book configured off-exchange contributions. Use temporary data or mocks.
- Keep the macOS `.command` launchers and Bash `.sh` launchers consistent. Existing working Python environments should be reused; broken ones should be backed up before replacement.
