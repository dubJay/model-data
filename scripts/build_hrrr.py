#!/usr/bin/env python3
"""Build EWAIC HRRR forecast frames (9 loops) for the Model Forecasts map widget.

Pulls only the needed GRIB2 byte ranges from the NOAA HRRR open-data bucket on AWS,
warps the HRRR Lambert Conformal grid onto a fixed 250x200 EPSG:3857 grid covering
Wyoming plus a ~10 mile buffer, and writes lossless PNG frames plus manifest.json
(written last, atomically, so a partial cycle is never published).

Wire contract (shared with the browser UI):
  scalar layers: 8-bit grayscale. px 0 = no data / below display floor (transparent),
                 px 1..255 = linear over [min, max]:  val = min + (px - 1) / 254 * (max - min)
  wind_10m     : RGB. R = U, G = V quantized over [componentMin, componentMax] as 0..255
                 (val = cmin + px / 255 * (cmax - cmin)), B = 1 valid / 0 missing.
                 U/V are earth-relative (east/north), mph.

Usage:
  python scripts/build_hrrr.py --out dist [--step 1] [--cycle YYYYMMDDHH] [--mirror-from URL]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import math
import os
import re
import shutil
import sys
import threading
import time

import numpy as np
import requests
from PIL import Image
from pyproj import CRS, Transformer
from scipy.ndimage import map_coordinates

try:
    import eccodes
except Exception as exc:  # pragma: no cover
    sys.exit(f"eccodes import failed ({exc}). Install libeccodes0 and `pip install eccodes`.")

BASE = "https://noaa-hrrr-bdp-pds.s3.amazonaws.com"
BBOX = [-111.27, 40.85, -103.84, 45.15]  # west, south, east, north (lon/lat); Wyoming + ~10 mi
GRID_W, GRID_H = 250, 200
MAX_FH = 48
CYCLE_HOURS = (0, 6, 12, 18)  # only synoptic cycles run to 48 h
KEEP_CYCLES = 2
LCC_LAT0, LCC_LON0 = 38.5, -97.5
HRRR_PROJ4 = (
    f"+proj=lcc +lat_1={LCC_LAT0} +lat_2={LCC_LAT0} +lat_0={LCC_LAT0} "
    f"+lon_0={LCC_LON0} +a=6371229 +b=6371229 +units=m +no_defs"
)
HRRR_GEO_PROJ4 = "+proj=longlat +a=6371229 +b=6371229 +no_defs"
MS_TO_MPH = 2.236936
M_TO_IN = 39.370079
M_TO_FT = 3.28084
RD_OVER_G = 29.271  # m/K, hypsometric constant (Rd/g)

# Cumulative accumulation labels: "0-6 hour acc fcst", "0-1 day acc fcst", "0-2 day acc fcst".
# NB: from f02 on, APCP also has "(f-1)-f hour acc fcst" records -> always select the "0-" one.
CUM_RE = re.compile(r"^0-\d+ (hour|day) acc fcst$")

# Layer metadata, in UI dropdown order.
LAYERS = {
    "radar_refc": dict(label="Radar", unit="dBZ", min=0, max=75, resampling="nearest",
                       encoding="scalar", floor=5.0, skip_fh0=False),
    "temp_2m": dict(label="Surface Temp", unit="F", min=-40, max=110, resampling="linear",
                    encoding="scalar", floor=None, skip_fh0=False),
    "wind_10m": dict(label="Surface Wind", unit="mph", min=0, max=80, resampling="linear",
                     encoding="uv_rg", floor=None, skip_fh0=False, componentMin=-80, componentMax=80),
    "wind_gust": dict(label="Wind Gust", unit="mph", min=0, max=100, resampling="linear",
                      encoding="scalar", floor=None, skip_fh0=False),
    "snow_12h": dict(label="12h Snow", unit="in", min=0, max=24, resampling="nearest",
                     encoding="scalar", floor=0.1, skip_fh0=True),
    "snow_total": dict(label="Total Snow", unit="in", min=0, max=36, resampling="nearest",
                       encoding="scalar", floor=0.1, skip_fh0=True),
    "precip_total": dict(label="Total Precipitation", unit="in", min=0, max=6, resampling="nearest",
                         encoding="scalar", floor=0.01, skip_fh0=True),
    "freezing_level": dict(label="Freezing Level", unit="ft", min=0, max=18000, resampling="linear",
                           encoding="scalar", floor=None, skip_fh0=False),
    "wetbulb_fl": dict(label="Wet-Bulb Freezing Level", unit="ft", min=0, max=18000, resampling="linear",
                       encoding="scalar", floor=None, skip_fh0=False),
}

# GRIB fields to fetch: key -> (var, level, fcst regex or None, warp order, skipped at f00)
FIELDS = {
    "refc": ("REFC", "entire atmosphere", None, 0, False),
    "t2": ("TMP", "2 m above ground", None, 1, False),
    "d2": ("DPT", "2 m above ground", None, 1, False),
    "u10": ("UGRD", "10 m above ground", None, 1, False),
    "v10": ("VGRD", "10 m above ground", None, 1, False),
    "gust": ("GUST", "surface", None, 1, False),
    "asnow": ("ASNOW", "surface", CUM_RE, 0, True),
    "apcp": ("APCP", "surface", CUM_RE, 0, True),
    "h0c": ("HGT", "0C isotherm", None, 1, False),
    # Pressure levels for the wet-bulb freezing level. HGT:925 mb is NOT in the wrfsfc idx,
    # so its height is derived hypsometrically from 850 mb (see wetbulb_fl()).
    "t925": ("TMP", "925 mb", None, 1, False),
    "d925": ("DPT", "925 mb", None, 1, False),
    "z850": ("HGT", "850 mb", None, 1, False),
    "t850": ("TMP", "850 mb", None, 1, False),
    "d850": ("DPT", "850 mb", None, 1, False),
    "z700": ("HGT", "700 mb", None, 1, False),
    "t700": ("TMP", "700 mb", None, 1, False),
    "d700": ("DPT", "700 mb", None, 1, False),
    "z500": ("HGT", "500 mb", None, 1, False),
    "t500": ("TMP", "500 mb", None, 1, False),
    "d500": ("DPT", "500 mb", None, 1, False),
}
SFC_HGT_SPEC = ("HGT", "surface", None, 1, False)

_decode_lock = threading.Lock()  # ecCodes is not reliably thread-safe
_tls = threading.local()


def get_session() -> requests.Session:
    """One requests.Session per thread (Session is not guaranteed thread-safe)."""
    s = getattr(_tls, "session", None)
    if s is None:
        s = requests.Session()
        s.headers["User-Agent"] = "model-data/1.0 (+https://github.com/dubJay/model-data)"
        _tls.session = s
    return s


def log(msg: str) -> None:
    print(msg, flush=True)


# ---------------------------------------------------------------- HTTP helpers
def http_get(url: str, headers: dict | None = None, retries: int = 4, timeout=(10, 120)) -> requests.Response:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            resp = get_session().get(url, headers=headers, timeout=timeout)
            if resp.status_code in (200, 206):
                return resp
            if resp.status_code in (403, 404):  # object not there (yet); do not hammer
                raise FileNotFoundError(f"{resp.status_code} for {url}")
            last = RuntimeError(f"HTTP {resp.status_code} for {url}")
        except FileNotFoundError:
            raise
        except requests.RequestException as exc:
            last = exc
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"giving up on {url}: {last}")


def grib_url(day: str, cc: int, fh: int) -> str:
    return f"{BASE}/hrrr.{day}/conus/hrrr.t{cc:02d}z.wrfsfcf{fh:02d}.grib2"


def idx_exists(url: str) -> bool:
    try:
        http_get(url + ".idx", retries=2, timeout=(10, 30))
        return True
    except (FileNotFoundError, RuntimeError):
        return False


def candidate_cycles(now: dt.datetime, count: int = 4):
    t = now.replace(minute=0, second=0, microsecond=0)
    while t.hour not in CYCLE_HOURS:
        t -= dt.timedelta(hours=1)
    for _ in range(count):
        yield t
        t -= dt.timedelta(hours=6)


def find_complete_cycle(forced: str | None) -> dt.datetime:
    if forced:
        t = dt.datetime.strptime(forced, "%Y%m%d%H").replace(tzinfo=dt.timezone.utc)
        if not idx_exists(grib_url(t.strftime("%Y%m%d"), t.hour, MAX_FH)):
            sys.exit(f"Requested cycle {forced} is not complete (f{MAX_FH} idx missing).")
        return t
    for t in candidate_cycles(dt.datetime.now(dt.timezone.utc)):
        probe = grib_url(t.strftime("%Y%m%d"), t.hour, MAX_FH)
        log(f"Probing {t:%Y-%m-%d %H}z ... ")
        if idx_exists(probe):  # idx of the last forecast hour appears only when the run is finished
            return t
    sys.exit("No complete HRRR synoptic cycle found in the last 4 cycles; not publishing.")


# ---------------------------------------------------------------- idx parsing / byte ranges
def parse_idx(text: str) -> list[dict]:
    recs = []
    for line in text.strip().splitlines():
        p = line.split(":")
        if len(p) < 6:
            continue
        recs.append(dict(num=int(p[0]), start=int(p[1]), var=p[3], level=p[4], fcst=p[5]))
    recs.sort(key=lambda r: r["start"])
    for i, r in enumerate(recs):
        r["end"] = recs[i + 1]["start"] - 1 if i + 1 < len(recs) else None  # None -> open ended
    return recs


def select_record(recs: list[dict], spec: tuple) -> dict | None:
    var, level, fcst_re = spec[0], spec[1], spec[2]
    for r in recs:  # match by field name, never by record number
        if r["var"] != var or r["level"] != level:
            continue
        if fcst_re is not None and not fcst_re.match(r["fcst"]):
            continue
        return r
    return None


def fetch_records(url: str, recs: list[dict]) -> dict[int, bytes]:
    """Download the given idx records (coalescing adjacent ones into one Range request)."""
    recs = sorted(recs, key=lambda r: r["start"])
    groups: list[list[dict]] = []
    for r in recs:
        prev = groups[-1][-1] if groups else None
        if prev is not None and prev["end"] is not None and prev["end"] + 1 == r["start"]:
            groups[-1].append(r)
        else:
            groups.append([r])
    out: dict[int, bytes] = {}
    for g in groups:
        start, end = g[0]["start"], g[-1]["end"]
        rng = f"bytes={start}-{end}" if end is not None else f"bytes={start}-"
        data = http_get(url, headers={"Range": rng}).content
        if end is not None and len(data) != end - start + 1:
            raise RuntimeError(f"short read for {url} {rng}: got {len(data)} bytes")
        for r in g:
            off = r["start"] - start
            ln = (r["end"] - r["start"] + 1) if r["end"] is not None else len(data) - off
            msg = data[off:off + ln]
            if msg[:4] != b"GRIB" or msg[-4:] != b"7777":
                raise RuntimeError(f"corrupt GRIB message {r['var']}:{r['level']} in {url}")
            out[r["num"]] = msg
    return out


# ---------------------------------------------------------------- GRIB decode / warp
def decode_grib(buf: bytes) -> np.ndarray:
    with _decode_lock:
        gid = eccodes.codes_new_from_message(buf)
        try:
            ni = eccodes.codes_get(gid, "Ni")
            nj = eccodes.codes_get(gid, "Nj")
            eccodes.codes_set(gid, "missingValue", 1e30)
            vals = np.asarray(eccodes.codes_get_values(gid), dtype="float64").reshape(nj, ni)
            vals[vals >= 1e29] = np.nan
            return vals
        finally:
            eccodes.codes_release(gid)


def decode_grid_info(buf: bytes):
    """(lats, lons) of the source grid plus whether vector components are grid-relative."""
    with _decode_lock:
        gid = eccodes.codes_new_from_message(buf)
        try:
            ni = eccodes.codes_get(gid, "Ni")
            nj = eccodes.codes_get(gid, "Nj")
            lats = np.asarray(eccodes.codes_get_array(gid, "latitudes"), dtype="float64").reshape(nj, ni)
            lons = np.asarray(eccodes.codes_get_array(gid, "longitudes"), dtype="float64").reshape(nj, ni)
            try:
                grid_rel = bool(eccodes.codes_get(gid, "uvRelativeToGrid"))
            except Exception:  # noqa: BLE001
                grid_rel = True  # HRRR winds are documented as grid-relative
                log("WARN: uvRelativeToGrid unavailable; assuming grid-relative winds")
            return lats, lons, grid_rel
        finally:
            eccodes.codes_release(gid)


class Warp:
    """Precomputed HRRR (LCC) grid -> EPSG:3857 target mapping (fractional source indices)."""

    def __init__(self, lats: np.ndarray, lons: np.ndarray, grid_rel: bool):
        lons = np.where(lons > 180.0, lons - 360.0, lons)
        self.nj, self.ni = lats.shape
        self.uv_grid_relative = grid_rel
        lcc = CRS.from_proj4(HRRR_PROJ4)
        hrrr_geo = CRS.from_proj4(HRRR_GEO_PROJ4)
        to_lcc = Transformer.from_crs(hrrr_geo, lcc, always_xy=True)
        xs = to_lcc.transform(lons[0, :], lats[0, :])[0]   # x of first row
        ys = to_lcc.transform(lons[:, 0], lats[:, 0])[1]   # y of first column
        if not (np.all(np.diff(xs) > 0) and (np.all(np.diff(ys) > 0) or np.all(np.diff(ys) < 0))):
            raise RuntimeError("HRRR grid axes are not monotonic; unexpected grid layout")

        m = Transformer.from_crs("EPSG:4326", "EPSG:3857", always_xy=True)
        x0, y0 = m.transform(BBOX[0], BBOX[1])
        x1, y1 = m.transform(BBOX[2], BBOX[3])
        px = x0 + (np.arange(GRID_W) + 0.5) / GRID_W * (x1 - x0)
        py = y1 - (np.arange(GRID_H) + 0.5) / GRID_H * (y1 - y0)  # row 0 = north
        gx, gy = np.meshgrid(px, py)
        lon_t, lat_t = Transformer.from_crs("EPSG:3857", "EPSG:4326", always_xy=True).transform(gx, gy)
        self.lon_t = lon_t
        lx, ly = to_lcc.transform(lon_t, lat_t)

        ci = np.interp(lx, xs, np.arange(self.ni))
        if ys[0] < ys[-1]:
            cj = np.interp(ly, ys, np.arange(self.nj))
        else:
            cj = (self.nj - 1) - np.interp(ly, ys[::-1], np.arange(self.nj))
        # Target must lie inside the source grid
        if (lx.min() < xs.min() or lx.max() > xs.max() or ly.min() < min(ys[0], ys[-1]) or ly.max() > max(ys[0], ys[-1])):
            raise RuntimeError("Target bbox falls outside the HRRR grid")
        self.coords = np.array([cj, ci])
        self.hgt_sfc: np.ndarray | None = None

    def apply(self, field: np.ndarray, order: int) -> np.ndarray:
        if field.shape != (self.nj, self.ni):
            raise RuntimeError(f"Field shape {field.shape} != mapping grid {(self.nj, self.ni)}")
        return map_coordinates(field, self.coords, order=order, mode="nearest", prefilter=False)

    def rotate_to_earth(self, u: np.ndarray, v: np.ndarray):
        """Grid-relative LCC vector components -> earth-relative (east, north).

        True north is rotated clockwise from grid-north by n*(lon0 - lon) west of the central meridian.
        """
        g = math.sin(math.radians(LCC_LAT0)) * np.deg2rad(LCC_LON0 - self.lon_t)
        c, s = np.cos(g), np.sin(g)
        return u * c - v * s, u * s + v * c


# ---------------------------------------------------------------- physics
def _es_hpa(t_c):
    return 6.112 * np.exp(17.62 * t_c / (243.12 + t_c))  # Magnus


def _rh_pct(t_c, td_c):
    return np.clip(100.0 * _es_hpa(td_c) / _es_hpa(t_c), 1.0, 100.0)


def stull_wetbulb(t_c, rh):
    """Wet-bulb temperature (deg C) from T (deg C) and RH (%), Stull (2011)."""
    return (t_c * np.arctan(0.151977 * np.sqrt(rh + 8.313659))
            + np.arctan(t_c + rh) - np.arctan(rh - 1.676331)
            + 0.00391838 * rh ** 1.5 * np.arctan(0.023101 * rh) - 4.686035)


def wetbulb_fl(f: dict, hgt_sfc: np.ndarray) -> np.ndarray:
    """Height (m MSL) where the wet-bulb temperature first crosses 0 C going up; NaN where Tw <= 0 at the surface.

    Profile: 2 m (HGT:surface, TMP/DPT:2 m) then 925/850/700/500 mb. Levels at/below the ground (HRRR extrapolates
    them underground) are skipped. 925 mb height is derived hypsometrically from 850 mb.
    """
    t2 = f["t2"] - 273.15
    d2 = f["d2"] - 273.15
    tw_s = stull_wetbulb(t2, _rh_pct(t2, d2))

    z925 = f["z850"] - RD_OVER_G * 0.5 * (f["t925"] + f["t850"]) * math.log(925.0 / 850.0)
    levels = [
        (z925, f["t925"], f["d925"]),
        (f["z850"], f["t850"], f["d850"]),
        (f["z700"], f["t700"], f["d700"]),
        (f["z500"], f["t500"], f["d500"]),
    ]

    result = np.full(hgt_sfc.shape, np.nan)
    found = tw_s <= 0.0  # already at/below freezing at the surface -> masked
    z_prev = hgt_sfc.copy()
    tw_prev = tw_s.copy()
    with np.errstate(divide="ignore", invalid="ignore"):
        for z, t, d in levels:
            t_c, d_c = t - 273.15, d - 273.15
            tw = stull_wetbulb(t_c, _rh_pct(t_c, d_c))
            valid = np.isfinite(z) & np.isfinite(tw) & (z > z_prev + 1.0)
            cross = valid & ~found & (tw_prev > 0.0) & (tw <= 0.0)
            frac = tw_prev / (tw_prev - tw)
            zc = z_prev + frac * (z - z_prev)
            result[cross] = zc[cross]
            found |= cross
            z_prev = np.where(valid, z, z_prev)
            tw_prev = np.where(valid, tw, tw_prev)
    warm = ~found & (tw_s > 0.0)  # Tw > 0 all the way up: report the top of the profile (clips at max)
    result[warm] = z_prev[warm]
    return result


# ---------------------------------------------------------------- encoding
def encode_scalar(values: np.ndarray, layer: str) -> np.ndarray:
    spec = LAYERS[layer]
    lo, hi = float(spec["min"]), float(spec["max"])
    with np.errstate(invalid="ignore"):
        px = 1.0 + np.rint((values - lo) / (hi - lo) * 254.0)
        px = np.clip(px, 1, 255)
        zero = ~np.isfinite(values)
        if spec["floor"] is not None:
            zero |= values < spec["floor"]
    px = np.where(zero, 0, px)
    return px.astype(np.uint8)


def encode_uv(u: np.ndarray, v: np.ndarray) -> np.ndarray:
    spec = LAYERS["wind_10m"]
    lo, hi = float(spec["componentMin"]), float(spec["componentMax"])
    valid = np.isfinite(u) & np.isfinite(v)
    with np.errstate(invalid="ignore"):
        r = np.clip(np.rint((u - lo) / (hi - lo) * 255.0), 0, 255)
        g = np.clip(np.rint((v - lo) / (hi - lo) * 255.0), 0, 255)
    rgb = np.zeros(u.shape + (3,), dtype=np.uint8)
    rgb[..., 0] = np.where(valid, r, 0).astype(np.uint8)
    rgb[..., 1] = np.where(valid, g, 0).astype(np.uint8)
    rgb[..., 2] = valid.astype(np.uint8)
    return rgb


def save_png(arr: np.ndarray, path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    img = Image.fromarray(arr)  # uint8 2-D -> "L", (H, W, 3) -> "RGB"
    img.save(path, format="PNG", optimize=True)  # no icc_profile / gamma -> no iCCP/gAMA chunks


# ---------------------------------------------------------------- frame build
class AsnowCache:
    """Warped cumulative snowfall (inches) by forecast hour, for the 12 h difference."""

    def __init__(self, day: str, cc: int, warp: Warp):
        self.day, self.cc, self.warp = day, cc, warp
        self.data: dict[int, np.ndarray] = {}
        self.lock = threading.Lock()

    def put(self, fh: int, arr: np.ndarray) -> None:
        with self.lock:
            self.data[fh] = arr

    def get(self, fh: int) -> np.ndarray:
        with self.lock:
            if fh in self.data:
                return self.data[fh]
        url = grib_url(self.day, self.cc, fh)
        recs = parse_idx(http_get(url + ".idx").text)
        rec = select_record(recs, FIELDS["asnow"])
        if rec is None:
            raise RuntimeError(f"f{fh:02d}: no ASNOW record")
        arr = self.warp.apply(decode_grib(fetch_records(url, [rec])[rec["num"]]), 0) * M_TO_IN
        self.put(fh, arr)
        return arr


def build_frame(fh: int, day: str, cc: int, warp: Warp, cycle_dir: str, asnow: AsnowCache) -> None:
    url = grib_url(day, cc, fh)
    recs = parse_idx(http_get(url + ".idx").text)
    chosen: dict[str, dict] = {}
    for key, spec in FIELDS.items():
        if fh == 0 and spec[4]:
            continue
        rec = select_record(recs, spec)
        if rec is None:
            raise RuntimeError(f"f{fh:02d}: no idx record for {spec[0]}:{spec[1]}")
        chosen[key] = rec
    raw = fetch_records(url, list(chosen.values()))
    f = {key: warp.apply(decode_grib(raw[rec["num"]]), FIELDS[key][3]) for key, rec in chosen.items()}

    out: dict[str, np.ndarray] = {}
    out["radar_refc"] = encode_scalar(f["refc"], "radar_refc")
    out["temp_2m"] = encode_scalar((f["t2"] - 273.15) * 9.0 / 5.0 + 32.0, "temp_2m")
    u, v = f["u10"] * MS_TO_MPH, f["v10"] * MS_TO_MPH
    if warp.uv_grid_relative:
        u, v = warp.rotate_to_earth(u, v)
    out["wind_10m"] = encode_uv(u, v)
    out["wind_gust"] = encode_scalar(f["gust"] * MS_TO_MPH, "wind_gust")

    if fh > 0:
        snow_in = f["asnow"] * M_TO_IN
        asnow.put(fh, snow_in)
        out["snow_total"] = encode_scalar(snow_in, "snow_total")
        if fh >= 12:
            prev12 = 0.0 if fh == 12 else asnow.get(fh - 12)  # accumulation at f00 is zero by definition
            s12 = np.maximum(0.0, snow_in - prev12)
        else:
            s12 = snow_in  # rolling 0-fh accumulation until 12 h of forecast exist
        out["snow_12h"] = encode_scalar(s12, "snow_12h")
        out["precip_total"] = encode_scalar(f["apcp"] / 25.4, "precip_total")  # kg/m^2 == mm

    h0c = f["h0c"]
    out["freezing_level"] = encode_scalar(np.where(h0c <= warp.hgt_sfc, np.nan, h0c * M_TO_FT), "freezing_level")
    wb = wetbulb_fl(f, warp.hgt_sfc)
    out["wetbulb_fl"] = encode_scalar(np.where(wb <= warp.hgt_sfc, np.nan, wb * M_TO_FT), "wetbulb_fl")

    for lid in ("temp_2m", "wind_gust"):  # these can never legitimately be all no-data
        if not np.any(out[lid]):
            raise RuntimeError(f"f{fh:02d} {lid}: decoded to all no-data")
    if not np.any(out["wind_10m"][..., 2]):
        raise RuntimeError(f"f{fh:02d} wind_10m: decoded to all no-data")
    for lid, arr in out.items():
        save_png(arr, os.path.join(cycle_dir, lid, f"f{fh:02d}.png"))


def build_warp(day: str, cc: int) -> Warp:
    url = grib_url(day, cc, 0)
    recs = parse_idx(http_get(url + ".idx").text)
    need = {"t2": FIELDS["t2"], "u10": FIELDS["u10"], "hgt": SFC_HGT_SPEC}
    chosen = {}
    for key, spec in need.items():
        rec = select_record(recs, spec)
        if rec is None:
            raise RuntimeError(f"f00 {spec[0]}:{spec[1]} not found for grid setup")
        chosen[key] = rec
    raw = fetch_records(url, list(chosen.values()))
    lats, lons, _ = decode_grid_info(raw[chosen["t2"]["num"]])
    _, _, grid_rel = decode_grid_info(raw[chosen["u10"]["num"]])
    warp = Warp(lats, lons, grid_rel)
    warp.hgt_sfc = warp.apply(decode_grib(raw[chosen["hgt"]["num"]]), 1)
    log(f"Grid ready (winds grid-relative: {grid_rel}); surface elevation {np.nanmin(warp.hgt_sfc):.0f}"
        f"..{np.nanmax(warp.hgt_sfc):.0f} m")
    return warp


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def mirror_previous_cycle(base_url: str, out_dir: str, new_cycle: str, workers: int) -> None:
    """Copy the currently-published cycle into out_dir so clients mid-session do not 404 on old-cycle frames.

    Best effort: a 404/failed fetch (e.g. first deployment) is tolerated and a partial mirror is discarded.
    """
    base = base_url.rstrip("/")
    try:
        prev = http_get(base + "/manifest.json", retries=2, timeout=(10, 30)).json()
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        log(f"Mirror: no previous manifest ({exc}); skipping")
        return
    prev_cycle = str(prev.get("cycle", ""))
    if not re.fullmatch(r"\d{10}", prev_cycle) or prev_cycle == new_cycle:
        return
    dest = os.path.join(out_dir, "hrrr", prev_cycle)
    if os.path.isdir(dest):
        return
    jobs = []
    for layer in prev.get("layers", {}).values():
        skip = set(layer.get("missingFrames", []))
        for fr in prev.get("frames", []):
            if fr["fh"] in skip:
                continue
            rel = layer["pathTemplate"].replace("{fh}", f"{int(fr['fh']):02d}")
            if not rel.startswith(f"hrrr/{prev_cycle}/") or ".." in rel:
                log(f"Mirror: unexpected path {rel}; skipping mirror")
                return
            jobs.append(rel)

    def grab(rel: str) -> None:
        data = http_get(f"{base}/{rel}").content
        path = os.path.join(out_dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh_out:
            fh_out.write(data)

    try:
        with cf.ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(grab, jobs))
        log(f"Mirror: kept previous cycle {prev_cycle} ({len(jobs)} files)")
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(dest, ignore_errors=True)
        log(f"Mirror: failed ({exc}); previous cycle not retained")


def prune_old_cycles(hrrr_dir: str, keep: int) -> None:
    cycles = sorted(d for d in os.listdir(hrrr_dir) if re.fullmatch(r"\d{10}", d))
    for old in cycles[:-keep]:
        shutil.rmtree(os.path.join(hrrr_dir, old), ignore_errors=True)
        log(f"Pruned old cycle {old}")


def layer_manifest(lid: str, cycle: str, missing: list[int]) -> dict:
    spec = LAYERS[lid]
    entry = {
        "id": lid, "label": spec["label"], "unit": spec["unit"],
        "min": spec["min"], "max": spec["max"],
    }
    if spec["encoding"] == "uv_rg":
        entry["componentMin"] = spec["componentMin"]
        entry["componentMax"] = spec["componentMax"]
    entry.update({
        "resampling": spec["resampling"], "encoding": spec["encoding"],
        "pathTemplate": "hrrr/" + cycle + "/" + lid + "/f{fh}.png",
        "missingFrames": missing,
    })
    return entry


def try_mirror_unchanged_cycle(
    base_url: str,
    out_dir: str,
    cycle: str,
    fhs: list[int],
    workers: int,
) -> bool:
    """Fast path: if `cycle` is already published on `base_url` with an identical build contract,
    mirror and verify all PNGs + manifest.json from `base_url` and skip the AWS GRIB2 rebuild.

    Returns True only when every single expected PNG and manifest.json is mirrored & validated;
    otherwise cleans up `cycle_dir` and returns False so main() falls back to a full GRIB2 build.
    """
    t_start = time.time()
    base = base_url.rstrip("/")
    try:
        live = http_get(base + "/manifest.json", retries=2, timeout=(10, 30)).json()
    except Exception as exc:  # noqa: BLE001
        log(f"Skip-check: could not fetch live manifest ({exc}); running full GRIB2 build")
        return False

    if not isinstance(live, dict):
        log("Skip-check: live manifest is not a JSON object; running full GRIB2 build")
        return False

    live_cycle = str(live.get("cycle", ""))
    live_layers = live.get("layers") if isinstance(live.get("layers"), dict) else {}
    live_frames = live.get("frames") if isinstance(live.get("frames"), list) else []

    if live_cycle != cycle:
        log(f"Skip-check: live cycle is {live_cycle or '<none>'} != target {cycle}; running full GRIB2 build")
        return False
    if live.get("horizonHours") != MAX_FH:
        log(f"Skip-check: horizonHours mismatch ({live.get('horizonHours')} != {MAX_FH}); running full GRIB2 build")
        return False
    if live.get("bbox") != BBOX:
        log("Skip-check: bbox mismatch; running full GRIB2 build")
        return False
    if live.get("grid") != {"width": GRID_W, "height": GRID_H}:
        log("Skip-check: grid mismatch; running full GRIB2 build")
        return False
    if len(live_frames) != len(fhs) or [int(fr.get("fh", -1)) for fr in live_frames] != fhs:
        log("Skip-check: frame list mismatch; running full GRIB2 build")
        return False
    if set(live_layers.keys()) != set(LAYERS.keys()):
        log("Skip-check: layer set mismatch; running full GRIB2 build")
        return False

    jobs: list[tuple[str, str]] = []
    for lid, spec in LAYERS.items():
        layer_entry = live_layers[lid]
        expected_missing = [fh for fh in fhs if fh == 0 and spec["skip_fh0"]]
        if sorted(int(x) for x in layer_entry.get("missingFrames", [])) != expected_missing:
            log(f"Skip-check: missingFrames mismatch on {lid}; running full GRIB2 build")
            return False
        tmpl = str(layer_entry.get("pathTemplate", ""))
        want_mode = "RGB" if spec["encoding"] == "uv_rg" else "L"
        skip_set = set(expected_missing)
        for fh in fhs:
            if fh in skip_set:
                continue
            rel = tmpl.replace("{fh}", f"{fh:02d}")
            if not rel.startswith(f"hrrr/{cycle}/") or ".." in rel:
                log(f"Skip-check: unexpected path {rel}; running full GRIB2 build")
                return False
            jobs.append((rel, want_mode))

    hrrr_dir = os.path.join(out_dir, "hrrr")
    cycle_dir = os.path.join(hrrr_dir, cycle)
    if os.path.isdir(cycle_dir):
        shutil.rmtree(cycle_dir)
    os.makedirs(cycle_dir, exist_ok=True)

    def grab_and_verify(job: tuple[str, str]) -> None:
        rel, want_mode = job
        data = http_get(f"{base}/{rel}", retries=3, timeout=(10, 45)).content
        if not data:
            raise RuntimeError(f"empty PNG response for {rel}")
        dest_path = os.path.join(out_dir, rel)
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        tmp_path = dest_path + ".tmp"
        with open(tmp_path, "wb") as fh_out:
            fh_out.write(data)
        os.replace(tmp_path, dest_path)
        with Image.open(dest_path) as im:
            im.load()
            if im.mode != want_mode or im.size != (GRID_W, GRID_H):
                raise RuntimeError(f"bad mirrored PNG {rel}: {im.mode} {im.size}")

    try:
        with cf.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(grab_and_verify, job) for job in jobs]
            for fut in cf.as_completed(futs):
                fut.result()

        os.makedirs(out_dir, exist_ok=True)
        tmp_manifest = os.path.join(out_dir, "manifest.json.tmp")
        with open(tmp_manifest, "w", encoding="utf-8") as fh_out:
            json.dump(live, fh_out, indent=2)
            fh_out.write("\n")
        os.replace(tmp_manifest, os.path.join(out_dir, "manifest.json"))
    except Exception as exc:  # noqa: BLE001
        log(f"Skip-check: mirror failed ({exc}); removing {cycle_dir} and falling back to full GRIB2 build")
        shutil.rmtree(cycle_dir, ignore_errors=True)
        return False

    log(f"Cycle {cycle} already live on mirror — mirrored {len(jobs)} PNGs in {time.time() - t_start:.1f}s (skipped GRIB2 rebuild)")
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, help="output directory (manifest.json + hrrr/<cycle>/...)")
    ap.add_argument("--step", type=int, default=1, help="forecast-hour step (default 1 = 49 hourly frames)")
    ap.add_argument("--cycle", help="force a cycle YYYYMMDDHH (must be complete)")
    ap.add_argument("--workers", type=int, default=6, help="concurrent frame workers")
    ap.add_argument("--mirror-from", help="base URL of the live site; its current cycle is copied into --out first")
    ap.add_argument("--keep", type=int, default=KEEP_CYCLES, help="cycles to retain in --out")
    ap.add_argument("--force-rebuild", action="store_true", help="rebuild GRIB2 frames even if target cycle is already live on --mirror-from")
    args = ap.parse_args()
    if args.step < 1 or MAX_FH % args.step != 0:
        sys.exit("--step must divide 48 (1,2,3,4,6,8,12,16,24,48)")

    t0 = time.time()
    cycle_t = find_complete_cycle(args.cycle)
    cycle = cycle_t.strftime("%Y%m%d%H")
    day, cc = cycle_t.strftime("%Y%m%d"), cycle_t.hour
    log(f"Using HRRR cycle {cycle} (step={args.step}h)")

    fhs = list(range(0, MAX_FH + 1, args.step))
    hrrr_dir = os.path.join(args.out, "hrrr")
    cycle_dir = os.path.join(hrrr_dir, cycle)

    if args.mirror_from and not args.force_rebuild:
        if try_mirror_unchanged_cycle(args.mirror_from, args.out, cycle, fhs, args.workers):
            prune_old_cycles(hrrr_dir, max(args.keep, 1))
            return 0
    if os.path.isdir(cycle_dir):
        shutil.rmtree(cycle_dir)
    os.makedirs(cycle_dir)

    try:
        warp = build_warp(day, cc)
        asnow = AsnowCache(day, cc, warp)
        with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {pool.submit(build_frame, fh, day, cc, warp, cycle_dir, asnow): fh for fh in fhs}
            for fut in cf.as_completed(futs):
                fut.result()  # raises -> whole build fails, nothing published
                log(f"  f{futs[fut]:02d} done")

        # Verify every expected file before publishing the manifest
        layers = {}
        for lid, spec in LAYERS.items():
            missing = [fh for fh in fhs if fh == 0 and spec["skip_fh0"]]
            want_mode = "RGB" if spec["encoding"] == "uv_rg" else "L"
            for fh in fhs:
                if fh in missing:
                    continue
                p = os.path.join(cycle_dir, lid, f"f{fh:02d}.png")
                with Image.open(p) as im:
                    if im.mode != want_mode or im.size != (GRID_W, GRID_H):
                        raise RuntimeError(f"bad PNG {p}: {im.mode} {im.size}")
            layers[lid] = layer_manifest(lid, cycle, missing)

        manifest = {
            "schemaVersion": 1,
            "model": "hrrr",
            "modelDisplayName": "NOAA HRRR v4 (3 km)",
            "isSample": False,
            "cycle": cycle,
            "cycleIso": iso(cycle_t),
            "generatedAt": iso(dt.datetime.now(dt.timezone.utc)),
            "horizonHours": MAX_FH,
            "bbox": BBOX,
            "projection": "EPSG:3857",
            "grid": {"width": GRID_W, "height": GRID_H},
            "frames": [
                {"fh": fh, "validTime": iso(cycle_t + dt.timedelta(hours=fh)), "label": f"F{fh:02d}"}
                for fh in fhs
            ],
            "layers": layers,
        }
        tmp = os.path.join(args.out, "manifest.json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh_out:
            json.dump(manifest, fh_out, indent=2)
            fh_out.write("\n")
        os.replace(tmp, os.path.join(args.out, "manifest.json"))  # atomic, written last
    except BaseException as exc:
        shutil.rmtree(cycle_dir, ignore_errors=True)  # never leave a partial cycle behind
        print(f"BUILD FAILED: {exc}", file=sys.stderr)
        return 1

    if args.mirror_from:
        mirror_previous_cycle(args.mirror_from, args.out, cycle, args.workers)
    prune_old_cycles(hrrr_dir, max(args.keep, 1))
    log(f"Done: cycle {cycle}, {len(fhs)} frames in {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
