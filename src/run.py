#!/usr/bin/env python3
"""
run.py — orchestratore per GitHub Actions
─────────────────────────────────────────
Scarica le gare GB da Racing Post con rpscrape-community (ritmo "umano")
e le importa nel DB tramite il bridge rp_import.php.

Modalità (variabile d'ambiente RP_MODE):
  daily     → le gare di IERI (ora inglese): risultati definitivi e BSP Betfair già pubblicate
  backfill  → archivio: il giorno mancante più recente tra ARCHIVE_START e l'altro ieri,
              procedendo all'indietro (RP_BACKFILL_DAYS giorni per esecuzione, default 1)

Altre variabili:
  RP_DATE            AAAA-MM-GG: elabora solo questa data (lancio manuale)
  RP_NO_DELAY        "true": salta l'attesa casuale iniziale
  RP_BACKFILL_DAYS   giorni di archivio per esecuzione (default 1)
  GITHUB_EVENT_NAME  impostata da GitHub: l'attesa casuale si fa solo per i lanci programmati

Stato in state/state.json (salvato nel repository dal workflow dopo ogni esecuzione):
  done      { data: "ok" | "nessuna_gara" | "bsp_scarse" }   giorni completati
  attempts  { data: n }                                        tentativi falliti (errore o BSP scarse)
  skipped   { data: motivo }                                   giorni abbandonati dopo 3 errori
  history   ultime esecuzioni

Exit code del processo:
  0 = ok (anche "nessun giorno da fare")
  1 = almeno un giorno in errore
  4 = Racing Post blocca le richieste (HTTP 406): il job risulta fallito e GitHub ti avvisa
"""

import csv
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

# ── Configurazione ────────────────────────────────────────────
ROOT          = Path(__file__).resolve().parent.parent
FORK          = ROOT / 'fork'
FORK_SCRIPTS  = FORK / 'scripts'
STATE_FILE    = ROOT / 'state' / 'state.json'
IMPORTER      = ROOT / 'src' / 'rp_csv_importer.py'

ARCHIVE_START        = date(2026, 5, 28)   # primo giorno mancante nel DB
MAX_ATTEMPTS         = 3                   # dopo 3 tentativi falliti il giorno viene accettato/saltato
BSP_MIN_PCT          = 0                   # controllo BSP disattivato (dati Betfair non scaricati); 80 per riattivarlo
START_DELAY_MINUTES  = (0, 100)            # attesa casuale prima di iniziare (solo lanci programmati)
PAUSE_BETWEEN_DAYS   = (600, 1200)         # se si fanno più giorni in un lancio: 10-20 minuti tra l'uno e l'altro
SCRAPE_TIMEOUT       = 4 * 3600            # limite di sicurezza per una singola giornata
HISTORY_KEEP         = 60

UK = ZoneInfo('Europe/London')

EXIT_OK, EXIT_ERROR, EXIT_NO_RACES, EXIT_LOW_BSP, EXIT_BLOCKED = 0, 1, 2, 3, 4
RESULT_LABEL = {
    EXIT_OK:       'ok',
    EXIT_ERROR:    'errore',
    EXIT_NO_RACES: 'nessuna gara',
    EXIT_LOW_BSP:  'BSP scarse',
    EXIT_BLOCKED:  'BLOCCO 406',
}

BLOCK_PATTERN    = re.compile(r'PersistentBlockError|blocked \(status')
PROGRESS_PATTERN = re.compile(r'\d+%\|')


# ── Utilità ───────────────────────────────────────────────────
def log(msg):
    print(f'[{datetime.now(UK):%Y-%m-%d %H:%M:%S} UK] {msg}', flush=True)


def write_summary(lines):
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if not path:
        return
    with open(path, 'a', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')


def load_state():
    if STATE_FILE.exists():
        with open(STATE_FILE, encoding='utf-8') as f:
            state = json.load(f)
    else:
        state = {}
    state.setdefault('done', {})
    state.setdefault('attempts', {})
    state.setdefault('skipped', {})
    state.setdefault('history', [])
    return state


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state['done']     = dict(sorted(state['done'].items()))
    state['attempts'] = dict(sorted(state['attempts'].items()))
    state['skipped']  = dict(sorted(state['skipped'].items()))
    state['history']  = state['history'][-HISTORY_KEEP:]
    tmp = STATE_FILE.with_suffix('.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.write('\n')
    tmp.replace(STATE_FILE)


def parse_date(text):
    return datetime.strptime(text.strip(), '%Y-%m-%d').date()


# ── Scelta delle date ─────────────────────────────────────────
def dates_to_process(mode, state, today_uk):
    manual = os.environ.get('RP_DATE', '').strip()
    if manual:
        return [parse_date(manual)]

    if mode == 'daily':
        return [today_uk - timedelta(days=1)]

    if mode == 'backfill':
        per_run = max(1, int(os.environ.get('RP_BACKFILL_DAYS', '1') or 1))
        result = []
        d = today_uk - timedelta(days=2)
        while d >= ARCHIVE_START and len(result) < per_run:
            key = d.isoformat()
            if key not in state['done'] and key not in state['skipped']:
                result.append(d)
            d -= timedelta(days=1)
        return result

    raise SystemExit(f'RP_MODE non valido: {mode!r} (usare daily o backfill)')


def archive_progress(state, today_uk):
    end = today_uk - timedelta(days=2)
    total = (end - ARCHIVE_START).days + 1
    closed = sum(
        1 for k in list(state['done']) + list(state['skipped'])
        if ARCHIVE_START <= parse_date(k) <= end
    )
    return closed, max(total, 0)


# ── Scraping di una giornata ──────────────────────────────────
def clean_previous_files(d):
    stamp = d.strftime('%Y_%m_%d')
    csv_path = FORK / 'data' / 'region' / 'gb' / 'all' / f'{stamp}.csv'
    for p in (csv_path, csv_path.with_suffix('.csv.gz')):
        if p.exists():
            p.unlink()
    cache = FORK / '.cache'
    if cache.exists():
        for p in cache.rglob(f'*{stamp}*'):
            if p.is_file():
                p.unlink()
    return csv_path


def scrape(d):
    """Ritorna (codice, righe, righe_con_bsp, percorso_csv)."""
    default_csv = clean_previous_files(d)

    cmd = [sys.executable, 'human_rpscrape.py', '-d', d.strftime('%Y/%m/%d'), '-r', 'gb']
    log(f'Scraping {d.isoformat()} ...')
    try:
        proc = subprocess.run(
            cmd, cwd=FORK_SCRIPTS, capture_output=True, text=True,
            timeout=SCRAPE_TIMEOUT, encoding='utf-8', errors='replace',
        )
        output = (proc.stdout or '') + '\n' + (proc.stderr or '')
        returncode = proc.returncode
    except subprocess.TimeoutExpired as e:
        output = (e.stdout or '') if isinstance(e.stdout, str) else ''
        log(f'ERRORE: scraping oltre il limite di {SCRAPE_TIMEOUT // 3600} ore')
        return EXIT_ERROR, 0, 0, None

    lines = [l for l in output.replace('\r', '\n').split('\n')
             if l.strip() and not PROGRESS_PATTERN.search(l)]
    for l in lines[-25:]:
        print('    ' + l)

    if BLOCK_PATTERN.search(output):
        log('BLOCCO: Racing Post rifiuta le richieste (HTTP 406).')
        return EXIT_BLOCKED, 0, 0, None

    if returncode != 0 or 'Traceback' in output:
        log(f'ERRORE scraping (exit code {returncode})')
        return EXIT_ERROR, 0, 0, None

    m = re.search(r'OUTPUT_CSV=(\S+)', output)
    csv_path = Path(m.group(1)) if m else default_csv
    if not csv_path.is_absolute():
        csv_path = (FORK_SCRIPTS / csv_path).resolve()

    if not csv_path.exists():
        log('Nessun CSV prodotto: nessuna gara in questa data.')
        return EXIT_NO_RACES, 0, 0, None

    with open(csv_path, encoding='utf-8', errors='replace') as f:
        rows = list(csv.DictReader(f))
    n_rows = len(rows)
    n_bsp = sum(1 for r in rows if (r.get('bsp') or '').strip())
    log(f'CSV: {csv_path.name}  partenti {n_rows}, con BSP {n_bsp}')

    if n_rows == 0:
        return EXIT_NO_RACES, 0, 0, None
    return EXIT_OK, n_rows, n_bsp, csv_path


def import_csv(csv_path):
    log('Import nel DB tramite bridge ...')
    proc = subprocess.run([sys.executable, str(IMPORTER), str(csv_path)], cwd=ROOT)
    return proc.returncode


def process_date(d):
    code, rows, bsp, csv_path = scrape(d)
    if code != EXIT_OK:
        return code, rows, bsp

    rc = import_csv(csv_path)
    if rc == 2:
        return EXIT_NO_RACES, rows, bsp
    if rc != 0:
        log(f'ERRORE import (exit code {rc})')
        return EXIT_ERROR, rows, bsp

    if BSP_MIN_PCT > 0 and bsp * 100 < rows * BSP_MIN_PCT:
        log(f'ATTENZIONE: BSP su {bsp}/{rows} partenti (sotto il {BSP_MIN_PCT}%): giorno da riprovare più avanti.')
        return EXIT_LOW_BSP, rows, bsp
    return EXIT_OK, rows, bsp


def record_result(state, d, code):
    key = d.isoformat()
    if code == EXIT_OK:
        state['done'][key] = 'ok'
        state['attempts'].pop(key, None)
        state['skipped'].pop(key, None)
    elif code == EXIT_NO_RACES:
        state['done'][key] = 'nessuna_gara'
        state['attempts'].pop(key, None)
        state['skipped'].pop(key, None)
    elif key in state['done'] and code in (EXIT_LOW_BSP, EXIT_ERROR):
        pass    # giorno già completato in precedenza (es. rilancio manuale): non si declassa
    elif code == EXIT_LOW_BSP:
        n = state['attempts'].get(key, 0) + 1
        state['attempts'][key] = n
        if n >= MAX_ATTEMPTS:
            state['done'][key] = 'bsp_scarse'      # dati importati, BSP incomplete: si accetta
            state['attempts'].pop(key, None)
    elif code == EXIT_ERROR:
        n = state['attempts'].get(key, 0) + 1
        state['attempts'][key] = n
        if n >= MAX_ATTEMPTS:
            state['skipped'][key] = f'errore dopo {n} tentativi'
            state['attempts'].pop(key, None)
    # EXIT_BLOCKED: nessun tentativo conteggiato, si riprova semplicemente più avanti


# ── Main ──────────────────────────────────────────────────────
def main():
    mode = os.environ.get('RP_MODE', 'daily').strip() or 'daily'
    state = load_state()

    scheduled = os.environ.get('GITHUB_EVENT_NAME') == 'schedule'
    no_delay = os.environ.get('RP_NO_DELAY', '').lower() in ('1', 'true', 'yes')
    if scheduled and not no_delay:
        wait = random.uniform(*START_DELAY_MINUTES) * 60
        log(f'Attesa casuale di {wait / 60:.0f} minuti prima di iniziare ...')
        time.sleep(wait)

    today_uk = datetime.now(UK).date()
    dates = dates_to_process(mode, state, today_uk)

    log(f'Modalità: {mode}   date: {[d.isoformat() for d in dates] or "nessuna"}')

    results = []
    final_exit = 0

    for i, d in enumerate(dates):
        if i > 0:
            pause = random.uniform(*PAUSE_BETWEEN_DAYS)
            log(f'Pausa di {pause / 60:.0f} minuti prima del giorno successivo ...')
            time.sleep(pause)

        code, rows, bsp = process_date(d)
        record_result(state, d, code)
        results.append((d, code, rows, bsp))
        state['history'].append({
            'run_at': datetime.now(UK).strftime('%Y-%m-%d %H:%M'),
            'mode': mode,
            'date': d.isoformat(),
            'result': RESULT_LABEL[code],
            'rows': rows,
            'bsp': bsp,
        })
        save_state(state)

        if code == EXIT_BLOCKED:
            final_exit = EXIT_BLOCKED
            break
        if code == EXIT_ERROR:
            final_exit = EXIT_ERROR

    save_state(state)

    closed, total = archive_progress(state, today_uk)
    summary = [
        f'## rpscrape — {mode}',
        '',
        '| Data | Esito | Partenti | Con BSP |',
        '|---|---|---|---|',
    ]
    for d, code, rows, bsp in results:
        summary.append(f'| {d.isoformat()} | {RESULT_LABEL[code]} | {rows} | {bsp} |')
    if not results:
        summary.append('| — | nessun giorno da elaborare | | |')
    summary += [
        '',
        f'**Archivio:** {closed} / {total} giorni completati '
        f'({ARCHIVE_START.isoformat()} → {(today_uk - timedelta(days=2)).isoformat()})',
    ]
    if state['skipped']:
        summary.append(f'**Giorni saltati dopo {MAX_ATTEMPTS} errori:** ' + ', '.join(state['skipped']))
    write_summary(summary)

    print('\n'.join(summary))
    sys.exit(final_exit)


if __name__ == '__main__':
    main()
