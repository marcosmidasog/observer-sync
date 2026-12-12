"""Observer nightly sync: Garmin -> Google Sheets Daily Log, then readiness + stability.

Environment variables:
  OBSERVER_API_URL    URL of the "Observer API" Apps Script web app (required)
  OBSERVER_KEY        secret key from the Config tab of the sheet (required)
  GARMIN_TOKEN_DIR    folder holding garmin_tokens.json (default ~/.garminconnect)
  TZ_NAME             your time zone (default Europe/Madrid)
  SYNC_DAYS           how many recent days to (re)sync (default 3; use 30 for a backfill)
  SLEEP_NEED_HOURS    your nightly sleep need (default 7.5)

Only Garmin fields and computed fields are written. Your check-in fields
(ratings, crash, tags, notes) are never touched by this script.
"""
from __future__ import annotations

import math
import os
import statistics
import sys
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from garminconnect import Garmin

API_URL = os.environ["OBSERVER_API_URL"]
API_KEY = os.environ["OBSERVER_KEY"]
TOKEN_DIR = os.path.expanduser(os.environ.get("GARMIN_TOKEN_DIR", "~/.garminconnect"))
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Europe/Madrid"))
SYNC_DAYS = int(os.environ.get("SYNC_DAYS", "3"))
SLEEP_NEED = float(os.environ.get("SLEEP_NEED_HOURS", "7.5"))
MIN_DAYS_FOR_READINESS = 7


# ---------------------------------------------------------------- Sheets API helpers
def api(action: str, **params) -> object:
    """Call the Observer Apps Script web app and return its data."""
    last = None
    for attempt in range(4):
        try:
            r = requests.post(API_URL, json={"key": API_KEY, "action": action, **params}, timeout=90)
            r.raise_for_status()
            res = r.json()
        except (requests.RequestException, ValueError) as e:
            last = e
            time.sleep(3 * (attempt + 1))
            continue
        if not res.get("ok"):
            raise RuntimeError(f"Observer API {action}: {res.get('error')}")
        return res.get("data")
    raise RuntimeError(f"Observer API {action} kept failing: {last}")


def query_rows(since: date) -> dict[str, dict]:
    """Return {YYYY-MM-DD: row} for rows with Date >= since."""
    return {r["Date"]: r for r in api("getHistory", since=since.isoformat()) or [] if r.get("Date")}


def num(row: dict | None, prop: str):
    if not row:
        return None
    v = row.get(prop)
    return None if v == "" else v


def upsert_day(rows: dict[str, dict], day: str, fields: dict) -> None:
    api("saveDay", date=day, fields=fields)
    rows.setdefault(day, {"Date": day}).update(fields)


def n(v):
    return None if v is None else round(float(v), 1)


# ---------------------------------------------------------------- Garmin
def safe(fn, *args):
    try:
        return fn(*args)
    except Exception as e:  # one missing metric should not stop the sync
        print(f"  ! {fn.__name__}{args}: {e}", file=sys.stderr)
        return None


def garmin_day(g: Garmin, day: str) -> dict:
    out: dict = {}
    hrv = safe(g.get_hrv_data, day) or {}
    s = hrv.get("hrvSummary") or {}
    base = s.get("baseline") or {}
    out["HRV last night"] = s.get("lastNightAvg")
    out["HRV 7d avg"] = s.get("weeklyAvg")
    out["HRV status"] = s.get("status")
    out["HRV baseline low"] = base.get("balancedLow")
    out["HRV baseline high"] = base.get("balancedUpper")

    sleep = (safe(g.get_sleep_data, day) or {}).get("dailySleepDTO") or {}
    secs = sleep.get("sleepTimeSeconds")
    out["Sleep hours"] = secs / 3600 if secs else None
    out["Sleep score"] = (((sleep.get("sleepScores") or {}).get("overall")) or {}).get("value")

    stats = safe(g.get_stats, day) or {}
    out["Resting HR"] = stats.get("restingHeartRate")
    stress = stats.get("averageStressLevel")
    out["Avg stress"] = stress if stress is not None and stress >= 0 else None
    out["Steps"] = stats.get("totalSteps")
    out["Body Battery at wake"] = stats.get("bodyBatteryAtWakeTime") or stats.get("bodyBatteryHighestValue")

    tr = safe(g.get_training_readiness, day)
    if isinstance(tr, list):
        tr = tr[0] if tr else None
    out["Training readiness"] = (tr or {}).get("score")
    return out


# ---------------------------------------------------------------- computed fields
def mean(xs):
    xs = [x for x in xs if x is not None]
    return statistics.fmean(xs) if xs else None


def series(rows, days, prop):
    return [num(rows.get(d.isoformat()), prop) for d in days]


def readiness(rows: dict, today: date) -> tuple[str, list[str], int]:
    back = lambda k: today - timedelta(days=k)
    with_data = [d for d in rows if num(rows[d], "Resting HR") is not None and d < today.isoformat()]
    if len(with_data) < MIN_DAYS_FOR_READINESS:
        return "Calibrating", [f"Learning your normal ({len(with_data)}/{MIN_DAYS_FOR_READINESS} days)"], 0

    t, y = rows.get(today.isoformat()), rows.get(back(1).isoformat())
    reasons: list[str] = []

    # 1. HRV vs baseline
    status, hrv7, low = num(t, "HRV status"), num(t, "HRV 7d avg"), num(t, "HRV baseline low")
    if status in ("LOW", "POOR", "UNBALANCED") or (hrv7 and low and hrv7 < low):
        reasons.append(f"HRV below your normal range ({status or 'low 7-day avg'})")

    # 2. Resting HR up 5+ bpm for 2 mornings
    rhr_base = mean(series(rows, [back(k) for k in range(2, 32)], "Resting HR"))
    rt, ry = num(t, "Resting HR"), num(y, "Resting HR")
    if rhr_base and rt and ry and rt >= rhr_base + 5 and ry >= rhr_base + 5:
        reasons.append(f"Resting HR {rt:.0f} vs normal {rhr_base:.0f} for 2 days")

    # 3. Sleep debt over 3 nights
    sl = [x for x in series(rows, [back(k) for k in range(0, 3)], "Sleep hours") if x is not None]
    if len(sl) == 3 and sum(sl) < 3 * SLEEP_NEED - 3:
        reasons.append(f"Sleep debt: {3 * SLEEP_NEED - sum(sl):.1f} h over 3 nights")

    # 4. Body Battery low at wake 2 days running
    bt, by = num(t, "Body Battery at wake"), num(y, "Body Battery at wake")
    if bt is not None and by is not None and bt < 50 and by < 50:
        reasons.append(f"Body Battery at wake {bt:.0f} and {by:.0f}")

    # 5. Garmin stress 3-day average 20% above normal
    st3 = mean(series(rows, [back(k) for k in range(1, 4)], "Avg stress"))
    st30 = mean(series(rows, [back(k) for k in range(4, 34)], "Avg stress"))
    if st3 and st30 and st3 > st30 * 1.2:
        reasons.append(f"Body stress {st3:.0f} vs normal {st30:.0f}")

    # 6. Self-rated energy + clarity down 1+ point for 2 days
    def ec(d):
        return mean([num(rows.get(d.isoformat()), "Energy"), num(rows.get(d.isoformat()), "Clarity")])

    ec14 = mean([ec(back(k)) for k in range(3, 17)])
    e1, e2 = ec(back(1)), ec(back(2))
    if ec14 and e1 is not None and e2 is not None and e1 <= ec14 - 1 and e2 <= ec14 - 1:
        reasons.append("Your energy and clarity ratings dropped 2 days in a row")

    # 7. Self-rated stress high 2 of last 3 days
    ss = [x for x in series(rows, [back(k) for k in range(1, 4)], "Stress") if x is not None]
    if sum(1 for x in ss if x >= 4) >= 2:
        reasons.append("You rated stress high on 2 of the last 3 days")

    count = len(reasons)
    status = "Green" if count <= 1 else "Yellow" if count == 2 else "Red"
    return status, reasons, count


def rmssd(xs: list[float]) -> float | None:
    if len(xs) < 4:
        return None
    diffs = [(b - a) ** 2 for a, b in zip(xs, xs[1:])]
    return math.sqrt(statistics.fmean(diffs))


def stability(rows: dict, today: date) -> float | None:
    """0-100. High = steady. Based on day-to-day swings (RMSSD) of mood, energy
    and clarity over 7 days, blended 25% with HRV steadiness when available."""
    days = [today - timedelta(days=k) for k in range(6, -1, -1)]
    parts = []
    for prop in ("Mood", "Energy", "Clarity"):
        vals = [v for v in series(rows, days, prop) if v is not None]
        r = rmssd(vals)
        if r is not None:
            parts.append(r)
    if not parts:
        return None
    mood_stab = 100 * (1 - min(statistics.fmean(parts) / 2.0, 1))

    hrv = [v for v in series(rows, days, "HRV last night") if v]
    if len(hrv) >= 4:
        cv = statistics.pstdev(hrv) / statistics.fmean(hrv)
        hrv_stab = 100 * (1 - min(cv / 0.25, 1))
        return round(0.75 * mood_stab + 0.25 * hrv_stab)
    return round(mood_stab)


# ---------------------------------------------------------------- main
def main() -> None:
    today = datetime.now(TZ).date()
    g = Garmin()
    g.login(TOKEN_DIR)

    rows = query_rows(today - timedelta(days=max(SYNC_DAYS, 40)))
    now_iso = datetime.now(TZ).isoformat(timespec="minutes")

    for k in range(SYNC_DAYS - 1, -1, -1):
        day = (today - timedelta(days=k)).isoformat()
        data = garmin_day(g, day)
        fields = {key: (v or None if key == "HRV status" else n(v)) for key, v in data.items()}
        fields["Synced at"] = now_iso
        upsert_day(rows, day, fields)
        print(f"synced {day}: " + ", ".join(f"{k}={v}" for k, v in data.items() if v is not None))

    status, reasons, count = readiness(rows, today)
    stab = stability(rows, today)
    upsert_day(rows, today.isoformat(), {
        "Readiness": status,
        "Readiness reasons": "\n".join(reasons) if reasons else "All signals in your normal range",
        "Warning count": count,
        "Stability": n(stab),
    })
    print(f"today {today}: {status} ({count} warnings), stability {stab}")


if __name__ == "__main__":
    main()
