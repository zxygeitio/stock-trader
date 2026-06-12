# -*- coding: utf-8 -*-
"""A股行情获取：实时报价 + 日K历史。数据源：腾讯行情接口（免费、稳定、支持批量）。

trust_env=False 绕过系统代理，避免本机代理软件未运行时请求全部失败。
"""
import argparse
import json
import re
import sys

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")

CODE_PATTERN = re.compile(r"^\d{6}$")
QUOTE_URL = "https://qt.gtimg.cn/q={symbols}"
KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{count},qfq"
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"}
TIMEOUT = 15

INDEX_MAP = {
    "sh000001": "上证指数",
    "sz399001": "深证成指",
    "sz399006": "创业板指",
    "sh000300": "沪深300",
}

MAX_KLINE_BARS = 800  # 腾讯K线接口单次上限

_session = requests.Session()
_session.trust_env = False
_session.headers.update(HEADERS)
_session.mount("https://", HTTPAdapter(max_retries=Retry(
    total=2, backoff_factor=0.5, status_forcelist=(500, 502, 503, 504))))


def validate_codes(codes):
    bad = [c for c in codes if not CODE_PATTERN.match(c)]
    if bad:
        raise ValueError(f"非法股票代码（需6位数字）: {bad}")
    return codes


def to_symbol(code):
    """6位代码 -> 带市场前缀的腾讯symbol。"""
    if code.startswith("6"):
        return f"sh{code}"
    if code.startswith(("0", "3")):
        return f"sz{code}"
    if code.startswith(("4", "8", "9")):
        return f"bj{code}"
    raise ValueError(f"无法识别市场: {code}")


def _to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fetch_quotes(codes):
    """批量实时行情，一次请求。"""
    symbols = ",".join(to_symbol(c) for c in codes)
    resp = _session.get(QUOTE_URL.format(symbols=symbols), timeout=TIMEOUT)
    resp.raise_for_status()
    text = resp.content.decode("gbk", errors="replace")

    quotes = []
    for line in text.strip().split(";"):
        line = line.strip()
        if "=" not in line:
            continue
        fields = line.split("=", 1)[1].strip('"').split("~")
        if len(fields) < 40 or not fields[3]:
            continue
        price = _to_float(fields[3])
        if not price:  # 停牌等情况价格为0
            continue
        quotes.append({
            "code": fields[2],
            "name": fields[1],
            "price": price,
            "change_pct": _to_float(fields[32]),
            "open": _to_float(fields[5]),
            "high": _to_float(fields[33]),
            "low": _to_float(fields[34]),
            "prev_close": _to_float(fields[4]),
            "volume_lots": _to_float(fields[36]),      # 手
            "amount_wan": _to_float(fields[37]),       # 万元
            "turnover_pct": _to_float(fields[38]),
            "pe_ttm": _to_float(fields[39]),
            "time": fields[30],
        })
    found = {q["code"] for q in quotes}
    missing = [c for c in codes if c not in found]
    return {"quotes": quotes, "missing": missing}


def fetch_indices():
    """主要指数实时行情，用于判断大盘环境。"""
    symbols = ",".join(INDEX_MAP)
    resp = _session.get(QUOTE_URL.format(symbols=symbols), timeout=TIMEOUT)
    resp.raise_for_status()
    text = resp.content.decode("gbk", errors="replace")

    indices = []
    for line in text.strip().split(";"):
        line = line.strip()
        if "=" not in line:
            continue
        symbol = line.split("=", 1)[0].replace("v_", "").strip()
        fields = line.split("=", 1)[1].strip('"').split("~")
        if len(fields) < 40:
            continue
        indices.append({
            "symbol": symbol,
            "name": INDEX_MAP.get(symbol, fields[1]),
            "price": _to_float(fields[3]),
            "change_pct": _to_float(fields[32]),
            "amount_yi": round((_to_float(fields[37]) or 0) / 10000, 1),  # 亿元
        })
    return {"indices": indices}


MONEYFLOW_URL = (
    "https://push2.eastmoney.com/api/qt/ulist.np/get"
    "?fltt=2&secids={secid}&fields=f12,f14,f62,f184,f66,f72,f78,f84"
    "&ut=b2884a393a59ad64002292a3e90d46a5"
)


def fetch_moneyflow(code):
    """个股当日资金流向（东方财富，单位转为万元）。"""
    if code.startswith(("4", "8", "9")):
        return {"code": code, "error": "北交所暂不支持资金流数据"}
    market = "1" if code.startswith("6") else "0"
    resp = _session.get(MONEYFLOW_URL.format(secid=f"{market}.{code}"), timeout=TIMEOUT)
    resp.raise_for_status()
    rows = (resp.json().get("data") or {}).get("diff") or []
    if not rows:
        return {"code": code, "error": "无资金流数据"}
    row = rows[0]

    def to_wan(value):
        num = _to_float(value)
        return round(num / 10000, 1) if num is not None else None

    return {
        "code": row.get("f12", code),
        "name": row.get("f14"),
        "main_net": to_wan(row.get("f62")),         # 主力净流入
        "main_net_pct": _to_float(row.get("f184")),  # 主力净占比%
        "super_net": to_wan(row.get("f66")),         # 超大单净
        "big_net": to_wan(row.get("f72")),           # 大单净
        "mid_net": to_wan(row.get("f78")),           # 中单净
        "small_net": to_wan(row.get("f84")),         # 小单净
        "unit": "万元",
    }


def fetch_history_by_symbol(symbol, days):
    """前复权日K（接受带市场前缀的symbol，指数亦可）。"""
    days = min(days, MAX_KLINE_BARS)
    resp = _session.get(KLINE_URL.format(symbol=symbol, count=days), timeout=TIMEOUT)
    resp.raise_for_status()
    payload = resp.json()
    stock = payload.get("data", {}).get(symbol, {})
    raw = stock.get("qfqday") or stock.get("day") or []
    if not raw:
        return {"symbol": symbol, "bars": [], "error": "无K线数据，可能停牌或代码错误"}

    bars = [
        {
            "date": row[0],
            "open": float(row[1]),
            "close": float(row[2]),
            "high": float(row[3]),
            "low": float(row[4]),
            "volume": float(row[5]),
        }
        for row in raw
        if len(row) >= 6
    ][-days:]
    return {"symbol": symbol, "bars": bars}


def fetch_history(code, days):
    """前复权日K（6位个股代码）。"""
    result = fetch_history_by_symbol(to_symbol(code), days)
    result["code"] = code
    return result


def main():
    parser = argparse.ArgumentParser(description="A股行情获取（腾讯数据源）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_quote = sub.add_parser("quote", help="实时行情")
    p_quote.add_argument("codes", nargs="+")

    p_hist = sub.add_parser("history", help="日K历史")
    p_hist.add_argument("code")
    p_hist.add_argument("--days", type=int, default=120)

    sub.add_parser("index", help="主要指数行情")

    p_flow = sub.add_parser("moneyflow", help="个股主力资金流向")
    p_flow.add_argument("code")

    args = parser.parse_args()
    try:
        if args.cmd == "quote":
            result = fetch_quotes(validate_codes(args.codes))
        elif args.cmd == "history":
            result = fetch_history(validate_codes([args.code])[0], args.days)
        elif args.cmd == "index":
            result = fetch_indices()
        else:
            result = fetch_moneyflow(validate_codes([args.code])[0])
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
