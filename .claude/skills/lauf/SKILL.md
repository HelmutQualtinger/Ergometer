---
name: lauf
description: >
  Report on a ride recorded by the ergometer program and file it in the training log: an
  HTML page with charts (power against target, pulse and cadence together with a separate axis each, mean power per section),
  worked-out remarks and the training-log entry, plus the row in ~/training/training_log.csv.
  Use this whenever the user wants the last ride (or named logs) visualised, summarised,
  judged or stored - "visualisiere den letzten Lauf", "lege in Training ab", "trag den Lauf
  ein", "Zusammenfassung des Laufs", "wie war die Fahrt", "mach einen Eintrag aus dem Log" -
  also when they only give a blood pressure reading right after riding, and for "analyse the
  last run, update the calendar and the training log, push both repos" or "analyse the last
  40 minute run from today in detail, bldr 127/78/90" (bldr = blood pressure). Not for step tests
  that should be rated against reference data; that is the stufentest skill.
---

# Lauf

`lauf.py` in the repo root does all of it deterministically: it reads the log(s), builds the
page and, with `--training`, writes the training-log row. Your part is to pick the right logs,
pass what the logs cannot know, look at the output, and tell the user what the ride was like.
Do not edit the generated HTML or patch `training_log.csv` by hand; if something is wrong,
fix the script.

## Which logs

Without arguments the script takes the newest `logs/log-*.csv`. Look before you run it:

```bash
ls -lt logs/log-*.csv | head -5
```

A ride can be split over several logs when the recording was stopped and restarted (a slip
on the phone, a changed profile). Logs that start within a few minutes of the previous one
ending and continue the same kind of session belong together; pass them in order and they
become one ride. A 30-second log with no pedalling is a trial run, not a ride - leave it out.
If it is unclear whether two logs are one ride, ask.

## What to pass

- `--training`: file the ride in `~/training/training_log.csv`. Pass it when the user asks to
  store, log or "ablegen"; leave it out when they only want to see the ride. The script will
  not add a ride twice - it recognises one that is already there and says so. Run again with
  `--rr`, it adds a blood pressure the user gives later to that row, if the row has none.
- `--note "..."`: the comment in the training log. Say what the session was, in the user's
  style: the profile and its structure, e.g. `HIIT 12x(30:30) 230W/80W, Vorgabe hiit-20, ohne Kinomap`.
  The targets in the log (printed section counts, the page's section table) tell you which
  profile it was; keep "ohne Kinomap" so these rides can be told apart from Kinomap ones.
- `--rr SYS/DIA/PULS`: blood pressure after the ride, only if the user gave one. Never invent it.
- `--unrecorded MIN/KCAL[/HF]`: a part the user rode after the log without recording (a crashed or
  closed program, a ride after a phone call), with the figures they read off the display. The page
  shows it beside the recorded ride; with `--training` it becomes a row of its own (the script adds
  it only once, and the watt in that row is estimated from the calories), and the calendar links
  that row to the same page. Never estimate these figures yourself.
  With `--unrecorded-before` the part counts as ridden before the logs (the recording was started late). The
  ergometer's own counters in the first row of the log (`elapsed`, `energy`, `distance`) are exactly
  that part, so they may be taken from there: `--unrecorded <elapsed/60>/<energy> --unrecorded-before`.
- `--assessment "..."`: a paragraph for the page's "Bewertung" card, in German; repeat the option for
  more paragraphs. Pass it when the user asks for an assessment: how the ride went against the profile,
  what the pulse and cadence did over the hard sections, how it sits in the recent days of training,
  and how the user said it felt. Without it the card is hidden.
- `--betablocker`: pass it for a rider on a beta blocker (see memory); the page then does not
  read anything into the pulse.
- `--temperature X`: only for logs without a `room temperature` column (recorded before the
  program logged it). If the ride ended minutes ago, read the sensor (field `roomtemp`) and
  subtract the 2 degrees the program also subtracts (`MQTT_OFFSET`); otherwise leave it out
  rather than log a temperature from another time. The broker's address is in the untracked
  `.env` and must stay out of anything that is committed:

```bash
set -a; . ./.env; set +a; mosquitto_sub -h "$MQTT_HOST" -p "$MQTT_PORT" -t "$MQTT_TOPIC" -C 1 -W 15
```

## Run

```bash
python3 lauf.py --training --betablocker --note "HIIT 12x(30:30) 230W/80W, Vorgabe hiit-20, ohne Kinomap"
python3 lauf.py logs/log-26-10-08-12-14-59.csv logs/log-26-10-08-12-28-19.csv --rr 126/83/87 --training --note "..."
open logs/lauf-<timestamp>.html
```

The page is written next to the first log and needs no server. With `--training` the script
also regenerates `~/training/training.pdf` (about 10 seconds).

## Detailed analysis

When the user asks for a detailed analysis, compare each section with the last ride of the same
profile (grep the note in `training_log.csv` for the `Vorgabe` name, then its log): mean power,
cadence in the first and second half, pulse at start, end and maximum, room temperature. Put
what stands out into `--assessment` paragraphs. A short peak in the first seconds with a high
`resistance` is the bike's leftover level before the first write, not a real effort - say so
when it sets `Watt_Max`. The same goes for a spike of a fraction of a second at a section change,
where a high level meets a rising cadence. When the cadence reads 0 for a few seconds inside a
log, the controller drives the level up (to 20 or more) and the rider restarts against it; report
the pause and that artefact, not a hard effort. When the user names a duration ("the 40 minute
run"), pick the log of that length and mention short logs right before or after it (a false start,
a stop) without joining them. If no log of today has that length (a typo, "4 minute" for a
24-minute log), ask which log is meant instead of guessing. For a manual ride, compare with the planned day in the latest
`~/training/trainingsplan_*.md` and with recent rides of the same kind at similar power. If no earlier ride of that `Vorgabe` has a log, compare
with the nearest similar entry in `training_log.csv` (same structure, e.g. `HIT 10x(30:60)`) from its
row alone, and say that only the row was available. Check the training log for another session on
the same day (often a Kinomap ride) and mention it in the assessment and the note.

## Calendar and push

After a ride is filed (or a row changed with `--rr`/`--note`), refresh the calendar:

```bash
python3 kalender.py
```

When the user asks to commit or push, commit only these paths, never the rest of `logs/`
(recordings with heart rate, zips) and never unrelated working-tree changes:

```bash
git add logs/index.html logs/pages.json logs/lauf-<timestamp>.html
git commit -m "Add the ride of <d Month> and refresh the training calendar" && git push
cd ~/training && git add training_log.csv training.pdf
git commit -m "Add ergometer ride of <d Month> (Nr <n>)" && git push
```

Later corrections use messages like "Add the blood pressure of the ride of 3 November" /
"Blood pressure after the ride of 3 November (Nr 168)".

## Report

Answer in the user's language and lead with what was done: page opened, entry number (or that
it was already logged). Then the ride in a few lines - duration, mean power, work and kcal,
the hard sections against their target, anything the remarks on the page flag (late or
overshooting sections, a peak that is only a spike, a pulse sensor that dropped out).

Two things the numbers do not show, so do not claim them: whether the user stopped pedalling
in a gap between logs, and how hard the ride felt. The user's goal is to hold about 200 W
with a sustainable amount of training (see memory) - describe the ride, do not push for more.

The log entry is the user's record. Mention what is missing from it (no blood pressure given,
no temperature) instead of filling gaps with guesses. Nothing is committed in either repo
unless the user asks.
