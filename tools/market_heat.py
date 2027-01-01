"""Calculate an equal-weight Taiwan 50 + Mid-Cap 100 closing heat score."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import json
import math
from pathlib import Path
import re
from statistics import fmean
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

import requests


ROOT = Path(__file__).resolve().parents[1]
TAIPEI = ZoneInfo("Asia/Taipei")
COUNTS = {"0050": 50, "0051": 100}
PCF = "https://www.yuantaetfs.com/tradeInfo/pcf/"
TWSE = "https://www.twse.com.tw/rwd/zh/afterTrading/"
CHART = "https://query1.finance.yahoo.com/v8/finance/chart/"
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "*/*"}


def get(url, params=None):
    response = requests.get(url, params=params, headers=HEADERS, timeout=(8, 18))
    response.raise_for_status()
    return response


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def parse_pcf(html):
    """Read the dated PCF and its stock codes without executing page JavaScript."""
    date_match = re.search(r'class="ann-date"[^>]*>[^<]*<span[^>]*>(\d{4}/\d{2}/\d{2})', html)
    script = re.search(r'window\.__NUXT__=(.*?)</script>', html, flags=re.S)
    payload = (re.fullmatch(r'\(function\(([^)]*)\).*\}\((.*)\)\);\s*',
                            script[1], flags=re.S) if script else None)
    if not date_match or not payload:
        raise ValueError("PCF date or embedded holdings field unavailable")
    params = payload[1].split(",")
    values = re.findall(r'"(?:\\.|[^"\\])*"|\[\]|\{\}|[^,]+', payload[2])
    if len(params) != len(values):
        raise ValueError("PCF data encoding changed")
    references = dict(zip(params, values))
    match = re.search(r"\.InKind=\{FundComposition:\[([^\]]*)\]", payload.group(0))
    if not match:
        raise ValueError("PCF stock basket unavailable")
    fields = re.findall(r'\bstkcd:("(?:\\.|[^"\\])*"|[A-Za-z_$][\w$]*)', match[1])
    codes = [json.loads(references.get(value, value)) for value in fields]
    return date.fromisoformat(date_match[1].replace("/", "-")), sorted(codes)


def validate_basket(groups):
    if set(groups) != set(COUNTS):
        raise ValueError("Both stock baskets are required")
    for fund, codes in groups.items():
        if len(codes) != COUNTS[fund] or len(set(codes)) != COUNTS[fund]:
            raise ValueError(f"{fund} stock count is not {COUNTS[fund]}")
        if not all(isinstance(code, str) and re.fullmatch(r"[1-9]\d{3}", code) for code in codes):
            raise ValueError(f"{fund} has invalid stock codes")
    if set(groups["0050"]) & set(groups["0051"]):
        raise ValueError("The Taiwan 50 and Mid-Cap 100 baskets overlap")


def cache_pcf(output):
    baskets = {}
    for fund in COUNTS:
        day, codes = parse_pcf(get(PCF + fund).content.decode("utf-8"))
        baskets.setdefault(day, {})[fund] = codes
    for day, groups in baskets.items():
        validate_basket(groups)
        save_json(output / "baskets" / f"{day}.json",
                  dict(date=str(day), groups=groups, source=[PCF + fund for fund in COUNTS]))


def session_window(day):
    sessions = []
    month = day.replace(day=1)
    for _ in range(4):
        data = get(TWSE + "FMTQIK", {"date": month.strftime("%Y%m%d"), "response": "json"}).json()
        for row in data.get("data", []):
            year, number, day_of_month = map(int, row[0].split("/"))
            session = date(year + 1911, number, day_of_month)
            if session.year != month.year or session.month != month.month:
                raise ValueError("TWSE market date does not match requested month")
            if session <= day:
                sessions.append(session)
        if len(set(sessions)) >= 20 or day not in sessions:
            break
        month = (month - timedelta(days=1)).replace(day=1)
    return sorted(set(sessions))[-20:]


def official_quotes(day):
    stamp = day.strftime("%Y%m%d")
    raw = get(TWSE + "MI_INDEX", {"date": stamp, "type": "ALLBUT0999", "response": "json"}).json()
    if raw.get("stat") != "OK" or raw.get("date") != stamp:
        raise ValueError(f"TWSE closing prices unavailable for {day}")
    for table in raw.get("tables", []):
        fields = table.get("fields", [])
        if fields and fields[0] == "證券代號" and "收盤價" in fields:
            price_columns = [fields.index(name) for name in ("最高價", "最低價", "收盤價")]
            return {row[0]: tuple(row[index].replace(",", "") for index in price_columns)
                    for row in table["data"]}
    raise ValueError("TWSE closing price table changed")


def stock_heat(rows):
    high = max(row[0] for row in rows)
    low = min(row[1] for row in rows)
    close = rows[-1][2]
    return 10.0 if high == low else 20 * (close - low) / (high - low)


def load_stock(code, sessions, official):
    document = get(CHART + code + ".TW", {"range": "3mo", "interval": "1d"}).json()
    result = document["chart"]["result"][0]
    if result["meta"]["symbol"] != code + ".TW":
        raise ValueError("Wrong ticker")
    indicators = result["indicators"]
    quote = indicators["quote"][0]
    adjusted_close = indicators["adjclose"][0]["adjclose"]
    raw = {
        datetime.fromtimestamp(stamp, TAIPEI).date(): index
        for index, stamp in enumerate(result["timestamp"])
    }
    rows = []
    for day in sessions:
        ix = raw[day]
        high, low, close = (quote[field][ix] for field in ("high", "low", "close"))
        adjusted = adjusted_close[ix]
        if not all(isinstance(value, (int, float)) and math.isfinite(value) and value > 0
                   for value in (high, low, close, adjusted)) or not low <= close <= high:
            raise ValueError(f"Invalid OHLC on {day}")
        factor = adjusted / close
        rows.append((high * factor, low * factor, adjusted))
    if not all(math.isclose(value, float(expected), rel_tol=0, abs_tol=0.002)
               for value, expected in zip((high, low, close), official, strict=True)):
        raise ValueError("Latest daily bar differs from TWSE")
    return stock_heat(rows)


def summarize(scores, groups):
    split = {fund: fmean(scores[code] for code in codes) for fund, codes in groups.items()}
    return dict(score=fmean(scores.values()), groups=split,
                hot=sum(score >= 16 for score in scores.values()),
                cold=sum(score <= 4 for score in scores.values()),
                above_midpoint=sum(score > 10 for score in scores.values()))


def calculate(day, output, refresh_baskets):
    result_path = output / f"{day}.json"
    if result_path.exists():
        return json.loads(result_path.read_text(encoding="utf-8"))
    sessions = session_window(day)
    if not sessions or sessions[-1] != day:
        return dict(status="no_session_data", date=str(day))
    if len(sessions) != 20:
        raise ValueError("Need 20 verified cash market sessions")
    basket_path = output / "baskets" / f"{day}.json"
    basket_refresh_error = None
    if refresh_baskets:
        try:
            cache_pcf(output)
        except (ValueError, requests.RequestException) as error:
            if not basket_path.exists():
                raise ValueError(f"Cannot obtain a dated stock basket: {error}") from error
            basket_refresh_error = str(error)
    basket = json.loads(basket_path.read_text(encoding="utf-8"))
    if basket["date"] != str(day):
        raise ValueError("Stock basket effective date does not match requested day")
    groups = basket["groups"]
    validate_basket(groups)
    official = official_quotes(day)
    scores, errors = {}, {}
    codes = sorted(code for group in groups.values() for code in group)
    # Four concurrent public chart reads. Abort queued batches on explicit rate limiting.
    with ThreadPoolExecutor(max_workers=4) as pool:
        for start in range(0, len(codes), 4):
            batch = {code: pool.submit(load_stock, code, sessions, official.get(code, ()))
                     for code in codes[start:start + 4]}
            for code, task in batch.items():
                try:
                    scores[code] = task.result()
                except requests.HTTPError as error:
                    if error.response.status_code == 429:
                        raise ValueError(f"Chart data rate-limited after {len(scores)} complete stocks") from None
                    errors[code] = f"HTTP {error.response.status_code}"
                except (ValueError, KeyError, TypeError, IndexError, requests.RequestException) as error:
                    errors[code] = type(error).__name__ + ": " + str(error)[:120]
    if errors:
        return dict(status="incomplete", date=str(day), valid=len(scores), expected=150, errors=errors)
    result = dict(status="complete", date=str(day), trading_days=list(map(str, sessions)),
                  valid=len(scores), **summarize(scores, groups),
                  basket_sources=basket["source"], historical_price_source=CHART,
                  latest_close_source=TWSE + "MI_INDEX", stock_scores=scores)
    previous_path = output / f"{sessions[-2]}.json"
    if previous_path.exists():
        previous = json.loads(previous_path.read_text(encoding="utf-8"))
        result["change"] = result["score"] - previous["score"]
    if basket_refresh_error:
        result["next_basket_refresh_error"] = basket_refresh_error
    save_json(result_path, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--output", type=Path, default=ROOT / "reports/market_heat")
    parser.add_argument("--saved-basket", action="store_true")
    args = parser.parse_args()
    now = datetime.now(TAIPEI)
    day = args.date or now.date()
    if day > now.date() or (day == now.date() and (now.hour, now.minute) < (13, 30)):
        parser.error("Wait until the Taiwan cash session has closed")
    result = calculate(day, args.output, not args.saved_basket)
    print(json.dumps({key: value for key, value in result.items() if key != "stock_scores"},
                     ensure_ascii=True, allow_nan=False))
    return 0 if result["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
