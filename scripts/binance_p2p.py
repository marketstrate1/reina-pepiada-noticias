#!/usr/bin/env python3
"""Precio del USDT en bolívares en Binance P2P (anuncios públicos).

Escribe binance.json con la mediana de los primeros anuncios de compra y venta.
Solo usa la biblioteca estándar. Si Binance no responde o hay pocos anuncios,
sale con código 1 y no toca binance.json (la web sigue con el último dato bueno).
"""
import json
import statistics
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

HOSTS = [
    "https://p2p.binance.com",
    "https://www.binance.com",
]
PATH = "/bapi/c2c/v2/friendly/c2c/adv/search"
ROWS = 20
MIN_ADS = 5
OUT = "binance.json"


def fetch_ads(trade_type):
    body = json.dumps({
        "fiat": "VES",
        "asset": "USDT",
        "tradeType": trade_type,
        "page": 1,
        "rows": ROWS,
        "payTypes": [],
        "countries": [],
        "publisherType": None,
        "proMerchantAds": False,
        "shieldMerchantAds": False,
        "classifies": ["mass", "profession", "fiat_trade"],
    }).encode()
    last_error = None
    for host in HOSTS:
        req = urllib.request.Request(
            host + PATH,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0 (compatible; reinapepiada-p2p/1.0)",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as e:
            last_error = f"{host}: HTTP {e.code}"
            print(last_error, file=sys.stderr)
            continue
        except Exception as e:  # red, JSON, timeout
            last_error = f"{host}: {e}"
            print(last_error, file=sys.stderr)
            continue
        ads = data.get("data") or []
        prices = []
        for item in ads:
            try:
                prices.append(float(item["adv"]["price"]))
            except (KeyError, TypeError, ValueError):
                pass
        print(f"{host} {trade_type}: {len(prices)} anuncios", file=sys.stderr)
        if len(prices) >= MIN_ADS:
            return prices, host
        last_error = f"{host}: solo {len(prices)} anuncios"
    raise RuntimeError(last_error or "sin respuesta")


def summarize(prices):
    return {
        "median": round(statistics.median(prices), 2),
        "best": round(prices[0], 2),
        "min": round(min(prices), 2),
        "max": round(max(prices), 2),
        "ads": len(prices),
    }


def main():
    try:
        buy, host = fetch_ads("BUY")    # precios a los que se compra USDT
        sell, _ = fetch_ads("SELL")     # precios a los que se vende USDT
    except RuntimeError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    b, s = summarize(buy), summarize(sell)
    mid = round((b["median"] + s["median"]) / 2, 2)
    # Control de cordura: el USDT en bolívares debe estar en un rango razonable
    if not (100 <= mid <= 100000) or abs(b["median"] - s["median"]) / mid > 0.15:
        print(f"ERROR: valores raros buy={b} sell={s}", file=sys.stderr)
        return 1

    out = {
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "asset": "USDT",
        "fiat": "VES",
        "source": "Binance P2P (anuncios públicos)",
        "sourceHost": host,
        "rate": b["median"],
        "buy": b,
        "sell": s,
        "mid": mid,
        "method": f"Mediana de los primeros {ROWS} anuncios de cada lado",
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
