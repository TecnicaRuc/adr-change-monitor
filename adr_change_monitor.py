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
# history.txt: everything in one file, oldest first, grouped by day: logins and
# logouts, each alignment at its air time, and every change, with who did it;
# then everything programmed from now on. It is rebuilt each run from events.jsonl
# (one event per line, only ever appended). changes.log keeps the full reports.
# ============================================================================= #
HISTORY = "history.txt"
EVENTS = "events.jsonl"
HISTORY_STATE = "history_state.json"   # last run time, alignments shown up to when
BACKFILL_DAYS = 90                     # new history: logins and alignments this far back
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
}
HISTORY_INTRO = """\
ADR history: logins, programmed alignments and every change to ADR, oldest first.
Rebuilt every 15 minutes; the last part lists everything programmed from now on.

How to read it:
  14:18:02            exact time (logins, logouts, alignments going on air)
  14:15-14:30         ADR doesn't record when an edit was made: it happened in this window
  Joana               ADR recorded who did it
  Joana?              ADR didn't record who did it; Joana was the one logged in then
  (nobody logged in)  ADR itself, or someone not logged in to Gestão
  ON AIR              an alignment's programmed start, with what's in it and who added it
Logins and alignments go back {days} days, from what ADR still has.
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
        self.now = rows.get("Alinhamentos.DB", {})
        self.prev = a.get("prev_rows", {})
        self.lines = self._by_alignment(rows.get("Linha Alinhamento.DB", {}))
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
    return "ADR settings"


def edit_events(found, candidates):
    """[(who, text, more lines)] for the table changes of one run."""
    al = Alignments(found)
    out = []
    a = found.get("Alinhamentos.DB", {"added": [], "removed": [], "changed": []})
    added_ids = {_g(r, "Id") for r in a["added"]}
    removed_ids = {_g(r, "Id") for r in a["removed"]}

    l = found.get("Linha Alinhamento.DB") or {"added": [], "removed": [], "changed": []}
    items_changed = {_g(r, "ID Alinhamento") for r in l["added"] + l["removed"]} | \
                    {_g(n, "ID Alinhamento") for _, n, _ in l["changed"]}

    # Alignments: one event each, with what's in them.
    for rec in a["added"]:
        aid = _g(rec, "Id")
        out.append((al.programmer(aid, rec) or candidates, f"programmed {al.title(aid, rec)}",
                    item_lines(al.lines_of(aid))))
    now = datetime.datetime.now()
    for rec in a["removed"]:
        t = air_time(rec)
        if t and t < now:   # ADR deletes alignments once they've aired (ApagaAlinhamento)
            out.append(("ADR", f"cleared aired alignment {al.title(_g(rec, 'Id'), rec)}", []))
        else:
            out.append((candidates, f"removed alignment {al.title(_g(rec, 'Id'), rec)}", []))
    for old, new, d in a["changed"]:
        aid = _g(new, "Id")
        if aid in items_changed and {c for c, _, _ in d} <= {"Tempo", "TempoMS"}:
            continue   # just the new length, shown with the items below
        out.append((str(new.get("Utilizador", "")).strip() or candidates,
                    f"changed alignment {al.title(aid, new)}: {field_changes(d)}", []))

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
                out.append((who, f"changed items in {al.title(aid)}: "
                                 f"{plural(n_add)} in, {plural(n_rem)} out", more))
            elif n_add:
                out.append((who, f"added {plural(n_add)} to {al.title(aid)}", item_lines(g["added"])))
            else:
                out.append((candidates, f"removed {plural(n_rem)} from {al.title(aid)}",
                            item_lines(g["removed"])))
        groups = {}
        for old, new, d in l["changed"]:
            aid = _g(new, "ID Alinhamento")
            w = str(new.get("Utilizador", "")).strip() or candidates
            groups.setdefault((aid, w), []).append(f"{_g(new, 'Nome ficheiro')}: {field_changes(d)}")
        for (aid, w), more in groups.items():
            what = "1 item" if len(more) == 1 else f"{len(more)} items"
            out.append((w, f"changed {what} in {al.title(aid)}", more[:MAX_ITEMS]))

    # Playlist rows mirror alignments: only report those not already covered above.
    p = found.get("Playlist.DB")
    if p:
        covered = added_ids | removed_ids
        for action, recs in (("added", p["added"]), ("removed", p["removed"])):
            for rec in recs:
                if _g(rec, "ID Alinhamento") not in covered:
                    w = candidates if action == "removed" else (str(rec.get("Utilizador", "")).strip()
                                                                or candidates)
                    out.append((w, f"Playlist: {action} {item_text('Playlist.DB', rec)}", []))
        for old, new, d in p["changed"]:
            if (_g(new, "ID Alinhamento") in items_changed
                    and {c for c, _, _ in d} <= {"Hora", "Data"}):
                continue   # start time recalculated after its items changed
            out.append((str(new.get("Utilizador", "")).strip() or candidates,
                        f"Playlist: changed {item_text('Playlist.DB', new)}: {field_changes(d)}", []))

    # Library, jingles, spots, settings.
    for tbl in ("Musica1.DB", "Jingles.DB", "Spots.DB", "GSpots.DB", "Config.DB"):
        f = found.get(tbl)
        if not f:
            continue
        name = NAMES[tbl]
        for rec in f["added"]:
            out.append((candidates, f"{name}: added {item_text(tbl, rec)}", []))
        for rec in f["removed"]:
            out.append((candidates, f"{name}: removed {item_text(tbl, rec)}", []))
        for old, new, d in f["changed"]:
            out.append((candidates, f"{name}: changed {item_text(tbl, new)}: {field_changes(d)}", []))
    return out


def on_air_events(found, since, until):
    """Alignments whose programmed start is in (since, until]."""
    al = Alignments(found)
    out = []
    for aid, rec in al.now.items():
        t = air_time(rec)
        if t and since < t <= until:
            out.append(event(t, f"{t:%H:%M:%S}", al.programmer(aid, rec),
                             f"ON AIR {al.title(aid, rec).split(' for ')[0]}"
                             + (f" ({fmt_len(rec.get('TempoMS'))})" if fmt_len(rec.get('TempoMS')) else ""),
                             item_lines(al.lines_of(aid))))
    return out


def coming_up(found, now):
    al = Alignments(found)
    rows = sorted(((air_time(r), aid, r) for aid, r in al.now.items()
                   if air_time(r) and air_time(r) > now), key=lambda x: x[0])
    out = ["", "=" * 90, f"PROGRAMMED IN ADR FROM NOW ON  (as of {now:%Y-%m-%d %H:%M}: "
           f"{len(rows)} alignments)", "=" * 90]
    day = ""
    starts = [t.replace(microsecond=0) for t, _, _ in rows]
    clashes = sum(1 for i in range(1, len(starts)) if starts[i] == starts[i - 1])
    if clashes:
        out.append(f"!! {clashes} time(s) two alignments are programmed to start at the same time:"
                   " look for CLASH below")
    for i, (t, aid, rec) in enumerate(rows):
        if t.strftime("%Y-%m-%d") != day:
            day = t.strftime("%Y-%m-%d")
            out.append(f"\n---- {t:%A} {day} " + "-" * 50)
        length = fmt_len(rec.get("TempoMS"))
        clash = "   !! CLASH: same start as the one above" if i and starts[i - 1] == starts[i] else ""
        out.append(f"{t:%H:%M:%S}".ljust(COL) + f"{al.programmer(aid, rec):<24} "
                   + _join(f'"{_g(rec, "Nome")}"', f"({length})" if length else "") + clash)
        out += [" " * COL + ln for ln in item_lines(al.lines_of(aid))]
    if not rows:
        out.append("(nothing)")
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
    if st.get("last_run"):
        try:
            return datetime.datetime.fromisoformat(st["last_run"])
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


def update_history(state_dir, found, now, prev_run, dry_run):
    st_path = os.path.join(state_dir, HISTORY_STATE)
    ev_path = os.path.join(state_dir, EVENTS)
    st = load_json(st_path) or {}
    starting = not os.path.exists(ev_path)
    sessions = found.get("sessions", {})
    spans = session_spans(sessions)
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

    # Alignments that went on air since the last run (a new history: the last BACKFILL_DAYS).
    try:
        shown_to = datetime.datetime.fromisoformat(st["aired_through"])
    except (KeyError, ValueError):
        shown_to = now - datetime.timedelta(days=BACKFILL_DAYS)
    new += on_air_events(found, shown_to, now)

    # Edits: ADR keeps no edit time, so they are placed at the end of the window.
    start = prev_run if prev_run and prev_run < now else None
    candidates = maybe(users_during(spans, start or now, now))
    clock = _clock(start, now)
    for w, text, more in edit_events(found, candidates):
        new.append(event(now, clock, w, text, more))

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
    st["aired_through"] = now.isoformat()
    tmp = st_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, st_path)

    events = []
    with open(ev_path, "r", encoding="utf-8") as f:
        for ln in f:
            if ln.strip():
                events.append(json.loads(ln))
    started = st.get("started", now.isoformat())[:16].replace("T", " ")
    text = render(events, HISTORY_INTRO.format(days=BACKFILL_DAYS, start=started),
                  coming_up(found, now))
    path = os.path.join(state_dir, HISTORY)
    tmp = path + ".tmp"
    # utf-8-sig: Notepad on older Windows then shows the accents right.
    with open(tmp, "w", encoding="utf-8-sig") as f:
        f.write(text)
    try:
        os.replace(tmp, path)
    except OSError:
        pass   # open in a program that locks it (Excel): the next run writes it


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
