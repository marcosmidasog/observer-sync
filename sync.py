"""Observer nightly sync: Garmin -> Notion Daily Log, then readiness + stability.

Environment variables:
  NOTION_TOKEN        Notion internal integration secret (required)
  NOTION_DAILY_LOG_DB Daily Log database id (default: the one created for Observer)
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

NOTION_TOKEN = os.environ["NOTION_TOKEN"]
DB_ID = os.environ.get("NOTION_DAILY_LOG_DB", "430791665ed4812c84fadf1f731a3eaf")
TOKEN_DIR = os.path.expanduser(os.environ.get("GARMIN_TOKEN_DIR", "~/.garminconnect"))
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Europe/Madrid"))
SYNC_DAYS = int(os.environ.get("SYNC_DAYS", "3"))
SLEEP_NEED = float(os.environ.get("SLEEP_NEED_HOURS", "7.5"))
MIN_DAYS_FOR_READINESS = 7

NOTION = "https://api.notion.com/v1"
HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}


# ---------------------------------------------------------------- Notion helpers
def notion(method: str, path: str, body: dict | None = None) -> dict:
    for attempt in range(5):
        r = requests.request(method, f"{NOTION}{path}", headers=HEADERS, json=body, timeout=30)
        if r.status_code == 429:
            time.sleep(float(r.headers.get("Retry-After", "1")) + attempt)
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"Notion {method} {path} -> {r.status_code}: {r.text[:500]}")
        time.sleep(0.35)  # stay under ~3 requests/second
        return r.json()
    raise RuntimeError("Notion rate limit kept failing")


def query_rows(since: date) -> dict[str, dict]:
    """Return {YYYY-MM-DD: page} for rows with Date >= since."""
    rows: dict[str, dict] = {}
    body: dict = {
        "filter": {"property": "Date", "date": {"on_or_after": since.isoformat()}},
        "page_size": 100,
    }
    while True:
        res = notion("POST", f"/databases/{DB_ID}/query", body)
        for page in res["results"]:
            d = (page["properties"].get("Date", {}).get("date") or {}).get("start")
            if d:
                rows[d[:10]] = page
        if not res.get("has_more"):
            return rows
        body["start_cursor"] = res["next_cursor"]


def num(page: dict | None, prop: str) -> float | None:
    if not page:
        return None
    p = page["properties"].get(prop)
    if not p:
        return None
    if p["type"] == "number":
        return p["number"]
    if p["type"] == "select":
        return (p["select"] or {}).get("name")
    return None


def upsert_day(rows: dict[str, dict], day: str, props: dict) -> dict:
    page = rows.get(day)
    if page:
        page = notion("PATCH", f"/pages/{page['id']}", {"properties": props})
    else:
        props = {
            "Day": {"title": [{"text": {"content": day}}]},
            "Date": {"date": {"start": day}},
            **props,
        }
        page = notion("POST", "/pages", {"parent": {"database_id": DB_ID}, "properties": props})
    rows[day] = page
    return page


def n(v):  # Notion number value
    return {"number": None if v is None else round(float(v), 1)}


def sel(v):
    return {"select": None if not v else {"name": str(v)}}


def text(v: str):
    return {"rich_text": [{"text": {"content": v[:1900]}}] if v else []}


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
        props = {key: (sel(v) if key == "HRV status" else n(v)) for key, v in data.items()}
        props["Synced at"] = {"date": {"start": now_iso}}
        upsert_day(rows, day, props)
        print(f"synced {day}: " + ", ".join(f"{k}={v}" for k, v in data.items() if v is not None))

    status, reasons, count = readiness(rows, today)
    stab = stability(rows, today)
    upsert_day(rows, today.isoformat(), {
        "Readiness": sel(status),
        "Readiness reasons": text("\n".join(reasons) if reasons else "All signals in your normal range"),
        "Warning count": n(count),
        "Stability": n(stab),
    })
    print(f"today {today}: {status} ({count} warnings), stability {stab}")


if __name__ == "__main__":
    main()
