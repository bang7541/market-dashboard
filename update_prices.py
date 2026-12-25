#!/usr/bin/env python3
"""
Fetch latest market prices and recent 1-month daily OHLC history from Yahoo Finance v8 API
and write prices.json atomically for the global market dashboard (v3.7+).

IMPORTANT: Never uses meta.chartPreviousClose on multi-day ranges (range=1mo), because
Yahoo Finance sets chartPreviousClose to the start of the 1-month window instead of
yesterday's close. Always resolves prev_close from the true previous trading day's close.
"""

import datetime as dt
import json
import math
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

# Dashboard item id -> Yahoo Finance ticker mapping
TICKERS = {
    # [내 보유종목]
    "aapl": {"symbol": "AAPL", "name": "애플"},
    "anet": {"symbol": "ANET", "name": "아리스타 네트웍스"},
    "v": {"symbol": "V", "name": "비자"},
    "brkb": {"symbol": "BRK-B", "name": "버크셔 해서웨이 B"},
    "googl": {"symbol": "GOOGL", "name": "알파벳 A"},
    # [미국 지수]
    "ixic": {"symbol": "^IXIC", "name": "나스닥"},
    "spx": {"symbol": "^GSPC", "name": "S&P 500"},
    "dji": {"symbol": "^DJI", "name": "다우존스"},
    "sox": {"symbol": "^SOX", "name": "필라델피아 반도체"},
    "rut": {"symbol": "^RUT", "name": "러셀 2000"},
    # [미국 국채 금리 / 원자재 / 변동성]
    "us2y": {"symbol": "^IRX", "name": "미국채 단기(3M 프록시)", "is_yield": True, "yield_scale": 1.0},
    "us5y": {"symbol": "^FVX", "name": "미국채 5년물", "is_yield": True, "yield_scale": 1.0},
    "us10y": {"symbol": "^TNX", "name": "미국채 10년물", "is_yield": True, "yield_scale": 1.0},
    "us30y": {"symbol": "^TYX", "name": "미국채 30년물", "is_yield": True, "yield_scale": 1.0},
    "wti": {"symbol": "CL=F", "name": "WTI 유가"},
    "vix": {"symbol": "^VIX", "name": "빅스 지수"},
    # [가상화폐]
    "btc_usd": {"symbol": "BTC-USD", "name": "비트코인 국제"},
    "eth_usd": {"symbol": "ETH-USD", "name": "이더리움 국제"},
    # [귀금속]
    "gold_intl": {"symbol": "GC=F", "name": "국제 금"},
    "silver": {"symbol": "SI=F", "name": "은"},
    "copper": {"symbol": "HG=F", "name": "구리"},
    # [환율]
    "usdkrw": {"symbol": "KRW=X", "name": "달러/원"},
    "usdjpy": {"symbol": "JPY=X", "name": "달러/엔", "internal": True},
    "eurkrw": {"symbol": "EURKRW=X", "name": "유로/원"},
    "cnykrw": {"symbol": "CNYKRW=X", "name": "위안/원"},
    "gbpkrw": {"symbol": "GBPKRW=X", "name": "파운드/원"},
    "dxy": {"symbol": "DX-Y.NYB", "name": "달러 인덱스"},
    # [아시아 증시]
    "kospi": {"symbol": "^KS11", "name": "코스피"},
    "kosdaq": {"symbol": "^KQ11", "name": "코스닥"},
    "n225": {"symbol": "^N225", "name": "닛케이 225"},
    "hsi": {"symbol": "^HSI", "name": "항셍"},
    "ssec": {"symbol": "000001.SS", "name": "상하이 종합"},
    "twii": {"symbol": "^TWII", "name": "대만 가권"},
    "nifty": {"symbol": "^NSEI", "name": "인도 니프티 50"},
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

HOSTS = [
    "https://query1.finance.yahoo.com",
    "https://query2.finance.yahoo.com",
]

KST = dt.timezone(dt.timedelta(hours=9))


def _valid_num(val):
    try:
        v = float(val)
        return v if math.isfinite(v) and v > 0 else None
    except (TypeError, ValueError):
        return None


def fetch_yahoo_chart(symbol: str, range_str: str = "1mo", interval: str = "1d", timeout: int = 12):
    """Fetch JSON chart payload from Yahoo Finance v8 API with host fallback."""
    encoded = urllib.parse.quote(symbol, safe="")
    last_err = None
    for host in HOSTS:
        url = f"{host}/v8/finance/chart/{encoded}?range={range_str}&interval={interval}&includePrePost=false"
        req = urllib.request.Request(url, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
    raise RuntimeError(f"Failed to fetch {symbol}: {last_err}")


def resolve_true_prev_close(meta: dict, dedup_history: list, market_date: str):
    """
    Resolve the TRUE previous trading day's close.
    NEVER uses meta.chartPreviousClose for multi-day ranges (1mo/5d), because Yahoo
    sets chartPreviousClose to the close BEFORE the start of the entire range!
    """
    # 1. Prefer explicit daily previousClose fields when Yahoo provides them
    for key in ("regularMarketPreviousClose", "previousClose"):
        val = _valid_num(meta.get(key))
        if val is not None:
            return val, f"meta.{key}"

    # 2. Otherwise use the prior completed daily candle strictly before market_date
    if dedup_history:
        prior_bars = [b for b in dedup_history if b["t"] < market_date] if market_date else []
        if prior_bars:
            return float(prior_bars[-1]["c"]), f"history[{prior_bars[-1]['t']}]"
        if len(dedup_history) >= 2:
            return float(dedup_history[-2]["c"]), f"history[{dedup_history[-2]['t']}]"

    # 3. Last resort fallback (never chartPreviousClose!)
    return _valid_num(meta.get("regularMarketPrice")), "fallback.current_price"


def parse_chart_result(payload: dict, cfg: dict):
    """Extract latest price, TRUE daily prev_close, change_pct, market_time, and daily OHLC history."""
    chart = payload.get("chart") or {}
    results = chart.get("result") or []
    if not results:
        return None
    res = results[0]
    meta = res.get("meta") or {}
    price = _valid_num(meta.get("regularMarketPrice"))
    market_ts = meta.get("regularMarketTime")
    market_date = (
        dt.datetime.fromtimestamp(market_ts, tz=dt.timezone.utc).strftime("%Y-%m-%d")
        if market_ts else ""
    )

    timestamps = res.get("timestamp") or []
    quote_list = (res.get("indicators") or {}).get("quote") or []
    quotes = quote_list[0] if quote_list else {}
    opens = quotes.get("open") or []
    highs = quotes.get("high") or []
    lows = quotes.get("low") or []
    closes = quotes.get("close") or []
    volumes = quotes.get("volume") or []

    # Deduplicate by UTC calendar date (Yahoo sometimes appends an intraday duplicate bar)
    by_date = {}
    for i, ts in enumerate(timestamps):
        c = closes[i] if i < len(closes) else None
        o = opens[i] if i < len(opens) else c
        h = highs[i] if i < len(highs) else c
        l = lows[i] if i < len(lows) else c
        v = volumes[i] if i < len(volumes) else 0
        c_val = _valid_num(c)
        if c_val is None:
            continue
        date_str = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%d")
        by_date[date_str] = {
            "t": date_str,
            "o": round(float(o if _valid_num(o) is not None else c_val), 4),
            "h": round(float(h if _valid_num(h) is not None else c_val), 4),
            "l": round(float(l if _valid_num(l) is not None else c_val), 4),
            "c": round(c_val, 4),
            "v": int(v or 0),
        }

    history = [by_date[k] for k in sorted(by_date.keys())]

    if price is None and history:
        price = float(history[-1]["c"])
    if price is None:
        return None
    if not market_date and history:
        market_date = history[-1]["t"]

    prev_close, prev_src = resolve_true_prev_close(meta, history, market_date)
    if prev_close is None:
        prev_close = price

    scale = float(cfg.get("yield_scale", 1.0))
    price = float(price) * scale
    prev_close = float(prev_close) * scale

    entry = {
        "symbol": cfg["symbol"],
        "price": round(price, 4),
        "prev_close": round(prev_close, 4),
        "prev_close_source": prev_src,
        "currency": meta.get("currency"),
        "exchange": meta.get("exchangeName"),
        "market_time": (
            dt.datetime.fromtimestamp(market_ts, tz=dt.timezone.utc).isoformat()
            if market_ts else None
        ),
        "market_time_kst": (
            dt.datetime.fromtimestamp(market_ts, tz=KST).strftime("%Y-%m-%d %H:%M KST")
            if market_ts else None
        ),
        "history": history[-30:],
    }

    if cfg.get("is_yield"):
        entry["change_bp"] = round((price - prev_close) * 100.0, 2)
        entry["change_pct"] = round(((price - prev_close) / prev_close * 100.0) if prev_close else 0.0, 2)
    else:
        entry["change_pct"] = round(((price - prev_close) / prev_close * 100.0) if prev_close else 0.0, 2)

    return entry


def derive_jpykrw_entry(usdkrw: dict, usdjpy: dict):
    """Derive JPY/KRW (per 100 JPY) price, true prev_close, change_pct, and aligned daily history."""
    p_jpy = (usdkrw["price"] / usdjpy["price"]) * 100.0

    # Align daily history by date for accurate sparkline & prior-day close
    krw_map = {b["t"]: b for b in (usdkrw.get("history") or []) if _valid_num(b.get("c"))}
    jpy_map = {b["t"]: b for b in (usdjpy.get("history") or []) if _valid_num(b.get("c"))}
    common_dates = sorted(set(krw_map.keys()) & set(jpy_map.keys()))

    history = []
    for d in common_dates:
        bk = krw_map[d]
        bj = jpy_map[d]
        c_val = (bk["c"] / bj["c"]) * 100.0
        o_val = (bk["o"] / bj["o"]) * 100.0 if _valid_num(bj.get("o")) else c_val
        h_val = max(c_val, o_val, (bk["h"] / bj["l"]) * 100.0 if _valid_num(bj.get("l")) else c_val)
        l_val = min(c_val, o_val, (bk["l"] / bj["h"]) * 100.0 if _valid_num(bj.get("h")) else c_val)
        history.append({
            "t": d,
            "o": round(o_val, 2),
            "h": round(h_val, 2),
            "l": round(l_val, 2),
            "c": round(c_val, 2),
            "v": 0,
        })

    if _valid_num(usdkrw.get("prev_close")) and _valid_num(usdjpy.get("prev_close")):
        prev_jpy = (usdkrw["prev_close"] / usdjpy["prev_close"]) * 100.0
        prev_src = "derived(usdkrw.prev_close/usdjpy.prev_close)"
    elif len(history) >= 2:
        prev_jpy = history[-2]["c"]
        prev_src = f"derived_history[{history[-2]['t']}]"
    else:
        prev_jpy = p_jpy
        prev_src = "fallback.current_price"

    return {
        "symbol": "JPYKRW=X*100",
        "price": round(p_jpy, 2),
        "prev_close": round(prev_jpy, 2),
        "prev_close_source": prev_src,
        "change_pct": round(((p_jpy - prev_jpy) / prev_jpy * 100.0) if prev_jpy else 0.0, 2),
        "currency": "KRW",
        "market_time": usdkrw.get("market_time"),
        "market_time_kst": usdkrw.get("market_time_kst"),
        "history": history[-30:],
    }


def load_existing(path: str):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def atomic_write_json(path: str, data: dict):
    target_dir = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".prices_", suffix=".json.tmp", dir=target_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def main():
    output_path = sys.argv[1] if len(sys.argv) > 1 else "prices.json"
    existing = load_existing(output_path)
    prev_tickers = existing.get("tickers") or {}

    now_utc = dt.datetime.now(dt.timezone.utc)
    now_kst = now_utc.astimezone(KST)

    tickers_out = {}
    ok_count = 0
    fail_list = []

    for item_id, cfg in TICKERS.items():
        try:
            payload = fetch_yahoo_chart(cfg["symbol"], range_str="1mo", interval="1d")
            parsed = parse_chart_result(payload, cfg)
            if parsed is None:
                raise ValueError("empty chart result")
            tickers_out[item_id] = parsed
            ok_count += 1
        except Exception as exc:
            fail_list.append(f"{item_id} ({cfg['symbol']}): {exc}")
            if item_id in prev_tickers:
                tickers_out[item_id] = prev_tickers[item_id]
        time.sleep(0.15)

    # Derive JPY/KRW (per 100 JPY) from USD/KRW and USD/JPY with aligned daily history
    usdkrw = tickers_out.get("usdkrw")
    usdjpy = tickers_out.get("usdjpy")
    if usdkrw and usdjpy and _valid_num(usdjpy.get("price")):
        tickers_out["jpykrw"] = derive_jpykrw_entry(usdkrw, usdjpy)

    # Drop internal helper ticker from public payload
    tickers_out.pop("usdjpy", None)

    result = {
        "schema_version": "1.1",
        "source": "Yahoo Finance v8 chart API (GitHub Actions, true daily prev_close)",
        "updated_at_utc": now_utc.isoformat(),
        "updated_at_kst": now_kst.strftime("%Y-%m-%d %H:%M KST"),
        "updated_ok": ok_count,
        "updated_failed": len(fail_list),
        "tickers": tickers_out,
    }

    atomic_write_json(output_path, result)
    print(f"Wrote {output_path}: {ok_count} updated, {len(fail_list)} failed.")
    if fail_list:
        for line in fail_list:
            print("  WARN:", line, file=sys.stderr)


if __name__ == "__main__":
    main()
