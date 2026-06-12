# -*- coding: utf-8 -*-
"""模拟盘交易：仅操作本地 JSON 账本，不连接任何券商接口。

风控：
- 单票市值 ≤ 总资产 30%；总持仓市值 ≤ 总资产 90%（强制留现金）
- 现金校验、一手=100股
- A股 T+1：仅锁定当日买入部分，原有持仓可卖
- 交易成本：佣金万2.5（最低5元，双向）+ 印花税0.05%（卖出）
- 固定止损 -8%；浮盈超 +10% 后启动移动止盈（最高价回撤 8%）
- 每次估值记录权益曲线，跟踪最大回撤
"""
import argparse
import json
import sys
from datetime import date
from pathlib import Path

from fetch_data import fetch_quotes, validate_codes

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
PORTFOLIO_FILE = DATA_DIR / "portfolio.json"

MAX_POSITION_PCT = 0.30       # 单票市值占总资产上限
MAX_TOTAL_POSITION_PCT = 0.90  # 总持仓市值占总资产上限
STOP_LOSS_PCT = 0.08          # 固定止损
TRAIL_TRIGGER_PCT = 0.10      # 浮盈超过该值启动移动止盈
TRAIL_PCT = 0.08              # 移动止盈：距最高价回撤幅度
LOT_SIZE = 100
COMMISSION_PCT = 0.00025      # 佣金 万2.5，双向
COMMISSION_MIN = 5.0          # 最低佣金
STAMP_TAX_PCT = 0.0005        # 印花税，仅卖出


def commission(amount):
    return max(COMMISSION_MIN, amount * COMMISSION_PCT)


def load_portfolio():
    if not PORTFOLIO_FILE.exists():
        raise FileNotFoundError("模拟盘未初始化，请先执行: paper_trade.py init --cash <金额>")
    with open(PORTFOLIO_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_portfolio(pf):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(PORTFOLIO_FILE, "w", encoding="utf-8") as f:
        json.dump(pf, f, ensure_ascii=False, indent=2)


def get_prices(codes):
    """批量取价，一次请求。返回 {code: (price, name)}。"""
    if not codes:
        return {}
    result = fetch_quotes(list(codes))
    if result["missing"]:
        raise ValueError(f"以下持仓无实时行情（可能停牌）: {result['missing']}，请人工处理")
    return {q["code"]: (float(q["price"]), q["name"]) for q in result["quotes"]}


def effective_stop(pos):
    """有效止损价 = max(固定止损, 移动止盈线)。"""
    base = pos["stop_loss"]
    high = pos.get("high_since_buy", pos["avg_cost"])
    if high >= pos["avg_cost"] * (1 + TRAIL_TRIGGER_PCT):
        return max(base, round(high * (1 - TRAIL_PCT), 2))
    return base


def record_equity(pf, total):
    today = date.today().isoformat()
    equity = [e for e in pf.get("equity", []) if e["date"] != today]
    pf["equity"] = equity + [{"date": today, "total": round(total, 2)}]


def max_drawdown_pct(pf):
    values = [e["total"] for e in pf.get("equity", [])]
    if len(values) < 2:
        return 0.0
    peak, worst = values[0], 0.0
    for v in values:
        peak = max(peak, v)
        worst = max(worst, (peak - v) / peak)
    return round(worst * 100, 2)


def mark_to_market(pf, extra_codes=()):
    """统一估值：更新各持仓最高价，返回 (prices, market_value)。一次批量请求。"""
    prices = get_prices(set(pf["positions"]) | set(extra_codes))
    market_value = 0.0
    for code, pos in pf["positions"].items():
        price = prices[code][0]
        pos["high_since_buy"] = max(pos.get("high_since_buy", pos["avg_cost"]), price)
        market_value += price * pos["qty"]
    return prices, market_value


def cmd_init(cash):
    if cash <= 0:
        raise ValueError("初始资金必须为正数")
    if PORTFOLIO_FILE.exists():
        raise ValueError("模拟盘已存在，如需重置请先手动删除 data/portfolio.json")
    save_portfolio({"cash": cash, "initial_cash": cash,
                    "positions": {}, "trades": [], "equity": []})
    return {"ok": True, "msg": f"模拟盘已初始化，资金 {cash:,.2f} 元"}


def cmd_buy(code, qty, reason):
    if qty <= 0 or qty % LOT_SIZE != 0:
        raise ValueError(f"买入数量必须为 {LOT_SIZE} 的正整数倍")
    pf = load_portfolio()
    prices, market_value = mark_to_market(pf, [code])
    price, name = prices[code]
    amount = price * qty
    fee = round(commission(amount), 2)

    if amount + fee > pf["cash"]:
        raise ValueError(f"风控拒单：现金不足（需 {amount + fee:,.2f} 含佣金，可用 {pf['cash']:,.2f}）")

    total_assets = pf["cash"] + market_value
    held_value = pf["positions"].get(code, {}).get("qty", 0) * price
    if (held_value + amount) > total_assets * MAX_POSITION_PCT:
        raise ValueError(f"风控拒单：买入后 {code} 市值将超过总资产 {MAX_POSITION_PCT:.0%} 上限")
    if (market_value + amount) > total_assets * MAX_TOTAL_POSITION_PCT:
        raise ValueError(f"风控拒单：买入后总仓位将超过 {MAX_TOTAL_POSITION_PCT:.0%} 上限，须保留现金")

    today = date.today().isoformat()
    pos = pf["positions"].setdefault(
        code, {"name": name, "qty": 0, "avg_cost": 0.0, "buy_date": "",
               "stop_loss": 0.0, "high_since_buy": 0.0, "t1_date": "", "t1_qty": 0}
    )
    new_qty = pos["qty"] + qty
    pos["avg_cost"] = (pos["avg_cost"] * pos["qty"] + amount + fee) / new_qty  # 成本含佣金
    pos["qty"] = new_qty
    pos["buy_date"] = today
    pos["stop_loss"] = round(pos["avg_cost"] * (1 - STOP_LOSS_PCT), 2)
    pos["high_since_buy"] = max(pos.get("high_since_buy", 0.0), price)
    if pos.get("t1_date") != today:  # 跨日清零，仅锁定当日买入
        pos["t1_date"], pos["t1_qty"] = today, 0
    pos["t1_qty"] += qty
    pf["cash"] -= amount + fee
    pf["trades"].append({"date": today, "side": "buy", "code": code,
                         "price": price, "qty": qty, "fee": fee, "reason": reason})
    record_equity(pf, pf["cash"] + market_value + amount)
    save_portfolio(pf)
    return {"ok": True, "msg": f"买入 {name}({code}) {qty}股 @ {price}（佣金 {fee}），"
                               f"止损价 {pos['stop_loss']}，余额 {pf['cash']:,.2f}"}


def cmd_sell(code, qty, reason):
    pf = load_portfolio()
    pos = pf["positions"].get(code)
    if not pos:
        raise ValueError(f"无 {code} 持仓")
    today = date.today().isoformat()
    locked = pos.get("t1_qty", 0) if pos.get("t1_date") == today else 0
    sellable = pos["qty"] - locked
    if qty <= 0 or qty > pos["qty"]:
        raise ValueError(f"卖出数量非法（持仓 {pos['qty']} 股）")
    if qty > sellable:
        raise ValueError(f"风控拒单：T+1 规则，今日买入的 {locked} 股锁定，"
                         f"当前可卖 {sellable} 股")

    prices, market_value = mark_to_market(pf)
    price, name = prices[code]
    amount = price * qty
    fee = round(commission(amount) + amount * STAMP_TAX_PCT, 2)
    proceeds = amount - fee
    pnl = proceeds - pos["avg_cost"] * qty
    pf["cash"] += proceeds
    pos["qty"] -= qty
    if pos["qty"] == 0:
        del pf["positions"][code]
    pf["trades"].append({"date": today, "side": "sell", "code": code,
                         "price": price, "qty": qty, "fee": fee,
                         "pnl": round(pnl, 2), "reason": reason})
    record_equity(pf, pf["cash"] + market_value - amount)
    save_portfolio(pf)
    return {"ok": True, "msg": f"卖出 {name}({code}) {qty}股 @ {price}（费用 {fee}），"
                               f"本笔盈亏 {pnl:+,.2f}，余额 {pf['cash']:,.2f}"}


def build_status(pf):
    prices, market_value = mark_to_market(pf)
    positions = []
    for code, pos in pf["positions"].items():
        price = prices[code][0]
        stop = effective_stop(pos)
        positions.append({
            "code": code, "name": pos["name"], "qty": pos["qty"],
            "avg_cost": round(pos["avg_cost"], 2), "price": price,
            "value": round(price * pos["qty"], 2),
            "pnl_pct": round((price / pos["avg_cost"] - 1) * 100, 2),
            "stop": stop,
            "trailing_active": stop > pos["stop_loss"],
            "stop_hit": price <= stop,
        })
    total = pf["cash"] + market_value
    record_equity(pf, total)
    save_portfolio(pf)
    return {
        "cash": round(pf["cash"], 2),
        "market_value": round(market_value, 2),
        "total_assets": round(total, 2),
        "position_pct": round(market_value / total * 100, 1) if total else 0,
        "total_pnl_pct": round((total / pf["initial_cash"] - 1) * 100, 2),
        "max_drawdown_pct": max_drawdown_pct(pf),
        "positions": positions,
    }


def cmd_risk():
    """巡检持仓止损，供盘中/定时任务调用。只报警，不自动卖出。"""
    status = build_status(load_portfolio())
    alerts = []
    for pos in status["positions"]:
        if pos["stop_hit"]:
            kind = "移动止盈" if pos["trailing_active"] else "固定止损"
            alerts.append({"code": pos["code"], "name": pos["name"],
                           "price": pos["price"], "stop": pos["stop"],
                           "type": kind,
                           "action": f"建议卖出（触发{kind}线 {pos['stop']}），待用户确认"})
    return {"alerts": alerts, "alert_count": len(alerts),
            "total_assets": status["total_assets"],
            "max_drawdown_pct": status["max_drawdown_pct"]}


def main():
    parser = argparse.ArgumentParser(description="A股模拟盘（本地账本，不连实盘）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init")
    p.add_argument("--cash", type=float, required=True)
    p = sub.add_parser("buy")
    p.add_argument("code")
    p.add_argument("--qty", type=int, required=True)
    p.add_argument("--reason", default="")
    p = sub.add_parser("sell")
    p.add_argument("code")
    p.add_argument("--qty", type=int, required=True)
    p.add_argument("--reason", default="")
    sub.add_parser("status")
    sub.add_parser("risk")

    args = parser.parse_args()
    try:
        if args.cmd == "init":
            result = cmd_init(args.cash)
        elif args.cmd == "buy":
            result = cmd_buy(validate_codes([args.code])[0], args.qty, args.reason)
        elif args.cmd == "sell":
            result = cmd_sell(validate_codes([args.code])[0], args.qty, args.reason)
        elif args.cmd == "risk":
            result = cmd_risk()
        else:
            result = build_status(load_portfolio())
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
