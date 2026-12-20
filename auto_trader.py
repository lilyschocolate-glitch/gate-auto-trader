#!/usr/bin/env python3
"""Gate.io × 大循環MACD 24時間自動トレード＆複利ポジション管理ボット。

動作内容:
1. 口座の総資産（Total Equity）を取得し、資金増加に合わせて複利でロットサイズを自動計算する。
2. 対象銘柄（BTC_USDT 200x, ETH_USDT 200x, SOL_USDT 100x）のレバレッジを常に最高倍率に保つ。
3. 古い未約定注文や決済後の残りトリガー注文を自動でお掃除・最新EMA価格へ更新する。
4. 大循環MACDのステージと3本のMACDの傾きを監視し、ロング・ショート両方向で自動発注・TP/SL管理を行う。
"""

import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from daijunkan_macd import (
    CONTRACT_SPECS,
    GateTrader,
    evaluate_master_signal,
    fetch_timeframe_analysis,
    load_dotenv,
)


def log(msg: str) -> None:
    """タイムスタンプ付きでログを出力する。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def is_us_open_whipsaw_window() -> bool:
    """米国経済指標・米国株オープン直後のヒゲが出やすい時間帯（NY時間 平日 08:25〜09:45）かを判定する。"""
    ny_now = datetime.now(ZoneInfo("America/New_York"))
    if ny_now.weekday() >= 5:
        return False
    hhmm = ny_now.hour * 100 + ny_now.minute
    return 825 <= hhmm < 945


def cleanup_contract_orders(trader: GateTrader, contract: str) -> None:
    """指定銘柄の未約定指値注文およびトリガー注文をすべてキャンセルして綺麗にする。"""
    trader._request("DELETE", "/api/v4/futures/usdt/orders", f"contract={contract}")
    trader._request("DELETE", "/api/v4/futures/usdt/price_orders", f"contract={contract}")


def ensure_orders_for_contract(
    trader: GateTrader,
    contract: str,
    total_equity: float,
    allow_new_entry: bool = True,
) -> None:
    """銘柄ごとの大循環MACDシグナルを判定し、注文更新および保有ポジションのTP/SL管理を行う。"""
    spec = CONTRACT_SPECS[contract]
    decimals = 2 if contract != "BTC_USDT" else 1

    analyses = {
        tf: fetch_timeframe_analysis(contract, tf)
        for tf in ["15m", "1h", "2h", "4h", "1d"]
    }
    signal = evaluate_master_signal(analyses, decimals=decimals)
    tf_1h = analyses["1h"]
    tf_2h = analyses["2h"]
    tf_15m = analyses["15m"]
    price = signal["current_price"]

    positions = [p for p in trader.get_positions() if p.get("contract") == contract]
    open_orders = trader.get_open_orders(contract)
    price_orders = trader.get_price_orders(contract)

    # 1. ポジション保有中の場合：証拠金バッファ・TP（利確）・SL（損切り）を管理
    if positions:
        pos = positions[0]
        size = int(pos.get("size", 0))
        entry_price = float(pos.get("entry_price", price))
        liq_price = float(pos.get("liq_price", 0.0))
        is_short = size < 0

        # 分離マージン時のみ、ロスカット価格がSLより手前に来ないよう証拠金バッファを追加
        sl_target = signal["stop_loss"]
        if int(pos.get("leverage", 0)) > 0:
            if is_short and liq_price > 0 and liq_price <= max(sl_target, price + tf_1h.atr * 0.9):
                try:
                    trader._request("POST", f"/api/v4/futures/usdt/positions/{contract}/margin", "change=8")
                    log(f"[{contract}] ロスカット予防のため証拠金バッファ(+8 USDT)を自動追加しました")
                except Exception:
                    pass
            elif not is_short and liq_price > 0 and liq_price >= min(sl_target, price - tf_1h.atr * 0.9):
                try:
                    trader._request("POST", f"/api/v4/futures/usdt/positions/{contract}/margin", "change=8")
                    log(f"[{contract}] ロスカット予防のため証拠金バッファ(+8 USDT)を自動追加しました")
                except Exception:
                    pass

        # 含み益が 1.2 * 1h ATR 以上伸びたら、損切りラインを建値付近（トレール）へ引き上げる
        if is_short and (entry_price - price) >= tf_1h.atr * 1.2:
            be_price = round(entry_price - tf_1h.atr * 0.1, decimals)
            for po in price_orders:
                trig = po.get("trigger", {})
                if trig.get("rule") == 1 and float(trig.get("price", 0)) > be_price:
                    trader._request("DELETE", f"/api/v4/futures/usdt/price_orders/{po['id']}")
                    trader.place_price_trigger_order(contract, be_price, 1, "close-short-position")
                    log(f"[{contract}] 含み益拡大のためSLを建値防衛ライン({be_price})へ移動しました")
        elif not is_short and (price - entry_price) >= tf_1h.atr * 1.2:
            be_price = round(entry_price + tf_1h.atr * 0.1, decimals)
            for po in price_orders:
                trig = po.get("trigger", {})
                if trig.get("rule") == 2 and float(trig.get("price", 0)) < be_price:
                    trader._request("DELETE", f"/api/v4/futures/usdt/price_orders/{po['id']}")
                    trader.place_price_trigger_order(contract, be_price, 2, "close-long-position")
                    log(f"[{contract}] 含み益拡大のためSLを建値防衛ライン({be_price})へ移動しました")

        # 決済用トリガーの向き不整合チェック（size != 0 かつポジションと同符号の無効トリガーを削除）
        valid_price_orders = []
        for po in price_orders:
            init_size = int(po.get("initial", {}).get("size", 0))
            is_invalid_sign = (not is_short and init_size > 0) or (is_short and init_size < 0)
            if is_invalid_sign:
                trader._request("DELETE", f"/api/v4/futures/usdt/price_orders/{po['id']}")
                log(f"[{contract}] 決済方向の誤った古いトリガー注文(ID:{po['id']}, size:{init_size})を自動削除しました")
            else:
                valid_price_orders.append(po)

        sl_rule = 1 if is_short else 2
        has_sl = any(po.get("trigger", {}).get("rule") == sl_rule for po in valid_price_orders)
        if not has_sl:
            sl_price = signal["stop_loss"]
            if is_short and (sl_price <= price or sl_price <= 0):
                sl_price = round(price + tf_1h.atr * 1.2, decimals)
            elif not is_short and (sl_price >= price or sl_price <= 0):
                sl_price = round(price - tf_1h.atr * 1.2, decimals)

            order_type = "close-short-position" if is_short else "close-long-position"
            trader.place_price_trigger_order(contract, sl_price, sl_rule, order_type)
            log(f"[{contract}] 保有ポジション({size}枚)に自動損切り(SL)をセット: {sl_price}")

        reduce_orders = [o for o in open_orders if o.get("is_reduce_only")]
        if not reduce_orders:
            tp_price = signal["tp1"]
            if is_short and tp_price >= entry_price:
                tp_price = round(entry_price - tf_1h.atr * 2.8, decimals)
            elif not is_short and tp_price <= entry_price:
                tp_price = round(entry_price + tf_1h.atr * 2.8, decimals)

            trader.place_limit_order(contract, -size, tp_price, reduce_only=True)
            log(f"[{contract}] 保有ポジション({size}枚)に自動利確指値(TP)をセット: {tp_price}")

        return

    # 2. ポジション未保有時：古い注文・不要な残りトリガーのお掃除判定
    entry_orders = [o for o in open_orders if not o.get("is_reduce_only")]

    # ポジションも新規指値もないのに古いトリガーだけ残っている場合は削除
    if not entry_orders and price_orders:
        cleanup_contract_orders(trader, contract)
        log(f"[{contract}] 決済後に残っていた古いトリガー注文({len(price_orders)}件)を自動削除しました")
        price_orders = []

    if not allow_new_entry:
        if entry_orders or price_orders:
            cleanup_contract_orders(trader, contract)
            log(f"[{contract}] 新規エントリー停止銘柄の待機注文を自動削除しました")
        return

    # 米国時間オープン前後の荒れやすい時間帯は新規エントリーを見送る（保有中の決済管理は通常通り動く）
    if is_us_open_whipsaw_window():
        if entry_orders:
            cleanup_contract_orders(trader, contract)
            log(f"[{contract}] 米国市場オープン直後の急変回避のため未約定の待機指値を一時キャンセルしました")
        else:
            log(f"[{contract}] 米国市場オープン直後の荒れやすい時間帯（NY 8:25-9:45）のため新規発注を待機します")
        return

    sig_type = signal["signal_type"]
    want_short = sig_type in ("SHORT_NOW", "SHORT_LIMIT_WAIT")
    want_long = sig_type in ("LONG_NOW", "LONG_LIMIT_WAIT")

    if want_short:
        if sig_type == "SHORT_NOW":
            band_price = round((tf_15m.ema20 + tf_1h.ema5) / 2.0, decimals)
        else:
            band_price = round(max(tf_1h.ema20, min(tf_1h.ema40, tf_2h.ema20)), decimals)
        target_entry_p = max(round(price + tf_1h.atr * 0.1, decimals), band_price)
    elif want_long:
        if sig_type == "LONG_NOW":
            band_price = round((tf_15m.ema20 + tf_1h.ema5) / 2.0, decimals)
        else:
            band_price = round(min(tf_1h.ema20, max(tf_1h.ema40, tf_2h.ema20)), decimals)
        target_entry_p = min(round(price - tf_1h.atr * 0.1, decimals), band_price)
    else:
        target_entry_p = signal["entry_price"]

    # 待機中の古い指値注文がある場合、方向転換またはEMAからの乖離をチェックして自動更新
    if entry_orders:
        old_order = entry_orders[0]
        old_price = float(old_order.get("price", 0.0))
        old_size = int(old_order.get("size", 0))
        old_is_short = old_size < 0

        # 様子見に変わった、または売買方向が変わった、または目標EMAラインから0.2ATR以上ズレたら古い注文を取り消す
        price_diff = abs(old_price - target_entry_p)
        if (
            (not want_short and not want_long)
            or (want_short and not old_is_short)
            or (want_long and old_is_short)
            or (price_diff > tf_1h.atr * 0.2)
        ):
            cleanup_contract_orders(trader, contract)
            log(
                f"[{contract}] 古い指値注文({old_price})が最新の目標EMAライン({target_entry_p})から"
                f"ズレたため自動キャンセルして更新します"
            )
        else:
            log(
                f"[{contract}] 現在値={price} | 1h={tf_1h.stage_name} | "
                f"有効な指値注文({old_price})を維持中"
            )
            return

    if not want_short and not want_long:
        log(f"[{contract}] 現在値={price} | 判定={signal['signal_grade']} | 新規注文なし（待機）")
        return

    # 3. クロスマージン＋限界レバレッジ(200倍/100倍) ＋ ボラ連動の自動ロット調整
    #    残高100 USDT未満は攻め重視（1回の最大損切り30%＝利確約+62%）、
    #    100 USDT以上に育ったら堅実複利モード（1回の最大損切り20%＝利確約+42%）へ自動シフトする
    trader.set_max_leverage(contract)
    base_mult = 20.0 if contract in ("BTC_USDT", "ETH_USDT") else 15.0
    max_risk_ratio = 0.30 if total_equity < 100.0 else 0.20
    sl_pct = max((tf_1h.atr * 1.2) / price, 0.005)
    effective_mult = min(base_mult, max_risk_ratio / sl_pct)
    notional = total_equity * effective_mult
    contracts = max(int(round((notional / price) / spec["multiplier"])), 1)

    if want_short:
        entry_p = target_entry_p
        sl_p = max(round(entry_p + tf_1h.atr * 1.2, decimals), round(price + tf_1h.atr * 0.5, decimals))
        tp_p = min(round(entry_p - tf_1h.atr * 2.5, decimals), round(price - tf_1h.atr * 0.8, decimals))

        trader.place_limit_order(contract, -contracts, entry_p, reduce_only=False)
        trader._request(
            "POST",
            "/api/v4/futures/usdt/price_orders",
            payload={
                "initial": {"contract": contract, "size": contracts, "price": "0", "tif": "ioc", "reduce_only": True},
                "trigger": {"strategy_type": 0, "price_type": 0, "price": str(sl_p), "rule": 1, "expiration": 86400 * 3},
            },
        )
        trader._request(
            "POST",
            "/api/v4/futures/usdt/price_orders",
            payload={
                "initial": {"contract": contract, "size": contracts, "price": "0", "tif": "ioc", "reduce_only": True},
                "trigger": {"strategy_type": 0, "price_type": 0, "price": str(tp_p), "rule": 2, "expiration": 86400 * 3},
            },
        )
        log(f"[{contract}] 最新ショート指値を配置: -{contracts}枚(実効{effective_mult:.1f}倍) @ {entry_p} (SL:{sl_p} / TP:{tp_p})")

    elif want_long:
        entry_p = target_entry_p
        sl_p = min(round(entry_p - tf_1h.atr * 1.2, decimals), round(price - tf_1h.atr * 0.5, decimals))
        tp_p = max(round(entry_p + tf_1h.atr * 2.5, decimals), round(price + tf_1h.atr * 0.8, decimals))

        trader.place_limit_order(contract, contracts, entry_p, reduce_only=False)
        trader._request(
            "POST",
            "/api/v4/futures/usdt/price_orders",
            payload={
                "initial": {"contract": contract, "size": -contracts, "price": "0", "tif": "ioc", "reduce_only": True},
                "trigger": {"strategy_type": 0, "price_type": 0, "price": str(sl_p), "rule": 2, "expiration": 86400 * 3},
            },
        )
        trader._request(
            "POST",
            "/api/v4/futures/usdt/price_orders",
            payload={
                "initial": {"contract": contract, "size": -contracts, "price": "0", "tif": "ioc", "reduce_only": True},
                "trigger": {"strategy_type": 0, "price_type": 0, "price": str(tp_p), "rule": 1, "expiration": 86400 * 3},
            },
        )
        log(f"[{contract}] 最新ロング指値を配置: +{contracts}枚(実効{effective_mult:.1f}倍) @ {entry_p} (SL:{sl_p} / TP:{tp_p})")


import json
import urllib.request


def push_status_to_sheet(trader: GateTrader) -> None:
    """最新の口座・ポジション・大循環MACD状況をGoogleスプレッドシートへ送信する。"""
    webhook_url = os.environ.get("STATUS_WEBHOOK_URL", "").strip()
    if not webhook_url:
        return

    try:
        acc = trader.get_account()
        jst_now = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y-%m-%d %H:%M:%S")
        all_positions = trader.get_positions()
        rows = []

        for contract in ["BTC_USDT", "ETH_USDT", "SOL_USDT"]:
            decimals = 1 if contract == "BTC_USDT" else 2
            analyses = {
                tf: fetch_timeframe_analysis(contract, tf)
                for tf in ["15m", "1h", "2h", "4h", "1d"]
            }
            sig = evaluate_master_signal(analyses, decimals=decimals)
            pos_list = [p for p in all_positions if p.get("contract") == contract]
            open_orders = trader.get_open_orders(contract)
            price_orders = trader.get_price_orders(contract)

            if pos_list:
                p = pos_list[0]
                size = int(p.get("size", 0))
                side = f"LONG {size}" if size > 0 else f"SHORT {abs(size)}"
                entry_p = p.get("entry_price", "")
                upnl = p.get("unrealised_pnl", "")
            else:
                side, entry_p, upnl = "なし", "-", "-"

            entry_ord = [o for o in open_orders if not o.get("is_reduce_only")]
            wait_str = f"{entry_ord[0]['size']}枚 @ {entry_ord[0]['price']}" if entry_ord else "なし"
            trig_prices = [
                f"rule{po.get('trigger', {}).get('rule')}:{po.get('trigger', {}).get('price')}"
                for po in price_orders
            ]
            sl_tp_str = " / ".join(trig_prices) if trig_prices else "-"

            tf_1h = analyses["1h"]
            arrow = lambda d: "↑" if d > 0 else "↓"
            slope_1h = f"{arrow(tf_1h.dir1)}/{arrow(tf_1h.dir2)}/{arrow(tf_1h.dir3)}"
            note = "新規エントリー対象" if contract == "BTC_USDT" else "監視のみ（決済管理）"

            rows.append([
                contract,
                sig["current_price"],
                side,
                entry_p,
                upnl,
                wait_str,
                sl_tp_str,
                f"{sig['signal_type']} ({sig['signal_grade']})",
                analyses["15m"].stage_name,
                analyses["1h"].stage_name,
                analyses["2h"].stage_name,
                analyses["4h"].stage_name,
                analyses["1d"].stage_name,
                slope_1h,
                note,
            ])

        payload = json.dumps({
            "updated_at": jst_now,
            "account": {
                "total": round(float(acc.get("total", 0.0)), 2),
                "available": round(float(acc.get("available", 0.0)), 2),
                "unrealised_pnl": round(float(acc.get("unrealised_pnl", 0.0)), 2),
            },
            "contracts": rows,
        }).encode("utf-8")

        req = urllib.request.Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15):
            log("Googleスプレッドシートへ最新状況を送信しました")
    except Exception as exc:
        log(f"警告: スプレッドシートへの状況送信に失敗しました: {exc}")


def run_cycle(trader: GateTrader) -> None:
    """1サイクル分のBTC特化エントリーおよび既存ポジション・残注文の管理を実行する。"""
    acc = trader.get_account()
    total_equity = float(acc.get("total", 100.0))
    avail = float(acc.get("available", 100.0))
    pnl = float(acc.get("unrealised_pnl", 0.0))
    log(f"=== 口座チェック: 総資産={total_equity:.2f} USDT (利用可能={avail:.2f}, 含み損益={pnl:+.2f}) ===")

    ensure_orders_for_contract(trader, "BTC_USDT", total_equity, allow_new_entry=True)

    # ETH・SOLは新規エントリー停止。保有ポジションや残注文がある間だけ決済管理とお掃除を継続する
    all_positions = trader.get_positions()
    for contract in ["ETH_USDT", "SOL_USDT"]:
        has_pos = any(p.get("contract") == contract for p in all_positions)
        has_orders = bool(trader.get_open_orders(contract) or trader.get_price_orders(contract))
        if has_pos or has_orders:
            ensure_orders_for_contract(trader, contract, total_equity, allow_new_entry=False)

    push_status_to_sheet(trader)


def main() -> None:
    """初回実行または常時監視ループを開始する。"""
    import argparse

    load_dotenv()
    parser = argparse.ArgumentParser(description="Gate.io 大循環MACD 自動トレーダー")
    parser.add_argument("--loop", type=int, default=0, help="指定秒数ごとにループ実行する（0なら1回実行）")
    args = parser.parse_args()

    api_key = os.environ.get("GATE_API_KEY", "")
    api_secret = os.environ.get("GATE_API_SECRET", "")
    trader = GateTrader(api_key, api_secret)

    if args.loop > 0:
        log(f"大循環MACD 自動トレードボットを開始しました（監視間隔: {args.loop}秒）")
        while True:
            try:
                run_cycle(trader)
            except Exception as exc:
                log(f"警告: サイクル実行中に一時エラーが発生しました: {exc}")
            time.sleep(args.loop)
    else:
        run_cycle(trader)


if __name__ == "__main__":
    main()
