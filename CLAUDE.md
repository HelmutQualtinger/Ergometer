# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A single-user tool for a Christopeit AX 4000 ergometer: `ergometer.py` connects over Bluetooth LE, prints the live values, serves a browser panel and holds a target power by setting the resistance level from the watt table. The Python version has no build step; there is no test suite and no linter. `ergometer.c` is the same program in C (see "C version").

The README, the panel's default language and the profile file names (`profiles/vorgabe-*.csv`) are German; code, comments and commit messages are English.

## Commands

```
uv run ergometer.py --panel                               # connect, serve the panel on http://127.0.0.1:8050/
uv run ergometer.py --panel --profile profiles/vorgabe-hit.csv     # same, and start that profile on connect
uv run ergometer.py --scan                                # list nearby BLE devices only
uv run --with bleak python3 -c "import ergometer; ..."    # import the module to exercise functions without the bike
python3 kalender.py                                       # rebuild logs/index.html, the calendar of all sessions
```

`ergometer.py` declares its one dependency (`bleak`) inline (PEP 723), so `uv run` is the way to run it; plain `python3` lacks `bleak`.

## C version

`ergometer.c` is a port of `ergometer.py` with the same options, HTTP API, log format and QR encoder; `make` builds `./ergometer` (git-ignored). Bluetooth sits behind `ble.h`, implemented for macOS in `ble_macos.m` (CoreBluetooth, blocking calls on top of a dispatch queue). Threads replace asyncio: Bluetooth callbacks, `power_control`, one thread per HTTP request and the MQTT subscriber share `SAMPLES`, `CONTROL`, `STATUS` and `ROOM` under the recursive mutex `LOCK`, which is released around Bluetooth writes and sleeps.

- Both versions end the run as Stop does (`stop_profile()`) when the ergometer disconnects, then scan again until it is back (`run()` loops over `connected_session()`). One difference: the C version also counts `SILENCE` seconds without a notification as a disconnect, because the sleeping AX 4000 stops sending and CoreBluetooth did not always report that.
- Keep both versions in step: a change to the control loop, the HTTP API, the log columns or the QR code goes into both files.
- To test without the bike, compile `ergometer.c` together with a stub that implements `ble.h` and simulates the ergometer, copy `panel.html` and `profiles/` next to that binary and run it on another port. For single functions, `#define main ergometer_main`, `#include "ergometer.c"` and compare the output with the Python module.

## Working without the bike

- The ergometer accepts one Bluetooth connection, and the user usually has an instance running in their own terminal. A second instance fails with `Address already in use` on port 8050 and could not connect anyway. Do not kill the running instance without being asked.
- To see what a running instance is doing, ask it: `curl 'http://127.0.0.1:8050/data?since=999999'` returns status, target and profile without the samples. Its console output is of little use when piped or redirected, because Python then buffers it until exit.
- The Python version does not notice when the sleeping AX 4000 stops sending: the status stays "Connected", Start records nothing and no log is written. If `next` in `/data` no longer grows, restart the program (the C version handles this itself, see above).
- `panel.html` is read from disk on every request, and an open page reloads itself when the file's mtime changes (`panel_version`). Panel edits therefore show up without a restart; changes to `ergometer.py` need one.
- To see panel changes with data, serve `panel.html` from a small mock HTTP server that answers `/data` with fabricated samples (same JSON shape as `PanelHandler.do_GET`) and screenshot it with headless Chrome. Pressing Start/Stop on the real panel drives the user's bike.
- Functions such as `parse_profile`, `follow_profile` and `save_log` work on the module globals `SAMPLES` and `CONTROL` and can be tested by importing the module and filling those by hand.

## Architecture

Two files: `ergometer.py` (Bluetooth, power control, HTTP server) and `panel.html` (the whole panel, Plotly from a CDN).

**Shared state.** The asyncio thread (Bluetooth and control loop) and the HTTP server thread share module globals without locks:

- `SAMPLES` — every Indoor Bike Data notification as a dict (`t` in epoch ms, `target`, then the parsed fields). It is append-only and never trimmed.
- `CONTROL` — client, resistance and power ranges, `target_power`, the loaded `profile` (`{"name", "steps", "start"}`) and `log_start`.

**Data path.** FTMS Indoor Bike Data (`0x2AD2`) → `parse_indoor_bike_data` (driven by the `BIKE_FIELDS` table) → `SAMPLES` → `GET /data?since=N` → the panel, which polls once a second and only asks for samples it has not seen.

**Control path.** `power_control()` runs once a second: `follow_profile()` turns a running profile into `target_power`, then `table_level()` gives the resistance level at which `WATT_TABLE` (from the AX 4000 manual) yields that power at the current cadence (mean of about two seconds), and `set_resistance()` writes it to the control point (`0x2AD9`). A new target is set at once; within a target the level follows the cadence, but only moves when the wanted level is more than `LEVEL_HYSTERESIS` away and `LEVEL_SETTLE` seconds have passed. The manual lies in `docs/AX4000-Handbuch-2007A.pdf` (git-ignored, the manufacturer's copyright; the download is linked on christopeit-sport.com under article 30-2007A); the table is on page 9. There is no feedback on the reported power, on purpose: the AX 4000 does not measure power but reports its own table for level and cadence (logs agree with `table_power()` to about a watt), so a PID loop, which the program had until October 2026, had nothing to correct. The loop can be exercised without the bike by replacing `set_resistance` and feeding `SAMPLES` from a model that uses `table_power()`. The AX 4000 acknowledges FTMS "Set Target Power" but ignores it, which is why the control lives here. Its Bluetooth module is a FITSHOW `FS-BT-D2` (software 1.2.7); the Supported Power Range it reports (10 to 240 W) is a byte-for-byte copy of the resistance range (levels 1 to 24) and means nothing, so the program keeps its own `power_range` up to `MAX_TARGET`. It can also land one level beside the requested one; `set_resistance()` reads the reported level back and keeps a `write_offset`.

**Manual run.** Without a file profile the panel's menu says "manual": Start then creates a profile with no name and no steps and takes the target power from the slider (`MAX_TARGET` = 300 W). `follow_profile()` leaves such a profile alone, `/target` changes the power without ending it, and Stop removes it again. While nothing runs and the controller is off, the panel does not send slider moves at all (`live` in `panel.html`).

**Start/Stop is the central state.** `profile["start"]` (epoch ms or `None`) decides three things at once:

- whether the profile drives `target_power`,
- whether a recording runs (`start_profile()` sets `log_start`; `save_log()` writes `logs/log-<yy-mm-dd-hh-mm-ss>.csv` from the samples since then),
- whether the panel draws curves (`syncRun()` in `panel.html`; before Start the charts stand at 00:00, after Stop they freeze).

`save_log()` also notes the run in `CONTROL["last_run"]` (`[start, end, profile name]`, sent with `/data`). A page that is loaded after the run has ended draws its curves from that - a phone's browser reloads the page when it comes back from another app, and without it the charts came up empty.

Every path that ends a run must go through `stop_profile()` or `save_log()`: the Stop button, the profile's own end, a manual `/target`, choosing another profile, a disconnect and program exit. `save_log()` is idempotent.

**Access.** The panel server listens on all interfaces so a phone can use it, without any authentication (the user removed a per-start key on purpose: home network only, and it made things complicated). `/qr` returns the panel's LAN address and the QR modules; the panel only draws them.

**Site.** `--site DIR` serves the files of DIR under `/site/` (`site_file()`: `index.html` for directories, hidden files and paths outside DIR are refused, content type from `SITE_TYPES`), so a web app can use `/data`, `/target` and `/profile` from the same origin. The Rome 3D ride (`~/roma`, Live-Ergometer mode) uses it: it starts a manual run, reads power and cadence, and sets the level from the gradient through `POST /resistance` (`{"level": n}`). That endpoint sets the target power to 0, so the power control leaves the level alone, ends a running file profile like `/target` does, and writes the level with `set_resistance()` (in C after the reply, because the write waits 1.5 s).

**Phone companion.** There is no app: the phone opens the same `panel.html` in its browser and talks only to the HTTP server, never to the bike. `update_companion()` fills `COMPANION` (`url`, `qr`) from `local_address()`, which takes the address of the default route; it runs at start and again on every `/qr` request (the QR code is only rebuilt when the address changed), and the panel asks for `/qr` when the card is shown and every 10 s while it is visible — so a new DHCP lease shows up without a restart, while an active VPN yields the wrong address and no network yields `127.0.0.1`. The QR card starts out visible only on the computer that runs the program (`onThisComputer`). Theme, language, sound and the QR card's visibility are kept per device in `localStorage`. The panel holds no wake lock; the phone's own auto-lock decides how long the screen stays on. For the home screen and link previews it links `web/` (manifest, icons, `preview.png`, 1200×630); both servers serve exactly the files listed in `WEB_FILES`, so a new file there needs an entry in both. Chrome on Android installs the panel only from a secure origin, hence HTTPS (see **HTTPS**). `og:image` is relative because the address changes with the DHCP lease. Below 640 px the countdown gets a line of its own.

**HTTPS.** The phone uses HTTPS on the panel's port + 1 (8051); the plain port stays for the Mac (`127.0.0.1` counts as secure) and serves `/ca.crt`. `certificate.sh ADDRESS`, shared by both versions and run by `renew_certificate()` from `update_companion()` whenever the address changes, makes a CA once and a 397-day server certificate for that address in `certs/` (git-ignored). The phone installs the CA once; its `nameConstraints` limit it to private addresses and `localhost`, so its key cannot impersonate other sites. The new certificate is loaded into the same TLS context, so only new connections see it. The QR code and `/qr` carry the `https://` address and the CA link (`certificate`, null without HTTPS); if `certificate.sh` fails, both fall back to plain HTTP. The handshake runs in the request's thread (`do_handshake_on_connect=False` / `SSL_accept` in `http_serve`). The C version links Homebrew's `openssl@3` (see `Makefile`).

**QR code.** `qr_matrix()` is the program's own encoder (byte mode, versions 1-6, levels L/M/Q/H chosen by `QR_LEVEL`, with interleaved blocks). After touching it, check that a decoder still reads the result, e.g. OpenCV's `QRCodeDetector` (`uv run --with opencv-python-headless`).

**Room temperature.** `follow_temperature()` is a minimal MQTT 3.1.1 subscriber on a plain socket (no library) that keeps `ROOM` current. Broker host, port and topic come from the environment or from `.env` next to the program (`read_env()`; `.env` is git-ignored, `.env.example` is the committed template) and must never be written into tracked files — the repo is public. Without `MQTT_HOST` and `MQTT_PORT` the thread is not started; the code holds no default for either. `MQTT_FIELD` and `MQTT_OFFSET` stay constants; `/data` carries it as `temperature`, and the panel hides the tile when the field is missing.

**Profiles.** Any `vorgabe-<name>.csv` in `profiles/` next to the program is offered in the panel. Rows are `mm:ss,watt` step functions; a final row with 0 W ends the profile.

**Panel.** Tiles and charts are generated from the `TILES` and `CHARTS` tables. Colours come from CSS variables that are read when the charts are built, so a theme change reloads the page. There are several themes (`data-theme`, default `sub`) and languages (`TEXTS`); both can be forced with `/?theme=…&language=…`. `PULSE_BANDS` defines the heart-rate colour zones, and `POWER_BANDS` reuses the same colours spread evenly over `POWER_BAND_RANGE`; `bandColor()` also colours the pulse and power tiles.

## Evaluating rides

Seven stand-alone scripts write pages into `logs/`. The first two read `logs/log-*.csv` and write a Plotly page next to the log; these two, `kinomap.py` and `rouvy.py` each have a project skill in `.claude/skills/` that says when and how to run it.

- `stufentest.py` rates a step test against reference data for men (FRIEND, SHIP) and can print a PDF.
- `lauf.py` reports on any ride, joins several logs into one, and with `--training` files the ride in `~/training/training_log.csv` through that project's `add_training.py`, then fills the columns a Kinomap summary would have filled. Its page also has the best mean power per duration and the time in the calendar's intensity steps, with `FTP`, `STEPS`, `CURVE` and `best_mean()` imported from `kinomap.py`. It also reads a `roma-ride-*.csv` saved by the Rome 3D page (`roma3d.html` in `~/roma`, Live-Ergometer mode) as it is (`ROMA_COLUMNS`): the page's own distance, the reference rider's power (`reference_power_w`) as the target, a section per lap, no room temperature; the page is named `lauf-<start>.html` from the first row. That file has `lat`/`lon`, so it must never be committed.
- `kinomap.py` reads a Kinomap activity export (a zip with `.csv`, `.tcx`, `.gpx`, `.pwx`; one sample per second, times in UTC) instead of a log: it writes `logs/kinomap-<local start>.html` with the power against `FTP`, best mean power per duration, time in the calendar's intensity steps and the row the ride has in the training log. With `--training` (plus `--rr`, `--temperature`, `--note`) it files the ride: `summary()` writes the export as Kinomap's summary screen and pipes it to that project's `add_training.py --paste`, so the row gets the Kinomap conventions (Kinomap column, record watt) from that script; a ride already in the log is not added again. Kinomap's own calories from the `.tcx` are the ones logged, since `kalender.py` matches on them.
- `rouvy.py` reads a Rouvy `.fit` file (Rouvy talks to the bike itself; one record a second, UTC) with `fitparse` (PEP 723, so `uv run`) and reuses `kinomap.py`'s `analyse()` and `write_page()` (the page template takes the app's name as `__APP__`), so its `logs/rouvy-<local start>.html` looks like a Kinomap page. The file does not name the route (`--route`, default the file name). `--training` files the row through `lauf.file_in_training()` with `Strecke` = `Rouvy <route>` and no Kinomap column; Rouvy's `total_calories` are logged. `--drop-pauses` cuts out stretches of at least `PAUSE_SECONDS` without pedalling (time and coasted distance), and `refile()` then corrects the row filed before (matched by date, `Strecke`, kcal) instead of adding one. Several files are one ride (`join_rides()`: the app was restarted on the route; time and distance run on without the gap, calories add up). MyWhoosh exports the same kind of `.fit`: `--app MyWhoosh` sets the `Strecke` prefix and the page name (`logs/mywhoosh-<local start>.html`). `--max-hf` puts a pulse read off the rider's watch into the row, and `--assumed-pulse FIRST/LAST` fills a file without pulse with an evenly rising one - the user's estimate, which the note and assessment must call an assumption.
- `vorgaben.py` has no skill and reads no rides: it draws every `profiles/vorgabe-*.csv` as a step chart in `logs/vorgaben.html` (duration, mean power, work in kJ and kcal, time at or above `FTP`), with each profile's description taken from its line in the README's profile list; the calendar links to it. Rerun it after adding or changing a profile.
- `puls_leistung.py` has no skill: it reads every ride with power and pulse (ergometer logs, Kinomap zips in `logs/` and `~/training/` via `kinomap.read_export()`, Rouvy `.fit` via `rouvy.read_fit()`, so `uv run`), averages them into 10 s windows (pedalled, pulse measured, first minute dropped, a ride with the same start minute counted once) and writes `logs/puls-leistung.html`: every training-log session since May (`kalender.read_training()`, mean power against highest pulse) as a density and as a scatter coloured by days since the first session, then the density of the 10 s windows (mean pulse, since October).
- `kalender.py` has no skill and reads no logs: it turns `~/training/training_log.csv` into `logs/index.html`, a month calendar of all sessions coloured by mean power as a share of `FTP` (switchable to calories or duration; five steps from green over yellow, orange and red to violet as CSS variables `--step-1` to `--step-5`, with their own values for the dark theme), where each session links to its `lauf-*.html`, `stufentest-*.html`, `kinomap-*.html`, `rouvy-*.html` and `mywhoosh-*.html` pages (`link_pages()` matches them by date, calories and duration, since the training log does not name the log file). It also writes `logs/pages.json` (the same page links by training-log `Nr`), which `training.html` in the training repo fetches over `../Ergometer/logs/` to link each table row to its pages. It is a snapshot; rerun it after a ride has been filed. The years are counted back from today, because the training log only has day and month.

All pages embed their data; the generated files are personal and git-ignored.

## Conventions

- New profiles or user-visible features get a line in `README.md` (German).
- The README's "Installation" and "Handy als Fernbedienung" sections (setup, operation, troubleshooting table, security) describe the phone companion; keep them in step with changes to `start_panel()`, `update_companion()`, `local_address()`, `/qr` and the phone-specific parts of `panel.html`.
- Don't exit when the ergometer is absent or unreachable; retry the connection every 30 s (both Python and C versions).
- `logs/` holds the user's own recordings, including heart rate. The GitHub repo is public; do not commit that directory unless asked.
