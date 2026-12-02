# Weather map data pipeline

Builds global weather map overlays every hour and uploads them to a static web host.

* **Satellite clouds:** NOAA GMGSI global geostationary IR mosaic (`noaa-gmgsi-pds`), NOAA open data.
* **Forecast:** ECMWF IFS open data 0.25°, licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/):
  precipitation rate, 2 m temperature, total cloud cover, 10 m wind.

Output (`manifest.json` + Web-Mercator WebP overlays, lossless u/v wind grid) is described in
[`pipeline/build.py`](pipeline/build.py).

## Run

```
pip install -r pipeline/requirements.txt
cd pipeline
python build.py --out ../out                 # build only
python build.py --out ../out --upload        # build + FTP upload
```

Upload settings come from the environment: `FTP_HOST`, `FTP_USER`, `FTP_PASS`, `FTP_DIR` (data root on the FTP account).
On GitHub the first three are repository secrets used by [`.github/workflows/weather-data.yml`](.github/workflows/weather-data.yml).
