import csv
import datetime
import io
import json
import os
import time
from pathlib import Path
import requests

OUTPUT_PATH = Path("data/earnings.json")
API_KEY = os.getenv("ALPHAVANTAGE_API_KEY", "").strip()

DEFAULT_WATCHLIST = "AAPL,NVDA,AVGO,MSFT,COST,TSLA,GOOGL,AMZN,META,ORCL,CRWV,PLTR,CRWD,PANW,VRT"
WATCHLIST_TICKERS = [
    t.strip().upper()
    for t in os.getenv("WATCHLIST_TICKERS", DEFAULT_WATCHLIST).split(",")
    if t.strip()
]

# 若手動執行時有填 target_tickers，僅抓取指定的代號；否則跑固定名單
MANUAL_TICKERS = [
    t.strip().upper()
    for t in os.getenv("TARGET_TICKERS", "").split(",")
    if t.strip()
]
TICKERS_TO_FETCH = MANUAL_TICKERS if MANUAL_TICKERS else WATCHLIST_TICKERS
TARGET_QUARTER = os.getenv("TARGET_QUARTER", "").strip().upper()
SKIP_IF_FETCHED_DAYS = 7


def get_candidate_quarters(max_back: int = 2) -> list[str]:
    """依目前日期自動推算最近幾個可能已有逐字稿的日曆季度"""
    if TARGET_QUARTER:
        return [TARGET_QUARTER]

    now = datetime.datetime.now(datetime.timezone.utc)
    year = now.year
    current_q = (now.month - 1) // 3 + 1

    quarters = []
    y, q = year, current_q - 1
    if q == 0:
        y -= 1
        q = 4

    for _ in range(max_back):
        quarters.append(f"{y}Q{q}")
        q -= 1
        if q == 0:
            y -= 1
            q = 4
    return quarters


def fetch_upcoming_calendar_av(days_ahead: int = 7, max_items: int = 30) -> tuple[list[dict] | None, bool]:
    """透過 Alpha Vantage EARNINGS_CALENDAR 取得未來一週即將召開的財報會議"""
    url = "https://www.alphavantage.co/query"
    params = {
        "function": "EARNINGS_CALENDAR",
        "horizon": "3month",
        "apikey": API_KEY,
    }

    try:
        resp = requests.get(url, params=params, timeout=30)
        resp.raise_for_status()
        text = resp.text.strip()
    except Exception as exc:
        print(f"[錯誤] 呼叫 EARNINGS_CALENDAR 失敗: {exc}")
        return None, False

    if text.startswith("{"):
        try:
            data = json.loads(text)
            msg = data.get("Information") or data.get("Note") or text[:200]
            print(f"[限流] EARNINGS_CALENDAR 回應訊息：{msg}")
            return None, True
        except Exception:
            print(f"[警告] EARNINGS_CALENDAR 回傳非 CSV 格式：{text[:200]}")
            return None, False

    today = datetime.datetime.now(datetime.timezone.utc).date()
    end_date = today + datetime.timedelta(days=days_ahead)
    watched_set = set(WATCHLIST_TICKERS)

    rows = []
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        symbol = (row.get("symbol") or "").strip().upper()
        report_date_str = (row.get("reportDate") or "").strip()
        if not symbol or not report_date_str:
            continue

        try:
            report_date = datetime.date.fromisoformat(report_date_str)
        except ValueError:
            continue

        if today <= report_date <= end_date:
            estimate = (row.get("estimate") or "").strip()
            currency = (row.get("currency") or "USD").strip()
            fiscal_end = (row.get("fiscalDateEnding") or "").strip()
            rows.append({
                "ticker": symbol,
                "company": (row.get("name") or symbol).strip(),
                "report_date": report_date_str,
                "fiscal_date_ending": fiscal_end,
                "estimate_eps": estimate,
                "currency": currency,
                "is_watched": symbol in watched_set,
            })

    rows.sort(key=lambda x: (not x["is_watched"], x["report_date"], not bool(x["estimate_eps"]), x["ticker"]))
    selected = rows[:max_items]
    print(f"[行事曆] 未來 {days_ahead} 天內共 {len(rows)} 檔，保留前 {len(selected)} 檔寫入 upcoming_calls")
    return selected, False


def update_past_calls_history(
    existing_past: list[dict],
    previous_upcoming: list[dict],
    days_back: int = 14,
    max_items: int = 40,
) -> list[dict]:
    """將已過期的 upcoming_calls 自動歸檔至過去兩週的 past_calls（與固定下載名單分開）"""
    today = datetime.datetime.now(datetime.timezone.utc).date()
    cutoff = today - datetime.timedelta(days=days_back)
    watched_set = set(WATCHLIST_TICKERS)

    merged: dict[tuple[str, str], dict] = {}
    for item in (existing_past or []) + (previous_upcoming or []):
        ticker = (item.get("ticker") or "").strip().upper()
        report_date_str = (item.get("report_date") or "").strip()
        if not ticker or not report_date_str:
            continue
        try:
            report_date = datetime.date.fromisoformat(report_date_str)
        except ValueError:
            continue

        if cutoff <= report_date < today:
            key = (ticker, report_date_str)
            merged[key] = {
                "ticker": ticker,
                "company": (item.get("company") or ticker).strip(),
                "report_date": report_date_str,
                "fiscal_date_ending": (item.get("fiscal_date_ending") or "").strip(),
                "estimate_eps": (item.get("estimate_eps") or "").strip(),
                "currency": (item.get("currency") or "USD").strip(),
                "is_watched": ticker in watched_set,
            }

    result = list(merged.values())
    result.sort(key=lambda x: (x["report_date"], not x["is_watched"], x["ticker"]), reverse=False)
    # 依日期由近到遠排序，同日則自選追蹤優先
    result.sort(key=lambda x: (x["report_date"], x["is_watched"]), reverse=True)
    return result[:max_items]


def should_skip_recently_fetched(existing_item: dict | None) -> bool:
    """避免每日排程重複消耗 API 額度：若近期已抓取且非手動指定季度則跳過"""
    if TARGET_QUARTER or MANUAL_TICKERS or not existing_item:
        return False
    fetched_at = existing_item.get("fetched_at")
    if not fetched_at:
        return False
    try:
        dt = datetime.datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
        age_days = (datetime.datetime.now(datetime.timezone.utc) - dt).days
        return age_days < SKIP_IF_FETCHED_DAYS
    except Exception:
        return False


def fetch_transcript_av(ticker: str, quarter: str) -> tuple[dict | None, bool]:
    """透過 Alpha Vantage 抓取指定季度的法說會英文原文逐字稿"""
    url = "https://www.alphavantage.co/query"
    params = {
        "function": "EARNINGS_CALL_TRANSCRIPT",
        "symbol": ticker,
        "quarter": quarter,
        "apikey": API_KEY,
    }

    try:
        resp = requests.get(url, params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        print(f"[錯誤] 呼叫 Alpha Vantage 失敗 ({ticker} {quarter}): {exc}")
        return None, False

    if "Information" in data or "Note" in data:
        msg = data.get("Information") or data.get("Note")
        print(f"[限流] Alpha Vantage 回應訊息：{msg}")
        return None, True

    segments = data.get("transcript", [])
    if not segments:
        print(f"[略過] {ticker} {quarter} 尚無逐字稿資料")
        return None, False

    formatted_lines = []
    for seg in segments:
        speaker = (seg.get("speaker") or "Speaker").strip()
        role = (seg.get("title") or "").strip()
        content = (seg.get("content") or "").strip()
        if not content:
            continue
        header = f"{speaker} ({role}):" if role else f"{speaker}:"
        formatted_lines.append(f"{header}\n{content}")

    raw_text = "\n\n".join(formatted_lines)
    if not raw_text:
        return None, False

    return {
        "ticker": ticker,
        "title": f"{ticker} {quarter} Earnings Call Transcript",
        "url": f"https://www.alphavantage.co/query?function=EARNINGS_CALL_TRANSCRIPT&symbol={ticker}&quarter={quarter}",
        "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "english_text": raw_text,
    }, False


def main():
    if not API_KEY:
        print("[錯誤] 找不到環境變數 ALPHAVANTAGE_API_KEY，請確認 GitHub Secrets 設定。")
        raise SystemExit(1)

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    existing = {}
    if OUTPUT_PATH.exists():
        try:
            existing = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    results = existing.get("transcripts", {})
    prev_upcoming = existing.get("upcoming_calls", [])
    prev_past = existing.get("past_calls", [])

    # 1. 將已過期的 upcoming_calls 歸檔至過去兩週 past_calls
    past_calls = update_past_calls_history(prev_past, prev_upcoming, days_back=14, max_items=40)

    # 2. 更新未來一週 upcoming_calls（僅耗費 1 次 API 請求）
    upcoming_calls = prev_upcoming
    fetched_calendar, rate_limited = fetch_upcoming_calendar_av(days_ahead=7, max_items=30)
    if fetched_calendar is not None:
        upcoming_calls = fetched_calendar
    time.sleep(1.5)

    # 3. 更新固定名單逐字稿（與過去兩週行事曆分開）
    updated_count = 0
    if not rate_limited:
        candidate_quarters = get_candidate_quarters(max_back=2)
        print(f"[開始] 固定下載名單：{', '.join(TICKERS_TO_FETCH)}｜嘗試季度：{', '.join(candidate_quarters)}")

        for ticker in TICKERS_TO_FETCH:
            if should_skip_recently_fetched(results.get(ticker)):
                print(f"[省額度略過] {ticker} 近 {SKIP_IF_FETCHED_DAYS} 天內已更新")
                continue

            for quarter in candidate_quarters:
                item, rate_limited = fetch_transcript_av(ticker, quarter)
                time.sleep(1.5)

                if rate_limited:
                    print("[中斷] 已達 Alpha Vantage API 頻率或每日上限，保留已抓到的資料。")
                    break

                if item:
                    results[ticker] = item
                    updated_count += 1
                    print(f"[成功] 已更新 {ticker} ({quarter})，共 {len(item['english_text'])} 字元")
                    break

            if rate_limited:
                break

    payload = {
        "last_updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "watchlist_tickers": WATCHLIST_TICKERS,
        "past_calls": past_calls,
        "upcoming_calls": upcoming_calls,
        "transcripts": results,
    }
    OUTPUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[完成] 已寫入 {OUTPUT_PATH}（過去兩週 {len(past_calls)} 檔｜未來一週 {len(upcoming_calls)} 檔｜本次更新逐字稿 {updated_count} 檔）"
    )


if __name__ == "__main__":
    main()
