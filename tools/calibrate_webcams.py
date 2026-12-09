#!/usr/bin/env python3
"""Reusable 10 m DEM (AWS Mapzen Terrarium z=14, USGS 3DEP-backed) + OSM Highway
Camera Pose & 3D Frustum Calibration CLI for EWAIC WYDOT Webcams.

Uses only dependencies already in model-data-pipeline/requirements.txt
(numpy, Pillow, requests) plus Python 3.11+ stdlib.

Usage:
  python tools/calibrate_webcams.py --all --staged-dir /path/to/calib --overlays-dir /path/to/overlays
  python tools/calibrate_webcams.py --cam wydot-wy130-green-rock --apply
  python tools/calibrate_webcams.py --all --apply
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import math
import os
import re
import shutil
import sys
import time
from pathlib import Path

import numpy as np
import requests
from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parents[2]
WEBCAMS_JSON = REPO_ROOT / "data" / "webcams.json"
REFRESH_PY = REPO_ROOT / "model-data-pipeline" / "scripts" / "refresh_webcams.py"
SEEDS_JSON = Path(__file__).resolve().parent / "calibration_seeds.json"
CACHE_DIR = Path("/tmp/ewaic_calib_terrarium_z14")

ZOOM = 14
TILE_SIZE = 256
EARTH_R_KM = 6371.0088
R_EFF_M = 7_433_000.0
DEG = math.pi / 180.0
RAD = 180.0 / math.pi
USER_AGENT = "model-data/1.0 (+https://github.com/dubJay/model-data)"


def enu_from(lat: float, lon: float, lat0: float, lon0: float) -> tuple[float, float]:
    return (
        (lon - lon0) * math.cos(lat0 * DEG) * 111_320.0,
        (lat - lat0) * 111_132.0,
    )


def dest_point(lat: float, lon: float, bearing_deg: float, range_km: float) -> tuple[float, float]:
    phi1, lam1 = lat * DEG, lon * DEG
    theta = bearing_deg * DEG
    delta = range_km / EARTH_R_KM
    sp1, cp1 = math.sin(phi1), math.cos(phi1)
    sd, cd = math.sin(delta), math.cos(delta)
    phi2 = math.asin(max(-1.0, min(1.0, sp1 * cd + cp1 * sd * math.cos(theta))))
    lam2 = lam1 + math.atan2(math.sin(theta) * sd * cp1, cd - sp1 * math.sin(phi2))
    return phi2 * RAD, (((lam2 * RAD) + 540.0) % 360.0) - 180.0


def angle_diff(a: float, b: float) -> float:
    return ((a - b + 540.0) % 360.0) - 180.0


def project_point(
    de: float, dn: float, du: float,
    yaw_deg: float, pitch_deg: float, hfov_deg: float, roll_deg: float,
    w: int, h: int,
) -> tuple[float, float, float] | None:
    yr, pr, rr = yaw_deg * DEG, pitch_deg * DEG, roll_deg * DEG
    sy, cy = math.sin(yr), math.cos(yr)
    sp, cp = math.sin(pr), math.cos(pr)
    sr, cr = math.sin(rr), math.cos(rr)
    fx, fy, fz = sy * cp, cy * cp, sp
    r0x, r0y, r0z = cy, -sy, 0.0
    u0x, u0y, u0z = -sy * sp, -cy * sp, cp
    rx, ry, rz = r0x * cr - u0x * sr, r0y * cr - u0y * sr, r0z * cr - u0z * sr
    ux, uy, uz = r0x * sr + u0x * cr, r0y * sr + u0y * cr, r0z * sr + u0z * cr
    zc = de * fx + dn * fy + du * fz
    if zc <= 1.0:
        return None
    xc = de * rx + dn * ry + du * rz
    yc = de * ux + dn * uy + du * uz
    f = (w / 2.0) / math.tan((hfov_deg * DEG) / 2.0)
    return (w / 2.0) + f * (xc / zc), (h / 2.0) - f * (yc / zc), zc


class TerrariumDEM:
    """AWS Mapzen Terrarium z=14 (~6.86 m/px, USGS 3DEP 1/3 arc-sec) elevation sampler."""

    def __init__(self, cache_dir: Path = CACHE_DIR):
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.tiles: dict[tuple[int, int], np.ndarray] = {}
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.downloads = 0

    def load_tile(self, tx: int, ty: int) -> np.ndarray:
        key = (tx, ty)
        if key in self.tiles:
            return self.tiles[key]
        path = self.cache_dir / f"{ZOOM}_{tx}_{ty}.png"
        if not path.exists() or path.stat().st_size < 100:
            url = f"https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{ZOOM}/{tx}/{ty}.png"
            for attempt in range(3):
                resp = self.session.get(url, timeout=(10, 30))
                if resp.status_code == 200:
                    path.write_bytes(resp.content)
                    self.downloads += 1
                    break
                time.sleep(1.0 * (attempt + 1))
            else:
                raise RuntimeError(f"Failed to download {url}")
        arr = np.asarray(Image.open(path).convert("RGB"), dtype=np.float64)
        elev = (arr[..., 0] * 256.0 + arr[..., 1] + arr[..., 2] / 256.0) - 32768.0
        self.tiles[key] = elev
        return elev

    def _sample_px(self, gx: int, gy: int) -> float:
        tile = self.load_tile(gx // TILE_SIZE, gy // TILE_SIZE)
        return float(tile[gy % TILE_SIZE, gx % TILE_SIZE])

    def elev_m(self, lat: float, lon: float) -> float:
        n = float(1 << ZOOM)
        fx = (lon + 180.0) / 360.0 * n * TILE_SIZE
        lr = lat * DEG
        fy = (1.0 - math.log(math.tan(lr) + 1.0 / math.cos(lr)) / math.pi) / 2.0 * n * TILE_SIZE
        x0, y0 = math.floor(fx), math.floor(fy)
        dx, dy = fx - x0, fy - y0
        z00 = self._sample_px(x0, y0)
        z10 = self._sample_px(x0 + 1, y0)
        z01 = self._sample_px(x0, y0 + 1)
        z11 = self._sample_px(x0 + 1, y0 + 1)
        z0 = z00 + (z10 - z00) * dx
        z1 = z01 + (z11 - z01) * dx
        return z0 + (z1 - z0) * dy


def detect_offline_image(arr: np.ndarray) -> bool:
    white = np.all(arr > 235, axis=-1)
    return float(np.mean(white)) >= 0.70


def extract_sky_horizon(arr: np.ndarray, cols: int = 48) -> tuple[float, list[tuple[int, int]]]:
    h, w, _ = arr.shape
    y_max = int(h * 0.72)
    ys: list[tuple[int, int | None]] = []
    for ci in range(cols):
        x = int((ci + 0.5) / cols * w)
        top = arr[4:15:2, x, :].astype(np.float64)
        luma = 0.299 * top[:, 0] + 0.587 * top[:, 1] + 0.114 * top[:, 2]
        top_sky = int(np.sum((luma > 105) & (top[:, 2] >= top[:, 0] - 18)))
        if top_sky < 4:
            ys.append((x, None))
            continue
        ref = arr[8, x, :].astype(np.float64)
        found_y: int | None = None
        for y in range(12, y_max, 2):
            px = arr[y, x, :].astype(np.float64)
            lu = 0.299 * px[0] + 0.587 * px[1] + 0.114 * px[2]
            diff = float(np.sum(np.abs(px - ref)))
            if lu < 95 or (diff > 55 and y > 16) or (px[0] > px[2] + 20 and lu < 185):
                found_y = y
                break
            ref = ref * 0.85 + px * 0.15
        ys.append((x, found_y))

    valid = [y for _, y in ys if y is not None]
    sky_frac = len(valid) / float(cols)
    filtered: list[tuple[int, int]] = []
    for idx, (x, y) in enumerate(ys):
        if y is None:
            continue
        neigh = sorted(v for _, v in ys[max(0, idx - 2):min(len(ys), idx + 3)] if v is not None)
        med = neigh[len(neigh) // 2]
        if abs(y - med) < h * 0.18:
            filtered.append((x, med))
    return sky_frac, filtered


def precompute_dem_skyline(dem: TerrariumDEM, lat: float, lon: float, eye_z: float, max_m: int = 8000) -> list[float]:
    sky = []
    for az in range(360):
        max_a = -math.inf
        d = 30
        while d <= max_m:
            rlat, rlon = dest_point(lat, lon, float(az), d / 1000.0)
            ez = dem.elev_m(rlat, rlon) - (d * d) / (2.0 * R_EFF_M)
            a = math.atan2(ez - eye_z, float(d))
            if a > max_a:
                max_a = a
            d += 20 if d < 600 else (50 if d < 2000 else 120)
        sky.append(max_a)
    return sky


def sample_skyline_rad(sky360: list[float], az_deg: float) -> float:
    a = az_deg % 360.0
    i0 = int(math.floor(a)) % 360
    i1 = (i0 + 1) % 360
    t = a - math.floor(a)
    return sky360[i0] * (1.0 - t) + sky360[i1] * t


def load_osm_roads(osm_path: Path | None, dem: TerrariumDEM, cam_lat: float, cam_lon: float) -> list[list[dict]]:
    if not osm_path or not osm_path.exists():
        return []
    data = json.loads(osm_path.read_text(encoding="utf-8"))
    chains = []
    for key in ("stitchedChains", "secondaryChains"):
        for c in data.get(key) or []:
            chains.append(c.get("coordinatesLatLon") or c.get("coords") or [])

    polylines: list[list[dict]] = []
    for pts in chains:
        if len(pts) < 2:
            continue
        seg: list[dict] = []
        for (la0, lo0), (la1, lo1) in zip(pts, pts[1:]):
            e0, n0 = enu_from(la0, lo0, cam_lat, cam_lon)
            e1, n1 = enu_from(la1, lo1, cam_lat, cam_lon)
            if math.hypot(e0, n0) > 1050 and math.hypot(e1, n1) > 1050:
                if len(seg) >= 2:
                    polylines.append(seg)
                seg = []
                continue
            dist = math.hypot(e1 - e0, n1 - n0)
            steps = max(1, math.ceil(dist / 10.0))
            for k in range(steps + 1):
                if k == 0 and seg:
                    continue
                t = k / float(steps)
                la, lo = la0 + (la1 - la0) * t, lo0 + (lo1 - lo0) * t
                e, n = enu_from(la, lo, cam_lat, cam_lon)
                seg.append({"lat": la, "lon": lo, "e": e, "n": n, "z": dem.elev_m(la, lo), "dist": math.hypot(e, n)})
        if len(seg) >= 2:
            polylines.append(seg)
    return polylines


def fit_hybrid_pose(
    arr: np.ndarray,
    sky360: list[float],
    polylines: list[list[dict]],
    eye_z: float,
    init_yaw: float,
    is_overlook: bool,
    view_seed: dict | None,
) -> dict:
    if view_seed and view_seed.get("pose"):
        ps = view_seed["pose"]
        return {
            "yaw": float(ps["yawDeg"]),
            "pitch": float(ps["pitchDeg"]),
            "hfov": float(ps["hfovDeg"]),
            "roll": float(ps.get("rollDeg", 0.0)),
            "mode": "seed_locked",
            "sky_rms": None,
        }

    h, w, _ = arr.shape
    sky_frac, obs_sky = extract_sky_horizon(arr)
    road_pts = view_seed.get("roadPoints") if view_seed else None
    init_cfg = (view_seed or {}).get("init") or {}
    yaw_center = float(init_cfg.get("yawDeg", init_yaw))
    init_pitch = float(init_cfg.get("pitchDeg", -2.0 if is_overlook else (-14.0 if sky_frac < 0.15 else -8.5)))
    init_hfov = float(init_cfg.get("hfovDeg", 55.0 if w > 1000 else 48.0))

    ahead_roads = [
        pt
        for pl in polylines
        for pt in pl
        if 18.0 <= pt["dist"] <= 600.0
        and abs(angle_diff((math.atan2(pt["e"], pt["n"]) * RAD) % 360.0, yaw_center)) < 48.0
    ]

    def eval_cost(yaw: float, pitch: float, hfov: float, roll: float) -> float:
        f = (w / 2.0) / math.tan((hfov * DEG) / 2.0)
        vfov = 2.0 * math.atan((h / 2.0) / f) * RAD
        cost = 0.0
        if sky_frac >= 0.25 and len(obs_sky) >= 8:
            sq = 0.0
            for x, oy in obs_sky:
                az = yaw + math.atan((x - w / 2.0) / f) * RAD
                py = (h / 2.0) - f * math.tan(sample_skyline_rad(sky360, az) - pitch * DEG)
                err = (py - oy) / float(h)
                sq += err * err
            cost += math.sqrt(sq / len(obs_sky)) * 2.5
        elif sky_frac < 0.15:
            top_a = (pitch + vfov / 2.0) * DEG
            min_sky = min(sample_skyline_rad(sky360, yaw + da) for da in (-15, 0, 15))
            cost += max(0.0, (top_a - min_sky) * 5.0)

        if road_pts and len(ahead_roads) >= 5:
            proj = []
            for pt in ahead_roads:
                du = (pt["z"] - (pt["dist"] ** 2) / (2.0 * R_EFF_M)) - eye_z
                pr = project_point(pt["e"], pt["n"], du, yaw, pitch, hfov, roll, w, h)
                if pr:
                    proj.append((pr[0], pr[1]))
            if len(proj) >= 5:
                sq = 0.0
                for ox, oy in road_pts:
                    ou, ov = ox * w, oy * h
                    sq += min(((pu - ou) / w) ** 2 + ((pv - ov) / h) ** 2 for pu, pv in proj)
                cost += math.sqrt(sq / len(road_pts)) * 6.0
            else:
                cost += 5.0
        elif not is_overlook and len(ahead_roads) >= 5:
            in_view = near_cnt = 0
            near_y_err = 0.0
            total_near = sum(1 for pt in ahead_roads if pt["dist"] <= 300.0)
            for pt in ahead_roads:
                if pt["dist"] > 300.0:
                    continue
                du = (pt["z"] - (pt["dist"] ** 2) / (2.0 * R_EFF_M)) - eye_z
                pr = project_point(pt["e"], pt["n"], du, yaw, pitch, hfov, roll, w, h)
                if pr and w * 0.05 <= pr[0] <= w * 0.95 and h * 0.15 <= pr[1] <= h * 0.99:
                    in_view += 1
                    if 40.0 <= pt["dist"] <= 150.0:
                        near_y_err += abs((pr[1] / float(h)) - 0.62)
                        near_cnt += 1
            cost += (1.0 - in_view / max(total_near, 1)) * 0.8
            if near_cnt > 0:
                cost += (near_y_err / near_cnt) * 0.3

        cost += (abs(angle_diff(yaw, yaw_center)) / 25.0) ** 2 * 0.12
        cost += (abs(hfov - init_hfov) / 20.0) ** 2 * 0.15
        cost += (abs(roll) / 4.0) ** 2 * 0.25
        return cost

    best_p = [yaw_center, init_pitch, init_hfov, 0.0]
    best_c = eval_cost(*best_p)
    for dy in range(-18, 19, 6):
        for pt in range(-18, 3, 4):
            for hf in (42.0, 52.0, 62.0):
                cand = [(yaw_center + dy) % 360.0, float(pt), hf, 0.0]
                c = eval_cost(*cand)
                if c < best_c:
                    best_c, best_p = c, cand

    steps = [3.0, 2.0, 3.0, 0.8]
    for _ in range(4):
        improved = True
        while improved:
            improved = False
            for i in range(4):
                for d in (-1, 1):
                    cand = list(best_p)
                    cand[i] += d * steps[i]
                    cand[0] %= 360.0
                    cand[1] = max(-28.0, min(6.0, cand[1]))
                    cand[2] = max(32.0, min(76.0, cand[2]))
                    cand[3] = max(-4.0, min(4.0, cand[3]))
                    c = eval_cost(*cand)
                    if c < best_c - 1e-4:
                        best_c, best_p, improved = c, cand, True
        steps = [s * 0.45 for s in steps]

    sky_rms = None
    if sky_frac >= 0.25 and len(obs_sky) >= 8:
        f = (w / 2.0) / math.tan((best_p[2] * DEG) / 2.0)
        sq = sum(
            ((h / 2.0) - f * math.tan(sample_skyline_rad(sky360, best_p[0] + math.atan((x - w / 2.0) / f) * RAD) - best_p[1] * DEG) - oy) ** 2
            for x, oy in obs_sky
        )
        sky_rms = round(math.sqrt(sq / len(obs_sky)), 1)

    return {
        "yaw": round(best_p[0], 2),
        "pitch": round(best_p[1], 2),
        "hfov": round(best_p[2], 2),
        "roll": round(best_p[3], 2),
        "mode": "seed_road_fit" if road_pts else ("hybrid_sky_osm" if sky_frac >= 0.25 else "osm_no_sky"),
        "sky_rms": sky_rms,
    }


def frustum_viewshed_10m(
    dem: TerrariumDEM, lat: float, lon: float, eye_z: float,
    yaw_deg: float, pitch_deg: float, hfov_deg: float, w: int, h: int, max_km: float,
) -> tuple[float, list[float]]:
    vfov_deg = 2.0 * math.atan(math.tan((hfov_deg * DEG) / 2.0) * (h / float(w))) * RAD
    v_min = (pitch_deg - vfov_deg / 2.0) * DEG
    v_max = (pitch_deg + vfov_deg / 2.0) * DEG
    start_b = yaw_deg - hfov_deg / 2.0
    max_m = round(max_km * 1000.0)
    rays: list[float] = []
    for i in range(13):
        az = start_b + (i / 12.0) * hfov_deg
        max_alpha = -math.inf
        last_vis_d = 0.0
        shadow_run = 0.0
        d = 20
        while d <= max_m:
            rlat, rlon = dest_point(lat, lon, az, d / 1000.0)
            ez = dem.elev_m(rlat, rlon) - (d * d) / (2.0 * R_EFF_M)
            alpha = math.atan2(ez - eye_z, float(d))
            if alpha >= max_alpha - 0.0015:
                if alpha > max_alpha:
                    max_alpha = alpha
                shadow_run = 0.0
                if v_min <= alpha <= v_max:
                    last_vis_d = float(d)
                elif alpha > v_max and last_vis_d > 0:
                    break
            else:
                shadow_run += 5.0
                if shadow_run >= 200.0 and last_vis_d > 0:
                    break
            d += 5
        rays.append(round(min(max_km, max(0.05, last_vis_d / 1000.0)), 2))
    return round(vfov_deg, 2), rays


def render_verification_overlay(
    img: Image.Image, out_path: Path, sky360: list[float], polylines: list[list[dict]],
    eye_z: float, pose: dict, hud: str,
) -> None:
    out = img.convert("RGB").copy()
    w, h = out.size
    draw = ImageDraw.Draw(out)
    yaw, pitch, hfov, roll = pose["yaw"], pose["pitch"], pose["hfov"], pose["roll"]
    scale = max(1.0, w / 704.0)
    lw = max(2, round(3 * scale))
    dr = max(4, round(5 * scale))
    f = (w / 2.0) / math.tan((hfov * DEG) / 2.0)

    # 1. Green dashed 0-deg horizon
    step = max(8, round(8 * scale))
    prev_h = None
    for idx, col in enumerate(range(0, w + 1, step)):
        az = yaw + math.atan((col - w / 2.0) / f) * RAD
        pr = project_point(math.sin(az * DEG) * 5000.0, math.cos(az * DEG) * 5000.0, 0.0, yaw, pitch, hfov, roll, w, h)
        if pr and 0 <= pr[1] < h:
            if prev_h and (idx % 2 == 0):
                draw.line([prev_h[:2], pr[:2]], fill=(0, 255, 102), width=max(2, round(2 * scale)))
            prev_h = pr
        else:
            prev_h = None

    # 2. Cyan 10m DEM skyline
    sky_pts = []
    cstep = max(10, round(12 * scale))
    for col in range(0, w + 1, cstep):
        az = yaw + math.atan((col - w / 2.0) / f) * RAD
        a = sample_skyline_rad(sky360, az)
        pr = project_point(math.sin(az * DEG) * 2000.0, math.cos(az * DEG) * 2000.0, 2000.0 * math.tan(a), yaw, pitch, hfov, roll, w, h)
        if pr and 0 <= pr[0] < w and 0 <= pr[1] < h:
            sky_pts.append(pr[:2])
    for p0, p1 in zip(sky_pts, sky_pts[1:]):
        if abs(p1[0] - p0[0]) <= cstep * 3:
            draw.line([p0, p1], fill=(0, 229, 255), width=max(2, round(2.5 * scale)))

    # 3. Red 3D OSM highway + Yellow 50/100/200/300m dots
    drawn_dots: set[int] = set()
    for pl in polylines:
        prev_p = None
        for pt in pl:
            if pt["dist"] < 12.0 or pt["dist"] > 900.0:
                prev_p = None
                continue
            du = (pt["z"] - (pt["dist"] ** 2) / (2.0 * R_EFF_M)) - eye_z
            pr = project_point(pt["e"], pt["n"], du, yaw, pitch, hfov, roll, w, h)
            if pr and -50 <= pr[0] <= w + 50 and -50 <= pr[1] <= h + 50:
                if prev_p:
                    draw.line([prev_p[:2], pr[:2]], fill=(255, 59, 0), width=lw)
                prev_p = pr
                for dt_m in (50, 100, 200, 300):
                    if dt_m not in drawn_dots and abs(pt["dist"] - dt_m) < 7.0 and 0 <= pr[0] < w and 0 <= pr[1] < h:
                        x, y = pr[0], pr[1]
                        draw.ellipse([x - dr - 2, y - dr - 2, x + dr + 2, y + dr + 2], fill=(18, 18, 18))
                        draw.ellipse([x - dr, y - dr, x + dr, y + dr], fill=(255, 230, 0))
                        drawn_dots.add(dt_m)
            else:
                prev_p = None

    draw.rectangle([0, 0, min(w - 1, len(hud) * 7 + 16), 22], fill=(14, 18, 26))
    draw.text((8, 5), hud, fill=(245, 248, 252))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out.save(out_path, format="PNG")


def apply_calibration(webcams_doc: dict, results: dict) -> None:
    for cam in webcams_doc["cameras"]:
        res = results.get(cam["id"])
        if not res:
            continue
        cam["lat"] = round(res["lat"], 6)
        cam["lon"] = round(res["lon"], 6)
        for v in cam["views"]:
            vr = res["views"].get(v["id"])
            if not vr:
                continue
            v["bearingDeg"] = round(vr["yaw"], 1)
            v["fovDeg"] = round(vr["hfov"], 1)
            v["pitchDeg"] = round(vr["pitch"], 1)
            v["viewshedKm"] = vr["viewshed_km"]
    webcams_doc["generatedAt"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    WEBCAMS_JSON.write_text(json.dumps(webcams_doc, indent=2) + "\n", encoding="utf-8")

    py = REFRESH_PY.read_text(encoding="utf-8")
    vmap: dict[str, list[float]] = {}
    pmap: dict[str, dict[str, float]] = {}
    for c in webcams_doc["cameras"]:
        for v in c["views"]:
            if v.get("viewshedKm"):
                vmap[v["id"]] = v["viewshedKm"]
            if c.get("provider") == "WYDOT" and v.get("bearingDeg") is not None:
                pmap[v["id"]] = {
                    "bearingDeg": v["bearingDeg"],
                    "fovDeg": v["fovDeg"],
                    "pitchDeg": v["pitchDeg"],
                }

    for cam_id, res in results.items():
        pat = re.compile(rf'(id="{re.escape(cam_id)}".*?lat=)(-?\d+\.\d+)(,\s*lon=)(-?\d+\.\d+)', re.DOTALL)
        if not pat.search(py):
            raise RuntimeError(f"Could not find {cam_id} lat/lon in {REFRESH_PY}")
        py = pat.sub(rf'\g<1>{res["lat"]:.6f}\g<3>{res["lon"]:.6f}', py, count=1)

    v_lines = ["VIEWSHEDS_KM: dict[str, list[float]] = {"] + [f'    "{k}": {v},' for k, v in vmap.items()] + ["}"]
    p_lines = ["CALIBRATED_POSES: dict[str, dict[str, float]] = {"] + [
        f'    "{k}": {{"bearingDeg": {v["bearingDeg"]}, "fovDeg": {v["fovDeg"]}, "pitchDeg": {v["pitchDeg"]}}},'
        for k, v in pmap.items()
    ] + ["}"]
    combined = "\n".join(v_lines) + "\n\n" + "\n".join(p_lines) + "\n"
    if "CALIBRATED_POSES:" in py:
        py = re.sub(r"VIEWSHEDS_KM:.*?CALIBRATED_POSES:.*?\n\}\n", combined, py, flags=re.DOTALL)
    else:
        py = re.sub(r"VIEWSHEDS_KM:.*?\n\}\n", combined, py, flags=re.DOTALL)

    if "if vid in CALIBRATED_POSES:" not in py:
        anchor = '            if vid in VIEWSHEDS_KM:\n                view_entry["viewshedKm"] = VIEWSHEDS_KM[vid]'
        repl = (
            '            if vid in CALIBRATED_POSES:\n'
            '                pose = CALIBRATED_POSES[vid]\n'
            '                view_entry["bearingDeg"] = pose["bearingDeg"]\n'
            '                view_entry["fovDeg"] = pose["fovDeg"]\n'
            '                view_entry["pitchDeg"] = pose["pitchDeg"]\n'
            '            if vid in VIEWSHEDS_KM:\n'
            '                view_entry["viewshedKm"] = VIEWSHEDS_KM[vid]'
        )
        if anchor not in py:
            raise RuntimeError(f"VIEWSHEDS_KM anchor missing in {REFRESH_PY}")
        py = py.replace(anchor, repl, 1)

    REFRESH_PY.write_text(py, encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cam", action="append", default=[], help="Calibrate specific WYDOT camera ID (repeatable)")
    ap.add_argument("--all", action="store_true", help="Calibrate all WYDOT cameras in data/webcams.json")
    ap.add_argument("--staged-dir", type=Path, help="Directory with staged <camId>__<viewId>.png & <camId>__osm.json")
    ap.add_argument("--overlays-dir", type=Path, help="Output directory for verification overlay PNGs")
    ap.add_argument("--apply", action="store_true", help="Write calibrated poses & viewsheds to webcams.json + refresh_webcams.py")
    ap.add_argument("--keep-cache", action="store_true", help="Keep /tmp Terrarium z=14 tile cache on exit")
    args = ap.parse_args()

    if not args.all and not args.cam:
        ap.error("Specify --all or --cam <id>")

    webcams_doc = json.loads(WEBCAMS_JSON.read_text(encoding="utf-8"))
    seeds = json.loads(SEEDS_JSON.read_text(encoding="utf-8")) if SEEDS_JSON.exists() else {"cameras": {}}
    manifest_by_view: dict[str, dict] = {}
    if args.staged_dir and (args.staged_dir / "fetch_manifest.json").exists():
        for row in json.loads((args.staged_dir / "fetch_manifest.json").read_text(encoding="utf-8")):
            manifest_by_view[row["viewId"]] = row

    target_cams = [
        c for c in webcams_doc["cameras"]
        if c.get("provider") == "WYDOT" and (args.all or c["id"] in args.cam)
    ]

    dem = TerrariumDEM()
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    results: dict[str, dict] = {}

    print(f"=== EWAIC 10m DEM (Terrarium z={ZOOM}) + OSM Webcam Calibration ===")
    print("| Camera — View | Status | Yaw | Pitch | HFOV | VFOV | Med/Max km | Notes |")
    print("| --- | --- | ---: | ---: | ---: | ---: | --- | --- |")

    for cam in target_cams:
        cam_seed = (seeds.get("cameras") or {}).get(cam["id"]) or {}
        lat = float(cam_seed.get("lat", cam["lat"]))
        lon = float(cam_seed.get("lon", cam["lon"]))
        eye_h = float(cam_seed.get("eyeHeightM", 8.0))
        eye_z = dem.elev_m(lat, lon) + eye_h

        has_overlook = any(re.search(r"elk mountain|colorado mountain", v["label"], re.I) for v in cam["views"])
        sky360 = precompute_dem_skyline(dem, lat, lon, eye_z, 15_000 if has_overlook else 6_000)

        osm_path = None
        if args.staged_dir:
            cand = args.staged_dir / f"{cam['id']}__osm.json"
            if cand.exists():
                osm_path = cand
            elif cam["id"] == "wydot-us16-powder-river-pass" and (args.staged_dir.parent / "prp_us16_osm.json").exists():
                osm_path = args.staged_dir.parent / "prp_us16_osm.json"
        polylines = load_osm_roads(osm_path, dem, lat, lon)

        cam_views_res: dict[str, dict] = {}
        for view in cam["views"]:
            if view.get("bearingDeg") is None:
                continue
            is_overlook = bool(re.search(r"elk mountain|colorado mountain", view["label"], re.I))
            max_km = 15.0 if is_overlook else 6.0
            v_seed = (cam_seed.get("views") or {}).get(view["id"])

            img: Image.Image | None = None
            offline = bool((manifest_by_view.get(view["id"]) or {}).get("suspectedOffline"))
            if not offline and args.staged_dir:
                p = args.staged_dir / f"{cam['id']}__{view['id']}.png"
                if not p.exists() and cam["id"] == "wydot-us16-powder-river-pass":
                    p = args.staged_dir.parent / f"prp_{view['label'].lower()}_live.png"
                if p.exists():
                    img = Image.open(p).convert("RGB")
            elif not offline and view.get("url"):
                try:
                    resp = session.get(view["url"], timeout=(10, 20))
                    if resp.status_code == 200:
                        img = Image.open(io.BytesIO(resp.content)).convert("RGB")
                except Exception:  # noqa: BLE001
                    img = None

            if img is not None:
                arr = np.asarray(img, dtype=np.uint8)
                if detect_offline_image(arr):
                    offline = True
            else:
                offline = True

            if offline:
                yaw, hfov, pitch = float(view["bearingDeg"]), float(view.get("fovDeg") or 55.0), 0.0
                vfov, vs = frustum_viewshed_10m(dem, lat, lon, eye_z, yaw, pitch, hfov, 800, 450, max_km)
                svs = sorted(vs)
                cam_views_res[view["id"]] = {"yaw": yaw, "pitch": pitch, "hfov": hfov, "vfov": vfov, "viewshed_km": vs, "status": "OFFLINE"}
                print(f"| {cam['name']} — {view['label']} | [OFFLINE] | {yaw:.1f} | {pitch:.1f} | {hfov:.1f} | {vfov:.1f} | {svs[6]:.2f} / {svs[-1]:.2f} | 10m DEM horizontal fallback |")
                continue

            w, h = img.size
            pose = fit_hybrid_pose(arr, sky360, polylines, eye_z, float(view["bearingDeg"]), is_overlook, v_seed)
            vfov, vs = frustum_viewshed_10m(dem, lat, lon, eye_z, pose["yaw"], pose["pitch"], pose["hfov"], w, h, max_km)
            svs = sorted(vs)
            cam_views_res[view["id"]] = {"yaw": pose["yaw"], "pitch": pose["pitch"], "hfov": pose["hfov"], "vfov": vfov, "viewshed_km": vs, "status": "OK"}

            if args.overlays_dir:
                out_png = args.overlays_dir / f"{view['id']}_overlay.png"
                hud = f"{cam['name']} {view['label']} | YAW={pose['yaw']:.1f} PITCH={pose['pitch']:.1f} HFOV={pose['hfov']:.1f} | MED={svs[6]:.2f}KM"
                render_verification_overlay(img, out_png, sky360, polylines, eye_z, pose, hud)

            note = f"{pose['mode']} skyRMS={pose['sky_rms']}px" if pose.get("sky_rms") is not None else pose["mode"]
            print(f"| {cam['name']} — {view['label']} | OK | {pose['yaw']:.1f} | {pose['pitch']:.1f} | {pose['hfov']:.1f} | {vfov:.1f} | {svs[6]:.2f} / {svs[-1]:.2f} | {note} |")

        results[cam["id"]] = {"lat": lat, "lon": lon, "eye_h": eye_h, "views": cam_views_res}

    if args.apply:
        apply_calibration(webcams_doc, results)
        print(f"\nAPPLIED calibrated poses & 10m viewsheds to {WEBCAMS_JSON} and {REFRESH_PY}!")

    print(f"\nDownloaded {dem.downloads} Terrarium z={ZOOM} tiles.")
    if not args.keep_cache:
        shutil.rmtree(CACHE_DIR, ignore_errors=True)
        print(f"Cleaned {CACHE_DIR}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
