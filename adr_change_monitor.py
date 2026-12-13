#!/usr/bin/env python3
"""
ADR "what changed" monitor — standalone, single file.

Self-contained (Python 3.8+, standard library only), so it can be copied to any PC
that can read ADR's DATA share. install.bat next to it sets it up to run every 15
minutes in the background, without a window, and to come back after a restart.

ADR's own per-action event log (`Log.DB`, the "Histórico Global" screen's source) is
dead — nothing writes to it, so it is always empty. This reconstructs the
"what changed, and who did it" audit from the data that IS live, entirely by READING
the Paradox tables (never writing to them):

  1. State diff   -- snapshots the management tables and compares each run to the last,
                     reporting rows ADDED / REMOVED / CHANGED. The play-stamp column
                     `LastDateTime` is ignored, so a track merely airing is not an edit.
  2. Session feed -- tails `Historico Utilizadores.DB` (a LIVE login-session log:
                     who, when-in, when-out, which program) for new logins and logouts.
  3. Attribution  -- the scheduling tables (Alinhamentos, Linha Alinhamento, Playlist)
                     carry a `Utilizador` column, so their changes name the user
                     directly. For tables without one (Musica1, Spots, Jingles, GSpots)
                     the report lists who was logged in during the window.

READ-ONLY guarantee: the data tables are opened only with open(path, 'rb') (a plain
byte reader — no BDE, so no `.LCK`/temp files are ever created on the share). All
snapshots and the change log are written to a LOCAL state directory (adr_changes/ next
to this file by default), never back to the ADR server. Safe to point at the live \\10.0.0.3\adr4.

Usage:
    python adr_change_monitor.py --baseline   # first run: record a snapshot, no diff
    python adr_change_monitor.py              # later runs: report changes, update snapshot
    python adr_change_monitor.py --dry-run    # report changes but DON'T update the snapshot
    python adr_change_monitor.py --data DIR   # override the data dir (default: DATA_DIR below)
    python adr_change_monitor.py --state DIR  # override where snapshots are kept
(--data and --state defaults can also come from settings.json next to this file, which
install.bat writes.) Exits 1 when none of ADR's tables could be read.

Run it on a schedule (Task Scheduler / cron); each run prints what changed since the
previous run and appends the same report to <state>/changes.log.
"""
import argparse
import datetime
import hashlib
import json
import os
import struct
import sys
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

    idx = data.find(b'\x00\x01\x00\x02\x00\x03\x00', 0x80)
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
}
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
    if key_col not in names:
        key_col = names[0]
    ki = names.index(key_col)
    out = {}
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
    if prev is None:
        report.append(f"[{tbl}] baseline recorded ({len(current)} rows)")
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
# history.txt: everything in one file, one line per event, oldest first, so it
# reads top to bottom. changes.log keeps the full per-run reports.
# ============================================================================= #
HISTORY = "history.txt"
HISTORY_STATE = "history_state.json"   # last run time, last day header, unwritten lines
BACKFILL_DAYS = 90                     # new history.txt: logins from this far back
OPEN_SESSION_MAX = datetime.timedelta(hours=24)
NAMES = {
    "Alinhamentos.DB": "Alinhamento",
    "Linha Alinhamento.DB": "Linha de alinhamento",
    "Playlist.DB": "Playlist",
    "Musica1.DB": "Música",
    "Jingles.DB": "Jingle",
    "Spots.DB": "Spot",
    "GSpots.DB": "Gestão de spots",
    "Config.DB": "Configuração",
}
HISTORY_INTRO = """\
ADR change history: logins, logouts and every change to ADR's tables, oldest first.

How to read it:
  14:18:02            exact time (logins and logouts)
  14:15-14:30         ADR doesn't record when an edit was made: it happened in this window
  Joana               ADR recorded who did it
  Joana?              ADR didn't record who did it; Joana was the one logged in then
  (nobody logged in)  ADR itself, or someone not logged in to Gestão
Logins and logouts go back {days} days, from ADR's own session history.
Edits are tracked from {start}, when this file was started.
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


def item_text(tbl, rec, align_names):
    """A row as a person would name it, e.g. "Artist - Song" or "Show" (2026-12-13 15:00)."""
    if tbl in ("Musica1.DB", "Jingles.DB", "Spots.DB"):
        name = " - ".join(p for p in (_g(rec, "Interprete"), _g(rec, "Tema")) if p)
        return f'"{name or _g(rec, "Nome ficheiro")}"'
    if tbl == "Alinhamentos.DB":
        when = _join(_g(rec, "Data"), _g(rec, "Hora"))
        return _join(f'"{_g(rec, "Nome")}"', f"({when})" if when else "")
    if tbl == "Playlist.DB":
        when = _join(_g(rec, "Data"), _g(rec, "Hora"))
        return _join(f'"{_g(rec, "Nome Alinhamento")}"', f"({when})" if when else "")
    if tbl == "Linha Alinhamento.DB":
        return f'"{_g(rec, "Nome ficheiro") or _g(rec, "Tema")}"'
    if tbl == "GSpots.DB":
        who = " - ".join(p for p in (_g(rec, "ANUNCIANTE"), _g(rec, "PRODUTO")) if p)
        return _join(f'"{who}"', f"spot {_g(rec, 'N_SPOT')}" if _g(rec, "N_SPOT") else "",
                     f"({_g(rec, 'NOME_FICH')})" if _g(rec, "NOME_FICH") else "")
    return "ADR settings"


def alignment_of(rec, align_names):
    aid = _g(rec, "ID Alinhamento")
    return f'"{align_names[aid]}"' if aid in align_names else f"#{aid or '?'}"


def field_changes(diffs, n=6):
    parts = [f"{c}: {_clip(o)} -> {_clip(nv)}" for c, o, nv in diffs[:n]]
    if len(diffs) > n:
        parts.append(f"+{len(diffs) - n} more")
    return "; ".join(parts)


def edit_events(found, candidates):
    """[(who, text)] for the table changes of one run."""
    align_names = {}
    for rows in (found.get("Alinhamentos.DB", {}).get("prev_rows", {}),
                 found.get("rows", {}).get("Alinhamentos.DB", {})):
        for k, rec in rows.items():
            align_names[k] = _g(rec, "Nome")
    out = []
    for tbl in STATE_TABLES:
        f = found.get(tbl)
        if not f:
            continue
        name = NAMES.get(tbl, tbl)

        def who(rec):
            u = str(rec.get("Utilizador", "")).strip()
            return u or candidates

        if tbl == "Linha Alinhamento.DB":
            # A whole alignment gets many lines at once: one event per alignment and action.
            for action, prep, recs in (("added", "to", f["added"]), ("removed", "from", f["removed"]),
                                       ("changed", "in", [n for _, n, _ in f["changed"]])):
                groups = {}
                for rec in recs:
                    w = candidates if action == "removed" else who(rec)
                    groups.setdefault((alignment_of(rec, align_names), w), []).append(rec)
                for (align, w), grp in groups.items():
                    if len(grp) == 1:
                        text = f"{name}: {action} {item_text(tbl, grp[0], align_names)} {prep} {align}"
                        if action == "changed":
                            d = next(d for _, n, d in f["changed"] if n is grp[0])
                            text += f": {field_changes(d)}"
                    else:
                        files = ", ".join(item_text(tbl, r, align_names) for r in grp[:4])
                        more = f" +{len(grp) - 4} more" if len(grp) > 4 else ""
                        text = f"{name}: {action} {len(grp)} lines {prep} {align}: {files}{more}"
                    out.append((w, text))
            continue
        for rec in f["added"]:
            out.append((who(rec), f"{name}: added {item_text(tbl, rec, align_names)}"))
        for rec in f["removed"]:
            out.append((candidates, f"{name}: removed {item_text(tbl, rec, align_names)}"))
        for old, new, d in f["changed"]:
            out.append((who(new), f"{name}: changed {item_text(tbl, new, align_names)}: {field_changes(d)}"))
    return out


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
    if st.get("last_run"):
        try:
            return datetime.datetime.fromisoformat(st["last_run"])
        except ValueError:
            pass
    p = os.path.join(state_dir, SESSION_TABLE + ".json")
    if os.path.exists(p):
        return datetime.datetime.fromtimestamp(os.path.getmtime(p)).replace(microsecond=0)
    return None


def update_history(state_dir, found, now, prev_run, dry_run):
    st_path = os.path.join(state_dir, HISTORY_STATE)
    st = load_json(st_path) or {}
    path = os.path.join(state_dir, HISTORY)
    starting = not st and not os.path.exists(path)
    spans = session_spans(found.get("sessions", {}))
    events = []   # (sort time, clock, who, text)

    # Logins and logouts: exact times.
    if starting:
        since = now - datetime.timedelta(days=BACKFILL_DAYS)
        session_recs = [rec for u, t_in, _, rec in spans if t_in >= since]
    else:
        session_recs = found.get("logins", []) + found.get("logouts", [])
    seen = set()
    for rec in session_recs:
        user = str(rec.get("Utilizador", "")).strip() or "?"
        prog = str(rec.get("Programa", "")).strip()
        t_in = _dt(rec, "DataEntrada", "HoraEntrada")
        t_out = _dt(rec, "DataSaida", "HoraSaida")
        key = id(rec)
        if key in seen:
            continue
        seen.add(key)
        new_login = starting or any(rec is r for r in found.get("logins", []))
        if t_in and new_login:
            events.append((t_in, f"{t_in:%H:%M:%S}", user, f"logged in{' to ' + prog if prog else ''}"))
        if t_out and (t_in is None or t_out >= t_in):
            mins = int((t_out - t_in).total_seconds() // 60) if t_in else None
            took = f" (after {mins // 60}h{mins % 60:02d})" if mins is not None else ""
            events.append((t_out, f"{t_out:%H:%M:%S}", user, f"logged out{took}"))

    # Edits: ADR keeps no edit time, so they are placed at the end of the window.
    start = prev_run if prev_run and prev_run < now else None
    candidates = maybe(users_during(spans, start or now, now))
    clock = _clock(start, now)
    for w, text in edit_events(found, candidates):
        events.append((now, clock, w, text))

    events.sort(key=lambda e: e[0])
    lines = []
    if starting:
        lines.append(HISTORY_INTRO.format(days=BACKFILL_DAYS, start=f"{now:%Y-%m-%d %H:%M}"))
    last_day = st.get("last_day", "")
    for t, clk, w, text in events:
        day = t.strftime("%Y-%m-%d")
        if day != last_day:
            lines.append(f"\n---- {t:%A} {day} " + "-" * 50)
            last_day = day
        lines.append(f"{clk:<19} {w:<24} {text}")

    if dry_run:
        if events:
            print("\nhistory.txt would get:\n" + "\n".join(lines))
        return
    pending = st.get("pending", []) + lines
    if pending:
        try:
            # utf-8-sig on a new file: Notepad on older Windows then shows the accents right.
            with open(path, "a", encoding="utf-8-sig" if not os.path.exists(path) else "utf-8") as f:
                f.write("\n".join(pending) + "\n")
            pending = []
        except OSError:
            pass   # e.g. open in Excel on another PC: kept, written by the next run
    os.makedirs(state_dir, exist_ok=True)
    tmp = st_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"last_run": now.isoformat(), "last_day": last_day, "pending": pending}, f,
                  ensure_ascii=False, indent=1)
    os.replace(tmp, st_path)


def run(data_dir, state_dir, baseline, dry_run):
    now_dt = datetime.datetime.now().replace(microsecond=0)
    now = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    report = [f"===== ADR change report  {now} =====",
              f"data:  {data_dir}"]

    found = {}
    prev_run = None if baseline else previous_run_time(state_dir)
    diff_session(data_dir, state_dir, baseline, dry_run, report, found)
    read_ok = 0
    for tbl, cfg in STATE_TABLES.items():
        read_ok += diff_state_table(data_dir, state_dir, tbl, cfg, baseline, dry_run, report, found)
    if not read_ok:
        report.append("ERROR: none of ADR's tables could be read. Can this PC open the data folder?")

    body = [ln for ln in report[2:] if ln.strip()]
    only_baseline = all("baseline recorded" in ln for ln in body) if body else True
    active = users_during(session_spans(found.get("sessions", {})), prev_run or now_dt, now_dt)
    if not baseline and not only_baseline and active:
        report.append(f"[context] users logged in during this window: {', '.join(active)}")
    if baseline:
        report.append("(baseline only — run again later to see changes)")
    elif only_baseline:
        report.append("No changes since the last run.")

    text = "\n".join(report)
    print(text)   # a no-op under pythonw.exe (no console), where changes.log is the output
    if not dry_run:
        append_log(state_dir, text)
    if read_ok:
        update_history(state_dir, found, now_dt, prev_run, dry_run)
    return bool(read_ok)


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
    ap = argparse.ArgumentParser(description="Read-only 'what changed' monitor for ADR tables.")
    ap.add_argument("--data", default=data_dir, help=f"ADR DATA dir (default: {data_dir})")
    ap.add_argument("--state", default=state_dir, help=f"local snapshot dir (default: {state_dir})")
    ap.add_argument("--baseline", action="store_true", help="record a snapshot without diffing")
    ap.add_argument("--dry-run", action="store_true", help="report changes but don't update the snapshot")
    args = ap.parse_args()

    try:  # so Portuguese names (Gestão, Produção) render on a cp1252 console
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    try:
        ok = run(args.data, args.state, args.baseline, args.dry_run)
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
