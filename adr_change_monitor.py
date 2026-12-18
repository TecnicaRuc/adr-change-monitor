#!/usr/bin/env python3
"""
ADR "what changed" monitor — standalone, single file.

Self-contained (Python 3.8+, standard library only), so it can be copied to any PC
that can read ADR's DATA share. install.bat next to it sets it up to run in the
background, without a window, and to come back after a restart.

ADR's own per-action event log (`Log.DB`, the "Histórico Global" screen's source) is
dead — nothing writes to it, so it is always empty. This reconstructs the
"what changed, and who did it" audit from the data that IS live, entirely by READING
the Paradox tables (never writing to them):

  1. State diff   -- checksums the tables' files (alignments every minute, the rest
                     every 5 minutes); for each that changed,
                     compares it with its last snapshot, reporting rows ADDED / REMOVED /
                     CHANGED, dated by that check (ADR records no edit times). The
                     play-stamp column `LastDateTime` is ignored, so a track merely
                     airing is not an edit.
  2. Session feed -- tails `Historico Utilizadores.DB` (a LIVE login-session log:
                     who, when-in, when-out, which program) for new logins and logouts.
  3. Attribution  -- the scheduling tables (Alinhamentos, Linha Alinhamento, Playlist)
                     carry a `Utilizador` column, so their changes name the user
                     directly. For tables without one (Musica1, Rm, Spots, Jingles, ...)
                     the report lists who was logged in during the window.
  4. Failed files -- `Ficheiros com Erros.DB`, ADR's list of files it couldn't play, each
                     with its own time.
  5. Slots on air -- for each program and ad break on air, the last-access time of its MP3s
                     on the playout PC (its RADIO folder): played, couldn't play,
                     skipped, or didn't air (class Plays).
All 30 tables in DATA are watched and decoded (STATE_TABLES); Utilizador.DB's Password is dropped
on reading, never stored.

READ-ONLY guarantee: the data tables are opened only with open(path, 'rb') (a plain
byte reader — no BDE, so no `.LCK`/temp files are ever created on the share). All
snapshots and the change log are written to a LOCAL state directory (adr_changes/ next
to this file by default), never back to the ADR server. Safe to point at the live \\10.0.0.3\adr4.

Usage:
    python adr_change_monitor.py run          # keep watching (what the scheduled task runs)
    python adr_change_monitor.py              # one check: report changes since the last one
    python adr_change_monitor.py --dry-run    # compare everything now, change nothing
    python adr_change_monitor.py --baseline   # record snapshots without diffing
    --data DIR, --media DIR, --state DIR, --interval SECONDS override the defaults (DATA_DIR below,
    adr_changes/, 60), which can also come from settings.json next to this file.
Exits 1 when ADR's tables can't be read. `run` keeps one copy running (monitor.lock)
and writes monitor.pid, monitor.log (start, hourly "alive", read errors).

Output in the state folder: history.txt (everything, oldest first: start here),
changes.log (the full report of each change), events.jsonl (what history.txt is
built from), and the snapshots.
"""
import argparse
import datetime
import hashlib
import json
import os
import struct
import sys
import time
import traceback

# --- Where ADR's live tables are (same share the playout monitor reads) ------- #
DATA_DIR = r"\\10.0.0.3\adr4\DATA"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_STATE = os.path.join(HERE, "adr_changes")
SETTINGS = os.path.join(HERE, "settings.json")


# ============================================================================= #
# Inlined Paradox .DB reader. Reads ADR's Windows-1252 Paradox tables; dates are
# day ordinals, times are milliseconds since midnight. Read-only: open(path, 'rb').
# ============================================================================= #
ALPHA, DATE, SHORTINT, LONGINT, CURRENCY, NUMBER, LOGICAL, TIME, TIMESTAMP, AUTOINC = \
    0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x09, 0x14, 0x15, 0x16


def _short(raw):
    n = struct.unpack('>H', raw[:2])[0]
    return n - 0x8000 if n & 0x8000 else None


def _long(raw):
    n = struct.unpack('>I', raw[:4])[0]
    return n - 0x80000000 if n & 0x80000000 else None


def parse(path):
    """Return (fields, rows, num_records) for a Paradox .DB file.
    fields: list of [type, size, name]; rows: list of value-lists."""
    data = open(path, 'rb').read()
    record_size = struct.unpack_from('<H', data, 0x00)[0]
    header_size = struct.unpack_from('<H', data, 0x02)[0]
    num_records = struct.unpack_from('<I', data, 0x06)[0]
    file_blocks = struct.unpack_from('<H', data, 0x0C)[0]
    num_fields = struct.unpack_from('<H', data, 0x21)[0]
    block_size = data[0x05] * 1024

    desc_off = 0x78
    fields = []
    for i in range(num_fields):
        ftype = data[desc_off + i * 2]
        fsize = data[desc_off + i * 2 + 1]
        fields.append([ftype, fsize, None])

    # The names end where the field numbers start (1, 2, 3... as 16-bit little-endian).
    if num_fields >= 3:
        idx = data.find(b'\x00\x01\x00\x02\x00\x03\x00', 0x80)
    else:   # too short a sequence to search from the front: take the last one in the header
        seq = b''.join(struct.pack('<H', i) for i in range(1, num_fields + 1))
        idx = data.rfind(b'\x00' + seq, 0x80, header_size)
    if idx == -1:
        raise ValueError(f"Could not locate the field-name block in {path}. "
                         f"The Paradox file format may differ from the expected one.")
    names_end = idx + 1
    seg = data[0x80:names_end]
    parts = [s for s in seg.split(b'\x00') if s]
    fieldnames = [p.decode('latin-1') for p in parts[-num_fields:]]
    if len(fieldnames) < num_fields:
        raise ValueError(f"Parsed only {len(fieldnames)} of {num_fields} field names "
                         f"from {path}. The Paradox file format may differ.")
    for i, nm in enumerate(fieldnames):
        fields[i][2] = nm

    def decode(field, raw):
        ftype, fsize, _ = field
        if all(b == 0 for b in raw):
            return ''
        if ftype == ALPHA:
            return raw.split(b'\x00')[0].decode('cp1252', 'replace').rstrip()
        if ftype in (LONGINT, AUTOINC, DATE, TIME):
            return _long(raw)
        if ftype == SHORTINT:
            return _short(raw)
        if ftype == LOGICAL:
            return bool(raw[0] & 0x7f)
        return raw.hex()

    rows = []
    for b in range(file_blocks):
        base = header_size + b * block_size
        if base + 6 > len(data):
            break
        _next, _blk, add_size = struct.unpack_from('<hhh', data, base)
        if add_size < 0:
            continue
        nrec = add_size // record_size + 1
        for r in range(nrec):
            off = base + 6 + r * record_size
            rec = data[off:off + record_size]
            if len(rec) < record_size:
                continue
            vals, pos = [], 0
            for f in fields:
                raw = rec[pos:pos + f[1]]
                vals.append(decode(f, raw))
                pos += f[1]
            rows.append(vals)
    return fields, rows, num_records


# ============================================================================= #
# Monitor
# ============================================================================= #
# key    : the primary-key column (falls back to the first field if absent)
# label  : columns shown to describe a row in the report
# ignore : columns excluded from change detection (volatile, not a management edit)
STATE_TABLES = {
    "Alinhamentos.DB":      {"key": "Id", "label": ["Nome"],                            "ignore": []},
    "Linha Alinhamento.DB": {"key": "Id", "label": ["ID Alinhamento", "Nome ficheiro"], "ignore": []},
    "Playlist.DB":          {"key": "ID", "label": ["Data", "Hora", "Nome Alinhamento"], "ignore": []},
    "Musica1.DB":           {"key": "Id", "label": ["Interprete", "Tema"],              "ignore": ["LastDateTime"]},
    "Jingles.DB":           {"key": "Id", "label": ["Interprete", "Tema"],              "ignore": ["LastDateTime"]},
    "Spots.DB":             {"key": "Id", "label": ["Interprete", "Tema"],              "ignore": ["LastDateTime"]},
    "GSpots.DB":            {"key": "ID", "label": ["ANUNCIANTE", "PRODUTO", "N_SPOT"], "ignore": []},
    "Config.DB":            {"key": "Id", "label": [],                                  "ignore": []},
    # Everything else in ADR's DATA folder. key "*": no unique column, rows are matched whole.
    # drop: never read into snapshots or logs (they sit in a shared folder).
    "Rm.DB":                {"key": "Id", "label": ["Interprete", "Tema"],              "ignore": ["LastDateTime"]},
    "Ficheiros com Erros.DB": {"key": "Id", "label": ["Fich"],                         "ignore": []},
    "Auto.DB":              {"key": "*",  "label": ["Nome ficheiro"],                   "ignore": []},
    "Utilizador.DB":        {"key": "Id", "label": ["Nome"], "ignore": [], "drop": ["Password"]},
    "Programas.DB":         {"key": "Id", "label": ["Nome"],                            "ignore": []},
    "Noticias.DB":          {"key": "ID", "label": ["Hora"],                            "ignore": []},
    "Jingles para Noticias.DB":  {"key": "Id", "label": ["Nome"],                       "ignore": []},
    "Jingles para Programas.DB": {"key": "Id", "label": ["Nome"],                       "ignore": []},
    "Jingles para Spots.DB":     {"key": "Id", "label": ["Nome"],                       "ignore": []},
    "GSpotsGrelha.db":      {"key": "Id", "label": ["DiaSemana", "Tipo", "Spot"],       "ignore": []},
    "Sinal Horario.DB":     {"key": "Hora", "label": ["Hora", "Nome"],                  "ignore": []},
    "Estilos para Programas.DB": {"key": "Id", "label": ["Estilo"],                     "ignore": []},
    "Playlist para Programas.DB": {"key": "Id", "label": ["Estilo"],                    "ignore": []},
    "Favoritos.DB":         {"key": "Id", "label": ["Nome"],                            "ignore": []},
    "MUSICA2.DB":           {"key": "Id", "label": ["Interprete", "Tema"],              "ignore": ["LastDateTime"]},
    "SpotsEst.DB":          {"key": "Id", "label": ["PRODUTO", "Hora"],                 "ignore": []},
    "Compressao.DB":        {"key": "Id", "label": ["Nome 1", "Nome 2"],                "ignore": []},
    "Log.DB":               {"key": "Id", "label": ["Utilizador", "NomeFich"],          "ignore": []},
    "Estilos.DB":           {"key": "ID", "label": ["Estilo"],                          "ignore": []},
    "SpotsTipo.DB":         {"key": "Tipo", "label": ["Tipo"],                          "ignore": []},
    "TIPO ALINHAMENTO.DB":  {"key": "Tipo", "label": ["Nome"],                          "ignore": []},
}
FAILED_FILES = "Ficheiros com Erros.DB"   # append-only, each row with its own date and time
SESSION_TABLE = "Historico Utilizadores.DB"
USER_COLS = ("Utilizador",)


def _is_date_col(name):
    return name.lower().startswith("data")


def _is_time_col(name):
    return name.lower().startswith("hora")


def dec_value(name, v):
    """Decode ADR's stored date (day ordinal) / time (ms since midnight) for display."""
    if _is_date_col(name) and isinstance(v, int) and v > 0:
        try:
            return datetime.date.fromordinal(v).isoformat()
        except (ValueError, OverflowError):
            return v
    if _is_time_col(name) and isinstance(v, int) and 0 <= v < 86_400_000:
        s = v // 1000
        return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"
    return v


def read_table(path, key_col):
    """Return (names, {key: {col: value}}). Raises on a read/parse problem."""
    fields, rows, _ = parse(path)
    names = [f[2] for f in fields]
    out = {}
    if key_col == "*":   # no unique column: a row is its content (+ a count for repeats)
        for r in rows:
            rec = dict(zip(names, r))
            k = hashlib.sha1(json.dumps(r, default=str).encode("utf-8")).hexdigest()[:16]
            n = 1
            while f"{k}#{n}" in out:
                n += 1
            out[f"{k}#{n}"] = rec
        return names, out
    if key_col not in names:
        key_col = names[0]
    ki = names.index(key_col)
    for r in rows:
        rec = dict(zip(names, r))
        out[str(r[ki])] = rec
    return names, out


def row_signature(rec, ignore):
    items = [(k, rec[k]) for k in rec if k not in ignore]
    blob = json.dumps(items, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def describe(rec, label_cols):
    parts = []
    for c in label_cols:
        if c in rec and str(rec[c]).strip():
            parts.append(f"{c}={dec_value(c, rec[c])}")
    user = next((f"{c}={rec[c]}" for c in USER_COLS if c in rec and str(rec[c]).strip()), None)
    if user:
        parts.append(user)
    return "  ".join(str(p) for p in parts) if parts else "(row)"


def changed_fields(old, new, ignore):
    diffs = []
    for c in new:
        if c in ignore:
            continue
        if old.get(c) != new.get(c):
            diffs.append((c, dec_value(c, old.get(c)), dec_value(c, new.get(c))))
    return diffs


def load_state(state_dir, tbl):
    p = os.path.join(state_dir, tbl + ".json")
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return None


def save_state(state_dir, tbl, data):
    os.makedirs(state_dir, exist_ok=True)
    p = os.path.join(state_dir, tbl + ".json")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, default=str)
    os.replace(tmp, p)


def diff_state_table(data_dir, state_dir, tbl, cfg, baseline, dry_run, report, found):
    path = os.path.join(data_dir, tbl)
    try:
        names, current = read_table(path, cfg["key"])
        for rec in current.values():
            for c in cfg.get("drop", ()):
                rec.pop(c, None)
    except FileNotFoundError:
        report.append(f"[{tbl}] not found at {path} — skipped")
        return False
    except Exception as e:
        report.append(f"[{tbl}] read error: {e} — skipped")
        return False

    found.setdefault("rows", {})[tbl] = current
    ignore = set(cfg["ignore"])
    sigs = {k: row_signature(rec, ignore) for k, rec in current.items()}
    snap = {"sigs": sigs, "rows": current}

    prev = None if baseline else load_state(state_dir, tbl)
    if prev is not None and "sigs" not in prev:   # a checksum-only snapshot from an older version
        prev = None
    if prev is None:
        report.append(f"[{tbl}] baseline recorded ({len(current)} rows)")
        found.setdefault("baselined", set()).add(tbl)
    else:
        prev_sigs, prev_rows = prev.get("sigs", {}), prev.get("rows", {})
        added = [k for k in sigs if k not in prev_sigs]
        removed = [k for k in prev_sigs if k not in sigs]
        changed = [k for k in sigs if k in prev_sigs and sigs[k] != prev_sigs[k]]
        if added or removed or changed:
            report.append(f"[{tbl}]  +{len(added)} added  -{len(removed)} removed  ~{len(changed)} changed")
            for k in added:
                report.append(f"   + ADD  {describe(current[k], cfg['label'])}")
            for k in removed:
                report.append(f"   - DEL  {describe(prev_rows.get(k, {}), cfg['label'])}")
            for k in changed:
                report.append(f"   ~ MOD  {describe(current[k], cfg['label'])}")
                for col, ov, nv in changed_fields(prev_rows.get(k, {}), current[k], ignore):
                    report.append(f"         {col}: {ov!r} -> {nv!r}")
        found[tbl] = {
            "added": [current[k] for k in added],
            "removed": [prev_rows.get(k, {}) for k in removed],
            "changed": [(prev_rows.get(k, {}), current[k],
                         changed_fields(prev_rows.get(k, {}), current[k], ignore)) for k in changed],
            "prev_rows": prev_rows, "rows": current}

    if not dry_run:
        save_state(state_dir, tbl, snap)
    return True


def diff_session(data_dir, state_dir, baseline, dry_run, report, found):
    path = os.path.join(data_dir, SESSION_TABLE)
    try:
        names, current = read_table(path, "Id")
    except Exception as e:
        report.append(f"[{SESSION_TABLE}] read error: {e} — skipped")
        return
    found["sessions"] = current

    def when(rec, dk, hk):
        return f"{dec_value(dk, rec.get(dk))} {dec_value(hk, rec.get(hk))}".strip()

    open_now = {k: rec for k, rec in current.items()
                if not str(rec.get("DataSaida", "")).strip()}

    prev = None if baseline else load_state(state_dir, SESSION_TABLE)
    if prev is None:
        report.append(f"[{SESSION_TABLE}] baseline recorded ({len(current)} sessions)")
    else:
        prev_ids = set(prev.get("ids", []))
        prev_open = set(prev.get("open", []))
        logins = [k for k in current if k not in prev_ids]
        logouts = [k for k in prev_open if k in current and k not in open_now]
        found["logins"] = [current[k] for k in logins]
        found["logouts"] = [current[k] for k in logouts]
        if logins or logouts:
            report.append(f"[sessions]  {len(logins)} new login(s)  {len(logouts)} logout(s)")
            for k in sorted(logins, key=lambda x: int(x) if x.isdigit() else 0):
                rec = current[k]
                report.append(f"   >> IN   {rec.get('Utilizador','?')} -> {rec.get('Programa','?')}"
                              f"  @ {when(rec, 'DataEntrada', 'HoraEntrada')}")
            for k in sorted(logouts, key=lambda x: int(x) if x.isdigit() else 0):
                rec = current[k]
                report.append(f"   << OUT  {rec.get('Utilizador','?')}"
                              f"  @ {when(rec, 'DataSaida', 'HoraSaida')}")

    if not dry_run:
        save_state(state_dir, SESSION_TABLE,
                   {"ids": list(current.keys()), "open": list(open_now.keys())})


# ============================================================================= #
# history.txt: everything in one file, oldest first, grouped by day: logins,
# logouts, and every change, with who did it and when. ADR records no edit times,
# so the monitor compares the tables' bytes (alignments every INTERVAL seconds, the
# bigger tables every SLOW_EVERY checks) and dates a change by the check that saw it. (The files' "last modified" times alone can't be
# trusted: ADR keeps them open, and Windows only updates that time on close.)
# history.txt is rebuilt from events.jsonl (append-only). changes.log keeps the
# full per-change reports.
# ============================================================================= #
HISTORY = "history.txt"
EVENTS = "events.jsonl"
HISTORY_STATE = "history_state.json"   # last check, when the history was started
SEEN = "seen.json"                     # each table file's checksum, as last processed
INTERVAL = 60                          # seconds between checks
FAST_TABLES = ("Alinhamentos.DB", "Linha Alinhamento.DB", "Playlist.DB",   # ~650 KB
               "Config.DB")   # 4 KB: holds the automatic/manual mode switch
SLOW_EVERY = 5                         # the other tables (~3.2 MB): every 5th check
EXACT_GAP = datetime.timedelta(seconds=90)   # checks further apart: give a window instead
BACKFILL_DAYS = 90                     # new history: logins this far back
OPEN_SESSION_MAX = datetime.timedelta(hours=24)
MAX_ITEMS = 8                          # items listed under an alignment
COL = 20                               # where the "who" column starts
NAMES = {
    "Alinhamentos.DB": "Alinhamento",
    "Linha Alinhamento.DB": "Linha de alinhamento",
    "Playlist.DB": "Playlist",
    "Musica1.DB": "Música",
    "Jingles.DB": "Jingle",
    "Spots.DB": "Spot",
    "GSpots.DB": "Gestão de spots",
    "Config.DB": "Configuração",
    "Rm.DB": "Programas/replays (Rm)",
    "Auto.DB": "Auto",
    "Utilizador.DB": "Utilizadores",
    "Programas.DB": "Programas",
    "Noticias.DB": "Notícias",
    "Jingles para Noticias.DB": "Jingles para notícias",
    "Jingles para Programas.DB": "Jingles para programas",
    "Jingles para Spots.DB": "Jingles para spots",
    "GSpotsGrelha.db": "Grelha de spots",
    "Sinal Horario.DB": "Sinal horário",
    "Estilos para Programas.DB": "Estilos para programas",
    "Playlist para Programas.DB": "Playlist para programas",
    "Favoritos.DB": "Favoritos",
    "MUSICA2.DB": "Música 2",
    "SpotsEst.DB": "SpotsEst",
    "Compressao.DB": "Compressão",
    "Log.DB": "Log",
    "Estilos.DB": "Estilos",
    "SpotsTipo.DB": "Tipos de spot",
    "TIPO ALINHAMENTO.DB": "Tipos de alinhamento",
}
GROUP_OVER = 5                          # more adds/removes than this in one table: one line
HISTORY_INTRO = """\
ADR history: logins, logouts and every change to ADR, with who did it, oldest first.
ADR doesn't record when an edit was made, so the monitor compares ADR's tables: the
alignments every {interval:g} seconds, everything else every {slow:g} minutes. An edit's time
is when the monitor saw it; logins and logouts have ADR's own exact times.

How to read it:
  14:18:02            when it happened: an edit within {interval:g} s, a login exactly
  14:15-14:20         it happened in this window (library, spots, settings: checked every
                      {slow:g} minutes; or the monitor wasn't running)
  Joana               ADR recorded who did it
  Joana?              ADR didn't record who did it; Joana was the one logged in then
  (nobody logged in)  ADR itself, or someone not logged in to Gestão
Logins and logouts go back {days} days, from ADR's own session history.
Edits are tracked from {start}, when this file was started.

Slots on air (programs from the playlist, and the hourly "Pub das" ad breaks) get one
line each when they're over, from when ADR last opened their MP3s on the playout PC
(the files' last-access time; for a short file that's when it finished):
  played "A_ORIGAMI 1" (10:00 slot): opened 10:03:51    all its replay/ad files opened
  played part of ...       some of them weren't opened
  couldn't play ...        a file is in ADR's failed-files list
  skipped ...? taken at    ADR took the slot, but none of its files was opened
  didn't air ...           ADR never took it (manual mode?) and opened none of its files
  unclear ...              its files were only opened from another PC (not the on-air ADR),
                           which would hide ADR opening them just before
Programs should read slots\\YYYY\\MM\\slots_YYYYMMDD.csv instead of this file.
"""


def _dt(rec, dk, hk):
    """ADR date (day ordinal) + time (ms) columns -> datetime, or None."""
    d, t = rec.get(dk), rec.get(hk)
    if not isinstance(d, int) or d <= 0:
        return None
    try:
        day = datetime.date.fromordinal(d)
    except (ValueError, OverflowError):
        return None
    ms = t if isinstance(t, int) and 0 <= t < 86_400_000 else 0
    return datetime.datetime.combine(day, datetime.time()) + datetime.timedelta(milliseconds=ms)


def session_spans(sessions):
    """[(user, login, logout or None, rec)]. A session ADR never closed (it has hundreds,
    from crashes) is taken to end at the same user's next login, and after
    OPEN_SESSION_MAX at most; it is still open (None) only if it's younger than that."""
    spans = []
    for rec in sessions.values():
        user = str(rec.get("Utilizador", "")).strip()
        t_in = _dt(rec, "DataEntrada", "HoraEntrada")
        if user and t_in:
            spans.append([user, t_in, _dt(rec, "DataSaida", "HoraSaida"), rec])
    spans.sort(key=lambda s: s[1])
    next_login = {}
    now = datetime.datetime.now()
    for s in reversed(spans):
        user, t_in, t_out, _ = s
        if t_out is None:
            end = min(next_login.get(user, now + OPEN_SESSION_MAX), t_in + OPEN_SESSION_MAX)
            s.append(None if end > now else end)   # effective end
        else:
            s.append(t_out)
        next_login[user] = t_in
    return [(u, i, eff, rec) for u, i, _, rec, eff in spans]


def users_during(spans, start, end):
    return sorted({u for u, t_in, t_out, _ in spans
                   if t_in <= end and (t_out is None or t_out >= start)})


def maybe(users):
    if not users:
        return "(nobody logged in)"
    if len(users) <= 3:
        return " or ".join(users) + "?"
    return ", ".join(users[:3]) + f" +{len(users) - 3}?"


def _g(rec, col):
    return str(dec_value(col, rec.get(col, ""))).strip()


def _clip(v, n=50):
    v = "(empty)" if v in (None, "") else str(v)
    return v if len(v) <= n else v[:n - 1] + "…"


def _join(*parts):
    return " ".join(p for p in parts if p)


def fmt_len(ms):
    if not isinstance(ms, int) or ms <= 0:
        return ""
    s = ms // 1000
    h, m = divmod(s // 60, 60)
    return f"{h}:{m:02d}:{s % 60:02d}" if h else f"{m}:{s % 60:02d}"


def field_changes(diffs, n=6):
    parts = [f"{c}: {_clip(o)} -> {_clip(nv)}" for c, o, nv in diffs[:n]]
    if len(diffs) > n:
        parts.append(f"+{len(diffs) - n} more")
    return "; ".join(parts)


# --- alignments -------------------------------------------------------------- #
class Alignments:
    """Alignments and their lines, current and as of the previous run."""

    def __init__(self, found):
        rows = found.get("rows", {})
        a = found.get("Alinhamentos.DB", {})
        l = found.get("Linha Alinhamento.DB", {})

        def current(tbl):   # not read this time (unchanged): its saved snapshot
            if tbl in rows:
                return rows[tbl]
            snap = load_state(found["state_dir"], tbl) if found.get("state_dir") else None
            return (snap or {}).get("rows", {})
        self.now = current("Alinhamentos.DB")
        self.prev = a.get("prev_rows", {})
        self.lines = self._by_alignment(current("Linha Alinhamento.DB"))
        self.prev_lines = self._by_alignment(l.get("prev_rows", {}))

    @staticmethod
    def _by_alignment(lines):
        out = {}
        for k, rec in sorted(lines.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0):
            out.setdefault(_g(rec, "ID Alinhamento"), []).append(rec)
        return out

    def get(self, aid):
        return self.now.get(aid) or self.prev.get(aid)

    def lines_of(self, aid):
        return self.lines.get(aid) or self.prev_lines.get(aid) or []

    def title(self, aid, rec=None):
        """'"A_ORIGAMI 1" for Sun 2026-12-13 10:00 (58:56)', or '#123' if unknown."""
        rec = rec or self.get(aid)
        if not rec:
            return f"alignment #{aid}"
        when = air_time(rec)
        length = fmt_len(rec.get("TempoMS")) or fmt_len(rec.get("Tempo"))
        return _join(f'"{_g(rec, "Nome")}"', f"for {when:%a %Y-%m-%d %H:%M}" if when else "",
                     f"({length})" if length else "")

    def programmer(self, aid, rec=None):
        rec = rec or self.get(aid) or {}
        users = []
        for line in self.lines_of(aid):
            u = str(line.get("Utilizador", "")).strip()
            if u and u not in users:
                users.append(u)
        u = str(rec.get("Utilizador", "")).strip()
        if u and u not in users:
            users.append(u)
        return " + ".join(users)


def air_time(rec):
    t = _dt(rec, "Data", "Hora")
    return t if t and t.year >= 2000 else None   # 1899-12-30 = no date


def item_lines(lines, n=MAX_ITEMS):
    out = [f"{fmt_len(r.get('Tempo Ms')):>8}  {_g(r, 'Nome ficheiro') or _g(r, 'Tema')}"
           for r in lines[:n]]
    if len(lines) > n:
        out.append(f"{'':>8}  +{len(lines) - n} more")
    return out


def item_text(tbl, rec):
    """A row as a person would name it, e.g. "Artist - Song"."""
    if tbl in ("Musica1.DB", "Jingles.DB", "Spots.DB"):
        name = " - ".join(p for p in (_g(rec, "Interprete"), _g(rec, "Tema")) if p)
        return f'"{name or _g(rec, "Nome ficheiro")}"'
    if tbl == "Playlist.DB":
        when = _join(_g(rec, "Data"), _g(rec, "Hora"))
        return _join(f'"{_g(rec, "Nome Alinhamento")}"', f"({when})" if when else "")
    if tbl == "Linha Alinhamento.DB":
        return f'"{_g(rec, "Nome ficheiro") or _g(rec, "Tema")}"'
    if tbl == "GSpots.DB":
        who = " - ".join(p for p in (_g(rec, "ANUNCIANTE"), _g(rec, "PRODUTO")) if p)
        return _join(f'"{who}"', f"spot {_g(rec, 'N_SPOT')}" if _g(rec, "N_SPOT") else "",
                     f"({_g(rec, 'NOME_FICH')})" if _g(rec, "NOME_FICH") else "")
    if tbl == "Config.DB":
        return "ADR settings"
    if tbl in ("Rm.DB", "MUSICA2.DB"):
        name = " - ".join(p for p in (_g(rec, "Interprete"), _g(rec, "Tema")) if p)
        return f'"{name or _g(rec, "Nome ficheiro")}"'
    if tbl == "Utilizador.DB":
        return f'user "{_g(rec, "Nome") or _g(rec, "Utilizador")}"'
    label = " - ".join(v for v in (_g(rec, c) for c in STATE_TABLES.get(tbl, {}).get("label", []))
                       if v)
    return f'"{label}"' if label else f"row {_g(rec, next(iter(rec), ''))}".strip()


def edit_events(found, candidates):
    """[(table, who, text, more lines)] for the table changes of one run."""
    al = Alignments(found)
    out = []
    src = ["Alinhamentos.DB"]

    def add(ev, at=None):   # at: the event's own time, when the row has one
        out.append((src[0],) + ev + (at,))
    a = found.get("Alinhamentos.DB", {"added": [], "removed": [], "changed": []})
    added_ids = {_g(r, "Id") for r in a["added"]}
    removed_ids = {_g(r, "Id") for r in a["removed"]}

    l = found.get("Linha Alinhamento.DB") or {"added": [], "removed": [], "changed": []}
    items_changed = {_g(r, "ID Alinhamento") for r in l["added"] + l["removed"]} | \
                    {_g(n, "ID Alinhamento") for _, n, _ in l["changed"]}

    # Alignments: one event each, with what's in them.
    for rec in a["added"]:
        aid = _g(rec, "Id")
        add((al.programmer(aid, rec) or candidates, f"programmed {al.title(aid, rec)}",
                    item_lines(al.lines_of(aid))))
    now = datetime.datetime.now()
    for rec in a["removed"]:
        t = air_time(rec)
        if t and t < now:   # ADR deletes alignments once they've aired (ApagaAlinhamento)
            add(("ADR", f"cleared aired alignment {al.title(_g(rec, 'Id'), rec)}", []))
        else:
            add((candidates, f"removed alignment {al.title(_g(rec, 'Id'), rec)}", []))
    for old, new, d in a["changed"]:
        aid = _g(new, "Id")
        if aid in items_changed and {c for c, _, _ in d} <= {"Tempo", "TempoMS"}:
            continue   # just the new length, shown with the items below
        add((str(new.get("Utilizador", "")).strip() or candidates,
                    f"changed alignment {al.title(aid, new)}: {field_changes(d)}", []))

    src[0] = "Linha Alinhamento.DB"
    # Items added to / removed from / changed in an alignment that is not itself new or gone.
    l = found.get("Linha Alinhamento.DB")
    if l:
        skip = added_ids | removed_ids
        by_aid = {}
        for action, recs in (("added", l["added"]), ("removed", l["removed"])):
            for rec in recs:
                aid = _g(rec, "ID Alinhamento")
                if aid not in skip:
                    by_aid.setdefault(aid, {"added": [], "removed": []})[action].append(rec)
        for aid, g in by_aid.items():
            adders = sorted({str(r.get("Utilizador", "")).strip() for r in g["added"]} - {""})
            who = " + ".join(adders) or candidates
            n_add, n_rem = len(g["added"]), len(g["removed"])
            plural = lambda n: "1 item" if n == 1 else f"{n} items"
            if n_add and n_rem:   # e.g. ADR's Server rebuilding an ad break
                more = (["+ " + x for x in item_lines(g["added"])] +
                        ["- " + x for x in item_lines(g["removed"])])
                add((who, f"changed items in {al.title(aid)}: "
                                 f"{plural(n_add)} in, {plural(n_rem)} out", more))
            elif n_add:
                add((who, f"added {plural(n_add)} to {al.title(aid)}", item_lines(g["added"])))
            else:
                add((candidates, f"removed {plural(n_rem)} from {al.title(aid)}",
                            item_lines(g["removed"])))
        groups = {}
        for old, new, d in l["changed"]:
            aid = _g(new, "ID Alinhamento")
            w = str(new.get("Utilizador", "")).strip() or candidates
            groups.setdefault((aid, w), []).append(f"{_g(new, 'Nome ficheiro')}: {field_changes(d)}")
        for (aid, w), more in groups.items():
            what = "1 item" if len(more) == 1 else f"{len(more)} items"
            add((w, f"changed {what} in {al.title(aid)}", more[:MAX_ITEMS]))

    src[0] = "Playlist.DB"
    # Playlist rows mirror alignments: only report those not already covered above.
    p = found.get("Playlist.DB")
    if p:
        covered = added_ids | removed_ids
        for action, recs in (("added", p["added"]), ("removed", p["removed"])):
            for rec in recs:
                if _g(rec, "ID Alinhamento") not in covered:
                    w = candidates if action == "removed" else (str(rec.get("Utilizador", "")).strip()
                                                                or candidates)
                    add((w, f"Playlist: {action} {item_text('Playlist.DB', rec)}", []))
        for old, new, d in p["changed"]:
            if (_g(new, "ID Alinhamento") in items_changed
                    and {c for c, _, _ in d} <= {"Hora", "Data"}):
                continue   # start time recalculated after its items changed
            add((str(new.get("Utilizador", "")).strip() or candidates,
                        f"Playlist: changed {item_text('Playlist.DB', new)}: {field_changes(d)}", []))

    # ADR's failed-files list: new entries are in update_history (failed_events).
    f = found.get(FAILED_FILES)
    if f:
        src[0] = FAILED_FILES
        if f["removed"]:
            add((candidates, f"cleared {len(f['removed'])} entries from the failed-files list", []))

    # Everything else: the library, jingles, spots, settings, users, ...
    for tbl in STATE_TABLES:
        f = found.get(tbl)
        if not f or tbl in ("Alinhamentos.DB", "Linha Alinhamento.DB", "Playlist.DB", FAILED_FILES):
            continue
        name = NAMES.get(tbl, tbl)
        src[0] = tbl
        for action, recs in (("added", f["added"]), ("removed", f["removed"])):
            if len(recs) > GROUP_OVER:
                more = [item_text(tbl, r) for r in recs[:MAX_ITEMS]]
                if len(recs) > MAX_ITEMS:
                    more.append(f"+{len(recs) - MAX_ITEMS} more")
                add((candidates, f"{name}: {action} {len(recs)} entries", more))
            else:
                for rec in recs:
                    add((candidates, f"{name}: {action} {item_text(tbl, rec)}", []))
        for old, new, d in f["changed"]:
            if tbl == "Config.DB" and any(c == "Automatico" for c, _, _ in d):
                auto = new.get("Automatico")
                add((candidates, f"switched ADR to {'AUTOMATIC' if auto else 'MANUAL'} mode", []))
                d = [x for x in d if x[0] != "Automatico"]
                if not d:
                    continue
            add((candidates, f"{name}: changed {item_text(tbl, new)}: {field_changes(d)}", []))
    return out


def event(t, clock, who, text, more=()):
    return {"t": t.isoformat(), "clock": clock, "who": who or "", "text": text, "more": list(more)}


def _clock(start, end):
    if start is None or start.strftime("%Y%m%d%H%M") >= end.strftime("%Y%m%d%H%M"):
        return end.strftime("%H:%M")
    prefix = "" if start.date() == end.date() else start.strftime("%m-%d ")
    return f"{prefix}{start:%H:%M}-{end:%H:%M}"


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def previous_run_time(state_dir):
    """When the last run was: history_state.json, else the snapshots' age, else None."""
    st = load_json(os.path.join(state_dir, HISTORY_STATE)) or {}
    for key in ("last_poll", "last_run"):
        if st.get(key):
            try:
                return datetime.datetime.fromisoformat(st[key])
            except ValueError:
                pass
    p = os.path.join(state_dir, SESSION_TABLE + ".json")
    if os.path.exists(p):
        return datetime.datetime.fromtimestamp(os.path.getmtime(p)).replace(microsecond=0)
    return None


def session_events(recs, logins):
    out = []
    for rec in recs:
        user = str(rec.get("Utilizador", "")).strip() or "?"
        prog = str(rec.get("Programa", "")).strip()
        t_in = _dt(rec, "DataEntrada", "HoraEntrada")
        t_out = _dt(rec, "DataSaida", "HoraSaida")
        if t_in and any(rec is r for r in logins):
            out.append(event(t_in, f"{t_in:%H:%M:%S}", user, f"logged in{' to ' + prog if prog else ''}"))
        if t_out and (t_in is None or t_out >= t_in):
            mins = int((t_out - t_in).total_seconds() // 60) if t_in else None
            took = f" (after {mins // 60}h{mins % 60:02d})" if mins is not None else ""
            out.append(event(t_out, f"{t_out:%H:%M:%S}", user, f"logged out{took}"))
    return out


def render(events, intro, tail):
    lines = [intro]
    day = ""
    for e in sorted(events, key=lambda e: e["t"]):
        d = e["t"][:10]
        if d != day:
            day = d
            lines.append(f"\n---- {datetime.date.fromisoformat(d):%A} {d} " + "-" * 50)
        lines.append(e["clock"].ljust(COL) + f"{e['who']:<24} {e['text']}")
        lines += [" " * COL + m for m in e["more"]]
    return "\n".join(lines + tail) + "\n"


BURST_GAP = datetime.timedelta(minutes=2)   # failures closer than this: one burst
BURST_MIN = 4                                # bursts of this many or more: one line


def failed_events(recs):
    """Events for failed-files entries. A burst (ADR failing file after file, e.g. when it
    can't reach its music folder) becomes one line with the files that failed most."""
    rows = sorted(((_dt(r, "Date", "Time"), _g(r, "Fich")) for r in recs), key=lambda x: x[0] or 0)
    rows = [x for x in rows if x[0]]
    groups, cur = [], []
    for t, fich in rows:
        if cur and t - cur[-1][0] > BURST_GAP:
            groups.append(cur)
            cur = []
        cur.append((t, fich))
    if cur:
        groups.append(cur)
    out = []
    for g in groups:
        if len(g) < BURST_MIN:
            out += [event(t, f"{t:%H:%M:%S}", "ADR", f"couldn't play {fich}") for t, fich in g]
            continue
        first, last = g[0][0], g[-1][0]
        counts = {}
        for _, fich in g:
            counts[fich] = counts.get(fich, 0) + 1
        top = sorted(counts.items(), key=lambda kv: -kv[1])
        more = [f"{n:>6}x  {fich}" for fich, n in top[:MAX_ITEMS]]
        if len(top) > MAX_ITEMS:
            more.append(f"{'':>7}  +{len(top) - MAX_ITEMS} other files")
        out.append(event(first, f"{first:%H:%M}-{last:%H:%M}", "ADR",
                         f"couldn't play {len(g)} times ({len(counts)} different files), "
                         f"{first:%H:%M:%S} to "
                         + (f"{last:%H:%M:%S}" if last.date() == first.date() else f"{last:%Y-%m-%d %H:%M:%S}"),
                         more))
    return out


def mtime_dt(mtimes, tbl):
    m = (mtimes or {}).get(tbl)
    return datetime.datetime.fromtimestamp(m).replace(microsecond=0) if m else None


def update_history(state_dir, found, now, prev_run, dry_run, mtimes=None, starts=None):
    st_path = os.path.join(state_dir, HISTORY_STATE)
    ev_path = os.path.join(state_dir, EVENTS)
    st = load_json(st_path) or {}
    starting = not os.path.exists(ev_path)
    spans = session_spans(found.get("sessions", {}))
    new = []

    # Logins and logouts: exact times. A new history starts with the last BACKFILL_DAYS.
    if starting:
        since = now - datetime.timedelta(days=BACKFILL_DAYS)
        recs = [rec for u, t_in, _, rec in spans if t_in >= since]
        new += session_events(recs, recs)
        st["started"] = now.isoformat()
    else:
        new += session_events(found.get("logins", []) + found.get("logouts", []),
                              found.get("logins", []))

    # Edits: dated by the save time of the table they're in. If the checks were too far
    # apart (the monitor wasn't running), more saves may hide behind that one: a window.
    # `starts`: when each table was checked before (None: its time is exact).
    # ADR's failed-files list: each entry has its own time. First read: its last BACKFILL_DAYS.
    if FAILED_FILES in found.get("baselined", ()):
        since = now - datetime.timedelta(days=BACKFILL_DAYS)
        new += failed_events([r for r in found.get("rows", {}).get(FAILED_FILES, {}).values()
                              if (_dt(r, "Date", "Time") or since) > since])
    elif found.get(FAILED_FILES):
        new += failed_events(found[FAILED_FILES]["added"])
    for tbl, w, text, more, at in edit_events(found, None):
        if at:   # the row says when
            new.append(event(at, f"{at:%H:%M:%S}", w, text, more))
            continue
        saved = mtime_dt(mtimes, tbl) or now
        start = (starts or {}).get(tbl, prev_run)
        if start is not None and (start >= saved or saved - start <= EXACT_GAP):
            start = None
        who_then = maybe(users_during(spans, (start or saved) - EXACT_GAP, saved))
        new.append(event(saved, saved.strftime("%H:%M:%S") if not start else _clock(start, saved),
                         who_then if w is None else w, text, more))

    if dry_run:
        if new:
            print("\nhistory.txt would get:\n" + render(new, "", []))
        return

    os.makedirs(state_dir, exist_ok=True)
    if new:
        with open(ev_path, "a", encoding="utf-8") as f:
            for e in sorted(new, key=lambda e: e["t"]):
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
    st["last_run"] = now.isoformat()
    st.pop("aired_through", None)
    write_json(st_path, st)
    if new or starting or not os.path.exists(os.path.join(state_dir, HISTORY)):
        write_history(state_dir, st)


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def write_history(state_dir, st=None):
    st = st or load_json(os.path.join(state_dir, HISTORY_STATE)) or {}
    events = []
    with open(os.path.join(state_dir, EVENTS), "r", encoding="utf-8") as f:
        for ln in f:
            if ln.strip():
                events.append(json.loads(ln))
    started = st.get("started", datetime.datetime.now().isoformat())[:16].replace("T", " ")
    text = render(events, HISTORY_INTRO.format(days=BACKFILL_DAYS, start=started, interval=st.get("interval", INTERVAL),
                                      slow=st.get("interval", INTERVAL) * SLOW_EVERY / 60), [])
    path = os.path.join(state_dir, HISTORY)
    tmp = path + ".tmp"
    # utf-8-sig: Notepad on older Windows then shows the accents right.
    with open(tmp, "w", encoding="utf-8-sig") as f:
        f.write(text)
    try:
        os.replace(tmp, path)
    except OSError:
        pass   # open in a program that locks it (Excel): written again after the next change


# ============================================================================= #
# Slots on air: did ADR open the slot's files?
# ADR stamps a play time only on music and jingles (LastDateTime); a replay or an ad
# leaves no trace in its tables. Its MP3s' last-access time does: Windows sets it when
# ADR opens the file. So, for the slots on air now (Playlist rows, and the hourly
# "Pub das HH" breaks), the monitor reads those files' last-access times on the
# playout PC's \\10.0.0.3\radio share (one small request per file, never the audio)
# and gives each slot a verdict: played / couldn't play / skipped / not taken.
# A file open over the network when its access time changed (NetFileEnum) was opened from
# another PC (every PC connects as RUC; NetSessionEnum names the PCs): the on-air ADR opens
# its files locally, so such a slot is "unclear". Results: history.txt for people,
# slots/YYYY/MM/slots_YYYYMMDD.csv (fixed columns) for programs.
# ============================================================================= #
MEDIA_DIR = r"\\10.0.0.3\radio"            # = C:\RADIO on the playout PC
PC_NAMES = {"10.0.0.3": "Emissão", "10.0.0.6": "Gestão", "10.0.0.162": "work PC"}
PLAYS = "plays.json"                        # the slots being watched, last-access times seen
SLOT_LEAD = datetime.timedelta(minutes=15)  # start watching a slot this long before it
SLOT_EARLY = datetime.timedelta(minutes=10)  # an open this long before the slot counts
SLOT_GRACE = datetime.timedelta(minutes=20)  # after its expected end: then the verdict
SLOT_MAX_LEN = datetime.timedelta(hours=3)
MAIN_FOLDERS = ("auto_e_replays", "spots", "rms")   # the files a verdict is about
INDEX_EVERY = 3600                           # re-list the media folders (seconds)


def _media_rel(path, media_dir):
    return os.path.relpath(path, media_dir).replace("/", "\\")


def media_index(media_dir):
    """{lower-case file name: [paths]} of every file on the media share (~5000, ~1 s)."""
    out = {}
    for root, _, files in os.walk(media_dir):
        for fn in files:
            out.setdefault(fn.lower(), []).append(os.path.join(root, fn))
    return out


def network_opens(server):
    """{lower-case file name: user} for files opened over the network on `server`, or None
    if that can't be asked (not Windows, no rights)."""
    if os.name != "nt":
        return None
    import ctypes
    import ctypes.wintypes as w

    class FILE_INFO_3(ctypes.Structure):
        _fields_ = [("id", w.DWORD), ("perms", w.DWORD), ("locks", w.DWORD),
                    ("path", w.LPWSTR), ("user", w.LPWSTR)]
    net = ctypes.WinDLL("netapi32")
    buf, read, total, resume = ctypes.c_void_p(), w.DWORD(), w.DWORD(), ctypes.c_size_t(0)
    rc = net.NetFileEnum(ctypes.c_wchar_p(server), None, None, 3, ctypes.byref(buf),
                         w.DWORD(0xFFFFFFFF), ctypes.byref(read), ctypes.byref(total),
                         ctypes.byref(resume))
    if rc not in (0, 234) or not buf.value:   # 234: more data (the first part is enough)
        return None if rc not in (0, 234) else {}
    try:
        arr = ctypes.cast(buf, ctypes.POINTER(FILE_INFO_3 * read.value)).contents
        return {os.path.basename(f.path or "").lower(): f.user or "?" for f in arr}
    finally:
        net.NetApiBufferFree(buf)


def network_clients(server):
    """The other PCs (name or address) that used `server`'s shares in the last 2 minutes,
    e.g. ["10.0.0.6"]; [] if that can't be asked."""
    if os.name != "nt":
        return []
    import ctypes
    import ctypes.wintypes as w

    class SESSION_INFO_10(ctypes.Structure):
        _fields_ = [("cname", w.LPWSTR), ("user", w.LPWSTR), ("time", w.DWORD), ("idle", w.DWORD)]
    net = ctypes.WinDLL("netapi32")
    buf, read, total, resume = ctypes.c_void_p(), w.DWORD(), w.DWORD(), w.DWORD(0)
    rc = net.NetSessionEnum(ctypes.c_wchar_p(server), None, None, 10, ctypes.byref(buf),
                            w.DWORD(0xFFFFFFFF), ctypes.byref(read), ctypes.byref(total),
                            ctypes.byref(resume))
    if rc not in (0, 234) or not buf.value:
        return []
    try:
        me = os.environ.get("COMPUTERNAME", "").upper()
        arr = ctypes.cast(buf, ctypes.POINTER(SESSION_INFO_10 * read.value)).contents
        return sorted({(x.cname or "?").lstrip("\\") for x in arr
                       if x.idle <= 120 and (x.cname or "").lstrip("\\").upper() != me})
    finally:
        net.NetApiBufferFree(buf)


def _hms(v):
    """'14:59:24' or ms since midnight -> seconds since midnight, else None."""
    if isinstance(v, int) and 0 <= v < 86_400_000:
        return v // 1000
    try:
        h, m, s = (int(x) for x in str(v).strip().split(":"))
        return h * 3600 + m * 60 + s
    except ValueError:
        return None


def _nearest(day_secs, around):
    """The datetime at `day_secs` past midnight that is nearest to `around`."""
    base = datetime.datetime.combine(around.date(), datetime.time()) + \
        datetime.timedelta(seconds=day_secs)
    return min((base + datetime.timedelta(days=d) for d in (-1, 0, 1)),
               key=lambda t: abs(t - around))


class Plays:
    def __init__(self, state_dir, media_dir=MEDIA_DIR):
        self.state_dir = state_dir
        self.media_dir = media_dir
        self.server = "\\\\" + media_dir.lstrip("\\").split("\\")[0]
        self.path = os.path.join(state_dir, PLAYS)
        self.st = load_json(self.path) or {}
        self.st.setdefault("slots", {})
        self.st.setdefault("files", {})
        self.index, self.index_at, self.index_miss_at = None, 0.0, 0.0

    # --- what is on air ------------------------------------------------------ #
    def _schedule(self, now):
        """Slots that are on (or about to be on) now: {key: slot}. From the snapshots."""
        pl = (load_state(self.state_dir, "Playlist.DB") or {}).get("rows", {})
        al = (load_state(self.state_dir, "Alinhamentos.DB") or {}).get("rows", {})
        lines = Alignments._by_alignment(
            (load_state(self.state_dir, "Linha Alinhamento.DB") or {}).get("rows", {}))
        out = {}
        for rec in pl.values():
            aid = _g(rec, "ID Alinhamento")
            a = al.get(aid, {})
            name = _g(rec, "Nome Alinhamento") or _g(a, "Nome")
            files = list(dict.fromkeys(_g(r, "Nome ficheiro") for r in lines.get(aid, [])
                                       if _g(r, "Nome ficheiro")))
            if not name or not files:
                continue
            length = a.get("TempoMS") if isinstance(a.get("TempoMS"), int) else 0
            if _g(rec, "Data"):   # a program on a date
                try:
                    d = datetime.datetime.strptime(_g(rec, "Data"), "%d/%m/%Y")
                except ValueError:
                    continue
                secs = _hms(rec.get("Hora"))
                if secs is None:
                    continue
                at, pub = d + datetime.timedelta(seconds=secs), False
            else:                 # an ad break every day; its Hora is when ADR last took it
                secs = _hms(a.get("Hora"))
                if secs is None or not length:
                    continue
                at, pub = _nearest(secs, now), True
            if not (at - SLOT_LEAD <= now <= at + SLOT_LEAD * 2):
                continue
            key = f"{aid}@{at:%Y-%m-%dT%H:%M}"
            out[key] = {"aid": aid, "row": _g(rec, "ID"), "name": name, "at": at.isoformat(),
                        "len": min(length, SLOT_MAX_LEN.total_seconds() * 1000), "pub": pub,
                        "files": files, "hora": _g(rec, "Hora")}
        return out, {_g(r, "ID"): r for r in pl.values()}

    @staticmethod
    def _end(s):
        at = datetime.datetime.fromisoformat(s["at"])
        taken = datetime.datetime.fromisoformat(s["taken"]) if s.get("taken") else at
        return max(at, taken) + datetime.timedelta(milliseconds=s["len"]) + SLOT_GRACE

    # --- the files ----------------------------------------------------------- #
    def _paths(self, name):
        now = time.time()
        if self.index is None or now - self.index_at > INDEX_EVERY:
            self.index, self.index_at = media_index(self.media_dir), now
        hit = self.index.get(name.lower())
        if hit is None and now - self.index_miss_at > 600 and now - self.index_at > 60:
            self.index, self.index_at, self.index_miss_at = media_index(self.media_dir), now, now
            hit = self.index.get(name.lower())
        return hit or []

    def _atime(self, name):
        best = None
        for p in self._paths(name):
            try:
                a = os.stat(p).st_atime   # the live value (a folder listing lags behind)
            except OSError:
                continue
            best = a if best is None else max(best, a)
        return best

    def _is_main(self, name):
        return any(_media_rel(p, self.media_dir).split("\\")[0].lower() in MAIN_FOLDERS
                   for p in self._paths(name))

    # --- one check ----------------------------------------------------------- #
    def tick(self, now=None, failed_rows=None):
        """Watch the slots on air; return the events of slots that got their verdict."""
        now = now or datetime.datetime.now().replace(microsecond=0)
        slots, files = self.st["slots"], self.st["files"]
        sched, pl_rows = self._schedule(now)
        for key, s in sched.items():
            old = slots.get(key)
            if old is None:
                s["seen"] = now.isoformat()
                s["opens"], s["net"] = {}, {}
                slots[key] = s
            elif not old.get("taken"):
                old["files"] = s["files"]   # ad breaks get rebuilt before they air
                old["len"] = s["len"]
        # Taken: a program's Playlist row goes; an ad break's Hora becomes the take time.
        for key, s in slots.items():
            if s.get("taken") or s.get("done"):
                continue
            at = datetime.datetime.fromisoformat(s["at"])
            row = pl_rows.get(s["row"])
            if not s["pub"]:
                if row is None or _g(row, "ID Alinhamento") != s["aid"]:
                    s["taken"], s["taken_approx"] = now.isoformat(), True
            elif row is not None:
                secs = _hms(row.get("Hora"))
                if secs is not None:
                    t = _nearest(secs, at)
                    # Unchanged since we started watching, yet "taken" after that: it's
                    # yesterday's take time.
                    stale = (_g(row, "Hora") == s["hora"]
                             and t > datetime.datetime.fromisoformat(s["seen"]))
                    if at - SLOT_LEAD <= t <= now and not stale:
                        s["taken"] = t.isoformat()
        # Last-access times of the files of slots on air.
        active = [s for s in slots.values() if not s.get("done")]
        names = {n for s in active for n in s["files"]}
        changed = {}
        for n in names:
            a = self._atime(n)
            if a is None:
                continue
            prev = files.get(n, {}).get("atime")
            files[n] = {"atime": a, "seen": now.isoformat()}
            if prev is None or a > prev + 0.5:
                changed[n] = datetime.datetime.fromtimestamp(a).replace(microsecond=0)
        net = network_opens(self.server) if changed else None
        for n, t in changed.items():
            mine = [s for s in active if n in s["files"]
                    and datetime.datetime.fromisoformat(s["at"]) - SLOT_EARLY <= t <= self._end(s)]
            if not mine:
                continue
            s = max(mine, key=lambda s: s["at"])
            if n not in s["opens"]:
                s["opens"][n] = t.isoformat()
                if net and n.lower() in net:   # someone on another PC: not the on-air ADR
                    s["net"][n] = [t.isoformat(), net[n.lower()], network_clients(self.server)]
        # Verdicts.
        events = []
        for key, s in slots.items():
            if s.get("done"):
                continue
            main = [n for n in s["files"] if self._is_main(n)] or s["files"]
            all_open = all(n in s["opens"] for n in main)
            if all_open or now >= self._end(s):
                if not all_open and failed_rows is None:
                    failed_rows = self._failed_rows()
                ev, verdict, rows = self._verdict(s, main, failed_rows or [])
                write_slot_rows(self.state_dir, rows, verdict, s, now)
                events.append(ev)
                s["done"] = now.isoformat()
        # Forget slots a day after they're done; files nobody watches.
        cut = (now - datetime.timedelta(days=1)).isoformat()
        for key in [k for k, s in slots.items() if s.get("done") and s["done"] < cut]:
            del slots[key]
        watched = {n for s in slots.values() if not s.get("done") for n in s["files"]}
        for n in [n for n in files if n not in watched]:
            del files[n]
        write_json(self.path, self.st)
        return events

    def _failed_rows(self):
        return list((load_state(self.state_dir, FAILED_FILES) or {}).get("rows", {}).values())

    def _verdict(self, s, main, failed_rows):
        """(history event, verdict, CSV rows) for a slot that's over."""
        at = datetime.datetime.fromisoformat(s["at"])
        end = self._end(s)
        slot = f'"{s["name"]}"' + ("" if s["pub"] else f" ({at:%H:%M} slot)")
        opens = {n: datetime.datetime.fromisoformat(t) for n, t in s["opens"].items()}
        net = s["net"]
        local = {n: t for n, t in opens.items() if n not in net}
        failed = {}
        for r in failed_rows:
            t, fich = _dt(r, "Date", "Time"), os.path.basename(_g(r, "Fich"))
            if t and at - SLOT_EARLY <= t <= end:
                for n in s["files"]:
                    if n.lower() == fich.lower():
                        failed[n] = min(failed.get(n, t), t)
        listing = len(s["files"]) <= 3
        more, rows = [], []
        for n in s["files"]:
            via = net.get(n)
            pcs = ", ".join(via[2]) if via and len(via) > 2 and via[2] else ""
            named = ", ".join(f"{PC_NAMES[a]} ({a})" if a in PC_NAMES else a
                              for a in (via[2] if via and len(via) > 2 else []))
            if n in failed:
                status = "failed"
            elif n in local:
                status = "opened"
            elif n in opens:
                status = "opened_network"
            elif self._paths(n):
                status = "not_opened"
            else:
                status = "not_found"
            rows.append({"file": n, "main": n in main, "status": status,
                         "opened_at": opens.get(n), "network_user": via[1] if via else "",
                         "network_pcs": pcs, "failed_at": failed.get(n)})
            if n in opens and (listing or n in main):
                more.append(f"opened {opens[n]:%H:%M:%S}  {n}" + (
                    f"  (only over the network: {via[1]} from {named or 'another PC'}, not the on-air ADR)"
                    if via else ""))
            elif n in main and n not in opens:
                more.append(f"not opened        {n}" if status != "not_found" else
                            f"not found         {n}  (not on {self.media_dir})")
            if n in failed:
                more.append(f"failed {failed[n]:%H:%M:%S}  {n}  (ADR's failed-files list)")
        main_local = [local[n] for n in main if n in local]
        main_net = [opens[n] for n in main if n in opens and n not in local]
        taken = datetime.datetime.fromisoformat(s["taken"]) if s.get("taken") else None
        when = None
        if taken:
            when = f"about {taken:%H:%M}" if s.get("taken_approx") else f"{taken:%H:%M:%S}"
        if main_local and len(main_local) == len(main):
            t = min(main_local)
            ev = event(t, f"{t:%H:%M:%S}", "ADR", f"played {slot}: opened {t:%H:%M:%S}", more)
            return ev, "played", rows
        if main_local:
            t = min(main_local)
            return event(t, f"{t:%H:%M:%S}", "ADR", f"played part of {slot}: "
                         f"{len(main_local)} of {len(main)} files opened", more), "partly_played", rows
        if failed:
            t = min(failed.values())
            return event(t, f"{t:%H:%M:%S}", "ADR", f"couldn't play {slot}", more), "failed", rows
        if main_net:
            # The on-air ADR opens its files on the playout PC itself. Another PC opening the
            # file sets the same last-access time, and hides an open by ADR just before it.
            t = taken or min(main_net)
            clock = f"{t:%H:%M}" if taken and s.get("taken_approx") else f"{t:%H:%M:%S}"
            return event(t, clock, "ADR", f"unclear whether {slot} played: "
                         + (f"taken at {when}, but its" if taken else "its")
                         + " files were only seen opened from another PC, which would hide "
                           "ADR opening them", more), "unclear", rows
        if taken:
            clock = f"{taken:%H:%M}" if s.get("taken_approx") else f"{taken:%H:%M:%S}"
            return event(taken, clock, "ADR", f"skipped {slot}? taken at {when}, "
                         "but none of its files was opened", more), "skipped", rows
        return event(at, f"{at:%H:%M}", "ADR", f"didn't air {slot}: never taken, no file opened",
                     more), "not_taken", rows


SLOTS_DIR = "slots"
SLOT_COLUMNS = ("slot_time", "slot", "alignment_id", "kind", "verdict", "taken_at", "taken_exact",
                "file", "main_file", "file_status", "opened_at", "network_user", "network_pcs",
                "failed_at", "decided_at")


def _ts(t):
    return t.strftime("%Y-%m-%d %H:%M:%S") if t else ""


def write_slot_rows(state_dir, rows, verdict, s, decided):
    """Append a slot's rows to slots/YYYY/MM/slots_YYYYMMDD.csv (by the slot's date): one row
    per file. Columns are fixed (SLOT_COLUMNS), for other programs to read."""
    import csv
    at = datetime.datetime.fromisoformat(s["at"])
    taken = datetime.datetime.fromisoformat(s["taken"]) if s.get("taken") else None
    folder = os.path.join(state_dir, SLOTS_DIR, f"{at:%Y}", f"{at:%m}")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"slots_{at:%Y%m%d}.csv")
    new = not os.path.exists(path)
    with open(path, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(SLOT_COLUMNS)
        for r in rows:
            w.writerow([_ts(at), s["name"], s["aid"], "ad_break" if s["pub"] else "program",
                        verdict, _ts(taken), "" if not taken else ("no" if s.get("taken_approx") else "yes"),
                        r["file"], "yes" if r["main"] else "no", r["status"], _ts(r["opened_at"]),
                        r["network_user"], r["network_pcs"], _ts(r["failed_at"]), _ts(decided)])


_UNSET = object()


def run(data_dir, state_dir, baseline, dry_run, only=None, mtimes=None, prev_run=_UNSET,
        quiet=False, starts=None):
    """Diff the tables in `only` (all when None) against their snapshots, report, and
    update history.txt. Returns (no read failed, the tables that were read)."""
    now_dt = datetime.datetime.now().replace(microsecond=0)
    now = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    report = [f"===== ADR change report  {now} =====",
              f"data:  {data_dir}"]

    found = {"state_dir": state_dir}
    if prev_run is _UNSET:
        prev_run = None if baseline else previous_run_time(state_dir)
    read = set()
    wanted = [SESSION_TABLE] + [t for t in STATE_TABLES if only is None or t in only]
    if only is None or SESSION_TABLE in only:
        diff_session(data_dir, state_dir, baseline, dry_run, report, found)
        if "sessions" in found:
            read.add(SESSION_TABLE)
    else:
        wanted.remove(SESSION_TABLE)
    for tbl, cfg in STATE_TABLES.items():
        if only is None or tbl in only:
            if diff_state_table(data_dir, state_dir, tbl, cfg, baseline, dry_run, report, found):
                read.add(tbl)
    if not read and wanted:
        report.append("ERROR: none of ADR's tables could be read. Can this PC open the data folder?")
    edits = any(found.get(t, {}).get(k) for t in STATE_TABLES for k in ("added", "removed", "changed"))
    if edits and "sessions" not in found:   # to say who was logged in
        try:
            found["sessions"] = read_table(os.path.join(data_dir, SESSION_TABLE), "Id")[1]
        except Exception:
            pass

    body = [ln for ln in report[2:] if ln.strip()]
    only_baseline = all("baseline recorded" in ln for ln in body) if body else True
    if not baseline and not only_baseline:
        active = users_during(session_spans(found.get("sessions", {})),
                              (prev_run or now_dt) - EXACT_GAP, now_dt)
        if active:
            report.append(f"[context] users logged in during this window: {', '.join(active)}")
    if baseline:
        report.append("(baseline only — run again later to see changes)")
    elif only_baseline:
        report.append("No changes since the last run.")

    text = "\n".join(report)
    if not (quiet and only_baseline and not body):   # quiet: nothing to say, say nothing
        print(text)   # a no-op under pythonw.exe (no console)
        if not dry_run:
            append_log(state_dir, text)
    if read:
        update_history(state_dir, found, now_dt, prev_run, dry_run, mtimes, starts)
    return len(read) == len(wanted), read


# ============================================================================= #
# Watching: every INTERVAL seconds, checksum the tables' files; diff only those
# whose bytes changed since the last check.
# ============================================================================= #
ALL_TABLES = (SESSION_TABLE,) + tuple(STATE_TABLES)


def table_sums(data_dir, tables=ALL_TABLES):
    """{table: sha1 of its file} for the tables that could be read."""
    out = {}
    for tbl in tables:
        try:
            with open(os.path.join(data_dir, tbl), "rb") as f:
                # The failed-files list (4.5 MB) only grows: its header (row count) says
                # when; the whole file is read only then.
                data = f.read(2048) if tbl == FAILED_FILES else f.read()
                out[tbl] = hashlib.sha1(data).hexdigest()
        except OSError:
            pass
    return out


def poll(data_dir, state_dir, prev_poll, dry_run=False, tables=ALL_TABLES):
    """One check of `tables`. Raises if they can't be read."""
    now = datetime.datetime.now().replace(microsecond=0)
    sums = table_sums(data_dir, tables)
    if not sums:
        raise OSError(f"can't open the tables in {data_dir}")
    seen_path = os.path.join(state_dir, SEEN)
    known = load_json(seen_path) or {}
    checked = known.get("_checked", {})
    changed = {t for t, h in sums.items() if known.get(t) != h}
    ok, read = True, set()
    if changed:
        # When: the file's save time if it falls since this table's last check (it often
        # doesn't: ADR keeps the files open, and Windows updates it on close); otherwise
        # sometime between that check and now.
        times, starts = {}, {}
        for tbl in changed:
            try:
                last = datetime.datetime.fromisoformat(checked[tbl])
            except (KeyError, ValueError):
                last = prev_poll
            try:
                m = os.path.getmtime(os.path.join(data_dir, tbl))
            except OSError:
                m = None
            if m is not None and last is not None and last.timestamp() < m <= now.timestamp() + 1:
                times[tbl], starts[tbl] = m, None
            else:
                times[tbl], starts[tbl] = now.timestamp(), last
        ok, read = run(data_dir, state_dir, False, dry_run, only=changed, mtimes=times,
                       prev_run=prev_poll, quiet=True, starts=starts)
    if not dry_run:
        for t in sums:
            if t not in changed or t in read:
                known[t] = sums[t]
                checked[t] = now.isoformat()
        known["_checked"] = checked
        os.makedirs(state_dir, exist_ok=True)
        write_json(seen_path, known)
    if not ok:
        raise OSError("some tables could not be read (see changes.log); trying again")


def mlog(state_dir, msg):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    if sys.stdout:   # None under pythonw
        print(line, flush=True)
    os.makedirs(state_dir, exist_ok=True)
    with open(os.path.join(state_dir, "monitor.log"), "a", encoding="utf-8") as f:
        f.write(line + "\n")


def single_instance(state_dir):
    """Hold a lock on <state>\\monitor.lock for the life of the process. Returns the
    open file (keep it), or None if another copy already holds it."""
    os.makedirs(state_dir, exist_ok=True)
    f = open(os.path.join(state_dir, "monitor.lock"), "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def add_events(state_dir, events):
    with open(os.path.join(state_dir, EVENTS), "a", encoding="utf-8") as f:
        for e in sorted(events, key=lambda e: e["t"]):
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    write_history(state_dir)


def watch(data_dir, state_dir, interval, media_dir=MEDIA_DIR):
    lock = single_instance(state_dir)
    if lock is None:
        if sys.stdout:
            print(f"Already running for {state_dir}; nothing to do.")
        return
    with open(os.path.join(state_dir, "monitor.pid"), "w") as f:   # lets install.bat stop it
        f.write(str(os.getpid()))
    st_path = os.path.join(state_dir, HISTORY_STATE)
    prev = previous_run_time(state_dir)
    mlog(state_dir, f"started (pid {os.getpid()}): checking {data_dir}: alignments every "
                    f"{interval:g}s, the rest every {interval * SLOW_EVERY:g}s"
                    + (f", last check {prev:%Y-%m-%d %H:%M:%S}" if prev else ""))
    if os.path.exists(os.path.join(state_dir, EVENTS)):
        try:   # so an update's new layout shows without waiting for a change
            write_history(state_dir)
        except (OSError, ValueError) as ex:
            mlog(state_dir, f"could not rebuild history.txt: {ex}")
    errors, last_beat, n = 0, time.monotonic(), 0
    plays, play_errors = Plays(state_dir, media_dir), 0
    st = load_json(st_path) or {}
    if st.get("interval") != interval:   # shown in history.txt's intro
        st["interval"] = interval
        write_json(st_path, st)
    while True:
        now = datetime.datetime.now().replace(microsecond=0)
        try:
            poll(data_dir, state_dir, prev, tables=ALL_TABLES if n % SLOW_EVERY == 0 else FAST_TABLES)
            prev = now
            st = load_json(st_path) or {}
            st["last_poll"] = now.isoformat()
            write_json(st_path, st)
            if errors:
                mlog(state_dir, f"reading works again after {errors} failed check(s)")
            errors = 0
        except Exception as ex:   # share hiccup, file mid-write: try again next check
            errors += 1
            if errors in (1, 10) or errors % 360 == 0:
                mlog(state_dir, f"check failed ({errors} in a row): {type(ex).__name__}: {ex}")
        try:   # the slots on air: were their files opened?
            evs = plays.tick()
            if evs:
                add_events(state_dir, evs)
            if play_errors:
                mlog(state_dir, f"reading {media_dir} works again after {play_errors} failed check(s)")
            play_errors = 0
        except Exception as ex:
            play_errors += 1
            if play_errors in (1, 10) or play_errors % 360 == 0:
                mlog(state_dir, f"slot check failed ({play_errors} in a row): {type(ex).__name__}: {ex}")
        if time.monotonic() - last_beat >= 3600:
            mlog(state_dir, "alive")
            last_beat = time.monotonic()
        n += 1
        time.sleep(interval)


def append_log(state_dir, text):
    os.makedirs(state_dir, exist_ok=True)
    with open(os.path.join(state_dir, "changes.log"), "a", encoding="utf-8") as f:
        f.write(text + "\n\n")


def load_settings():
    """settings.json next to this file (written by install.bat), or {}."""
    try:
        with open(SETTINGS, "r", encoding="utf-8") as f:
            s = json.load(f)
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def main():
    settings = load_settings()
    data_dir = settings.get("data") or DATA_DIR
    state_dir = settings.get("state") or DEFAULT_STATE
    media_dir = settings.get("media") or MEDIA_DIR
    ap = argparse.ArgumentParser(description="Read-only 'what changed' monitor for ADR tables.")
    ap.add_argument("command", nargs="?", choices=["run"],
                    help="run: keep watching (what the scheduled task does); "
                         "without it: one check, then exit")
    ap.add_argument("--data", default=data_dir, help=f"ADR DATA dir (default: {data_dir})")
    ap.add_argument("--media", default=media_dir,
                    help=f"ADR's MP3 folders, C:\\RADIO on the playout PC (default: {media_dir})")
    ap.add_argument("--state", default=state_dir, help=f"local snapshot dir (default: {state_dir})")
    ap.add_argument("--interval", type=float, default=float(settings.get("interval") or INTERVAL),
                    help=f"seconds between checks with run (default: {INTERVAL})")
    ap.add_argument("--once", action="store_true", help="one check, then exit (the default)")
    ap.add_argument("--baseline", action="store_true", help="record a snapshot without diffing")
    ap.add_argument("--dry-run", action="store_true",
                    help="compare every table with its snapshot, report, change nothing")
    args = ap.parse_args()

    try:  # so Portuguese names (Gestão, Produção) render on a cp1252 console
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    try:
        if args.command == "run" and not (args.once or args.baseline or args.dry_run):
            watch(args.data, args.state, args.interval, args.media)
            return
        if args.baseline or args.dry_run:
            ok, _ = run(args.data, args.state, args.baseline, args.dry_run)
            if args.baseline and ok:
                write_json(os.path.join(args.state, SEEN), table_sums(args.data))
        else:
            ok = True
            try:
                poll(args.data, args.state, previous_run_time(args.state))
            except OSError as ex:
                print(f"ERROR: {ex}")
                ok = False
    except Exception:
        # Under the scheduled task there's no console: leave the error in changes.log.
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        text = f"===== ADR change report  {now} =====\nCRASH:\n{traceback.format_exc()}"
        print(text)
        try:
            append_log(args.state, text)
        except OSError:
            pass
        sys.exit(1)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
