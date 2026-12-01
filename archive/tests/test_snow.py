"""Test della stima neve->acqua (snow_collect.py). Lancio: python3 archive/tests/test_snow.py"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import snow_collect as S  # noqa: E402


def approx(a, b, t=0.05):
    assert abs(a - b) <= t, (a, b)


# densita': Hedstrom-Pomeroy, continua a 0 C, limitata a 200
approx(S.rho_fresh(0), 119.17)
approx(S.rho_fresh(-10), 69.0, 0.2)
approx(S.rho_fresh(0.001), 119.19)
assert S.rho_fresh(10) == 200 and S.rho_fresh(None) == 100

# rumore +-1 cm su manto fermo -> nessuna neve nuova
hs = [50 + (1 if i % 2 else -1) for i in range(24)]
assert sum(S.new_snow(S.smooth3(hs), [-5] * 24)) == 0

# nevicata 20 cm in 10 h a -5 C, poi assestamento -> HN ~20 cm
hs = [50] * 4 + [50 + 2 * i for i in range(1, 11)] + [70 - 0.3 * i for i in range(10)]
approx(sum(S.new_snow(S.smooth3(hs), [-5] * len(hs))), 20, 2.1)

# crescita a +5 C = rumore (la pioggia non alza il manto) -> scartata
assert sum(S.new_snow([10, 10, 15, 15], [5, 5, 5, 5])) == 0

# giorno intero: HS +12 cm a -4 C, pluviometro 1 mm -> ptot = SWE > pp
t0 = datetime(2026, 11, 20, tzinfo=timezone.utc)
hs_pts = [(t0 + timedelta(minutes=30 * k), 30 + (12 if k >= 24 else k * 0.5)) for k in range(48)]
t_pts = [(t0 + timedelta(minutes=10 * k), -4.0) for k in range(144)]
pp_pts = [(t0 + timedelta(minutes=10 * k), 0.1 if k < 10 else 0.0) for k in range(144)]
rows = S.build_hourly(t0, t0 + timedelta(days=1), hs_pts, t_pts, pp_pts)
d = S.daily_from_hourly('cepina', {r['ts_utc']: r for r in rows}, 'x', '2099-01-01')[0]
assert d['pp_mm'] == '1.0', d
swe, hnd = float(d['swe_mm_stima']), float(d['hn_cm_stima'])
approx(swe, hnd * S.rho_fresh(-4) / 100, 0.2)
assert float(d['ptot_mm_stima']) == max(1.0, swe) and swe > 5, d

# HS presente solo per meta' giornata -> totali neve vuoti (mancante, non zero)
rows = S.build_hourly(t0, t0 + timedelta(days=1), hs_pts[:20], t_pts, pp_pts)
d = S.daily_from_hourly('cepina', {r['ts_utc']: r for r in rows}, 'x', '2099-01-01')[0]
assert d['swe_mm_stima'] == '' and d['ptot_mm_stima'] == '' and d['pp_mm'] == '1.0', d

# estate: sensore neve spento, T 10 C -> ptot = pluviometro, metodo dichiarato
t10 = [(t, 10.0) for t, _ in t_pts]
rows = S.build_hourly(t0, t0 + timedelta(days=1), [], t10, pp_pts)
d = S.daily_from_hourly('cepina', {r['ts_utc']: r for r in rows}, 'x', '2099-01-01')[0]
assert d['ptot_mm_stima'] == '1.0' and d['ptot_method'] == 'solo_pluviometro', d
# HS assente ma freddo -> nessun totale (potrebbe nevicare)
rows = S.build_hourly(t0, t0 + timedelta(days=1), [], t_pts, pp_pts)
d = S.daily_from_hourly('cepina', {r['ts_utc']: r for r in rows}, 'x', '2099-01-01')[0]
assert d['ptot_mm_stima'] == '', d

# picco falso del sensore (come Cancano 01/12/2026): +70 cm per 2 ore -> nessuna neve
hs = [20.0] * 6 + [90.0, 90.0] + [20.0] * 6
assert sum(S.new_snow(S.smooth3(hs), [-5] * len(hs))) == 0

# pluviometro Val Pola (pp2) archiviato a parte, non entra nel totale
pp2 = [(t0 + timedelta(minutes=10 * k), 0.2) for k in range(144)]
rows = S.build_hourly(t0, t0 + timedelta(days=1), hs_pts, t_pts, pp_pts, pp2)
assert rows[0]['pp2_mm'] == '1.2' and rows[0]['n_pp2'] == 6
d = S.daily_from_hourly('cepina', {r['ts_utc']: r for r in rows}, 'x', '2099-01-01')[0]
assert d['pp_mm'] == '1.0', d
assert S.SNOW_SENSORS['cepina']['hs'] == '73' and S.SNOW_SENSORS['cepina']['t'] == '26'

# finestre: refresh + backfill all'indietro fino a BACKFILL_FROM
now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
w = S.windows_to_do({}, now)
assert len(w) == 1 + S.BACKFILL_CHUNKS and w[-1][0] < w[0][0]
w = S.windows_to_do({'2026-05-15T00:00:00Z': {}}, now)
assert len(w) == 1, w
print('test_snow: OK')
