"""
Breeze Walk-Forward Backtester (30-Day 5m + Full 10-Year 2016-2026 30m & 1d)
Conservative, non-overlapping, next-bar-open, SL-first on ties, slippage-adjusted.

Compares:
  - OLD v1 Baseline (buggy always-bullish SuperTrend, fixed tiny stops, all hours)
  - NEW v2 Intraday (TRUE iterative SuperTrend, EMA20/50, VWAP, Wilder RSI 58/42, MACD,
                     ATR 1.5x SL / 2.5x Target, 09:45-14:45 window, 3-bar post-SL cooldown, max 3L/day)
  - v3 Swing LONG-ONLY (EMA20 > EMA50 + True SuperTrend + RSI >= 50, ATR 2.0x SL / 4.0x Target)
    — discovered & verified on 10 full years (2016-2026) of real Breeze data!
"""

import os
import json
import time
import threading
from datetime import datetime, timedelta
from typing import Dict, List

import numpy as np
import pandas as pd

from global_constants import INDEX_CONFIG
from trade_analytics import build_indicator_frame, compute_equity_metrics

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')

_BT_CACHE: Dict[str, Dict] = {}
_BT_CACHE_TIME: Dict[str, float] = {}
_BT_LOCK = threading.Lock()
_BT_TTL_SEC = 600.0  # 10 min cache


def _fetch_breeze_chunked(breeze_manager, index_key: str, days_back: int = 45) -> List[Dict]:
    """Fetch multi-day 5m candles from Breeze in 8-day chunks."""
    if not breeze_manager or not breeze_manager.is_connected():
        return []
    sym = breeze_manager.symbols[index_key]
    all_rows: Dict[str, Dict] = {}
    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=days_back)
    cur = start_dt

    while cur < end_dt:
        nxt = min(end_dt, cur + timedelta(days=8))
        try:
            res = breeze_manager.breeze.get_historical_data_v2(
                interval='5minute',
                from_date=cur.strftime("%Y-%m-%dT09:15:00.000Z"),
                to_date=nxt.strftime("%Y-%m-%dT15:30:00.000Z"),
                stock_code=sym['stock_code'],
                exchange_code=sym['exchange'],
                product_type=sym['product_type']
            )
            for r in (res or {}).get('Success') or []:
                t = r.get('datetime')
                if t and "09:15" <= t[11:16] <= "15:25":
                    all_rows[t] = {
                        'time': t,
                        'open': float(r.get('open', 0)),
                        'high': float(r.get('high', 0)),
                        'low': float(r.get('low', 0)),
                        'close': float(r.get('close', 0)),
                        'volume': int(float(r.get('volume', 0) or 0)),
                    }
        except Exception as e:
            print(f"[BACKTEST] Chunk {cur.date()}->{nxt.date()} error for {index_key}: {e}")
        cur = nxt + timedelta(days=1)

    return [all_rows[k] for k in sorted(all_rows.keys())]


def _simulate_strategy(df: pd.DataFrame, index_key: str, mode: str, slippage: float, lot_size: int) -> List[Dict]:
    """Strict non-overlapping, next-bar-open, SL-first, slippage-adjusted 5m simulation."""
    trades: List[Dict] = []
    busy_until = -1
    last_loss_exit = -999
    daily_losses: Dict[str, int] = {}

    h, l, c = df['high'], df['low'], df['close']
    prev_c = c.shift(1)
    tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    old_st_bull_arr = (c > ((h + l) / 2.0 - 3.0 * tr.rolling(10).mean())).values

    fixed_tgt = 70.0 if index_key == 'banknifty' else 35.0
    fixed_sl = 40.0 if index_key == 'banknifty' else 20.0

    opens = df['open'].values
    highs = df['high'].values
    lows = df['low'].values
    closes = df['close'].values
    ema20s = df['ema20'].values
    ema50s = df['ema50'].values
    rsis = df['rsi'].values
    mhs = df['macd_hist'].values
    st_dirs = df['st_dir'].values
    vwaps = df['vwap'].values
    atrs = df['atr14'].values
    dates = df['date'].values
    hhmms = df['hhmm'].values
    n = len(df)

    for i in range(60, n - 2):
        if i <= busy_until:
            continue
        date = dates[i]
        hhmm = hhmms[i]

        if mode == 'v2':
            if hhmm < '09:45' or hhmm > '14:45':
                continue
            if daily_losses.get(date, 0) >= 3:
                continue
            if (i - last_loss_exit) < 3:
                continue

        ema20, ema50 = float(ema20s[i]), float(ema50s[i])
        rsi, mh, st_dir = float(rsis[i]), float(mhs[i]), int(st_dirs[i])
        vwap, atr, close = float(vwaps[i]), float(atrs[i]), float(closes[i])

        if close <= 0 or np.isnan(atr) or atr <= 0:
            continue

        direction = None
        if mode == 'v1_old':
            st_bull = bool(old_st_bull_arr[i])
            ss_b = int(ema20 > ema50) + int(rsi > 55) + int(st_bull) + int(mh > 0)
            if ss_b >= 2 and rsi > 50 and not (ema20 < ema50):
                direction = 'BULLISH'
            else:
                ss_s = int(ema20 < ema50) + int(rsi < 45) + int(not st_bull) + int(mh < 0)
                if ss_s >= 2 and rsi < 50 and not (ema20 > ema50):
                    direction = 'BEARISH'
        else:
            if (st_dir == 1) and (ema20 > ema50) and (close > vwap) and (rsi >= 58.0) and (mh > 0):
                direction = 'BULLISH'
            elif (st_dir == -1) and (ema20 < ema50) and (close < vwap) and (rsi <= 42.0) and (mh < 0):
                direction = 'BEARISH'

        if not direction or dates[i + 1] != date:
            continue

        entry = float(opens[i + 1])
        start_j = i + 1

        if mode == 'v1_old':
            t_dist, s_dist, lookahead = fixed_tgt, fixed_sl, 9
        else:
            t_dist = round(max(12.0, atr * 2.5), 2)
            s_dist = round(max(8.0, atr * 1.5), 2)
            lookahead = 18

        tgt = entry + t_dist if direction == 'BULLISH' else entry - t_dist
        sl = entry - s_dist if direction == 'BULLISH' else entry + s_dist

        exit_j = start_j
        raw_pts = 0.0
        res = 'FLAT'
        hit = False
        for j in range(start_j, min(start_j + lookahead, n)):
            if dates[j] != date:
                break
            exit_j = j
            if direction == 'BULLISH':
                if lows[j] <= sl:
                    res, raw_pts, hit = 'LOSS', -s_dist, True
                    break
                if highs[j] >= tgt:
                    res, raw_pts, hit = 'WIN', t_dist, True
                    break
            else:
                if highs[j] >= sl:
                    res, raw_pts, hit = 'LOSS', -s_dist, True
                    break
                if lows[j] <= tgt:
                    res, raw_pts, hit = 'WIN', t_dist, True
                    break
        if not hit:
            raw_pts = (closes[exit_j] - entry) if direction == 'BULLISH' else (entry - closes[exit_j])
            res = 'WIN' if raw_pts > 0 else ('LOSS' if raw_pts < 0 else 'FLAT')

        pts = round(float(raw_pts - slippage), 2)
        if res == 'WIN' and pts <= 0:
            res = 'LOSS'
        pnl = round(pts * lot_size, 2)

        if res == 'LOSS':
            daily_losses[date] = daily_losses.get(date, 0) + 1
            last_loss_exit = exit_j

        busy_until = exit_j + (0 if mode == 'v1_old' else 1)

        trades.append({
            'date': date,
            'hhmm': hhmm,
            'direction': direction,
            'entry': round(entry, 2),
            'points': pts,
            'pnl_per_lot': pnl,
            'result': res,
            'rsi': round(rsi, 1),
            'aligned_true_st': (st_dir == 1) if direction == 'BULLISH' else (st_dir == -1),
            'aligned_vwap': (close > vwap) if direction == 'BULLISH' else (close < vwap),
        })

    return trades


def _pct_metrics(trades: List[Dict], years: float = 10.0) -> Dict:
    """Compute compounded % metrics + classic annualized Calmar Ratio (CAGR / Max DD %)."""
    if not trades:
        return {
            'total_trades': 0, 'wins': 0, 'losses': 0, 'win_rate': 0.0,
            'total_return_pct': 0.0, 'cagr_pct': 0.0, 'profit_factor': 0.0,
            'max_drawdown_pct': 0.0, 'calmar_ratio': 0.0, 'calmar_display': '--',
            'calmar_status': 'none', 'total_points': 0.0
        }
    wins = [t for t in trades if t['ret_pct'] > 0]
    losses = [t for t in trades if t['ret_pct'] <= 0]
    wr = round(len(wins) / len(trades) * 100.0, 1)
    tot_pts = round(sum(t['pts'] for t in trades), 1)
    gp = sum(t['ret_pct'] for t in wins)
    gl = abs(sum(t['ret_pct'] for t in losses))
    pf = round(gp / gl, 2) if gl > 0 else 99.0

    eq = 100.0
    peak = 100.0
    mdd = 0.0
    for t in trades:
        eq *= (1.0 + t['ret_pct'] / 100.0)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak * 100.0
        if dd > mdd:
            mdd = dd

    tot_pct = round(eq - 100.0, 1)
    yrs = max(0.25, years)
    cagr = round(((eq / 100.0) ** (1.0 / yrs) - 1.0) * 100.0, 2) if eq > 0 else -100.0
    mdd_r = round(mdd, 1)
    calmar = round(cagr / mdd, 2) if mdd > 0 else 0.0
    status = 'strong' if calmar >= 1.0 else ('good' if calmar >= 0.4 else ('weak' if calmar >= 0 else 'negative'))

    return {
        'total_trades': len(trades),
        'wins': len(wins),
        'losses': len(losses),
        'win_rate': wr,
        'total_return_pct': tot_pct,
        'cagr_pct': cagr,
        'profit_factor': pf,
        'max_drawdown_pct': mdd_r,
        'calmar_ratio': calmar,
        'calmar_display': f"{calmar:.2f}",
        'calmar_status': status,
        'total_points': tot_pts,
    }


def _sim_10y_fast(df: pd.DataFrame, mode: str, tf: str, slip_pct: float = 0.015) -> List[Dict]:
    """Fast numpy-backed 10-year simulation (zero lookahead, next-bar open, SL-first)."""
    opens = df['open'].values
    highs = df['high'].values
    lows = df['low'].values
    closes = df['close'].values
    ema20s = df['ema20'].values
    ema50s = df['ema50'].values
    rsis = df['rsi'].values
    mhs = df['macd_hist'].values
    st_dirs = df['st_dir'].values
    vwaps = df['vwap'].values
    atrs = df['atr14'].values
    dates = df['date'].values
    hhmms = df['hhmm'].values
    n = len(df)

    # Buggy old ST array for v1 baseline
    h, l, c = df['high'], df['low'], df['close']
    tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    old_st_bull_arr = (c > ((h + l) / 2.0 - 3.0 * tr.rolling(10).mean())).values

    intraday_cut = (tf == '30m') and mode in ('v1_old', 'v2_intraday')
    trades = []
    busy_until = -1
    last_loss_exit = -999
    daily_losses: Dict[str, int] = {}

    for i in range(60, n - 2):
        if i <= busy_until:
            continue
        date = dates[i]
        hhmm = hhmms[i]

        if mode == 'v2_intraday' and tf == '30m':
            if hhmm < '09:45' or hhmm > '14:15':
                continue
            if daily_losses.get(date, 0) >= 3:
                continue
            if (i - last_loss_exit) < 2:
                continue

        ema20, ema50 = float(ema20s[i]), float(ema50s[i])
        rsi, mh, st_dir = float(rsis[i]), float(mhs[i]), int(st_dirs[i])
        vwap, atr, close = float(vwaps[i]), float(atrs[i]), float(closes[i])
        if close <= 0 or np.isnan(atr) or atr <= 0:
            continue

        direction = None
        if mode == 'v1_old':
            stb = bool(old_st_bull_arr[i])
            ssb = int(ema20 > ema50) + int(rsi > 55) + int(stb) + int(mh > 0)
            if ssb >= 2 and rsi > 50 and not (ema20 < ema50):
                direction = 'BULLISH'
            else:
                sss = int(ema20 < ema50) + int(rsi < 45) + int(not stb) + int(mh < 0)
                if sss >= 2 and rsi < 50 and not (ema20 > ema50):
                    direction = 'BEARISH'
        elif mode == 'v2_intraday':
            b = (st_dir == 1) and (ema20 > ema50) and (rsi >= 58.0) and (mh > 0)
            s = (st_dir == -1) and (ema20 < ema50) and (rsi <= 42.0) and (mh < 0)
            if tf == '30m':
                b &= (close > vwap)
                s &= (close < vwap)
            if b:
                direction = 'BULLISH'
            elif s:
                direction = 'BEARISH'
        elif mode == 'v3_swing_long':
            if (st_dir == 1) and (ema20 > ema50) and (rsi >= 50.0):
                direction = 'BULLISH'
        elif mode == 'v3_st_flip':
            prev_st = int(st_dirs[i - 1])
            if st_dir == 1 and prev_st == -1 and ema20 > ema50:
                direction = 'BULLISH'
            elif st_dir == -1 and prev_st == 1 and ema20 < ema50:
                direction = 'BEARISH'

        if not direction:
            continue
        if intraday_cut and dates[i + 1] != date:
            continue

        entry = float(opens[i + 1])
        start_j = i + 1

        if mode == 'v1_old':
            if tf == '30m':
                t_dist, s_dist, hold_max = entry * 0.0014, entry * 0.0008, 3
            else:
                t_dist, s_dist, hold_max = entry * 0.012, entry * 0.007, 5
        elif mode == 'v2_intraday':
            t_dist, s_dist, hold_max = atr * 2.5, atr * 1.5, (8 if tf == '30m' else 15)
        else:
            t_dist, s_dist, hold_max = atr * 4.0, atr * 2.0, 30

        tgt = entry + t_dist if direction == 'BULLISH' else entry - t_dist
        sl = entry - s_dist if direction == 'BULLISH' else entry + s_dist

        exit_j = start_j
        raw_pts = 0.0
        hit = False
        for j in range(start_j, min(start_j + hold_max, n)):
            if intraday_cut and dates[j] != date:
                break
            exit_j = j
            if direction == 'BULLISH':
                # Gap-realistic fills (overnight gaps beyond SL/Target fill at open)
                if opens[j] <= sl:
                    raw_pts, hit = opens[j] - entry, True
                    break
                if opens[j] >= tgt:
                    raw_pts, hit = opens[j] - entry, True
                    break
                if lows[j] <= sl:
                    raw_pts, hit = -s_dist, True
                    break
                if highs[j] >= tgt:
                    raw_pts, hit = t_dist, True
                    break
            else:
                if opens[j] >= sl:
                    raw_pts, hit = entry - opens[j], True
                    break
                if opens[j] <= tgt:
                    raw_pts, hit = entry - opens[j], True
                    break
                if highs[j] >= sl:
                    raw_pts, hit = -s_dist, True
                    break
                if lows[j] <= tgt:
                    raw_pts, hit = t_dist, True
                    break
        if not hit:
            raw_pts = (closes[exit_j] - entry) if direction == 'BULLISH' else (entry - closes[exit_j])

        pts = float(raw_pts - entry * slip_pct / 100.0)
        ret_pct = pts / entry * 100.0
        if ret_pct < 0:
            daily_losses[date] = daily_losses.get(date, 0) + 1
            last_loss_exit = exit_j
        busy_until = exit_j + (0 if mode == 'v1_old' else 1)

        trades.append({
            'date': str(date),
            'year': str(date)[:4],
            'dir': direction,
            'pts': round(pts, 2),
            'ret_pct': ret_pct,
        })

    return trades


def run_breeze_10y_backtest(index: str = 'nifty', tf: str = '30m') -> Dict:
    """Run full 10-year (2016-2026) backtest from cached Breeze data."""
    index_key = 'banknifty' if 'bank' in index.lower() else 'nifty'
    tf_key = '1d' if tf.lower() in ('1d', '1day', 'daily') else '30m'
    cache_key = f"bt10y_{index_key}_{tf_key}"

    with _BT_LOCK:
        if cache_key in _BT_CACHE:
            return _BT_CACHE[cache_key]

    path = os.path.join(DATA_DIR, f"{index_key}_10y_{tf_key}.json")
    if not os.path.exists(path):
        return {
            'success': False,
            'index': index_key.upper(),
            'timeframe': tf_key,
            'message': f"10-year Breeze cache file not found: {os.path.basename(path)}",
        }

    with open(path, 'r', encoding='utf-8') as f:
        candles = json.load(f)

    df = build_indicator_frame(candles)
    slip_pct = 0.015 if tf_key == '30m' else 0.02

    # Buy & Hold benchmark
    c_vals = df['close'].values
    bh_ret = round((c_vals[-1] / c_vals[0] - 1.0) * 100.0, 1)
    bh_peak = np.maximum.accumulate(c_vals)
    bh_mdd = round(float(np.max((bh_peak - c_vals) / bh_peak * 100.0)), 1)
    bh_cagr = round(((c_vals[-1] / c_vals[0]) ** (1.0 / 10.0) - 1.0) * 100.0, 2)
    bh_calmar = round(bh_cagr / bh_mdd, 2) if bh_mdd > 0 else 0.0

    t_v1 = _sim_10y_fast(df, 'v1_old', tf_key, slip_pct)
    t_v2 = _sim_10y_fast(df, 'v2_intraday', tf_key, slip_pct)
    t_v3_long = _sim_10y_fast(df, 'v3_swing_long', tf_key, slip_pct)
    t_v3_flip = _sim_10y_fast(df, 'v3_st_flip', tf_key, slip_pct)

    # Year-by-year table (2017-2026)
    all_years = sorted(set(t['year'] for t in t_v3_long))
    yby = []
    for y in all_years:
        m_v1 = _pct_metrics([t for t in t_v1 if t['year'] == y], 1.0)
        m_v2 = _pct_metrics([t for t in t_v2 if t['year'] == y], 1.0)
        m_l = _pct_metrics([t for t in t_v3_long if t['year'] == y], 1.0)
        m_f = _pct_metrics([t for t in t_v3_flip if t['year'] == y], 1.0)
        yby.append({
            'year': y,
            'v1_pct': m_v1['total_return_pct'],
            'v2_pct': m_v2['total_return_pct'],
            'v3_long_trades': m_l['total_trades'],
            'v3_long_wr': m_l['win_rate'],
            'v3_long_pct': m_l['total_return_pct'],
            'v3_flip_pct': m_f['total_return_pct'],
        })

    result = {
        'success': True,
        'index': index_key.upper(),
        'timeframe': tf_key,
        'bars': len(df),
        'days': int(df['date'].nunique()),
        'date_range': f"{df['date'].iloc[0]} to {df['date'].iloc[-1]}",
        'slippage_pct': slip_pct,
        'buy_hold': {
            'total_return_pct': bh_ret,
            'cagr_pct': bh_cagr,
            'max_drawdown_pct': bh_mdd,
            'calmar_ratio': bh_calmar,
        },
        'strategies': [
            {'key': 'v1_old', 'label': 'OLD v1 (Buggy ST, Fixed Tight SL)', 'all': _pct_metrics(t_v1, 10.0), 'oos_3y': _pct_metrics([t for t in t_v1 if t['year'] >= '2024'], 3.0)},
            {'key': 'v2_intraday', 'label': 'NEW v2 Intraday (Same-Day Cutoff, Both CE/PE)', 'all': _pct_metrics(t_v2, 10.0), 'oos_3y': _pct_metrics([t for t in t_v2 if t['year'] >= '2024'], 3.0)},
            {'key': 'v3_swing_long', 'label': 'BEST v3 Swing LONG-ONLY (EMA+True ST, ATR 2/4)', 'all': _pct_metrics(t_v3_long, 10.0), 'oos_3y': _pct_metrics([t for t in t_v3_long if t['year'] >= '2024'], 3.0), 'recommended': True},
            {'key': 'v3_st_flip', 'label': 'v3 SuperTrend Flip (Both CE/PE, ATR 2/4)', 'all': _pct_metrics(t_v3_flip, 10.0), 'oos_3y': _pct_metrics([t for t in t_v3_flip if t['year'] >= '2024'], 3.0)},
        ],
        'year_by_year': yby,
        'methodology': '10-year real Breeze data, non-overlapping, next-bar-open entry, SL-first on ties, compounded % return, slippage included',
        'timestamp': datetime.now().isoformat(),
    }

    with _BT_LOCK:
        _BT_CACHE[cache_key] = result
    return result


def _summarize_loss_areas(old_trades: List[Dict], index_key: str) -> List[Dict]:
    """Identify the biggest empirical loss drivers from the v1_old baseline."""
    if not old_trades:
        return []
    items = []

    def _bucket(label: str, subset: List[Dict]):
        if not subset:
            return
        m = compute_equity_metrics(subset)
        items.append({
            'area': label,
            'trades': m['total_trades'],
            'win_rate': m['win_rate'],
            'points': m['total_points'],
            'calmar': m['calmar_display'],
        })

    _bucket('Counter True SuperTrend (Fixed in v2)', [t for t in old_trades if not t['aligned_true_st']])
    _bucket('Counter Session VWAP (Fixed in v2)', [t for t in old_trades if not t['aligned_vwap']])
    _bucket('Opening Whipsaw 09:15-09:45 (Blocked in v2)', [t for t in old_trades if t['hhmm'] < '09:45'])
    _bucket('Closing Noise 14:45+ (Blocked in v2)', [t for t in old_trades if t['hhmm'] > '14:45'])
    _bucket('Weak Neutral RSI 42-58 (Filtered in v2)', [t for t in old_trades if 42.0 <= t['rsi'] <= 58.0])
    _bucket('BULLISH (CE) Baseline', [t for t in old_trades if t['direction'] == 'BULLISH'])
    _bucket('BEARISH (PE) Baseline', [t for t in old_trades if t['direction'] == 'BEARISH'])

    items.sort(key=lambda x: x['points'])
    return items


def run_breeze_backtest(breeze_manager, index: str = 'nifty', days: int = 45, force: bool = False) -> Dict:
    """Run full walk-forward OLD vs NEW v2 backtest on real Breeze 5m candles."""
    index_key = 'banknifty' if 'bank' in index.lower() else 'nifty'
    days = max(15, min(60, int(days)))
    cache_key = f"bt_{index_key}_{days}"

    if not force:
        with _BT_LOCK:
            if cache_key in _BT_CACHE and (time.time() - _BT_CACHE_TIME.get(cache_key, 0)) < _BT_TTL_SEC:
                return _BT_CACHE[cache_key]

    candles = _fetch_breeze_chunked(breeze_manager, index_key, days_back=days)
    if len(candles) < 120:
        return {
            'success': False,
            'index': index_key.upper(),
            'message': 'Insufficient Breeze 5m historical data (check Breeze session token).',
            'timestamp': datetime.now().isoformat(),
        }

    cfg = INDEX_CONFIG.get(index_key, {})
    lot_size = int(cfg.get('lot_size', 65 if index_key == 'nifty' else 30))
    slippage = 6.0 if index_key == 'banknifty' else 2.0

    df = build_indicator_frame(candles)
    all_dates = sorted(df['date'].unique())
    split_idx = max(1, int(len(all_dates) * 0.62))
    split_date = all_dates[split_idx]

    old_all = _simulate_strategy(df, index_key, 'v1_old', slippage, lot_size)
    new_all = _simulate_strategy(df, index_key, 'v2', slippage, lot_size)

    old_oos = [t for t in old_all if t['date'] >= split_date]
    new_oos = [t for t in new_all if t['date'] >= split_date]

    daily_map: Dict[str, float] = {}
    for t in new_all:
        daily_map[t['date']] = round(daily_map.get(t['date'], 0.0) + t['points'], 2)
    daily_pts = [{'date': d, 'points': daily_map.get(d, 0.0)} for d in all_dates]

    tr_s = pd.concat([df['high'] - df['low'], (df['high'] - df['close'].shift(1)).abs(), (df['low'] - df['close'].shift(1)).abs()], axis=1).max(axis=1)
    old_bug_pct = round(float((df['close'] > ((df['high'] + df['low']) / 2.0 - 3.0 * tr_s.rolling(10).mean())).mean() * 100.0), 1)

    result = {
        'success': True,
        'index': index_key.upper(),
        'lot_size': lot_size,
        'slippage_pts': slippage,
        'candles': len(df),
        'days': len(all_dates),
        'date_range': f"{all_dates[0]} to {all_dates[-1]}",
        'oos_start': split_date,
        'oos_days': len([d for d in all_dates if d >= split_date]),
        'old_st_bug_pct': old_bug_pct,
        'true_st_bull_pct': round(float((df['st_dir'] == 1).mean() * 100.0), 1),
        'median_atr_5m': round(float(df['atr14'].median()), 1),
        'old_all': compute_equity_metrics(old_all),
        'new_all': compute_equity_metrics(new_all),
        'old_oos': compute_equity_metrics(old_oos),
        'new_oos': compute_equity_metrics(new_oos),
        'loss_areas': _summarize_loss_areas(old_all, index_key),
        'daily_v2_points': daily_pts[-15:],
        'methodology': 'Strict non-overlapping, next-bar-open entry, SL-first on ties, slippage included, intraday only',
        'timestamp': datetime.now().isoformat(),
    }

    with _BT_LOCK:
        _BT_CACHE[cache_key] = result
        _BT_CACHE_TIME[cache_key] = time.time()

    return result
