# -*- coding: utf-8 -*-
"""技术分析与信号生成。

六指标投票：MA趋势 / MACD / RSI / KDJ / BOLL / 量能确认，每票 +1/0/-1。
大盘过滤：上证指数处于空头排列（熊市）时，买入信号自动降一级。
另输出 20/60 日支撑阻力位与仓位建议。
"""
import argparse
import json
import sys
from datetime import date
from pathlib import Path

import pandas as pd

from fetch_data import fetch_history, fetch_history_by_symbol, validate_codes
from watchlist import load_watchlist

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
FITNESS_CACHE_FILE = DATA_DIR / "fitness_cache.json"

MIN_BARS = 70          # 计算 MA60 所需最少K线
MARKET_INDEX = "sh000001"
VOLUME_SURGE = 1.5     # 量能放大倍数阈值
ADX_TREND_MIN = 20     # ADX 低于此值视为无趋势
ER_TREND_MIN = 0.25    # Kaufman效率系数低于此值视为震荡
FITNESS_DAYS = 500           # 适配度回测窗口
FITNESS_MIN_WIN_RATE = 45.0  # 历史胜率低于此值视为不匹配
FITNESS_MIN_TRADES = 5       # 低于此笔数视为样本不足

POSITION_HINT = {
    "strong_buy": "可考虑 ≤20% 仓位，分2批建仓",
    "buy": "可考虑 ≤10% 试探仓",
    "hold": "观望，不动",
    "sell": "持有者考虑减仓 1/2",
    "strong_sell": "持有者考虑清仓",
}
DOWNGRADE = {"strong_buy": "buy", "buy": "hold"}  # 熊市降级映射


def to_dataframe(bars):
    df = pd.DataFrame(bars)
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def compute_indicators(df):
    close = df["close"]
    out = {}
    for n in (5, 10, 20, 60):
        out[f"ma{n}"] = close.rolling(n).mean()

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    out["dif"] = ema12 - ema26
    out["dea"] = out["dif"].ewm(span=9, adjust=False).mean()
    out["macd"] = (out["dif"] - out["dea"]) * 2

    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    out["rsi14"] = 100 - 100 / (1 + gain / loss.replace(0, 1e-10))

    low9 = df["low"].rolling(9).min()
    high9 = df["high"].rolling(9).max()
    rsv = (close - low9) / (high9 - low9).replace(0, 1e-10) * 100
    out["kdj_k"] = rsv.ewm(alpha=1 / 3, adjust=False).mean()
    out["kdj_d"] = out["kdj_k"].ewm(alpha=1 / 3, adjust=False).mean()

    std20 = close.rolling(20).std()
    out["boll_upper"] = out["ma20"] + 2 * std20
    out["boll_lower"] = out["ma20"] - 2 * std20
    out["vol_ma5"] = df["volume"].rolling(5).mean()

    # ADX(14)：趋势强度
    high, low = df["high"], df["low"]
    prev_close = close.shift(1)
    tr = pd.concat([high - low, (high - prev_close).abs(),
                    (low - prev_close).abs()], axis=1).max(axis=1)
    up, down = high.diff(), -low.diff()
    plus_dm = ((up > down) & (up > 0)) * up
    minus_dm = ((down > up) & (down > 0)) * down
    atr = tr.ewm(alpha=1 / 14, adjust=False).mean().replace(0, 1e-10)
    plus_di = 100 * plus_dm.ewm(alpha=1 / 14, adjust=False).mean() / atr
    minus_di = 100 * minus_dm.ewm(alpha=1 / 14, adjust=False).mean() / atr
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, 1e-10)
    out["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()

    # Kaufman效率系数 ER(20)：净位移/路径总长，低=震荡
    net_move = (close - close.shift(20)).abs()
    path = close.diff().abs().rolling(20).sum()
    out["er20"] = net_move / path.replace(0, 1e-10)
    return out


def entry_filter(df, ind, i=None):
    """环境预警：识别买入信号可靠性存疑的环境。

    实验结论（2026-06，5股500日对照）：作为硬拦截跨股票效果不稳定
    （改善茅台/紫金但重伤五粮液/宁德），故仅作提示性预警输出，
    真正的硬门槛是 signal_fitness 的历史适配度检查。
    返回 (allowed, warnings)。
    """
    if i is None:
        i = len(df) - 1
    warnings = []

    close = df["close"].iloc[i]
    ma20, ma60 = ind["ma20"].iloc[i], ind["ma60"].iloc[i]
    if close < ma60 and ma20 < ma60:
        warnings.append("下跌趋势预警：收盘价低于MA60且MA20<MA60，趋势未扭转，买入易接飞刀")

    adx, er = ind["adx"].iloc[i], ind["er20"].iloc[i]
    if adx < ADX_TREND_MIN and er < ER_TREND_MIN:
        warnings.append(f"震荡市预警：ADX {adx:.1f}<{ADX_TREND_MIN} 且 "
                        f"ER {er:.2f}<{ER_TREND_MIN}，趋势信号在震荡市会反复止损")

    return (not warnings), warnings


def signal_fitness(code):
    """适配度硬门槛：该票近500日按本信号体系交易的真实表现（当日缓存）。"""
    from backtest import run_backtest  # 延迟导入，避免循环依赖

    today = date.today().isoformat()
    cache = {}
    if FITNESS_CACHE_FILE.exists():
        try:
            cache = json.loads(FITNESS_CACHE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            cache = {}
    entry = cache.get(code)
    if entry and entry.get("date") == today:
        return entry["fitness"]

    result = run_backtest(code, FITNESS_DAYS, entry_mode="off")
    keys = ("trade_count", "win_rate_pct", "strategy_return_pct",
            "buyhold_return_pct", "max_drawdown_pct")
    fitness = ({"error": result["error"]} if "error" in result
               else {k: result.get(k) for k in keys})
    cache[code] = {"date": today, "fitness": fitness}
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    FITNESS_CACHE_FILE.write_text(
        json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    return fitness


def apply_fitness_gate(code, signal, warnings):
    """买入信号必须通过适配度门槛，否则降级为 hold。返回 (signal, fitness)。"""
    fitness = signal_fitness(code)
    if "error" in fitness:
        return signal, fitness
    if fitness["trade_count"] < FITNESS_MIN_TRADES:
        warnings.append(f"适配度样本不足（近{FITNESS_DAYS}日仅 "
                        f"{fitness['trade_count']} 笔信号交易），可信度低")
        return signal, fitness
    unfit = (fitness["win_rate_pct"] < FITNESS_MIN_WIN_RATE
             or fitness["strategy_return_pct"] < 0)
    if unfit:
        warnings.append(
            f"适配预警（已拦截买入）：该票近{FITNESS_DAYS}日信号胜率 "
            f"{fitness['win_rate_pct']}%、策略收益 {fitness['strategy_return_pct']}%"
            f"（同期持有 {fitness['buyhold_return_pct']}%），本信号体系与该票不匹配")
        return "hold", fitness
    return signal, fitness


def vote_signal(df, ind, i=None):
    """在第 i 根K线上投票（仅使用 i 及之前的数据，可用于回测）。"""
    if i is None:
        i = len(df) - 1
    p = i - 1
    close = df["close"].iloc[i]
    votes = {}

    ma5, ma20, ma60 = (ind[f"ma{n}"].iloc[i] for n in (5, 20, 60))
    if close > ma5 > ma20 > ma60:
        votes["ma_trend"] = 1
    elif close < ma5 < ma20 < ma60:
        votes["ma_trend"] = -1
    else:
        votes["ma_trend"] = 0

    dif, dea = ind["dif"], ind["dea"]
    if dif.iloc[p] <= dea.iloc[p] and dif.iloc[i] > dea.iloc[i]:
        votes["macd"] = 1   # 金叉
    elif dif.iloc[p] >= dea.iloc[p] and dif.iloc[i] < dea.iloc[i]:
        votes["macd"] = -1  # 死叉
    else:
        votes["macd"] = 1 if ind["macd"].iloc[i] > 0 else -1

    rsi = ind["rsi14"].iloc[i]
    votes["rsi"] = 1 if rsi < 30 else (-1 if rsi > 70 else 0)

    k, d = ind["kdj_k"], ind["kdj_d"]
    if k.iloc[p] <= d.iloc[p] and k.iloc[i] > d.iloc[i] and k.iloc[i] < 50:
        votes["kdj"] = 1   # 低位金叉
    elif k.iloc[p] >= d.iloc[p] and k.iloc[i] < d.iloc[i] and k.iloc[i] > 50:
        votes["kdj"] = -1  # 高位死叉
    else:
        votes["kdj"] = 0

    if close < ind["boll_lower"].iloc[i]:
        votes["boll"] = 1   # 跌破下轨，超卖
    elif close > ind["boll_upper"].iloc[i]:
        votes["boll"] = -1  # 突破上轨，超买
    else:
        votes["boll"] = 0

    vol = df["volume"].iloc[i]
    vol_ma = ind["vol_ma5"].iloc[p]  # 前5日均量，不含当日
    if vol_ma and vol > VOLUME_SURGE * vol_ma:
        votes["volume"] = 1 if close > df["close"].iloc[p] else -1  # 放量涨/跌
    else:
        votes["volume"] = 0

    score = sum(votes.values())
    if score >= 4:
        signal = "strong_buy"
    elif score >= 2:
        signal = "buy"
    elif score <= -4:
        signal = "strong_sell"
    elif score <= -2:
        signal = "sell"
    else:
        signal = "hold"
    return signal, score, votes


def market_regime(days=100):
    """大盘环境：bull(多头排列) / bear(空头排列) / neutral。"""
    hist = fetch_history_by_symbol(MARKET_INDEX, days)
    bars = hist.get("bars") or []
    if len(bars) < MIN_BARS:
        return {"regime": "unknown", "note": "指数K线不足，跳过大盘过滤"}
    df = to_dataframe(bars)
    close = df["close"].iloc[-1]
    ma20 = df["close"].rolling(20).mean().iloc[-1]
    ma60 = df["close"].rolling(60).mean().iloc[-1]
    if close > ma20 > ma60:
        regime = "bull"
    elif close < ma20 < ma60:
        regime = "bear"
    else:
        regime = "neutral"
    return {"regime": regime, "index": MARKET_INDEX, "close": round(close, 2),
            "ma20": round(ma20, 2), "ma60": round(ma60, 2)}


def analyze_one(code, days=120, regime=None, check_fitness=True):
    hist = fetch_history(code, days)
    if not hist.get("bars") or len(hist["bars"]) < MIN_BARS:
        return {"code": code, "error": hist.get("error", f"K线不足{MIN_BARS}根，无法分析")}

    df = to_dataframe(hist["bars"])
    ind = compute_indicators(df)
    signal, score, votes = vote_signal(df, ind)
    _, warnings = entry_filter(df, ind)  # 环境预警仅提示，不拦截

    adjusted, fitness = signal, None
    if check_fitness and signal in ("buy", "strong_buy"):
        adjusted, fitness = apply_fitness_gate(code, signal, warnings)
    if regime == "bear" and adjusted in DOWNGRADE:
        adjusted = DOWNGRADE[adjusted]
        warnings = warnings + ["大盘空头排列，买入信号已降一级"]

    i = -1
    close = float(df["close"].iloc[i])
    vol_ma5_prev = ind["vol_ma5"].iloc[-2]
    vol_ratio = (round(float(df["volume"].iloc[i] / vol_ma5_prev), 2)
                 if pd.notna(vol_ma5_prev) and vol_ma5_prev > 0 else None)
    return {
        "code": code,
        "date": hist["bars"][i]["date"],
        "close": close,
        "signal": adjusted,
        "raw_signal": signal,
        "adjusted": adjusted != signal,
        "warnings": warnings,
        "fitness": fitness,
        "score": score,
        "votes": votes,
        "position_hint": POSITION_HINT[adjusted],
        "stop_loss_ref": round(close * 0.92, 2),
        "levels": {
            "support_20d": round(float(df["low"].tail(20).min()), 2),
            "resistance_20d": round(float(df["high"].tail(20).max()), 2),
            "support_60d": round(float(df["low"].tail(60).min()), 2),
            "resistance_60d": round(float(df["high"].tail(60).max()), 2),
        },
        "indicators": {
            "ma5": round(float(ind["ma5"].iloc[i]), 2),
            "ma20": round(float(ind["ma20"].iloc[i]), 2),
            "ma60": round(float(ind["ma60"].iloc[i]), 2),
            "macd": round(float(ind["macd"].iloc[i]), 4),
            "rsi14": round(float(ind["rsi14"].iloc[i]), 1),
            "kdj_k": round(float(ind["kdj_k"].iloc[i]), 1),
            "kdj_d": round(float(ind["kdj_d"].iloc[i]), 1),
            "boll_upper": round(float(ind["boll_upper"].iloc[i]), 2),
            "boll_lower": round(float(ind["boll_lower"].iloc[i]), 2),
            "adx": round(float(ind["adx"].iloc[i]), 1),
            "er20": round(float(ind["er20"].iloc[i]), 3),
            "vol_vs_ma5": vol_ratio,
        },
    }


def main():
    parser = argparse.ArgumentParser(description="A股技术分析")
    parser.add_argument("codes", nargs="*", help="6位股票代码")
    parser.add_argument("--scan", action="store_true", help="批量扫描，只输出有信号的")
    parser.add_argument("--watchlist", action="store_true", help="扫描自选股列表")
    parser.add_argument("--no-market", action="store_true", help="跳过大盘环境过滤")
    parser.add_argument("--no-fitness", action="store_true",
                        help="跳过适配度门槛（仅调试用，正常分析不要关）")
    parser.add_argument("--days", type=int, default=120)
    args = parser.parse_args()

    try:
        codes = list(args.codes)
        if args.watchlist:
            wl_codes = [item["code"] for item in load_watchlist()]
            if not wl_codes and not codes:
                raise ValueError("自选股为空，请先用 watchlist.py add 添加")
            codes += wl_codes
        if not codes:
            raise ValueError("未指定股票代码（可用 --watchlist 扫描自选股）")
        codes = validate_codes(list(dict.fromkeys(codes)))

        market = None if args.no_market else market_regime()
        regime = market["regime"] if market else None

        results = [analyze_one(c, args.days, regime, not args.no_fitness)
                   for c in codes]
        if args.scan or args.watchlist:
            results = [r for r in results if r.get("signal") not in (None, "hold")]
        print(json.dumps({"market": market, "results": results},
                         ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
