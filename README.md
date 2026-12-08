# observer-sync

Syncs Garmin health data into the Observer Notion Daily Log three times a day, then calculates the day's readiness (green/yellow/red) and the 7-day stability index.

Setup:
1. On your computer (Python 3.12+): `pip install -r requirements.txt` then `python first_login.py`.
2. Repo Settings > Secrets and variables > Actions: add `GARMIN_TOKENS_B64` (printed by first_login.py) and `NOTION_TOKEN` (Notion integration secret).
3. Optional variables: `TZ_NAME` (default Europe/Madrid), `SLEEP_NEED_HOURS` (default 7.5).
4. Actions > Observer Garmin sync > Run workflow with `30` days for the first backfill.

Never commit the `garmin_tokens/` folder.
