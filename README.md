# ADR change monitor

> **Replaced by [ADR monitor](https://github.com/TecnicaRuc/adr-monitor)** (December 2026), which does what this monitor and the ADR play monitor did, in one process. This repository is kept for reference; install `adr-monitor` instead.

A read-only "what changed" monitor for the ADR 4 radio-automation database: *what changed in
ADR, and who did it*. ADR's own "Histórico Global" screen can't answer that, because its source
table (`Log.DB`) is dead: nothing writes to it. ADR doesn't record *when* anything was edited
either, so this monitor compares ADR's tables (the alignments every minute, the rest every 5
minutes) and records each change, dated by when it saw it, with who did it. It only reads ADR's files; it never writes to them.

(The files' "last modified" times can't be used for this on their own: ADR keeps its tables
open, and Windows only updates that time when a file is closed. `Jingles.DB` says it was last
modified days ago while ADR stamps it at every jingle.)

What it reports, from every table in ADR's `DATA` folder (30 of them):

- **Programming**: alignments programmed, removed or changed, with their items and who did it
  (Alinhamentos, Linha Alinhamento and Playlist record the user).
- **Logins and logouts**, from `Historico Utilizadores.DB`, at their exact times.
- **Files ADR couldn't play**, from its failed-files list (`Ficheiros com Erros.DB`), at their
  exact times. When ADR fails file after file (e.g. it can't reach its music folder), the
  burst is one line with the files that failed most.
- **Switches between automatic and manual mode** (`Automatico` in `Config.DB`), within a
  minute: when someone took over, and when ADR went back to running itself.
- **Whether each slot actually aired**: replays, programs and the hourly ad breaks. ADR stamps
  a play time only on music and jingles, so for every slot on air the monitor reads the
  last-access time of its MP3s on the playout PC (`\\10.0.0.3\radio`, ADR's `C:\RADIO`) and
  gives it one line: played, couldn't play, skipped or didn't air (see below).
- **Everything else**: the music library, programs and replays (`Rm.DB`), jingles, spots and
  the ad grid, spot types, music styles, alignment types, news, hour signals, settings, users
  and their permissions. Library and spot
  edits record no user, so they name **who was logged in** at the time.

`Utilizador.DB`'s `Password` column is never read into the snapshots or logs.

The `LastDateTime` play stamp is ignored, so a track merely airing is never reported as an edit
(the [ADR play monitor](https://github.com/TecnicaRuc/adr-play-monitor) logs those).

ADR's tables are opened only with a plain byte reader (no BDE), so no `.LCK` or temp files are
ever created on `\\10.0.0.3`. Snapshots and the log stay on the PC running the monitor.

## Install (any Windows PC that can open `\\10.0.0.3\adr4\DATA`)

Logged on as the user that is normally logged on there, open **PowerShell** and run:

```powershell
iwr https://raw.githubusercontent.com/TecnicaRuc/adr-change-monitor/main/install.bat -OutFile $env:TEMP\adrchg_install.bat; & $env:TEMP\adrchg_install.bat
```

or, in **cmd** (Windows 10 and later):

```bat
curl -L -o %TEMP%\adrchg_install.bat https://raw.githubusercontent.com/TecnicaRuc/adr-change-monitor/main/install.bat && %TEMP%\adrchg_install.bat
```

(Or copy this repository to the PC and double-click `install.bat`.) It:

1. finds Python 3.8+, or installs Python from python.org for that user only;
2. copies the monitor to `C:\ADR_Change_Monitor`, checks that ADR's database can be read, and
   records the first snapshot (the baseline);
3. creates the Task Scheduler task **ADR Change Monitor**, which starts the monitor every 5
   minutes without a window. A copy that's already running makes the new one exit at once, so
   it just keeps one copy alive: after a restart or a crash it's back within 5 minutes of the
   user logging on.

Run `install.bat` again to update; `install.bat uninstall` removes the task and stops the
monitor (the logs stay).

Network use is light: the alignment tables and settings (about 650 KB) every minute, the
last-access time of the files of the slot on air (a few hundred bytes each) and the other tables
(about 4 MB) every 5 minutes, about 2 GB a day (the play monitor reads about 5 GB a day). The
4.5 MB failed-files list only grows, so only its header is checked until it does.
To change it, `set ADRCHG_EVERY=120` (seconds between alignment checks; the rest is 5 times
that) before running `install.bat`; `ADRCHG_DEST` and `ADRCHG_DATA` change the install folder
and ADR's data folder.

## Output

For other programs (the play monitor): **`slots\YYYY\MM\slots_YYYYMMDD.csv`**, one file per
day like the play monitor's, one row per file of each slot, written when the slot's verdict
is in. The columns don't change:

| Column | |
|---|---|
| `slot_time` | when the slot was due (`YYYY-MM-DD HH:MM:SS`) |
| `slot`, `alignment_id` | the alignment's name and id |
| `kind` | `program` or `ad_break` |
| `verdict` | `played`, `partly_played`, `failed`, `unclear`, `skipped`, `not_taken` |
| `taken_at`, `taken_exact` | when ADR took the slot; `no` = within a minute |
| `file`, `main_file` | the file; `yes` for replay/program/ad files (the ones the verdict is about) |
| `file_status` | `opened`, `opened_network`, `failed`, `not_opened`, `not_found` |
| `opened_at` | the file's last-access time when it changed during the slot |
| `network_user`, `network_pcs` | for `opened_network`: who had it open, and the other PCs on the share then |
| `failed_at` | its entry in ADR's failed-files list |
| `decided_at` | when the monitor gave the verdict |

For people:

`adr_changes\` next to the script (`C:\ADR_Change_Monitor\adr_changes\` by default):

- **`history.txt`: start here.** Everything in one file, oldest first, grouped by day:
  logins, logouts and every change, with who did it and when.
- `changes.log`: the full report of each change, with every changed field
- `monitor.log`: start, an hourly "alive" line, and read errors
- `events.jsonl`: what `history.txt` is built from (one event per line)
- `*.json`: the last snapshot of each table, and `seen.json` (their checksums)

```
---- Sunday 2026-12-13 --------------------------------------------------
01:06:04            Departamento Tecnico     programmed "A_DISCO_AZUL 36" for Tue 2027-04-13 15:00 (58:55)
                        0:05  00 - VOZ_RUC_REPOSICAO_DE_PROGRAMA.MP3
                       58:50  REPLAY - DISCO_AZUL_SEX_09JAN_2020_15H.MP3
01:06:13            Departamento Tecnico     logged out (after 14h31)
01:44:52            Server                   changed items in "Pub das 02:00:00" (2:04): 3 items in, 3 items out
                    +     0:32  JE_018 - UNICORNIO.MP3
                    -     0:38  JE_014 - ROUBAR_EMISSAO.MP3
14:18:02            Joana                    logged in to Gestão
14:15-14:20         Joana?                   Música: changed "Artist - Song": Estilo: Pop -> Rock
```

Slots on air get one line each, when they're over (or as soon as all their replay and ad files
have been opened):

```
00:00:00            ADR                      played "Pub das 00:00:00": opened 00:00:00
                    opened 00:00:00  R_212 - 40ANS_RDP.MP3
10:03:46            ADR                      played "A_ORIGAMI 1" (10:00 slot): opened 10:03:46
                    opened 10:03:46  00 - VOZ_RUC_REPOSICAO_DE_PROGRAMA.MP3
                    opened 10:03:51  REPLAY - ORIGAMI_TER_01MAI_2012_17H.MP3
12:01               ADR                      skipped "A_ORIGAMI 2" (12:00 slot)? taken at about 12:01, but none of its files was opened
14:00               ADR                      didn't air "A_ORIGAMI 3" (14:00 slot): never taken, no file opened
```

- **played**: every replay, program or ad file of the slot (in `AUTO_E_REPLAYS`, `RMS`,
  `SPOTS`) was opened; for a slot of only jingles, every file. `played part of` lists the ones
  that weren't.
- **couldn't play**: one of its files is in ADR's failed-files list.
- **skipped?**: ADR took the slot (its playlist row went, or the ad break's start time was
  set), but opened none of its files.
- **unclear**: its files were only seen opened from another PC (someone in ADR or Explorer on,
  say, Gestão). The on-air ADR opens its files on Emissão (10.0.0.3) itself, so that's not it
  playing; but a file's last-access time keeps only the latest open, so it may hide ADR
  opening the file just before.
- **didn't air**: ADR never took it, e.g. it was in manual mode.
- The times are the files' last-access times, which Windows sets when ADR opens a file. For a
  file of a few seconds that's in effect when it finished. A file that was open over the
  network at the time (it shows in the server's open files) is marked with the user and the
  PCs using the share then, e.g. `only over the network: RUC from Gestão (10.0.0.6)`. Every
  PC connects as RUC, so the PC is the useful part. 10.0.0.3 is Emissão (the on-air ADR, and
  the share), 10.0.0.6 Gestão, 10.0.0.162 the work PC (`PC_NAMES` in the script); the CSV
  keeps the plain addresses.
- Only slots seen in the playlist before they aired are checked: a slot that aired while the
  monitor wasn't running gets no line.

- An alignment change's time is when the monitor saw it, within a minute. Library, jingle,
  spot and settings changes are checked every 5 minutes, so they show the window they
  happened in, e.g. `14:15-14:20`; so do changes made while the monitor wasn't running.
  Logins and logouts have ADR's own exact times.
- A name is who ADR recorded (alignments record who added each item). A name with `?` means
  ADR didn't record who made the edit, and that is who was logged in at the time.
  `(nobody logged in)` usually means ADR itself; `ADR` marks it clearing an alignment that
  already aired (its `ApagaAlinhamento` setting).
- A new `history.txt` starts with the last 90 days of logins, logouts and failed files from
  ADR's own records; changes are tracked from that day on. Earlier changes can't be recovered:
  ADR doesn't keep them.
- ADR leaves many sessions without a logout (crashes). One of those counts as ended at that
  user's next login, and after 24 hours at most.
- Notepad doesn't lock `history.txt`; if it's open in a program that does (Excel, Word), it's
  written again after the next change.

To compare everything with the last snapshot right now, without changing anything:

```
python C:\ADR_Change_Monitor\adr_change_monitor.py --dry-run
```

| Flag          | Meaning                                                              |
|---------------|----------------------------------------------------------------------|
| `run`         | keep watching (what the scheduled task runs); without it: one check  |
| `--interval`  | seconds between alignment checks with `run` (default 60; the rest: 5x) |
| `--baseline`  | record a snapshot without diffing                                    |
| `--dry-run`   | compare every table with its snapshot, report, change nothing        |
| `--media DIR` | ADR's MP3 folders (default: `settings.json`, else `\\10.0.0.3\radio`) |
| `--data DIR`  | ADR's data folder (default: `settings.json`, else `\\10.0.0.3\adr4\DATA`) |
| `--state DIR` | snapshot and log folder (default: `settings.json`, else `adr_changes\` next to the script) |
