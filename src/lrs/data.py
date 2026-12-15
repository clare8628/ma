"""歷史股價資料來源：Yahoo Finance chart API（免金鑰），僅用 Python 標準庫。

含本地 JSON 快取（預設 12 小時 TTL），避免重複呼叫；若網路不可用，
會嘗試回退使用快取（即使過期）。亦支援從本地 CSV 載入資料（離線/測試用）。
"""
from __future__ import annotations

import csv
import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import List, Optional

YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
USER_AGENT = "Mozilla/5.0 (compatible; LRS-Bot/1.0)"


def _get_ssl_context() -> Optional[ssl.SSLContext]:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    try:
        return ssl.create_default_context()
    except Exception:
        return None


@dataclass
class PriceBar:
    date: str  # YYYY-MM-DD
    close: float
    open: Optional[float] = None
    volume: Optional[float] = None


class DataFetchError(RuntimeError):
    pass


def _cache_path(cache_dir: str, symbol: str) -> str:
    os.makedirs(cache_dir, exist_ok=True)
    clean_symbol = symbol.upper().replace("^", "")
    # 若存在含 ^ 的舊檔名優先沿用，否則使用乾淨檔名
    raw_path = os.path.join(cache_dir, f"{symbol.upper()}.json")
    if os.path.exists(raw_path):
        return raw_path
    return os.path.join(cache_dir, f"{clean_symbol}.json")


def _load_cache(cache_dir: str, symbol: str) -> Optional[dict]:
    path = _cache_path(cache_dir, symbol)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def _save_cache(cache_dir: str, symbol: str, payload: dict) -> None:
    path = _cache_path(cache_dir, symbol)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f)


def fetch_history(
    symbol: str,
    range_: str = "max",
    interval: str = "1d",
    cache_dir: str = "state/cache",
    cache_ttl_hours: float = 12.0,
) -> List[PriceBar]:
    """抓取指定 symbol 的歷史日收盤價，舊到新排序。失敗時回退快取。"""
    cached = _load_cache(cache_dir, symbol)
    now = time.time()
    # 若請求全歷史 (max)，但快取資料少於 1500 筆（代表僅有短天期快取），則強制重新抓取全歷史
    cached_bars = cached.get("bars", []) if cached else []
    cache_valid = (
        cached is not None
        and (now - cached.get("_fetched_at", 0) < cache_ttl_hours * 3600)
        and (range_ != "max" or len(cached_bars) >= 1500)
    )
    if cache_valid:
        return [_bar_from_cache_row(row) for row in cached_bars]

    if range_ == "max":
        query = f"period1=0&period2=9999999999&interval={interval}"
    else:
        query = f"range={range_}&interval={interval}"
    safe_symbol = urllib.parse.quote(symbol)
    url = YAHOO_CHART_URL.format(symbol=safe_symbol) + f"?{query}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    ctx = _get_ssl_context()
    retry_delays = (4, 10, 20)
    raw = None
    last_exc: Optional[Exception] = None
    for attempt in range(len(retry_delays) + 1):
        try:
            with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
                raw = json.loads(resp.read())
            break
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])
                continue
            break
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_exc = exc
            break
    if raw is None:
        if cached:
            return [_bar_from_cache_row(row) for row in cached["bars"]]
        raise DataFetchError(f"無法取得 {symbol} 資料且無可用快取: {last_exc}") from last_exc

    try:
        result = raw["chart"]["result"][0]
        timestamps = result["timestamp"]
        quote = result["indicators"]["quote"][0]
        closes = quote["close"]
        opens = quote.get("open") or [None] * len(closes)
        volumes = quote.get("volume") or [None] * len(closes)
    except (KeyError, IndexError, TypeError) as exc:
        if cached:
            return [_bar_from_cache_row(row) for row in cached["bars"]]
        raise DataFetchError(f"{symbol} 回應格式不符預期: {exc}") from exc

    bars: List[PriceBar] = []
    for ts, close, open_, volume in zip(timestamps, closes, opens, volumes):
        if close is None:
            continue
        date_str = time.strftime("%Y-%m-%d", time.gmtime(ts))
        bars.append(PriceBar(
            date_str,
            float(close),
            open=float(open_) if open_ is not None else None,
            volume=float(volume) if volume is not None else None,
        ))

    if not bars:
        if cached:
            return [_bar_from_cache_row(row) for row in cached["bars"]]
        raise DataFetchError(f"{symbol} 無有效資料")

    _save_cache(cache_dir, symbol, {
        "_fetched_at": now,
        "bars": [[b.date, b.close, b.open, b.volume] for b in bars],
    })
    return bars


def _bar_from_cache_row(row: list) -> PriceBar:
    """相容舊快取格式 [date, close]（無 open/volume）。"""
    date_, close = row[0], row[1]
    open_ = row[2] if len(row) > 2 else None
    volume = row[3] if len(row) > 3 else None
    return PriceBar(date_, close, open=open_, volume=volume)


def load_history_csv(path: str) -> List[PriceBar]:
    """從本地 CSV（必要欄位: date,close；可選欄位: open,volume）載入資料，
    用於離線測試或自備資料。缺少 open/volume 時該欄位為 None（部分策略判斷
    如量化見頂訊號會自動略過）。"""
    bars: List[PriceBar] = []
    with open(path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            open_ = row.get("open")
            volume = row.get("volume")
            bars.append(PriceBar(
                row["date"],
                float(row["close"]),
                open=float(open_) if open_ not in (None, "") else None,
                volume=float(volume) if volume not in (None, "") else None,
            ))
    bars.sort(key=lambda b: b.date)
    return bars
