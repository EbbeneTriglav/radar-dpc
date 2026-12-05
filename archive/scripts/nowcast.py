#!/usr/bin/env python3
"""
nowcast.py — Nowcasting radar DPC per le aree di studio.

Gira ogni 60 minuti (workflow nowcast.yml). Per ogni area monitorata:
  1. Scarica SRI (mm/h istantanea) — 2 frame consecutivi per il moto
  2. Scarica SRT1 (cumulata 1h) e CUM3 (cumulata 3h)
  3. Maschera due anelli buffer (5 km e 10 km dal BORDO del poligono)
  4. Calcola max SRI / SRT1 nei buffer e confronta con le soglie
  5. Localizza la cella più intensa (pixel max) → distanza e direzione dal bacino
  6. Stima vettore di spostamento confrontando 2 frame SRI consecutivi
  7. Stima probabilità di arrivo sul bacino (direzione del moto vs posizione)
  8. Se trigger: invia email + Telegram, logga in events.csv (level nowcast_*)
  9. SEMPRE: mergia osservazioni nowcast in last_observations.json (heartbeat)

Soglie (uguali per tutte le aree):
  SRI (mm/h):  warning 10, alarm 15, emergency 25
  SRT1 (mm/1h): warning 8, alarm 15, emergency 20

Segnale riportato: mm/h (SRI) + mm cumulati 3h (CUM3).
"""

import csv
import io
import json
import logging
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from pathlib import Path

import numpy as np
import rasterio
import rasterio.mask
import requests
from pyproj import Transformer
from shapely.geometry import Polygon, Point, mapping
from shapely.ops import transform as shp_transform

from area_private import apply_private, msg_label

# ─── Config ──────────────────────────────────────────────────────────────────
DPC_API = 'https://radar-api.protezionecivile.it'
UA = 'radar-dpc-nowcast/1.0'
HTTP_TIMEOUT = 30

# Ruolo del radar ARPA per area (verifica ott-2026, episodi vs pluviometro):
#   'or'     -> ARPA affidabile (Ruspino, r≈0.7): allerta se DPC OPPURE ARPA supera soglia
#   'backup' -> ARPA non affidabile (Cepina, r≈0.1-0.3, fascio schermato): decide il
#               radar DPC SRI; ARPA entra SOLO se l'SRI non è disponibile o è vecchio.
ARPA_ROLE = {'ruspino': 'or', 'cepina': 'backup'}
SRI_MAX_AGE_MIN = 20   # oltre questa età il frame SRI è considerato non disponibile
BUFFERS_KM = [5, 10]               # doppio anello dal bordo poligono
SRI_THRESHOLDS = [                 # mm/h istantanea
    {'level': 'warning',   'value': 10, 'icon': '🌧️'},
    {'level': 'alarm',     'value': 15, 'icon': '⛈️'},
    {'level': 'emergency', 'value': 25, 'icon': '⚡'},
]


def _ring_thresholds(area, key, default, name):
    """Soglie della pre-allerta anelli da `monitoring.<key>` in areas.json ({livello: mm/h}, livelli ammessi
    warning/alarm/emergency), altrimenti `default`."""
    cfg = (area.get('monitoring') or {}).get(key)
    if not isinstance(cfg, dict) or not cfg:
        return default
    icons = {t['level']: t['icon'] for t in SRI_THRESHOLDS}
    try:
        out = [{'level': lv, 'value': (int(float(v)) if float(v).is_integer() else float(v)), 'icon': icons[lv]}
               for lv, v in cfg.items() if lv in icons]
    except (TypeError, ValueError):
        out = []
    if not out:
        log.warning(f"{area.get('label', area.get('name'))}: {key} non valido, uso {name}")
        return default
    return sorted(out, key=lambda t: t['value'])


def ring_sri_thresholds(area):
    """Soglie SRI della pre-allerta anelli: `monitoring.prealert_ring_sri_mmh`, altrimenti SRI_THRESHOLDS (10/15/25).
    Ruspino e Scarperia 20/25 dal 04/11/2026 (troppi avvisi senza cella sull'area a 10 mm/h)."""
    return _ring_thresholds(area, 'prealert_ring_sri_mmh', SRI_THRESHOLDS, '10/15/25')


def ring_srt1_thresholds(area):
    """Soglie SRT1 della pre-allerta anelli: `monitoring.prealert_ring_srt1_mmh`, altrimenti SRT1_THRESHOLDS (8/15/20).
    Tutte le aree 15/20 dal 12/2026 (novembre 2026: 13 pre-allerte su 46 dall'SRT1 a 8 mm/h)."""
    return _ring_thresholds(area, 'prealert_ring_srt1_mmh', SRT1_THRESHOLDS, '8/15/20')


# Soglie di cumulata EVENTO (mm) per gli aggiornamenti in diretta durante un
# evento attivo: si notifica al superamento di ciascuna, una sola volta.
# Configurabile via env CUM_EVENT_MILESTONES="20,40,60,80,100".
CUM_EVENT_MILESTONES = sorted(
    int(x) for x in os.environ.get('CUM_EVENT_MILESTONES', '20,40,60,80,100').split(',') if x.strip()
)
SRT1_THRESHOLDS = [                # mm/1h
    {'level': 'warning',   'value': 8,  'icon': '🌧️'},
    {'level': 'alarm',     'value': 15, 'icon': '⛈️'},
    {'level': 'emergency', 'value': 20, 'icon': '⚡'},
]

TM_PROJ = '+proj=tmerc +lat_0=42 +lon_0=12.5 +k=1 +x_0=0 +y_0=0 +datum=WGS84 +units=m +no_defs'
_to_tm   = Transformer.from_crs('EPSG:4326', TM_PROJ, always_xy=True)
_to_wgs  = Transformer.from_crs(TM_PROJ, 'EPSG:4326', always_xy=True)

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s', datefmt='%H:%M:%S')
log = logging.getLogger('nowcast')

EVENT_HEADERS = [
    'event_timestamp_utc', 'area_name', 'level', 'threshold_mm',
    'observed_mm_mean', 'observed_mm_max', 'product', 'observation_timestamp_utc',
    'forecast_max_6h_mm', 'notified_email', 'notified_telegram', 'note',
]

_session = requests.Session()
_session.headers.update({'User-Agent': UA, 'Accept': '*/*'})


# ─── HTTP helper ─────────────────────────────────────────────────────────────
def _http(method, url, **kw):
    kw.setdefault('timeout', HTTP_TIMEOUT)
    for attempt in range(3):
        try:
            r = _session.request(method, url, **kw)
            if r.status_code < 500:
                return r
        except Exception as e:
            log.warning(f'  HTTP {method} fail {attempt+1}: {e}')
        time.sleep(2 * (attempt + 1))
    return None


# ─── Prodotti radar DPC ──────────────────────────────────────────────────────
def get_last_products(product_type, n=2):
    """
    Ritorna gli ultimi n timestamp (ms) disponibili per il prodotto.

    L'API DPC (findLastProductByType) restituisce solo l'ULTIMO prodotto.
    Per ottenere n frame calcoliamo i timestamp precedenti usando il periodo
    di aggiornamento del prodotto (es. PT5M per SRI → ogni 5 minuti).
    """
    r = _http('GET', f'{DPC_API}/findLastProductByType',
              params={'type': product_type})
    if not r or not r.ok:
        log.warning(f'  findLastProductByType({product_type}) fallito: '
                    f'status={r.status_code if r else "None"}')
        return []

    data = r.json()
    items = data.get('lastProducts', [])
    if not items:
        log.warning(f'  findLastProductByType({product_type}): nessun prodotto')
        return []

    latest_ts = items[0]['time']
    period_str = items[0].get('period', 'PT5M')

    # Parsing ISO-8601 durata → minuti  (PT5M → 5, PT1H → 60, PT60M → 60)
    m_h = re.search(r'(\d+)H', period_str)
    m_m = re.search(r'(\d+)M', period_str)
    step_min = (int(m_h.group(1)) * 60 if m_h else 0) + \
               (int(m_m.group(1)) if m_m else 0)
    if step_min == 0:
        step_min = 5  # fallback SRI default

    step_ms = step_min * 60 * 1000
    timestamps = [latest_ts - i * step_ms for i in range(n)]

    ts_labels = [datetime.fromtimestamp(t / 1000, tz=timezone.utc).strftime('%H:%M:%S') for t in timestamps]
    log.info(f'  {product_type}: ultimo={ts_labels[0]}, periodo={period_str}, '
             f'timestamps richiesti={ts_labels}')

    return timestamps


def download_tiff(product_type, ts_ms):
    """Scarica il GeoTIFF per un prodotto e timestamp specifici."""
    r = _http('POST', f'{DPC_API}/downloadProduct',
              json={'productType': product_type, 'productDate': ts_ms},
              headers={'Content-Type': 'application/json'})
    if not r or not r.ok:
        log.warning(f'  downloadProduct({product_type}, {ts_ms}) → '
                    f'HTTP {r.status_code if r else "None"}')
        return None
    url = r.json().get('url')
    if not url:
        log.warning(f'  downloadProduct({product_type}, {ts_ms}) → nessun URL nella risposta')
        return None
    rr = _http('GET', url)
    if not rr or not rr.ok or len(rr.content) < 256:
        log.warning(f'  download GeoTIFF {product_type} {ts_ms} → '
                    f'status={rr.status_code if rr else "None"}, '
                    f'size={len(rr.content) if rr else 0}')
        return None
    return rr.content


# ─── Geometria ───────────────────────────────────────────────────────────────
def ring_buffer_tm(polygon_latlon, inner_km, outer_km):
    """Anello buffer (corona) tra inner_km e outer_km dal bordo, in coordinate TM."""
    poly_wgs = Polygon([(lon, lat) for lat, lon in polygon_latlon])
    poly_tm = shp_transform(lambda x, y: _to_tm.transform(x, y), poly_wgs)
    outer = poly_tm.buffer(outer_km * 1000)
    if inner_km <= 0:
        return outer
    inner = poly_tm.buffer(inner_km * 1000)
    return outer.difference(inner)


def stats_in_geom_tm(tiff_bytes, geom_tm):
    """Max + posizione del pixel massimo dentro geom (in TM)."""
    gj = mapping(geom_tm)
    with rasterio.open(io.BytesIO(tiff_bytes)) as src:
        try:
            masked, transform = rasterio.mask.mask(src, [gj], crop=True, nodata=src.nodata)
        except (ValueError, Exception):
            return None
        nodata = src.nodata if src.nodata is not None else -9999
    arr = masked[0]
    valid = (arr != nodata) & np.isfinite(arr) & (arr > -900) & (arr < 10000)
    if not valid.any():
        return {'max': 0.0, 'mean': 0.0, 'max_lat': None, 'max_lon': None}
    vals = arr[valid]
    max_val = float(np.max(vals))
    # posizione pixel max
    ij = np.unravel_index(np.argmax(np.where(valid, arr, -np.inf)), arr.shape)
    row, col = int(ij[0]), int(ij[1])
    x_tm, y_tm = rasterio.transform.xy(transform, row, col)
    lon, lat = _to_wgs.transform(x_tm, y_tm)
    return {'max': max_val, 'mean': float(np.mean(vals)),
            'max_lat': lat, 'max_lon': lon, 'max_xy_tm': (x_tm, y_tm)}


# ─── Stima moto ─────────────────────────────────────────────────────────────
def estimate_motion(tiff_now, tiff_prev, geom_tm, dt_minutes):
    """
    Stima direzione + velocità del moto confrontando il baricentro di riflettività
    di 2 frame SRI consecutivi dentro la geom buffer.
    Ritorna dict con bearing_deg, speed_kmh, compass oppure None.
    """
    def centroid_weighted(tiff):
        gj = mapping(geom_tm)
        with rasterio.open(io.BytesIO(tiff)) as src:
            try:
                m, tr = rasterio.mask.mask(src, [gj], crop=True, nodata=src.nodata)
            except Exception:
                return None
            nd = src.nodata if src.nodata is not None else -9999
        a = m[0]
        valid = (a != nd) & np.isfinite(a) & (a > 0) & (a < 10000)
        if not valid.any() or a[valid].sum() <= 0:
            return None
        rows, cols = np.where(valid)
        w = a[valid]
        r_c = np.average(rows, weights=w)
        c_c = np.average(cols, weights=w)
        x, y = rasterio.transform.xy(tr, r_c, c_c)
        return np.array([x, y])

    c_now = centroid_weighted(tiff_now)
    c_prev = centroid_weighted(tiff_prev)
    if c_now is None or c_prev is None:
        return None
    d = c_now - c_prev  # metri, in TM (x=Est, y=Nord)
    dist_m = float(np.hypot(*d))
    if dist_m < 200:  # spostamento trascurabile
        return {'bearing_deg': None, 'speed_kmh': 0.0, 'compass': 'stazionaria'}
    # bearing: 0=N, 90=E
    bearing = (np.degrees(np.arctan2(d[0], d[1]))) % 360
    speed_kmh = (dist_m / 1000) / (dt_minutes / 60) if dt_minutes > 0 else 0
    return {'bearing_deg': float(bearing), 'speed_kmh': round(speed_kmh, 1),
            'compass': _compass(bearing)}


def _xcorr_motion(frames, xy_tm, lag_frames, win_px, max_shift_px, min_rain, smooth_px=1):
    """
    Spostamento del campo di pioggia tra il frame più recente e quello di `lag_frames` passi
    prima, per cross-correlazione in una finestra di `win_px` pixel centrata su xy_tm (TM).
    `min_rain` (mm/h) azzera la pioggia più debole; `smooth_px` > 1 media su blocchi
    (scala d'insieme). Ritorna dict(bearing_deg, speed_kmh, compass, corr, dt_min) o None.
    `corr` = correlazione normalizzata al picco (0–1): sotto 0.3 il moto non è affidabile.
    """
    if not frames or len(frames) < 2 or not xy_tm:
        return None
    j = min(lag_frames, len(frames) - 1)
    (t0, b0), (t1, b1) = frames[0], frames[j]
    dt_min = abs(t0 - t1) / 60000
    if dt_min <= 0:
        return None
    with rasterio.open(io.BytesIO(b0)) as s0:
        a0 = s0.read(1).astype('float64'); tr = s0.transform
        nd0 = s0.nodata if s0.nodata is not None else -9999
        r, c = s0.index(*xy_tm)
    with rasterio.open(io.BytesIO(b1)) as s1:
        a1 = s1.read(1).astype('float64')
        nd1 = s1.nodata if s1.nodata is not None else -9999
    if a0.shape != a1.shape:
        return None
    for a, nd in ((a0, nd0), (a1, nd1)):
        a[(a == nd) | ~np.isfinite(a) | (a < min_rain) | (a > 10000)] = 0.0
    h = win_px // 2
    r0, r1 = max(0, r - h), min(a0.shape[0], r + h)
    c0, c1 = max(0, c - h), min(a0.shape[1], c + h)
    if r1 - r0 < 24 or c1 - c0 < 24:
        return None
    w0, w1 = a0[r0:r1, c0:c1], a1[r0:r1, c0:c1]
    k = max(1, int(smooth_px))
    if k > 1:                                   # media a blocchi k×k: conta la forma d'insieme
        hh, ww = (w0.shape[0] // k) * k, (w0.shape[1] // k) * k
        w0 = w0[:hh, :ww].reshape(hh // k, k, ww // k, k).mean(axis=(1, 3))
        w1 = w1[:hh, :ww].reshape(hh // k, k, ww // k, k).mean(axis=(1, 3))
        max_shift_px = max(2, max_shift_px // k)
    if w0.sum() <= 0 or w1.sum() <= 0:
        return None
    w0 = w0 - w0.mean(); w1 = w1 - w1.mean()
    norm = float(np.sqrt((w0 ** 2).mean() * (w1 ** 2).mean()))
    if norm <= 0:
        return None
    sh = (2 * w0.shape[0], 2 * w0.shape[1])
    cc = np.fft.fftshift(np.fft.irfft2(np.fft.rfft2(w0, sh) * np.conj(np.fft.rfft2(w1, sh)), sh))
    # media per pixel sovrapposti: senza, la correlazione favorisce gli spostamenti piccoli
    # (meno sovrapposizione = somma più bassa) e la velocità risulta sottostimata
    one = np.ones(w0.shape)
    ov = np.fft.fftshift(np.fft.irfft2(np.fft.rfft2(one, sh) * np.conj(np.fft.rfft2(one, sh)), sh))
    cc = cc / np.maximum(np.round(ov), 1.0)
    cy, cx = sh[0] // 2, sh[1] // 2
    sub = cc[cy - max_shift_px:cy + max_shift_px + 1, cx - max_shift_px:cx + max_shift_px + 1]
    pr, pc = np.unravel_index(np.argmax(sub), sub.shape)
    corr = min(1.0, float(sub[pr, pc] / norm))
    if sub[pr, pc] <= 0:
        return None

    def _par(m1, m0, p1):                       # vertice della parabola per 3 punti
        den = m1 - 2 * m0 + p1
        return 0.0 if den == 0 else 0.5 * (m1 - p1) / den
    dr = pr - max_shift_px + (_par(sub[pr - 1, pc], sub[pr, pc], sub[pr + 1, pc]) if 0 < pr < sub.shape[0] - 1 else 0)
    dc = pc - max_shift_px + (_par(sub[pr, pc - 1], sub[pr, pc], sub[pr, pc + 1]) if 0 < pc < sub.shape[1] - 1 else 0)
    dx_m = dc * k * tr.a                        # colonne → Est
    dy_m = -dr * k * abs(tr.e)                  # righe crescono verso Sud
    dist_m = float(np.hypot(dx_m, dy_m))
    if dist_m < 500 * k:
        return {'bearing_deg': None, 'speed_kmh': 0.0, 'compass': 'stazionaria',
                'corr': round(corr, 2), 'dt_min': round(dt_min)}
    speed = dist_m / 1000 / (dt_min / 60)
    if speed > 130:                             # implausibile: meglio nessuna freccia
        return None
    bearing = float(np.degrees(np.arctan2(dx_m, dy_m)) % 360)
    return {'bearing_deg': bearing, 'speed_kmh': round(speed, 1), 'compass': _compass(bearing),
            'corr': round(corr, 2), 'dt_min': round(dt_min)}


def track_cell_motion(frames, xy_tm, lag_frames=3, win_px=80, max_shift_px=22):
    """
    Moto della CELLA per la pre-allerta: cross-correlazione tra il frame più recente e
    quello di `lag_frames` passi prima (default 3 → 15'), in una finestra ~80 km
    CENTRATA SULLA CELLA (pixel massimo). Sostituisce, per la pre-allerta, il baricentro
    nell'anello di estimate_motion(): con una cella che ENTRA nell'anello il baricentro
    si sposta verso il bordo d'ingresso e la direzione può risultare opposta (test sintetico
    ott-2026: cella verso NE stimata SW). Ritorna dict come estimate_motion o None.
    """
    m = _xcorr_motion(frames, xy_tm, lag_frames, win_px, max_shift_px, min_rain=0.5)
    if not m or m.get('corr', 0) < 0.5:          # celle che nascono/muoiono: correlazione debole
        return None
    if m.get('speed_kmh', 0) > 90:               # oltre ~90 km/h per una cella: quasi certo artefatto
        return None
    m['method'] = 'tracking'
    return m


def cell_motion_reliable(cell, field):
    """La cella si muove in modo coerente con la perturbazione? Le celle possono deviare
    (es. 30–40° a destra del flusso), ma non andare controcorrente né a velocità multiple.
    Caso reale Scarperia 07/10/2026: perturbazione da W 28 km/h, cella stimata verso SE a
    128 km/h = salto su un'altra cella, non moto. Senza moto d'insieme vale solo corr ≥ 0.6."""
    if not cell or cell.get('bearing_deg') is None:
        return cell is not None and cell.get('compass') == 'stazionaria'
    if not field or field.get('bearing_deg') is None:
        return cell.get('corr', 0) >= 0.6
    diff = abs((cell['bearing_deg'] - field['bearing_deg'] + 180) % 360 - 180)
    fs = field.get('speed_kmh') or 0
    return diff <= 90 and cell['speed_kmh'] <= max(2.5 * fs, fs + 40)


def prealert_motion(frames, area, xy_tm):
    """(cella, perturbazione, moto_da_usare). La cella vale solo se coerente; altrimenti si usa
    il moto d'insieme (marcato method='field'). Nessun ripiego sul baricentro nell'anello
    (estimate_motion), che con celle in arrivo dà direzioni sbagliate."""
    cell = field = None
    if frames and len(frames) >= 2:
        try:
            field = track_field_motion(frames, area)
        except Exception as e:
            log.warning(f'  moto perturbazione non stimato: {e}')
        try:
            cell = track_cell_motion(frames, xy_tm)
        except Exception as e:
            log.warning(f'  tracking cella fallito: {e}')
        if cell is not None and not cell_motion_reliable(cell, field):
            log.info(f"  moto cella scartato (incoerente): {cell.get('compass')} {cell.get('speed_kmh')} km/h "
                     f"vs perturbazione {field and field.get('compass')} {field and field.get('speed_kmh')} km/h")
            cell = None
    use = cell or field
    return cell, field, use


def track_field_motion(frames, area, lag_frames=5, win_px=200, max_shift_px=48):
    """
    Moto della PERTURBAZIONE nel suo insieme (scala ~200 km attorno all'area, ultimi 25'):
    stessa cross-correlazione ma su tutto il campo di pioggia ≥ 0.2 mm/h, mediato a blocchi
    di 4 km così pesano le strutture grandi e non la singola cella. Usato per la freccia
    "perturbazione da …" della mappa. Sotto corr 0.3 → None (moto d'insieme non definito).
    """
    pts = area['polygon']
    lat = sum(p[0] for p in pts) / len(pts); lon = sum(p[1] for p in pts) / len(pts)
    m = _xcorr_motion(frames, _to_tm.transform(lon, lat), lag_frames, win_px, max_shift_px,
                      min_rain=0.2, smooth_px=4)
    if not m or m.get('corr', 0) < 0.3:
        return None
    m['method'] = 'field'
    return m


def _compass(deg):
    if deg is None:
        return '?'
    dirs = ['N','NE','E','SE','S','SW','W','NW']
    return dirs[round(deg / 45) % 8]


def arrival_probability(cell_xy_tm, motion, centroid_latlon, buffer_outer_km):
    """
    Stima probabilità che la cella raggiunga il bacino:
    - se la cella si muove VERSO il centroide → prob alta
    - pesata su distanza e velocità
    Heuristica semplice, 0-100%.
    """
    if not motion or motion.get('bearing_deg') is None:
        return None
    cx, cy = _to_tm.transform(centroid_latlon['lon'], centroid_latlon['lat'])
    # vettore cella→centroide
    to_center = np.array([cx - cell_xy_tm[0], cy - cell_xy_tm[1]])
    dist_km = np.hypot(*to_center) / 1000
    if dist_km < 0.1:
        return 95
    # direzione del moto
    b = np.radians(motion['bearing_deg'])
    motion_vec = np.array([np.sin(b), np.cos(b)])  # x=Est(sin), y=Nord(cos)
    to_center_n = to_center / np.linalg.norm(to_center)
    align = float(np.dot(motion_vec, to_center_n))  # -1..1 (1 = punta dritto al centro)
    if align <= 0:
        return max(0, int(10 * (1 - dist_km / (buffer_outer_km + 5))))  # si allontana
    # combina allineamento + vicinanza + velocità
    prox = max(0, 1 - dist_km / (buffer_outer_km + 5))
    speed_factor = min(1, motion['speed_kmh'] / 30)
    prob = 100 * align * (0.5 + 0.5 * prox) * (0.5 + 0.5 * speed_factor)
    return int(max(0, min(100, prob)))


# ─── Notifiche ───────────────────────────────────────────────────────────────
def send_email(subject, text, html=None, to=None):
    h, port = os.environ.get('SMTP_HOST'), int(os.environ.get('SMTP_PORT', '587'))
    u, pw = os.environ.get('SMTP_USER'), os.environ.get('SMTP_PASS')
    if to:
        if isinstance(to, (list, tuple)):
            to = ','.join(to)
    else:
        to = os.environ.get('SMTP_TO')
    if not (h and u and pw and to):
        return 'skipped'
    try:
        msg = MIMEMultipart('alternative')
        msg['Subject'], msg['From'], msg['To'] = subject, u, to
        msg.attach(MIMEText(text, 'plain', 'utf-8'))
        if html: msg.attach(MIMEText(html, 'html', 'utf-8'))
        with smtplib.SMTP(h, port, timeout=20) as s:
            s.starttls(); s.login(u, pw)
            s.sendmail(u, [x.strip() for x in to.split(',')], msg.as_string())
        return 'true'
    except Exception as e:
        log.warning(f'  email fail: {e}'); return 'false'


def send_telegram_photo(jpeg, caption, chat_ids=None):
    """Foto su Telegram (sendPhoto, multipart). Didascalia testo semplice, max 1024 caratteri."""
    tok = os.environ.get('TELEGRAM_TOKEN')
    if chat_ids:
        if isinstance(chat_ids, str):
            chat_ids = [c.strip() for c in chat_ids.split(',') if c.strip()]
    else:
        d = os.environ.get('TELEGRAM_CHAT_ID')
        chat_ids = [d] if d else []
    if not (tok and chat_ids and jpeg):
        return 'skipped'
    n_ok = 0
    for chat in chat_ids:
        try:
            r = _http('POST', f'https://api.telegram.org/bot{tok}/sendPhoto',
                      data={'chat_id': chat, 'caption': caption[:1024]},
                      files={'photo': ('mappa_radar.jpg', jpeg, 'image/jpeg')})
            if r and r.ok:
                n_ok += 1
            else:
                log.warning(f'  telegram foto: HTTP {r.status_code if r else "None"}')
        except Exception as e:
            log.warning(f'  telegram foto fallita: {e}')
    return 'true' if n_ok else 'false'


MCH_MAP_AREAS = ('ruspino', 'cepina')        # coperte dal radar MeteoSwiss (Scarperia no)
MCH_MAP_MAX_AGE_MIN = 25


def _latest_mch_grid(max_age_min=MCH_MAP_MAX_AGE_MIN):
    """Ultimo frame radar MeteoSwiss dallo STAC (open data). None se non disponibile o vecchio."""
    import mch_collect
    now = datetime.now(timezone.utc)
    files = mch_collect.list_rzc(since=now - timedelta(hours=1))
    if not files:
        return None
    t = max(files)
    if (now - t).total_seconds() > max_age_min * 60:
        log.info(f'  MeteoSwiss per la mappa: ultimo frame {t:%H:%M} troppo vecchio')
        return None
    return mch_collect.read_grid(mch_collect.download(files[t])), t


def _send_prealert_map(area, product, hit, signal, cell, field, frames, buf_km, rcpt_tg):
    """Mappa della pre-allerta: radar DPC; per Ruspino/Cepina anche radar MeteoSwiss (album di
    2 foto). Mai eccezioni verso il chiamante: il testo è già partito."""
    if not PREALERT_MAP:
        return 'off'
    try:
        if not frames:
            return 'no-frame'
        import alert_map
        ts_frame = datetime.fromtimestamp(frames[0][0] / 1000, tz=timezone.utc).isoformat().replace('+00:00', 'Z')
        unit = 'mm/h' if product == 'SRI' else 'mm/1h'
        imgs = [alert_map.render_alert_map(
            area, frames[0][1], ts_label=_ts_local(ts_frame), signal=signal, motion=cell,
            buffers_km=BUFFERS_KM, field_motion=field, source='Radar DPC SRI · moti stimati',
            title=f"{msg_label(area)} · Radar DPC · cella entro {buf_km} km · {signal['max']:.0f} {unit}")]
        mch_note = ''
        if area['name'] in MCH_MAP_AREAS:
            try:
                got = _latest_mch_grid()
                if got:
                    g, t = got
                    tsm = t.isoformat().replace('+00:00', 'Z')
                    imgs.append(alert_map.render_alert_map(
                        area, None, ts_label=_ts_local(tsm), signal=signal, motion=cell,
                        buffers_km=BUFFERS_KM, field_motion=field, grid=(g['v'], g['tr'], g['crs'].to_wkt()),
                        source='Fonte: MeteoSwiss · frecce e cerchio dal radar DPC',
                        title=f"{msg_label(area)} · Radar MeteoSwiss"))
                    mch_note = f"2ª immagine: radar MeteoSwiss {_ts_local(tsm)}, stessi riferimenti. "
            except Exception as e:
                log.warning(f'  mappa MeteoSwiss non generata: {e}')
        if field and field.get('bearing_deg') is not None:
            fl = (f"Perturbazione: arriva da {_compass((field['bearing_deg'] + 180) % 360)}, "
                  f"si muove verso {field['compass']} a ~{field['speed_kmh']:.0f} km/h "
                  f"(ultimi {field['dt_min']}', stima). ")
        elif field:
            fl = "Perturbazione: quasi ferma negli ultimi minuti (stima). "
        else:
            fl = "Perturbazione: moto d'insieme non determinabile. "
        cl = "" if cell else "Moto della singola cella non affidabile: freccia sottile omessa. "
        cap = (f"Radar DPC SRI {_ts_local(ts_frame)} — {msg_label(area)}, livello {hit['level']}. " + fl + cl +
               mch_note + "Freccia larga = perturbazione; cerchio = cella più intensa nell'anello; "
               "freccia sottile = suo spostamento stimato in 30'.")
        res = (send_telegram_album(imgs, cap, chat_ids=rcpt_tg) if len(imgs) > 1
               else send_telegram_photo(imgs[0], cap, chat_ids=rcpt_tg))
        log.info(f"  mappa pre-allerta: {' + '.join(f'{len(j) / 1024:.0f} KB' for j in imgs)}, telegram={res}")
        return res
    except Exception as e:
        log.warning(f'  mappa pre-allerta non generata: {e}')
        return 'error'


def send_telegram_album(jpegs, caption, chat_ids=None):
    """Album di foto su Telegram (sendMediaGroup, 2–10 immagini). Didascalia sulla prima."""
    tok = os.environ.get('TELEGRAM_TOKEN')
    if chat_ids:
        if isinstance(chat_ids, str):
            chat_ids = [c.strip() for c in chat_ids.split(',') if c.strip()]
    else:
        d = os.environ.get('TELEGRAM_CHAT_ID')
        chat_ids = [d] if d else []
    if not (tok and chat_ids and jpegs):
        return 'skipped'
    media = [dict({'type': 'photo', 'media': f'attach://p{i}'}, **({'caption': caption[:1024]} if i == 0 else {}))
             for i in range(len(jpegs))]
    n_ok = 0
    for chat in chat_ids:
        try:
            r = _http('POST', f'https://api.telegram.org/bot{tok}/sendMediaGroup',
                      data={'chat_id': chat, 'media': json.dumps(media)},
                      files={f'p{i}': (f'mappa_{i}.jpg', j, 'image/jpeg') for i, j in enumerate(jpegs)})
            if r and r.ok:
                n_ok += 1
            else:
                log.warning(f'  telegram album: HTTP {r.status_code if r else "None"}')
        except Exception as e:
            log.warning(f'  telegram album fallito: {e}')
    return 'true' if n_ok else 'false'


def send_telegram(md, chat_ids=None):
    tok = os.environ.get('TELEGRAM_TOKEN')
    if chat_ids:
        if isinstance(chat_ids, str):
            chat_ids = [c.strip() for c in chat_ids.split(',') if c.strip()]
    else:
        d = os.environ.get('TELEGRAM_CHAT_ID')
        chat_ids = [d] if d else []
    if not (tok and chat_ids):
        return 'skipped'
    n_ok = 0
    for chat in chat_ids:
        try:
            r = _http('POST', f'https://api.telegram.org/bot{tok}/sendMessage',
                      json={'chat_id': chat, 'text': md, 'parse_mode': 'Markdown', 'disable_web_page_preview': True})
            if r and r.ok: n_ok += 1
        except Exception:
            pass
    return 'true' if n_ok else 'false'


# ─── State anti-spam ─────────────────────────────────────────────────────────
def load_state(f):
    if f.exists():
        try: return json.loads(f.read_text())
        except Exception: return {}
    return {}

def save_state(f, st):
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(st, indent=2, sort_keys=True))


# ─── Osservazioni (heartbeat — MERGE con dati esistenti ad OGNI run) ──────
def update_nowcast_obs(file, all_obs):
    """
    Aggiorna last_observations.json MERGENDO i dati nowcast con quelli esistenti.

    Il file è condiviso con altri script (monitor/forecast) che scrivono
    CUM3, SRT1, forecast, ecc. Il nowcast aggiunge/aggiorna SOLO:
      - chiavi globali: _nowcast_last_run_utc, _nowcast_sri_frames, ...
      - per ogni area: area['nowcast'] = { buffers, motion, triggered, ... }
    Tutto il resto (CUM3, SRT1, forecast) viene preservato.
    """
    # Leggi dati esistenti
    existing = {}
    if file.exists():
        try:
            existing = json.loads(file.read_text())
        except Exception:
            existing = {}

    # Aggiorna metadati nowcast (prefisso _nowcast_ per non confliggere)
    existing['_nowcast_last_run_utc'] = all_obs.get('_last_run_utc', '')
    existing['_nowcast_sri_frames'] = all_obs.get('_sri_frames', 0)
    existing['_nowcast_srt1_available'] = all_obs.get('_srt1_available', False)
    existing['_nowcast_cum3_available'] = all_obs.get('_cum3_available', False)

    # Per ogni area, mergia sotto la chiave "nowcast"
    for key, value in all_obs.items():
        if key.startswith('_'):
            continue  # skip metadati, già gestiti sopra
        # key è il nome area (es. "ruspino", "scarperia", "cepina")
        if key not in existing:
            existing[key] = {}
        existing[key]['nowcast'] = value

    # Scrivi il file
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(existing, indent=2, sort_keys=True, ensure_ascii=False))
    area_count = sum(1 for k in all_obs if not k.startswith('_'))
    log.info(f'  last_observations.json aggiornato (nowcast per {area_count} aree, dati esistenti preservati)')


# ─── Composizione messaggi ───────────────────────────────────────────────────
def _arpa_max_mmh(area_name, max_age_min=20):
    """Ritorna l'ultimo max_mmh ARPA per l'area (solo ruspino/cepina), se fresco.
    Serve al trigger in OR con il DPC: se ARPA vede pioggia sopra soglia ma il
    DPC no (sottostima/buco dati), l'allerta parte comunque. Ritorna
    (mmh, age_min) oppure (None, None) se non disponibile/vecchio."""
    if area_name not in ('ruspino', 'cepina'):
        return (None, None)
    try:
        f = Path(__file__).resolve().parents[1] / 'data' / f'{area_name}_arpa.csv'
        if not f.exists():
            return (None, None)
        last = None
        with f.open() as fh:
            for row in csv.DictReader(fh):
                if row.get('location_type') == 'area':
                    last = row
        if not last:
            return (None, None)
        ts = datetime.fromisoformat(last['timestamp_utc'].replace('Z', '+00:00'))
        age_min = (datetime.now(timezone.utc) - ts).total_seconds() / 60
        if age_min > max_age_min:
            return (None, None)
        return (float(last['max_mmh']), age_min)
    except Exception:
        return (None, None)


def _arpa_confirm(area_name, max_age_min=20):
    """Conferma incrociata ARPA per i messaggi nowcast (solo aree con ARPA 'or')."""
    if ARPA_ROLE.get(area_name) != 'or':
        return ''
    try:
        f = Path(__file__).resolve().parents[1] / 'data' / f'{area_name}_arpa.csv'
        if not f.exists():
            return ''
        last = None
        with f.open() as fh:
            rdr = csv.DictReader(fh)
            for row in rdr:
                if row.get('location_type') == 'area':
                    last = row
        if not last:
            return ''
        ts = datetime.fromisoformat(last['timestamp_utc'].replace('Z', '+00:00'))
        age_min = (datetime.now(timezone.utc) - ts).total_seconds() / 60
        if age_min > max_age_min:
            return ''
        mmh = float(last['max_mmh'])
        if mmh >= 0.5:
            return f"ARPA Lombardia conferma: {mmh:.1f} mm/h ({age_min:.0f} min fa)"
        return f"ARPA Lombardia: nessuna pioggia in area ({age_min:.0f} min fa)"
    except Exception:
        return ''


def _ts_local(ts_iso):
    """ISO UTC → stringa locale Europe/Rome leggibile."""
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.fromisoformat(ts_iso.replace('Z', '+00:00'))
        loc = dt.astimezone(ZoneInfo('Europe/Rome'))
        return loc.strftime('%d/%m %H:%M') + (' CEST' if loc.dst() else ' CET')
    except Exception:
        return ts_iso


def _iso_ms(iso):
    """ISO UTC → epoch ms, o None se assente/non parsabile."""
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp() * 1000)
    except Exception:
        return None


def compose(area, product, trigger, signal, motion, prob, buffer_km):
    label, lvl, icon = msg_label(area), trigger['level'], trigger['icon']
    thr, val = trigger['value'], signal['max']
    unit = 'mm/h' if product == 'SRI' else 'mm/1h'
    ts_local = _ts_local(signal['ts_iso'])
    cell_pos = ''
    if signal.get('max_lat'):
        cell_pos = f"Cella max: {signal['max_lat']:.3f}, {signal['max_lon']:.3f}\n"
    mot = ''
    who = 'perturbazione' if (motion or {}).get('method') == 'field' else 'cella'
    if motion:
        if motion.get('compass') == 'stazionaria':
            mot = f"Movimento ({who}): quasi fermo\n"
        elif motion.get('bearing_deg') is not None:
            mot = f"Movimento ({who}): verso {motion['compass']} a ~{motion['speed_kmh']:.0f} km/h (stima)\n"
    prob_str = f"Probabilità arrivo sul bacino: {prob}%\n" if prob is not None else ''
    cum3_str = f"Cumulata 3h attuale nel buffer: {signal.get('cum3_max', 0):.1f} mm\n" if 'cum3_max' in signal else ''

    text = (
        f"{icon} CELLA RADAR IN AVVICINAMENTO — {label} — {lvl.upper()}\n\n"
        f"Rilevata entro {buffer_km} km dal bacino (radar DPC):\n"
        f"  • {product} max: {val:.1f} {unit} (soglia {thr})\n"
        f"  • {cum3_str}"
        f"{cell_pos}{mot}{prob_str}"
        + (f"  • {_arpa}\n" if (_arpa := _arpa_confirm(area['name'])) else '')
        + f"\nRilevazione: {ts_local} (ora italiana)\n"
    )
    md = (
        f"{icon} *CELLA RADAR — {label}*\n"
        f"Livello: *{lvl.upper()}* • entro *{buffer_km} km*\n"
        f"{product} max: *{val:.1f} {unit}* (soglia {thr})\n"
        + (f"Cumulata 3h: *{signal.get('cum3_max',0):.1f} mm*\n" if 'cum3_max' in signal else '')
        + (f"Moto ({who}): {motion['compass']} ~{motion['speed_kmh']:.0f} km/h\n" if motion and motion.get('bearing_deg') is not None else '')
        + (f"Prob. arrivo: *{prob}%*\n" if prob is not None else '')
        + (f"{_arpa}\n" if _arpa else '')
        + f"_{ts_local}_\n"
    )
    subject = f"{icon} {label} — CELLA {lvl.upper()} {product} {val:.0f}{unit} entro {buffer_km}km"
    return subject, text, md


def _eval_cell_on_area(area, sri_frames, srt1_tiff, cum3_tiff, state, now_iso,
                       channels, writer, rcpt_email=None, rcpt_tg=None,
                       sri_threshold=10.0):
    """CELLA SULL'AREA: SRI max dentro il poligono >= soglia.
    Stima permanenza (estensione cella / velocità moto) e pioggia attesa al suolo.
    Quando la cella esce (SRI scende sotto il 50% soglia), invia messaggio di chiusura
    con la cumulata effettivamente caduta. Ritorna True se in stato attivo."""
    name = area['name']
    key = f"{name}:nowcast:cell_on_area"
    st = state.get(key, {'active': False})

    # Geometria dell'area pura (no buffer)
    geom_area = ring_buffer_tm(area['polygon'], 0, 0.001)  # ~poligono puro
    sri_now_ts, sri_now_tiff = sri_frames[0]
    sri_stat = stats_in_geom_tm(sri_now_tiff, geom_area)
    sri_age_min = (datetime.now(timezone.utc).timestamp() * 1000 - sri_now_ts) / 60000
    sri_ok = bool(sri_stat) and sri_age_min <= SRI_MAX_AGE_MIN
    role = ARPA_ROLE.get(name)
    arpa_mmh, arpa_age = _arpa_max_mmh(name)

    arpa_backup = False
    if role == 'backup':
        # ── ARPA solo di riserva (Cepina): decide l'SRI; ARPA se SRI assente/vecchio ──
        if sri_ok:
            arpa_mmh = None                       # ARPA ignorato (e non mostrato)
        elif arpa_mmh is not None:
            arpa_backup = True
            log.warning(f'  {name}: SRI non disponibile (età {sri_age_min:.0f} min) → ARPA di riserva')
            sri_stat = {'max': arpa_mmh, 'mean': 0.0}
            sri_now_ts = int((datetime.now(timezone.utc).timestamp() - arpa_age * 60) * 1000)
    if not sri_stat:
        return st.get('active', False)
    sri_max_dpc = 0.0 if arpa_backup else sri_stat['max']   # SRI vecchio senza ARPA: meglio di niente
    ts_iso = datetime.fromtimestamp(sri_now_ts/1000, tz=timezone.utc).isoformat().replace('+00:00','Z')

    # ── Canale ARPA ──
    # 'or' (Ruspino): se ARPA vede pioggia sopra soglia ma il DPC no (sottostima
    # o buco dati), l'allerta parte comunque: sri_max effettivo = max(DPC, ARPA).
    # 'backup' (Cepina): ARPA arriva qui solo se l'SRI manca (sopra).
    sri_max = sri_max_dpc
    trigger_src = 'DPC'
    if arpa_mmh is not None and arpa_mmh > sri_max_dpc:
        sri_max = arpa_mmh
        trigger_src = 'ARPA' if sri_max_dpc < sri_threshold else 'DPC+ARPA'
        if role == 'backup':
            trigger_src = 'ARPA-backup'
    elif arpa_mmh is not None and arpa_mmh >= sri_threshold and sri_max_dpc >= sri_threshold:
        trigger_src = 'DPC+ARPA'

    # Cumulate attuali dentro l'area (per stima pioggia caduta)
    srt1_in = stats_in_geom_tm(srt1_tiff[1], geom_area) if srt1_tiff else None
    cum3_in = stats_in_geom_tm(cum3_tiff, geom_area) if cum3_tiff else None

    # ── CHIUSURA: cella era attiva e ora SRI è sceso ──
    if st.get('active') and sri_max < sri_threshold * 0.5:
        dur_min = None
        try:
            t0 = datetime.fromisoformat(st['since'].replace('Z','+00:00'))
            dur_min = int((datetime.now(timezone.utc) - t0).total_seconds() / 60)
        except Exception:
            pass
        cum_fallen = cum3_in['max'] if cum3_in else (srt1_in['max'] if srt1_in else None)
        label = msg_label(area)
        text = (
            f"🌤 CELLA TRANSITATA — {label}\n\n"
            f"La cella temporalesca ha lasciato l'area.\n"
            + (f"  • Permanenza sull'area: ~{dur_min} min\n" if dur_min is not None else '')
            + (f"  • Pioggia caduta (cum. 3h max in area): {cum_fallen:.1f} mm\n" if cum_fallen is not None else '')
            + f"  • SRI attuale: {sri_max:.1f} mm/h\n"
            f"\nRilevazione: {_ts_local(ts_iso)} (ora italiana)\n"
        )
        md = (
            f"🌤 *CELLA TRANSITATA — {label}*\n"
            + (f"Permanenza: ~*{dur_min} min*\n" if dur_min is not None else '')
            + (f"Pioggia caduta: *{cum_fallen:.1f} mm* (cum. 3h)\n" if cum_fallen is not None else '')
            + f"SRI attuale: {sri_max:.1f} mm/h\n_{_ts_local(ts_iso)}_"
        )
        subject = f"🌤 {label} — cella transitata" + (f" (~{dur_min} min, {cum_fallen:.0f} mm)" if dur_min is not None and cum_fallen is not None else '')
        em = send_email(subject, text, to=rcpt_email) if 'email' in channels else 'skipped'
        tg = send_telegram(md, chat_ids=rcpt_tg) if 'telegram' in channels else 'skipped'
        writer.writerow({
            'event_timestamp_utc': now_iso, 'area_name': name,
            'level': 'storm_cleared', 'threshold_mm': sri_threshold,
            'observed_mm_mean': f"{sri_stat.get('mean',0):.2f}", 'observed_mm_max': f"{sri_max:.2f}",
            'product': 'SRI', 'observation_timestamp_utc': ts_iso,
            'forecast_max_6h_mm': '',
            'notified_email': em, 'notified_telegram': tg,
            'note': f"cella uscita dopo ~{dur_min}min, caduti {cum_fallen if cum_fallen is not None else '?'}mm",
        })
        state[key] = {'active': False, 'since': st.get('since'), 'cleared_utc': now_iso}
        log.info(f"  ✓ cell_on_area CLEARED: durata~{dur_min}min, cum={cum_fallen}")
        return False

    # ── APERTURA: cella sopra soglia e non già attiva ──
    if sri_max >= sri_threshold and not st.get('active'):
        # Stima permanenza: estensione cella lungo la direzione di moto / velocità
        motion, dwell_min, rain_proj = None, None, None
        if len(sri_frames) >= 2:
            dt_min = abs(sri_frames[0][0] - sri_frames[1][0]) / 60000
            motion = estimate_motion(sri_frames[0][1], sri_frames[1][1], geom_area, dt_min)
        if motion and motion.get('speed_kmh') and motion['speed_kmh'] > 1:
            import math
            area_km2 = geom_area.area / 1e6
            ext_km = math.sqrt(area_km2) + 4.0
            dwell_min = int(round(ext_km / motion['speed_kmh'] * 60))
            dwell_min = max(5, min(dwell_min, 180))  # clamp 5..180 min
            # PROIEZIONE (non misura): pioggia attesa se l'intensità di PICCO
            # (max, non mean) persistesse per la permanenza stimata. Il mean
            # sottostima perché media su tutti i pixel dell'area, annacquando
            # il picco della cella. Etichettata come proiezione, non misura.
            rain_proj = sri_max * dwell_min / 60  # mm = mm/h(picco) × h
        elif motion and motion.get('compass') == 'stazionaria':
            dwell_min = None
            rain_proj = None

        # PIOGGIA REALMENTE CADUTA: dal CUM3 DPC (cumulata 3h dei PLUVIOMETRI interpolati, non radar),
        # non da una stima. Il MAX rappresenta il punto peggiore dell'area
        # (dove la cella ha scaricato), più fedele del mean. Questo è il dato
        # da comunicare come "caduto", separato dalla proiezione teorica.
        cum_fallen = cum3_in['max'] if cum3_in else None

        label = msg_label(area)
        dwell_str = (f"  • Permanenza stimata: ~{dwell_min} min\n" if dwell_min
                     else "  • Cella STAZIONARIA: permanenza prolungata possibile\n" if motion and motion.get('compass') == 'stazionaria'
                     else '')
        # Pioggia CADUTA (misurata dal CUM3) — il dato che conta
        fallen_str = f"  • Pioggia caduta finora (CUM3 pluviometri, 3h): {cum_fallen:.1f} mm\n" if cum_fallen is not None else ''
        # Proiezione se la cella persiste (chiaramente etichettata come stima)
        proj_str = f"  • Proiezione se persiste ~{dwell_min}min al picco: ~{rain_proj:.0f} mm\n" if rain_proj else ''
        mot_str = (f"  • Moto: {motion['compass']} a {motion['speed_kmh']} km/h\n"
                   if motion and motion.get('bearing_deg') is not None else '')

        src_label = {'DPC': 'radar DPC', 'ARPA': 'radar ARPA Lombardia',
                     'DPC+ARPA': 'radar DPC + ARPA (concordi)',
                     'ARPA-backup': 'radar ARPA Lombardia — DI RISERVA, radar DPC non disponibile'}.get(trigger_src, 'radar DPC')
        arpa_line = ''
        if arpa_mmh is not None:
            arpa_line = f"  • ARPA Lombardia: {arpa_mmh:.1f} mm/h ({arpa_age:.0f} min fa)\n"
        text = (
            f"⛈️ CELLA SULL'AREA — {label}\n\n"
            f"Cella temporalesca SOPRA il bacino ({src_label}):\n"
            f"  • SRI max in area: {sri_max:.1f} mm/h (soglia {sri_threshold})\n"
            f"{arpa_line}{mot_str}{dwell_str}{fallen_str}{proj_str}"
            f"\nNota: il radar sottostima i picchi convettivi — il pluviometro a "
            f"terra è il riferimento. Riceverai aggiornamenti sulla cumulata "
            f"durante l'evento e un messaggio finale quando la cella uscirà.\n"
            f"Rilevazione: {_ts_local(ts_iso)} (ora italiana)\n"
        )
        md = (
            f"⛈️ *CELLA SULL'AREA — {label}*\n"
            f"SRI max: *{sri_max:.1f} mm/h* (soglia {sri_threshold})\n"
            + (f"Moto: {motion['compass']} {motion['speed_kmh']}km/h\n" if motion and motion.get('bearing_deg') is not None else '')
            + (f"Permanenza stimata: ~*{dwell_min} min*\n" if dwell_min else ('*Cella stazionaria*\n' if motion and motion.get('compass')=='stazionaria' else ''))
            + (f"Pioggia caduta: *{cum_fallen:.1f} mm* (cum.3h radar)\n" if cum_fallen is not None else '')
            + (f"Proiezione se persiste: ~{rain_proj:.0f} mm\n" if rain_proj else '')
            + f"_{_ts_local(ts_iso)}_"
        )
        subject = f"⛈️ {label} — CELLA SULL'AREA {sri_max:.0f}mm/h" + (f" (~{cum_fallen:.0f}mm caduti)" if cum_fallen is not None else '')
        em = send_email(subject, text, to=rcpt_email) if 'email' in channels else 'skipped'
        tg = send_telegram(md, chat_ids=rcpt_tg) if 'telegram' in channels else 'skipped'
        writer.writerow({
            'event_timestamp_utc': now_iso, 'area_name': name,
            'level': 'storm_on_area', 'threshold_mm': sri_threshold,
            'observed_mm_mean': f"{sri_stat.get('mean',0):.2f}", 'observed_mm_max': f"{sri_max:.2f}",
            'product': 'ARPA' if trigger_src == 'ARPA-backup' else 'SRI', 'observation_timestamp_utc': ts_iso,
            'forecast_max_6h_mm': '',
            'notified_email': em, 'notified_telegram': tg,
            'note': ("cella su area (ARPA di riserva: SRI DPC non disponibile)" if trigger_src == 'ARPA-backup' else "cella su area") + (f" caduti~{cum_fallen:.0f}mm(cum3)" if cum_fallen is not None else '')
                    + (f" dwell~{dwell_min}min" if dwell_min else ''),
        })
        state[key] = {'active': True, 'since': now_iso, 'cum_alerts': [], 'src': trigger_src}
        log.info(f"  ✓ cell_ON_AREA [{trigger_src}]: SRI_max={sri_max:.1f} (DPC={sri_max_dpc:.1f} ARPA={arpa_mmh}) caduti={cum_fallen} email={em} tg={tg}")
        return True

    # ── EVENTO IN CORSO: allerta CUMULATA in diretta ──
    # Mentre l'evento è attivo, calcola quanta acqua è caduta dall'inizio e
    # notifica al superamento di soglie progressive (default 20/40/60/80/100mm),
    # così si ha contezza in diretta del volume. Evita spam: ogni soglia è
    # notificata una sola volta (tracciata in state['cum_alerts']).
    if st.get('active'):
        alerted = set(st.get('cum_alerts', []))
        milestones = CUM_EVENT_MILESTONES
        # Cumulata dall'inizio evento: dai blocchi CUM3 non abbiamo lo storico
        # qui, ma il CUM3 max corrente è la miglior stima "caduto finora (3h)".
        # Uso il max tra CUM3 DPC e integrale ARPA disponibile.
        cum_now_dpc = cum3_in['max'] if cum3_in else 0.0
        cum_now = cum_now_dpc
        arpa_note = ''
        if arpa_mmh is not None:
            arpa_note = f" · ARPA ora {arpa_mmh:.0f} mm/h"
        # Quali soglie sono state superate e non ancora notificate?
        to_alert = [m for m in milestones if cum_now >= m and m not in alerted]
        if to_alert:
            crossed = max(to_alert)
            since_local = _ts_local(st.get('since', now_iso))
            text = (
                f"🌧 EVENTO IN CORSO — {msg_label(area)}\n\n"
                f"Cumulata sull'area ha superato {crossed} mm.\n"
                f"  • Pioggia caduta finora (CUM3 3h max): {cum_now:.1f} mm\n"
                f"  • SRI attuale: {sri_max:.1f} mm/h{arpa_note}\n"
                f"  • Evento iniziato: {since_local}\n\n"
                f"Aggiornamento in diretta per contezza del volume caduto.\n"
            )
            md = (
                f"🌧 *EVENTO IN CORSO — {msg_label(area)}*\n"
                f"Cumulata > *{crossed} mm* (caduti ~{cum_now:.0f} mm, CUM3 3h)\n"
                f"SRI attuale {sri_max:.1f} mm/h{arpa_note}\n"
                f"_dall'inizio: {since_local}_"
            )
            subject = f"🌧 {label} — cumulata evento {crossed}mm+ (in corso)"
            em = send_email(subject, text, to=rcpt_email) if 'email' in channels else 'skipped'
            tg = send_telegram(md, chat_ids=rcpt_tg) if 'telegram' in channels else 'skipped'
            writer.writerow({
                'event_timestamp_utc': now_iso, 'area_name': name,
                'level': 'storm_cumulate', 'threshold_mm': crossed,
                'observed_mm_mean': f"{(cum3_in.get('mean',0) if cum3_in else 0):.2f}",
                'observed_mm_max': f"{cum_now:.2f}",
                'product': 'CUM3', 'observation_timestamp_utc': ts_iso,
                'forecast_max_6h_mm': '',
                'notified_email': em, 'notified_telegram': tg,
                'note': f"cumulata evento >{crossed}mm in corso",
            })
            for m in to_alert:
                alerted.add(m)
            st['cum_alerts'] = sorted(alerted)
            state[key] = st
            log.info(f"  ✓ cumulata_evento {crossed}mm+ ({cum_now:.1f}mm): email={em} tg={tg}")
        return True

    return st.get('active', False)


# ─── Elaborazione per area ───────────────────────────────────────────────────
def cell_threshold(area):
    """Soglia "cella sull'area" (mm/h): `monitoring.cell_on_area_mmh` se presente in areas.json,
    altrimenti il warning SRT1 dell'area (comportamento storico), altrimenti 10."""
    mon = area.get('monitoring', {}) or {}
    try:
        if mon.get('cell_on_area_mmh') is not None:
            return float(mon['cell_on_area_mmh'])
        ths = mon.get('products', {}).get('SRT1', {}).get('thresholds', [])
        return next((float(t['value_mm']) for t in ths if t.get('level') == 'warning'), 10.0)
    except Exception:
        return 10.0


# ─── Pioggia persistente: cumulata mobile radar sull'area ───────────────────
PERSIST_MIN_COVERAGE = 0.8          # sotto l'80% di frame nella finestra non si valuta (mai buchi = zero)


def _area_sri_series(area, sri_frames, archive_dir):
    """{epoch_ms: mean_mmh} dell'SRI DPC sull'area: archivio <area>_sri.csv (sri_collect, ogni 10')
    + frame del run corrente non ancora archiviati."""
    out = {}
    for name in (f"{area['name']}_sri_backfill.csv", f"{area['name']}_sri.csv"):
        p = archive_dir / 'data' / name
        if not p.exists():
            continue
        with open(p, newline='', encoding='utf-8') as fh:
            for r in csv.DictReader(fh):
                if r.get('status') != 'ok':
                    continue
                t = _iso_ms(r.get('timestamp_utc'))
                try:
                    if t is not None:
                        out[t] = float(r['mean_mmh'])
                except (TypeError, ValueError):
                    continue
    geom_area = ring_buffer_tm(area['polygon'], 0, 0.001)
    for t, tiff in sri_frames or []:
        if t not in out:
            st = stats_in_geom_tm(tiff, geom_area)
            if st:
                out[t] = st['mean']
    return out


def _eval_persistent_rain(area, sri_frames, archive_dir, state, now_iso, channels, writer,
                          rcpt_email=None, rcpt_tg=None):
    """Allerta "pioggia persistente": cumulata MOBILE dell'SRI (media sull'area) sulle ultime N ore
    ≥ soglia (regole in areas.json → monitoring.persistent_rain). Coglie la pioggia debole ma lunga
    che le soglie d'intensità (mm/h) non vedono: 6 mm/h per 12 h = 72 mm senza mai superare 10 mm/h.
    Una sola notifica per run (il livello più alto nuovo); riarmo quando la cumulata scende sotto
    il 50% della soglia. Stima radar: dichiarata nel messaggio."""
    rules = (area.get('monitoring', {}) or {}).get('persistent_rain') or []
    if not rules or not sri_frames:
        return False
    series = _area_sri_series(area, sri_frames, archive_dir)
    t_end = sri_frames[0][0]
    rank = {'warning': 1, 'alarm': 2, 'emergency': 3}
    best, sums = None, {}
    for rule in sorted(rules, key=lambda r: rank.get(r['level'], 0)):
        h, thr, lvl = float(rule['hours']), float(rule['mm']), rule['level']
        t0 = t_end - int(h * 3600_000)
        vals = [v for t, v in series.items() if t0 < t <= t_end]
        cov = len(vals) / (h * 12)
        key = f"{area['name']}:persistent:{lvl}"
        st = state.get(key, {'active': False})
        mm = sum(vals) * 5 / 60                 # con frame mancanti è un MINIMO (buchi mai riempiti)
        if mm < thr and cov < PERSIST_MIN_COVERAGE:
            log.info(f'  pioggia persistente {lvl} {h:g}h: {mm:.1f} mm ma copertura {cov:.0%} insufficiente, non valutata')
            continue
        sums[h] = mm
        log.info(f'  pioggia persistente {lvl}: {mm:.1f} mm in {h:g}h (soglia {thr:g}, copertura {cov:.0%})')
        if mm >= thr:                           # già sopra soglia: vale anche con copertura parziale
            if not st.get('active'):
                state[key] = {'active': True, 'last_trigger_utc': now_iso}
                best = (rule, mm, cov)
        elif st.get('active') and mm < 0.5 * thr:
            state[key] = {'active': False, 'rearmed_utc': now_iso}
    if not best:
        return False
    rule, mm, cov = best
    lvl, h, thr = rule['level'], float(rule['hours']), float(rule['mm'])
    label = msg_label(area)
    icon = {'warning': '🌧️', 'alarm': '⛈️', 'emergency': '🆘'}.get(lvl, '🌧️')
    others = ' · '.join(f'{k:g}h: {v:.0f} mm' for k, v in sorted(sums.items()))
    ts_local = _ts_local(datetime.fromtimestamp(t_end / 1000, tz=timezone.utc).isoformat().replace('+00:00', 'Z'))
    text = (f"{icon} PIOGGIA PERSISTENTE — {label} — {lvl.upper()}\n\n"
            f"Cumulata radar DPC (media sull'area) nelle ultime {h:g} ore: {mm:.0f} mm (soglia {thr:g} mm)\n"
            f"Cumulate mobili: {others}\n"
            + (f"Dati radar presenti nella finestra: {cov:.0%} (la cumulata è un minimo).\n" if cov < 0.99 else "")
            + ""
            f"Stima radar, non pluviometro (a Ruspino la media SRI è circa 1,3× il pluviometro).\n"
            f"\nAggiornato: {ts_local} (ora italiana)\n")
    md = (f"{icon} *PIOGGIA PERSISTENTE — {label}*\n"
          f"Livello: *{lvl.upper()}*\n"
          f"Ultime {h:g} h: *{mm:.0f} mm* (soglia {thr:g})\n"
          f"{others}\n_stima radar DPC · {ts_local}_")
    subject = f"{icon} {label} — PIOGGIA PERSISTENTE {lvl.upper()}: {mm:.0f} mm in {h:g}h"
    em = send_email(subject, text, to=rcpt_email) if 'email' in channels else 'skipped'
    tg = send_telegram(md, chat_ids=rcpt_tg) if 'telegram' in channels else 'skipped'
    writer.writerow({
        'event_timestamp_utc': now_iso, 'area_name': area['name'], 'level': f'persistent_{lvl}',
        'threshold_mm': f'{thr:g}', 'observed_mm_mean': f'{mm:.2f}', 'observed_mm_max': '',
        'product': f'SRI_{h:g}h', 'observation_timestamp_utc': datetime.fromtimestamp(t_end / 1000, tz=timezone.utc).isoformat().replace('+00:00', 'Z'),
        'forecast_max_6h_mm': '', 'notified_email': em, 'notified_telegram': tg,
        'note': f'pioggia persistente: cumulata mobile SRI media area {h:g}h, copertura {cov:.0%}',
    })
    log.info(f'  ✓ pioggia persistente {lvl}: {mm:.1f} mm/{h:g}h email={em} tg={tg}')
    return True


def process_area(area, archive_dir, writer, state, now_iso, sri_frames, srt1_tiff, cum3_tiff):
    """
    Valuta i buffer per un'area usando i tiff già scaricati (condivisi).
    Ritorna un dict con le osservazioni per last_observations.json.
    """
    centroid = area['centroid']
    mon_cfg = area.get('monitoring', {})
    channels = set(mon_cfg.get('channels', ['email', 'telegram']))
    rcpt = mon_cfg.get('recipients', {}) or {}
    rcpt_email = rcpt.get('email') or None
    rcpt_tg    = rcpt.get('telegram_chat_ids') or None
    triggered = False

    # Raccolta osservazioni per heartbeat
    obs = {
        'timestamp_utc': now_iso,
        'triggered': False,
        'buffers': {},
        'motion': None,
    }

    for buf_km in BUFFERS_KM:
        inner = 0 if buf_km == BUFFERS_KM[0] else BUFFERS_KM[0]
        geom = ring_buffer_tm(area['polygon'], inner, buf_km)

        buf_obs = {}

        # SRI (istantaneo)
        sri_now_ts, sri_now_tiff = sri_frames[0]
        sri_stat = stats_in_geom_tm(sri_now_tiff, geom)
        # Pre-allerta: valuta TUTTI i frame arrivati dall'ultimo run, non solo l'ultimo. Con run ogni
        # 10–20' i picchi di 5' tra un run e l'altro andavano persi (Ruspino 07/10/2026: anello 10 km
        # a 10,7 mm/h alle 20:45 e 11,6 alle 21:15 UTC, mai visti dal nowcast). Si usa il frame col
        # massimo; testo e mappa riportano l'ora di QUEL frame.
        ring_key = f"{area['name']}:nowcast:ring_last_ms:{buf_km}"
        last_ms = (state.get(ring_key) or {}).get('ms')
        cand = [(i, t) for i, (t, _) in enumerate(sri_frames) if last_ms is None or t > last_ms]
        if last_ms is None:
            cand = cand[:2]                       # primo run: solo gli ultimi 10'
        best_i, best_stat = 0, sri_stat
        for i, t in cand:
            st_i = sri_stat if i == 0 else stats_in_geom_tm(sri_frames[i][1], geom)
            if st_i and (best_stat is None or st_i['max'] > best_stat['max']):
                best_i, best_stat = i, st_i
        state[ring_key] = {'ms': sri_now_ts}
        if best_i > 0:
            log.info(f"    buf {buf_km}km: picco su frame precedente "
                     f"{datetime.fromtimestamp(sri_frames[best_i][0]/1000, tz=timezone.utc):%H:%M} "
                     f"({best_stat['max']:.1f} mm/h) > ultimo ({(sri_stat or {}).get('max', 0):.1f})")
        # CUM3 nel buffer (per il segnale mm/3h)
        cum3_stat = stats_in_geom_tm(cum3_tiff, geom) if cum3_tiff else None

        if sri_stat:
            sri_stat['ts_iso'] = datetime.fromtimestamp(sri_now_ts/1000, tz=timezone.utc).isoformat().replace('+00:00','Z')
            if cum3_stat:
                sri_stat['cum3_max'] = cum3_stat['max']
            log.info(f'    buf {buf_km}km SRI max={sri_stat["max"]:.1f} mm/h, '
                     f'mean={sri_stat["mean"]:.2f} mm/h'
                     + (f', cum3_max={cum3_stat["max"]:.1f} mm' if cum3_stat else ''))

            buf_obs['sri_max'] = round(sri_stat['max'], 2)
            buf_obs['sri_mean'] = round(sri_stat['mean'], 2)
            if cum3_stat:
                buf_obs['cum3_max'] = round(cum3_stat['max'], 2)

            sig = sri_stat
            if best_i > 0 and best_stat:
                sig = dict(best_stat)
                sig['ts_iso'] = datetime.fromtimestamp(sri_frames[best_i][0]/1000, tz=timezone.utc).isoformat().replace('+00:00','Z')
                if cum3_stat:
                    sig['cum3_max'] = cum3_stat['max']
            was_triggered = _eval_product(area, 'SRI', ring_sri_thresholds(area), sig, geom, buf_km,
                          sri_frames[best_i:], centroid, state, now_iso, channels, writer,
                          rcpt_email=rcpt_email, rcpt_tg=rcpt_tg)
            if was_triggered:
                triggered = True

        # SRT1 (1h)
        if srt1_tiff:
            srt1_stat = stats_in_geom_tm(srt1_tiff[1], geom)
            if srt1_stat:
                srt1_stat['ts_iso'] = datetime.fromtimestamp(srt1_tiff[0]/1000, tz=timezone.utc).isoformat().replace('+00:00','Z')
                if cum3_stat:
                    srt1_stat['cum3_max'] = cum3_stat['max']
                log.info(f'    buf {buf_km}km SRT1 max={srt1_stat["max"]:.1f} mm/1h, '
                         f'mean={srt1_stat["mean"]:.2f} mm/1h')

                buf_obs['srt1_max'] = round(srt1_stat['max'], 2)
                buf_obs['srt1_mean'] = round(srt1_stat['mean'], 2)

                was_triggered = _eval_product(area, 'SRT1', ring_srt1_thresholds(area), srt1_stat, geom, buf_km,
                              None, centroid, state, now_iso, channels, writer,
                              rcpt_email=rcpt_email, rcpt_tg=rcpt_tg, map_frames=sri_frames)
                if was_triggered:
                    triggered = True

        obs['buffers'][f'{buf_km}km'] = buf_obs

    # ── CELLA SULL'AREA: SRI dentro il poligono + permanenza + pioggia stimata ──
    # Soglia = monitoring.cell_on_area_mmh, altrimenti warning SRT1 dell'area (fallback 10 mm/h)
    _cell_thr = cell_threshold(area)
    try:
        was_on_area = _eval_cell_on_area(area, sri_frames, srt1_tiff, cum3_tiff,
                                         state, now_iso, channels, writer,
                                         rcpt_email=rcpt_email, rcpt_tg=rcpt_tg,
                                         sri_threshold=_cell_thr)
        if was_on_area:
            triggered = True
    except Exception as e:
        log.warning(f'  cell_on_area errore: {e}')

    # ── PIOGGIA PERSISTENTE: cumulata mobile radar sull'area (regole in areas.json) ──
    try:
        if _eval_persistent_rain(area, sri_frames, archive_dir, state, now_iso, channels, writer,
                                 rcpt_email=rcpt_email, rcpt_tg=rcpt_tg):
            triggered = True
    except Exception as e:
        log.warning(f'  pioggia persistente errore: {e}')

    # Stima moto (sul buffer esterno) — per le osservazioni
    if len(sri_frames) >= 2:
        outer_geom = ring_buffer_tm(area['polygon'], 0, BUFFERS_KM[-1])
        dt_min = abs(sri_frames[0][0] - sri_frames[1][0]) / 60000
        motion = estimate_motion(sri_frames[0][1], sri_frames[1][1], outer_geom, dt_min)
        if motion:
            obs['motion'] = {
                'compass': motion['compass'],
                'speed_kmh': motion['speed_kmh'],
                'bearing_deg': motion.get('bearing_deg'),
            }

    obs['triggered'] = triggered
    return obs


# "Cella in avvicinamento" (anelli 5/10 km): riarmo e raffica.
# Prima del 10/2026 un livello, una volta scattato, restava 'active' PER SEMPRE: ogni
# livello ha avvisato una sola volta nella vita (ultimo invio 08/08/2026). Ora:
#  - riarmo: il livello torna pronto se il segnale è sotto soglia e sono passate
#    NOWCAST_REARM_H ore dall'ultimo invio (stessa regola del backtest anello, ott-2026);
#  - anti-raffica: al massimo UN messaggio per area ogni NOWCAST_REARM_H ore tra
#    anelli e prodotti (SRI/SRT1), salvo salita a un livello più alto.
NOWCAST_REARM_H = float(os.environ.get('NOWCAST_REARM_H', '3'))
# Canali della pre-allerta "cella in avvicinamento": SOLO Telegram (scelta utente 06/10/2026:
# il backtest stagionale dà 7–15 avvisi/mese per area, troppi per l'email ai destinatari).
# Si interseca con i canali dell'area: se un'area non ha Telegram, non parte nulla.
# "Cella su area" e soglie DPC restano su email + Telegram come prima.
PREALERT_CHANNELS = set(os.environ.get('NOWCAST_PREALERT_CHANNELS', 'telegram').split(','))
# Mappa radar allegata alla pre-allerta Telegram (alert_map.py). Extra: se non si genera
# o non parte, il messaggio di testo è già stato inviato e resta valido. NOWCAST_PREALERT_MAP=0 la spegne.
PREALERT_MAP = os.environ.get('NOWCAST_PREALERT_MAP', '1') != '0'
_LEVEL_RANK = {'warning': 1, 'alarm': 2, 'emergency': 3}


def _eval_product(area, product, thresholds, signal, geom, buf_km,
                  sri_frames, centroid, state, now_iso, channels, writer,
                  rcpt_email=None, rcpt_tg=None, map_frames=None):
    """Valuta soglie. Ritorna True se ha triggerato, False altrimenti."""
    now_ms = _iso_ms(now_iso) or int(datetime.now(timezone.utc).timestamp() * 1000)
    rearm_ms = NOWCAST_REARM_H * 3600_000
    # riarmo dei livelli attivi ora sotto soglia
    for th in thresholds:
        k = f"{area['name']}:nowcast:{product}:{buf_km}:{th['level']}"
        s = state.get(k)
        if s and s.get('active') and signal['max'] < th['value']:
            last = _iso_ms(s.get('last_trigger_utc'))
            if last is None or now_ms - last >= rearm_ms:
                state[k] = {'active': False, 'last_trigger_utc': s.get('last_trigger_utc'), 'rearmed_utc': now_iso}

    # determina trigger massimo superato
    hit = None
    for th in sorted(thresholds, key=lambda x: x['value']):
        if signal['max'] >= th['value']:
            hit = th
    if not hit:
        return False
    # Cella già sull'area (stato del run precedente): l'avviso email+Telegram è già partito, la pre-allerta non
    # aggiunge nulla (nov-2026: 28/37 a Scarperia). Il livello NON viene marcato attivo: quando la cella esce,
    # una nuova cella in arrivo avvisa subito. Dal 12/2026.
    if (state.get(f"{area['name']}:nowcast:cell_on_area") or {}).get('active'):
        log.info(f"  nowcast {product}/{hit['level']} buf{buf_km}: cella già sull'area, pre-allerta non inviata")
        return False

    key = f"{area['name']}:nowcast:{product}:{buf_km}:{hit['level']}"
    st = state.get(key, {'active': False})
    if st.get('active'):
        return True  # già triggerato in precedenza, anti-spam
    state[key] = {'active': True, 'last_trigger_utc': now_iso}

    # anti-raffica per area (tutti gli anelli e prodotti insieme)
    akey = f"{area['name']}:nowcast:prealert"
    ast = state.get(akey, {})
    last_any = _iso_ms(ast.get('last_utc'))
    rank = _LEVEL_RANK.get(hit['level'], 1)
    if last_any is not None and now_ms - last_any < rearm_ms and rank <= ast.get('rank', 0):
        log.info(f"  nowcast {product}/{hit['level']} buf{buf_km}: già avvisato da {(now_ms - last_any) / 60000:.0f} min, non reinvio")
        return True
    state[akey] = {'last_utc': now_iso, 'rank': rank}

    # moto + probabilità (solo per SRI che ha 2 frame)
    motion, prob = None, None
    frames = sri_frames or map_frames
    cell_m, field_m, motion = prealert_motion(frames, area, signal.get('max_xy_tm'))
    if motion and motion.get('bearing_deg') is not None and signal.get('max_xy_tm'):
        prob = arrival_probability(signal['max_xy_tm'], motion, centroid, buf_km)

    subject, text, md = compose(area, product, hit, signal, motion, prob, buf_km)
    pch = set(channels) & PREALERT_CHANNELS
    em = send_email(subject, text, to=rcpt_email) if 'email' in pch else 'skipped'
    tg = send_telegram(md, chat_ids=rcpt_tg) if 'telegram' in pch else 'skipped'
    if tg == 'true':
        _send_prealert_map(area, product, hit, signal, cell_m, field_m, frames, buf_km, rcpt_tg)

    writer.writerow({
        'event_timestamp_utc': now_iso, 'area_name': area['name'],
        'level': f"nowcast_{hit['level']}", 'threshold_mm': hit['value'],
        'observed_mm_mean': f"{signal.get('mean',0):.2f}", 'observed_mm_max': f"{signal['max']:.2f}",
        'product': product, 'observation_timestamp_utc': signal['ts_iso'],
        'forecast_max_6h_mm': '',
        'notified_email': em, 'notified_telegram': tg,
        'note': f"nowcast buffer={buf_km}km" + (f" moto={motion['compass']}/{motion['speed_kmh']}kmh" if motion and motion.get('bearing_deg') is not None else '') + (f" prob={prob}%" if prob is not None else ''),
    })
    log.info(f"  ✓ nowcast {product}/{hit['level']} buf{buf_km}: {signal['max']:.1f} email={em} tg={tg}")
    return True


# ─── Main ────────────────────────────────────────────────────────────────────
def _nowcast_catchup(areas, sri_frames, cum3_tiff, state, now_iso, writer):
    """Rileva picchi SRI sull'AREA nei frame intermedi persi (sri_frames[1:]).
    Per ogni area, se un frame passato supera la soglia 'cella su area' MA lo
    stato non risulta mai passato attivo su quel picco, logga un evento
    storm_on_area TARDIVO (onesto sul ritardo). Idempotente via chiave di stato
    per timestamp del frame → non ri-notifica lo stesso picco a run successivi.
    Non invia moto/permanenza (dati non affidabili a posteriori): solo il fatto
    che una cella È PASSATA e quanta pioggia risulta caduta (CUM3 se presente).
    """
    now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    COVER_MARGIN_MS = 6 * 60_000  # ±1 frame di tolleranza sui bordi finestra
    for area in areas:
        name = area['name']
        thr = cell_threshold(area)
        geom_area = ring_buffer_tm(area['polygon'], 0, 0.001)
        cum3_in = stats_in_geom_tm(cum3_tiff, geom_area) if cum3_tiff else None

        # Stato del tracciamento continuo (cella su area) per quest'area.
        # Il catch-up serve SOLO a recuperare celle entrate E uscite dentro un
        # buco dello scheduler, quando il tracciamento non si è mai attivato.
        # Se invece la cella è (o era appena) seguita dal tracciamento, i frame
        # intermedi NON sono "persi": sono l'evento già notificato. Emetterli
        # di nuovo genera doppioni e spam (una mail per frame da 5'). Li saltiamo.
        cell_st = state.get(f"{name}:nowcast:cell_on_area", {})
        cell_active = cell_st.get('active', False)
        cell_since_ms = _iso_ms(cell_st.get('since'))
        cell_cleared_ms = _iso_ms(cell_st.get('cleared_utc'))

        # Frame intermedi (escluso il più recente, già valutato da process_area)
        for ts_ms, tiff in sri_frames[1:]:
            key = f"{name}:nowcast:catchup:{ts_ms}"
            if state.get(key, {}).get('done'):
                continue  # già valutato in un run precedente

            # Cella attualmente attiva → tutti i frame recenti sono parte
            # dell'evento in corso: nessun catch-up.
            if cell_active:
                state[key] = {'done': True}
                continue
            # Cella appena chiusa → salta i frame dentro la finestra dell'evento
            # [inizio, chiusura] (con tolleranza di un frame sui bordi).
            if (cell_since_ms is not None and cell_cleared_ms is not None
                    and cell_since_ms - COVER_MARGIN_MS <= ts_ms <= cell_cleared_ms + COVER_MARGIN_MS):
                state[key] = {'done': True}
                continue
            st = stats_in_geom_tm(tiff, geom_area)
            if not st:
                continue
            if st['max'] >= thr:
                ts_iso = datetime.fromtimestamp(ts_ms/1000, tz=timezone.utc).isoformat().replace('+00:00','Z')
                late_min = int((now_ms - ts_ms) / 60000)
                cum_fallen = cum3_in['max'] if cum3_in else None
                label = msg_label(area)
                subject = f"⏰ [TARDIVO +{late_min}min] {label} — cella rilevata a posteriori"
                text = (f"⏰ RILEVAMENTO TARDIVO (catch-up nowcast)\n\n"
                        f"Una cella temporalesca è transitata su {label} alle "
                        f"{_ts_local(ts_iso)} (ora italiana) — SRI max {st['max']:.1f} mm/h "
                        f"(soglia {thr:.0f}) — rilevata con {late_min} min di ritardo "
                        f"(scheduler GitHub saltato).\n"
                        + (f"Pioggia stimata caduta (CUM3 max area): {cum_fallen:.1f} mm\n" if cum_fallen is not None else ''))
                md = (f"⏰ *RILEVAMENTO TARDIVO — {label}*\n"
                      f"Cella transitata {_ts_local(ts_iso)}, SRI max *{st['max']:.1f} mm/h*\n"
                      + (f"Pioggia stimata: *{cum_fallen:.1f} mm* (CUM3)\n" if cum_fallen is not None else '')
                      + f"_rilevata +{late_min}min tardi (gap scheduler)_")
                mon_cfg = area.get('monitoring', {})
                channels = set(mon_cfg.get('channels', ['email', 'telegram']))
                rcpt = mon_cfg.get('recipients', {}) or {}
                em = send_email(subject, text, to=rcpt.get('email')) if 'email' in channels else 'skipped'
                tg = send_telegram(md, chat_ids=rcpt.get('telegram_chat_ids')) if 'telegram' in channels else 'skipped'
                writer.writerow({
                    'event_timestamp_utc': now_iso, 'area_name': name,
                    'level': 'storm_on_area', 'threshold_mm': thr,
                    'observed_mm_mean': f"{st.get('mean',0):.2f}", 'observed_mm_max': f"{st['max']:.2f}",
                    'product': 'SRI', 'observation_timestamp_utc': ts_iso,
                    'forecast_max_6h_mm': '',
                    'notified_email': em, 'notified_telegram': tg,
                    'note': f"catch-up: cella rilevata a posteriori +{late_min}min"
                            + (f", ~{cum_fallen:.1f}mm CUM3" if cum_fallen is not None else ''),
                })
                log.info(f"  ⏰ catch-up {name}: cella a {ts_iso} SRI={st['max']:.1f} (+{late_min}min)")
            # Marca il frame come valutato (anche se sotto soglia) per non riprovarlo
            state[key] = {'done': True}

    # Pulizia chiavi catch-up vecchie (>6h) per non gonfiare lo stato
    cutoff = now_ms - 6 * 3600_000
    for k in [k for k in state if ':nowcast:catchup:' in k]:
        try:
            ts = int(k.rsplit(':', 1)[1])
            if ts < cutoff:
                del state[k]
        except (ValueError, IndexError):
            pass


def _arpa_only_cell_check(archive_dir, enabled):
    """Radar DPC SRI del tutto assente: per le aree con ARPA (Ruspino, Cepina)
    valuta la sola 'cella sull'area' con ARPA, così l'allerta non si perde.
    Usa la stessa chiave di stato del nowcast (niente doppioni quando l'SRI torna:
    la chiusura la gestisce il ciclo normale)."""
    state_file = archive_dir / 'state' / 'nowcast_state.json'
    state = load_state(state_file)
    now_iso = datetime.now(tz=timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    state['_last_run_utc'] = now_iso
    events_file = archive_dir / 'data' / 'events.csv'
    write_header = not events_file.exists()
    with open(events_file, 'a', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=EVENT_HEADERS)
        if write_header: writer.writeheader()
        for area in enabled:
            name = area['name']
            if name not in ARPA_ROLE:
                continue
            arpa_mmh, arpa_age = _arpa_max_mmh(name)
            if arpa_mmh is None:
                continue
            thr = cell_threshold(area)
            key = f"{name}:nowcast:cell_on_area"
            st = state.get(key, {'active': False})
            log.info(f'  [{name}] ARPA di riserva: {arpa_mmh:.1f} mm/h ({arpa_age:.0f} min fa), soglia {thr}')
            if st.get('active') or arpa_mmh < thr:
                continue
            mon = area.get('monitoring', {})
            channels = set(mon.get('channels', ['email', 'telegram']))
            rcpt = mon.get('recipients', {}) or {}
            label = msg_label(area)
            text = (f"⛈️ CELLA SULL'AREA — {label}\n\n"
                    f"Radar ARPA Lombardia (DI RISERVA: radar DPC non disponibile):\n"
                    f"  • max in area: {arpa_mmh:.1f} mm/h (soglia {thr}), {arpa_age:.0f} min fa\n"
                    f"\nIl radar nazionale DPC non ha fornito dati: verifica con il pluviometro.\n")
            md = (f"⛈️ *CELLA SULL'AREA — {label}*\nARPA (riserva, DPC non disponibile): *{arpa_mmh:.1f} mm/h* (soglia {thr})")
            subject = f"⛈️ {label} — CELLA SULL'AREA {arpa_mmh:.0f}mm/h (ARPA di riserva)"
            em = send_email(subject, text, to=rcpt.get('email') or None) if 'email' in channels else 'skipped'
            tg = send_telegram(md, chat_ids=rcpt.get('telegram_chat_ids') or None) if 'telegram' in channels else 'skipped'
            writer.writerow({'event_timestamp_utc': now_iso, 'area_name': name, 'level': 'storm_on_area',
                             'threshold_mm': thr, 'observed_mm_mean': '', 'observed_mm_max': f'{arpa_mmh:.2f}',
                             'product': 'ARPA', 'observation_timestamp_utc': '', 'forecast_max_6h_mm': '',
                             'notified_email': em, 'notified_telegram': tg,
                             'note': 'cella su area (ARPA di riserva: SRI DPC non disponibile)'})
            state[key] = {'active': True, 'since': now_iso, 'cum_alerts': [], 'src': 'ARPA-backup'}
            log.info(f'  ✓ cell_ON_AREA [ARPA-backup] {name}: {arpa_mmh:.1f} mm/h email={em} tg={tg}')
    save_state(state_file, state)
    return 0


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()
    if args.dry_run:
        for k in ['SMTP_HOST','SMTP_USER','SMTP_PASS','SMTP_TO','TELEGRAM_TOKEN','TELEGRAM_CHAT_ID']:
            os.environ.pop(k, None)
        log.info('=== DRY-RUN ===')

    script_dir = Path(__file__).resolve().parent
    archive_dir = script_dir.parent
    areas = apply_private(json.loads((archive_dir / 'areas.json').read_text())['areas'])
    enabled = [a for a in areas if a.get('monitoring', {}).get('enabled')]
    if not enabled:
        log.info('Nessuna area attiva.'); return 0

    # ── Scarica i prodotti UNA volta (condivisi tra tutte le aree) ──
    # SRI: NON solo gli ultimi 2 (moto), ma fino a NOWCAST_SRI_FRAMES frame per
    # coprire le celle convettive brevi cadute tra un run e l'altro quando lo
    # scheduler GitHub salta. La rilevazione "cella su area/soglia SRI" viene
    # valutata su OGNI frame nuovo dall'ultimo processato; la stima del moto
    # continua a usare i 2 frame più recenti (invariata).
    log.info('Download prodotti radar (SRI catch-up, SRT1, CUM3)…')

    NOWCAST_SRI_FRAMES = int(os.environ.get('NOWCAST_SRI_FRAMES', '6'))  # 6×5' = 30'
    sri_times = get_last_products('SRI', n=NOWCAST_SRI_FRAMES)
    sri_frames = []
    for t in sri_times:
        tiff = download_tiff('SRI', t)
        ts_label = datetime.fromtimestamp(t / 1000, tz=timezone.utc).strftime('%H:%M:%S')
        if tiff:
            sri_frames.append((t, tiff))
            log.info(f'    SRI {ts_label} → OK ({len(tiff):,} bytes)')
        else:
            log.warning(f'    SRI {ts_label} → DOWNLOAD FALLITO')

    # SRT1 — cumulata 1h
    srt1_times = get_last_products('SRT1', n=1)
    srt1_tiff = None
    if srt1_times:
        srt1_bytes = download_tiff('SRT1', srt1_times[0])
        if srt1_bytes:
            srt1_tiff = (srt1_times[0], srt1_bytes)
            log.info(f'    SRT1 → OK ({len(srt1_bytes):,} bytes)')
        else:
            log.warning('    SRT1 → DOWNLOAD FALLITO')

    # CUM3 — cumulata 3h
    cum3_times = get_last_products('CUM3', n=1)
    cum3_tiff = None
    if cum3_times:
        cum3_bytes = download_tiff('CUM3', cum3_times[0])
        if cum3_bytes:
            cum3_tiff = cum3_bytes
            log.info(f'    CUM3 → OK ({len(cum3_bytes):,} bytes)')
        else:
            log.warning('    CUM3 → DOWNLOAD FALLITO')

    # Riepilogo download
    log.info(f'  Riepilogo: SRI frames={len(sri_frames)}/2, '
             f'SRT1={"OK" if srt1_tiff else "MANCANTE"}, '
             f'CUM3={"OK" if cum3_tiff else "MANCANTE"}')

    if not sri_frames:
        log.warning('Nessun frame SRI disponibile: provo il radar ARPA di riserva (Lombardia).')
        return _arpa_only_cell_check(archive_dir, enabled)

    # ── Elaborazione aree ──
    state_file = archive_dir / 'state' / 'nowcast_state.json'
    state = load_state(state_file)
    now_iso = datetime.now(tz=timezone.utc).isoformat(timespec='seconds').replace('+00:00','Z')

    # Heartbeat: aggiorna sempre il timestamp dell'ultimo run
    state['_last_run_utc'] = now_iso

    # Struttura osservazioni nowcast (verrà mergiata nel file esistente)
    all_obs = {
        '_last_run_utc': now_iso,
        '_sri_frames': len(sri_frames),
        '_srt1_available': srt1_tiff is not None,
        '_cum3_available': cum3_tiff is not None,
    }

    events_file = archive_dir / 'data' / 'events.csv'
    write_header = not events_file.exists()
    with open(events_file, 'a', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=EVENT_HEADERS)
        if write_header: writer.writeheader()
        for area in enabled:
            log.info(f'[{area["label"]}] nowcast buffer {BUFFERS_KM} km')
            try:
                obs = process_area(area, archive_dir, writer, state, now_iso,
                             sri_frames, srt1_tiff, cum3_tiff)
                all_obs[area['name']] = obs
            except Exception as e:
                log.error(f'  errore: {e}', exc_info=True)
                all_obs[area['name']] = {'error': str(e), 'timestamp_utc': now_iso}

    # ── CATCH-UP celle brevi: rivaluta il PICCO SRI sui frame SRI intermedi
    #    persi (sri_frames[1:]), che il processing normale (solo frame[0]) non
    #    vede. Cattura la cella convettiva estiva che nasce e si estingue tra
    #    due run quando lo scheduler salta. Registra un evento storm_on_area
    #    TARDIVO se un frame passato ha superato soglia mentre lo stato NON era
    #    attivo. Non tocca moto/permanenza/chiusura (gestiti sul frame corrente).
    if len(sri_frames) > 1:
        with open(events_file, 'a', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=EVENT_HEADERS)
            _nowcast_catchup(enabled, sri_frames, cum3_tiff, state, now_iso, writer)

    # ── Salva state e osservazioni ──
    save_state(state_file, state)

    obs_file = archive_dir / 'data' / 'last_observations.json'
    update_nowcast_obs(obs_file, all_obs)

    log.info('Done.')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as e:
        log.error(f'FATAL: {e}', exc_info=True)
        sys.exit(1)
