#!/usr/bin/env python3
"""Refresh EWAIC mountain-pass & ski-area webcams.json for GitHub Pages.

Scrapes fresh WYDOT camera cache `ref=` URLs from https://www.wyoroad.info/pls/Browse/WRR.Cameras
for the 11 EWAIC mountain-pass sites (matching strictly on `Web Camera Name:` so Nearest Town
never collides with camera names like Powder River Pass vs Big Horn County Line) and merges
OSM-calibrated coordinates, calibrated FOV bearings, and the Snowy Range Ski Area (CameraFTP)
+ Antelope Butte (IPCamLive) iframe cameras.

Usage:
  python scripts/refresh_webcams.py --out dist/webcams.json [--mirror-from URL]
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time

import requests

WYDOT_CAMERAS_URL = "https://www.wyoroad.info/pls/Browse/WRR.Cameras"
WYDOT_BASE = "https://www.wyoroad.info"

WYDOT_SITES = [
    dict(
        id="wydot-us14-antelope-butte", match="Antelope Butte", name="US-14 Antelope Butte",
        route="US-14", milepost=35.07, zoneId="big-horns", lat=44.61403, lon=-107.52161, elevationFt=8380,
        bearings={"south": 192, "north": 353, "road surface": None},
    ),
    dict(
        id="wydot-us14-granite-pass", match="Granite Pass", name="US-14 Granite Pass",
        route="US-14", milepost=38.95, zoneId="big-horns", lat=44.65264, lon=-107.49686, elevationFt=9033,
        bearings={"southwest": 206, "northeast": 10, "road surface": None},
    ),
    dict(
        id="wydot-us14-burgess-jct", match="Burgess Jct", name="US-14 Burgess Junction",
        route="US-14", milepost=47.75, zoneId="big-horns", lat=44.77390, lon=-107.51516, elevationFt=8038,
        bearings={"south": 200, "north": 47, "us 14 a": 230, "road surface": None},
    ),
    dict(
        id="wydot-us14-dayton", match="Dayton", name="US-14 Dayton",
        route="US-14", milepost=82.59, zoneId="big-horns", lat=44.86716, lon=-107.27143, elevationFt=3960,
        bearings={"south": 222, "north": 40, "road surface": None},
    ),
    dict(
        id="wydot-us16-bighorn-county-line", match="Big Horn County Line", name="US-16 Big Horn County Line",
        route="US-16", milepost=44.01, zoneId="big-horns", lat=44.16701, lon=-107.24837, elevationFt=8950,
        bearings={"west": 197, "east": 8, "road surface": None},
    ),
    dict(
        id="wydot-us16-powder-river-pass", match="Powder River Pass", name="US-16 Powder River Pass",
        route="US-16", milepost=55.60, zoneId="big-horns", lat=44.15230, lon=-107.08452, elevationFt=9666,
        bearings={"west": 335, "east": 131, "road surface": None},
    ),
    dict(
        id="wydot-wy130-green-rock", match="Green Rock Trailhead", name="WY-130 Green Rock Trailhead",
        route="WY-130", milepost=33.90, zoneId="snowy-range", lat=41.34886, lon=-106.21645, elevationFt=9920,
        bearings={"west": 293, "east": 98, "road surface": None}, rangeKm=2.25,
    ),
    dict(
        id="wydot-wy130-cr406-saratoga", match="County Road 406", name="WY-130 CR 406 (Saratoga)",
        route="WY-130", milepost=8.30, zoneId="snowy-range", lat=41.62538, lon=-106.81075, elevationFt=7180,
        bearings={"south": 196, "north": 5, "road surface": None, "elk mountain": 88},
    ),
    dict(
        id="wydot-wy230-woods-creek", match="Woods Creek", name="WY-230 Woods Creek",
        route="WY-230", milepost=33.20, zoneId="snowy-range", lat=41.07640, lon=-106.09521, elevationFt=7690,
        bearings={"east": 89, "west": 255, "road surface": None},
    ),
    dict(
        id="wydot-wy230-skyline", match="Skyline", name="WY-230 Skyline",
        route="WY-230", milepost=113.20, zoneId="sierra-madre", lat=41.13660, lon=-106.57594, elevationFt=7320,
        bearings={"west": 325, "east": 136, "road surface": None, "colorado mountain": 189},
    ),
    dict(
        id="wydot-wy789-overland-trail", match="Overland Trail Monument", name="WY-789 Overland Trail Monument",
        route="WY-789", milepost=19.18, zoneId="sierra-madre", lat=41.45710, lon=-107.76204, elevationFt=6720,
        bearings={"south": 177, "north": 359, "road surface": None},
    ),
]

STATIC_CAMERAS = [
    {
        "id": "snowy-range-ski-area",
        "name": "Snowy Range Ski Area",
        "route": "WY-130",
        "milepost": None,
        "provider": "Snowy Range Ski Area",
        "zoneId": "snowy-range",
        "lat": 41.34099,
        "lon": -106.18260,
        "elevationFt": 9100,
        "sourceUrl": "https://snowyrangeski.com/webcams/",
        "views": [
            {"id": "snowy-range-snow-cam", "label": "Snow Cam", "type": "iframe",
             "url": "https://www.cameraftp.com/Camera/Cameraplayer.aspx?parentID=397142069&shareID=17935300&isEmbedded=true&mode=live",
             "bearingDeg": 225, "fovDeg": 40, "rangeKm": 0.5},
            {"id": "snowy-range-base", "label": "Base Webcam", "type": "iframe",
             "url": "https://www.cameraftp.com/file/PublishCameraplayer.aspx?parentID=224864296&shareID=13751043&isEmbedded=true&mode=live",
             "bearingDeg": 222, "fovDeg": 65, "rangeKm": 1.5},
            {"id": "snowy-range-sundance", "label": "Sundance Webcam", "type": "iframe",
             "url": "https://www.cameraftp.com/file/PublishCameraplayer.aspx?parentID=224855203&shareID=13750595&isEmbedded=true&mode=live",
             "lat": 41.33671, "lon": -106.16590,
             "bearingDeg": 260, "fovDeg": 60, "rangeKm": 1.5},
            {"id": "snowy-range-chute", "label": "Chute Webcam", "type": "iframe",
             "url": "https://www.cameraftp.com/file/PublishCameraplayer.aspx?parentID=224864295&shareID=13789949&isEmbedded=true&mode=live",
             "bearingDeg": 233, "fovDeg": 55, "rangeKm": 1.5},
            {"id": "snowy-range-colt", "label": "Colt Webcam", "type": "iframe",
             "url": "https://www.cameraftp.com/Camera/Cameraplayer.aspx?parentID=300668346&shareID=14584106&isEmbedded=true&mode=live",
             "bearingDeg": 176, "fovDeg": 60, "rangeKm": 0.6},
        ],
    },
    {
        "id": "antelope-butte-ski",
        "name": "Antelope Butte",
        "route": "US-14",
        "milepost": None,
        "provider": "Antelope Butte",
        "zoneId": "big-horns",
        "lat": 44.61151,
        "lon": -107.51518,
        "elevationFt": 8500,
        "sourceUrl": "https://www.ipcamlive.com/antelopebuttepowstick",
        "views": [
            {"id": "antelope-butte-powstick", "label": "Pow Stick Live", "type": "iframe",
             "url": "https://www.ipcamlive.com/antelopebuttepowstick",
             "bearingDeg": 172, "fovDeg": 50, "rangeKm": 1.2},
        ],
    },
]

VIEWSHEDS_KM: dict[str, list[float]] = {
    "wydot-us14-antelope-butte-south": [1.36, 1.32, 1.28, 1.28, 1.32, 1.0, 1.4, 1.44, 1.52, 1.6, 0.25, 0.25, 0.25],
    "wydot-us14-antelope-butte-north": [0.32, 0.32, 0.32, 0.28, 2.28, 2.32, 2.16, 2.2, 2.2, 2.2, 2.24, 1.08, 1.12],
    "wydot-us14-granite-pass-southwest": [1.16, 1.2, 1.2, 1.2, 1.16, 1.16, 2.48, 0.28, 0.28, 0.32, 0.96, 0.88, 0.84],
    "wydot-us14-granite-pass-northeast": [1.68, 1.72, 1.76, 2.52, 3.28, 3.36, 5.76, 5.6, 5.36, 0.88, 0.92, 0.92, 0.88],
    "wydot-us14-burgess-jct-south": [0.68, 0.68, 0.68, 0.72, 0.8, 1.64, 1.76, 0.64, 0.64, 0.64, 0.64, 0.68, 0.68],
    "wydot-us14-burgess-jct-north": [1.12, 2.0, 1.92, 1.88, 1.92, 1.88, 1.52, 1.44, 1.4, 1.36, 1.4, 1.2, 1.12],
    "wydot-us14-burgess-jct-us-14-a": [0.64, 0.64, 0.64, 0.64, 0.64, 0.68, 0.68, 0.68, 0.68, 0.68, 0.68, 0.68, 0.68],
    "wydot-us14-dayton-south": [0.25, 0.25, 1.0, 0.64, 1.16, 0.92, 0.92, 1.96, 2.2, 2.24, 2.2, 4.08, 4.56],
    "wydot-us14-dayton-north": [2.16, 2.0, 3.0, 3.16, 3.28, 5.52, 5.44, 5.68, 5.8, 1.84, 2.16, 6.0, 6.0],
    "wydot-us16-bighorn-county-line-west": [0.4, 0.44, 0.48, 0.52, 0.56, 0.6, 0.72, 0.72, 1.84, 1.8, 1.72, 1.12, 1.52],
    "wydot-us16-bighorn-county-line-east": [4.0, 3.76, 4.48, 1.76, 1.72, 0.56, 0.6, 0.56, 0.56, 0.52, 0.52, 0.52, 0.4],
    "wydot-us16-powder-river-pass-east": [0.48, 0.44, 0.4, 0.36, 0.4, 0.44, 0.52, 0.52, 0.52, 0.48, 0.48, 0.48, 0.68],
    "wydot-us16-powder-river-pass-west": [0.25, 0.25, 0.25, 0.25, 0.25, 0.25, 0.25, 0.25, 0.25, 0.25, 0.25, 0.25, 0.25],
    "wydot-wy130-green-rock-west": [0.72, 0.76, 0.8, 0.25, 0.25, 0.25, 0.25, 0.25, 2.32, 0.88, 0.88, 0.8, 0.64],
    "wydot-wy130-green-rock-east": [0.48, 0.48, 0.48, 0.52, 0.52, 0.6, 0.6, 1.36, 1.4, 0.92, 0.88, 0.56, 0.52],
    "wydot-wy130-cr406-saratoga-south": [2.52, 2.44, 2.08, 1.84, 1.48, 1.24, 6.0, 3.24, 2.56, 2.2, 1.76, 3.88, 3.48],
    "wydot-wy130-cr406-saratoga-north": [1.24, 1.32, 1.48, 1.6, 2.72, 1.08, 0.92, 4.64, 5.2, 5.24, 5.28, 6.0, 6.0],
    "wydot-wy130-cr406-saratoga-elk-mountain": [15.0, 11.32, 12.36, 15.0, 11.0, 9.92, 12.64, 15.0, 8.48, 9.28, 10.8, 15.0, 15.0],
    "wydot-wy230-woods-creek-east": [2.52, 2.8, 2.4, 2.64, 2.68, 2.48, 3.36, 2.04, 3.08, 2.84, 2.6, 2.28, 2.0],
    "wydot-wy230-woods-creek-west": [1.92, 2.52, 2.52, 2.6, 2.48, 5.0, 5.16, 2.92, 4.0, 2.64, 2.6, 2.4, 2.36],
    "wydot-wy230-skyline-west": [0.6, 0.64, 1.44, 1.6, 2.92, 2.64, 3.48, 1.6, 1.28, 1.24, 1.24, 1.52, 2.0],
    "wydot-wy230-skyline-east": [0.28, 0.32, 0.32, 0.36, 0.36, 0.4, 0.72, 0.68, 0.68, 0.68, 1.32, 1.0, 1.0],
    "wydot-wy230-skyline-colorado-mountain": [1.0, 0.96, 1.04, 1.08, 1.12, 0.68, 0.68, 0.68, 0.68, 0.68, 0.64, 0.6, 0.6],
    "wydot-wy789-overland-trail-south": [1.24, 1.32, 1.4, 2.96, 3.72, 3.84, 6.0, 6.0, 1.4, 1.68, 1.84, 1.96, 1.36],
    "wydot-wy789-overland-trail-north": [4.16, 1.48, 0.4, 0.36, 0.36, 0.36, 0.36, 0.36, 0.36, 0.36, 0.36, 0.36, 0.36],
    "snowy-range-snow-cam": [0.48, 0.48, 0.48, 0.48, 0.48, 0.48, 0.48, 0.48, 0.48, 0.48, 0.48, 0.48, 0.48],
    "snowy-range-base": [0.6, 0.6, 0.64, 0.68, 0.76, 0.76, 0.64, 0.76, 0.76, 0.76, 0.8, 0.6, 0.25],
    "snowy-range-sundance": [0.25, 0.25, 0.25, 0.25, 0.25, 0.28, 0.72, 0.76, 0.72, 0.68, 0.6, 0.4, 0.4],
    "snowy-range-chute": [0.64, 0.76, 0.76, 0.64, 0.64, 0.76, 0.76, 0.76, 0.8, 0.8, 0.25, 0.25, 0.25],
    "snowy-range-colt": [0.25, 0.25, 0.25, 0.25, 0.25, 0.25, 0.28, 0.28, 0.25, 0.6, 0.6, 0.64, 0.68],
    "antelope-butte-powstick": [1.04, 1.0, 0.88, 0.88, 0.84, 0.8, 0.68, 0.68, 0.64, 0.64, 0.64, 0.64, 0.4],
}

TR_RE = re.compile(r"<tr[^>]*>.*?</tr>", re.IGNORECASE | re.DOTALL)
LINK_RE = re.compile(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
TAG_RE = re.compile(r"<[^>]+>")
CAM_NAME_RE = re.compile(r"Web\s+Camera\s+Name:\s*(?:<[^>]+>\s*)*([^<\r\n]+)", re.IGNORECASE)


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def infer_bearing(label: str, calibrated: dict | None = None) -> int | None:
    s = re.sub(r"\s+", " ", label.lower()).strip()
    if calibrated and s in calibrated:
        return calibrated[s]
    if "road surface" in s or "pavement" in s:
        return None
    if "northeast" in s:
        return 45
    if "northwest" in s or "us 14 a" in s or "us14a" in s:
        return 315
    if "southeast" in s:
        return 135
    if "southwest" in s:
        return 225
    if re.search(r"\bnorth\b", s):
        return 0
    if re.search(r"\bsouth\b", s):
        return 180
    if re.search(r"\beast\b", s):
        return 90
    if re.search(r"\bwest\b", s):
        return 270
    return None


def short_view_label(full_label: str) -> str:
    parts = re.split(r"\s+-\s+", full_label, maxsplit=1)
    return (parts[1] if len(parts) > 1 else full_label).strip()


def extract_camera_name(row_html: str) -> str:
    m = CAM_NAME_RE.search(row_html)
    if not m:
        return ""
    return re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()


def http_get_text(url: str, retries: int = 3, timeout=(10, 30)) -> str:
    headers = {"User-Agent": "model-data/1.0 (+https://github.com/dubJay/model-data)"}
    last: Exception | None = None
    for attempt in range(retries):
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            if resp.status_code == 200:
                return resp.text
            last = RuntimeError(f"HTTP {resp.status_code} for {url}")
        except requests.RequestException as exc:
            last = exc
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Failed to fetch {url}: {last}")


def parse_wydot_cameras(page_html: str) -> list[dict]:
    rows = TR_RE.findall(page_html)
    rows_by_name: dict[str, str] = {}
    for r in rows:
        if "/web-cam/cache?ref=" not in r:
            continue
        cname = extract_camera_name(r)
        if cname:
            rows_by_name[cname.lower()] = r

    cameras: list[dict] = []
    for spec in WYDOT_SITES:
        row = rows_by_name.get(spec["match"].lower())
        if row is None:
            print(f"WARN: WYDOT row not found for Web Camera Name '{spec['match']}'", file=sys.stderr)
            continue

        views = []
        for raw_href, raw_txt in LINK_RE.findall(row):
            href = html.unescape(raw_href)
            if not href.startswith("/web-cam/cache?ref="):
                continue
            full_label = re.sub(r"\s+", " ", html.unescape(TAG_RE.sub(" ", raw_txt))).strip()
            lbl = short_view_label(full_label)
            vid = f"{spec['id']}-{slugify(lbl)}"
            view_entry = {
                "id": vid,
                "label": lbl,
                "type": "image",
                "url": f"{WYDOT_BASE}{href}",
                "bearingDeg": infer_bearing(lbl, spec.get("bearings")),
                "fovDeg": 55,
                "rangeKm": spec.get("rangeKm", 4.5),
            }
            if vid in VIEWSHEDS_KM:
                view_entry["viewshedKm"] = VIEWSHEDS_KM[vid]
            views.append(view_entry)

        if not views:
            continue

        cameras.append({
            "id": spec["id"],
            "name": spec["name"],
            "route": spec["route"],
            "milepost": spec["milepost"],
            "provider": "WYDOT",
            "zoneId": spec["zoneId"],
            "lat": spec["lat"],
            "lon": spec["lon"],
            "elevationFt": spec["elevationFt"],
            "sourceUrl": WYDOT_CAMERAS_URL,
            "views": views,
        })
    return cameras


def attach_static_viewsheds(static_cams: list[dict]) -> list[dict]:
    out: list[dict] = []
    for cam in static_cams:
        c = dict(cam)
        views = []
        for v in cam.get("views", []):
            ve = dict(v)
            if ve["id"] in VIEWSHEDS_KM:
                ve["viewshedKm"] = VIEWSHEDS_KM[ve["id"]]
            views.append(ve)
        c["views"] = views
        out.append(c)
    return out


def write_json_atomic(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True, help="Output path for webcams.json")
    ap.add_argument("--mirror-from", help="Fallback URL of previously published webcams.json")
    args = ap.parse_args()

    try:
        page_html = http_get_text(WYDOT_CAMERAS_URL)
        wydot_cams = parse_wydot_cameras(page_html)
        if not wydot_cams:
            raise RuntimeError("Parsed 0 WYDOT cameras from WRR.Cameras")
        payload = {
            "schemaVersion": 1,
            "generatedAt": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "cameras": wydot_cams + attach_static_viewsheds(STATIC_CAMERAS),
        }
        write_json_atomic(args.out, payload)
        total_views = sum(len(c["views"]) for c in payload["cameras"])
        print(f"Refreshed {args.out}: {len(payload['cameras'])} sites ({len(wydot_cams)} WYDOT), {total_views} views", flush=True)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"WARN: live WYDOT refresh failed ({exc})", file=sys.stderr)
        if args.mirror_from:
            try:
                prev = json.loads(http_get_text(args.mirror_from, retries=2))
                if isinstance(prev, dict) and isinstance(prev.get("cameras"), list) and prev["cameras"]:
                    write_json_atomic(args.out, prev)
                    print(f"Mirrored previous webcams.json from {args.mirror_from}", flush=True)
                    return 0
            except Exception as m_exc:  # noqa: BLE001
                print(f"WARN: mirror fallback failed ({m_exc})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
