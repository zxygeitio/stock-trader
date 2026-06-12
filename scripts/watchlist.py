# -*- coding: utf-8 -*-
"""自选股管理：data/watchlist.json，供 analyze.py --watchlist 批量扫描。"""
import argparse
import json
import sys
from datetime import date
from pathlib import Path

from fetch_data import fetch_quotes, validate_codes

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
WATCHLIST_FILE = DATA_DIR / "watchlist.json"


def load_watchlist():
    if not WATCHLIST_FILE.exists():
        return []
    with open(WATCHLIST_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_watchlist(items):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(WATCHLIST_FILE, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)


def cmd_add(code, note):
    items = load_watchlist()
    if any(item["code"] == code for item in items):
        return {"ok": False, "msg": f"{code} 已在自选股中"}
    result = fetch_quotes([code])  # 顺便校验代码有效并取名称
    if result["missing"]:
        return {"ok": False, "msg": f"{code} 无行情，可能代码错误或已停牌"}
    name = result["quotes"][0]["name"]
    items = items + [{"code": code, "name": name, "note": note,
                      "added": date.today().isoformat()}]
    save_watchlist(items)
    return {"ok": True, "msg": f"已添加 {name}({code})", "count": len(items)}


def cmd_remove(code):
    items = load_watchlist()
    remaining = [item for item in items if item["code"] != code]
    if len(remaining) == len(items):
        return {"ok": False, "msg": f"{code} 不在自选股中"}
    save_watchlist(remaining)
    return {"ok": True, "msg": f"已移除 {code}", "count": len(remaining)}


def main():
    parser = argparse.ArgumentParser(description="自选股管理")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add")
    p_add.add_argument("code")
    p_add.add_argument("--note", default="")
    p_rm = sub.add_parser("remove")
    p_rm.add_argument("code")
    sub.add_parser("list")

    args = parser.parse_args()
    try:
        if args.cmd == "add":
            result = cmd_add(validate_codes([args.code])[0], args.note)
        elif args.cmd == "remove":
            result = cmd_remove(validate_codes([args.code])[0])
        else:
            result = {"watchlist": load_watchlist()}
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
