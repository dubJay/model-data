#!/usr/bin/env python3
"""Refresh EWAIC 32-station SNOTEL telemetry bundle (snotel.json) for GitHub Pages.

Queries the USDA NRCS AWDB REST API v1 for all 32 active EWAIC SNOTEL stations in two
16-station batched requests:
  - 8-day DAILY (SNWD, WTEQ, TOBS, TMAX, TMIN, TAVG, PREC)
  - 24h HOURLY (SNWD, WTEQ, TOBS, PREC)

Computes `latest` (including tempMinF, tempAvgF, tempMaxF with (tmin+tmax)/2 fallback)
and 7-day `daily[]` (including tmin, tavg, tmax) per station, writes `dist/snotel.json`
atomically, and falls back to mirroring the previously published snotel.json on failure.

Usage:
  python scripts/refresh_snotel.py --out dist/snotel.json [--mirror-from URL]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys
import time
from urllib.parse import quote

import requests

AWDB_DATA_URL = "https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1/data"
DAILY_ELEMENTS = "SNWD,WTEQ,TOBS,TMAX,TMIN,TAVG,PREC"
HOURLY_ELEMENTS = "SNWD,WTEQ,TOBS,PREC"
BATCH_SIZE = 16

# Exact 32 active EWAIC SNOTEL triplets matching data/snotel-stations.json
STATION_TRIPLETS = [
    # Big Horns (16)
    "512:WY:SNTL",
    "1132:WY:SNTL",
    "402:WY:SNTL",
    "325:WY:SNTL",
    "703:WY:SNTL",
    "1131:WY:SNTL",
    "625:WY:SNTL",
    "931:WY:SNTL",
    "501:WY:SNTL",
    "451:WY:SNTL",
    "798:WY:SNTL",
    "818:WY:SNTL",
    "751:WY:SNTL",
    "377:WY:SNTL",
    "358:WY:SNTL",
    "309:WY:SNTL",
    # Snowy Range (7)
    "718:CO:SNTL",
    "367:WY:SNTL",
    "1046:WY:SNTL",
    "731:WY:SNTL",
    "1196:WY:SNTL",
    "668:WY:SNTL",
    "772:WY:SNTL",
    # Sierra Madre (9)
    "1119:WY:SNTL",
    "859:WY:SNTL",
    "852:WY:SNTL",
    "1047:WY:SNTL",
    "673:WY:SNTL",
    "449:WY:SNTL",
    "732:WY:SNTL",
    "1015:WY:SNTL",
    "317:WY:SNTL",
]


def round1(val: float | None) -> float | None:
    if val is None or not isinstance(val, (int, float)) or not math.isfinite(val):
        return None
    return round(float(val), 1)


def compute_tavg(tmin: float | None, tavg: float | None, tmax: float | None) -> float | None:
    if tavg is not None and math.isfinite(tavg):
        return round1(tavg)
    if tmin is not None and tmax is not None and math.isfinite(tmin) and math.isfinite(tmax):
        return round1((tmin + tmax) / 2.0)
    return None


def http_get_json(url: str, params: dict | None = None, retries: int = 3, timeout=(10, 45)):
    headers = {
        "User-Agent": "model-data/1.0 (+https://github.com/dubJay/model-data)",
        "Accept": "application/json",
    }
    last: Exception | None = None
    for attempt in range(retries):
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=timeout)
            if resp.status_code == 200:
                return resp.json()
            last = RuntimeError(f"HTTP {resp.status_code} for {resp.url}")
        except (requests.RequestException, ValueError) as exc:
            last = exc
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Failed to fetch {url}: {last}")


def extract_valid_values(series: dict) -> list[dict]:
    out: list[dict] = []
    for pt in series.get("values") or []:
        if not isinstance(pt, dict) or pt.get("value") is None:
            continue
        try:
            num = float(pt["value"])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(num):
            continue
        out.append({"date": str(pt.get("date") or ""), "value": num})
    return out


def index_elements(record: dict | None) -> dict[str, list[dict]]:
    if not isinstance(record, dict):
        return {}
    by_code: dict[str, tuple[int, list[dict]]] = {}
    for series in record.get("data") or []:
        se = series.get("stationElement") or {}
        code = str(se.get("elementCode") or "").upper()
        if not code:
            continue
        ordinal = int(se.get("ordinal") or 1)
        if code not in by_code or ordinal < by_code[code][0]:
            by_code[code] = (ordinal, extract_valid_values(series))
    return {k: v[1] for k, v in by_code.items()}


def latest_temp_stats(daily_rows: list[dict]) -> dict[str, float | str | None]:
    for row in reversed(daily_rows):
        if row["tmin"] is not None or row["tavg"] is not None or row["tmax"] is not None:
            return {
                "tempMinF": row["tmin"],
                "tempAvgF": compute_tavg(row["tmin"], row["tavg"], row["tmax"]),
                "tempMaxF": row["tmax"],
                "tempStatsDate": row.get("date") or None,
            }
    return {"tempMinF": None, "tempAvgF": None, "tempMaxF": None, "tempStatsDate": None}


def build_station_entry(triplet: str, daily_rec: dict | None, hourly_rec: dict | None) -> dict:
    daily_elems = index_elements(daily_rec)
    hourly_elems = index_elements(hourly_rec)

    by_date: dict[str, dict] = {}
    col_map = [
        ("SNWD", "snowDepthIn"),
        ("WTEQ", "sweIn"),
        ("TOBS", "tempF"),
        ("TMIN", "tmin"),
        ("TAVG", "tavg"),
        ("TMAX", "tmax"),
        ("PREC", "precipWyIn"),
    ]
    for code, prop in col_map:
        for pt in daily_elems.get(code, []):
            d = pt["date"]
            if d not in by_date:
                by_date[d] = {
                    "date": d,
                    "snowDepthIn": None,
                    "sweIn": None,
                    "tempF": None,
                    "tmin": None,
                    "tavg": None,
                    "tmax": None,
                    "precipWyIn": None,
                }
            by_date[d][prop] = round1(pt["value"])

    all_daily = [by_date[k] for k in sorted(by_date.keys())]
    for row in all_daily:
        row["tavg"] = compute_tavg(row["tmin"], row["tavg"], row["tmax"])
    daily_7 = all_daily[-7:]

    # Latest daily row with valid temp stats
    temp_stats = latest_temp_stats(daily_7)

    def latest_pt(elems: dict, code: str) -> dict | None:
        vals = elems.get(code, [])
        return vals[-1] if vals else None

    def daily_delta(code: str) -> float | None:
        vals = daily_elems.get(code, [])
        return round1(vals[-1]["value"] - vals[-2]["value"]) if len(vals) >= 2 else None

    def hourly_delta(code: str) -> float | None:
        vals = hourly_elems.get(code, [])
        return round1(vals[-1]["value"] - vals[0]["value"]) if len(vals) >= 2 else None

    d_snwd, d_wteq, d_tobs, d_prec = (latest_pt(daily_elems, c) for c in ("SNWD", "WTEQ", "TOBS", "PREC"))
    h_snwd, h_wteq, h_tobs, h_prec = (latest_pt(hourly_elems, c) for c in ("SNWD", "WTEQ", "TOBS", "PREC"))

    daily_dates = sorted(x["date"] for x in (d_snwd, d_wteq, d_tobs, d_prec) if x and x["date"])
    hourly_dates = sorted(x["date"] for x in (h_snwd, h_wteq, h_tobs, h_prec) if x and x["date"])
    latest_daily_date = daily_dates[-1] if daily_dates else (daily_7[-1]["date"] if daily_7 else None)
    observed_at = hourly_dates[-1] if hourly_dates else latest_daily_date

    snwd_delta = hourly_delta("SNWD")
    if snwd_delta is None:
        snwd_delta = daily_delta("SNWD")
    swe_delta = hourly_delta("WTEQ")
    if swe_delta is None:
        swe_delta = daily_delta("WTEQ")

    def sample_at(h_pt: dict | None, d_pt: dict | None) -> str | None:
        if h_pt and h_pt.get("date"):
            return h_pt["date"]
        if d_pt and d_pt.get("date"):
            return d_pt["date"]
        return None

    latest = {
        "snowDepthIn": round1(h_snwd["value"]) if h_snwd else (round1(d_snwd["value"]) if d_snwd else None),
        "snowDepth24hDelta": snwd_delta,
        "snowDepthAt": sample_at(h_snwd, d_snwd),
        "sweIn": round1(h_wteq["value"]) if h_wteq else (round1(d_wteq["value"]) if d_wteq else None),
        "swe24hDelta": swe_delta,
        "sweAt": sample_at(h_wteq, d_wteq),
        "tempF": round1(h_tobs["value"]) if h_tobs else (round1(d_tobs["value"]) if d_tobs else None),
        "tempAt": sample_at(h_tobs, d_tobs),
        "tempMinF": temp_stats["tempMinF"],
        "tempAvgF": temp_stats["tempAvgF"],
        "tempMaxF": temp_stats["tempMaxF"],
        "tempStatsDate": temp_stats["tempStatsDate"],
        "precipWyIn": round1(h_prec["value"]) if h_prec else (round1(d_prec["value"]) if d_prec else None),
        "precipAt": sample_at(h_prec, d_prec),
        "date": latest_daily_date,
    }

    site_num = triplet.split(":")[0]
    return {
        "triplet": triplet,
        "latest": latest,
        "daily": daily_7,
        "observedAt": observed_at,
        "nrcsUrl": f"https://wcc.sc.egov.usda.gov/nwcc/site?sitenum={quote(site_num)}",
    }


def fetch_batched(triplets: list[str], elements: str, duration: str, begin_date: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for i in range(0, len(triplets), BATCH_SIZE):
        chunk = triplets[i : i + BATCH_SIZE]
        params = {
            "stationTriplets": ",".join(chunk),
            "elements": elements,
            "duration": duration,
            "beginDate": begin_date,
            "endDate": "0",
        }
        rows = http_get_json(AWDB_DATA_URL, params=params)
        if not isinstance(rows, list):
            continue
        for rec in rows:
            t = rec.get("stationTriplet") if isinstance(rec, dict) else None
            if t:
                out[t] = rec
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
    ap.add_argument("--out", required=True, help="Output path for snotel.json")
    ap.add_argument("--mirror-from", help="Fallback URL of previously published snotel.json")
    args = ap.parse_args()

    try:
        daily_by_t = fetch_batched(STATION_TRIPLETS, DAILY_ELEMENTS, "DAILY", "-8")
        try:
            hourly_by_t = fetch_batched(STATION_TRIPLETS, HOURLY_ELEMENTS, "HOURLY", "-1")
        except Exception as h_exc:  # noqa: BLE001
            print(f"WARN: hourly SNOTEL fetch failed ({h_exc}); continuing with DAILY only", file=sys.stderr)
            hourly_by_t = {}

        if not daily_by_t:
            raise RuntimeError("NRCS AWDB returned 0 daily station records")

        stations: dict[str, dict] = {}
        for triplet in STATION_TRIPLETS:
            if triplet not in daily_by_t and triplet not in hourly_by_t:
                continue
            stations[triplet] = build_station_entry(triplet, daily_by_t.get(triplet), hourly_by_t.get(triplet))

        payload = {
            "schemaVersion": 1,
            "generatedAt": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "stations": stations,
        }
        write_json_atomic(args.out, payload)
        print(f"Refreshed {args.out}: {len(stations)}/{len(STATION_TRIPLETS)} SNOTEL stations", flush=True)
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"WARN: live SNOTEL refresh failed ({exc})", file=sys.stderr)
        if args.mirror_from:
            try:
                prev = http_get_json(args.mirror_from, retries=2, timeout=(10, 30))
                if isinstance(prev, dict) and isinstance(prev.get("stations"), dict) and prev["stations"]:
                    write_json_atomic(args.out, prev)
                    print(f"Mirrored previous snotel.json from {args.mirror_from}", flush=True)
                    return 0
            except Exception as m_exc:  # noqa: BLE001
                print(f"WARN: mirror fallback failed ({m_exc})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
