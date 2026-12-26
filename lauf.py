#!/usr/bin/env python3
"""Report on one ride from one or more logs of ergometer.py, as a Plotly page, and file it in the training log.

Usage:
    python3 lauf.py                                  # newest log in logs/
    python3 lauf.py logs/log-A.csv logs/log-B.csv    # several logs joined as one ride
    python3 lauf.py --training --note "HIIT 12x(30:30)" --rr 126/83/87

Several logs are joined in the order given, as one ride. What happened between two logs is not
recorded - a break or a recording that was stopped by mistake - so the page only calls it a gap.
The page lands next to the first log as lauf-<yy-mm-dd-hh-mm-ss>.html.

--training appends the ride to ~/training/training_log.csv through that project's own script
and then fills in the columns a Kinomap summary would have filled (distance, cadence, peak
power, top speed, temperature). A ride that is already in the log is not added twice.
"""

import argparse
import csv
import io
import json
import subprocess
import sys
from bisect import bisect_left
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean

from kinomap import CURVE, FTP, STEPS, best_mean  # the power curve and the calendar's intensity steps, as on the Kinomap pages

SMOOTH_SECONDS = 10  # the pulse curve is a moving average over this window
PULSE_FLOOR = 80     # bpm; readings below this are a strap that lost contact and get bridged (bridge_pulse)
PULSE_MERGE = 180    # s; dropouts closer together than this are one, the readings between them are bridged too
PULSE_FALL = 30      # s; before a dropout this much is dropped as well: the reading slides down into it slowly
PULSE_RISE = 15      # s; and after it this much, where the reading climbs back
CADENCE_SECONDS = 20  # and the cadence curve over this one
EFFICIENCY = 0.25    # share of the energy turned over that reaches the pedals; as in training_log.csv
WORK_SHARE = 0.8     # sections at this share of the highest target or more count as the hard ones
OVERSHOOT = 1.2      # a peak this far above the target is worth a remark
TRAINING = Path.home() / "training"  # the training log project: training_log.csv and its add-training script
ADD_TRAINING = TRAINING / ".claude/skills/add-training/scripts/add_training.py"



MAX_STEP = 100  # metres between two samples (a quarter to a half second apart) above which a rise in distance is a glitch

# A ride saved by the Rome 3D page (roma3d.html, Live-Ergometer mode, "Speichern"): roma-ride-<start>.csv, one row per second
# of race time, pauses left out. It is read as it is; these are its columns under the names of an ergometer log. The constant
# power of the page's reference rider (the blue pacemaker) is the target the rider rode against; the level itself came from the
# gradient. It has no room temperature and no ergometer counters; the distance is the page's own.
ROMA_COLUMNS = {"time": "time", "seconds": "seconds", "speed_kmh": "speed", "cadence_rpm": "cadence", "distance_m": "distance",
                "resistance": "resistance", "power_w": "power", "heart_rate_bpm": "heart rate", "reference_power_w": "target", "lap": "lap",
                "altitude_m": "altitude", "grade_pct": "grade"}


# A ride saved by the Donauinsel page (donauinsel_log_<date>_<time>.csv, German column names, UTF-8 with a byte order mark, one row
# per second, no resistance level, pulse empty until the strap is read; since the page logs the target power as vorgabe_w, the target comes from the log): the same columns under the names of a log.
DONAU_COLUMNS = {"uhrzeit": "time", "zeit_s": "seconds", "geschwindigkeit_kmh": "speed", "trittfrequenz_upm": "cadence", "strecke_m": "distance",
                 "leistung_w": "power", "puls_bpm": "heart rate", "hoehe_m_ue_a": "altitude", "steigung_prozent": "grade",
                 "vorgabe_w": "target"}   # the page's own target power (the slider "Simulierte Leistung", the pace of the other riders); logs before it was written have none


def read_log(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        if "zeit_s" in (reader.fieldnames or []):
            rows = [{name: value if name == "time" else float(value or 0) for key, name in DONAU_COLUMNS.items() if (value := row.get(key)) is not None}
                    for row in reader]
            for row in rows:
                row.setdefault("target", 0.0)
        elif "distance_m" in (reader.fieldnames or []):
            rows = [{name: value if name == "time" else float(value or 0) for key, name in ROMA_COLUMNS.items() if (value := row.get(key)) is not None}
                    for row in reader]
            for row in rows:
                row.setdefault("target", 0.0)
        else:
            rows = [{key: value if key == "time" else float(value or 0) for key, value in row.items()} for row in reader]
    bridge_pulse(rows)
    return rows


def bridge_pulse(rows: list[dict]):
    """Pulse readings below PULSE_FLOOR are the chest strap losing contact: draw a straight line across them.

    Only gaps with a good reading on both sides are bridged; at the start or end of a log they stay
    zero, which counts as no value.
    """
    bad = [i for i, row in enumerate(rows) if row.get("heart rate", 0) < PULSE_FLOOR]
    # A strap that loses contact flickers back for a while: readings between two dropouts that lie
    # less than PULSE_MERGE seconds apart belong to the same dropout.
    for a, b in zip(bad, bad[1:]):
        if rows[b]["seconds"] - rows[a]["seconds"] < PULSE_MERGE:
            for row in rows[a:b + 1]:
                row["heart rate"] = 0.0
    # The reading slides down into a dropout and climbs out of it for a few seconds; those are no pulse either.
    times = [rows[i]["seconds"] for i in bad]
    for row in rows:
        k = bisect_left(times, row["seconds"] - PULSE_RISE)
        if k < len(times) and times[k] <= row["seconds"] + PULSE_FALL:
            row["heart rate"] = 0.0
    good = [i for i, row in enumerate(rows) if row.get("heart rate", 0) >= PULSE_FLOOR]
    for a, b in zip(good, good[1:]):
        t0, t1, p0, p1 = rows[a]["seconds"], rows[b]["seconds"], rows[a]["heart rate"], rows[b]["heart rate"]
        for row in rows[a + 1:b]:
            row["heart rate"] = p0 + (p1 - p0) * (row["seconds"] - t0) / (t1 - t0) if t1 > t0 else p0


def smooth(rows: list[dict], key: str, seconds: float, sensor: bool = False) -> list[float | None]:
    """A column as a centred moving average. For a sensor that can drop out, zeros are no values: None there."""
    smoothed, first, last = [], 0, 0
    for row in rows:
        while rows[first]["seconds"] < row["seconds"] - seconds / 2:
            first += 1
        while last < len(rows) and rows[last]["seconds"] <= row["seconds"] + seconds / 2:
            last += 1
        window = [r[key] for r in rows[first:last] if r[key] > 0 or not sensor]
        smoothed.append(round(mean(window), 1) if window and (row[key] > 0 or not sensor) else None)
    return smoothed


def read_watch(path: Path) -> dict:
    """The pulse a watch recorded (.fit, as the Zepp app exports it): local time to the second -> bpm."""
    from fitparse import FitFile  # only needed with --zepp: uv run --with fitparse python3 lauf.py ...
    records = (message.get_values() for message in FitFile(str(path)).get_messages("record"))
    return {r["timestamp"].replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None): r["heart_rate"]
            for r in records if r.get("heart_rate")}


def summary(rows: list[dict]) -> dict:
    """Duration, work and the usual means of a stretch of samples (time-weighted where it matters)."""
    work = sum(a["power"] * (b["seconds"] - a["seconds"]) for a, b in zip(rows, rows[1:]))
    seconds = rows[-1]["seconds"] - rows[0]["seconds"]
    pulse = [row["heart rate"] for row in rows if row["heart rate"] > 0]
    return {"seconds": seconds, "kj": work / 1000, "kcal": work / 1000 / 4.185 / EFFICIENCY, "power": work / seconds if seconds else 0,
            "power_max": max(row["power"] for row in rows), "cadence": mean(row["cadence"] for row in rows),
            "pulse": mean(pulse) if pulse else None, "pulse_max": max(pulse) if pulse else None}


def sections(rows: list[dict], offset: float) -> list[dict]:
    """The stretches with one target power each, with what was actually ridden in them."""
    found, current, before = [], [], 0.0
    for row in rows + [None]:
        # a new section where the target changes, and in a roma-ride log also at each new lap of the route
        if current and (row is None or row["target"] != current[0]["target"] or row.get("lap") != current[0].get("lap")):
            target = current[0]["target"]
            if target > 0 and current[-1]["seconds"] - current[0]["seconds"] >= 10:   # not the stub of a lap begun at the very end
                # How long until the power was within 10 % of the target, coming from below or from above.
                rising = target > before
                reached = next((r["seconds"] - current[0]["seconds"] for r in current
                                if (r["power"] >= 0.9 * target if rising else r["power"] <= 1.1 * target)), None)
                found.append(summary(current) | {"start": offset + current[0]["seconds"], "target": target, "reached": reached})
            before, current = target, []
        if row is not None:
            current.append(row)
    return found


def trim_idle(rows: list[dict]) -> list[dict]:
    """The rows from the first to the last pedal stroke, with the time counted from the first: a log that was started
    early or stopped late (the bike left standing while the recording ran on) does not count the standing as riding."""
    pedalled = [index for index, row in enumerate(rows) if row["cadence"] > 0]
    if not pedalled:
        return rows
    kept = rows[pedalled[0]:pedalled[-1] + 1]
    return [row | {"seconds": row["seconds"] - kept[0]["seconds"]} for row in kept]


def analyse(paths: list[Path], temperature: float | None, betablocker: bool, trim: bool = False, target: float | None = None,
            watch: dict | None = None) -> dict:
    runs, parts, offset, previous_end = [], [], 0.0, None
    series = {"t": [], "power": [], "target": [], "pulse": [], "cadence": [], "resistance": []}
    profile, dist_base = [], 0.0  # roma rides: [km, altitude, minutes, speed, power, grade] per second; distance carried over the logs
    levels, distance, speed, room, pedalling = {}, 0.0, 0.0, [], []
    per_second, zones = [], [0.0] * (len(STEPS) + 1)  # the power once a second over all logs, and the time in each intensity step
    for path in paths:
        rows = trim_idle(read_log(path)) if trim else read_log(path)
        if target:  # a ride without a target (a free ride, the level set by an app) measured against one given afterwards
            # one section per 5 minutes, so the section chart and tables say something about a ride with a single target
            rows = [row | {"target": target, "lap": int(row["seconds"] // 300)} if not row["target"] else row for row in rows]
        elif rows and "lap" not in rows[0] and len({row["target"] for row in rows}) == 1 and rows[0]["target"] > 0:
            # a log with one target all the way (vorgabe_w of a game page): one section per 5 minutes as well
            rows = [row | {"lap": int(row["seconds"] // 300)} for row in rows]
        start = datetime.fromisoformat(rows[0]["time"])
        runs.append(summary(rows) | {"file": path.name, "start": rows[0]["time"][11:16], "offset": offset,
                                     "pause": (start - previous_end).total_seconds() if previous_end else None})
        parts += sections(rows, offset)
        if watch:  # its own curve beside the ergometer's pulse, matched by the time of day
            beats = [{"seconds": row["seconds"], "watch": watch.get(datetime.fromisoformat(row["time"]).replace(microsecond=0), 0)} for row in rows]
            series.setdefault("watch", [None] * len(series["t"])).extend(smooth(beats, "watch", SMOOTH_SECONDS, sensor=True))
            # The highest pulse is the watch's: a strap just put on can send far too high for some seconds.
            runs[-1]["pulse_max"] = max((beat["watch"] for beat in beats if beat["watch"]), default=runs[-1]["pulse_max"])
        if "altitude" in rows[0]:
            profile += [[round(dist_base + row["distance"] / 1000, 4), round(row["altitude"], 1), round((offset + row["seconds"]) / 60, 3),
                         round(row["speed"], 1), round(row["power"]), round(row["grade"], 1)] for row in rows]
            dist_base += rows[-1]["distance"] / 1000
        for row, beat, cadence in zip(rows, smooth(rows, "heart rate", SMOOTH_SECONDS, sensor=True), smooth(rows, "cadence", CADENCE_SECONDS)):
            series["t"].append(round((offset + row["seconds"]) / 60, 3))
            series["power"].append(row["power"])
            series["target"].append(row["target"])
            series["pulse"].append(beat)
            series["cadence"].append(cadence)
            series["resistance"].append(row.get("resistance"))
        for key in series:  # a gap, so the curves of two logs are not joined
            series[key].append(None)
        for a, b in zip(rows, rows[1:]):
            if a["target"] > 0:
                level = levels.setdefault(a["target"], {"seconds": 0.0, "work": 0.0, "pulse": []})
                level["seconds"] += b["seconds"] - a["seconds"]
                level["work"] += a["power"] * (b["seconds"] - a["seconds"])
                if a["heart rate"] > 0:
                    level["pulse"].append(a["heart rate"])
        # The ergometer counts the distance from when it woke up, and starts again from zero now and then; at times it
        # also flickers between 0 and its count, so a step longer than any ride could cover between two samples is no distance.
        distance += sum(step for a, b in zip(rows, rows[1:]) if 0 < (step := b.get("distance", 0) - a.get("distance", 0)) <= MAX_STEP)
        speed = max(speed, max(row.get("speed", 0) for row in rows))
        # the logs sample two to four times a second (a roma-ride once): hold each value until the next, read once a second
        k = 0
        for second in range(int(rows[-1]["seconds"] - rows[0]["seconds"])):
            while k + 1 < len(rows) and rows[k + 1]["seconds"] - rows[0]["seconds"] <= second:
                k += 1
            per_second.append(rows[k]["power"])
        for a, b in zip(rows, rows[1:]):
            zones[sum(a["power"] >= share * FTP for share in STEPS)] += b["seconds"] - a["seconds"]
        room += [row["room temperature"] for row in rows if row.get("room temperature")]
        pedalling += [row["cadence"] for row in rows if row["cadence"] >= 40]  # the mean is taken from what was measured
        offset += rows[-1]["seconds"]
        previous_end = datetime.fromisoformat(rows[-1]["time"])

    work = sum(run["kj"] for run in runs)
    pulses = [run["pulse_max"] for run in runs if run["pulse_max"]]
    top = max((part["target"] for part in parts), default=0)
    for i, part in enumerate(parts, 1):
        part.update(nr=i, work=part["target"] >= WORK_SHARE * top and len({p["target"] for p in parts}) > 1)
    first = read_log(paths[0])[0]["time"]
    peak = max(range(len(series["power"])), key=lambda i: series["power"][i] or 0)
    return {
        "peak_at": series["t"][peak] * 60, "peak_target": series["target"][peak],
        "date": f"{int(first[8:10])}.{int(first[5:7])}", "betablocker": betablocker,
        "runs": runs, "series": series, "sections": parts, "seconds": offset, "kj": work, "kcal": work / 4.185 / EFFICIENCY,
        "power": work * 1000 / offset, "power_max": max(run["power_max"] for run in runs),
        "cadence": mean(pedalling) if pedalling else 0, "pulse_max": max(pulses) if pulses else None,
        "distance": distance / 1000, "speed_max": speed, "ftp": FTP, "zones": zones,
        "curve": [{"seconds": span, "power": best_mean(per_second, span)[0]} for span in CURVE if span <= len(per_second)],
        # Measured during the ride if the log has it, otherwise whatever was passed in.
        "temperature": mean(room) if room else temperature,
        "profile": profile,
        "levels": [{"target": target, "seconds": level["seconds"], "power": level["work"] / level["seconds"],
                    "pulse": mean(level["pulse"]) if level["pulse"] else None} for target, level in sorted(levels.items())],
    }


DEFAULT_NOTE = "ohne Kinomap"


def training_row(result: dict) -> dict:
    """The ride as it goes into the training log: the columns of training_log.csv that the logs can fill."""
    row = {"Datum": result["date"], "Dauer_sek": f"{result['seconds']:.0f}", "Kcal": f"{result['kcal']:.0f}", "Watt": f"{result['power']:.0f}",
           "MaxHF": f"{result['pulse_max']:.0f}" if result["pulse_max"] else "", "Distanz_km": f"{result['distance']:.2f}",
           "Kadenz_rpm": f"{result['cadence']:.0f}", "Watt_Max": f"{result['power_max']:.0f}", "Max_kmh": f"{result['speed_max']:.1f}",
           "Temperatur_C": f"{result['temperature']:.0f}" if result["temperature"] is not None else ""}
    return row


def file_in_training(row: dict, rr: str | None, note: str | None) -> tuple[dict, bool]:
    """Append the ride to the training log, unless it is there already; then only a missing blood pressure is filled in,
    and a note that was given replaces the comment. Returns the row as logged and whether it is new."""
    log = TRAINING / "training_log.csv"
    raw = log.read_bytes()
    # The file's own line ending is the one most lines have: other tools have left a single odd one behind.
    ending = b"\r\n" if raw.count(b"\r\n") * 2 > raw.count(b"\n") else b"\n"
    lines = raw.splitlines() + [b""]
    header = next(csv.reader([lines[0].decode("utf-8-sig")]))
    same = ("Datum", "Dauer_sek", "Kcal", "Watt")
    for index, line in enumerate(lines[1:], 1):
        logged = dict(zip(header, next(csv.reader([line.decode()]), [])))
        if all(logged.get(key) == row[key] for key in same):
            # A blood pressure that is given after the ride was filed is added to its row, a note replaces its comment.
            changed = False
            if rr and logged.get("RR_training") != rr:  # also a corrected reading replaces the one filed
                logged["RR_training"], changed = rr, True
            if row.get("Temperatur_C") and not logged.get("Temperatur_C"):
                logged["Temperatur_C"], changed = row["Temperatur_C"], True
            if note is not None and logged.get("Kommentar") != note:
                logged["Kommentar"], changed = note, True
            if changed:
                out = io.StringIO()
                csv.writer(out, lineterminator="").writerow([logged[name] for name in header])
                lines[index] = out.getvalue().encode()
                log.write_bytes(ending.join(lines))
                regenerate_training_pdf()
            return logged, False

    # The project's own script assigns the number and knows the conventions; it only takes whole minutes.
    command = [sys.executable, str(ADD_TRAINING), "--date", row["Datum"], "--duration", str(max(round(float(row["Dauer_sek"]) / 60), 1)),
               "--kcal", row["Kcal"], "--watt", row["Watt"], "--note", note or DEFAULT_NOTE, "--no-pdf"]
    command += ["--hf", row["MaxHF"]] if row["MaxHF"] else []
    command += ["--rr", rr] if rr else []
    subprocess.run(command, check=True, capture_output=True, text=True, cwd=TRAINING)

    # Then the measured columns, which that script only fills from a Kinomap summary.
    lines = log.read_bytes().splitlines() + [b""]
    logged = dict(zip(header, next(csv.reader([lines[-2].decode()]))))
    logged.update(row)
    out = io.StringIO()
    csv.writer(out, lineterminator="").writerow([logged[name] for name in header])
    lines[-2] = out.getvalue().encode()
    log.write_bytes(ending.join(lines))

    regenerate_training_pdf()
    return logged, True


def file_unrecorded(date: str, part: dict, note: str) -> tuple[dict, bool]:
    """Append a part of the ride that was not recorded (from the display) as a session of its own, unless a row of that date,
    duration and calories is there already. Returns the row as logged and whether it is new."""
    log = TRAINING / "training_log.csv"
    key = (date, f"{part['seconds']:.0f}", f"{part['kcal']:.0f}")
    find = lambda: next((row for row in csv.DictReader(io.StringIO(log.read_text(encoding="utf-8-sig")))
                         if (row["Datum"], row["Dauer_sek"], row["Kcal"]) == key), None)
    if (logged := find()):
        return logged, False
    command = [sys.executable, str(ADD_TRAINING), "--date", date, "--duration", str(round(part["seconds"] / 60)), "--kcal", key[2], "--note", note, "--no-pdf"]
    command += ["--hf", f"{part['pulse']:.0f}"] if part["pulse"] else []
    subprocess.run(command, check=True, capture_output=True, text=True, cwd=TRAINING)
    regenerate_training_pdf()
    return find(), True


def regenerate_training_pdf() -> None:
    sys.path.insert(0, str(ADD_TRAINING.parent))
    import add_training
    add_training.regenerate_pdf(TRAINING / "training.html", TRAINING / "training.pdf")


# English version of the page (--lang en): German fragment -> English, applied to PAGE in this order (longer ones first).
ENGLISH = [
    ('<html lang="de">', '<html lang="en">'), ('"de-DE"', '"en-US"'),
    ("<title>Lauf __DATE__</title>", "<title>Ride __DATE__</title>"), ("<h1>Lauf vom __DATE__</h1>", "<h1>Ride of __DATE__</h1>"),
    ("← Trainingskalender", "← Training calendar"), ("Trainingsübersicht", "Training overview"),
    ("Beste mittlere Leistung je Dauer", "Best mean power by duration"),
    ("Höchster Mittelwert, der in dieser Fahrt so lange gehalten wurde", "Highest mean held for that long in this ride"),
    ("Zeit je Intensitätsstufe", "Time per intensity step"), ("Stufen des Kalenders: Leistung als Anteil der FTP von", "Calendar steps: power as a share of the FTP of"),
    ("Ist gegen Vorgabe je Abschnitt", "Actual against target per section"),
    ("Mittlere Leistung jedes Abschnitts mit gleicher Vorgabe, dazu der höchste Einzelwert", "Mean power of each section with the same target, plus the highest single value"),
    ("<h2>Abschnitte</h2>", "<h2>Sections</h2>"), ("Fett: die harten Abschnitte", "Bold: the hard sections"), ("Nach Vorgabestufe", "By target level"),
    ("Alle Abschnitte mit derselben Zielleistung zusammengenommen", "All sections with the same target power taken together"),
    ("Aufzeichnungen", "Recordings"), ("Kalorien: Arbeit am Pedal bei", "Calories: work at the pedal at"), ("% Wirkungsgrad, wie im Trainingslog.", "% efficiency, as in the training log."),
    ("Eintrag im Trainingslog", "Entry in the training log"), ("Beobachtungen", "Observations"), ("Bewertung", "Assessment"),
    ("Leistung im Verlauf", "Power over time"), ("Ist und Vorgabe über die gefahrene Zeit", "Actual and target over the ridden time"),
    ("Höhenprofil", "Elevation profile"),
    ("Höhe über der gefahrenen Strecke, Tempo auf der rechten Achse; Maus oder Finger über den Verlauf für Zeit, Steigung, Leistung und Tempo",
     "Altitude over the distance ridden, speed on the right axis; hover or touch the curve for time, grade, power and speed"),
    ("Puls und Trittfrequenz", "Pulse and cadence"),
    ("Puls als gleitendes Mittel über __SMOOTH__ Sekunden, Trittfrequenz über __CADENCE__ Sekunden", "Pulse as a moving mean over __SMOOTH__ seconds, cadence over __CADENCE__ seconds"),
    ("Widerstandsstufe und Trittfrequenz", "Resistance level and cadence"),
    ("Stufe des Ergometers (1 bis 24) wie aufgezeichnet, Trittfrequenz über __CADENCE__ Sekunden", "The ergometer's level (1 to 24) as recorded, cadence over __CADENCE__ seconds"),
    ("Puls im Verlauf", "Pulse over time"), ("Trittfrequenz im Verlauf", "Cadence over time"),
    ("Gleitendes Mittel über __SMOOTH__ Sekunden", "Moving mean over __SMOOTH__ seconds"), ("Gleitendes Mittel über __CADENCE__ Sekunden", "Moving mean over __CADENCE__ seconds"),
    ("Sekunden (rec", "seconds (rec"),
    # script
    ("Aufzeichnung${D.runs.length > 1 ? \"en\" : \"\"}, Start ${D.runs.map((run) => run.start).join(\" und \")} Uhr", "recording${D.runs.length > 1 ? \"s\" : \"\"}, start ${D.runs.map((run) => run.start).join(\" and \")}"),
    (" · nicht aufgezeichnet dazwischen: ", " · not recorded in between: "), ('"davor" : "danach"', '"before" : "after"'),
    ('"Gesamtzeit"', '"Total time"'), ("ohne Aufzeichnung + ", "unrecorded + "), (" aufgezeichnet`", " recorded`"), ('"Energie gesamt"', '"Total energy"'), (" vom Display + ", " from the display + "),
    ('"Aufgezeichnet"', '"Recorded"'), ('"Gefahrene Zeit"', '"Ridden time"'), ('"Durchschnittsleistung"', '"Mean power"'), ("höchster Wert", "highest value"),
    ('"Arbeit"', '"Work"'), ("etwa ${n(D.kcal)} kcal", "about ${n(D.kcal)} kcal"), ('"Höchster Puls"', '"Highest pulse"'), ("unter Betablocker", "on a beta blocker"),
    ('"Trittfrequenz", n(D.cadence)', '"Cadence", n(D.cadence)'), ("`bis ${n(D.speed_max, 1)} km/h`", "`up to ${n(D.speed_max, 1)} km/h`"), ('"Raumtemperatur"', '"Room temperature"'),
    ("harte Abschnitte gefahren</b> (Vorgabe ${targets.map((t) => n(t)).join(\" bis \")} W), im Mittel ${n(mean(work, \"power\"))} W bei ${n(mean(work, \"cadence\"))} Umdrehungen.",
     "hard sections ridden</b> (target ${targets.map((t) => n(t)).join(\" to \")} W), mean ${n(mean(work, \"power\"))} W at ${n(mean(work, \"cadence\"))} rpm."),
    ("In ${slow.length} davon kam die Zielleistung spät:</b> erst nach mehr als 5 Sekunden oder gar nicht (Abschnitt ${slow.map((s) => s.nr).join(\", \")}).",
     "In ${slow.length} of them the target power came late:</b> after more than 5 seconds or not at all (section ${slow.map((s) => s.nr).join(\", \")})."),
    ("Die Zielleistung war jeweils nach höchstens ${n(Math.max(...work.map((s) => s.reached)), 0)} Sekunden erreicht.", "The target power was reached within ${n(Math.max(...work.map((s) => s.reached)), 0)} seconds each time."),
    ("Abschnitte schossen über:</b> Spitzen bis ${n(Math.max(...over.map((s) => s.power_max)))} W bei ${n(mean(over, \"cadence\"))} Umdrehungen im Mittel",
     "sections overshot:</b> peaks up to ${n(Math.max(...over.map((s) => s.power_max)))} W at a mean of ${n(mean(over, \"cadence\"))} rpm"),
    ("; in den übrigen waren es ${n(mean(work.filter((s) => !over.includes(s)), \"cadence\"))} Umdrehungen.", "; in the others it was ${n(mean(work.filter((s) => !over.includes(s)), \"cadence\"))} rpm."),
    (" von ${clock(D.seconds)} min bei der FTP (${n(D.ftp)} W) oder darüber</b>, ", " of ${clock(D.seconds)} min at FTP (${n(D.ftp)} W) or above</b>, "),
    (" min ab ${n(__STEPS__.at(-2) * 100)} % der FTP.", " min from ${n(__STEPS__.at(-2) * 100)} % of FTP."),
    ("Höchster Einzelwert ${n(D.power_max)} W</b> bei ${clock(D.peak_at)} min, als die Vorgabe ${n(D.peak_target)} W war", "Highest single value ${n(D.power_max)} W</b> at ${clock(D.peak_at)} min, when the target was ${n(D.peak_target)} W"),
    (" – ein Ausschlag am Wechsel, kein gehaltener Wert.", " – a spike at the change, not a held value."),
    ('"Davor" : "Danach"', '"Before" : "After"'), (" min ohne Aufzeichnung</b> mit ${n(U.kcal)} kcal, daraus etwa ${n(U.power)} W und ${n(U.kj)} kJ${U.pulse ? ` und Puls ${n(U.pulse)}` : \"\"}, wie das Display sie zeigte; in den Kurven und Abschnitten fehlt dieser Teil.",
     " min without recording</b> with ${n(U.kcal)} kcal, about ${n(U.power)} W and ${n(U.kj)} kJ${U.pulse ? ` and pulse ${n(U.pulse)}` : \"\"}, as the display showed; this part is missing from the curves and sections."),
    ("Puls bis ${n(D.pulse_max)} bpm.</b> Unter Betablocker bewegt er sich kaum und sagt nichts über die Belastung.", "Pulse up to ${n(D.pulse_max)} bpm.</b> On a beta blocker it hardly moves and says nothing about the load."),
    ("Puls bis ${n(D.pulse_max)} bpm</b>", "Pulse up to ${n(D.pulse_max)} bpm</b>"), (", in den harten Abschnitten im Mittel ", ", in the hard sections a mean of "),
    ("in training_log.csv${D.entry_new ? \", eben angelegt\" : \", war schon eingetragen\"}", "in training_log.csv${D.entry_new ? \", just added\" : \", was already there\"}"),
    ("`Nr. ${E.Nr} ", "`No. ${E.Nr} "), ("Noch nicht eingetragen: so würde die Zeile aussehen.", "Not filed yet: this is how the row would look."),
    ('["Datum"', '["Date"'), ('["Dauer"', '["Duration"'), ('"RR nach Training"', '"BP after training"'), ('"Distanz, Trittfrequenz"', '"Distance, cadence"'), ('"Kommentar"', '"Comment"'),
    ("Nicht aufgezeichnet</td>", "Not recorded</td>"), ("Nr. ${D.unrecorded_entry.Nr}, eigene Zeile", "No. ${D.unrecorded_entry.Nr}, own row"), ("noch nicht eingetragen", "not filed yet"), ("(aus kcal geschätzt)", "(estimated from kcal)"),
    ("<th>Nr.</th><th>ab</th><th>Dauer</th><th>Vorgabe</th><th>Ø Ist</th><th>Spitze</th>", "<th>No.</th><th>from</th><th>Duration</th><th>Target</th><th>Ø Actual</th><th>Peak</th>"),
    ("<th>Vorgabe</th><th>Zeit</th><th>Ø Ist</th><th>Ø Puls</th>", "<th>Target</th><th>Time</th><th>Ø Actual</th><th>Ø Pulse</th>"),
    ("<th>Start</th><th>Dauer</th><th>Ø Leistung</th><th>Arbeit</th><th>kcal</th><th>Puls Ø / max</th>", "<th>Start</th><th>Duration</th><th>Ø Power</th><th>Work</th><th>kcal</th><th>Pulse Ø / max</th>"),
    ('row(["Nicht aufgezeichnet"', 'row(["Not recorded"'), ('row(["Zusammen"', 'row(["Total"'), ("${run.start} Uhr", "${run.start}"),
    ('title("Gefahrene Zeit (min)")', 'title("Ridden time (min)")'), ("`Lücke ${clock(run.pause)} min`", "`Gap ${clock(run.pause)} min`"),
    ('name: "Ist"', 'name: "Actual"'), ("<extra>Ist</extra>", "<extra>Actual</extra>"), ('name: "Vorgabe"', 'name: "Target"'), ("<extra>Vorgabe</extra>", "<extra>Target</extra>"),
    ('title("Leistung (W)")', 'title("Power (W)")'), ('title("Puls (bpm)")', 'title("Pulse (bpm)")'), ('title("Trittfrequenz (rpm)")', 'title("Cadence (rpm)")'),
    ('name: "Ø Ist"', 'name: "Ø Actual"'), ("Abschnitt %{customdata[0]}: %{y:.0f} W (Vorgabe %{customdata[1]} W)", "Section %{customdata[0]}: %{y:.0f} W (target %{customdata[1]} W)"),
    ('name: "Spitze"', 'name: "Peak"'), ("Spitze %{y:.0f} W", "Peak %{y:.0f} W"),
    ('name: "Höhe"', 'name: "Altitude"'), ("Steigung %{customdata[1]:+.1f} %<extra>Höhe</extra>", "grade %{customdata[1]:+.1f} %<extra>Altitude</extra>"),
    ('name: "Tempo"', 'name: "Speed"'), ("<extra>Tempo</extra>", "<extra>Speed</extra>"), ('title("Höhe (m ü. NN)")', 'title("Altitude (m a.s.l.)")'), ('title("Tempo (km/h)")', 'title("Speed (km/h)")'),
    ('title("Distanz (km)")', 'title("Distance (km)")'), ('name: "Stufe"', 'name: "Level"'), ("%{y:.0f}. Stufe", "level %{y:.0f}"), ('title("Stufe")', 'title("Level")'),
    ('name: "Trittfrequenz"', 'name: "Cadence"'), ('title("Dauer")', 'title("Duration")'), ("`unter ${n(edges[0] * 100)} %`", "`below ${n(edges[0] * 100)} %`"), ("`ab ${n(edges[last - 1] * 100)} %`", "`from ${n(edges[last - 1] * 100)} %`"),
    ("min (%{customdata[1]} % der Fahrt)", "min (%{customdata[1]} % of the ride)"), ('title("Zeit (min)")', 'title("Time (min)")'), ('title("Anteil der FTP")', 'title("Share of FTP")'),
    (" min ohne Aufzeichnung", " min without recording"),
    ('name: "Puls"', 'name: "Pulse"'), ("<extra>Puls</extra>", "<extra>Pulse</extra>"), ("<extra>Trittfrequenz</extra>", "<extra>Cadence</extra>"), ("<extra>Stufe</extra>", "<extra>Level</extra>"),
]


# Italian version (--lang it): the values for the German keys of ENGLISH, in the same order.
ITALIAN = list(zip((german for german, _ in ENGLISH), [
    '<html lang="it">', '"it-IT"', "<title>Giro __DATE__</title>", "<h1>Giro del __DATE__</h1>", "← Calendario degli allenamenti", "Panoramica degli allenamenti",
    "Migliore potenza media per durata", "Media più alta mantenuta così a lungo in questo giro", "Tempo per livello di intensità", "Livelli del calendario: potenza come quota dell'FTP di",
    "Effettivo contro obiettivo per sezione", "Potenza media di ogni sezione con lo stesso obiettivo, più il valore singolo più alto", "<h2>Sezioni</h2>", "Grassetto: le sezioni dure",
    "Per livello obiettivo", "Tutte le sezioni con la stessa potenza obiettivo messe insieme", "Registrazioni", "Calorie: lavoro al pedale con un rendimento del", "% di rendimento, come nel registro degli allenamenti.",
    "Voce nel registro degli allenamenti", "Osservazioni", "Valutazione", "Potenza nel tempo", "Effettivo e obiettivo sul tempo pedalato", "Profilo altimetrico",
    "Quota sulla distanza percorsa, velocità sull'asse destro; passa il mouse o il dito sulla curva per tempo, pendenza, potenza e velocità",
    "Polso e cadenza", "Polso come media mobile su __SMOOTH__ secondi, cadenza su __CADENCE__ secondi", "Livello di resistenza e cadenza",
    "Livello dell'ergometro (da 1 a 24) come registrato, cadenza su __CADENCE__ secondi", "Polso nel tempo", "Cadenza nel tempo",
    "Media mobile su __SMOOTH__ secondi", "Media mobile su __CADENCE__ secondi", "secondi (rec",
    'registrazion${D.runs.length > 1 ? "i" : "e"}, inizio ${D.runs.map((run) => run.start).join(" e ")}', " · non registrato nel mezzo: ", '"prima" : "dopo"', '"Tempo totale"', "non registrato + ", " registrato`",
    '"Energia totale"', " dal display + ", '"Registrato"', '"Tempo pedalato"', '"Potenza media"', "valore massimo", '"Lavoro"', "circa ${n(D.kcal)} kcal", '"Polso massimo"', "con beta-bloccante",
    '"Cadenza", n(D.cadence)', "`fino a ${n(D.speed_max, 1)} km/h`", '"Temperatura ambiente"',
    'sezioni dure pedalate</b> (obiettivo ${targets.map((t) => n(t)).join(" – ")} W), in media ${n(mean(work, "power"))} W a ${n(mean(work, "cadence"))} giri.',
    'In ${slow.length} di esse la potenza obiettivo è arrivata tardi:</b> dopo più di 5 secondi o mai (sezione ${slow.map((s) => s.nr).join(", ")}).',
    "La potenza obiettivo è stata raggiunta ogni volta entro ${n(Math.max(...work.map((s) => s.reached)), 0)} secondi.",
    'sezioni hanno superato l\'obiettivo:</b> picchi fino a ${n(Math.max(...over.map((s) => s.power_max)))} W con una media di ${n(mean(over, "cadence"))} giri',
    '; nelle altre erano ${n(mean(work.filter((s) => !over.includes(s)), "cadence"))} giri.',
    " di ${clock(D.seconds)} min all'FTP (${n(D.ftp)} W) o sopra</b>, ", " min da ${n(__STEPS__.at(-2) * 100)} % dell'FTP.",
    "Valore singolo più alto ${n(D.power_max)} W</b> a ${clock(D.peak_at)} min, quando l'obiettivo era ${n(D.peak_target)} W", " – un picco al cambio, non un valore mantenuto.",
    '"Prima" : "Dopo"',
    ' min senza registrazione</b> con ${n(U.kcal)} kcal, circa ${n(U.power)} W e ${n(U.kj)} kJ${U.pulse ? ` e polso ${n(U.pulse)}` : ""}, come mostrava il display; questa parte manca nelle curve e nelle sezioni.',
    "Polso fino a ${n(D.pulse_max)} bpm.</b> Con il beta-bloccante si muove appena e non dice nulla sullo sforzo.", "Polso fino a ${n(D.pulse_max)} bpm</b>", ", nelle sezioni dure in media ",
    'in training_log.csv${D.entry_new ? ", appena aggiunta" : ", era già registrata"}', "`N. ${E.Nr} ", "Non ancora registrato: così sarebbe la riga.",
    '["Data"', '["Durata"', '"PA dopo l\'allenamento"', '"Distanza, cadenza"', '"Commento"', "Non registrato</td>", "N. ${D.unrecorded_entry.Nr}, riga propria", "non ancora registrato", "(stimato dalle kcal)",
    "<th>N.</th><th>da</th><th>Durata</th><th>Obiettivo</th><th>Ø Effettivo</th><th>Picco</th>", "<th>Obiettivo</th><th>Tempo</th><th>Ø Effettivo</th><th>Ø Polso</th>",
    "<th>Inizio</th><th>Durata</th><th>Ø Potenza</th><th>Lavoro</th><th>kcal</th><th>Polso Ø / max</th>", 'row(["Non registrato"', 'row(["Totale"', "${run.start}",
    'title("Tempo pedalato (min)")', "`Interruzione ${clock(run.pause)} min`", 'name: "Effettivo"', "<extra>Effettivo</extra>", 'name: "Obiettivo"', "<extra>Obiettivo</extra>",
    'title("Potenza (W)")', 'title("Polso (bpm)")', 'title("Cadenza (rpm)")', 'name: "Ø Effettivo"', "Sezione %{customdata[0]}: %{y:.0f} W (obiettivo %{customdata[1]} W)",
    'name: "Picco"', "Picco %{y:.0f} W", 'name: "Quota"', "pendenza %{customdata[1]:+.1f} %<extra>Quota</extra>", 'name: "Velocità"', "<extra>Velocità</extra>",
    'title("Quota (m s.l.m.)")', 'title("Velocità (km/h)")', 'title("Distanza (km)")', 'name: "Livello"', "livello %{y:.0f}", 'title("Livello")', 'name: "Cadenza"', 'title("Durata")',
    "`sotto il ${n(edges[0] * 100)} %`", "`da ${n(edges[last - 1] * 100)} %`", "min (%{customdata[1]} % del giro)", 'title("Tempo (min)")', 'title("Quota dell\'FTP")', " min senza registrazione",
    'name: "Polso"', "<extra>Polso</extra>", "<extra>Cadenza</extra>", "<extra>Livello</extra>",
]))


def translate(page: str, language: str) -> str:
    for german, other in {"en": ENGLISH, "it": ITALIAN}[language]:
        page = page.replace(german, other)
    return page


PAGE = """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lauf __DATE__</title>
<script src="https://cdn.plot.ly/plotly-2.35.2.min.js"></script>
<style>
  :root { color-scheme: light dark; --page: #f9f9f7; --surface: #fcfcfb; --ink: #0b0b0b; --ink-2: #52514e; --muted: #898781;
          --grid: #e1e0d9; --axis: #c3c2b7; --series-1: #2a78d6; --series-2: #eb6834;
          --step-1: #2e9f4d; --step-2: #d9b300; --step-3: #f08a24; --step-4: #d6362f; --step-5: #7b3fa0; }
  @media (prefers-color-scheme: dark) { :root { --page: #0d0d0d; --surface: #1a1a19; --ink: #ffffff; --ink-2: #c3c2b7; --grid: #2c2c2a;
          --axis: #383835; --series-1: #3987e5; --series-2: #d95926;
          --step-1: #3fb760; --step-2: #f0d03c; --step-3: #f59a3a; --step-4: #e5484d; --step-5: #9a5fd0; } }
  body { margin: 0; padding: 20px 16px 40px; background: var(--page); color: var(--ink); font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
  main { max-width: 1040px; margin: 0 auto; }
  h1 { font-size: 22px; margin: 0; }
  h2 { font-size: 16px; margin: 0 0 2px; }
  .sub { color: var(--ink-2); margin: 2px 0 16px; }
  .tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin-bottom: 10px; }
  .card { background: var(--surface); border: 1px solid var(--grid); border-radius: 8px; padding: 12px 14px; margin-bottom: 10px; min-width: 0; }
  .tiles .card { margin: 0; }
  .pair { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 10px; }
  .label, .note { color: var(--ink-2); font-size: 13px; }
  .value { font-size: 24px; font-weight: 700; font-variant-numeric: tabular-nums; }
  .value small { font-size: 14px; font-weight: 400; color: var(--ink-2); }
  .plot { height: 300px; }
  .plot.low { height: 220px; }
  .scroll { overflow-x: auto; }
  table { border-collapse: collapse; width: 100%; font-variant-numeric: tabular-nums; }
  th, td { text-align: right; padding: 5px 8px; border-bottom: 1px solid var(--grid); white-space: nowrap; }
  th { color: var(--ink-2); font-weight: 600; font-size: 13px; }
  th:first-child, td:first-child { text-align: left; white-space: normal; }
  tr.total td, tr.work td:first-child { font-weight: 700; }
  tr.total td { border-bottom: 0; }
  ul { margin: 6px 0 0; padding-left: 20px; }
  li { margin-bottom: 6px; }
  #assessment p { margin: 6px 0 0; }
  .back { font-size: 13px; color: var(--ink-2); }
  .back a { color: inherit; }
</style>
</head>
<body>
<main>
<nav class="back"><a href="index.html">← Trainingskalender</a> · <a href="../../training/training.html">Trainingsübersicht</a></nav>
<h1>Lauf vom __DATE__</h1>
<p class="sub" id="sub"></p>
<section class="tiles" id="tiles"></section>
<section class="card" id="assessment-card"><h2>Bewertung</h2><div id="assessment"></div></section>
<section class="pair">
  <div class="card"><h2>Beobachtungen</h2><ul id="remarks"></ul></div>
  <div class="card"><h2>Eintrag im Trainingslog</h2><div class="note" id="entry-note"></div><div class="scroll"><table id="entry"></table></div></div>
</section>
<section class="card"><h2>Leistung im Verlauf</h2><div class="note">Ist und Vorgabe über die gefahrene Zeit</div><div class="plot" id="power"></div></section>
<section class="card" id="elevation-card"><h2>Höhenprofil</h2><div class="note">Höhe über der gefahrenen Strecke, Tempo auf der rechten Achse; Maus oder Finger über den Verlauf für Zeit, Steigung, Leistung und Tempo</div><div class="plot" id="elevation"></div></section>
<section class="card" id="resistance-card"><h2>Puls und Trittfrequenz</h2><div class="note">Puls als gleitendes Mittel über __SMOOTH__ Sekunden, Trittfrequenz über __CADENCE__ Sekunden</div><div class="plot" id="resistance"></div></section>
<section class="card" id="level-card"><h2>Widerstandsstufe und Trittfrequenz</h2><div class="note">Stufe des Ergometers (1 bis 24) wie aufgezeichnet, Trittfrequenz über __CADENCE__ Sekunden</div><div class="plot" id="level"></div></section>
<section class="pair">
  <div class="card"><h2>Beste mittlere Leistung je Dauer</h2><div class="note">Höchster Mittelwert, der in dieser Fahrt so lange gehalten wurde</div><div class="plot low" id="curve"></div></div>
  <div class="card"><h2>Zeit je Intensitätsstufe</h2><div class="note">Stufen des Kalenders: Leistung als Anteil der FTP von __FTP__ W</div><div class="plot low" id="zones"></div></div>
</section>
<section class="card"><h2>Ist gegen Vorgabe je Abschnitt</h2><div class="note">Mittlere Leistung jedes Abschnitts mit gleicher Vorgabe, dazu der höchste Einzelwert</div><div class="plot" id="bars"></div></section>
<section class="pair">
  <div class="card"><h2>Abschnitte</h2><div class="note">Fett: die harten Abschnitte</div><div class="scroll"><table id="sections"></table></div></div>
  <div>
    <div class="card"><h2>Nach Vorgabestufe</h2><div class="note">Alle Abschnitte mit derselben Zielleistung zusammengenommen</div><div class="scroll"><table id="levels"></table></div></div>
    <div class="card" id="runs-card"><h2>Aufzeichnungen</h2><div class="scroll"><table id="runs"></table></div></div>
  </div>
</section>
<p class="note">Kalorien: Arbeit am Pedal bei __EFFICIENCY__ % Wirkungsgrad, wie im Trainingslog.</p>
</main>
<script>
const D = __DATA__;
const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const n = (value, digits = 0) => value === null || value === undefined ? "–" : value.toLocaleString("de-DE", { minimumFractionDigits: digits, maximumFractionDigits: digits });
const span = (seconds) => seconds < 60 ? `${seconds} s` : `${n(seconds / 60)} min`;
const clock = (seconds) => `${Math.floor(Math.round(seconds) / 60)}:${String(Math.round(seconds) % 60).padStart(2, "0")}`;
const breaks = D.runs.filter((run) => run.pause !== null);
const work = D.sections.filter((s) => s.work);
const U = D.unrecorded;  // a part ridden without recording, as the display showed it; not in the curves

document.getElementById("sub").textContent = `${D.runs.length} Aufzeichnung${D.runs.length > 1 ? "en" : ""}, Start ${D.runs.map((run) => run.start).join(" und ")} Uhr` +
  (breaks.length ? ` · nicht aufgezeichnet dazwischen: ${breaks.map((run) => clock(run.pause)).join(", ")} min` : "") +
  (U ? ` · ${U.before ? "davor" : "danach"} ${clock(U.seconds)} min ohne Aufzeichnung` : "");
document.getElementById("tiles").innerHTML = [
  ...(U ? [["Gesamtzeit", clock(D.seconds + U.seconds), "min", `${clock(U.seconds)} ohne Aufzeichnung + ${clock(D.seconds)} aufgezeichnet`],
           ["Energie gesamt", n(D.kcal + U.kcal), "kcal", `${n(U.kcal)} vom Display + ${n(D.kcal)} aufgezeichnet`]] : []),
  [U ? "Aufgezeichnet" : "Gefahrene Zeit", clock(D.seconds), "min", D.runs.length > 1 ? D.runs.map((run) => clock(run.seconds)).join(" + ") : `${n(D.distance, 2)} km`],
  ["Durchschnittsleistung", n(D.power), "W", `höchster Wert ${n(D.power_max)} W`],
  ["Arbeit", n(D.kj), "kJ", `etwa ${n(D.kcal)} kcal`],
  ["Höchster Puls", n(D.pulse_max), "bpm", D.betablocker ? "unter Betablocker" : ""],
  ["Trittfrequenz", n(D.cadence), "rpm", `bis ${n(D.speed_max, 1)} km/h`],
  ["Raumtemperatur", n(D.temperature, 1), "°C", ""],
].map(([label, value, unit, note]) => `<div class="card"><div class="label">${label}</div><div class="value">${value} <small>${unit}</small></div><div class="note">${note}</div></div>`).join("");

// What stands out, worked out from the sections.
const remarks = [];
if (work.length) {
  const mean = (list, key) => list.reduce((sum, s) => sum + s[key], 0) / list.length;
  const targets = [...new Set(work.map((s) => s.target))].sort((a, b) => a - b);
  remarks.push(`<b>${work.length} harte Abschnitte gefahren</b> (Vorgabe ${targets.map((t) => n(t)).join(" bis ")} W), im Mittel ${n(mean(work, "power"))} W bei ${n(mean(work, "cadence"))} Umdrehungen.`);
  const slow = work.filter((s) => s.reached === null || s.reached > 5);
  remarks.push(slow.length ? `<b>In ${slow.length} davon kam die Zielleistung spät:</b> erst nach mehr als 5 Sekunden oder gar nicht (Abschnitt ${slow.map((s) => s.nr).join(", ")}).`
                           : `<b>Die Zielleistung war jeweils nach höchstens ${n(Math.max(...work.map((s) => s.reached)), 0)} Sekunden erreicht.</b>`);
  const over = work.filter((s) => s.power_max > __OVERSHOOT__ * s.target);
  if (over.length) remarks.push(`<b>${over.length} Abschnitte schossen über:</b> Spitzen bis ${n(Math.max(...over.map((s) => s.power_max)))} W bei ${n(mean(over, "cadence"))} Umdrehungen im Mittel` +
    (over.length < work.length ? `; in den übrigen waren es ${n(mean(work.filter((s) => !over.includes(s)), "cadence"))} Umdrehungen.` : "."));
}
remarks.push(`<b>${clock(D.zones.at(-1))} von ${clock(D.seconds)} min bei der FTP (${n(D.ftp)} W) oder darüber</b>, ` +
  `${clock(D.zones.at(-1) + D.zones.at(-2))} min ab ${n(__STEPS__.at(-2) * 100)} % der FTP.`);
remarks.push(`<b>Höchster Einzelwert ${n(D.power_max)} W</b> bei ${clock(D.peak_at)} min, als die Vorgabe ${n(D.peak_target)} W war` +
  (work.some((s) => Math.abs(s.start + s.seconds - D.peak_at) < 5 || Math.abs(s.start - D.peak_at) < 5) ? " – ein Ausschlag am Wechsel, kein gehaltener Wert." : "."));
if (U) remarks.push(`<b>${U.before ? "Davor" : "Danach"} ${clock(U.seconds)} min ohne Aufzeichnung</b> mit ${n(U.kcal)} kcal, daraus etwa ${n(U.power)} W und ${n(U.kj)} kJ${U.pulse ? ` und Puls ${n(U.pulse)}` : ""}, wie das Display sie zeigte; in den Kurven und Abschnitten fehlt dieser Teil.`);
if (D.pulse_max) remarks.push(D.betablocker
  ? `<b>Puls bis ${n(D.pulse_max)} bpm.</b> Unter Betablocker bewegt er sich kaum und sagt nichts über die Belastung.`
  : `<b>Puls bis ${n(D.pulse_max)} bpm</b>${work.length ? `, in den harten Abschnitten im Mittel ${n(work.reduce((sum, s) => sum + (s.pulse ?? 0), 0) / work.length)}` : ""}.`);
document.getElementById("remarks").innerHTML = remarks.map((text) => `<li>${text}</li>`).join("");
// The assessment is the rider's and Claude's judgement in words, given on the command line; plain text, one paragraph each.
document.getElementById("assessment-card").hidden = !D.assessment.length;
D.assessment.forEach((text) => document.getElementById("assessment").appendChild(document.createElement("p")).textContent = text);

const row = (cells, cls) => `<tr${cls ? ` class="${cls}"` : ""}>${cells.map((cell) => `<td>${cell}</td>`).join("")}</tr>`;
const E = D.entry;
document.getElementById("entry-note").textContent = E.Nr ? `Nr. ${E.Nr} in training_log.csv${D.entry_new ? ", eben angelegt" : ", war schon eingetragen"}` : "Noch nicht eingetragen: so würde die Zeile aussehen.";
document.getElementById("entry").innerHTML = [
  ["Datum", E.Datum], ["Dauer", `${E.Dauer_sek} s (${clock(+E.Dauer_sek)} min)`], ["Kcal / Watt", `${E.Kcal} / ${E.Watt}`], ["MaxHF", E.MaxHF || "–"],
  ["RR nach Training", E.RR_training || "–"], ["Distanz, Trittfrequenz", `${E.Distanz_km} km, ${E.Kadenz_rpm} rpm`],
  ["Watt_Max, Max_kmh", `${E.Watt_Max} W, ${E.Max_kmh} km/h`], ["Temperatur_C", E.Temperatur_C || "–"], ["Kommentar", E.Kommentar || "–"],
].map(([label, value]) => `<tr><td>${label}</td><td style="white-space: normal">${value}</td></tr>`).join("") +
  (D.unrecorded_entry ? `<tr><td>Nicht aufgezeichnet</td><td style="white-space: normal">${D.unrecorded_entry.Nr ? `Nr. ${D.unrecorded_entry.Nr}, eigene Zeile` : "noch nicht eingetragen"}: ` +
    `${D.unrecorded_entry.Dauer_sek} s, ${D.unrecorded_entry.Kcal} kcal / ${D.unrecorded_entry.Watt || "–"} W (aus kcal geschätzt), MaxHF ${D.unrecorded_entry.MaxHF || "–"}</td></tr>` : "");

document.getElementById("sections").innerHTML = "<tr><th>Nr.</th><th>ab</th><th>Dauer</th><th>Vorgabe</th><th>Ø Ist</th><th>Spitze</th><th>rpm</th><th>Puls</th></tr>" +
  D.sections.map((s) => row([s.nr, clock(s.start), clock(s.seconds), `${n(s.target)} W`, `${n(s.power)} W`, `${n(s.power_max)} W`, n(s.cadence), n(s.pulse)], s.work ? "work" : "")).join("");
document.getElementById("levels").innerHTML = "<tr><th>Vorgabe</th><th>Zeit</th><th>Ø Ist</th><th>Ø Puls</th></tr>" +
  D.levels.map((level) => row([`${n(level.target)} W`, clock(level.seconds), `${n(level.power)} W`, level.pulse === null ? "–" : `${n(level.pulse)} bpm`])).join("");
document.getElementById("runs-card").hidden = D.runs.length < 2 && !U;
document.getElementById("runs").innerHTML = "<tr><th>Start</th><th>Dauer</th><th>Ø Leistung</th><th>Arbeit</th><th>kcal</th><th>Puls Ø / max</th></tr>" +
  (U?.before ? row(["Nicht aufgezeichnet", clock(U.seconds), `${n(U.power)} W`, `${n(U.kj)} kJ`, n(U.kcal), `– / ${n(U.pulse)}`]) : "") +
  D.runs.map((run) => row([`${run.start} Uhr`, clock(run.seconds), `${n(run.power)} W`, `${n(run.kj)} kJ`, n(run.kcal), `${n(run.pulse)} / ${n(run.pulse_max)}`])).join("") +
  (U && !U.before ? row(["Nicht aufgezeichnet", clock(U.seconds), `${n(U.power)} W`, `${n(U.kj)} kJ`, n(U.kcal), `– / ${n(U.pulse)}`]) : "") +
  row(["Zusammen", clock(D.seconds + (U ? U.seconds : 0)), `${n(U ? (D.kj + U.kj) * 1000 / (D.seconds + U.seconds) : D.power)} W`, `${n(D.kj + (U ? U.kj : 0))} kJ`, n(D.kcal + (U ? U.kcal : 0)),
       `– / ${n(Math.max(D.pulse_max ?? 0, U?.pulse ?? 0) || null)}`], "total");

function draw() {
  const ink = css("--ink-2"), s1 = css("--series-1"), s2 = css("--series-2"), surface = css("--surface"), strong = css("--ink");
  const axis = { gridcolor: css("--grid"), linecolor: css("--axis"), zeroline: false, tickfont: { color: css("--muted"), size: 12 } };
  const title = (text) => ({ text, font: { color: ink, size: 13 } });
  const minutes = { ...axis, title: title("Gefahrene Zeit (min)"), showgrid: false, range: [0, D.seconds / 60], hoverformat: ".1f" };
  // Where one log ends and the next begins, with the length of the gap between them.
  const marks = { shapes: breaks.map((run) => ({ type: "line", x0: run.offset / 60, x1: run.offset / 60, yref: "paper", y0: 0, y1: 1, line: { color: strong, width: 1, dash: "dash" } })),
                  annotations: breaks.map((run) => ({ x: run.offset / 60, yref: "paper", y: 1, yanchor: "bottom", text: `Lücke ${clock(run.pause)} min`, showarrow: false, font: { color: ink, size: 12 } })) };
  const base = { margin: { l: 52, r: 16, t: 24, b: 44 }, paper_bgcolor: "rgba(0,0,0,0)", plot_bgcolor: "rgba(0,0,0,0)",
                 font: { family: getComputedStyle(document.body).fontFamily, color: ink }, hovermode: "x unified",
                 hoverlabel: { bgcolor: surface, bordercolor: css("--axis"), font: { color: strong } },
                 legend: { orientation: "h", x: 0, y: -0.24, font: { color: ink } }, xaxis: minutes, ...marks };
  const config = { displayModeBar: false, responsive: true };
  Plotly.react("power", [
    { name: "Ist", x: D.series.t, y: D.series.power, mode: "lines", connectgaps: false, line: { color: s1, width: 2 }, hovertemplate: "%{y:.0f} W<extra>Ist</extra>" },
    { name: "Vorgabe", x: D.series.t, y: D.series.target, mode: "lines", connectgaps: false, line: { color: s2, width: 2, shape: "hv" }, hovertemplate: "%{y:.0f} W<extra>Vorgabe</extra>" },
  ], { ...base, margin: { ...base.margin, b: 70 }, yaxis: { ...axis, title: title("Leistung (W)"), rangemode: "tozero" } }, config);
  // One bar per section, placed where and as wide as the section lies in time.
  const mid = D.sections.map((s) => (s.start + s.seconds / 2) / 60), width = D.sections.map((s) => Math.max(s.seconds / 60 - 0.06, 0.05));
  Plotly.react("bars", [
    { name: "Ø Ist", type: "bar", x: mid, y: D.sections.map((s) => s.power), width, marker: { color: s1 },
      customdata: D.sections.map((s) => [s.nr, s.target]), hovertemplate: "Abschnitt %{customdata[0]}: %{y:.0f} W (Vorgabe %{customdata[1]} W)<extra></extra>" },
    { name: "Vorgabe", x: D.sections.flatMap((s) => [s.start / 60, (s.start + s.seconds) / 60, null]), y: D.sections.flatMap((s) => [s.target, s.target, null]),
      mode: "lines", connectgaps: false, line: { color: s2, width: 2 }, hoverinfo: "skip" },
    { name: "Spitze", x: mid, y: D.sections.map((s) => s.power_max), mode: "markers", marker: { color: surface, size: 8, line: { color: s1, width: 2 } },
      hovertemplate: "Spitze %{y:.0f} W<extra></extra>" },
  ], { ...base, hovermode: "closest", margin: { ...base.margin, b: 70 }, yaxis: { ...axis, title: title("Leistung (W)"), rangemode: "tozero" } }, config);
  // roma rides: the elevation profile (altitude over distance, speed on the right axis) and resistance with cadence
  document.getElementById("elevation-card").hidden = !D.profile.length;
  if (D.profile.length) {
    Plotly.react("elevation", [
      { name: "Höhe", x: D.profile.map((r) => r[0]), y: D.profile.map((r) => r[1]), customdata: D.profile.map((r) => [clock(r[2] * 60), r[5], r[4]]), mode: "lines",
        line: { color: strong, width: 2 }, fill: "tozeroy", fillcolor: "rgba(47,111,191,0.18)",
        hovertemplate: "%{customdata[0]} · %{y:.0f} m · Steigung %{customdata[1]:+.1f} %<extra>Höhe</extra>" },
      { name: "Tempo", x: D.profile.map((r) => r[0]), y: D.profile.map((r) => r[3]), yaxis: "y2", mode: "lines", line: { color: s2, width: 2 },
        hovertemplate: "%{y:.1f} km/h<extra>Tempo</extra>" },
    ], { ...base, hovermode: "x unified", showlegend: true, margin: { ...base.margin, b: 70, r: 56 },
         legend: { orientation: "h", x: 0, y: -0.24, font: { color: ink } },
         yaxis: { ...axis, title: title("Höhe (m ü. NN)"), range: [Math.min(...D.profile.map((r) => r[1])) - 3, Math.max(...D.profile.map((r) => r[1])) + 3] },
         yaxis2: { overlaying: "y", side: "right", showgrid: false, zeroline: false, title: title("Tempo (km/h)"), rangemode: "tozero",
                   tickfont: { color: s2, size: 12 }, titlefont: { color: s2 } },
         xaxis: { ...axis, title: title("Distanz (km)"), range: [0, D.profile.at(-1)[0]], showgrid: false, hoverformat: ".2f" } }, config);
  }
  Plotly.react("resistance", [
    ...(D.series.watch ? [{ name: "Puls Zepp-Uhr", x: D.series.t, y: D.series.watch, mode: "lines", connectgaps: false, line: { color: css("--step-1"), width: 2 }, hovertemplate: "%{y:.0f} bpm<extra>Zepp-Uhr</extra>" }] : []),
    { name: D.series.watch ? "Puls AX 4000" : "Puls", x: D.series.t, y: D.series.pulse, mode: "lines", connectgaps: false, line: { color: css("--step-4"), width: 2 }, hovertemplate: "%{y:.0f} bpm<extra>Puls</extra>" },
    { name: "Trittfrequenz", x: D.series.t, y: D.series.cadence, yaxis: "y2", mode: "lines", connectgaps: false, line: { color: s1, width: 2 }, hovertemplate: "%{y:.0f} rpm<extra>Trittfrequenz</extra>" },
  ], { ...base, margin: { ...base.margin, b: 70, r: 56 }, yaxis: { ...axis, title: title("Puls (bpm)"), tickfont: { color: css("--step-4"), size: 12 } },
       yaxis2: { overlaying: "y", side: "right", showgrid: false, zeroline: false, title: title("Trittfrequenz (rpm)"), tickfont: { color: s1, size: 12 } },
       xaxis: { ...axis, title: title("Gefahrene Zeit (min)"), range: [0, D.seconds / 60], showgrid: false, hoverformat: ".1f" } }, config);
  // the resistance level over time with the cadence; the game pages' logs and old logs have none
  const levelled = D.series.resistance.some((level) => level > 0);
  document.getElementById("level-card").hidden = !levelled;
  if (levelled) Plotly.react("level", [
    { name: "Stufe", x: D.series.t, y: D.series.resistance, mode: "lines", connectgaps: false, line: { color: s2, width: 2, shape: "hv" }, hovertemplate: "%{y:.0f}. Stufe<extra>Stufe</extra>" },
    { name: "Trittfrequenz", x: D.series.t, y: D.series.cadence, yaxis: "y2", mode: "lines", connectgaps: false, line: { color: s1, width: 2 }, hovertemplate: "%{y:.0f} rpm<extra>Trittfrequenz</extra>" },
  ], { ...base, margin: { ...base.margin, b: 70, r: 56 }, yaxis: { ...axis, title: title("Stufe"), rangemode: "tozero", tickfont: { color: s2, size: 12 } },
       yaxis2: { overlaying: "y", side: "right", showgrid: false, zeroline: false, title: title("Trittfrequenz (rpm)"), tickfont: { color: s1, size: 12 }, rangemode: "tozero" },
       xaxis: { ...axis, title: title("Gefahrene Zeit (min)"), range: [0, D.seconds / 60], showgrid: false, hoverformat: ".1f" } }, config);
  // the FTP as a dashed line across the power curve; the intensity steps coloured as in the calendar
  const ftp = { shapes: [{ type: "line", xref: "paper", x0: 0, x1: 1, y0: D.ftp, y1: D.ftp, line: { color: s2, width: 2, dash: "dash" } }],
                annotations: [{ xref: "paper", x: 1, xanchor: "left", y: D.ftp, text: ` FTP ${n(D.ftp)} W`, showarrow: false, font: { color: ink, size: 12 } }] };
  const ticks = [1, 5, 30, 60, 300, 1200, 3600].filter((seconds) => seconds <= (D.curve.at(-1)?.seconds ?? 0));
  Plotly.react("curve", [
    { x: D.curve.map((point) => point.seconds), y: D.curve.map((point) => point.power), mode: "lines+markers", line: { color: s1, width: 2 }, marker: { color: s1, size: 6 },
      customdata: D.curve.map((point) => span(point.seconds)), hovertemplate: "%{customdata}: %{y:.0f} W<extra></extra>" },
  ], { ...base, ...ftp, margin: { ...base.margin, r: 84 }, hovermode: "closest", showlegend: false, yaxis: { ...axis, title: title("Leistung (W)") },
       xaxis: { ...axis, type: "log", title: title("Dauer"), showgrid: false, tickvals: ticks, ticktext: ticks.map(span) } }, config);
  const edges = __STEPS__, last = edges.length;
  const names = D.zones.map((_, index) => index === 0 ? `unter ${n(edges[0] * 100)} %` : index === last ? `ab ${n(edges[last - 1] * 100)} %` : `${n(edges[index - 1] * 100)}–${n(edges[index] * 100)} %`);
  Plotly.react("zones", [
    { type: "bar", x: names, y: D.zones.map((seconds) => seconds / 60), marker: { color: D.zones.map((_, index) => css(`--step-${index + 1}`)) },
      text: D.zones.map((seconds) => clock(seconds)), textposition: "outside", textfont: { color: ink, size: 12 }, cliponaxis: false,
      customdata: D.zones.map((seconds) => [clock(seconds), n(seconds / D.seconds * 100)]), hovertemplate: "%{x}: %{customdata[0]} min (%{customdata[1]} % der Fahrt)<extra></extra>" },
  ], { ...base, shapes: [], annotations: [], hovermode: "closest", showlegend: false, yaxis: { ...axis, title: title("Zeit (min)"), rangemode: "tozero" },   // no gap marker: the x axis is not time
       xaxis: { ...axis, title: title("Anteil der FTP"), showgrid: false, type: "category", automargin: true } }, config);
}
draw();
addEventListener("load", () => document.querySelectorAll(".plot").forEach((plot) => Plotly.Plots.resize(plot)));
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", draw);
</script>
</body>
</html>
"""


def main():
    parser = argparse.ArgumentParser(description="Report on a ride recorded by ergometer.py and file it in the training log.")
    parser.add_argument("logs", nargs="*", help="log files, joined as one ride (default: the newest in logs/)")
    parser.add_argument("--temperature", type=float, help="room temperature in °C, for logs that did not record it")
    parser.add_argument("--betablocker", action="store_true", help="the rider takes a beta blocker: the pulse is not judged")
    parser.add_argument("--training", action="store_true", help=f"also file the ride in {TRAINING / 'training_log.csv'}")
    parser.add_argument("--rr", help="blood pressure after the ride, SYS/DIA/PULS, for the training log")
    parser.add_argument("--note", help=f"comment for the training log (default for a new row: {DEFAULT_NOTE!r}); replaces the comment of a ride that is already filed")
    parser.add_argument("--unrecorded", metavar="MIN/KCAL[/HF]", help="a part ridden after the logs without recording, from the display; "
                        "shown on the page and, with --training, filed as a row of its own")
    parser.add_argument("--unrecorded-before", action="store_true", help="the --unrecorded part was ridden before the logs, not after")
    parser.add_argument("--target", type=float, help="a target power in watts for the stretches of the logs that had none (a free ride)")
    parser.add_argument("--trim-idle", action="store_true", help="drop the standing before the first and after the last pedal stroke of each log")
    parser.add_argument("--zepp", metavar="FIT", help="a .fit of a watch (Zepp export): its pulse as a second curve in the pulse chart, and the highest pulse is taken from it; run with uv run --with fitparse")
    parser.add_argument("--assessment-en", action="append", default=[], help="the assessment paragraphs for the English page (--lang en)")
    parser.add_argument("--assessment-it", action="append", default=[], help="the assessment paragraphs for the Italian page (--lang it)")
    parser.add_argument("--lang", choices=["de", "en", "it"], default="de", help="en or it: also write the page in English (ride-<start>.html) or Italian (giro-<start>.html) next to the German one")
    parser.add_argument("--assessment", action="append", default=[], help="a paragraph of assessment for the page, in words; repeat for more paragraphs")
    args = parser.parse_args()

    logs = Path(__file__).with_name("logs")
    paths = [Path(log) for log in args.logs] or [max(logs.glob("log-*.csv"), key=lambda p: p.stat().st_mtime)]
    result = analyse(paths, args.temperature, args.betablocker, args.trim_idle, args.target,
                     read_watch(Path(args.zepp)) if args.zepp else None)
    result["assessment"] = args.assessment
    entry = training_row(result) | {"Kommentar": args.note or DEFAULT_NOTE, "RR_training": args.rr or ""}
    result["entry"], result["entry_new"] = file_in_training(entry, args.rr, args.note) if args.training else (entry, False)
    result["unrecorded"] = result["unrecorded_entry"] = None
    if args.unrecorded:
        minutes, kcal, *pulse = (float(value) for value in args.unrecorded.split("/"))
        kj = kcal * 4.185 * EFFICIENCY  # the work at the pedals, estimated from the display's calories as in the training log
        part = result["unrecorded"] = {"seconds": minutes * 60, "kcal": kcal, "kj": kj, "power": kj * 1000 / (minutes * 60),
                                         "pulse": pulse[0] if pulse else None, "before": args.unrecorded_before}
        note = f"{minutes:.0f} min {'vor' if args.unrecorded_before else 'nach'} Nr. {result['entry'].get('Nr')} angehängt, nicht aufgezeichnet, Werte vom Display, ohne Kinomap"
        result["unrecorded_entry"] = file_unrecorded(result["date"], part, note)[0] if args.training else {
            "Dauer_sek": f"{part['seconds']:.0f}", "Kcal": f"{kcal:.0f}", "Watt": f"{part['power']:.0f}", "MaxHF": f"{part['pulse']:.0f}" if part["pulse"] else ""}

    first = read_log(paths[0])[0]["time"]
    date = f"{first[8:10]}.{first[5:7]}.{first[:4]}, {first[11:16]} Uhr"
    # lauf-<yy-mm-dd-hh-mm-ss>.html from the start of the ride, as the calendar expects, also for a roma-ride-*.csv
    out = paths[0].with_name(paths[0].stem.replace("log-", "lauf-") + ".html" if paths[0].stem.startswith("log-") else
                             f"lauf-{first[2:4]}-{first[5:7]}-{first[8:10]}-{first[11:13]}-{first[14:16]}-{first[17:19]}.html")
    def render(page, data, when):
        return (page.replace("__DATE__", when).replace("__SMOOTH__", str(SMOOTH_SECONDS)).replace("__CADENCE__", str(CADENCE_SECONDS)).replace("__OVERSHOOT__", str(OVERSHOOT))
                .replace("__FTP__", f"{FTP:g}").replace("__STEPS__", json.dumps(STEPS)).replace("__EFFICIENCY__", f"{EFFICIENCY * 100:.0f}").replace("__DATA__", json.dumps(data)))

    out.write_text(render(PAGE, result, date))

    if args.lang != "de":
        prefix, words = {"en": ("ride", args.assessment_en), "it": ("giro", args.assessment_it)}[args.lang]
        data = {**result, "assessment": words or result["assessment"]}
        target_page = out.with_name(out.name.replace("lauf-", prefix + "-", 1))
        target_page.write_text(render(translate(PAGE, args.lang), data, date.replace(" Uhr", "")))
        print(f"{args.lang} page: {target_page}")

    for run in result["runs"]:
        print(f"{run['file']}  {run['seconds']:5.0f} s  {run['power']:4.0f} W  {run['kj']:4.0f} kJ  pulse max {run['pulse_max'] or 0:.0f}")
    print(f"together  {result['seconds']:5.0f} s  {result['power']:4.0f} W  {result['kj']:4.0f} kJ  {result['kcal']:.0f} kcal  "
          f"max {result['power_max']:.0f} W  {result['cadence']:.0f} rpm  {result['distance']:.2f} km  pulse max {result['pulse_max'] or 0:.0f}")
    hard = [part for part in result["sections"] if part["work"]]
    print(f"{len(result['sections'])} sections, {len(hard)} hard" + (f", mean {mean(p['power'] for p in hard):.0f} W" if hard else ""))
    if args.training:
        print(f"training log: Nr {result['entry'].get('Nr')} " + ("added" if result["entry_new"] else "was already there, nothing added"))
        if result["unrecorded_entry"]:
            print(f"training log: unrecorded part is Nr {result['unrecorded_entry'].get('Nr')}")
    else:
        print("training log: not filed (pass --training)")
    print(out)


if __name__ == "__main__":
    main()
