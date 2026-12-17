import csv
import datetime
import io
import json
import os
import time
from pathlib import Path
import requests
from deep_translator import GoogleTranslator

OUTPUT_PATH = Path("data/earnings.json")
API_KEY = os.getenv("ALPHAVANTAGE_API_KEY", "").strip()
TICKERS = [
    t.strip().upper()
    for t in os.getenv("TARGET_TICKERS", "AAPL,NVDA,AVGO,MSFT,COST,TSLA").split(",")
    if t.strip()
]
TARGET_QUARTER = os.getenv("TARGET_QUARTER", "").strip().upper()


def get_candidate_quarters(max_back: int = 2) -> list[str]:
    """依目前日期自動推算最近幾個可能已有逐字稿的日曆季度（例如 2026Q3、2026Q2）"""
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
    """
    透過 Alpha Vantage EARNINGS_CALENDAR 取得未來一週即將召開的財報會議。
    一次請求取得 3 個月 CSV 清單（欄位：symbol, name, reportDate, fiscalDateEnding, estimate, currency）。
    回傳 (upcoming_calls 清單或 None, 是否觸發限流)。
    """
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

    # 若觸發限流，Alpha Vantage 會回傳 JSON（Information / Note）而非 CSV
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
    watched_set = set(TICKERS)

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

    # 排序：自選追蹤股票優先、接著依日期由近到遠、再優先顯示有 EPS 預估值的公司
    rows.sort(key=lambda x: (not x["is_watched"], x["report_date"], not bool(x["estimate_eps"]), x["ticker"]))
    selected = rows[:max_items]
    print(f"[行事曆] 篩選出未來 {days_ahead} 天內共 {len(rows)} 檔，保留前 {len(selected)} 檔寫入 JSON")
    return selected, False


def _translate_chunk_googleapis(chunk: str) -> str:
    """呼叫 Google Translate 輕量端點作為主線路"""
    url = "https://translate.googleapis.com/translate_a/single"
    params = {
        "client": "gtx",
        "sl": "en",
        "tl": "zh-TW",
        "dt": "t",
        "q": chunk,
    }
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        )
    }
    resp = requests.get(url, params=params, headers=headers, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if not data or not isinstance(data[0], list):
        raise ValueError("翻譯回傳格式異常")
    return "".join(part[0] for part in data[0] if part and part[0])


def translate_free_zh_tw(english_text: str) -> str:
    """免金鑰翻譯：主線路 googleapis 輕量端點 + 指數退避重試，失敗時切回 GoogleTranslator"""
    if not english_text.strip():
        return ""

    translator = GoogleTranslator(source="en", target="zh-TW")
    chunks = []
    current = ""

    for paragraph in english_text.split("\n\n"):
        para = paragraph.strip()
        if not para:
            continue

        while len(para) > 3500:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(para[:3500])
            para = para[3500:]

        if len(current) + len(para) + 2 <= 3500:
            current = f"{current}\n\n{para}".strip()
        else:
            if current:
                chunks.append(current)
            current = para

    if current:
        chunks.append(current)

    translated_parts = []
    max_retries = 3

    for idx, chunk in enumerate(chunks, start=1):
        success = False

        # 主線路：translate.googleapis.com（含指數退避重試：2s -> 4s -> 8s）
        for attempt in range(max_retries):
            try:
                result = _translate_chunk_googleapis(chunk)
                if result:
                    translated_parts.append(result)
                    success = True
                    time.sleep(1.5)
                    break
            except Exception as exc:
                wait_sec = 2 ** (attempt + 1)
                print(f"[重試 {attempt + 1}/{max_retries}] 第 {idx}/{len(chunks)} 段主線路失敗（{wait_sec}s 後重試）: {exc}")
                time.sleep(wait_sec)

        # 備援線路：切回 deep-translator 的 GoogleTranslator
        if not success:
            try:
                result = translator.translate(chunk)
                translated_parts.append(result if result else chunk)
                print(f"[備援成功] 第 {idx}/{len(chunks)} 段改由 GoogleTranslator 完成")
                time.sleep(2.0)
            except Exception as exc:
                print(f"[警告] 第 {idx}/{len(chunks)} 段雙端點皆失敗，保留原文: {exc}")
                translated_parts.append(chunk)

    return "\n\n".join(translated_parts)


def fetch_transcript_av(ticker: str, quarter: str) -> tuple[dict | None, bool]:
    """透過 Alpha Vantage 抓取指定季度的法說會逐字稿"""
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

    print(f"[翻譯中] {ticker} {quarter}（共 {len(raw_text)} 字元）")
    zh_tw_text = translate_free_zh_tw(raw_text)

    return {
        "ticker": ticker,
        "title": f"{ticker} {quarter} Earnings Call Transcript",
        "url": f"https://www.alphavantage.co/query?function=EARNINGS_CALL_TRANSCRIPT&symbol={ticker}&quarter={quarter}",
        "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "english_text": raw_text,
        "zh_tw_text": zh_tw_text,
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
    upcoming_calls = existing.get("upcoming_calls", [])

    # 1. 更新未來一週財報行事曆（僅耗費 1 次 API 請求）
    fetched_calendar, rate_limited = fetch_upcoming_calendar_av(days_ahead=7, max_items=30)
    if fetched_calendar is not None:
        upcoming_calls = fetched_calendar
    time.sleep(1.5)

    # 2. 更新自選股最新逐字稿與繁中翻譯
    updated_count = 0
    if not rate_limited:
        candidate_quarters = get_candidate_quarters(max_back=2)
        print(f"[開始] 追蹤股票：{', '.join(TICKERS)}｜嘗試季度：{', '.join(candidate_quarters)}")

        for ticker in TICKERS:
            found = False
            for quarter in candidate_quarters:
                item, rate_limited = fetch_transcript_av(ticker, quarter)
                time.sleep(1.5)

                if rate_limited:
                    print("[中斷] 已達 Alpha Vantage API 頻率或每日上限，保留已抓到的資料。")
                    break

                if item:
                    results[ticker] = item
                    updated_count += 1
                    found = True
                    print(f"[成功] 已更新 {ticker} ({quarter})")
                    break
            else:
                if not found:
                    print(f"[略過] {ticker} 在 {candidate_quarters} 皆未取得逐字稿")
                continue

            if rate_limited:
                break

    payload = {
        "last_updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "upcoming_calls": upcoming_calls,
        "transcripts": results,
    }
    OUTPUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[完成] 已寫入 {OUTPUT_PATH}（未來一週會議 {len(upcoming_calls)} 檔｜本次更新逐字稿 {updated_count} 檔）")


if __name__ == "__main__":
    main()
