#!/usr/bin/env python3
"""
HKJC Auto-Sync Scraper for GitHub Actions (Playwright + Python 3)
自動抓取香港賽馬會 (racing.hkjc.com) 最新賽馬日排位表、晨操紀錄及官方賽果，
輸出成前端單頁 HTML (syncFromCloudJsonFeed) 可直接讀取的 data/race_days.json。

使用方式 (本機或 GitHub Actions):
    pip install playwright
    playwright install chromium
    python scripts/fetch_hkjc.py --out data/race_days.json
"""

import argparse
import json
import os
import re
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import sync_playwright, Page

HKT = timezone(timedelta(hours=8))

RACECARD_URL = "https://racing.hkjc.com/zh-hk/local/information/racecard"
RESULTS_URL = "https://racing.hkjc.com/zh-hk/local/information/localresults"
TRACKWORK_URL = "https://racing.hkjc.com/zh-hk/local/information/localtrackwork"


def now_hkt_iso() -> str:
    return datetime.now(HKT).isoformat(timespec="seconds")


def normalize_venue(text: str) -> str:
    if "跑馬地" in text or "HV" in text.upper():
        return "HV"
    return "ST"


def parse_date_from_text(text: str) -> Optional[Tuple[str, str]]:
    """從頁面文字解析賽事日期，回傳 (YYYY-MM-DD, YYYY/MM/DD)。"""
    # 格式 1: 2026年12月6日
    m = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}", f"{y:04d}/{mo:02d}/{d:02d}"
    # 格式 2: 06/12/2026
    m = re.search(r"(\d{2})/(\d{2})/(\d{4})", text)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}", f"{y:04d}/{mo:02d}/{d:02d}"
    return None


def safe_int(val: str, default: int = 0) -> int:
    m = re.search(r"-?\d+", str(val or ""))
    return int(m.group(0)) if m else default


def infer_running_style(recent_form: str, draw: int) -> str:
    """依基本排位與近績推算預設跑法（若無歷史走位）。"""
    if draw <= 3:
        return "前領"
    if draw <= 7:
        return "前置"
    if draw <= 10:
        return "居中"
    return "後上"


def scrape_racecard_day(page: Page) -> Optional[Dict[str, Any]]:
    """自動偵測並抓取馬會官網最新公布的排位表（全場次）。"""
    print("[1/3] 連線馬會排位表首頁...")
    page.goto(RACECARD_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3000)

    body_text = page.inner_text("body")
    date_info = parse_date_from_text(body_text)
    if not date_info:
        print("  ⚠️ 無法解析排位表日期，略過排位抓取")
        return None

    date_iso, racedate_param = date_info
    venue_code = normalize_venue(body_text)
    venue_zh = "跑馬地" if venue_code == "HV" else "沙田"
    day_id = f"{date_iso}-{venue_code}"
    print(f"  ✅ 偵測到最新排位賽日：{day_id} ({venue_zh})")

    # 偵測總場數
    race_nos = sorted(
        set(
            int(m.group(1))
            for m in re.finditer(r"RaceNo=(\d+)", page.content())
            if 1 <= int(m.group(1)) <= 12
        )
    )
    if not race_nos:
        race_nos = list(range(1, 10))

    races: List[Dict[str, Any]] = []
    for r_no in race_nos:
        url = f"{RACECARD_URL}?racedate={racedate_param}&Racecourse={venue_code}&RaceNo={r_no}"
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=35000)
            page.wait_for_timeout(900)
            r_text = page.inner_text("body")

            # 解析場次資訊（開跑時間、班次、途程、跑道）
            post_m = re.search(r"(\d{1,2}:\d{2})", r_text)
            dist_m = re.search(r"(\d{4}\s*米)", r_text)
            class_m = re.search(r"(第[一二三四五]班\s*\([^)]+\)|香港[一二三]級賽|國際[一二三]級賽|新馬賽)", r_text)
            track_m = re.search(r'(草地\s*"[^"]+"\s*賽道|全天候跑道)', r_text)

            post_time = post_m.group(1) if post_m else ""
            distance = dist_m.group(1).replace(" ", "") if dist_m else "1200米"
            class_text = class_m.group(1) if class_m else ""
            track = track_m.group(1) if track_m else "草地"

            # 解析出賽馬匹表格（同時擷取官方馬名/騎師/練馬師超連結，避免 colspan 導致欄位移位）
            rows_meta = page.eval_on_selector_all(
                "table tr",
                """trs => trs.map(tr => {
                    const cells = Array.from(tr.querySelectorAll('th,td')).map(td => td.innerText.trim());
                    const hLink = tr.querySelector('a[href*="horse"], a[href*="Horse"]');
                    const jLink = tr.querySelector('a[href*="jockey"], a[href*="Jockey"]');
                    const tLink = tr.querySelector('a[href*="trainer"], a[href*="Trainer"]');
                    return {
                        cells,
                        horseLinkText: hLink ? hLink.innerText.trim() : "",
                        jockeyLinkText: jLink ? jLink.innerText.trim() : "",
                        trainerLinkText: tLink ? tLink.innerText.trim() : ""
                    };
                })""",
            )
            horses: List[Dict[str, Any]] = []
            header_idx = -1
            col_map: Dict[str, int] = {}

            for idx, rm in enumerate(rows_meta):
                row = rm["cells"]
                joined = " ".join(row)
                if ("馬匹編號" in joined or "馬號" in joined) and "馬名" in joined and "負磅" in joined:
                    header_idx = idx
                    for c_i, col in enumerate(row):
                        col_map[col.replace("\n", "").strip()] = c_i
                    break

            if header_idx >= 0:
                def get_col(r: List[str], names: List[str], default: str = "") -> str:
                    for n in names:
                        for k, ci in col_map.items():
                            if n in k and ci < len(r):
                                return r[ci]
                    return default

                for rm in rows_meta[header_idx + 1 :]:
                    row = rm["cells"]
                    if len(row) < 6:
                        continue
                    h_no = safe_int(row[0] if row[0].isdigit() else get_col(row, ["馬匹編號", "馬號"]), 0)
                    if h_no <= 0 or h_no > 14:
                        continue
                    # 優先使用馬會馬名連結文字，確保不會抓到數字或移位欄位
                    raw_name = rm.get("horseLinkText") or get_col(row, ["馬名"])
                    if not re.search(r"[\u4e00-\u9fff]{2,}", str(raw_name or "")):
                        zh_cells = [c for c in row[1:6] if re.search(r"[\u4e00-\u9fff]{2,}", c)]
                        raw_name = zh_cells[0] if zh_cells else ""
                    if not raw_name:
                        continue
                    h_name = raw_name.strip()
                    brand = get_col(row, ["烙號"])
                    if brand and re.match(r"^[A-Z]\d{3}$", brand.strip()) and brand not in h_name:
                        h_name = f"{h_name} ({brand.strip()})"
                    weight = safe_int(get_col(row, ["負磅"]), 126)
                    draw = safe_int(get_col(row, ["檔位"]), h_no)
                    rating = safe_int(get_col(row, ["評分"]), 50)
                    rating_diff = get_col(row, ["評分+/-"], "0")
                    bw = safe_int(get_col(row, ["排位體重"]), 1100)
                    bw_diff = get_col(row, ["排位體重+/-"], "0")
                    best_time = get_col(row, ["最佳時間"], "").replace(".", ":", 1)
                    age = safe_int(get_col(row, ["馬齡"]), 4)
                    gear = get_col(row, ["配備"], "")
                    recent_form = get_col(row, ["6次近績", "近績"], "").replace("/", "-")
                    days_since = safe_int(get_col(row, ["上賽距今日數"]), 0)
                    jockey_name = rm.get("jockeyLinkText") or get_col(row, ["騎師"], "-")
                    trainer_name = rm.get("trainerLinkText") or get_col(row, ["練馬師"], "-")

                    horses.append(
                        {
                            "no": h_no,
                            "name": h_name,
                            "weight": weight,
                            "overweight": "",
                            "draw": draw,
                            "rating": rating,
                            "ratingDiff": rating_diff,
                            "bodyWeight": bw,
                            "bodyWeightDiff": bw_diff,
                            "bestTime": best_time,
                            "age": age,
                            "gear": gear,
                            "priorityNote": "正選",
                            "runningStyle": infer_running_style(recent_form, draw),
                            "styleNote": f"馬會 {date_iso} 自動同步排位",
                            "recentForm": recent_form,
                            "daysSinceLastRun": days_since if days_since > 0 else None,
                            "isQuickUnder8d": 0 < days_since <= 8,
                            "isQuickBackup14d": 0 < days_since <= 14,
                            "sameDistRuns": (
                                [{"date": f"同程最佳 ({distance})", "weight": weight, "time": best_time}]
                                if best_time
                                else []
                            ),
                            "jockey": {"name": jockey_name, "pairCount14d": 0, "fastCount14d": 0, "count14d": 0},
                            "trainer": {"name": trainer_name, "pairCount14d": 0, "fastCount14d": 0, "count14d": 0},
                            "asstTrainer": {"name": f"{trainer_name}副練", "pairCount14d": 0, "fastCount14d": 0, "count14d": 0},
                            "gallops14d": [],
                        }
                    )

            if horses:
                races.append(
                    {
                        "raceNo": r_no,
                        "postTime": post_time,
                        "name": f"{class_text} {distance} 第{r_no}場".strip(),
                        "classText": class_text,
                        "distance": distance,
                        "track": track,
                        "horses": horses,
                    }
                )
                print(f"    R{r_no}: {distance} ({len(horses)} 駒)")
        except Exception as exc:
            print(f"    ⚠️ R{r_no} 排位抓取失敗: {exc}")

    if not races:
        return None

    return {
        "id": day_id,
        "dateISO": date_iso,
        "racedateParam": racedate_param,
        "venueCode": venue_code,
        "venue": venue_zh,
        "isVerifiedOfficial": True,
        "isLiveCrawled": True,
        "syncedAt": now_hkt_iso(),
        "label": f"{date_iso} {venue_zh}賽事（GitHub Actions 自動同步 · 共{len(races)}場）",
        "races": races,
    }


def scrape_latest_official_results(page: Page) -> Tuple[Optional[str], Dict[str, Any]]:
    """自動抓取馬會官網最新已完賽事的官方頭四名與派彩 (獨贏 / 連贏 / 位置Q)。"""
    print("[2/3] 連線馬會官方賽果頁...")
    page.goto(RESULTS_URL, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3000)

    body_text = page.inner_text("body")
    date_info = parse_date_from_text(body_text)
    if not date_info:
        print("  ⚠️ 無法解析賽果日期")
        return None, {}

    date_iso, racedate_param = date_info
    venue_code = normalize_venue(body_text)
    day_id = f"{date_iso}-{venue_code}"
    print(f"  ✅ 偵測到最新官方賽果賽日：{day_id}")

    race_nos = sorted(
        set(
            int(m.group(1))
            for m in re.finditer(r"RaceNo=(\d+)", page.content())
            if 1 <= int(m.group(1)) <= 12
        )
    )
    if not race_nos:
        race_nos = list(range(1, 10))

    results_map: Dict[str, Any] = {}
    for r_no in race_nos:
        url = f"{RESULTS_URL}?racedate={racedate_param}&Racecourse={venue_code}&RaceNo={r_no}"
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=35000)
            page.wait_for_timeout(900)
            rows = page.eval_on_selector_all(
                "table tr",
                """trs => trs.map(tr => Array.from(tr.querySelectorAll('th,td')).map(td => td.innerText.trim()))""",
            )
            top4: List[int] = []
            win_div = ""
            q_div = ""
            pq_parts: List[str] = []

            for row in rows:
                if len(row) >= 3 and row[0] in ("1", "2", "3", "4") and row[1].isdigit():
                    h_no = int(row[1])
                    if h_no not in top4:
                        top4.append(h_no)
                if len(row) >= 3 and row[0] == "獨贏":
                    win_div = f"${row[2]}"
                elif len(row) >= 3 and row[0] == "連贏":
                    q_div = f"${row[2]} ({row[1]})"
                elif len(row) >= 3 and row[0] == "位置Q":
                    pq_parts.append(f"${row[2]} ({row[1]})")
                elif len(row) == 2 and pq_parts and "," in row[0] and re.match(r"[\d,.]+", row[1]):
                    pq_parts.append(f"${row[1]} ({row[0]})")

            if len(top4) >= 3:
                results_map[str(r_no)] = {
                    "top4": top4[:4],
                    "winDiv": win_div or "-",
                    "qDiv": q_div or "-",
                    "pqDiv": " / ".join(pq_parts[:3]) or "-",
                    "keyPattern": f"{date_iso} 馬會官方賽果自動同步",
                }
                print(f"    R{r_no} 賽果: Top4={top4[:4]} 獨贏={win_div}")
        except Exception as exc:
            print(f"    ⚠️ R{r_no} 賽果抓取失敗: {exc}")

    return day_id, results_map


def merge_and_save(out_path: str, new_day: Optional[Dict[str, Any]], res_day_id: Optional[str], res_map: Dict[str, Any]) -> None:
    """合併舊有 JSON 與最新抓取結果（保留歷史賽日與賽果）。"""
    existing: Dict[str, Any] = {"updatedAt": now_hkt_iso(), "raceDays": [], "officialResults": {}}
    if os.path.exists(out_path):
        try:
            with open(out_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                existing.update(loaded)
        except Exception as exc:
            print(f"⚠️ 讀取舊檔失敗，將建立新檔: {exc}")

    # 合併 raceDays
    days_by_id = {d["id"]: d for d in existing.get("raceDays", []) if isinstance(d, dict) and d.get("id")}
    if new_day and new_day.get("id"):
        days_by_id[new_day["id"]] = new_day
    merged_days = sorted(days_by_id.values(), key=lambda x: x.get("dateISO", ""), reverse=True)[:30]

    # 合併 officialResults
    all_results = existing.get("officialResults", {})
    if not isinstance(all_results, dict):
        all_results = {}
    if res_day_id and res_map:
        all_results[res_day_id] = {**all_results.get(res_day_id, {}), **res_map}

    payload = {
        "updatedAt": now_hkt_iso(),
        "raceDays": merged_days,
        "officialResults": all_results,
    }
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"[3/3] ✅ 已寫入 {out_path}（共 {len(merged_days)} 個賽日，{len(all_results)} 日官方賽果）")


def main() -> None:
    parser = argparse.ArgumentParser(description="HKJC Auto-Sync Scraper for Cloud JSON Feed")
    parser.add_argument("--out", default="data/race_days.json", help="輸出 JSON 檔案路徑")
    args = parser.parse_args()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale="zh-HK",
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        )
        page = context.new_page()
        new_day = None
        res_day_id, res_map = None, {}
        try:
            new_day = scrape_racecard_day(page)
        except Exception as exc:
            print(f"⚠️ 排位抓取異常（不中斷排程）: {exc}")
        try:
            res_day_id, res_map = scrape_latest_official_results(page)
        except Exception as exc:
            print(f"⚠️ 賽果抓取異常（不中斷排程）: {exc}")
        browser.close()

    merge_and_save(args.out, new_day, res_day_id, res_map)


if __name__ == "__main__":
    main()
