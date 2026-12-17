import datetime
import json
import os
import time
from pathlib import Path
from deep_translator import GoogleTranslator
from playwright.sync_api import sync_playwright

OUTPUT_PATH = Path("data/earnings.json")
SA_EMAIL = os.getenv("SA_EMAIL", "")
SA_PASSWORD = os.getenv("SA_PASSWORD", "")
TICKERS = [
    t.strip().upper()
    for t in os.getenv("TARGET_TICKERS", "AAPL,NVDA,AVGO,MSFT,COST,TSLA").split(",")
    if t.strip()
]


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

        # 單段若超過 4000 字元，強制切段避免觸發限制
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
            time.sleep(0.5)  # 適度停頓，降低觸發頻率限制的機率
        except Exception as exc:
            print(f"[警告] 第 {idx}/{len(chunks)} 段翻譯失敗，保留原文: {exc}")
            translated_parts.append(chunk)

    return "\n\n".join(translated_parts)


def fetch_transcript_from_sa(page, ticker: str) -> dict | None:
    """使用 Playwright 導航至 Seeking Alpha 抓取最新一篇逐字稿並翻譯"""
    try:
        target_url = f"https://seekingalpha.com/symbol/{ticker}/earnings/transcripts"
        page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3000)

        if "Access to this page has been denied" in page.content():
            print(f"[跳過] {ticker} 觸發 Seeking Alpha 防爬蟲驗證")
            return None

        first_link = page.locator("a[data-test-id='post-list-item-title']").first
        if first_link.count() == 0:
            print(f"[跳過] {ticker} 找不到逐字稿連結")
            return None

        title = first_link.inner_text().strip()
        href = first_link.get_attribute("href")
        full_url = f"https://seekingalpha.com{href}" if href and href.startswith("/") else href

        page.goto(full_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2500)

        paragraphs = page.locator("div[data-test-id='content-container'] p").all_inner_texts()
        raw_text = "\n\n".join(p.strip() for p in paragraphs if p.strip())
        if not raw_text:
            return None

        print(f"[翻譯中] 開始翻譯 {ticker}：{title}（共 {len(raw_text)} 字元）")
        zh_tw_text = translate_free_zh_tw(raw_text)

        return {
            "ticker": ticker,
            "title": title,
            "url": full_url,
            "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "english_text": raw_text,
            "zh_tw_text": zh_tw_text,
        }
    except Exception as exc:
        print(f"[錯誤] 抓取 {ticker} 失敗: {exc}")
        return None


def main():
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    existing = {}
    if OUTPUT_PATH.exists():
        try:
            existing = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    results = existing.get("transcripts", {})

    if SA_EMAIL and SA_PASSWORD:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
                )
            )
            page = context.new_page()

            try:
                # 登入僅在記憶體中執行，不寫入硬碟或 log
                page.goto("https://seekingalpha.com/login", wait_until="domcontentloaded", timeout=30000)
                page.fill("input[type='email']", SA_EMAIL)
                page.fill("input[type='password']", SA_PASSWORD)
                page.click("button[type='submit']")
                page.wait_for_timeout(5000)

                for ticker in TICKERS:
                    item = fetch_transcript_from_sa(page, ticker)
                    if item:
                        results[ticker] = item
                        print(f"[成功] 已更新 {ticker}")
            finally:
                # 清除 Cookies 並關閉瀏覽器（等同登出並消除紀錄）
                context.clear_cookies()
                browser.close()
    else:
        print("[提示] 未設定 SA_EMAIL / SA_PASSWORD，跳過登入抓取步驟。")

    payload = {
        "last_updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "transcripts": results,
    }
    OUTPUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[完成] 已寫入 {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
