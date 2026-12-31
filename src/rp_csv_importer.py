#!/usr/bin/env python3
"""
rp_csv_importer.py  (v3 - dicembre 2026, versione GitHub Actions)
──────────────────────────────────────────────────────────────────
Legge uno o più CSV prodotti da rpscrape(-community) e li invia, una gara alla volta,
al bridge PHP rp_import.php che inserisce/aggiorna rp_races + rp_runners senza duplicati.

Novità v3:
  - URL e secret del bridge letti dalle variabili d'ambiente RP_BRIDGE_URL e RP_BRIDGE_SECRET
    (nel repository pubblico non c'è nessuna credenziale)

Novità v2:
  - invia rp_race_id (ID gara Racing Post) e rp_horse_id (ID cavallo)
  - invia i campi Betfair: bsp, wap, morning_wap, pre_min, pre_max, ip_min, ip_max,
    morning_vol, pre_vol, ip_vol
  - errori leggibili quando il bridge non risponde in JSON (codice HTTP + inizio risposta)
  - nuovi tentativi solo per errori di rete / risposte non JSON 5xx / blocchi temporanei DB
  - segnala i campi che il DB ha ignorato (colonne mancanti)
  - exit code significativi per il cron:
        0 = tutto ok
        1 = almeno una gara in errore, o file non trovati
        2 = nessuna gara nei file (CSV vuoto / giorno senza corse)
  - riga finale "RESULT ..." leggibile dagli script shell

Uso:
    python3 rp_csv_importer.py /percorso/2026_12_14.csv
    python3 rp_csv_importer.py /percorso/cartella/
    python3 rp_csv_importer.py file.csv --url https://altro-server.example/api/rp_import.php

Variabili d'ambiente richieste:
    RP_BRIDGE_URL     indirizzo completo di rp_import.php
    RP_BRIDGE_SECRET  il secret definito in rp_import.php
"""

import csv
import json
import os
import re
import sys
import time
import argparse
from pathlib import Path
from collections import OrderedDict

import requests
from tqdm import tqdm

# ── Configurazione ────────────────────────────────────────────
# Indirizzo e secret del bridge NON sono scritti qui (il repository è pubblico):
# arrivano dalle variabili d'ambiente, impostate dai Secrets di GitHub.
BRIDGE_URL    = os.environ.get('RP_BRIDGE_URL', '').strip()
BRIDGE_SECRET = os.environ.get('RP_BRIDGE_SECRET', '').strip()

DELAY_BETWEEN_RACES = 0.05   # secondi tra richieste
MAX_RETRIES         = 3
TIMEOUT             = 30     # secondi timeout HTTP

BETFAIR_FIELDS = (
    'bsp', 'wap', 'morning_wap',
    'pre_min', 'pre_max', 'ip_min', 'ip_max',
    'morning_vol', 'pre_vol', 'ip_vol',
)

TEMPORARY_DB_ERRORS = ('Deadlock', 'Lock wait timeout', 'server has gone away')

SHOW_PROGRESS = sys.stderr.isatty()   # niente barre di avanzamento nei log del cron


# ── Pulizia valori ────────────────────────────────────────────
def clean(value):
    v = value.strip() if value else ''
    return None if v in ('', '–', '-') else v

def clean_int(value):
    v = clean(value)
    if v is None:
        return None
    try:
        return int(float(v))
    except (ValueError, TypeError):
        return None

def clean_float(value):
    v = clean(value)
    if v is None:
        return None
    try:
        return float(v)
    except (ValueError, TypeError):
        return None

def clean_dist_f(value):
    """Converte '8f', '8.5f', '10' in float. Rimuove la f finale."""
    v = clean(value)
    if v is None:
        return None
    v = v.rstrip('fF').strip()
    try:
        return float(v)
    except (ValueError, TypeError):
        return None

def extract_country(horse_name):
    """'Expert Agent (GB)' → ('Expert Agent', 'GB')"""
    match = re.search(r'\(([A-Z]{2,4})\)\s*$', horse_name or '')
    if match:
        country = match.group(1)
        name = horse_name[:match.start()].strip()
        return name, country
    return (horse_name or '').strip(), None

def parse_class(value):
    """'Class 5' → 5  |  '' → None"""
    v = clean(value)
    if v is None:
        return None
    m = re.search(r'(\d+)', v)
    return int(m.group(1)) if m else None


# ── Raggruppamento CSV per gara ───────────────────────────────
def group_rows_by_race(rows):
    """
    Raggruppa le righe del CSV per gara: per race_id Racing Post se presente,
    altrimenti per (date, course, off).
    Ritorna lista di dict: {'race': {...}, 'runners': [...]}
    """
    races = OrderedDict()
    for row in rows:
        rp_id = clean(row.get('race_id'))
        key = ('id', rp_id) if rp_id else ('dco', row.get('date'), row.get('course'), row.get('off'))
        races.setdefault(key, []).append(row)

    result = []
    for runners_rows in races.values():
        first = runners_rows[0]

        race = {
            'race_date':   clean(first.get('date')),
            'rp_race_id':  clean_int(first.get('race_id')),
            'region':      clean(first.get('region')),
            'course':      clean(first.get('course')),
            'off_time':    clean(first.get('off')),
            'race_name':   clean(first.get('race_name')),
            'race_type':   clean(first.get('type')),
            'race_class':  parse_class(first.get('class', '')),
            'pattern':     clean(first.get('pattern')),
            'rating_band': clean(first.get('rating_band')),
            'age_band':    clean(first.get('age_band')),
            'sex_rest':    clean(first.get('sex_rest')),
            'dist':        clean(first.get('dist')),
            'dist_f':      clean_dist_f(first.get('dist_f')),
            'dist_m':      clean_int(first.get('dist_m')),
            'going':       clean(first.get('going')),
            'surface':     clean(first.get('surface')),
            'ran':         clean_int(first.get('ran')),
        }

        runners = []
        for r in runners_rows:
            horse_name, horse_country = extract_country(r.get('horse', ''))
            runner = {
                'num':          clean_int(r.get('num')),
                'pos':          clean(r.get('pos')),
                'draw':         clean_int(r.get('draw')),
                'ovr_btn':      clean_float(r.get('ovr_btn')),
                'btn':          clean_float(r.get('btn')),
                'rp_horse_id':  clean_int(r.get('horse_id')),
                'horse':        horse_name,
                'horse_country':horse_country,
                'age':          clean_int(r.get('age')),
                'sex':          clean(r.get('sex')),
                'lbs':          clean_int(r.get('lbs')),
                'headgear':     clean(r.get('hg')),
                'race_time':    clean(r.get('time')),
                'secs':         clean_float(r.get('secs')),
                'dec_odds':     clean_float(r.get('dec')),
                'jockey':       clean(r.get('jockey')),
                'trainer':      clean(r.get('trainer')),
                'prize':        clean_float(r.get('prize')),
                'official_rtg': clean_int(r.get('or')),
                'rpr':          clean_int(r.get('rpr')),
                'ts':           clean_int(r.get('ts')),
                'sire':         clean(r.get('sire')),
                'dam':          clean(r.get('dam')),
                'damsire':      clean(r.get('damsire')),
                'owner':        clean(r.get('owner')),
                'comment':      clean(r.get('comment')),
            }
            for f in BETFAIR_FIELDS:
                runner[f] = clean_float(r.get(f))
            runners.append(runner)

        result.append({'race': race, 'runners': runners})

    return result


# ── Invio al bridge ───────────────────────────────────────────
def send_race(race_data, bridge_url):
    payload = {
        'secret':  BRIDGE_SECRET,
        'action':  'import',
        'race':    race_data['race'],
        'runners': race_data['runners'],
    }
    body = json.dumps(payload)
    last = {'error': 'nessun tentativo eseguito'}

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.post(
                bridge_url,
                data=body,
                headers={'Content-Type': 'application/json'},
                timeout=TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            last = {'error': f'rete: {e}'}
            if attempt < MAX_RETRIES:
                time.sleep(2 * attempt)
            continue

        try:
            result = resp.json()
        except ValueError:
            text = resp.text or ''
            last = {'error': f'HTTP {resp.status_code}, risposta non JSON '
                             f'({len(text)} byte): {text[:200]!r}'}
            if resp.status_code >= 500 and attempt < MAX_RETRIES:
                time.sleep(2 * attempt)
                continue
            return False, last

        if isinstance(result, dict) and result.get('status') == 'ok':
            return True, result

        last = result if isinstance(result, dict) else {'error': repr(result)[:200]}
        # Errore restituito dal bridge in JSON: si riprova solo se è un blocco temporaneo
        # del DB (deadlock / lock wait). Gli altri errori sono definitivi: inutile ripetere.
        message = str(last.get('message', '')) if isinstance(last, dict) else ''
        temporary = any(t in message for t in TEMPORARY_DB_ERRORS)
        if temporary and attempt < MAX_RETRIES:
            time.sleep(2 * attempt)
            continue
        return False, last

    return False, last


# ── Import di un singolo file CSV ─────────────────────────────
def import_csv(csv_path, bridge_url):
    stats = {'ok': 0, 'err': 0, 'runners': 0, 'bsp': 0}
    path = Path(csv_path)

    with open(path, encoding='utf-8', errors='replace') as f:
        rows = list(csv.DictReader(f))

    if not rows:
        print(f'  ⚠ File vuoto: {path.name}')
        return stats

    races = group_rows_by_race(rows)
    ignored_race, ignored_runner = set(), set()

    for race_data in tqdm(races, desc=path.name, unit='race', disable=not SHOW_PROGRESS):
        success, result = send_race(race_data, bridge_url)
        if success:
            stats['ok'] += 1
            stats['runners'] += len(race_data['runners'])
            stats['bsp'] += sum(1 for r in race_data['runners'] if r.get('bsp') is not None)
            ignored_race.update(result.get('ignored_race_fields') or [])
            ignored_runner.update(result.get('ignored_runner_fields') or [])
        else:
            stats['err'] += 1
            course   = race_data['race'].get('course', '?')
            off_time = race_data['race'].get('off_time', '?')
            print(f'  ✗ Errore {race_data["race"].get("race_date")} {course} {off_time}: {result}')
        time.sleep(DELAY_BETWEEN_RACES)

    if ignored_race:
        print(f'  ⚠ Campi gara ignorati dal DB (colonna assente): {sorted(ignored_race)}')
    if ignored_runner:
        print(f'  ⚠ Campi partente ignorati dal DB (colonna assente): {sorted(ignored_runner)}')

    return stats


# ── Main ──────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description='Importa CSV rpscrape nel DB via bridge PHP')
    parser.add_argument('paths', nargs='+', help='File CSV o cartella')
    parser.add_argument('--url', default=BRIDGE_URL, help='URL bridge PHP (override)')
    args = parser.parse_args()

    bridge_url = (args.url or '').strip()

    if not bridge_url or not BRIDGE_SECRET:
        print('ERRORE: mancano RP_BRIDGE_URL e/o RP_BRIDGE_SECRET (Secrets del repository).')
        print('RESULT races_ok=0 races_err=0 runners=0 bsp=0 files_missing=0')
        sys.exit(1)

    csv_files = []
    missing = 0
    for p in args.paths:
        path = Path(p)
        if path.is_dir():
            csv_files.extend(sorted(path.glob('*.csv')))
        elif path.is_file():
            csv_files.append(path)
        else:
            found = sorted(path.parent.glob(path.name))
            if found:
                csv_files.extend(found)
            else:
                print(f'  ✗ File non trovato: {p}')
                missing += 1

    if not csv_files:
        print('Nessun file CSV trovato.')
        print('RESULT races_ok=0 races_err=0 runners=0 bsp=0 files_missing=%d' % missing)
        sys.exit(1)

    print(f'Bridge: {bridge_url}')
    print(f'File da importare: {len(csv_files)}')
    print('─' * 50)

    tot = {'ok': 0, 'err': 0, 'runners': 0, 'bsp': 0}

    for csv_file in csv_files:
        s = import_csv(csv_file, bridge_url)
        for k in tot:
            tot[k] += s[k]
        status = '✓' if s['err'] == 0 and s['ok'] > 0 else '⚠'
        print(f'  {status} {csv_file.name}: {s["ok"]} gare OK, {s["err"]} errori, '
              f'{s["runners"]} partenti, BSP {s["bsp"]}/{s["runners"]}')

    print('─' * 50)
    print(f'TOTALE: {tot["ok"]} gare importate, {tot["err"]} errori, '
          f'{tot["runners"]} partenti, BSP {tot["bsp"]}/{tot["runners"]}')
    print(f'RESULT races_ok={tot["ok"]} races_err={tot["err"]} runners={tot["runners"]} '
          f'bsp={tot["bsp"]} files_missing={missing}')

    if tot['err'] > 0 or missing > 0:
        sys.exit(1)
    if tot['ok'] == 0:
        sys.exit(2)
    sys.exit(0)


if __name__ == '__main__':
    main()
