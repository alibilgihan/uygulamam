"""Daily long-only scanner for BinanceTR TRY pairs. Sends Telegram alerts, places no orders."""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SYMBOLS_URL = "https://www.binance.tr/open/v1/common/symbols"
MAIN_KLINES_URL = "https://api.binance.me/api/v1/klines"
NEXT_KLINES_URL = "https://www.binance.tr/open/v1/market/klines"


def setting(name, default):
    return float(os.getenv(name) or default)


MIN_SCORE = setting("MIN_SCORE", 75)
TOP_N = int(setting("TOP_N", 1))
MIN_VOLUME_TRY = setting("MIN_VOLUME_TRY", 10_000_000)
SL_ATR = setting("SL_ATR", 1.5)
TP1_ATR = setting("TP1_ATR", 1.5)
TP2_ATR = setting("TP2_ATR", 3.0)
STABLES = {"USDT", "USDC", "FDUSD", "TUSD", "DAI", "USDP", "EUR", "USD1"}
MARKER = Path(".sent")


def get_json(url, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"User-Agent": "daily-scanner"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)


def get_symbols():
    rows = get_json(SYMBOLS_URL)["data"]["list"]
    result = []
    for row in rows:
        base, _, quote = row["symbol"].partition("_")
        if quote == "TRY" and base not in STABLES:
            result.append((row["symbol"], int(row.get("type", 1))))
    return result


def get_candles(symbol, kind):
    url = MAIN_KLINES_URL if kind == 1 else NEXT_KLINES_URL
    name = symbol.replace("_", "") if kind == 1 else symbol
    data = get_json(url, {"symbol": name, "interval": "1d", "limit": 200})
    if isinstance(data, dict):
        data = data["data"]
        if isinstance(data, dict):
            data = data["list"]
    now_ms = time.time() * 1000
    rows = [r for r in data if int(r[6]) < now_ms]
    if not rows or now_ms - int(rows[-1][6]) > 36 * 3600 * 1000:
        return []
    return rows


def ema_series(values, period):
    k = 2 / (period + 1)
    out = [sum(values[:period]) / period]
    for value in values[period:]:
        out.append(value * k + out[-1] * (1 - k))
    return out


def wilder(values, period):
    out = [sum(values[:period]) / period]
    for value in values[period:]:
        out.append((out[-1] * (period - 1) + value) / period)
    return out


def rsi(closes, period=14):
    diffs = [b - a for a, b in zip(closes, closes[1:])]
    gain = wilder([max(d, 0) for d in diffs], period)[-1]
    loss = wilder([max(-d, 0) for d in diffs], period)[-1]
    if loss == 0:
        return 100.0 if gain else 50.0
    return 100 - 100 / (1 + gain / loss)


def atr_adx(highs, lows, closes, period=14):
    tr, plus, minus = [], [], []
    for i in range(1, len(closes)):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus.append(up if up > down and up > 0 else 0)
        minus.append(down if down > up and down > 0 else 0)
        tr.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    atr = wilder(tr, period)
    di_plus = [100 * p / a if a else 0 for p, a in zip(wilder(plus, period), atr)]
    di_minus = [100 * m / a if a else 0 for m, a in zip(wilder(minus, period), atr)]
    dx = [100 * abs(p - m) / (p + m) if p + m else 0 for p, m in zip(di_plus, di_minus)]
    return atr[-1], wilder(dx, period)[-1], di_plus[-1], di_minus[-1]


def analyze(symbol, rows):
    if len(rows) < 60:
        return None
    opens, highs, lows, closes = ([float(r[i]) for r in rows] for i in (1, 2, 3, 4))
    volumes = [float(r[5]) for r in rows]
    price = closes[-1]
    if price <= opens[-1] or float(rows[-1][7]) < MIN_VOLUME_TRY:
        return None

    score, reasons = 0, []
    ema20, ema50 = ema_series(closes, 20)[-1], ema_series(closes, 50)[-1]
    if price > ema20:
        score += 10
    if ema20 > ema50:
        score += 10
        reasons.append("EMA20>EMA50")

    r = rsi(closes)
    score += 15 if 50 <= r <= 70 else 7 if 70 < r <= 75 else 5 if 40 <= r < 50 else 0
    reasons.append(f"RSI {r:.0f}")

    fast, slow = ema_series(closes, 12), ema_series(closes, 26)
    macd = [f - s for f, s in zip(fast[-len(slow):], slow)]
    signal = ema_series(macd, 9)
    hist, previous = macd[-1] - signal[-1], macd[-2] - signal[-2]
    if hist > 0:
        score += 10
        reasons.append("MACD pozitif")
    if hist > previous:
        score += 10

    atr, adx, di_plus, di_minus = atr_adx(highs, lows, closes)
    if di_plus > di_minus:
        score += 5 + (10 if adx >= 25 else 5 if adx >= 20 else 0)
        reasons.append(f"ADX {adx:.0f}")

    average = sum(volumes[-21:-1]) / 20
    ratio = volumes[-1] / average if average else 0
    score += 20 if ratio >= 2 else 14 if ratio >= 1.5 else 8 if ratio >= 1.2 else 0
    reasons.append(f"Hacim {ratio:.1f}x")

    body = price - opens[-1]
    size = highs[-1] - lows[-1]
    engulfing = closes[-2] < opens[-2] and price > opens[-2] and opens[-1] <= closes[-2]
    hammer = min(opens[-1], price) - lows[-1] > 2 * body and highs[-1] - price < body
    breakout = price > max(highs[-21:-1])
    strong = size > 0 and body / size >= 0.6
    for found, label in ((breakout, "20 gun zirve kirilimi"), (engulfing, "Boga yutan"),
                         (hammer, "Cekic"), (strong, "Guclu yesil mum")):
        if found:
            score += 10
            reasons.append(label)
            break

    stop = price - SL_ATR * atr
    if atr <= 0 or stop <= 0:
        return None
    return {"symbol": symbol, "score": score, "ratio": ratio, "price": price, "stop": stop,
            "tp1": price + TP1_ATR * atr, "tp2": price + TP2_ATR * atr, "reasons": reasons}


def fmt(value):
    return f"{value:.8f}".rstrip("0").rstrip(".") if value < 1 else f"{value:,.4f}"


def build_message(signals, scanned, total):
    day = time.strftime("%d.%m.%Y", time.gmtime(time.time() + 3 * 3600))
    lines = [f"Gunluk tarama {day} ({scanned}/{total} parite)"]
    if not signals:
        lines.append(f"Bugun sinyal YOK (esik {MIN_SCORE:.0f}).")
    for s in signals:
        pct = lambda level: (level / s["price"] - 1) * 100
        lines += ["", f"LONG {s['symbol']} - puan {s['score']}/100",
                  f"Kapanis (03:00): {fmt(s['price'])}",
                  f"Stop: {fmt(s['stop'])} ({pct(s['stop']):+.1f}%)",
                  f"TP1: {fmt(s['tp1'])} ({pct(s['tp1']):+.1f}%)",
                  f"TP2: {fmt(s['tp2'])} ({pct(s['tp2']):+.1f}%)",
                  "Neden: " + ", ".join(s["reasons"])]
    lines += ["", "Otomatik emir acilmadi."]
    return "\n".join(lines)


def send_telegram(text):
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    body = urllib.parse.urlencode({"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=20).close()
    except urllib.error.URLError as error:
        sys.exit(f"Telegram error: {getattr(error, 'code', error.reason)}")


def main():
    try:
        symbols = get_symbols()
    except Exception as error:
        send_telegram(f"Tarama HATASI: parite listesi alinamadi ({error})")
        sys.exit(1)
    signals, scanned, errors = [], 0, []
    for symbol, kind in symbols:
        try:
            rows = get_candles(symbol, kind)
            scanned += 1
            result = analyze(symbol, rows)
            if result and result["score"] >= MIN_SCORE:
                signals.append(result)
        except Exception as error:
            errors.append(f"{symbol}: {error}")
        time.sleep(0.15)
    print("\n".join(errors[:20]))
    if not symbols or scanned < len(symbols) * 0.8:
        send_telegram(f"Tarama HATASI: {scanned}/{len(symbols)} parite okundu. {errors[:1]}")
        sys.exit(1)
    signals.sort(key=lambda s: (s["score"], s["ratio"]), reverse=True)
    message = build_message(signals[:TOP_N], scanned, len(symbols))
    print(message)
    send_telegram(message)
    MARKER.write_text("ok")


if __name__ == "__main__":
    main()
