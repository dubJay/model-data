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
        route="US-14", milepost=35.07, zoneId="big-horns", lat=44.614030, lon=-107.521610, elevationFt=8380,
        bearings={"south": 192, "north": 353, "road surface": None},
    ),
    dict(
        id="wydot-us14-granite-pass", match="Granite Pass", name="US-14 Granite Pass",
        route="US-14", milepost=38.95, zoneId="big-horns", lat=44.652640, lon=-107.496860, elevationFt=9033,
        bearings={"southwest": 206, "northeast": 10, "road surface": None},
    ),
    dict(
        id="wydot-us14-burgess-jct", match="Burgess Jct", name="US-14 Burgess Junction",
        route="US-14", milepost=47.75, zoneId="big-horns", lat=44.773900, lon=-107.515160, elevationFt=8038,
        bearings={"south": 200, "north": 47, "us 14 a": 230, "road surface": None},
    ),
    dict(
        id="wydot-us14-dayton", match="Dayton", name="US-14 Dayton",
        route="US-14", milepost=82.59, zoneId="big-horns", lat=44.867160, lon=-107.271430, elevationFt=3960,
        bearings={"south": 222, "north": 40, "road surface": None},
    ),
    dict(
        id="wydot-us16-bighorn-county-line", match="Big Horn County Line", name="US-16 Big Horn County Line",
        route="US-16", milepost=44.01, zoneId="big-horns", lat=44.167010, lon=-107.248370, elevationFt=8950,
        bearings={"west": 197, "east": 8, "road surface": None},
    ),
    dict(
        id="wydot-us16-powder-river-pass", match="Powder River Pass", name="US-16 Powder River Pass",
        route="US-16", milepost=55.60, zoneId="big-horns", lat=44.150365, lon=-107.074531, elevationFt=9666,
        bearings={"west": 335, "east": 131, "road surface": None},
    ),
    dict(
        id="wydot-wy130-green-rock", match="Green Rock Trailhead", name="WY-130 Green Rock Trailhead",
        route="WY-130", milepost=33.90, zoneId="snowy-range", lat=41.348860, lon=-106.216450, elevationFt=9920,
        bearings={"west": 293, "east": 98, "road surface": None}, rangeKm=2.25,
    ),
    dict(
        id="wydot-wy130-cr406-saratoga", match="County Road 406", name="WY-130 CR 406 (Saratoga)",
        route="WY-130", milepost=8.30, zoneId="snowy-range", lat=41.625380, lon=-106.810750, elevationFt=7180,
        bearings={"south": 196, "north": 5, "road surface": None, "elk mountain": 88},
    ),
    dict(
        id="wydot-wy230-woods-creek", match="Woods Creek", name="WY-230 Woods Creek",
        route="WY-230", milepost=33.20, zoneId="snowy-range", lat=41.076400, lon=-106.095210, elevationFt=7690,
        bearings={"east": 89, "west": 255, "road surface": None},
    ),
    dict(
        id="wydot-wy230-skyline", match="Skyline", name="WY-230 Skyline",
        route="WY-230", milepost=113.20, zoneId="sierra-madre", lat=41.136600, lon=-106.575940, elevationFt=7320,
        bearings={"west": 325, "east": 136, "road surface": None, "colorado mountain": 189},
    ),
    dict(
        id="wydot-wy789-overland-trail", match="Overland Trail Monument", name="WY-789 Overland Trail Monument",
        route="WY-789", milepost=19.18, zoneId="sierra-madre", lat=41.457100, lon=-107.762040, elevationFt=6720,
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
        "lat": 41.3380,
        "lon": -106.1780,
        "elevationFt": 9100,
        "coverageRadiusKm": 1.2,
        "sourceUrl": "https://snowyrangeski.com/webcams/",
        "views": [
            {"id": "snowy-range-snow-cam", "label": "Snow Cam", "type": "iframe",
             "url": "https://www.cameraftp.com/Camera/Cameraplayer.aspx?parentID=397142069&shareID=17935300&isEmbedded=true&mode=live",
             "bearingDeg": None},
            {"id": "snowy-range-base", "label": "Base Webcam", "type": "iframe",
             "url": "https://www.cameraftp.com/file/PublishCameraplayer.aspx?parentID=224864296&shareID=13751043&isEmbedded=true&mode=live",
             "bearingDeg": None},
            {"id": "snowy-range-sundance", "label": "Sundance Webcam", "type": "iframe",
             "url": "https://www.cameraftp.com/file/PublishCameraplayer.aspx?parentID=224855203&shareID=13750595&isEmbedded=true&mode=live",
             "bearingDeg": None},
            {"id": "snowy-range-chute", "label": "Chute Webcam", "type": "iframe",
             "url": "https://www.cameraftp.com/file/PublishCameraplayer.aspx?parentID=224864295&shareID=13789949&isEmbedded=true&mode=live",
             "bearingDeg": None},
            {"id": "snowy-range-colt", "label": "Colt Webcam", "type": "iframe",
             "url": "https://www.cameraftp.com/Camera/Cameraplayer.aspx?parentID=300668346&shareID=14584106&isEmbedded=true&mode=live",
             "bearingDeg": None},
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
    "wydot-us14-antelope-butte-south": [1.56, 1.49, 1.38, 1.35, 1.32, 1.29, 1.34, 1.21, 1.42, 1.47, 0.17, 0.18, 0.19],
    "wydot-us14-antelope-butte-north": [1.77, 1.84, 1.79, 1.78, 1.86, 1.89, 1.8, 1.09, 0.97, 0.84, 0.84, 0.83, 0.84],
    "wydot-us14-granite-pass-southwest": [1.17, 1.14, 1.22, 1.23, 1.21, 1.2, 1.19, 0.34, 0.32, 0.31, 0.32, 0.33, 0.37],
    "wydot-us14-granite-pass-northeast": [0.92, 0.96, 1.88, 1.93, 3.32, 5.65, 5.54, 5.39, 0.93, 0.92, 0.91, 0.92, 0.87],
    "wydot-us14-burgess-jct-south": [0.76, 0.73, 0.69, 0.68, 0.71, 0.73, 0.8, 0.71, 0.66, 0.65, 0.64, 0.65, 0.66],
    "wydot-us14-burgess-jct-north": [1.83, 1.96, 1.57, 1.51, 1.44, 1.4, 1.39, 1.39, 1.18, 1.12, 2.09, 1.95, 2.04],
    "wydot-us14-burgess-jct-us-14-a": [0.64, 0.64, 0.65, 0.65, 0.68, 0.69, 0.68, 0.67, 0.69, 0.7, 0.67, 0.67, 0.67],
    "wydot-us14-dayton-south": [0.14, 0.14, 0.17, 0.67, 0.66, 0.92, 0.93, 0.92, 1.96, 1.79, 2.25, 2.22, 4.09],
    "wydot-us14-dayton-north": [2.02, 3.07, 3.17, 3.24, 3.5, 5.52, 1.38, 5.91, 1.87, 2.1, 0.21, 0.2, 0.16],
    "wydot-us16-bighorn-county-line-west": [0.38, 0.4, 0.42, 0.44, 0.46, 0.5, 0.52, 0.54, 0.57, 0.67, 0.76, 0.76, 1.46],
    "wydot-us16-bighorn-county-line-east": [3.75, 4.47, 0.57, 1.68, 0.66, 0.58, 0.58, 0.58, 0.56, 0.51, 0.5, 0.51, 0.42],
    "wydot-us16-powder-river-pass-east": [0.08, 0.09, 0.1, 0.12, 0.14, 0.21, 0.34, 0.36, 0.75, 0.76, 0.78, 0.81, 0.84],
    "wydot-us16-powder-river-pass-west": [0.47, 0.44, 0.4, 0.34, 0.3, 0.3, 0.19, 0.14, 0.11, 0.1, 0.08, 0.07, 0.07],
    "wydot-wy130-green-rock-west": [0.74, 0.77, 0.15, 0.13, 0.12, 0.13, 0.15, 0.17, 0.87, 0.88, 0.87, 0.81, 0.59],
    "wydot-wy130-green-rock-east": [0.48, 0.51, 0.52, 0.52, 0.51, 0.59, 0.61, 0.61, 1.0, 0.96, 0.56, 0.6, 0.57],
    "wydot-wy130-cr406-saratoga-south": [3.4, 2.59, 2.57, 2.54, 2.15, 1.94, 1.5, 1.29, 2.11, 3.54, 2.88, 2.36, 2.2],
    "wydot-wy130-cr406-saratoga-north": [0.73, 0.76, 1.01, 1.24, 1.35, 1.53, 1.59, 1.15, 0.93, 0.85, 0.87, 5.0, 4.94],
    "wydot-wy130-cr406-saratoga-elk-mountain": [3.76, 3.27, 5.43, 10.97, 11.0, 9.88, 11.96, 5.32, 8.49, 9.28, 10.83, 15.0, 15.0],
    "wydot-wy230-woods-creek-east": [1.85, 0.71, 2.81, 0.57, 0.56, 0.56, 0.55, 0.55, 2.21, 2.06, 2.91, 2.62, 2.38],
    "wydot-wy230-woods-creek-west": [2.52, 2.59, 2.49, 3.31, 4.47, 2.67, 2.91, 3.32, 2.6, 2.41, 2.45, 2.33, 2.32],
    "wydot-wy230-skyline-west": [0.69, 1.55, 1.79, 2.61, 3.4, 1.61, 1.3, 1.24, 1.22, 1.2, 1.18, 0.69, 0.41],
    "wydot-wy230-skyline-east": [0.3, 0.33, 0.35, 0.37, 0.39, 0.4, 0.43, 0.71, 0.68, 0.7, 0.73, 1.04, 0.47],
    "wydot-wy230-skyline-colorado-mountain": [1.02, 0.99, 1.02, 1.07, 1.13, 0.69, 0.68, 0.69, 0.71, 0.69, 0.68, 0.65, 0.6],
    "wydot-wy789-overland-trail-south": [1.26, 1.38, 1.42, 3.0, 3.73, 3.87, 6.0, 1.44, 1.39, 1.39, 1.42, 1.37, 1.34],
    "wydot-wy789-overland-trail-north": [0.3, 1.4, 0.39, 0.39, 0.37, 0.37, 0.36, 0.38, 0.36, 0.36, 0.37, 0.37, 0.38],
    "antelope-butte-powstick": [1.04, 1.0, 0.88, 0.88, 0.84, 0.8, 0.68, 0.68, 0.64, 0.64, 0.64, 0.64, 0.4],
}

CALIBRATED_POSES: dict[str, dict[str, float]] = {
    "wydot-us14-antelope-butte-south": {"bearingDeg": 182.0, "fovDeg": 56.0, "pitchDeg": -7.5},
    "wydot-us14-antelope-butte-north": {"bearingDeg": 12.0, "fovDeg": 48.0, "pitchDeg": -9.5},
    "wydot-us14-granite-pass-southwest": {"bearingDeg": 198.0, "fovDeg": 54.0, "pitchDeg": -6.5},
    "wydot-us14-granite-pass-northeast": {"bearingDeg": 14.0, "fovDeg": 54.0, "pitchDeg": -8.0},
    "wydot-us14-burgess-jct-south": {"bearingDeg": 192.0, "fovDeg": 55.0, "pitchDeg": -5.5},
    "wydot-us14-burgess-jct-north": {"bearingDeg": 62.0, "fovDeg": 52.0, "pitchDeg": -13.5},
    "wydot-us14-burgess-jct-us-14-a": {"bearingDeg": 232.0, "fovDeg": 54.0, "pitchDeg": -4.5},
    "wydot-us14-dayton-south": {"bearingDeg": 218.0, "fovDeg": 54.0, "pitchDeg": -7.5},
    "wydot-us14-dayton-north": {"bearingDeg": 46.0, "fovDeg": 52.0, "pitchDeg": -8.0},
    "wydot-us16-bighorn-county-line-west": {"bearingDeg": 179.3, "fovDeg": 52.0, "pitchDeg": -9.0},
    "wydot-us16-bighorn-county-line-east": {"bearingDeg": 10.5, "fovDeg": 51.1, "pitchDeg": -5.5},
    "wydot-us16-powder-river-pass-east": {"bearingDeg": 57.6, "fovDeg": 39.6, "pitchDeg": -13.0},
    "wydot-us16-powder-river-pass-west": {"bearingDeg": 281.6, "fovDeg": 52.5, "pitchDeg": -7.6},
    "wydot-wy130-green-rock-west": {"bearingDeg": 293.0, "fovDeg": 55.0, "pitchDeg": 0.0},
    "wydot-wy130-green-rock-east": {"bearingDeg": 98.0, "fovDeg": 55.0, "pitchDeg": 0.0},
    "wydot-wy130-cr406-saratoga-south": {"bearingDeg": 185.0, "fovDeg": 54.0, "pitchDeg": -1.5},
    "wydot-wy130-cr406-saratoga-north": {"bearingDeg": 352.0, "fovDeg": 52.0, "pitchDeg": -2.0},
    "wydot-wy130-cr406-saratoga-elk-mountain": {"bearingDeg": 88.0, "fovDeg": 55.0, "pitchDeg": 2.8},
    "wydot-wy230-woods-creek-east": {"bearingDeg": 84.0, "fovDeg": 48.0, "pitchDeg": -7.5},
    "wydot-wy230-woods-creek-west": {"bearingDeg": 260.0, "fovDeg": 48.0, "pitchDeg": -5.0},
    "wydot-wy230-skyline-west": {"bearingDeg": 334.0, "fovDeg": 52.0, "pitchDeg": -5.5},
    "wydot-wy230-skyline-east": {"bearingDeg": 134.0, "fovDeg": 53.6, "pitchDeg": -1.5},
    "wydot-wy230-skyline-colorado-mountain": {"bearingDeg": 186.0, "fovDeg": 55.0, "pitchDeg": 3.0},
    "wydot-wy789-overland-trail-south": {"bearingDeg": 178.0, "fovDeg": 54.0, "pitchDeg": -5.5},
    "wydot-wy789-overland-trail-north": {"bearingDeg": 357.0, "fovDeg": 55.0, "pitchDeg": -3.5},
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
            if vid in CALIBRATED_POSES:
                pose = CALIBRATED_POSES[vid]
                view_entry["bearingDeg"] = pose["bearingDeg"]
                view_entry["fovDeg"] = pose["fovDeg"]
                view_entry["pitchDeg"] = pose["pitchDeg"]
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
