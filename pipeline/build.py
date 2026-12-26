"""Weather map data pipeline.

Downloads the newest open weather data, turns it into small map overlay images and
uploads them (plus manifest.json) to the web host the app reads from.

Sources
  * Satellite clouds: NOAA GMGSI global geostationary IR mosaic (hourly, ~8 km,
    Mercator grid), public bucket noaa-gmgsi-pds.  NOAA open data, attribution.
  * Forecast: ECMWF IFS open data 0.25 deg (CC BY 4.0): 10u/10v wind, 2t temperature,
    tp precipitation, ttr outgoing thermal radiation (clouds as a satellite would see them).

Output layout (relative to the data root, e.g. https://wedevplay.com/data/)
  manifest.json
  sat/<YYYYMMDDHH>_<col><row>.webp         white clouds with alpha, Mercator chunks
                                           (sd 2x1, hd 4x2 for the newest frame, w 8x4 small pieces for widgets)
  model/<run>/<step>_clouds.webp           forecast clouds in the look of the satellite pictures (grey/white + alpha)
  model/<run>/<step>_precip.webp           precipitation rate colour scale (rain blue-green, snow cyan-violet)
  model/<run>/<step>_snow.webp             snow depth on the ground (cm)
  model/<run>/<step>_rate.webp             lossless values behind _precip (R=rate, G=snow share), 0.25 deg lat/lon
  model/<run>/<step>_depth.webp            lossless values behind _snow (R=snow depth), 0.25 deg lat/lon
  model/<run>/<step>_temp.webp             2 m temperature colour scale
  model/<run>/<step>_wind.webp             lossless grid, 0.5 deg lat/lon (R=u, G=v, B=2 m temperature)

Images are Web-Mercator overlays: the app places each one with its "bounds"
[west, south, east, north] as a MapLibre image source.

Usage
  python build.py --out ../.cache/out                  # build locally only
  python build.py --out ../.cache/out --upload         # build + SFTP upload
SFTP settings come from env, see remote.py.
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import math
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

import numpy as np
from PIL import Image

try:  # Local Windows machines behind HTTPS-scanning antivirus need the OS trust store.
    import truststore

    truststore.inject_into_ssl()
except ImportError:
    pass

SAT_BUCKET = "https://noaa-gmgsi-pds.s3.amazonaws.com"
SAT_HOURS = 12
MODEL_STEPS = list(range(0, 73, 3))
MERC_MAX_LAT = 85.0511287798066
UA = "WeatherMapPipeline/1.0 (+https://wedevplay.com)"


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def http_get(url: str, timeout=120) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            if attempt == 3:
                raise
            log("retry", url, e)
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("unreachable")


def save_webp(img: Image.Image, path: Path, lossless=False, quality=80, method=6) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    if lossless:
        img.save(path, "WEBP", lossless=True, quality=100, method=method)
    else:
        img.save(path, "WEBP", quality=quality, alpha_quality=quality, method=6)
    return path.stat().st_size


def merc_y(lat_deg):
    return np.log(np.tan(np.pi / 4 + np.radians(lat_deg) / 2))


def merc_lat(y):
    return np.degrees(np.arctan(np.sinh(y)))


# --------------------------------------------------------------------------- satellite

def sat_list_hours(now: dt.datetime, hours: int) -> list[tuple[str, str]]:
    """Return [(YYYYMMDDHH, s3 key)] for the newest `hours` available IR mosaics."""
    found: list[tuple[str, str]] = []
    t = now.replace(minute=0, second=0, microsecond=0)
    for back in range(hours + 6):
        h = t - dt.timedelta(hours=back)
        prefix = h.strftime("GMGSI_LW/%Y/%m/%d/%H/")
        xml = http_get(f"{SAT_BUCKET}/?list-type=2&prefix={prefix}").decode()
        keys = re.findall(r"<Key>([^<]+\.nc)</Key>", xml)
        if keys:
            found.append((h.strftime("%Y%m%d%H"), sorted(keys)[-1]))
        if len(found) >= hours:
            break
    return found


def wait_for_satellite(minutes: int) -> bool:
    """Wait until NOAA has the picture of the current hour (it appears at about HH:39). False when it does not come."""
    hour = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    prefix = hour.strftime("GMGSI_LW/%Y/%m/%d/%H/")
    end = time.time() + minutes * 60
    log("waiting for", prefix)
    while True:
        if b".nc</Key>" in http_get(f"{SAT_BUCKET}/?list-type=2&prefix={prefix}"):
            return True
        if time.time() >= end:
            log("no new satellite picture")
            return False
        time.sleep(45)


def sat_load(key: str):
    """Download one GMGSI IR mosaic and return the cloud-opacity grid and its Mercator geometry."""
    import h5py

    raw = http_get(f"{SAT_BUCKET}/{key}", timeout=300)
    with h5py.File(io.BytesIO(raw), "r") as f:
        data = f["data"][0].astype(np.float32)
        dqf = f["dqf"][0]
        lat = f["lat"][:, 0].astype(np.float64)
        lon = f["lon"][0].astype(np.float64)
    # Grid: Mercator rows, constant longitude step; column 0 sits at -180.
    dlon = float(np.median(np.diff(lon[1:])))
    west = -180.0 - dlon / 2
    ys = merc_y(lat)
    dy = float(np.median(np.diff(ys)))  # negative (north -> south)
    y_top = ys[0] - dy / 2

    missing = (data < 0) | (dqf != 0)
    # Areas outside satellite coverage near the poles are filled with 255 (white).
    lat2 = lat[:, None]
    missing |= (data >= 254.5) & (np.abs(lat2) > 50)
    for _ in range(4):  # grow the mask a little so the blurred edge of no-data areas disappears
        m = missing.copy()
        m[1:] |= missing[:-1]; m[:-1] |= missing[1:]
        m[:, 1:] |= missing[:, :-1]; m[:, :-1] |= missing[:, 1:]
        missing = m

    data = smooth_steps(data, missing, lat)

    filled = np.where(missing, 0, data)
    a, shade = cloud_look(data, box_blur(filled, 12))
    a[missing] = 0
    return (a * 250).astype(np.float32), (shade * 255).astype(np.float32), west, dlon, y_top, dy


def cloud_look(index: np.ndarray, around: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Opacity and shade (0..1) of clouds, the same for satellite pictures and the forecast.
    index = brightness-temperature index 0..255, higher = colder. Thin/low cloud ~110-140,
    deep convective tops > 210. around = its mean over the neighbourhood (~0.9 deg)."""
    # Local contrast: an overcast deck has small differences in cloud-top temperature; amplifying them
    # against the neighbourhood shows waves, edges and thicker parts instead of a flat white veil.
    enh = index + 1.8 * (index - around)
    # threshold only slightly below clear cold ground, steep curve so low cloud (almost as warm as the ground) shows
    a = np.clip((enh - 104.0) / (198.0 - 104.0), 0, 1) ** 0.45
    # Shading: low, warm cloud grey, high cold tops bright white (gives depth on a dark map).
    shade = 0.66 + 0.34 * np.clip((enh - 114.0) / (196.0 - 114.0), 0, 1) ** 0.9
    return a, shade


def smooth_steps(data: np.ndarray, missing: np.ndarray, lat: np.ndarray) -> np.ndarray:
    """Round off the pixel stairs of the mosaic before the contrast is raised (which would only sharpen them).
    Far from the equator the satellites see less detail than the grid has pixels, so the mosaic repeats them
    (at 50 deg more than half of the rows equal the row above); near the equator the detail is real and stays."""
    ok = (~missing).astype(np.float32)
    x = np.where(missing, 0, data).astype(np.float32)

    def blur(v, sy, sx):
        for axis, sigma in ((0, sy), (1, sx)):
            k = np.exp(-np.arange(-4, 5) ** 2 / (2 * sigma * sigma))
            k = (k / k.sum()).astype(np.float32)
            n = v.shape[axis]
            pad = [(0, 0), (0, 0)]
            pad[axis] = (4, 4)
            p = np.pad(v, pad, mode="edge")
            v = sum(w * (p[i:i + n] if axis == 0 else p[:, i:i + n]) for i, w in enumerate(k))
        return v

    def smooth(sy, sx):  # pixels without data do not count
        return blur(x, sy, sx) / np.maximum(blur(ok, sy, sx), 1e-3)

    far = np.clip((np.abs(lat) - 15.0) / 25.0, 0, 1).astype(np.float32)[:, None]
    out = smooth(0.5, 0.5) * (1 - far) + smooth(1.1, 0.85) * far
    return np.where(missing, data, out)


def box_blur(img: np.ndarray, r: int) -> np.ndarray:
    """Separable box blur with radius r (cumulative sums, edges clamped)."""
    def blur1(x, axis):
        pad = [(0, 0), (0, 0)]
        pad[axis] = (r + 1, r)
        c = np.cumsum(np.pad(x, pad, mode="edge"), axis=axis, dtype=np.float64)
        n = x.shape[axis]
        hi = np.take(c, np.arange(2 * r + 1, 2 * r + 1 + n), axis=axis)
        lo = np.take(c, np.arange(0, n), axis=axis)
        return ((hi - lo) / (2 * r + 1)).astype(np.float32)
    return blur1(blur1(img, 0), 1)


def sat_chunks(grid, stamp: str, out: Path, hd: bool, widget: bool = False) -> list[dict]:
    """hd=True: full resolution in 4x2 chunks; otherwise 2x2-averaged half resolution in 2x1 chunks.
    widget=True: the half resolution cut into small 8x4 chunks, so a home-screen widget downloads only the
    one or two pieces under its area (~50 kB each) instead of half the world.
    Every chunk stays below 2048 px so it fits the texture limit of any phone GPU."""
    alpha, shade, west, dlon, y_top, dy = grid
    if not hd:
        def half(x):
            h0, w0 = x.shape
            x = np.pad(x, ((0, h0 % 2), (0, w0 % 2)), mode="edge")
            return x.reshape(x.shape[0] // 2, 2, x.shape[1] // 2, 2).mean(axis=(1, 3))
        alpha = half(alpha)
        shade = half(shade)
        dlon *= 2
        dy *= 2
    alpha = alpha.astype(np.uint8)
    shade = shade.astype(np.uint8)
    h, w = alpha.shape
    y_edges = y_top + dy * np.arange(h + 1)
    chunks = []
    cols, rows = (4, 2) if hd else (8, 4) if widget else (2, 1)
    suffix = "hd" if hd else "w" if widget else "sd"
    cw, rh = math.ceil(w / cols), math.ceil(h / rows)
    for r in range(rows):
        for c in range(cols):
            x0, x1 = c * cw, min(w, (c + 1) * cw)
            y0, y1 = r * rh, min(h, (r + 1) * rh)
            al = alpha[y0:y1, x0:x1]
            rgba = np.empty(al.shape + (4,), np.uint8)
            rgba[..., :3] = shade[y0:y1, x0:x1, None]
            rgba[..., 3] = al
            name = f"sat/{stamp}_{suffix}{c}{r}.webp"
            size = save_webp(Image.fromarray(rgba, "RGBA"), out / name, quality=70 if hd else 65)
            chunks.append({
                "url": name,
                "bounds": [
                    round(west + x0 * dlon, 5),
                    round(float(merc_lat(y_edges[y1])), 5),
                    round(west + x1 * dlon, 5),
                    round(float(merc_lat(y_edges[y0])), 5),
                ],
                "bytes": size,
            })
    return chunks


# --------------------------------------------------------------------------- model

def model_client(source: str):
    from ecmwf.opendata import Client

    # the client's default is 500 retries of 120 s; a mirror that fails should hand over to the next one quickly
    few = {} if source == "ecmwf" else {"maximum_retries": 3, "retry_after": 5, "use_server_retry_after": False}
    return Client(source=source, model="ifs", resol="0p25", **few)


# Google's public mirror first: ECMWF's own server throttles downloads (the same 80 MB took over 30 minutes).
MODEL_SOURCES = ("google", "ecmwf")


def from_any_source(what: str, fn):
    """Return fn(client) from the first source that works."""
    for source in MODEL_SOURCES:
        try:
            res = fn(model_client(source))
            log(what, "from", source)
            return res
        except Exception as e:  # noqa: BLE001
            log(what, source, "failed:", type(e).__name__, str(e)[:200])
            if source == MODEL_SOURCES[-1]:
                raise


def model_latest() -> dt.datetime:
    return from_any_source("model check", lambda c: c.latest(type="fc", step=MODEL_STEPS[-1], param="10u"))


def model_download(run: dt.datetime, target: Path) -> dt.datetime:
    return from_any_source("model download", lambda c: c.retrieve(
        date=run.strftime("%Y%m%d"), time=run.hour, type="fc", step=MODEL_STEPS,
        param=["10u", "10v", "2t", "tp", "ttr", "sf", "sd", "rsn"], target=str(target)).datetime)


def model_read(path: Path) -> dict[tuple[str, int], np.ndarray]:
    import eccodes

    fields = {}
    with open(path, "rb") as f:
        while (g := eccodes.codes_grib_new_from_file(f)) is not None:
            try:
                ni, nj = eccodes.codes_get(g, "Ni"), eccodes.codes_get(g, "Nj")
                vals = eccodes.codes_get_values(g).reshape(nj, ni)
                fields[(eccodes.codes_get(g, "shortName"), int(eccodes.codes_get(g, "step")))] = vals
            finally:
                eccodes.codes_release(g)
    return fields


_ROW_CACHE: dict = {}


def to_mercator(field: np.ndarray) -> np.ndarray:
    """0.25 deg lat/lon grid (90..-90, -180..179.75) -> square Mercator grid (rows only)."""
    nj, ni = field.shape
    key = (nj, ni)
    if key not in _ROW_CACHE:
        hh = ni  # square output
        y = np.pi * (1 - 2 * (np.arange(hh) + 0.5) / hh)
        lat = merc_lat(y)
        r = (90.0 - lat) / (180.0 / (nj - 1))
        r0 = np.clip(np.floor(r).astype(int), 0, nj - 2)
        _ROW_CACHE[key] = (r0, (r - r0)[:, None])
    r0, fr = _ROW_CACHE[key]
    return field[r0] * (1 - fr) + field[r0 + 1] * fr


def colorize(values: np.ndarray, stops: list[tuple[float, tuple[int, int, int, int]]]) -> np.ndarray:
    xs = np.array([s[0] for s in stops])
    cs = np.array([s[1] for s in stops], dtype=np.float32)
    out = np.empty(values.shape + (4,), np.uint8)
    for ch in range(4):
        out[..., ch] = np.interp(values, xs, cs[:, ch]).astype(np.uint8)
    return out


PRECIP_STOPS = [  # mm/h
    (0.0, (110, 170, 255, 0)), (0.08, (110, 170, 255, 0)), (0.15, (110, 170, 255, 120)),
    (0.5, (60, 120, 245, 190)), (1.0, (30, 170, 90, 215)), (2.5, (240, 220, 40, 230)),
    (5.0, (250, 140, 20, 240)), (10.0, (225, 30, 30, 245)), (25.0, (200, 40, 200, 250)),
]
SNOWFALL_STOPS = [  # mm/h water equivalent of falling snow
    (0.0, (200, 240, 255, 0)), (0.08, (200, 240, 255, 0)), (0.15, (200, 240, 255, 140)),
    (0.5, (150, 225, 255, 200)), (1.0, (190, 185, 255, 220)), (2.5, (215, 140, 255, 235)),
    (5.0, (240, 100, 220, 245)), (10.0, (255, 60, 160, 250)),
]
SNOWDEPTH_STOPS = [  # cm of snow on the ground
    (0.0, (235, 245, 255, 0)), (0.8, (235, 245, 255, 0)), (1.0, (235, 245, 255, 110)),
    (5.0, (205, 228, 255, 165)), (10.0, (165, 205, 252, 195)), (25.0, (125, 165, 240, 215)),
    (50.0, (95, 115, 222, 230)), (100.0, (115, 75, 200, 240)), (200.0, (150, 60, 170, 245)),
]
TEMP_STOPS = [  # deg C
    (-45, (90, 30, 120, 255)), (-30, (120, 70, 200, 255)), (-18, (60, 90, 220, 255)),
    (-8, (60, 160, 230, 255)), (0, (130, 220, 235, 255)), (6, (110, 200, 140, 255)),
    (14, (170, 215, 90, 255)), (21, (245, 215, 70, 255)), (28, (245, 140, 50, 255)),
    (35, (220, 50, 40, 255)), (45, (130, 20, 40, 255)),
]


RATE_MAX = 40.0    # mm/h
DEPTH_MAX = 250.0  # cm


def encode_sqrt(values: np.ndarray, top: float, least: float) -> np.ndarray:
    """0..top -> 0..255 on a square-root scale (fine steps for light rain); below `least` = 0."""
    q = np.round(np.sqrt(np.clip(values, 0, top) / top) * 255)
    q[values < least] = 0
    return q.astype(np.uint8)


# Temperature of the outgoing radiation (deg C) -> index of the satellite mosaic. Values with the same rank in the
# forecast and in the GMGSI picture of the same time (2026-12-26 13 UTC, whole world up to 62 deg).
OLR_INDEX = [(-75, 235), (-65, 220), (-60, 213), (-55, 206), (-50, 200), (-45, 193), (-40, 184), (-35, 175), (-30, 159),
             (-25, 140), (-20, 120), (-15, 102), (-10, 84), (-5, 69), (0, 37), (10, 5)]


def forecast_clouds(olr: np.ndarray) -> Image.Image:
    """Clouds of the forecast from its outgoing thermal radiation (W/m2), which is what the satellites measure:
    the forecast then continues the satellite pictures in the same look (cloud cover alone is a flat white area)."""
    temp = (np.clip(olr, 50, 400) / 5.67e-8) ** 0.25 - 273.15
    index = to_mercator(np.interp(temp, [t for t, _ in OLR_INDEX], [i for _, i in OLR_INDEX])).astype(np.float32)
    a, shade = cloud_look(index, box_blur(index, 3))
    rgba = np.empty(a.shape + (4,), np.uint8)
    rgba[..., :3] = (shade * 255)[..., None]
    rgba[..., 3] = a * 250
    return Image.fromarray(rgba, "RGBA")


def model_process(grib: Path, run: dt.datetime, out: Path) -> list[dict]:
    f = model_read(grib)
    rid = run.strftime("%Y%m%d%H")
    frames = []
    for s in MODEL_STEPS:
        if ("10u", s) not in f:
            continue
        base = f"model/{rid}/{s:03d}"
        # precipitation rate over the 3 h ending at this step (step 0 uses 0-3 h)
        if s == 0:
            pr = f.get(("tp", 3), f[("tp", 0)]) * 1000 / 3
        else:
            prev = max(0, s - 3)
            pr = (f[("tp", s)] - f[("tp", prev)]) * 1000 / (s - prev)
        pr = np.clip(pr, 0, None)
        # snow share of the precipitation (ECMWF snowfall "sf", same accumulation as "tp")
        if ("sf", s) in f:
            if s == 0:
                sr = f.get(("sf", 3), f[("sf", 0)]) * 1000 / 3
            else:
                sr = (f[("sf", s)] - f[("sf", prev)]) * 1000 / (s - prev)
            share = np.clip(sr / np.maximum(pr, 1e-6), 0, 1)
        else:
            share = np.zeros_like(pr)
        snowy = share >= 0.5
        # the values themselves: the app (from 1.0.6) colours them at the resolution of the screen, with sharp edges;
        # the coloured pictures below stay for older versions
        rate = np.zeros(pr.shape + (3,), np.uint8)
        rate[..., 0] = encode_sqrt(pr, RATE_MAX, 0.03)
        rate[..., 1] = np.where(rate[..., 0] > 0, np.round(share * 15) * 17, 0)  # 16 levels compress better
        save_webp(Image.fromarray(rate, "RGB"), out / f"{base}_rate.webp", lossless=True, method=4)
        prm = to_mercator(pr)
        img = colorize(prm, PRECIP_STOPS)
        snow_m = to_mercator(snowy.astype(np.float32)) >= 0.5
        img[snow_m] = colorize(prm[snow_m], SNOWFALL_STOPS)
        save_webp(Image.fromarray(img, "RGBA"), out / f"{base}_precip.webp", quality=72)

        snow_rel = depth_rel = None
        if ("sd", s) in f:
            rho = f.get(("rsn", s))
            rho = rho if rho is not None else 300.0
            rho = np.clip(rho, 50.0, 700.0)
            depth_cm = np.clip(f[("sd", s)], 0, None) * 1000.0 / rho * 100.0
            depth_rel = f"{base}_depth.webp"
            d = encode_sqrt(depth_cm, DEPTH_MAX, 0.5)
            save_webp(Image.fromarray(np.stack([d, d, d], -1), "RGB"), out / depth_rel, lossless=True, method=4)
            snow_rel = f"{base}_snow.webp"
            save_webp(Image.fromarray(colorize(to_mercator(depth_cm), SNOWDEPTH_STOPS), "RGBA").resize((1024, 1024), Image.BILINEAR),
                      out / snow_rel, quality=70)

        t = to_mercator(f[("2t", s)] - 273.15)
        save_webp(Image.fromarray(colorize(t, TEMP_STOPS)[..., :3], "RGB").resize((720, 720), Image.BILINEAR),
                  out / f"{base}_temp.webp", quality=75)

        # radiation over the same 3 h as the precipitation
        if s == 0:
            olr = -f[("ttr", 3)] / 10800
        else:
            olr = -(f[("ttr", s)] - (f[("ttr", prev)] if prev else 0)) / ((s - prev) * 3600)
        save_webp(forecast_clouds(olr), out / f"{base}_clouds.webp", quality=70)

        u = f[("10u", s)][::2, ::2]
        v = f[("10v", s)][::2, ::2]
        enc = np.zeros(u.shape + (3,), np.uint8)
        enc[..., 0] = np.clip(np.round((u + 40) / 80 * 255), 0, 255)
        enc[..., 1] = np.clip(np.round((v + 40) / 80 * 255), 0, 255)
        # B: 2 m temperature, 0.5 degC steps from -60 degC (for temperature numbers on the map)
        t2 = f[("2t", s)][::2, ::2] - 273.15
        enc[..., 2] = np.clip(np.round((t2 + 60) * 2), 0, 255)
        save_webp(Image.fromarray(enc, "RGB"), out / f"{base}_wind.webp", lossless=True)

        frames.append({
            "time": (run + dt.timedelta(hours=s)).strftime("%Y-%m-%dT%H:%MZ"),
            "step": s,
            "clouds": f"{base}_clouds.webp",
            "precip": f"{base}_precip.webp",
            "temp": f"{base}_temp.webp",
            "wind": f"{base}_wind.webp",
            "rate": f"{base}_rate.webp",
            **({"snow": snow_rel, "depth": depth_rel} if snow_rel else {}),
        })
    return frames


# --------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--upload", action="store_true")
    ap.add_argument("--skip-model", action="store_true")
    ap.add_argument("--skip-sat", action="store_true")
    ap.add_argument("--wait-sat", type=int, default=0, metavar="MIN",
                    help="wait up to MIN minutes for a satellite picture newer than the published one; stop when none comes")
    ap.add_argument("--full", action="store_true", help="ignore the existing manifest and rebuild/upload everything")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if args.wait_sat and not wait_for_satellite(args.wait_sat):
        return
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)

    if args.upload:
        from remote import Remote, verify_live
    remote = Remote() if args.upload else None
    old = {}
    raw = remote.read("manifest.json") if remote else None
    if raw is None and not remote and (out / "manifest.json").exists():
        raw = (out / "manifest.json").read_bytes()
    if raw and not args.full:
        old = json.loads(raw)

    uploads: list[str] = []

    # satellite ------------------------------------------------------------
    sat_old = {f["id"]: f for f in old.get("sat", [])}
    sat_frames = []
    if not args.skip_sat:
        avail = sat_list_hours(now, SAT_HOURS)
        newest = max(s for s, _ in avail)
        for stamp, key in avail:
            prev = sat_old.get(stamp)
            want_hd = stamp == newest
            if prev and (not want_hd or (prev.get("hd") and prev.get("w"))):
                fr = dict(prev)
                if not want_hd:
                    fr.pop("hd", None)
                    # the small pieces stay on the server for the playback in the widget; "wk" says so without
                    # listing them again (same names and bounds as those of the newest frame)
                    if fr.pop("w", None):
                        fr["wk"] = 1
                sat_frames.append(fr)
                continue
            log("satellite", stamp, "(hd)" if want_hd else "")
            grid = sat_load(key)
            fr = dict(prev) if prev else {
                "id": stamp,
                "time": dt.datetime.strptime(stamp, "%Y%m%d%H").strftime("%Y-%m-%dT%H:%MZ"),
                "chunks": sat_chunks(grid, stamp, out, hd=False),
            }
            if not prev:
                uploads.extend(c["url"] for c in fr["chunks"])
            if want_hd:
                fr["hd"] = sat_chunks(grid, stamp, out, hd=True)
                fr["w"] = sat_chunks(grid, stamp, out, hd=False, widget=True)
                uploads.extend(c["url"] for c in fr["hd"] + fr["w"])
            sat_frames.append(fr)
        sat_frames.sort(key=lambda x: x["id"])
    else:
        sat_frames = list(sat_old.values())

    model = old.get("model")

    def write_manifest():
        manifest = {
            "version": 1,
            "generated": now.strftime("%Y-%m-%dT%H:%MZ"),
            "attribution": "Satellite: NOAA GMGSI · Forecast: ECMWF IFS open data (CC BY 4.0)",
            "sat": sat_frames,
            "model": model,
        }
        (out / "manifest.json").write_text(json.dumps(manifest, separators=(",", ":")), encoding="utf-8")

    def publish():
        """Upload everything prepared so far, then the manifest that points to it."""
        write_manifest()
        total = sum((out / u).stat().st_size for u in uploads if (out / u).exists())
        log(f"new files: {len(uploads)}, {total / 1e6:.1f} MB")
        if not remote:
            return
        remote.ensure()  # processing may have taken minutes; the host closes idle connections
        for i, rel in enumerate(uploads, 1):
            remote.put(out / rel, rel)
            if i % 20 == 0:
                log(f"uploaded {i}/{len(uploads)}")
        remote.put(out / "manifest.json", "manifest.json")
        verify_live("manifest.json", (out / "manifest.json").read_bytes())
        uploads.clear()

    # A new model run takes 5-35 minutes; the satellite picture must not wait for it.
    if uploads and model:
        publish()

    # model ----------------------------------------------------------------
    if not args.skip_model:
        grib = out.parent / "ecmwf.grib2"
        latest = model_latest()
        rid = latest.strftime("%Y%m%d%H")
        if model and model.get("run") == rid:
            log("model run unchanged", rid)
        else:
            log("model run", rid, "download")
            run = model_download(latest, grib)
            frames = model_process(grib, run, out)
            for fr in frames:
                uploads += [fr[k] for k in ("clouds", "precip", "temp", "wind", "rate", "snow", "depth") if k in fr]
            model = {
                "run": run.strftime("%Y%m%d%H"),
                "source": "ECMWF IFS 0.25°",
                "bounds": [-180.125, -MERC_MAX_LAT, 179.875, MERC_MAX_LAT],
                "wind_grid": {"w": 720, "h": 361, "lon0": -180.0, "lat0": 90.0, "step": 0.5, "min": -40, "max": 40,
                              "temp_min": -60, "temp_step": 0.5},
                "rate_max": RATE_MAX,
                "depth_max": DEPTH_MAX,
                "frames": frames,
            }

    publish()

    if remote:
        # remove expired satellite frames and old model runs
        keep_sat = {c["url"].split("/")[1] for f in sat_frames for c in f["chunks"] + f.get("hd", []) + f.get("w", [])}
        keep_small = {f["id"] for f in sat_frames if f.get("wk")}
        for n in remote.listdir("sat"):
            if n.endswith(".webp") and n not in keep_sat and not (n[:10] in keep_small and n[10:12] == "_w"):
                remote.delete(f"sat/{n}")
        if model:
            for n in remote.listdir("model"):
                if re.fullmatch(r"\d{10}", n) and n != model["run"]:
                    remote.rmtree(f"model/{n}")
        remote.close()
        log("upload done")


if __name__ == "__main__":
    sys.exit(main())
