import datetime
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
    # 通常當季尚未結束或法說會尚未整理完，從上一季開始往前找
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


def translate_free_zh_tw(english_text: str) -> str:
    """免金鑰呼叫 Google 翻譯（自動依段落切分，避免超過單次字數上限）"""
    if not english_text.strip():
        return ""

    translator = GoogleTranslator(source="en", target="zh-TW")
    chunks = []
    current = ""

    for paragraph in english_text.split("\n\n"):
        para = paragraph.strip()
        if not para:
            continue

        while len(para) > 4000:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(para[:4000])
            para = para[4000:]

        if len(current) + len(para) + 2 <= 4000:
            current = f"{current}\n\n{para}".strip()
        else:
            if current:
                chunks.append(current)
            current = para

    if current:
        chunks.append(current)

    translated_parts = []
    for idx, chunk in enumerate(chunks, start=1):
        try:
            result = translator.translate(chunk)
            translated_parts.append(result if result else chunk)
            time.sleep(0.5)
        except Exception as exc:
            print(f"[警告] 第 {idx}/{len(chunks)} 段翻譯失敗，保留原文: {exc}")
            translated_parts.append(chunk)

    return "\n\n".join(translated_parts)


def fetch_transcript_av(ticker: str, quarter: str) -> tuple[dict | None, bool]:
    """
    透過 Alpha Vantage 抓取指定季度的法說會逐字稿。
    回傳 (資料字典或 None, 是否觸發 API 限流)。
    """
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

    # 檢查是否觸發免費方案頻率或每日額度限制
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
    candidate_quarters = get_candidate_quarters(max_back=2)
    print(f"[開始] 追蹤股票：{', '.join(TICKERS)}｜嘗試季度：{', '.join(candidate_quarters)}")

    updated_count = 0
    for ticker in TICKERS:
        found = False
        for quarter in candidate_quarters:
            item, rate_limited = fetch_transcript_av(ticker, quarter)
            time.sleep(1.5)  # 免費方案建議每次請求間隔至少 1 秒以上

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

        # 若剛剛因限流 break，外層也一併停止避免浪費請求
        if rate_limited:
            break

    payload = {
        "last_updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "transcripts": results,
    }
    OUTPUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[完成] 已寫入 {OUTPUT_PATH}（本次更新 {updated_count} 檔）")


if __name__ == "__main__":
    main()
