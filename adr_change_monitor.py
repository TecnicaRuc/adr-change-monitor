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


def diff_state_table(data_dir, state_dir, tbl, cfg, baseline, dry_run, report):
    path = os.path.join(data_dir, tbl)
    try:
        names, current = read_table(path, cfg["key"])
    except FileNotFoundError:
        report.append(f"[{tbl}] not found at {path} — skipped")
        return False
    except Exception as e:
        report.append(f"[{tbl}] read error: {e} — skipped")
        return False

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

    if not dry_run:
        save_state(state_dir, tbl, snap)
    return True


def diff_session(data_dir, state_dir, baseline, dry_run, report):
    path = os.path.join(data_dir, SESSION_TABLE)
    try:
        names, current = read_table(path, "Id")
    except Exception as e:
        report.append(f"[{SESSION_TABLE}] read error: {e} — skipped")
        return []

    def when(rec, dk, hk):
        return f"{dec_value(dk, rec.get(dk))} {dec_value(hk, rec.get(hk))}".strip()

    open_now = {k: rec for k, rec in current.items()
                if not str(rec.get("DataSaida", "")).strip()}
    active_users = sorted({str(rec.get("Utilizador", "")).strip()
                           for rec in open_now.values() if str(rec.get("Utilizador", "")).strip()})

    prev = None if baseline else load_state(state_dir, SESSION_TABLE)
    if prev is None:
        report.append(f"[{SESSION_TABLE}] baseline recorded ({len(current)} sessions)")
    else:
        prev_ids = set(prev.get("ids", []))
        prev_open = set(prev.get("open", []))
        logins = [k for k in current if k not in prev_ids]
        logouts = [k for k in prev_open if k in current and k not in open_now]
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
    return active_users


def run(data_dir, state_dir, baseline, dry_run):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report = [f"===== ADR change report  {now} =====",
              f"data:  {data_dir}"]

    active = diff_session(data_dir, state_dir, baseline, dry_run, report)
    read_ok = 0
    for tbl, cfg in STATE_TABLES.items():
        read_ok += diff_state_table(data_dir, state_dir, tbl, cfg, baseline, dry_run, report)
    if not read_ok:
        report.append("ERROR: none of ADR's tables could be read. Can this PC open the data folder?")

    body = [ln for ln in report[2:] if ln.strip()]
    only_baseline = all("baseline recorded" in ln for ln in body) if body else True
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
