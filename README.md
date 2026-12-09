# EWAIC model-data pipeline

Builds forecast frames for the **Model Forecasts** map widget from NOAA HRRR v4 (3 km) and
publishes them on GitHub Pages. No servers: a scheduled GitHub Action does all the work.

This folder is the **root of the `dubJay/model-data` repository**.

## Set up (3 steps)

1. **Create the repo.** Create an empty public repo `dubJay/model-data`, then from this folder:
   ```bash
   cd model-data-pipeline
   git init -b main && git add . && git commit -m "Initial pipeline"
   git remote add origin git@github.com:dubJay/model-data.git && git push -u origin main
   ```
2. **Enable Pages.** Repo → *Settings → Pages → Build and deployment → Source: **GitHub Actions***.
3. **Run it once.** Repo → *Actions → Build HRRR forecast frames → Run workflow*. When it finishes the data is at
   `https://dubjay.github.io/model-data/manifest.json`. After that it runs automatically at
   02:15, 08:15, 14:15 and 20:15 UTC (a few hours after each 00/06/12/18z HRRR run completes).

## What it produces

```
manifest.json                       # written last; the UI starts here
hrrr/<cycle>/<layer>/f00.png ...    # 250x200 PNGs, EPSG:3857, bbox [-111.27,40.85,-103.84,45.15] (Wyoming + ~10 mi)
```

### Layers (9 loops, in UI dropdown order)

| Layer ID | Label | Unit | Range | Encoding | Notes |
| --- | --- | --- | --- | --- | --- |
| `radar_refc` | Radar | dBZ | `0..75` | `scalar` (nearest) | Composite reflectivity; `< 5 dBZ` → `0` (transparent) |
| `temp_2m` | Surface Temp | °F | `-40..110` | `scalar` (linear) | 2 m temperature |
| `wind_10m` | Surface Wind | mph | `0..80` | `uv_rg` (linear) | Earth-relative 10 m U/V (`componentMin: -80`, `componentMax: 80`) |
| `wind_gust` | Wind Gust | mph | `0..100` | `scalar` (linear) | Surface gust; no display floor (calm = px `1`, never `0`) |
| `snow_12h` | 12h Snow | in | `0..24` | `scalar` (nearest) | Rolling 12 h snowfall (`0..f` for `f < 12`); `< 0.1 in` → `0`; `missingFrames: [0]` |
| `snow_total` | Total Snow | in | `0..36` | `scalar` (nearest) | Cumulative `0..f` snowfall (`ASNOW`); `< 0.1 in` → `0`; `missingFrames: [0]` |
| `precip_total` | Total Precipitation | in | `0..6` | `scalar` (nearest) | Cumulative `0..f` liquid precip (`APCP`); `< 0.01 in` → `0`; `missingFrames: [0]` |
| `freezing_level` | Freezing Level | ft | `0..18000` | `scalar` (linear) | `HGT:0C isotherm` (MSL); masked (`0`) at/below surface terrain |
| `wetbulb_fl` | Wet-Bulb Freezing Level | ft | `0..18000` | `scalar` (linear) | Stull (2011) `Tw = 0°C` across 2 m + 925/850/700/500 mb; masked (`0`) at/below terrain |

Wire contract:
- **`scalar` layers**: 8-bit grayscale (`L`). Pixel `0` = no data / below display floor (transparent); `1..255` = `min + (px - 1) / 254 * (max - min)`.
- **`uv_rg` (`wind_10m`)**: 8-bit RGB. `R = U` (east), `G = V` (north) quantized over `[componentMin, componentMax]` (`[-80, 80]` mph) as `0..255` (`val = cmin + px / 255 * (cmax - cmin)`), `B = 1` valid / `0` missing. Grid-relative HRRR winds are rotated to earth-relative coordinates.

Notes:
- Only the required GRIB2 byte ranges (2 m `TMP`/`DPT`, 10 m `UGRD`/`VGRD`, surface `GUST`/`ASNOW`/`APCP`/`HGT`, `REFC`, `HGT:0C isotherm`, and 925/850/700/500 mb `TMP`/`DPT`/`HGT`) are downloaded via the `.idx` files, matched by field name (with cumulative `0-` regex for `ASNOW`/`APCP`, and 925 mb height derived hypsometrically from 850 mb). The latest **complete** cycle is used (its `f48` idx must exist); if none of the last 4 synoptic cycles is complete, or any frame fails, the job fails and the previous deployment stays live.
- Each run rebuilds the Pages artifact, so the workflow passes `--mirror-from` to copy the currently-live cycle
  into `dist/` first (best effort; skipped on the first run). Deployments therefore contain the new cycle plus the
  previous one (`--keep 2`), so users mid-session do not 404 on old-cycle frames. The new manifest lists only the new cycle.
- GitHub disables scheduled workflows after 60 days of repo inactivity; `keepalive.yml` commits a timestamp monthly
  to prevent that.
- Pages serves `Access-Control-Allow-Origin: *`, so the map site can fetch these files directly.

## Local run

Needs Python 3.11+ and the ecCodes C library (`brew install eccodes` / `apt install libeccodes0`):
```bash
pip install -r requirements.txt
python scripts/build_hrrr.py --out dist --step 3     # quick test: 17 frames
python -m http.server -d dist 8000
```
For UI development without Python, use the synthetic data in `../model-data-sample/`.

## Recalibrating WYDOT Webcam 3D Frustums

Each WYDOT webcam view's calibrated pose (`bearingDeg`, `fovDeg`, `pitchDeg`) and 13-ray 10 m DEM frustum (`viewshedKm`) can be recalibrated whenever a camera is repaired, repointed, or added:

```bash
pip install -r requirements.txt
# Recalibrate a single camera (e.g. once Green Rock Trailhead comes back online) and apply:
python tools/calibrate_webcams.py --cam wydot-wy130-green-rock --overlays-dir /tmp/calib_overlays --apply

# Batch-recalibrate all 11 WYDOT sites (uses tools/calibration_seeds.json for locked landmarks):
python tools/calibrate_webcams.py --all --overlays-dir /tmp/calib_overlays --apply
```
The tool uses AWS Mapzen Terrarium `z=14` (~`6.86 m/px`, USGS 3DEP 1/3 arc-second backed) with a `5 m` 3D camera-frustum ray-march, detects offline WYDOT placeholder cards (`[OFFLINE]`), renders verification overlays into `--overlays-dir`, and with `--apply` updates both `../data/webcams.json` and `scripts/refresh_webcams.py` cleanly.
