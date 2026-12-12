# observer-sync

Syncs Garmin health data into the Observer Google Sheet ("Observer data", tab Daily Log) three times a day, then calculates the day's readiness (green/yellow/red) and the 7-day stability index.

The sheet is reached through a small Apps Script web app (`apps-script/Code.gs`), which the Lovable app also uses. The secret key lives in cell B1 of the sheet's Config tab.

Setup:
1. In the sheet: Extensions > Apps Script, paste `apps-script/Code.gs`, then Deploy > New deployment > Web app (Execute as: Me, Who has access: Anyone). Copy the web app URL.
2. On your computer (Python 3.12+): `pip install -r requirements.txt` then `python first_login.py`.
3. Repo Settings > Secrets and variables > Actions: add `GARMIN_TOKENS_B64` (printed by first_login.py), `OBSERVER_API_URL` (web app URL) and `OBSERVER_KEY` (Config!B1 of the sheet).
4. Optional variables: `TZ_NAME` (default Europe/Madrid), `SLEEP_NEED_HOURS` (default 7.5).
5. Actions > Observer Garmin sync > Run workflow with `30` days for a backfill.

Never commit the `garmin_tokens/` folder.
