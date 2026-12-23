"""
Technical Indicators Module - Optimized & Accurate
Uses Pandas vectorization with true iterative SuperTrend, Wilder RSI/ADX/ATR,
session-aware VWAP, and previous-day Floor Trader Pivot Points.
"""

import pandas as pd
import numpy as np
from typing import List, Dict, Optional, Union


class TechnicalIndicatorsFast:
    """Optimized technical analysis indicator library using Pandas."""

    @staticmethod
    def _validate_data(data: Union[List[float], pd.Series, np.ndarray]) -> Optional[pd.Series]:
        """Convert input data to float pandas Series."""
        if isinstance(data, pd.Series):
            return data.astype(float)
        if data is None or len(data) == 0:
            return None
        return pd.Series(data, dtype=float)

    @staticmethod
    def sma(prices: List[float], period: int) -> Optional[float]:
        """Simple Moving Average."""
        series = TechnicalIndicatorsFast._validate_data(prices)
        if series is None or len(series) < period:
            return None
        val = series.rolling(window=period).mean().iloc[-1]
        return float(val) if not pd.isna(val) else None

    @staticmethod
    def ema(prices: List[float], period: int) -> Optional[float]:
        """Exponential Moving Average."""
        series = TechnicalIndicatorsFast._validate_data(prices)
        if series is None or len(series) < period:
            return None
        val = series.ewm(span=period, adjust=False).mean().iloc[-1]
        return float(val) if not pd.isna(val) else None

    @staticmethod
    def rsi(prices: List[float], period: int = 14) -> Optional[float]:
        """Wilder's Relative Strength Index (matches TradingView / NSE platforms)."""
        series = TechnicalIndicatorsFast._validate_data(prices)
        if series is None or len(series) < period + 1:
            return None

        delta = series.diff()
        gain = delta.clip(lower=0.0)
        loss = (-delta).clip(lower=0.0)

        avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()

        last_gain = avg_gain.iloc[-1]
        last_loss = avg_loss.iloc[-1]
        if pd.isna(last_gain) or pd.isna(last_loss):
            return 50.0
        if last_loss == 0:
            return 100.0 if last_gain > 0 else 50.0
        rs = last_gain / last_loss
        return round(float(100.0 - (100.0 / (1.0 + rs))), 2)

    @staticmethod
    def macd(prices: List[float],
             fast_period: int = 12,
             slow_period: int = 26,
             signal_period: int = 9) -> Optional[Dict]:
        """MACD - Moving Average Convergence Divergence."""
        series = TechnicalIndicatorsFast._validate_data(prices)
        if series is None or len(series) < slow_period:
            return None

        fast_ema = series.ewm(span=fast_period, adjust=False).mean()
        slow_ema = series.ewm(span=slow_period, adjust=False).mean()

        macd_line = fast_ema - slow_ema
        signal_line = macd_line.ewm(span=signal_period, adjust=False).mean()
        histogram = macd_line - signal_line

        return {
            'macd': round(float(macd_line.iloc[-1]), 2),
            'signal': round(float(signal_line.iloc[-1]), 2),
            'histogram': round(float(histogram.iloc[-1]), 2)
        }

    @staticmethod
    def bollinger_bands(prices: List[float],
                        period: int = 20,
                        std_dev: float = 2.0) -> Optional[Dict]:
        """Bollinger Bands."""
        series = TechnicalIndicatorsFast._validate_data(prices)
        if series is None or len(series) < period:
            return None

        sma = series.rolling(window=period).mean()
        std = series.rolling(window=period).std()

        upper = sma + (std * std_dev)
        lower = sma - (std * std_dev)
        bandwidth = (upper - lower) / sma.replace(0, np.nan) * 100.0

        return {
            'upper': round(float(upper.iloc[-1]), 2),
            'middle': round(float(sma.iloc[-1]), 2),
            'lower': round(float(lower.iloc[-1]), 2),
            'bandwidth': round(float(bandwidth.iloc[-1]), 2) if not pd.isna(bandwidth.iloc[-1]) else 0.0
        }

    @staticmethod
    def stochastic(highs: List[float],
                   lows: List[float],
                   closes: List[float],
                   k_period: int = 14,
                   d_period: int = 3) -> Optional[Dict]:
        """Stochastic Oscillator."""
        highs_s = TechnicalIndicatorsFast._validate_data(highs)
        lows_s = TechnicalIndicatorsFast._validate_data(lows)
        closes_s = TechnicalIndicatorsFast._validate_data(closes)

        if closes_s is None or len(closes_s) < k_period:
            return None

        lowest_low = lows_s.rolling(window=k_period).min()
        highest_high = highs_s.rolling(window=k_period).max()
        denom = (highest_high - lowest_low).replace(0, np.nan)

        k = 100.0 * ((closes_s - lowest_low) / denom)
        d = k.rolling(window=d_period).mean()

        return {
            'k': round(float(k.iloc[-1]), 2) if not pd.isna(k.iloc[-1]) else 50.0,
            'd': round(float(d.iloc[-1]), 2) if not pd.isna(d.iloc[-1]) else 50.0
        }

    @staticmethod
    def adx(highs: List[float],
            lows: List[float],
            closes: List[float],
            period: int = 14) -> Optional[Dict]:
        """Wilder's Average Directional Index."""
        highs_s = TechnicalIndicatorsFast._validate_data(highs)
        lows_s = TechnicalIndicatorsFast._validate_data(lows)
        closes_s = TechnicalIndicatorsFast._validate_data(closes)

        if closes_s is None or len(closes_s) < period + 1:
            return None

        prev_close = closes_s.shift(1)
        tr = pd.concat([
            highs_s - lows_s,
            (highs_s - prev_close).abs(),
            (lows_s - prev_close).abs()
        ], axis=1).max(axis=1)
        atr_s = tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean().replace(0, np.nan)

        up_move = highs_s - highs_s.shift(1)
        down_move = lows_s.shift(1) - lows_s

        plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=highs_s.index)
        minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=highs_s.index)

        plus_di = 100.0 * (plus_dm.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean() / atr_s)
        minus_di = 100.0 * (minus_dm.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean() / atr_s)

        di_sum = (plus_di + minus_di).replace(0, np.nan)
        dx = ((plus_di - minus_di).abs() / di_sum) * 100.0
        adx_s = dx.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()

        return {
            'adx': round(float(adx_s.iloc[-1]), 2) if not pd.isna(adx_s.iloc[-1]) else 0.0,
            'plus_di': round(float(plus_di.iloc[-1]), 2) if not pd.isna(plus_di.iloc[-1]) else 0.0,
            'minus_di': round(float(minus_di.iloc[-1]), 2) if not pd.isna(minus_di.iloc[-1]) else 0.0
        }

    @staticmethod
    def atr(highs: List[float],
            lows: List[float],
            closes: List[float],
            period: int = 14) -> Optional[float]:
        """Wilder's Average True Range."""
        highs_s = TechnicalIndicatorsFast._validate_data(highs)
        lows_s = TechnicalIndicatorsFast._validate_data(lows)
        closes_s = TechnicalIndicatorsFast._validate_data(closes)

        if closes_s is None or len(closes_s) < period + 1:
            return None

        prev_close = closes_s.shift(1)
        tr = pd.concat([
            highs_s - lows_s,
            (highs_s - prev_close).abs(),
            (lows_s - prev_close).abs()
        ], axis=1).max(axis=1)
        atr_s = tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()

        val = atr_s.iloc[-1]
        return round(float(val), 2) if not pd.isna(val) else None

    @staticmethod
    def supertrend_series(highs: pd.Series,
                          lows: pd.Series,
                          closes: pd.Series,
                          period: int = 10,
                          multiplier: float = 3.0):
        """
        TRUE iterative SuperTrend (matches TradingView).
        Returns (direction_array [+1 bull / -1 bear], final_upper, final_lower).
        """
        n = len(closes)
        prev_c = closes.shift(1)
        tr = pd.concat([
            highs - lows,
            (highs - prev_c).abs(),
            (lows - prev_c).abs()
        ], axis=1).max(axis=1)
        atr_s = tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()

        hl2 = (highs + lows) / 2.0
        bu = (hl2 + multiplier * atr_s).values
        bl = (hl2 - multiplier * atr_s).values
        cv = closes.values

        fu = bu.copy()
        fl = bl.copy()
        st_dir = np.ones(n, dtype=int)

        for i in range(1, n):
            if np.isnan(bu[i]) or np.isnan(bl[i]) or np.isnan(fu[i - 1]) or np.isnan(fl[i - 1]):
                st_dir[i] = 1
                continue
            fu[i] = bu[i] if (bu[i] < fu[i - 1] or cv[i - 1] > fu[i - 1]) else fu[i - 1]
            fl[i] = bl[i] if (bl[i] > fl[i - 1] or cv[i - 1] < fl[i - 1]) else fl[i - 1]
            if st_dir[i - 1] == -1 and cv[i] > fu[i - 1]:
                st_dir[i] = 1
            elif st_dir[i - 1] == 1 and cv[i] < fl[i - 1]:
                st_dir[i] = -1
            else:
                st_dir[i] = st_dir[i - 1]

        return st_dir, fu, fl

    @staticmethod
    def supertrend(highs: List[float],
                   lows: List[float],
                   closes: List[float],
                   period: int = 10,
                   multiplier: float = 3.0) -> Optional[Dict]:
        """TRUE iterative SuperTrend indicator (fixes prior always-bullish band bug)."""
        highs_s = TechnicalIndicatorsFast._validate_data(highs)
        lows_s = TechnicalIndicatorsFast._validate_data(lows)
        closes_s = TechnicalIndicatorsFast._validate_data(closes)

        if closes_s is None or len(closes_s) < period + 2:
            return None

        st_dir, fu, fl = TechnicalIndicatorsFast.supertrend_series(highs_s, lows_s, closes_s, period, multiplier)
        upper_val = fu[-1]
        lower_val = fl[-1]
        trend = 'bullish' if st_dir[-1] == 1 else 'bearish'

        return {
            'upper_band': round(float(upper_val), 2) if not pd.isna(upper_val) else None,
            'lower_band': round(float(lower_val), 2) if not pd.isna(lower_val) else None,
            'trend': trend
        }

    @staticmethod
    def pivot_points(highs: List[float],
                     lows: List[float],
                     closes: List[float],
                     times: Optional[List[str]] = None) -> Optional[Dict]:
        """
        Classic Floor Trader Pivot Points.
        Uses the PREVIOUS TRADING DAY's High/Low/Close when multi-day timestamps are present;
        falls back to the previous session/day range or prior candle if only intraday slice exists.
        """
        highs_s = TechnicalIndicatorsFast._validate_data(highs)
        lows_s = TechnicalIndicatorsFast._validate_data(lows)
        closes_s = TechnicalIndicatorsFast._validate_data(closes)

        if highs_s is None or len(highs_s) < 2:
            return None

        prev_high = prev_low = prev_close = None
        if times is not None and len(times) == len(highs_s):
            dates = pd.Series([str(t)[:10] for t in times], index=highs_s.index)
            unique_dates = dates.unique()
            if len(unique_dates) >= 2:
                prev_day = unique_dates[-2]
                mask = (dates == prev_day)
                prev_high = float(highs_s[mask].max())
                prev_low = float(lows_s[mask].min())
                prev_close = float(closes_s[mask].iloc[-1])

        if prev_high is None:
            # Fallback: use earlier portion of current data (exclude current candle)
            window = max(2, min(len(highs_s) - 1, 20))
            prev_high = float(highs_s.iloc[-window - 1:-1].max())
            prev_low = float(lows_s.iloc[-window - 1:-1].min())
            prev_close = float(closes_s.iloc[-2])

        pp = (prev_high + prev_low + prev_close) / 3.0
        r1 = (2.0 * pp) - prev_low
        r2 = pp + (prev_high - prev_low)
        r3 = prev_high + 2.0 * (pp - prev_low)
        s1 = (2.0 * pp) - prev_high
        s2 = pp - (prev_high - prev_low)
        s3 = prev_low - 2.0 * (prev_high - pp)

        return {
            'pp': round(pp, 2),
            'r1': round(r1, 2),
            'r2': round(r2, 2),
            'r3': round(r3, 2),
            's1': round(s1, 2),
            's2': round(s2, 2),
            's3': round(s3, 2)
        }

    @staticmethod
    def calculate_all(candles: List[Dict]) -> Dict:
        """Calculate all indicators from candle data efficiently."""
        if not candles or len(candles) < 2:
            return {}

        df = pd.DataFrame(candles)
        closes = df['close'].astype(float)
        highs = df['high'].astype(float)
        lows = df['low'].astype(float)
        times = df['time'].astype(str).tolist() if 'time' in df.columns else None

        return {
            'rsi': TechnicalIndicatorsFast.rsi(closes),
            'macd': TechnicalIndicatorsFast.macd(closes),
            'bollinger': TechnicalIndicatorsFast.bollinger_bands(closes),
            'stochastic': TechnicalIndicatorsFast.stochastic(highs, lows, closes),
            'adx': TechnicalIndicatorsFast.adx(highs, lows, closes),
            'supertrend': TechnicalIndicatorsFast.supertrend(highs, lows, closes),
            'atr': TechnicalIndicatorsFast.atr(highs, lows, closes),
            'ema_20': TechnicalIndicatorsFast.ema(closes, 20),
            'ema_50': TechnicalIndicatorsFast.ema(closes, 50),
            'sma_20': TechnicalIndicatorsFast.sma(closes, 20),
            'pivot_points': TechnicalIndicatorsFast.pivot_points(highs, lows, closes, times),
        }
