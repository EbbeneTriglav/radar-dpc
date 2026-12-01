#!/usr/bin/env python3
"""
snow_collect.py — neve a terra e precipitazione TOTALE STIMATA (pioggia + neve).

PERCHE'
  Il pluviometro di Oga S.Colombano (Cepina, 2300 m, ARPA 8010) non misura la
  neve: sugli storici 1995-2026, nei giorni con >=10 cm di neve fresca e
  Tmedia < -2 C segna 0 mm nel 60% dei casi e in media ~0,15 mm per cm di neve
  nuova (atteso ~1 mm/cm). In inverno la "pioggia osservata" a Cepina e' quindi
  molto sottostimata. Qui si archiviano altezza neve e temperatura della
  stazione neve di riferimento, VALDISOTTO VAL POLA RTU 004/5 (ARPA staz. 82,
  2114 m, stessa valle: HS 73, T 26; scelta dell'utente 01/12/2026), e si stima
  l'acqua della neve fresca. Il pluviometro di riferimento resta Oga (8010);
  quello di Val Pola (22) e' archiviato a parte (pp2) per confronto.

METODO (tutto cio' che segue e' una STIMA, etichettata *_stima nei file)
  1. HS orario = mediana delle misure dell'ora; poi mediana mobile su 5 ore
     (toglie il rumore del sensore a ultrasuoni e i picchi falsi fino a 2 ore,
     come quelli visti a Cancano il 30/11-01/12/2026).
  2. Neve fresca HN: si segue un riferimento; se HS supera il riferimento di
     almeno NOISE_CM (3 cm, > rumore tipico +-1 cm del sensore) la crescita e' neve nuova (HN += HS - rif, rif = HS); se HS
     scende (assestamento/fusione) il riferimento scende con lui. Crescite con
     T oraria > T_SNOW_MAX_C sono scartate (pioggia non alza il manto: e' rumore).
     L'assestamento durante la nevicata non si vede -> HN e' un valore MINIMO.
  3. Densita' neve fresca (kg/m3) da temperatura dell'aria:
       T <= 0 C: Hedstrom & Pomeroy (1998)  rho = 67.92 + 51.25*exp(T/2.59)
       T >  0 C: rho = min(119.17 + 20*T, 200)   (raccordo continuo a 0 C)
     T mancante -> rho = RHO_DEFAULT (100), dichiarato in colonna rho_source.
  4. SWE (mm) = HN (cm) * rho / 100      (1 cm a 100 kg/m3 = 1 mm)
  5. Precipitazione totale stimata = max(pluviometro, SWE) sulla stessa
     finestra (giorno o episodio): il massimo e non la somma, perche' il
     pluviometro coglie in parte la neve (fusione nell'imbuto) e la somma la
     conterebbe due volte. Limite dichiarato: neve caduta nell'imbuto che fonde
     giorni dopo puo' comparire come "pioggia" in un giorno senza nevicata.

OUTPUT
  archive/data/<area>_snow_hourly.csv
    ts_utc,hs_cm,t_c,pp_mm,n_hs,n_t,n_pp,hn_cm_stima,rho_kgm3_stima,
    swe_mm_stima,rho_source,pp2_mm,n_pp2
  archive/data/ground_snow_daily.csv   (giorno UTC)
    date_utc,area_name,hs_cm_end,t_mean_c,pp_mm,hn_cm_stima,swe_mm_stima,
    ptot_mm_stima,hours_hs,hours_pp,updated_at_utc
    pp_mm / swe_mm_stima / ptot_mm_stima vuoti se le ore coperte sono < 90%:
    un dato mancante resta mancante, non diventa zero. ASSUNZIONE dichiarata: il
    sensore neve e' spento d'estate; se HS manca ma la T media del giorno e'
    >= T_NO_SNOW_C (5 C) si assume che non nevichi e ptot = pluviometro
    (colonna ptot_method = 'solo_pluviometro'; altrimenti 'pluviometro+neve').

ESECUZIONE
  Ogni run ricalcola gli ultimi REFRESH_DAYS giorni (ARPA pubblica in ritardo)
  e in piu' recupera all'indietro fino a BACKFILL_CHUNKS blocchi da CHUNK_DAYS
  giorni, finche' non arriva a SNOW_BACKFILL_FROM (default 2026-05-15, inizio
  del buco rispetto agli storici di dati_idro). Il recupero va avanti da solo,
  run dopo run: niente rilanci manuali. Solo stdlib.
"""

import csv
import math
import os
import sys
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ground_collect import ARPA_SOLAR, DATA, SOCRATA, _socrata_get, log  # noqa: E402

# area -> sensori ARPA della stessa stazione
SNOW_SENSORS = {
    # neve e temperatura: Val Pola (82, 2114 m); pluviometro: Oga (835, 2300 m);
    # pp2 = pluviometro di Val Pola, solo per confronto (non entra nel totale)
    'cepina': {'name': 'Val Pola + Oga', 'hs': '73', 't': '26', 'pp': '8010', 'pp2': '22'},
}
NOISE_CM = 3.0          # crescita minima di HS (sul riferimento) contata come neve
T_SNOW_MAX_C = 2.0      # sopra questa T oraria una crescita di HS non e' neve
RHO_DEFAULT = 100.0     # kg/m3 se manca la temperatura
RHO_MAX = 200.0
T_NO_SNOW_C = 5.0      # HS assente e T media giorno >= 5 C -> nessuna nevicata (assunzione)
COVER_MIN = 0.9         # quota minima di ore coperte per dare un totale
PP_STEP_PER_HOUR = 6    # pluviometro a passo 10'
REFRESH_DAYS = 4
WARMUP_H = 48           # ore prima della finestra per inizializzare il riferimento
CHUNK_DAYS = 20         # 20 g a 10' = 2880 righe/sensore (< limite 5000 per chiamata)
BACKFILL_CHUNKS = int(os.environ.get('SNOW_BACKFILL_CHUNKS', '3'))
BACKFILL_FROM = date.fromisoformat(os.environ.get('SNOW_BACKFILL_FROM', '2026-05-15'))

HOURLY_FIELDS = ['ts_utc', 'hs_cm', 't_c', 'pp_mm', 'n_hs', 'n_t', 'n_pp',
                 'hn_cm_stima', 'rho_kgm3_stima', 'swe_mm_stima', 'rho_source', 'pp2_mm', 'n_pp2']
DAILY_FILE = DATA / 'ground_snow_daily.csv'
DAILY_FIELDS = ['date_utc', 'area_name', 'hs_cm_end', 't_mean_c', 'pp_mm', 'hn_cm_stima',
                'swe_mm_stima', 'ptot_mm_stima', 'ptot_method', 'hours_hs', 'hours_pp', 'updated_at_utc']


# ── Fisica (funzioni pure, testate in tests/test_snow.py) ────────────────────
def rho_fresh(t_c):
    """Densita' neve fresca (kg/m3) da T aria (C). None -> RHO_DEFAULT."""
    if t_c is None:
        return RHO_DEFAULT
    if t_c <= 0:
        return 67.92 + 51.25 * math.exp(t_c / 2.59)
    return min(119.17 + 20.0 * t_c, RHO_MAX)


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2)


SMOOTH_H = 5


def smooth3(hs, k=SMOOTH_H):
    """Mediana mobile centrata su k ore (default 5); None dove l'ora non ha misure."""
    out, h = [], k // 2
    for i, v in enumerate(hs):
        if v is None:
            out.append(None)
            continue
        out.append(_median([x for x in hs[max(0, i - h):i + h + 1] if x is not None]))
    return out


def new_snow(hs, temps):
    """HN orario (cm) da HS orario lisciato. Ritorna lista allineata (None se HS manca)."""
    ref, out = None, []
    for v, t in zip(hs, temps):
        if v is None:
            out.append(None)
            continue
        hn = 0.0
        if ref is None:
            ref = v
        elif v - ref >= NOISE_CM:
            if t is None or t <= T_SNOW_MAX_C:
                hn = v - ref
            ref = v
        elif v < ref:
            ref = v
        out.append(hn)
    return out


# ── Dati ARPA ────────────────────────────────────────────────────────────────
def fetch_values(sensor_id, start, end):
    """[(datetime UTC, valore)] — a differenza di fetch_socrata tiene anche i
    valori negativi (temperature); scarta solo -999 (dato mancante ARPA)."""
    out, cur = [], start
    while cur < end:
        nxt = min(cur + timedelta(days=CHUNK_DAYS), end)
        where = ("data >= '%s' AND data < '%s'"
                 % (cur.astimezone(ARPA_SOLAR).strftime('%Y-%m-%dT%H:%M:%S'),
                    nxt.astimezone(ARPA_SOLAR).strftime('%Y-%m-%dT%H:%M:%S')))
        qs = urllib.parse.urlencode({'idsensore': sensor_id, '$where': where,
                                     '$order': 'data', '$limit': 5000})
        for row in _socrata_get(f'{SOCRATA}?{qs}'):
            try:
                ts = datetime.fromisoformat(str(row.get('data') or '')[:19])
                v = float(row.get('valore'))
            except (TypeError, ValueError):
                continue
            if v > -900:
                out.append((ts.replace(tzinfo=ARPA_SOLAR).astimezone(timezone.utc), v))
        cur = nxt
        time.sleep(2)
    return out


def hour_key(ts):
    return ts.replace(minute=0, second=0, microsecond=0)


def build_hourly(start, end, hs_pts, t_pts, pp_pts, pp2_pts=()):
    """Righe orarie [start, end). start deve includere il warm-up."""
    b_hs, b_t, b_pp, b_pp2 = {}, {}, {}, {}
    for pts, b in ((hs_pts, b_hs), (t_pts, b_t), (pp_pts, b_pp), (pp2_pts, b_pp2)):
        for ts, v in pts:
            b.setdefault(hour_key(ts), []).append(v)
    hours = []
    h = hour_key(start)
    while h < end:
        hours.append(h)
        h += timedelta(hours=1)
    hs_raw = [_median([x for x in b_hs.get(h, []) if x >= 0]) for h in hours]
    temps = [(sum(b_t[h]) / len(b_t[h])) if b_t.get(h) else None for h in hours]
    hs_s = smooth3(hs_raw)
    hn = new_snow(hs_s, temps)
    rows = []
    for i, h in enumerate(hours):
        pp = b_pp.get(h, [])
        pp_ok = [x for x in pp if x >= 0]
        r = {'ts_utc': h.isoformat().replace('+00:00', 'Z'),
             'hs_cm': '' if hs_s[i] is None else f'{hs_s[i]:.1f}',
             't_c': '' if temps[i] is None else f'{temps[i]:.1f}',
             'pp_mm': f'{sum(pp_ok):.1f}' if pp_ok else '',
             'n_hs': len(b_hs.get(h, [])), 'n_t': len(b_t.get(h, [])), 'n_pp': len(pp_ok),
             'hn_cm_stima': '', 'rho_kgm3_stima': '', 'swe_mm_stima': '', 'rho_source': ''}
        pp2 = [x for x in b_pp2.get(h, []) if x >= 0]
        r['pp2_mm'], r['n_pp2'] = (f'{sum(pp2):.1f}' if pp2 else ''), len(pp2)
        if hn[i] is not None:
            rho = rho_fresh(temps[i])
            r['hn_cm_stima'] = f'{hn[i]:.1f}'
            r['rho_kgm3_stima'] = f'{rho:.0f}' if hn[i] > 0 else ''
            r['swe_mm_stima'] = f'{hn[i] * rho / 100:.1f}'
            r['rho_source'] = ('' if hn[i] == 0 else
                               'Hedstrom-Pomeroy' if temps[i] is not None else 'default_100')
        rows.append(r)
    return rows


def daily_from_hourly(area, hourly, now_iso, today):
    """Totali per giorno UTC dalle righe orarie (dict ts_utc -> riga)."""
    days = {}
    for ts, r in hourly.items():
        days.setdefault(ts[:10], []).append(r)
    out = []
    for d, rs in sorted(days.items()):
        rs.sort(key=lambda r: r['ts_utc'])
        n_exp = 24
        if d == today:
            n_exp = max(1, len(rs))
        hs_rows = [r for r in rs if r['swe_mm_stima'] != '']
        pp_rows = [r for r in rs if r['pp_mm'] != '' and int(r['n_pp']) >= PP_STEP_PER_HOUR - 1]
        tt = [float(r['t_c']) for r in rs if r['t_c'] != '']
        hs_last = next((r['hs_cm'] for r in reversed(rs) if r['hs_cm'] != ''), '')
        hs_ok = len(hs_rows) >= COVER_MIN * n_exp
        pp_ok = len(pp_rows) >= COVER_MIN * n_exp
        swe = sum(float(r['swe_mm_stima']) for r in hs_rows) if hs_ok else None
        pp = sum(float(r['pp_mm']) for r in pp_rows) if pp_ok else None
        t_mean = sum(tt) / len(tt) if len(tt) >= COVER_MIN * n_exp else None
        ptot, method = None, ''
        if pp is not None and swe is not None:
            ptot, method = max(pp, swe), 'pluviometro+neve'
        elif pp is not None and not hs_rows and t_mean is not None and t_mean >= T_NO_SNOW_C:
            ptot, method = pp, 'solo_pluviometro'
        out.append({
            'date_utc': d, 'area_name': area, 'hs_cm_end': hs_last,
            't_mean_c': f'{sum(tt) / len(tt):.1f}' if tt else '',
            'pp_mm': '' if pp is None else f'{pp:.1f}',
            'hn_cm_stima': f'{sum(float(r["hn_cm_stima"]) for r in hs_rows):.1f}' if hs_ok else '',
            'swe_mm_stima': '' if swe is None else f'{swe:.1f}',
            'ptot_mm_stima': '' if ptot is None else f'{ptot:.1f}', 'ptot_method': method,
            'hours_hs': len(hs_rows), 'hours_pp': len(pp_rows), 'updated_at_utc': now_iso,
        })
    return out


# ── I/O ──────────────────────────────────────────────────────────────────────
def read_rows(path, key):
    if not path.exists():
        return {}
    with path.open(newline='', encoding='utf-8') as fh:
        return {tuple(r[k] for k in key) if isinstance(key, tuple) else r[key]: r
                for r in csv.DictReader(fh)}


def write_rows(path, fields, rows):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w', newline='', encoding='utf-8') as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({f: r.get(f, '') for f in fields})
    tmp.replace(path)


def windows_to_do(existing, now):
    """Finestre [start, end) da (ri)calcolare: refresh recente + backfill all'indietro."""
    end = hour_key(now) + timedelta(hours=1)
    wins = [(end - timedelta(days=REFRESH_DAYS), end)]
    first = min(existing) if existing else None
    lo = datetime.combine(BACKFILL_FROM, datetime.min.time(), tzinfo=timezone.utc)
    cur = (datetime.fromisoformat(first.replace('Z', '+00:00')) if first
           else wins[0][0])
    for _ in range(BACKFILL_CHUNKS):
        if cur <= lo:
            break
        s = max(lo, cur - timedelta(days=CHUNK_DAYS))
        wins.append((s, cur))
        cur = s
    return wins


def main():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    now_iso = now.isoformat().replace('+00:00', 'Z')
    daily = read_rows(DAILY_FILE, ('date_utc', 'area_name'))
    changed = False
    for area, s in SNOW_SENSORS.items():
        hfile = DATA / f'{area}_snow_hourly.csv'
        hourly = read_rows(hfile, 'ts_utc')
        for w0, w1 in windows_to_do(hourly, now):
            f0 = w0 - timedelta(hours=WARMUP_H)
            try:
                hs = fetch_values(s['hs'], f0, w1)
                tt = fetch_values(s['t'], f0, w1)
                pp = fetch_values(s['pp'], f0, w1)
                pp2 = fetch_values(s['pp2'], f0, w1) if s.get('pp2') else []
            except Exception as exc:
                log(f'  {area} {w0:%Y-%m-%d}..{w1:%Y-%m-%d}: Socrata non risponde '
                    f'({type(exc).__name__}) - righe esistenti invariate')
                continue
            rows = build_hourly(f0, w1, hs, tt, pp, pp2)
            n = 0
            for r in rows:
                if r['ts_utc'] >= w0.isoformat().replace('+00:00', 'Z'):
                    hourly[r['ts_utc']] = r
                    n += 1
            changed = True
            hn = sum(float(r['hn_cm_stima'] or 0) for r in rows[WARMUP_H:])
            log(f'  {area} ({s["name"]}) {w0:%Y-%m-%d}..{w1:%Y-%m-%d}: HS {len(hs)}, T {len(tt)}, '
                f'PP {len(pp)} misure -> {n} ore, neve fresca stimata {hn:.0f} cm')
        if not hourly:
            continue
        write_rows(hfile, HOURLY_FIELDS, [hourly[k] for k in sorted(hourly)])
        for r in daily_from_hourly(area, hourly, now_iso, now.date().isoformat()):
            daily[(r['date_utc'], area)] = r
    if not changed:
        log('Nessun dato neve aggiornato.')
        return 0
    write_rows(DAILY_FILE, DAILY_FIELDS, [daily[k] for k in sorted(daily)])
    log(f'ground_snow_daily.csv: {len(daily)} righe.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
