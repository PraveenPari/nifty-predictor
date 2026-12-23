"""
Trade Analytics Module (v2 - Walk-Forward Validated on 31-day Breeze History)
Calculates historical trades in the recent window with real multi-indicator confluence,
dynamic ATR-based Stop-Loss / Target, Calmar Ratio, Profit Factor, and Max Drawdown.

Key fixes vs v1 (based on 31-day real Breeze loss anatomy):
1. Uses TRUE iterative SuperTrend(10, 3) (v1 had a bug returning bullish 99.6% of the time).
2. Requires multi-day warmup so EMA50, Wilder RSI(14), ATR(14), and SuperTrend are never None.
3. Requires strict confluence: True SuperTrend + EMA20/50 + Session VWAP/TP-Avg + MACD + RSI (>=58 / <=42).
4. Uses dynamic ATR-based stops & targets (SL = 1.5*ATR, Target = 2.5*ATR) instead of tiny fixed
   20/40-pt stops that got wicked out by normal 5m candles (NIFTY ATR~28, BANKNIFTY ATR~89).
5. Blocks opening whipsaw (<09:45) and closing noise (>14:45).
6. Enforces non-overlapping positions, SL-first conservative tie-breaking, 3-bar post-SL cooldown,
   and max 3 losses/day circuit breaker.
7. Uses current NSE lot sizes from global_constants.INDEX_CONFIG (NIFTY=65, BANKNIFTY=30).
"""

from datetime import datetime, timedelta
from typing import Dict, List, Optional
import numpy as np
import pandas as pd

from global_constants import INDEX_CONFIG
from indicators_fast import TechnicalIndicatorsFast


def build_indicator_frame(candles: List[Dict]) -> pd.DataFrame:
    """Compute vectorized causal indicators over a sorted list of OHLCV candle dicts."""
    df = pd.DataFrame(candles).copy()
    if 'time' not in df.columns and 'timestamp' in df.columns:
        df['time'] = df['timestamp']
    df['time'] = df['time'].astype(str)
    df = df.drop_duplicates(subset=['time']).sort_values('time').reset_index(drop=True)

    for col in ('open', 'high', 'low', 'close'):
        df[col] = df[col].astype(float)
    if 'volume' not in df.columns:
        df['volume'] = 0.0
    else:
        df['volume'] = pd.to_numeric(df['volume'], errors='coerce').fillna(0.0)

    df['date'] = df['time'].str.slice(0, 10)
    df['hhmm'] = df['time'].str.slice(11, 16)

    c, h, l, v = df['close'], df['high'], df['low'], df['volume']

    df['ema20'] = c.ewm(span=20, adjust=False).mean()
    df['ema50'] = c.ewm(span=50, adjust=False).mean()

    # Wilder RSI(14)
    delta = c.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    df['rsi'] = (100.0 - (100.0 / (1.0 + rs))).fillna(50.0)

    # MACD (12, 26, 9)
    ema12 = c.ewm(span=12, adjust=False).mean()
    ema26 = c.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    sig = macd.ewm(span=9, adjust=False).mean()
    df['macd_hist'] = macd - sig

    # Wilder ATR(14)
    prev_c = c.shift(1)
    tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
    df['atr14'] = tr.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()

    # Wilder ADX(14)
    up_move = h - h.shift(1)
    down_move = l.shift(1) - l
    plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=df.index)
    atr_nz = df['atr14'].replace(0, np.nan)
    plus_di = 100.0 * plus_dm.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean() / atr_nz
    minus_di = 100.0 * minus_dm.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean() / atr_nz
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    df['adx'] = dx.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean().fillna(0.0)

    # TRUE Iterative SuperTrend(10, 3.0)
    st_dir, fu, fl = TechnicalIndicatorsFast.supertrend_series(h, l, c, period=10, multiplier=3.0)
    df['st_dir'] = st_dir
    df['st_upper'] = fu
    df['st_lower'] = fl

    # Session VWAP (uses Typical Price expanding mean when index cash volume is 0)
    tp = (h + l + c) / 3.0
    if (v > 0).sum() > len(df) * 0.2:
        v_safe = v.replace(0, 1.0)
        df['vwap'] = (tp * v_safe).groupby(df['date']).cumsum() / v_safe.groupby(df['date']).cumsum()
    else:
        df['vwap'] = tp.groupby(df['date']).expanding().mean().reset_index(level=0, drop=True)

    return df


def compute_equity_metrics(trades_chrono: List[Dict]) -> Dict:
    """Compute Win Rate, Profit Factor, Max Drawdown, Calmar Ratio, Expectancy & Streak."""
    decided = [t for t in trades_chrono if t['result'] in ('WIN', 'LOSS', 'FLAT')]
    wins_list = [t for t in decided if t['result'] == 'WIN']
    losses_list = [t for t in decided if t['result'] == 'LOSS']

    wins = len(wins_list)
    losses = len(losses_list)
    flats = sum(1 for t in decided if t['result'] == 'FLAT')
    active = sum(1 for t in trades_chrono if t['result'] == 'ACTIVE')

    total_decided = wins + losses
    win_rate = round((wins / total_decided * 100.0), 1) if total_decided > 0 else 0.0
    total_points = round(sum(t['points'] for t in decided), 2)
    total_pnl = round(sum(t['pnl_per_lot'] for t in decided), 2)

    gross_profit_pts = sum(t['points'] for t in wins_list)
    gross_loss_pts = abs(sum(t['points'] for t in losses_list))
    profit_factor = round(gross_profit_pts / gross_loss_pts, 2) if gross_loss_pts > 0 else (99.0 if gross_profit_pts > 0 else 0.0)

    avg_win_pts = round(gross_profit_pts / wins, 2) if wins > 0 else 0.0
    avg_loss_pts = round(-gross_loss_pts / losses, 2) if losses > 0 else 0.0
    expectancy_pts = round(total_points / total_decided, 2) if total_decided > 0 else 0.0

    # Peak-to-trough Max Drawdown & Calmar Ratio (cumulative session return / max drawdown)
    running_pts = peak_pts = max_dd_pts = 0.0
    running_pnl = peak_pnl = max_dd_pnl = 0.0
    for t in decided:
        running_pts += t['points']
        peak_pts = max(peak_pts, running_pts)
        max_dd_pts = max(max_dd_pts, peak_pts - running_pts)

        running_pnl += t['pnl_per_lot']
        peak_pnl = max(peak_pnl, running_pnl)
        max_dd_pnl = max(max_dd_pnl, peak_pnl - running_pnl)

    max_dd_pts = round(max_dd_pts, 2)
    max_dd_pnl = round(max_dd_pnl, 2)

    if not decided:
        calmar_ratio = None
        calmar_display = '--'
        calmar_status = 'none'
    elif max_dd_pnl > 0:
        calmar_ratio = round(total_pnl / max_dd_pnl, 2)
        calmar_display = f"{calmar_ratio:.2f}"
        if calmar_ratio >= 2.0:
            calmar_status = 'strong'
        elif calmar_ratio >= 1.0:
            calmar_status = 'good'
        elif calmar_ratio >= 0:
            calmar_status = 'weak'
        else:
            calmar_status = 'negative'
    elif total_pnl > 0:
        calmar_ratio = None
        calmar_display = '∞ (No DD)'
        calmar_status = 'no_dd'
    else:
        calmar_ratio = 0.0
        calmar_display = '0.00'
        calmar_status = 'weak'

    # Current streak from decided W/L trades
    wl_only = [t for t in trades_chrono if t['result'] in ('WIN', 'LOSS')]
    streak = {'type': 'NONE', 'count': 0}
    if wl_only:
        last_res = wl_only[-1]['result']
        cnt = 0
        for t in reversed(wl_only):
            if t['result'] == last_res:
                cnt += 1
            else:
                break
        streak = {'type': 'WINNING' if last_res == 'WIN' else 'LOSING', 'count': cnt}

    return {
        'total_trades': len(trades_chrono),
        'wins': wins,
        'losses': losses,
        'flats': flats,
        'active': active,
        'win_rate': win_rate,
        'total_points': total_points,
        'total_pnl': total_pnl,
        'profit_factor': profit_factor,
        'avg_win_pts': avg_win_pts,
        'avg_loss_pts': avg_loss_pts,
        'expectancy_pts': expectancy_pts,
        'max_drawdown_pts': max_dd_pts,
        'max_drawdown_pnl': max_dd_pnl,
        'calmar_ratio': calmar_ratio,
        'calmar_display': calmar_display,
        'calmar_status': calmar_status,
        'streak': streak,
    }


def analyze_recent_trades(candles: List[Dict], index: str = 'nifty', hours: int = 5) -> Dict:
    """
    Generate & validate trades using the walk-forward-validated v2 confluence + ATR strategy.
    Uses full candle history for indicator warmup (EMA50, ATR14, SuperTrend) and filters
    the returned trades to the requested recent hours window (measured in trading candles).
    """
    index_key = 'banknifty' if 'bank' in index.lower() else 'nifty'
    cfg = INDEX_CONFIG.get(index_key, {})
    lot_size = int(cfg.get('lot_size', 65 if index_key == 'nifty' else 30))
    strike_step = int(cfg.get('strike_step', 100 if index_key == 'banknifty' else 50))

    if not candles or len(candles) < 30:
        empty_summary = compute_equity_metrics([])
        empty_summary['index'] = index_key.upper()
        empty_summary['lot_size'] = lot_size
        empty_summary['strategy_version'] = 'v2_confluence_atr'
        empty_summary['filters'] = {'skipped_session_time': 0, 'skipped_sl_cooldown': 0, 'skipped_max_daily_loss': 0}
        return {'trades': [], 'summary': empty_summary}

    df = build_indicator_frame(candles)
    warmup = min(50, max(15, len(df) // 4))

    # Strategy v2 parameters (validated out-of-sample on 31 real Breeze trading days)
    sl_atr_mult = 1.5
    tgt_atr_mult = 2.5
    rsi_bull_min = 58.0
    rsi_bear_max = 42.0
    no_open_before = '09:45'
    no_entry_after = '14:45'
    lookahead = 18       # up to 90 minutes (18 x 5m candles)
    post_exit_cd = 1     # 1 candle breather after exit (non-overlapping)
    post_sl_cd = 3       # 3 candles (15 min) cooldown after a Stop Loss
    max_losses_day = 3   # circuit breaker per trading day

    # Cutoff for which trades to display (last N hours of trading candles, ~12 candles/hour)
    window_candles = max(12, int(hours) * 12)
    display_start_idx = max(warmup, len(df) - window_candles)

    all_trades = []
    busy_until = -1
    last_loss_exit = -999
    daily_losses: Dict[str, int] = {}
    skipped_time = 0
    skipped_sl_cd = 0
    skipped_daily_cap = 0

    for i in range(warmup, len(df)):
        if i <= busy_until:
            continue
        row = df.iloc[i]
        date = row['date']
        hhmm = row['hhmm']

        if hhmm < no_open_before or hhmm > no_entry_after:
            if i >= display_start_idx:
                skipped_time += 1
            continue
        if daily_losses.get(date, 0) >= max_losses_day:
            if i >= display_start_idx:
                skipped_daily_cap += 1
            continue
        if (i - last_loss_exit) < post_sl_cd:
            if i >= display_start_idx:
                skipped_sl_cd += 1
            continue

        ema20 = float(row['ema20'])
        ema50 = float(row['ema50'])
        rsi = float(row['rsi'])
        macd_hist = float(row['macd_hist'])
        st_dir = int(row['st_dir'])
        vwap = float(row['vwap'])
        atr = float(row['atr14']) if not pd.isna(row['atr14']) else 0.0
        adx = float(row['adx'])
        close = float(row['close'])

        if close <= 0 or atr <= 0:
            continue

        direction = None
        reasons: List[str] = []

        if (st_dir == 1) and (ema20 > ema50) and (close > vwap) and (rsi >= rsi_bull_min) and (macd_hist > 0):
            direction = 'BULLISH'
            reasons = [
                'SuperTrend Buy (True)',
                'EMA 20 > 50 Trend',
                'Price > Session VWAP',
                f'RSI {rsi:.1f} Bullish Momentum',
                f'MACD +{macd_hist:.2f}'
            ]
        elif (st_dir == -1) and (ema20 < ema50) and (close < vwap) and (rsi <= rsi_bear_max) and (macd_hist < 0):
            direction = 'BEARISH'
            reasons = [
                'SuperTrend Sell (True)',
                'EMA 20 < 50 Downtrend',
                'Price < Session VWAP',
                f'RSI {rsi:.1f} Bearish Momentum',
                f'MACD {macd_hist:.2f}'
            ]

        if not direction:
            continue

        # Target & Stop-Loss scaled dynamically to real 5m ATR(14)
        s_dist = round(max(8.0, atr * sl_atr_mult), 2)
        t_dist = round(max(12.0, atr * tgt_atr_mult), 2)

        entry_price = close
        atm_strike = round(entry_price / strike_step) * strike_step
        opt_type = 'CE' if direction == 'BULLISH' else 'PE'
        action = f"BUY {index_key.upper()} {int(atm_strike)} {opt_type}"

        if direction == 'BULLISH':
            target_price = round(entry_price + t_dist, 2)
            stop_price = round(entry_price - s_dist, 2)
        else:
            target_price = round(entry_price - t_dist, 2)
            stop_price = round(entry_price + s_dist, 2)

        # Conservative outcome resolution (SL checked BEFORE target on same candle; no overnight hold)
        result = 'ACTIVE'
        exit_price = entry_price
        points = 0.0
        exit_j = i
        same_day_future = 0

        for j in range(i + 1, min(i + 1 + lookahead, len(df))):
            fc = df.iloc[j]
            if fc['date'] != date:
                break
            same_day_future += 1
            exit_j = j
            fc_high = float(fc['high'])
            fc_low = float(fc['low'])

            if direction == 'BULLISH':
                if fc_low <= stop_price:
                    result = 'LOSS'
                    exit_price = stop_price
                    points = -s_dist
                    break
                if fc_high >= target_price:
                    result = 'WIN'
                    exit_price = target_price
                    points = t_dist
                    break
            else:
                if fc_high >= stop_price:
                    result = 'LOSS'
                    exit_price = stop_price
                    points = -s_dist
                    break
                if fc_low <= target_price:
                    result = 'WIN'
                    exit_price = target_price
                    points = t_dist
                    break
        else:
            if same_day_future > 0:
                last_close = float(df.iloc[exit_j]['close'])
                raw_pts = (last_close - entry_price) if direction == 'BULLISH' else (entry_price - last_close)
                is_still_open = (exit_j >= len(df) - 1) and (same_day_future < lookahead)
                if is_still_open:
                    result = 'ACTIVE'
                else:
                    result = 'WIN' if raw_pts > 0 else ('LOSS' if raw_pts < 0 else 'FLAT')
                exit_price = round(last_close, 2)
                points = round(raw_pts, 2)

        pnl = round(points * lot_size, 2)
        if result == 'LOSS':
            daily_losses[date] = daily_losses.get(date, 0) + 1
            last_loss_exit = exit_j

        busy_until = exit_j + post_exit_cd if result != 'ACTIVE' else len(df)

        all_trades.append({
            '_idx': i,
            'time': str(row['time']),
            'direction': direction,
            'action': action,
            'strike': int(atm_strike),
            'option_type': opt_type,
            'entry': round(entry_price, 2),
            'target': target_price,
            'stop_loss': stop_price,
            'exit': round(exit_price, 2),
            'result': result,
            'points': round(points, 2),
            'pnl_per_lot': pnl,
            'lot_size': lot_size,
            'rr_ratio': round(t_dist / s_dist, 2),
            'reason': ', '.join(reasons[:3]),
            'indicators': {
                'rsi': round(rsi, 2),
                'ema20': round(ema20, 2),
                'ema50': round(ema50, 2),
                'macd_hist': round(macd_hist, 2),
                'supertrend': 'bullish' if st_dir == 1 else 'bearish',
                'vwap': round(vwap, 2),
                'atr': round(atr, 2),
                'adx': round(adx, 2),
                'reasons_all': reasons,
            },
        })

    # Filter to display window
    window_trades = [t for t in all_trades if t['_idx'] >= display_start_idx]
    summary = compute_equity_metrics(window_trades)
    summary['index'] = index_key.upper()
    summary['lot_size'] = lot_size
    summary['strategy_version'] = 'v2_confluence_atr'
    summary['filters'] = {
        'skipped_session_time': skipped_time,
        'skipped_sl_cooldown': skipped_sl_cd,
        'skipped_max_daily_loss': skipped_daily_cap,
    }

    for t in window_trades:
        t.pop('_idx', None)

    return {
        'trades': list(reversed(window_trades)),
        'summary': summary,
    }
