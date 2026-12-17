import json
import os
import datetime
from pathlib import Path
import requests
from playwright.sync_api import sync_playwright

OUTPUT_PATH = Path("data/earnings.json")
SA_EMAIL = os.getenv("SA_EMAIL", "")
SA_PASSWORD = os.getenv("SA_PASSWORD", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
TICKERS = [t.strip().upper() for t in os.getenv("TARGET_TICKERS", "AAPL,NVDA").split(",") if t.strip()]


def translate_to_zh_tw(english_text: str) -> str:
    """透過 Gemini API 將英文逐字稿段落翻譯為繁體中文（財經語境）"""
    if not GEMINI_API_KEY or not english_text.strip():
        return ""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
    prompt = (
        "請將以下美股財報電話會議英文逐字稿翻譯成流暢的繁體中文（台灣財經用語），"
        "保留發言人姓名與專有名詞（如 EPS、EBITDA、Guidance），不要加入額外說明：\n\n"
        f"{english_text[:12000]}"
    )
    try:
        resp = requests.post(
            url,
            json={"contents": [{"parts": [{"text": prompt}]}]},
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()
        return data["candidates"][0]["content"]["parts"][0]["text"]
    except Exception as exc:
        print(f"[警告] 翻譯失敗: {exc}")
        return ""


def fetch_transcript_from_sa(page, ticker: str) -> dict | None:
    """示範使用 Playwright 導航至 Seeking Alpha 逐字稿頁面"""
    try:
        target_url = f"https://seekingalpha.com/symbol/{ticker}/earnings/transcripts"
        page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3000)

        # 若遭遇機器人驗證頁面則跳過，避免中斷流程
        if "Access to this page has been denied" in page.content():
            print(f"[跳過] {ticker} 觸發 Seeking Alpha 防爬蟲驗證")
            return None

        # 抓取最新一篇逐字稿連結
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

        return {
            "ticker": ticker,
            "title": title,
            "url": full_url,
            "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "english_text": raw_text,
            "zh_tw_text": translate_to_zh_tw(raw_text),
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
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
            )
            page = context.new_page()

            try:
                # 前往登入頁面（不記錄憑證於硬碟或 log）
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
                # 嘗試清除瀏覽器狀態並關閉（等同登出並清除紀錄）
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
