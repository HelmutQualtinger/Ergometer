---
name: donauinsel
description: >
  Report on a ride of the Donauinsel page (~/Donauinsel/index.html) or the Rome 3D page
  (~/roma/roma3d.html, Live-Ergometer) from the log file the page saved in ~/Downloads
  (donauinsel_log_*.csv, eur_log_*.csv, roma-ride-*.csv), and file it in the training log and the calendar:
  HTML page, row in ~/training/training_log.csv, refreshed calendar. Use this whenever the user
  says "analysiere den letzten Run am Ergometer / in Donauinsel / EUR / Rom", "analyse last
  donauinsel run", names a log in Downloads, or gives a blood pressure ("bldr 144/84/78") and how
  the ride felt after such a ride. Not for logs/log-*.csv written by ergometer.py (that is the
  lauf skill) and not for Kinomap or Rouvy exports.
---

# Donauinsel / EUR / Rom

`lauf.py` reads these formats as they are (`DONAU_COLUMNS` for donauinsel_log_*.csv and eur_log_*.csv, `ROMA_COLUMNS`);
only the file has to be fetched from Downloads first.

**The target power (Vorgabe) comes from the log.** The game pages write it into every row as the last column `vorgabe_w`
(the slider "Simulierte Leistung", also the pace of the other riders); `lauf.py` takes it as `target`. Use that value, never a
number from the conversation or the plan: when the two differ (the log said 160 W, the user spoke of 150 W) the log is the
ride, the plan is only the comparison. With a constant `vorgabe_w` the ride is split into 5-minute sections automatically
(a changed Vorgabe gives a new section), so the section chart, the tables and the target line fill themselves; `--target`
is needed only for logs without `vorgabe_w` (older Donauinsel logs, free rides).

## Steps

1. Find the newest file and copy it into `logs/` (untracked; it holds lat/lon and pulse, so
   never commit it):
   ```bash
   ls -lt ~/Downloads/donauinsel_log_*.csv ~/Downloads/roma-ride-*.csv | head -5
   cp ~/Downloads/<file> logs/
   ```
   Several files on one day: a short one (a few minutes, no real ride) is a test; ask if unsure.
   Check the training log's last rows (`tail -5 ~/training/training_log.csv`) so a file that is
   already filed is not added again (the script says "was already there").
2. Run the script once with everything the user gave:
   ```bash
   python3 lauf.py logs/<file> --training --betablocker --rr SYS/DIA/PULS \
     --note "Donauinsel (3D-Spiel), <how it felt>, ohne Kinomap" \
     --assessment "<paragraph>"
   ```
   - `--rr` only when given ("bldr 144/84/78"); the feeling goes into the note in plain words,
     never as a Borg number. `--betablocker` always (see memory).
   - The note names the page: `Donauinsel (3D-Spiel)`, `EUR (3D-Spiel)` or `Rom 3D Live-Ergometer`, plus
     the day, loop or route and, if the user rode against a target, that target.
   - The Vorgabe in the note is the log's `vorgabe_w`; name the plan's power separately ("Plan Grundlage 140–150 W, Vorgabe im Spiel 160 W").
   - `--target W` only for a log without `vorgabe_w`.
   - Write the assessment in German: duration, mean power against the Vorgabe of the log (difference in W and %), the power of the 5-minute sections against it and how long the first section took to come into the ±10 % band (`reached`), the peak and the section it fell in, pulse maximum against
     the abort limit 130, comparison with the day's plan (the plan's power is a second number next to the Vorgabe) in the latest
     `~/training/trainingsplan_*.md`, blood pressure against the target (systolic 120-140,
     diastolic 80-85). Run it **with** `--assessment` the first time: a second run with an
     empty or different one overwrites the page, and `--note` of a second run is ignored because
     the row exists.
3. `python3 kalender.py` refreshes the calendar.
4. `open logs/lauf-<start>.html`.
5. Commit and push only when asked, and only these paths:
   ```bash
   git add logs/index.html logs/pages.json logs/lauf-<start>.html
   git commit -m "Add the Donauinsel ride of <d Month> (Nr <n>) and refresh the calendar" && git push
   cd ~/training && git add training_log.csv training.pdf
   git commit -m "Add ergometer ride of <d Month> (Nr <n>)" && git push
   ```
   Then, if asked, open https://helmutqualtinger.github.io/Ergometer/logs/lauf-<start>.html once
   it is live.

## Things to know

- The page has one chart for pulse and cadence (pulse on the left axis, cadence on the right, each
  with its own range) instead of separate ones; a log with resistance levels (Roma, not Donauinsel/EUR/Manhattan)
  also gets a chart of level and cadence. `--lang en` / `--lang it`
  also write `ride-<start>.html` / `giro-<start>.html` next to the German page, with the assessment
  from `--assessment-en` / `--assessment-it` (without them the German text is used); pass all the
  assessments in the same run, a later run without them overwrites the page.

- The game's cadence assist above 95 rpm adds hidden extra grade; with a low speed at high
  power check the cadence before blaming the rider. Power drops to 0 when no ergometer data
  arrived for 3 s.
- Several rides on one day: mention the other sessions in the assessment.
- Report: entry number, duration, mean power, kcal, pulse maximum, what is missing (no blood
  pressure, no feeling). Do not claim how hard it felt beyond what the user said.
