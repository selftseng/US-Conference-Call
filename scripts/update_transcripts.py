import datetime
import json
import os
import subprocess
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox
from deep_translator import GoogleTranslator
from playwright.sync_api import sync_playwright

OUTPUT_PATH = Path("data/earnings.json")
TICKERS = [
    t.strip().upper()
    for t in os.getenv("TARGET_TICKERS", "AAPL,NVDA,AVGO,MSFT,COST,TSLA").split(",")
    if t.strip()
]


def prompt_credentials() -> tuple[str, str]:
    """跳出本機視窗手動輸入 Seeking Alpha 帳號與密碼（不寫入硬碟）"""
    creds = {"email": "", "password": ""}

    root = tk.Tk()
    root.title("Seeking Alpha 登入")
    root.geometry("360x210")
    root.resizable(False, False)
    root.attributes("-topmost", True)

    tk.Label(root, text="請輸入 Seeking Alpha 帳號密碼（僅供本次登入）", font=("Microsoft JhengHei", 10)).pack(pady=(14, 8))

    frame = tk.Frame(root)
    frame.pack(padx=24, fill="x")

    tk.Label(frame, text="帳號 (Email)：", anchor="w").pack(fill="x")
    email_entry = tk.Entry(frame)
    email_entry.pack(fill="x", pady=(2, 8))
    email_entry.focus_set()

    tk.Label(frame, text="密碼 (Password)：", anchor="w").pack(fill="x")
    password_entry = tk.Entry(frame, show="•")
    password_entry.pack(fill="x", pady=(2, 10))

    def on_submit(event=None):
        email = email_entry.get().strip()
        password = password_entry.get()
        if not email or not password:
            messagebox.showwarning("提醒", "請完整輸入帳號與密碼", parent=root)
            return
        creds["email"] = email
        creds["password"] = password
        root.destroy()

    def on_cancel():
        root.destroy()

    btn_frame = tk.Frame(root)
    btn_frame.pack(pady=4)
    tk.Button(btn_frame, text="開始登入並抓取", width=15, command=on_submit).pack(side="left", padx=6)
    tk.Button(btn_frame, text="取消", width=8, command=on_cancel).pack(side="left", padx=6)

    root.bind("<Return>", on_submit)
    root.protocol("WM_DELETE_WINDOW", on_cancel)
    root.mainloop()

    return creds["email"], creds["password"]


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


def fetch_transcript_from_sa(page, ticker: str) -> dict | None:
    """抓取最新一篇逐字稿並翻譯成繁體中文"""
    try:
        target_url = f"https://seekingalpha.com/symbol/{ticker}/earnings/transcripts"
        page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3500)

        if "Access to this page has been denied" in page.content():
            print(f"[跳過] {ticker} 觸發防爬蟲驗證，請確認瀏覽器畫面是否需要手動通過驗證")
            return None

        first_link = page.locator("a[data-test-id='post-list-item-title']").first
        if first_link.count() == 0:
            print(f"[跳過] {ticker} 找不到逐字稿連結")
            return None

        title = first_link.inner_text().strip()
        href = first_link.get_attribute("href")
        full_url = f"https://seekingalpha.com{href}" if href and href.startswith("/") else href

        page.goto(full_url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3000)

        paragraphs = page.locator("div[data-test-id='content-container'] p").all_inner_texts()
        raw_text = "\n\n".join(p.strip() for p in paragraphs if p.strip())
        if not raw_text:
            print(f"[跳過] {ticker} 內文為空，可能尚未登入成功或需付費權限")
            return None

        print(f"[翻譯中] {ticker}：{title}（共 {len(raw_text)} 字元）")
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


def git_push_updates(file_path: Path) -> None:
    """自動將更新後的 data/earnings.json 提交並推送到 GitHub"""
    try:
        subprocess.run(["git", "add", str(file_path)], check=True)
        diff_check = subprocess.run(["git", "diff", "--cached", "--quiet"])
        if diff_check.returncode == 0:
            print("[Git] data/earnings.json 內容無變動，略過 commit 與 push。")
            return

        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        commit_msg = f"chore: update earnings transcripts ({now_str})"
        subprocess.run(["git", "commit", "-m", commit_msg], check=True)
        subprocess.run(["git", "push"], check=True)
        print("[Git] 已成功推送更新至 GitHub！")
    except subprocess.CalledProcessError as exc:
        print(f"[Git 錯誤] 自動推送失敗（請確認本機已設定 Git 登入憑證）: {exc}")


def main():
    email, password = prompt_credentials()
    if not email or not password:
        print("[取消] 未輸入帳號密碼，已結束程式。")
        return

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    existing = {}
    if OUTPUT_PATH.exists():
        try:
            existing = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    results = existing.get("transcripts", {})
    updated_count = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(viewport={"width": 1280, "height": 860})
        page = context.new_page()

        try:
            page.goto("https://seekingalpha.com/login", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2000)

            try:
                # 嘗試自動填入剛剛在彈窗輸入的帳號與密碼
                page.fill("input[type='email'], input[name='email']", email, timeout=8000)
                page.fill("input[type='password'], input[name='password']", password, timeout=8000)
                page.click("button[type='submit']", timeout=8000)
                print("[登入中] 已自動填入帳號密碼，請確認瀏覽器是否需要通過驗證...")
            except Exception:
                print("[提示] 找不到自動填入欄位，請直接在開啟的瀏覽器中完成登入。")
            finally:
                # 立即清除記憶體中的帳號密碼變數
                email = ""
                password = ""

            input("確認已在瀏覽器成功登入 Seeking Alpha 後，請回到此終端機按下 Enter 開始抓取...")

            for ticker in TICKERS:
                print(f"\n[抓取中] 正在處理 {ticker} ...")
                item = fetch_transcript_from_sa(page, ticker)
                if item:
                    results[ticker] = item
                    updated_count += 1
                    print(f"[成功] 已更新 {ticker}")
        finally:
            context.clear_cookies()
            browser.close()
            print("\n[安全] 已清除瀏覽器 Cookies 並關閉視窗。")

    payload = {
        "last_updated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "transcripts": results,
    }
    OUTPUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[完成] 已寫入 {OUTPUT_PATH}（本次更新 {updated_count} 檔）")

    if updated_count > 0:
        git_push_updates(OUTPUT_PATH)


if __name__ == "__main__":
    main()
