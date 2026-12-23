"""
Low-Budget Options Scanner Module
Finds liquid live option contracts where 1 lot cost <= max_budget (default Rs 1,000)
and computes the exact target premium, stop-loss, Greeks (Delta/Theta), and spot move
needed to target >= min_profit (default Rs 200 net after estimated charges).
"""

import math
import time
import threading
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from scipy.stats import norm

from global_constants import INDEX_CONFIG
from indicators_fast import TechnicalIndicatorsFast as TechnicalIndicators

# Thread-safe cache for full option chains (avoid hammering Breeze API)
_CHAIN_CACHE: Dict[str, Dict] = {}
_CHAIN_CACHE_TIME: Dict[str, float] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL_SEC = 20.0


def _bs_price_greeks(S: float, K: float, T: float, r: float, sigma: float, opt_type: str = 'CE'):
    """Black-Scholes price + (delta, gamma, theta_per_day)."""
    if S <= 0 or K <= 0 or T <= 1e-6 or sigma <= 1e-4:
        return 0.0, 0.0, 0.0, 0.0
    sqrt_t = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    if opt_type == 'CE':
        price = S * norm.cdf(d1) - K * math.exp(-r * T) * norm.cdf(d2)
        delta = norm.cdf(d1)
        theta = (-S * norm.pdf(d1) * sigma / (2 * sqrt_t) - r * K * math.exp(-r * T) * norm.cdf(d2)) / 365.0
    else:
        price = K * math.exp(-r * T) * norm.cdf(-d2) - S * norm.cdf(-d1)
        delta = norm.cdf(d1) - 1.0
        theta = (-S * norm.pdf(d1) * sigma / (2 * sqrt_t) + r * K * math.exp(-r * T) * norm.cdf(-d2)) / 365.0
    gamma = norm.pdf(d1) / (S * sigma * sqrt_t)
    return max(0.0, price), delta, gamma, theta


def _solve_iv(market_price: float, S: float, K: float, T: float, r: float, opt_type: str = 'CE') -> float:
    """Bisection implied volatility solver."""
    if market_price <= 0 or S <= 0 or K <= 0 or T <= 1e-6:
        return 0.14
    intrinsic = max(0.0, S - K) if opt_type == 'CE' else max(0.0, K - S)
    if market_price <= intrinsic + 0.05:
        return 0.14
    lo, hi = 0.03, 1.50
    for _ in range(45):
        mid = 0.5 * (lo + hi)
        p, _, _, _ = _bs_price_greeks(S, K, T, r, mid, opt_type)
        if p < market_price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _estimate_spot_move(delta: float, gamma: float, req_option_move: float) -> Optional[float]:
    """Estimate underlying spot move (pts) required for req_option_move using Delta + Gamma."""
    abs_d = abs(delta)
    if req_option_move <= 0:
        return 0.0
    if gamma > 1e-7:
        disc = abs_d * abs_d + 2.0 * gamma * req_option_move
        if disc >= 0:
            move = (-abs_d + math.sqrt(disc)) / gamma
            return round(move, 1)
    if abs_d > 1e-4:
        return round(req_option_move / abs_d, 1)
    return None


def _parse_dte(expiry_str: str) -> float:
    """Compute approximate fractional days to expiry at 15:30 IST."""
    try:
        exp_dt = datetime.strptime(expiry_str, "%d-%b-%Y").replace(hour=15, minute=30)
        now = datetime.now()
        return max(0.05, (exp_dt - now).total_seconds() / 86400.0)
    except Exception:
        return 5.0


def _get_full_breeze_chain(breeze_manager, index: str = 'nifty') -> Optional[Dict]:
    """Fetch and cache the full Breeze option chain (all strikes, including far OTM)."""
    index_key = 'banknifty' if 'bank' in index.lower() else 'nifty'
    cache_key = f"full_{index_key}"

    with _CACHE_LOCK:
        if cache_key in _CHAIN_CACHE and (time.time() - _CHAIN_CACHE_TIME.get(cache_key, 0)) < _CACHE_TTL_SEC:
            return _CHAIN_CACHE[cache_key]

    if not breeze_manager or not breeze_manager.is_connected():
        return None

    sym = breeze_manager.symbols[index_key]
    quote = breeze_manager.get_live_price(index_key)
    spot = float(quote['ltp']) if quote and quote.get('ltp') else 0.0

    today = datetime.now()
    cached_exp = breeze_manager.cache.get(f"{index_key}_expiry")
    expiries_to_try: List[str] = []
    if cached_exp:
        expiries_to_try.append(cached_exp)

    # Nifty has weekly expiries (scan 0..10 days); BankNifty is monthly (check up to 42 days on Tue/Wed/Thu)
    if index_key == 'nifty':
        for offset in range(0, 12):
            exp_dt = (today + timedelta(days=offset)).strftime("%d-%b-%Y")
            if exp_dt not in expiries_to_try:
                expiries_to_try.append(exp_dt)
    else:
        for offset in range(0, 42):
            dt = today + timedelta(days=offset)
            # Check Tue(1), Wed(2), Thu(3) or last week of month
            if dt.weekday() in (1, 2, 3) or offset <= 10:
                exp_dt = dt.strftime("%d-%b-%Y")
                if exp_dt not in expiries_to_try:
                    expiries_to_try.append(exp_dt)

    for expiry_str in expiries_to_try:
        try:
            oc_calls = breeze_manager.breeze.get_option_chain_quotes(
                stock_code=sym['stock_code'],
                exchange_code='NFO',
                product_type='options',
                expiry_date=expiry_str,
                right='call',
                strike_price=''
            )
            calls_raw = (oc_calls or {}).get('Success') or []
            if not calls_raw:
                continue

            oc_puts = breeze_manager.breeze.get_option_chain_quotes(
                stock_code=sym['stock_code'],
                exchange_code='NFO',
                product_type='options',
                expiry_date=expiry_str,
                right='put',
                strike_price=''
            )
            puts_raw = (oc_puts or {}).get('Success') or []

            breeze_manager.cache[f"{index_key}_expiry"] = expiry_str
            result = {
                'spot': spot,
                'expiry': expiry_str,
                'calls': calls_raw,
                'puts': puts_raw,
                'source': 'Breeze'
            }
            with _CACHE_LOCK:
                _CHAIN_CACHE[cache_key] = result
                _CHAIN_CACHE_TIME[cache_key] = time.time()
            return result
        except Exception as e:
            print(f"[BUDGET_OPTIONS] Failed expiry {expiry_str} for {index_key}: {e}")
            continue

    return None


def _analyze_market_context(candles: Optional[List[Dict]], spot: float) -> Dict:
    """Summarize short-term market bias and breakout trigger levels."""
    if not candles or len(candles) < 15:
        return {
            'bias': 'WAIT',
            'label': 'Insufficient candle data',
            'rsi': None,
            'ema20': None,
            'ema50': None,
            'supertrend': 'neutral',
            'bull_trigger': None,
            'bear_trigger': None,
        }

    ind = TechnicalIndicators.calculate_all(candles)
    rsi = float(ind.get('rsi', 50) or 50)
    ema20 = ind.get('ema_20')
    ema50 = ind.get('ema_50')
    st = (ind.get('supertrend') or {}).get('trend', 'neutral')
    pivots = ind.get('pivot_points') or {}
    r1 = pivots.get('r1')
    r2 = pivots.get('r2')
    s1 = pivots.get('s1')
    s2 = pivots.get('s2')

    # Clean breakout triggers
    bull_candidates = [v for v in [r2, r1, ema50] if v is not None and v >= spot - 25]
    bear_candidates = [v for v in [s2, s1, ema20] if v is not None and v <= spot + 25]
    bull_trigger = round(max(bull_candidates), 1) if bull_candidates else round(spot + 25, 1)
    bear_trigger = round(min(bear_candidates), 1) if bear_candidates else round(spot - 25, 1)

    bull_score = 0
    bear_score = 0
    if ema20 and ema50:
        if ema20 > ema50:
            bull_score += 1
        elif ema20 < ema50:
            bear_score += 1
    if rsi >= 56:
        bull_score += 1
    elif rsi <= 44:
        bear_score += 1
    if st == 'bullish':
        bull_score += 1
    elif st == 'bearish':
        bear_score += 1

    if bull_score >= 2 and rsi >= 55:
        bias = 'BULLISH'
        label = 'Bullish Momentum — Favor CE Setup'
    elif bear_score >= 2 and rsi <= 45:
        bias = 'BEARISH'
        label = 'Bearish Momentum — Favor PE Setup'
    else:
        bias = 'WAIT'
        label = 'Range-Bound / Chop — Wait for Breakout'

    return {
        'bias': bias,
        'label': label,
        'rsi': round(rsi, 1),
        'ema20': round(float(ema20), 1) if ema20 else None,
        'ema50': round(float(ema50), 1) if ema50 else None,
        'supertrend': st,
        'r2': round(float(r2), 1) if r2 else None,
        's2': round(float(s2), 1) if s2 else None,
        'bull_trigger': bull_trigger,
        'bear_trigger': bear_trigger,
    }


def _process_side(
    raw_rows: List[Dict],
    opt_type: str,
    spot: float,
    dte: float,
    lot_size: int,
    max_budget: float,
    min_profit: float,
    charges: float,
) -> List[Dict]:
    """Filter, price-check, compute Greeks & rank affordable options on one side."""
    T = dte / 365.0
    r = 0.065
    req_gross = min_profit / lot_size
    req_net = (min_profit + charges) / lot_size
    max_ltp = max_budget / lot_size

    results = []
    for row in raw_rows:
        try:
            strike = float(row.get('strike_price') or 0)
            ltp = float(row.get('ltp') or 0)
            oi = float(row.get('open_interest') or 0)
            vol = float(row.get('total_quantity_traded') or 0)
            bid = float(row.get('best_bid_price') or 0)
            ask = float(row.get('best_offer_price') or 0)
            chg_oi = float(row.get('chnge_oi') or 0)
        except (TypeError, ValueError):
            continue

        if strike <= 0 or ltp < 1.0 or ltp > max_ltp:
            continue
        if opt_type == 'CE' and spot > 0 and strike < spot:
            continue
        if opt_type == 'PE' and spot > 0 and strike > spot:
            continue

        cost = round(ltp * lot_size, 2)
        iv = _solve_iv(ltp, spot, strike, T, r, opt_type)
        _, delta, gamma, theta = _bs_price_greeks(spot, strike, T, r, iv, opt_type)
        spot_move_gross = _estimate_spot_move(delta, gamma, req_gross)
        spot_move_net = _estimate_spot_move(delta, gamma, req_net)

        target_gross = round(ltp + req_gross, 2)
        target_net = round(ltp + req_net, 2)
        sl_ltp = round(max(0.05, ltp * 0.82), 2)
        sl_loss = round((ltp - sl_ltp) * lot_size, 2)
        risk_pts = max(0.05, ltp - sl_ltp)
        rr = round((target_net - ltp) / risk_pts, 2)

        theta_pct = round(abs(theta) / ltp * 100.0, 1) if ltp > 0 else 0.0
        spread = round(max(0.0, ask - bid), 2) if (bid > 0 and ask > 0) else 0.0
        dist_otm = round(abs(strike - spot), 1)

        # Rank closest-to-money (higher delta), high liquidity, tight spread
        liq_score = math.log10(max(10.0, oi)) + math.log10(max(10.0, vol))
        spread_penalty = spread * 3.0
        rank_score = round((abs(delta) * 100.0) + (liq_score * 1.5) - spread_penalty, 2)

        results.append({
            'strike': int(strike),
            'option_type': opt_type,
            'label': f"{int(strike)} {opt_type}",
            'ltp': round(ltp, 2),
            'bid': round(bid, 2),
            'ask': round(ask, 2),
            'spread': spread,
            'cost_per_lot': cost,
            'lot_size': lot_size,
            'dist_otm': dist_otm,
            'oi': int(oi),
            'volume': int(vol),
            'change_oi': int(chg_oi),
            'iv_pct': round(iv * 100.0, 1),
            'delta': round(delta, 3),
            'theta_day': round(theta, 2),
            'theta_pct_day': theta_pct,
            'req_move_gross': round(req_gross, 2),
            'req_move_net': round(req_net, 2),
            'target_ltp_gross': target_gross,
            'target_ltp_net': target_net,
            'gross_profit_at_net_target': round((target_net - ltp) * lot_size, 2),
            'est_net_profit': round(min_profit, 2),
            'sl_ltp': sl_ltp,
            'sl_loss_gross': sl_loss,
            'risk_reward': rr,
            'spot_move_gross': spot_move_gross,
            'spot_move_net': spot_move_net,
            'score': rank_score,
        })

    results.sort(key=lambda x: x['score'], reverse=True)
    return results[:10]


def scan_budget_options(
    breeze_manager,
    candles: Optional[List[Dict]],
    index: str = 'nifty',
    max_budget: float = 1000.0,
    min_profit: float = 200.0,
    charges: float = 55.0,
) -> Dict:
    """Return top affordable CE and PE option candidates with live Greeks & market context."""
    index_key = 'banknifty' if 'bank' in index.lower() else 'nifty'
    lot_size = INDEX_CONFIG.get(index_key, {}).get('lot_size', 65 if index_key == 'nifty' else 30)

    max_budget = max(100.0, min(100000.0, float(max_budget)))
    min_profit = max(50.0, min(50000.0, float(min_profit)))
    charges = max(0.0, min(500.0, float(charges)))

    chain_data = _get_full_breeze_chain(breeze_manager, index_key)
    if not chain_data or not chain_data.get('spot'):
        return {
            'success': False,
            'index': index_key.upper(),
            'lot_size': lot_size,
            'budget': max_budget,
            'min_profit': min_profit,
            'charges': charges,
            'message': f"Live Breeze option chain unavailable for {index_key.upper()} right now.",
            'calls': [],
            'puts': [],
            'top_ce': None,
            'top_pe': None,
            'market': _analyze_market_context(candles, 0.0),
            'timestamp': datetime.now().isoformat(),
        }

    spot = float(chain_data['spot'])
    expiry = chain_data['expiry']
    dte = _parse_dte(expiry)
    market = _analyze_market_context(candles, spot)

    calls = _process_side(chain_data['calls'], 'CE', spot, dte, lot_size, max_budget, min_profit, charges)
    puts = _process_side(chain_data['puts'], 'PE', spot, dte, lot_size, max_budget, min_profit, charges)

    return {
        'success': True,
        'index': index_key.upper(),
        'source': chain_data['source'],
        'spot': round(spot, 2),
        'expiry': expiry,
        'days_to_expiry': round(dte, 1),
        'lot_size': lot_size,
        'budget': max_budget,
        'max_premium': round(max_budget / lot_size, 2),
        'min_profit': min_profit,
        'charges': charges,
        'market': market,
        'top_ce': calls[0] if calls else None,
        'top_pe': puts[0] if puts else None,
        'calls': calls,
        'puts': puts,
        'timestamp': datetime.now().isoformat(),
    }
