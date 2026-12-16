"""Sunrise and sunset quality forecasts from Sunsethue (sunsethue.com) for every place in locations.json.

Keeps data/sunsethue.json:
{generated, run, next_update, credits: {used, quota},
 cells: {"-27.75,152.75": {"events": {"2026-12-16 sunset": {type, date, time, quality, quality_text, cloud_cover,
                                                                direction, golden: [from, to], blue: [from, to],
                                                                run, fetched}}}},
 places: {"oxley": "-27.75,152.75", ...}}

How it stays inside the free plan (1,000 credits a day, 5 credits for each sunrise or sunset forecast):
- Sunsethue forecasts on a 0.25-degree grid, so places in the same grid square share one forecast and are
  asked for once (the cell key). Close-together places such as Oxley, Graceville and Jindalee share one.
- Its forecasts change only when its model runs (four times a day), so an event already fetched from the
  latest run is never asked for again.
- Each run spends at most its share of what is left of the day's credits (from the free /usage endpoint):
  the home place first, then events not fetched yet (newly within range), then fresher forecasts for the
  soonest events, so tonight's sunset everywhere is updated before the day after tomorrow's.
- Only events still to come are asked for: their times come from a sun calculation here, not the API.

The API key comes from the SUNSETHUE_API_KEY environment variable (a GitHub secret). With no key the run
says so and stops without failing. Run by .github/workflows/sunsethue.yml after each Sunsethue model run.
"""
import json, math, os, sys, time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCATIONS = os.path.join(ROOT, "locations.json")
OUT = os.path.join(ROOT, "data", "sunsethue.json")
API = "https://api.sunsethue.com"
CREDITS_PER_EVENT = 5   # an event with a Sunsethue forecast (model_data true)
RESERVE = 25            # credits left unspent each day, so a manual run can still check things
RUN_HOURS_UTC = (5, 11, 17, 23)  # when the workflow runs, just after each Sunsethue model run finishes
DAYS_AHEAD = 3          # Sunsethue forecasts about 72 hours ahead
UA = "consolidated-weather (personal weather dashboard)"


def cell_of(lat, lon):
    """The 0.25-degree grid square a point is in, as a key."""
    return f"{math.floor(lat * 4) / 4:.2f},{math.floor(lon * 4) / 4:.2f}"


def sun_time(lat, lon, day, rising):
    """Approximate sunrise or sunset (UTC datetime) for a date; a few minutes out at most, which is all the
    scheduling needs. NOAA's simplified algorithm, zenith 90.833 degrees."""
    n = day.timetuple().tm_yday
    lng_hour = lon / 15
    t = n + ((6 if rising else 18) - lng_hour) / 24
    m = 0.9856 * t - 3.289
    l = (m + 1.916 * math.sin(math.radians(m)) + 0.020 * math.sin(math.radians(2 * m)) + 282.634) % 360
    ra = math.degrees(math.atan(0.91764 * math.tan(math.radians(l)))) % 360
    ra = (ra + (math.floor(l / 90) * 90 - math.floor(ra / 90) * 90)) / 15
    sin_dec = 0.39782 * math.sin(math.radians(l))
    cos_dec = math.cos(math.asin(sin_dec))
    cos_h = (math.cos(math.radians(90.833)) - sin_dec * math.sin(math.radians(lat))) / (cos_dec * math.cos(math.radians(lat)))
    if not -1 <= cos_h <= 1:
        return None
    h = (360 - math.degrees(math.acos(cos_h)) if rising else math.degrees(math.acos(cos_h))) / 15
    ut = (h + ra - 0.06571 * t - 6.622 - lng_hour) % 24
    dt = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(hours=ut)
    # ut wraps at midnight UTC: keep the event on the asked-for day in the place's own (solar) time
    solar = (dt + timedelta(hours=lng_hour)).date()
    if solar > day:
        dt -= timedelta(days=1)
    elif solar < day:
        dt += timedelta(days=1)
    return dt


def local_day_of(utc_dt, tz):
    return utc_dt.astimezone(tz).date()


class Api:
    def __init__(self, key):
        self.s = requests.Session()
        self.s.headers.update({"x-api-key": key, "User-Agent": UA, "Accept": "application/json"})

    def get(self, path, **params):
        for attempt in range(3):
            try:
                r = self.s.get(API + path, params=params, timeout=30)
            except requests.RequestException as e:
                if attempt == 2:
                    raise
                time.sleep(5 * (attempt + 1))
                continue
            try:
                body = r.json()
            except ValueError:
                body = {}
            if r.status_code >= 500 and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            if not r.ok or (isinstance(body, dict) and body.get("status") in (400, 500) and "data" not in body):
                raise ApiError(r.status_code, body)
            return body
        raise ApiError(0, {})


class ApiError(Exception):
    def __init__(self, status, body):
        self.status, self.body = status, body if isinstance(body, dict) else {}
        super().__init__(f"HTTP {status}: {self.body.get('message') or self.body}")

    @property
    def quota(self):
        return "quota" in str(self.body.get("message", "")).lower()


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def tidy_event(d, run, now):
    """The fields the app uses, from one Sunsethue event_data object."""
    m = d.get("magics") or {}
    t = d.get("time")
    return {"type": d.get("type"), "time": t,
            "quality": d.get("quality"), "quality_text": d.get("quality_text"), "cloud_cover": d.get("cloud_cover"),
            "direction": d.get("direction"), "golden": m.get("golden_hour"), "blue": m.get("blue_hour"),
            "model": bool(d.get("model_data")), "run": run, "fetched": now}


def main():
    key = os.environ.get("SUNSETHUE_API_KEY", "").strip()
    if not key:
        print("No SUNSETHUE_API_KEY set, so there is nothing to fetch. Add it as a repository secret to switch this on.")
        return 0
    api = Api(key)
    now = datetime.now(timezone.utc)
    now_s = now.isoformat(timespec="seconds").replace("+00:00", "Z")

    places = [p for p in load_json(LOCATIONS, []) if isinstance(p.get("lat"), (int, float)) and isinstance(p.get("lon"), (int, float))]
    out = load_json(OUT, {})
    cells = out.get("cells") or {}

    # The cells, each with one place standing in for it (the home place first, then the order in locations.json)
    groups = {}
    for p in sorted(places, key=lambda p: not p.get("home")):
        groups.setdefault(cell_of(p["lat"], p["lon"]), p)
    home_cells = {cell_of(p["lat"], p["lon"]) for p in places if p.get("home")}

    # What is left to spend today, split over the runs still to come today (UTC, as Sunsethue counts)
    try:
        u = api.get("/usage")
        used, quota = int(u.get("daily_usage", 0)), int(u.get("daily_quota", 1000))
    except (ApiError, requests.RequestException, ValueError) as e:
        print("Couldn't read today's credit use; assuming none used:", e)
        used, quota = 0, 1000
    runs_left = max(1, sum(1 for h in RUN_HOURS_UTC if h >= now.hour - 1))
    budget = max(0, (quota - used - RESERVE) // runs_left)
    print(f"Credits: {used} of {quota} used today; this run may spend {budget} ({runs_left} runs left today)")

    # The latest model run, so events already fetched from it are skipped (1 credit)
    latest = None
    try:
        latest = api.get("/run-info").get("last_run")
        budget -= 1
    except (ApiError, requests.RequestException) as e:
        print("Couldn't read the latest model run; fetching by age instead:", e)

    # Every event still to come in the next three days, for every cell, soonest first
    tasks = []
    for ck, p in groups.items():
        tz = ZoneInfo(p.get("tz") or "Australia/Brisbane")
        have = (cells.get(ck) or {}).get("events") or {}
        today = now.astimezone(tz).date()
        for k in range(DAYS_AHEAD + 1):
            d = today + timedelta(days=k)
            for typ in ("sunrise", "sunset"):
                when = sun_time(p["lat"], p["lon"], d, typ == "sunrise")
                if when is None or when < now + timedelta(minutes=10) or when > now + timedelta(hours=72):
                    continue
                ek = f"{d.isoformat()} {typ}"
                old = have.get(ek)
                if old and latest and old.get("run") == latest:
                    continue  # already have this run's forecast
                # Home first; then events not fetched at all (newly in range), then refreshes; soonest first in each
                tasks.append(((ck not in home_cells), bool(old), when, ck, p, d, typ, ek))
    tasks.sort(key=lambda t: t[:3])
    print(f"{len(groups)} grid cells for {len(places)} places; {len(tasks)} events could be refreshed")

    got = errors = 0
    run_seen = next_update = None
    for _, _, when, ck, p, d, typ, ek in tasks:
        if budget < CREDITS_PER_EVENT:
            break
        try:
            r = api.get("/event", latitude=f"{p['lat']:.4f}", longitude=f"{p['lon']:.4f}", date=d.isoformat(), type=typ)
        except ApiError as e:
            if e.quota:
                print("Out of credits for today; stopping")
                break
            errors += 1
            print(f"{ck} {ek}: {e}")
            if errors >= 5:
                break
            continue
        except requests.RequestException as e:
            errors += 1
            print(f"{ck} {ek}: {e}")
            if errors >= 5:
                break
            continue
        data = r.get("data") or {}
        budget -= CREDITS_PER_EVENT if data.get("model_data") else 1
        run_seen = r.get("run") or run_seen
        next_update = r.get("next_expected_update") or next_update
        c = cells.setdefault(ck, {"events": {}})
        c["grid"] = r.get("grid_location") or c.get("grid")
        ev = tidy_event(data, r.get("run"), now_s)
        ev["date"] = d.isoformat()
        c["events"][ek] = ev
        got += 1

    # Drop events more than a day old
    for ck, c in cells.items():
        p = groups.get(ck)
        tz = ZoneInfo((p or {}).get("tz") or "Australia/Brisbane")
        keep_from = (now.astimezone(tz).date() - timedelta(days=1)).isoformat()
        c["events"] = {k: v for k, v in sorted((c.get("events") or {}).items()) if k[:10] >= keep_from}
    cells = {ck: c for ck, c in cells.items() if ck in groups and c.get("events")}

    try:
        u = api.get("/usage")
        used, quota = int(u.get("daily_usage", used)), int(u.get("daily_quota", quota))
    except (ApiError, requests.RequestException, ValueError):
        pass

    out = {"generated": now_s, "run": latest or run_seen or out.get("run"), "next_update": next_update or out.get("next_update"),
           "credits": {"used": used, "quota": quota}, "source": "Sunsethue (sunsethue.com)",
           "cells": cells, "places": {p["id"]: cell_of(p["lat"], p["lon"]) for p in places}}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    print(f"Fetched {got} events ({errors} errors); credits now {used} of {quota}")
    # Fail only when nothing at all could be fetched although there was work and credit for it
    return 1 if got == 0 and errors and tasks else 0


if __name__ == "__main__":
    sys.exit(main())
