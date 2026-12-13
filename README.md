# ADR change monitor

A read-only "what changed" monitor for the ADR 4 radio-automation database: *what changed in
ADR, and who did it*. ADR's own "Histórico Global" screen can't answer that, because its source
table (`Log.DB`) is dead: nothing writes to it. Every 15 minutes this monitor compares ADR's
tables to the previous run and appends what changed to a log. It only reads ADR's files; it
never writes to them.

What it reports:

- **Rows added / removed / changed** in Alinhamentos, Linha Alinhamento, Playlist, Musica1,
  Jingles, Spots, GSpots and Config, with the exact fields that changed.
- **Who did it**, directly, for the scheduling tables (Alinhamentos, Linha Alinhamento and
  Playlist carry a `Utilizador` column).
- **Logins and logouts**, from `Historico Utilizadores.DB` (a live session log: who, when in,
  when out, which program).
- For library and spot edits (no user column), **who was logged in during the window**, so the
  change can be attributed by correlation.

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
3. creates the Task Scheduler task **ADR Change Monitor**, which runs the monitor every 15
   minutes without a window whenever that user is logged on, so it's back after a restart.

Run `install.bat` again to update; `install.bat uninstall` removes the task (the log stays).

A shorter interval sharpens the "who was logged in" attribution for library and spot edits; a
longer one keeps the log lighter. To change it, `set ADRCHG_EVERY=30` before running
`install.bat` (`ADRCHG_DEST` and `ADRCHG_DATA` change the install folder and ADR's data folder).

## Output

`adr_changes\` next to the script (`C:\ADR_Change_Monitor\adr_changes\` by default):

- **`history.txt`: start here.** Everything in one file, oldest first, grouped by day: logins
  and logouts, each alignment when it goes on air (with its items and who programmed it), and
  every change, with who did it. It ends with **everything programmed from now on**, day by
  day, and flags two alignments programmed to start at the same time (`CLASH`). Rebuilt every
  run.
- `changes.log`: the full report of every run, with every changed field
- `events.jsonl`: what `history.txt` is built from (one event per line)
- `*.json`: the last snapshot of each table; deleting them makes the next run start a new
  baseline

```
---- Sunday 2026-12-13 --------------------------------------------------
01:46               Server                   changed items in "Pub das 02:00:00" (2:04): 3 items in, 3 items out
                    +     0:32  JE_018 - UNICORNIO.MP3
                    -     0:38  JE_014 - ROUBAR_EMISSAO.MP3
10:00:10            Departamento Tecnico     ON AIR "A_ORIGAMI 1" (52:56)
                        0:05  00 - VOZ_RUC_REPOSICAO_DE_PROGRAMA.MP3
                       52:51  REPLAY - ORIGAMI_TER_01MAI_2012_17H.MP3
14:18:02            Joana                    logged in to Gestão
14:15-14:30         Joana                    programmed "A_DISCO_AZUL 36" for Tue 2027-04-13 15:00 (58:55)
                        0:05  00 - VOZ_RUC_REPOSICAO_DE_PROGRAMA.MP3
                       58:50  REPLAY - DISCO_AZUL_SEX_09JAN_2020_15H.MP3
14:15-14:30         Joana?                   Música: changed "Artist - Song": Estilo: Pop -> Rock
```

- Logins, logouts and alignments going on air have exact times. ADR doesn't record when an
  edit was made, so edits show the 15-minute window they happened in.
- A name is who ADR recorded (alignments record who added each item). A name with `?` means
  ADR didn't record who made the edit, and that is who was logged in at the time.
  `(nobody logged in)` usually means ADR itself; `ADR` marks it clearing an alignment that
  already aired (its `ApagaAlinhamento` setting).
- A new `history.txt` starts with the last 90 days of logins and of the alignments ADR still
  has (it deletes most once they've aired); edits are tracked from that day on.
- ADR leaves many sessions without a logout (crashes). One of those counts as ended at that
  user's next login, and after 24 hours at most.
- Notepad doesn't lock `history.txt`; if it's open in a program that does (Excel, Word), the
  next run writes it.

To see what changed since the last run, without waiting for it and without updating the
snapshot:

```
python C:\ADR_Change_Monitor\adr_change_monitor.py --dry-run
```

| Flag          | Meaning                                                              |
|---------------|----------------------------------------------------------------------|
| `--baseline`  | record a snapshot without diffing                                    |
| `--dry-run`   | report changes but don't update the snapshot or the log              |
| `--data DIR`  | ADR's data folder (default: `settings.json`, else `\\10.0.0.3\adr4\DATA`) |
| `--state DIR` | snapshot and log folder (default: `settings.json`, else `adr_changes\` next to the script) |
