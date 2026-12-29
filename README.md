# Export Explorer data job (public USDA data only, no keys)

Files to add to the public lrp-data repository (same place as the LRP daily feed):
- `export_data/build_export_data.py`   the build script
- `export_data/first_published_seed.csv`   first-published weekly values for Dec 3, 10, 17 and 24 (copied to data/exports on the first run)
- `.github/workflows/export-data.yml`   the schedule

It writes into `data/exports/` (latest.json, inspections_*.json, destinations_*.json, first_published.csv, status.json).

Schedule: Monday and Tuesday at 10:30, 11:30 and 12:30 Central (winter; an hour later in summer). A run that finds nothing new does nothing.
The last Tuesday run fails (red, GitHub emails the repo owner) if the week is still missing.
A failed check (FGIS totals not matching the AMS Monday report, a missing or duplicated week, a current-year week changed by more than 25%) writes nothing.

First run: Actions tab, "Update export inspection data", Run workflow (force = false is fine; the first run publishes because no data exists yet).

Nothing client-related and no keys are involved. Only public USDA files are downloaded.

## Export Sales (Thursday job)
Add `export_data/build_sales_data.py` and `.github/workflows/sales-data.yml` to the repo (it also uses `build_export_data.py` in the same folder).
Create the secret: repo Settings > Secrets and variables > Actions > New repository secret, name `FAS_API_KEY`, value = your free USDA FAS key.
First run: Actions tab > "Update export sales data" > Run workflow (tick force). It writes `data/exports/sales_*.json`.
