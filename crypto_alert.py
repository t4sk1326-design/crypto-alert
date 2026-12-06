#!/usr/bin/env python3
"""仮想通貨 急騰・急落アラートbot（監視と通知のみ。売買はしない）

価格: CoinGecko 無料API（キー不要）
通知: Discord Webhook（DISCORD_WEBHOOK_URL）または Telegram（TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID）
使い方:
  python crypto_alert.py            # 1回チェックして終了（GitHub Actions / cron 向け）
  python crypto_alert.py --loop     # PCで常駐（CHECK_INTERVAL_MIN ごと）
  python crypto_alert.py --dry-run  # 通知せず判定結果を表示
  python crypto_alert.py --test     # 通知テスト（1通送るだけ）
標準ライブラリのみで動きます。
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ===== 設定（環境変数で上書き可） =====
# 必ず監視する銘柄（CoinGeckoのID）。保有中のHYPE/NEARと主要銘柄
WATCHLIST = os.getenv(
    "WATCHLIST", "bitcoin,ethereum,solana,ripple,hyperliquid,near"
).split(",")
TOP_N = int(os.getenv("TOP_N", "30"))  # 時価総額上位N銘柄も監視（0で無効）
TH_1H = float(os.getenv("THRESHOLD_1H", "5"))    # 1時間で±この%以上動いたら通知
TH_24H = float(os.getenv("THRESHOLD_24H", "10"))  # 24時間で±この%以上
# 時価総額上位から自動で拾う銘柄は値動きが荒いので閾値を上乗せ（倍率）
TOP_N_MULT = float(os.getenv("TOP_N_THRESHOLD_MULT", "1.5"))
COOLDOWN_H = float(os.getenv("COOLDOWN_HOURS", "3"))  # 同じ銘柄・同じ方向は何時間黙るか
INTERVAL_MIN = float(os.getenv("CHECK_INTERVAL_MIN", "5"))
STATE_FILE = os.getenv("STATE_FILE", "alert_state.json")
STABLES = {"tether", "usd-coin", "dai", "first-digital-usd", "ethena-usde", "usds",
           "paypal-usd", "true-usd", "binance-usd", "usd1-wlfi", "falcon-finance",
           "blackrock-usd-institutional-digital-liquidity-fund", "susds", "ethena-staked-usde"}

API = "https://api.coingecko.com/api/v3"
JST = timezone(timedelta(hours=9))


def http_get_json(url, params):
    q = urllib.parse.urlencode(params)
    headers = {"Accept": "application/json", "User-Agent": "crypto-alert-bot"}
    if os.getenv("COINGECKO_API_KEY"):  # 任意。無料Demoキーがあればレート制限が緩くなる
        headers["x-cg-demo-api-key"] = os.environ["COINGECKO_API_KEY"]
    req = urllib.request.Request(f"{url}?{q}", headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.load(r)
        except Exception as e:  # 429など
            if attempt == 2:
                raise
            print(f"API失敗({e})、リトライします", file=sys.stderr)
            time.sleep(10 * (attempt + 1))


def fetch_markets():
    base = {"vs_currency": "usd", "price_change_percentage": "1h,24h"}
    coins = {}
    if TOP_N > 0:
        for c in http_get_json(f"{API}/coins/markets",
                               {**base, "order": "market_cap_desc", "per_page": TOP_N, "page": 1}):
            c["_watch"] = False
            coins[c["id"]] = c
    ids = [i.strip() for i in WATCHLIST if i.strip()]
    if ids:
        for c in http_get_json(f"{API}/coins/markets", {**base, "ids": ",".join(ids)}):
            c["_watch"] = True
            coins[c["id"]] = c
    return [c for c in coins.values() if c["id"] not in STABLES]


def fetch_usdjpy():
    # USDT/JPY を USD/JPY の近似として使用（最新レート）
    try:
        d = http_get_json(f"{API}/simple/price", {"ids": "tether", "vs_currencies": "jpy,usd"})
        return d["tether"]["jpy"] / d["tether"]["usd"]
    except Exception:
        return None


def detect(coins):
    alerts = []
    for c in coins:
        mult = 1.0 if c["_watch"] else TOP_N_MULT
        for win, key, th in (("1h", "price_change_percentage_1h_in_currency", TH_1H),
                             ("24h", "price_change_percentage_24h_in_currency", TH_24H)):
            pct = c.get(key)
            if pct is None:
                continue
            if abs(pct) >= th * mult:
                alerts.append({"id": c["id"], "symbol": c["symbol"].upper(), "name": c["name"],
                               "price": c["current_price"], "win": win, "pct": pct,
                               "dir": "up" if pct > 0 else "down", "watch": c["_watch"],
                               "pct1h": c.get("price_change_percentage_1h_in_currency"),
                               "pct24h": c.get("price_change_percentage_24h_in_currency")})
    return alerts


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    cutoff = time.time() - 7 * 86400
    state = {k: v for k, v in state.items() if v > cutoff}
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def filter_cooldown(alerts, state, now):
    out = []
    for a in alerts:
        k = f"{a['id']}:{a['dir']}:{a['win']}"
        if now - state.get(k, 0) >= COOLDOWN_H * 3600:
            out.append(a)
            state[k] = now
    return out


def fmt_price(usd, usdjpy):
    def f(v):
        return f"{v:,.2f}" if v >= 1 else f"{float(f'{v:.4g}'):.10f}".rstrip("0")
    s = f"${f(usd)}"
    if usdjpy:
        jpy = usd * usdjpy
        s += f"（約{jpy:,.0f}円）" if jpy >= 100 else f"（約{f(jpy)}円）"
    return s


def build_message(alerts, usdjpy):
    merged = {}  # 同じ銘柄の1h/24hは1行にまとめる
    for a in alerts:
        m = merged.setdefault(a["id"], dict(a, wins=[]))
        m["wins"].append(a["win"])
        if abs(a["pct"]) > abs(m["pct"]):
            m.update(pct=a["pct"], dir=a["dir"])
    alerts = sorted(merged.values(), key=lambda a: (not a["watch"], -abs(a["pct"])))
    lines = [f"**仮想通貨アラート** {datetime.now(JST):%m/%d %H:%M} JST"]
    for a in alerts:
        icon = "🚀 急騰" if a["dir"] == "up" else "🔻 急落"
        star = "★" if a["watch"] else ""
        p1 = f"{a['pct1h']:+.1f}%" if a["pct1h"] is not None else "-"
        p24 = f"{a['pct24h']:+.1f}%" if a["pct24h"] is not None else "-"
        lines.append(f"{icon} {star}{a['symbol']}（{a['name']}）{'/'.join(a['wins'])}で閾値超え "
                     f"｜{fmt_price(a['price'], usdjpy)}｜1h {p1} / 24h {p24}")
    lines.append("※自動通知。売買判断はご自身で。データ: CoinGecko")
    return "\n".join(lines)


def notify(text):
    sent = False
    hook = os.getenv("DISCORD_WEBHOOK_URL")
    if hook:
        for i in range(0, len(text), 1900):  # Discordは1メッセージ2000文字まで
            body = json.dumps({"content": text[i:i + 1900]}).encode()
            req = urllib.request.Request(hook, data=body, headers={
                "Content-Type": "application/json", "User-Agent": "crypto-alert-bot"})
            urllib.request.urlopen(req, timeout=20).read()
        sent = True
    tg_token, tg_chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if tg_token and tg_chat:
        body = urllib.parse.urlencode({"chat_id": tg_chat, "text": text.replace("**", "")}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{tg_token}/sendMessage",
                               data=body, timeout=20).read()
        sent = True
    if not sent:
        print("通知先が未設定です（DISCORD_WEBHOOK_URL か TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID）",
              file=sys.stderr)
    return sent


def run_once(dry=False):
    coins = fetch_markets()
    usdjpy = fetch_usdjpy()
    state = load_state()
    alerts = detect(coins)
    fresh = alerts if dry else filter_cooldown(alerts, state, time.time())
    print(f"{datetime.now(JST):%Y-%m-%d %H:%M} 監視{len(coins)}銘柄 / 閾値超え{len(alerts)}件 / 通知{len(fresh)}件")
    if fresh:
        msg = build_message(fresh, usdjpy)
        print(msg)
        if not dry:
            notify(msg)
    if not dry:
        save_state(state)


def main():
    args = set(sys.argv[1:])
    if "--test" in args:
        ok = notify("✅ 仮想通貨アラートbotのテスト通知です。届いていれば設定OK。")
        sys.exit(0 if ok else 1)
    if "--loop" in args:
        while True:
            try:
                run_once()
            except Exception as e:
                print(f"エラー: {e}", file=sys.stderr)
            time.sleep(INTERVAL_MIN * 60)
    run_once(dry="--dry-run" in args)


if __name__ == "__main__":
    main()
