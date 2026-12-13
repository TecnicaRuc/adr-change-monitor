# ADR change monitor

A read-only "what changed" monitor for the ADR radio-automation database. It runs
beside the playout monitor (on 10.0.0.10) and answers *what changed in ADR, and who
did it* — the audit ADR's own "Histórico Global" screen can't give, because its source
table (`Log.DB`) is dead (nothing writes to it).

Single file, no third-party packages: **`adr_changes.py`**.

## What it does

On each run it compares the ADR tables to the previous run and reports:

- **Rows ADDED / REMOVED / CHANGED** in: Alinhamentos, Linha Alinhamento, Playlist,
  Musica1, Jingles, Spots, GSpots, Config — with the exact fields that changed.
- **Who did it**, directly, for the scheduling tables (Alinhamentos / Linha Alinhamento
  / Playlist carry a `Utilizador` column).
- **Logins / logouts** from `Historico Utilizadores.DB` (a live login-session log:
  who, when in, when out, which program).
- For library/spots edits (no user column), it lists **who was logged in during the
  window**, so the change can be attributed by correlation.

The `LastDateTime` play-stamp is ignored, so a track merely airing is never reported as
an edit.

## Read-only guarantee

The ADR tables are opened only with `open(path, 'rb')` — a plain byte reader, **no BDE**,
so no `.LCK` or temp files are ever created on `\\10.0.0.3`. Every snapshot and the
change log are written to a **local** state folder (`~/.adr_change_state` by default),
never back to the station. Safe to point at the live server.

## Requirements

- Python 3 (same interpreter the playout monitor uses).
- Network **read** access to `\\10.0.0.3\adr4\DATA` (the share the playout monitor
  already reads). The data path is the `DATA_DIR` constant at the top of the script —
  edit it only if the path differs on this machine.

## First run (create the baseline)

```powershell
py "C:\Scripts\playout-monitor\adr_changes.py" --baseline
```

This records the starting snapshot without reporting anything. Every later run reports
the changes since the previous run.

## Scheduling (Windows Task Scheduler)

Run it every 15 minutes. Edit the path, then:

```powershell
$script = "C:\Scripts\playout-monitor\adr_changes.py"   # <-- the real path on this machine
schtasks /Create /TN "ADR Change Monitor" /SC MINUTE /MO 15 /RL LIMITED /F /TR "py `"$script`""
```

**Account note (important):** the task must run under an account that can reach
`\\10.0.0.3\adr4` — normally the same user/account the playout monitor runs as, **not
`SYSTEM`** (the machine account usually can't read that share). By default the command
above creates the task for the current user and runs it while that user is logged on.
To run it whether or not anyone is logged in, add that account's credentials:

```powershell
schtasks /Create /TN "ADR Change Monitor" /SC MINUTE /MO 15 /RL LIMITED /F `
  /RU "DOMAIN\user" /RP "password" /TR "py `"$script`""
```

Interval trade-off: a **shorter** interval sharpens the "who was logged in" attribution
for library/spots edits (fewer users overlap a short window); a **longer** one keeps the
log lighter. 15 minutes is a reasonable balance; hourly is fine if edits are infrequent.

## Reading the output

Each run prints its report and appends the same text to:

```
%USERPROFILE%\.adr_change_state\changes.log
```

(`C:\Users\<account>\.adr_change_state\` — on the account the task runs as.) The `.json`
files beside it are the snapshots; deleting them just forces the next run to re-baseline.

## Options

| Flag          | Meaning                                                        |
|---------------|---------------------------------------------------------------|
| `--baseline`  | record a snapshot without diffing (use once, on first run)    |
| `--dry-run`   | report changes but **don't** update the snapshot              |
| `--data DIR`  | override the ADR data dir (default: the `DATA_DIR` constant)  |
| `--state DIR` | override the local snapshot folder (default `~/.adr_change_state`) |
