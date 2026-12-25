"""Day-ahead electricity spot prices -> small JSON files for the app (wedevplay.com/data/spot/).

Sources (only data that may be redistributed commercially):
  * ENTSO-E Transparency Platform (all EU bidding zones) when ENTSOE_TOKEN is set,
  * otherwise Energy-Charts API (Fraunhofer ISE), but ONLY zones whose data is CC BY 4.0
    from Bundesnetzagentur | SMARD.de (checked per response - other zones are skipped).
  * smard.de directly (same prices, same licence) when Energy-Charts does not answer.
  * ECB euro reference rates for local currencies.

Output (--out dir):
  spot/index.json        {"updated", "fx": {"CZK": 25.1, ...}, "zones": [{"id", "updated", "until"}]}
  spot/<ZONE>.json       {"zone", "updated", "source", "start" (unix s), "step" (s), "prices" [EUR/MWh], "days" [30 days]}
  spot/<ZONE>-days.json  {"zone", "updated", "backfilled", "days" [{"d", "avg", "min", "max"}]} - up to LONG_DAYS days,
                         merged with the previously published file (backfilled once with a one-year request).

Usage:  python spot.py --out ../out [--upload]   (settings for --upload: ../pipeline/remote.py)
"""
import argparse
import datetime as dt
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import requests

UA = "ChorewattData/1.0 (+https://wedevplay.com/apps/chorewatt/)"
BERLIN = ZoneInfo("Europe/Berlin")

# Bidding zone id -> ENTSO-E EIC code. Energy-Charts uses the same ids (bzn=...).
ZONES = {
    "CZ": "10YCZ-CEPS-----N",
    "SK": "10YSK-SEPS-----K",
    "DE-LU": "10Y1001A1001A82H",
    "AT": "10YAT-APG------L",
    "PL": "10YPL-AREA-----S",
    "HU": "10YHU-MAVIR----U",
    "SI": "10YSI-ELES-----O",
    "HR": "10YHR-HEP------M",
    "NL": "10YNL----------L",
    "BE": "10YBE----------2",
    "FR": "10YFR-RTE------C",
    "CH": "10YCH-SWISSGRIDZ",
    "IT-North": "10Y1001A1001A73I",
    "DK1": "10YDK-1--------W",
    "DK2": "10YDK-2--------M",
    "SE1": "10Y1001A1001A44P",
    "SE2": "10Y1001A1001A45N",
    "SE3": "10Y1001A1001A46L",
    "SE4": "10Y1001A1001A47J",
    "NO1": "10YNO-1--------2",
    "NO2": "10YNO-2--------T",
    "NO3": "10YNO-3--------J",
    "NO4": "10YNO-4--------9",
    "NO5": "10Y1001A1001A48H",
    "FI": "10YFI-1--------U",
    "EE": "10Y1001A1001A39I",
    "LV": "10YLV-1001A00074",
    "LT": "10YLT-1001A0008Q",
    "ES": "10YES-REE------0",
    "PT": "10YPT-REN------W",
    "RO": "10YRO-TEL------P",
    "BG": "10YCA-BULGARIA-R",
    "GR": "10YGR-HTSO-----Y",
}

# Zones Energy-Charts publishes as CC BY 4.0 (Bundesnetzagentur | SMARD.de), checked 2026-12-03.
# Without an ENTSO-E token only these are requested (the licence is still verified per response).
SMARD_CC_BY = {"CZ", "DE-LU", "AT", "PL", "HU", "SI", "NL", "BE", "FR", "CH", "IT-North", "DK1", "DK2", "SE4", "NO2"}

# smard.de chart ids of the same series (day-ahead, 15 min), matched against the published files 2026-12-25.
SMARD_IDS = {
    "CZ": 261, "DE-LU": 4169, "AT": 4170, "PL": 257, "HU": 262, "SI": 260, "NL": 256, "BE": 4996, "FR": 254,
    "CH": 259, "IT-North": 255, "DK1": 252, "DK2": 253, "SE4": 258, "NO2": 4997,
}

FX = ["CZK", "PLN", "HUF", "SEK", "DKK", "NOK", "CHF", "RON", "BGN"]


HISTORY_DAYS = 30
LONG_DAYS = 400
PUBLIC_URL = os.environ.get("SPOT_PUBLIC_URL", "https://wedevplay.com/data/spot/")


def previous_long(zone):
    """The long daily history published last time ({} if none / not reachable)."""
    try:
        r = requests.get(f"{PUBLIC_URL}{zone}-days.json", headers={"User-Agent": UA}, timeout=30)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        print(f"{zone}: previous history: {e}", file=sys.stderr)
    return {}


def merge_days(*lists, limit=LONG_DAYS):
    """Later lists win for the same date; newest [limit] days, sorted."""
    by = {}
    for lst in lists:
        for d in lst or []:
            by[d["d"]] = d
    return [by[k] for k in sorted(by)][-limit:]


def window():
    """(history start, yesterday 00:00, day after tomorrow 00:00) in Berlin time.
    One request covers the history (daily stats) and the detailed prices."""
    today = dt.datetime.now(BERLIN).replace(hour=0, minute=0, second=0, microsecond=0)
    return today - dt.timedelta(days=HISTORY_DAYS), today - dt.timedelta(days=1), today + dt.timedelta(days=2)


def daily_stats(points, until):
    """[(unix, price)] -> [{"d": "YYYY-MM-DD", "avg", "min", "max"}] per Berlin day, complete days before [until]."""
    days = {}
    for t, p in points:
        if t >= until:
            continue
        days.setdefault(dt.datetime.fromtimestamp(t, BERLIN).date().isoformat(), []).append(p)
    out = []
    for d in sorted(days):
        v = days[d]
        if len(v) < 20:  # incomplete day (needs >= 20 hours or quarters)
            continue
        out.append({"d": d, "avg": round(sum(v) / len(v), 2), "min": round(min(v), 2), "max": round(max(v), 2)})
    return out


def to_grid(points, step=900):
    """[(unix, price)] in any resolution (15/60 min) -> (start, [price per 15 min]) without gaps."""
    points = sorted(points)
    if not points:
        return None, []
    start = points[0][0]
    end = points[-1][0]
    # Hourly data: each value covers 4 quarters.
    res = min((b[0] - a[0] for a, b in zip(points, points[1:])), default=step)
    res = max(step, res)
    end += res
    out = []
    pi = 0
    t = start
    cur = points[0][1]
    while t < end:
        while pi < len(points) and points[pi][0] <= t:
            cur = points[pi][1]
            pi += 1
        out.append(round(cur, 2))
        t += step
    return start, out


def from_entsoe(eic, token, start, end):
    fmt = "%Y%m%d%H%M"
    r = requests.get(
        "https://web-api.tp.entsoe.eu/api",
        params={
            "securityToken": token,
            "documentType": "A44",
            "in_Domain": eic,
            "out_Domain": eic,
            "periodStart": start.astimezone(dt.timezone.utc).strftime(fmt),
            "periodEnd": end.astimezone(dt.timezone.utc).strftime(fmt),
        },
        headers={"User-Agent": UA},
        timeout=60,
    )
    r.raise_for_status()
    root = ET.fromstring(r.content)
    ns = {"n": root.tag.split("}")[0].strip("{")}
    pts = {}
    for ts in root.findall("n:TimeSeries", ns):
        # Some zones publish several classifications; keep the sequence 1 (or the only one).
        for period in ts.findall("n:Period", ns):
            t0 = dt.datetime.strptime(period.find("n:timeInterval/n:start", ns).text, "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc)
            t1 = dt.datetime.strptime(period.find("n:timeInterval/n:end", ns).text, "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc)
            res = period.find("n:resolution", ns).text
            sec = {"PT15M": 900, "PT30M": 1800, "PT60M": 3600}[res]
            n = int((t1 - t0).total_seconds() // sec)
            vals = {}
            for p in period.findall("n:Point", ns):
                vals[int(p.find("n:position", ns).text)] = float(p.find("n:price.amount", ns).text)
            last = None
            for i in range(1, n + 1):  # curve type A03: missing positions repeat the previous value
                last = vals.get(i, last)
                if last is not None:
                    pts.setdefault(int(t0.timestamp()) + (i - 1) * sec, last)
    return sorted(pts.items())


def from_energy_charts(zone, start, end):
    for attempt in range(4):
        r = requests.get(
            "https://api.energy-charts.info/price",
            params={"bzn": zone, "start": start.isoformat(), "end": end.isoformat()},
            headers={"User-Agent": UA},
            timeout=60,
        )
        if r.status_code == 429:
            time.sleep(20 * (attempt + 1))
            continue
        if r.status_code == 404:
            return None
        r.raise_for_status()
        d = r.json()
        if "CC BY" not in d.get("license_info", ""):
            return None  # not licensed for redistribution
        return [(t, p) for t, p in zip(d["unix_seconds"], d["price"]) if p is not None and t < end.timestamp()]
    raise RuntimeError("energy-charts rate limit")


def from_smard(zone, start, end):
    """The original source of the CC BY zones. The site serves one file per week, keyed by its Monday (ms)."""
    base = f"https://www.smard.de/app/chart_data/{SMARD_IDS[zone]}/DE/"

    def get(name):
        r = requests.get(base + name, headers={"User-Agent": UA}, timeout=30)
        r.raise_for_status()
        return r.json()

    weeks = sorted(get("index_quarterhour.json")["timestamps"])
    lo, hi = start.timestamp(), end.timestamp()
    pts = {}
    for i, w in enumerate(weeks):
        week_end = weeks[i + 1] / 1000 if i + 1 < len(weeks) else float("inf")
        if w / 1000 >= hi or week_end <= lo:
            continue
        for t, p in get(f"{SMARD_IDS[zone]}_DE_quarterhour_{w}.json")["series"]:
            if p is not None and lo <= t / 1000 < hi:
                pts[t // 1000] = p
    return sorted(pts.items())


def previous_index():
    """The index published last time, None when it cannot be read."""
    try:
        r = requests.get(f"{PUBLIC_URL}index.json", headers={"User-Agent": UA}, timeout=30)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print(f"previous index: {e}", file=sys.stderr)
        return None


def fx_rates():
    r = requests.get("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml", headers={"User-Agent": UA}, timeout=30)
    r.raise_for_status()
    out = {}
    for el in ET.fromstring(r.content).iter():
        cur = el.attrib.get("currency")
        if cur in FX:
            out[cur] = float(el.attrib["rate"])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="../out")
    ap.add_argument("--upload", action="store_true")
    ap.add_argument("--zones", help="comma separated subset")
    args = ap.parse_args()
    token = os.environ.get("ENTSOE_TOKEN", "").strip()
    hist_start, start, end = window()
    now = int(time.time())
    outdir = os.path.join(args.out, "spot")
    os.makedirs(outdir, exist_ok=True)
    files = {}
    index = []
    failed = []
    ec_errors = 0  # after two failures in a row Energy-Charts is skipped for the rest of the run
    zones = args.zones.split(",") if args.zones else [z for z in ZONES if token or z in SMARD_CC_BY]
    for zone in zones:
        try:
            if token:
                pts, src = from_entsoe(ZONES[zone], token, hist_start, end), "ENTSO-E Transparency Platform"
            else:
                pts, src = None, "Bundesnetzagentur | SMARD.de (CC BY 4.0) via Energy-Charts"
                if ec_errors < 2:
                    try:
                        pts = from_energy_charts(zone, hist_start, end)
                        ec_errors = 0
                        time.sleep(6)  # be polite, the API rate-limits bursts
                    except Exception as e:
                        ec_errors += 1
                        print(f"{zone}: energy-charts: {e}", file=sys.stderr)
                if not pts and zone in SMARD_IDS:
                    pts, src = from_smard(zone, hist_start, end), "Bundesnetzagentur | SMARD.de (CC BY 4.0)"
        except Exception as e:  # one zone must not break the others
            print(f"{zone}: {e}", file=sys.stderr)
            failed.append(zone)
            continue
        if not pts:
            print(f"{zone}: no licensed data")
            continue
        # Daily history up to today (today is complete once published), detailed prices from yesterday.
        days = daily_stats(pts, (start + dt.timedelta(days=2)).timestamp())
        t0, prices = to_grid([x for x in pts if x[0] >= start.timestamp()])
        if not prices:
            print(f"{zone}: no recent data")
            continue
        doc = {"zone": zone, "updated": now, "source": src, "start": t0, "step": 900, "prices": prices, "days": days}
        files[f"{zone}.json"] = json.dumps(doc, separators=(",", ":"))
        # Long history (PRO: 12 months): previous file + today's 30 days; one-off backfill of a year.
        prev = previous_long(zone)
        backfill = []
        backfilled = bool(prev.get("backfilled"))
        if not backfilled:
            try:
                year_start = hist_start - dt.timedelta(days=365 - HISTORY_DAYS)
                if token:
                    old = from_entsoe(ZONES[zone], token, year_start, hist_start)
                else:
                    old = from_energy_charts(zone, year_start, hist_start)
                    time.sleep(6)
                backfill = daily_stats(old or [], hist_start.timestamp())
                backfilled = True
                print(f"{zone}: backfilled {len(backfill)} days")
            except Exception as e:
                print(f"{zone}: backfill: {e}", file=sys.stderr)
        long_days = merge_days(prev.get("days"), backfill, days)
        files[f"{zone}-days.json"] = json.dumps(
            {"zone": zone, "updated": now, "backfilled": backfilled, "days": long_days},
            separators=(",", ":"),
        )
        index.append({"id": zone, "updated": now, "until": t0 + 900 * len(prices)})
        print(f"{zone}: {len(prices)} quarters until {dt.datetime.fromtimestamp(t0 + 900 * len(prices), BERLIN)}")
    if not index:
        sys.exit("no zones")  # nothing new: keep what is published
    try:
        fx = fx_rates()
    except Exception as e:
        print(f"fx: {e}", file=sys.stderr)
        fx = {}
    if failed or not fx:
        # Zones (and rates) that failed now keep their published entry; their files are still on the server.
        prev = previous_index()
        if prev is None:
            sys.exit("incomplete data and the published index cannot be read")
        index += [z for z in prev.get("zones", []) if z["id"] in failed]
        fx = fx or prev.get("fx", {})
    files["index.json"] = json.dumps({"updated": now, "fx": fx, "zones": index}, separators=(",", ":"))
    for name, body in files.items():
        with open(os.path.join(outdir, name), "w", encoding="utf-8") as f:
            f.write(body)
    if args.upload:
        upload(files)


def upload(files):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pipeline"))
    from remote import Remote, verify_live

    remote = Remote()
    # index.json last, so the app never sees an index pointing to missing data
    for name in sorted(files, key=lambda n: n == "index.json"):
        remote.put_bytes(files[name].encode(), f"spot/{name}")
    remote.close()
    verify_live("spot/index.json", files["index.json"].encode())


if __name__ == "__main__":
    main()
