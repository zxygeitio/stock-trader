# -*- coding: utf-8 -*-
"""信号策略回测：验证六指标投票信号的历史表现。

规则（与模拟盘风控一致）：
- 当日收盘出 buy/strong_buy 信号 → 次日开盘价全仓买入（T+1 天然满足）
- 当日收盘出 sell/strong_sell 信号 → 次日开盘价卖出
- 固定止损 -8%；浮盈超 +10% 启动移动止盈（最高价回撤 8%），盘中触发即卖
  （跳空低开按开盘价成交）
- 交易成本：佣金万2.5（双向）+ 印花税0.05%（卖出）
输出胜率、收益、最大回撤，并与买入持有对比。
"""
import argparse
import json
import sys

from analyze import (MIN_BARS, compute_indicators, entry_filter, to_dataframe,
                     vote_signal)
from fetch_data import fetch_history, validate_codes

STOP_LOSS_PCT = 0.08
TRAIL_TRIGGER_PCT = 0.10
TRAIL_PCT = 0.08
COMMISSION_PCT = 0.00025
STAMP_TAX_PCT = 0.0005
INITIAL_CASH = 100000.0
BUY_SIGNALS = ("buy", "strong_buy")
SELL_SIGNALS = ("sell", "strong_sell")


def max_drawdown(equity):
    peak, worst = equity[0], 0.0
    for value in equity:
        peak = max(peak, value)
        worst = max(worst, (peak - value) / peak)
    return worst


def run_backtest(code, days, entry_mode="off"):
    hist = fetch_history(code, days)
    bars = hist.get("bars") or []
    if len(bars) < MIN_BARS + 30:
        return {"code": code, "error": f"K线不足{MIN_BARS + 30}根，无法回测"}

    df = to_dataframe(bars)
    ind = compute_indicators(df)

    cash, holding, pending = INITIAL_CASH, None, None
    trades, equity = [], []

    def effective_stop(pos):
        stop = pos["entry"] * (1 - STOP_LOSS_PCT)
        if pos["high"] >= pos["entry"] * (1 + TRAIL_TRIGGER_PCT):
            stop = max(stop, pos["high"] * (1 - TRAIL_PCT))
        return stop

    def close_position(price, day, reason):
        nonlocal cash, holding
        amount = holding["qty"] * price
        cash = amount * (1 - COMMISSION_PCT - STAMP_TAX_PCT)
        pnl_pct = (cash / holding["cost"] - 1) * 100
        trades.append({
            "entry_date": holding["date"], "entry": round(holding["entry"], 2),
            "exit_date": day, "exit": round(price, 2),
            "pnl_pct": round(pnl_pct, 2), "reason": reason,
        })
        holding = None

    for i in range(MIN_BARS, len(df)):
        day = df["date"].iloc[i]
        open_, high, low, close = (float(df[c].iloc[i])
                                   for c in ("open", "high", "low", "close"))

        if holding:
            stop = effective_stop(holding)  # 用截至昨日的最高价，避免未来函数
            reason = "trailing_stop" if stop > holding["entry"] * (1 - STOP_LOSS_PCT) \
                else "stop_loss"
            if low <= stop:
                close_position(min(open_, stop), day, reason)
            elif pending == "sell":
                close_position(open_, day, "signal")
        elif pending == "buy":
            qty = cash / (open_ * (1 + COMMISSION_PCT))
            holding = {"entry": open_, "qty": qty, "date": day,
                       "cost": cash, "high": open_}
            cash = 0.0

        if holding:
            holding["high"] = max(holding["high"], high)

        pending = None
        signal, _, _ = vote_signal(df, ind, i)
        if holding and signal in SELL_SIGNALS:
            pending = "sell"
        elif not holding and signal in BUY_SIGNALS:
            # 入场过滤：hard=不利环境一律不买；soft=不利环境只放行 strong_buy
            if entry_mode == "off" or entry_filter(df, ind, i)[0] \
                    or (entry_mode == "soft" and signal == "strong_buy"):
                pending = "buy"

        equity.append(holding["qty"] * close if holding else cash)

    final = equity[-1]
    start_price = float(df["open"].iloc[MIN_BARS])
    buyhold_pct = (float(df["close"].iloc[-1]) / start_price - 1) * 100
    closed = trades
    wins = [t for t in closed if t["pnl_pct"] > 0]

    return {
        "code": code,
        "entry_mode": entry_mode,
        "period": f"{df['date'].iloc[MIN_BARS]} ~ {df['date'].iloc[-1]}",
        "trade_count": len(closed),
        "win_rate_pct": round(len(wins) / len(closed) * 100, 1) if closed else None,
        "avg_pnl_pct": round(sum(t["pnl_pct"] for t in closed) / len(closed), 2) if closed else None,
        "strategy_return_pct": round((final / INITIAL_CASH - 1) * 100, 2),
        "buyhold_return_pct": round(buyhold_pct, 2),
        "max_drawdown_pct": round(max_drawdown(equity) * 100, 2),
        "still_holding": holding is not None,
        "recent_trades": closed[-10:],
    }


def main():
    parser = argparse.ArgumentParser(description="信号策略回测")
    parser.add_argument("codes", nargs="+", help="6位股票代码")
    parser.add_argument("--days", type=int, default=500, help="回测K线数量")
    parser.add_argument("--entry-mode", choices=["off", "soft", "hard"], default="off",
                        help="环境过滤研究开关（实验表明跨股票效果不稳定，默认off）")
    args = parser.parse_args()

    try:
        codes = validate_codes(args.codes)
        results = [run_backtest(c, args.days, args.entry_mode) for c in codes]
        print(json.dumps(results, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
