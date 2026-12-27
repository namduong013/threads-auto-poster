#!/usr/bin/env python3
"""
Tự động lấy bộ 5 ảnh theo ngày (vd: 24dec -> slide_01.jpg..slide_05.jpg từ nguồn OnVisa Marketing 5IMG
đã đồng bộ trên GitHub Pages namduong013/tiktok-auto-poster) và đăng dạng bài trượt nhiều ảnh (CAROUSEL)
lên Threads API lúc 11:45 sáng hàng ngày (giờ Việt Nam UTC+7).

Quy trình 3 bước chuẩn Meta Threads Graph API (CAROUSEL):
1. Tạo container con (is_carousel_item=true, media_type=IMAGE) cho từng tấm ảnh 1 -> 5.
2. Tạo container cha (media_type=CAROUSEL, children=id1,id2,..., text=caption).
3. Chờ trạng thái FINISHED và gọi threads_publish.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
LOCAL_5IMG_CSV = ROOT_DIR / "data" / "captions_5img.csv"
POSTED_5IMG_LOG = ROOT_DIR / "posted_5img_log.json"

DEFAULT_MEDIA_BASE_URL = "https://namduong013.github.io/tiktok-auto-poster/media"
DEFAULT_5IMG_SHEET_ID = "1su65BqBB7XlbbGw1c7p6oODTKqR6t6WLxYi10s8hTb4"
DEFAULT_5IMG_SHEET_GID = "0"

MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
THREADS_API_BASE = "https://graph.threads.net/v1.0"
MAX_THREADS_TEXT_LEN = 500
MAX_CAROUSEL_ITEMS = 20

# Bảng ánh xạ dự phòng cho các thư mục 14dec..21dec không ghi STT trong tên file gốc
DATE_TO_STT_5IMG: dict[str, int] = {
    "15dec": 9,
    "16dec": 10,
}


def norm(s: str) -> str:
    s = unicodedata.normalize("NFC", s).lower()
    return re.sub(r"[^\w]", "", s, flags=re.UNICODE)


def resolve_target_date() -> tuple[str, str]:
    """Trả về (iso_date, date_key), ví dụ ('2026-12-24', '24dec'). Hỗ trợ YYYY-MM-DD hoặc 24dec."""
    now_vn = datetime.now(timezone.utc) + timedelta(hours=7)
    raw = os.environ.get("TARGET_DATE", "").strip()
    if raw:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            y, m, d = map(int, raw.split("-"))
            return f"{y:04d}-{m:02d}-{d:02d}", f"{d}{MONTHS[m - 1]}"
        m_short = re.match(
            r"^(0?\d{1,2})(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)(?![a-z])",
            raw,
            re.IGNORECASE,
        )
        if m_short:
            d = int(m_short.group(1))
            mon = m_short.group(2).lower()
            m_idx = MONTHS.index(mon) + 1
            return f"{now_vn.year:04d}-{m_idx:02d}-{d:02d}", f"{d}{mon}"
        raise ValueError(f"TARGET_DATE không hợp lệ: '{raw}' (dùng YYYY-MM-DD hoặc 24dec)")

    return now_vn.strftime("%Y-%m-%d"), f"{now_vn.day}{MONTHS[now_vn.month - 1]}"


def fetch_daily_media_manifest(date_key: str) -> tuple[list[str], dict]:
    """
    Lấy danh sách URL ảnh công khai cho ngày date_key (vd: '24dec') từ meta.json trên GitHub Pages.
    Nếu không có meta.json thì dò slide_01.jpg..slide_20.jpg.
    """
    base_url = os.environ.get("MEDIA_BASE_URL", DEFAULT_MEDIA_BASE_URL).strip().rstrip("/")
    day_url = f"{base_url}/{date_key.lower()}"
    meta_url = f"{day_url}/meta.json"

    try:
        req = urllib.request.Request(meta_url, headers={"User-Agent": "threads-5img-poster/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
        slides = meta.get("slides") or []
        if slides:
            urls = [f"{day_url}/{urllib.parse.quote(item['slide'])}" for item in slides[:MAX_CAROUSEL_ITEMS]]
            return urls, meta
    except urllib.error.HTTPError as e:
        if e.code != 404:
            print(f"[WARN] Đọc {meta_url} gặp lỗi HTTP {e.code}, chuyển sang dò slide_XX.jpg.")
    except Exception as exc:
        print(f"[WARN] Không đọc được {meta_url} ({exc}), chuyển sang dò slide_XX.jpg.")

    # Dự phòng dò slide_01.jpg .. slide_10.jpg
    probed_urls: list[str] = []
    for idx in range(1, 11):
        candidate = f"{day_url}/slide_{idx:02d}.jpg"
        try:
            req = urllib.request.Request(candidate, method="HEAD", headers={"User-Agent": "threads-5img-poster/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                if 200 <= resp.status < 300:
                    probed_urls.append(candidate)
                    continue
        except Exception:
            break

    if not probed_urls:
        raise FileNotFoundError(
            f"Không tìm thấy bộ ảnh cho ngày '{date_key}' tại {day_url}/. "
            f"Hãy chạy sync_and_push.bat trong tiktok-auto-poster khi thêm thư mục ngày mới."
        )
    return probed_urls, {"date_key": date_key, "topic": "", "slides": []}


def load_5img_sheet_rows() -> tuple[list[list[str]], str]:
    sheet_id = os.environ.get("GOOGLE_SHEET_5IMG_ID", "").strip() or DEFAULT_5IMG_SHEET_ID
    gid = os.environ.get("GOOGLE_SHEET_5IMG_GID", "").strip() or DEFAULT_5IMG_SHEET_GID
    if sheet_id:
        try:
            url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"
            req = urllib.request.Request(url, headers={"User-Agent": "threads-5img-poster/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8-sig")
            parsed = list(csv.reader(io.StringIO(raw)))
            if len(parsed) > 1:
                return parsed, f"Google Sheet ({sheet_id})"
        except Exception:
            pass

    if LOCAL_5IMG_CSV.exists():
        with LOCAL_5IMG_CSV.open("r", encoding="utf-8-sig", newline="") as f:
            return list(csv.reader(f)), str(LOCAL_5IMG_CSV.name)
    return [], "meta.json only"


def extract_slide_overlay(prompt_text: str) -> str:
    m = re.search(r'Text overlay:\s*"([^"]+)"', prompt_text)
    return m.group(1).strip() if m else ""


def build_caption_for_day(date_key: str, meta: dict) -> tuple[int | None, str, str]:
    """
    Xác định STT & tạo nội dung caption tự nhiên (<= 500 ký tự) cho bài Carousel 5 ảnh.
    Trả về (stt, caption, source_label).
    """
    rows, source_label = load_5img_sheet_rows()
    header = [c.strip().lower() for c in rows[0]] if rows else []
    caption_col_idx = header.index("caption") if "caption" in header else (6 if len(header) >= 7 else -1)

    # Gom nhóm theo STT trong bảng 5IMG (mỗi STT gồm dòng đầu + 4 dòng slide tiếp theo)
    entries: dict[int, dict] = {}
    current_stt: int | None = None
    for r in rows[1:]:
        if not r:
            continue
        first = (r[0] or "").strip()
        if first.isdigit():
            current_stt = int(first)
            explicit_cap = (r[caption_col_idx] if 0 <= caption_col_idx < len(r) else "").strip()
            if not explicit_cap and len(r) > 6:
                explicit_cap = (r[6] or "").strip()
            entries[current_stt] = {
                "stt": current_stt,
                "topic": (r[1] if len(r) > 1 else "").strip(),
                "country": (r[2] if len(r) > 2 else "").strip(),
                "prompts": [(r[3] if len(r) > 3 else "").strip()],
                "explicit_caption": explicit_cap,
            }
        elif current_stt is not None:
            if len(r) > 3 and (r[3] or "").strip():
                entries[current_stt]["prompts"].append(r[3].strip())
            if not entries[current_stt]["explicit_caption"]:
                sub_cap = (r[caption_col_idx] if 0 <= caption_col_idx < len(r) else "").strip()
                if not sub_cap and len(r) > 6:
                    sub_cap = (r[6] or "").strip()
                if sub_cap:
                    entries[current_stt]["explicit_caption"] = sub_cap

    # 1. Tìm STT từ tên file gốc trong meta.json (vd: STT18_Anh_1.png -> 18)
    stt: int | None = None
    for s in meta.get("slides") or []:
        orig = s.get("original_name", "")
        m = re.search(r"stt[\s_-]*(\d+)", orig, re.IGNORECASE)
        if m:
            stt = int(m.group(1))
            break

    # 2. Bảng ánh xạ dự phòng
    if stt is None:
        stt = DATE_TO_STT_5IMG.get(date_key.lower())

    # 3. So khớp phần chủ đề trong tên thư mục (meta['topic']) với cột Topic của bảng
    raw_topic = (meta.get("topic") or "").strip()
    if stt is None and raw_topic and entries:
        t_norm = norm(raw_topic)
        if len(t_norm) >= 8:
            for k, item in entries.items():
                cand_norm = norm(item["topic"])
                if cand_norm and (cand_norm == t_norm or cand_norm.startswith(t_norm) or t_norm.startswith(cand_norm)):
                    stt = k
                    break

    if stt is not None and stt in entries:
        entry = entries[stt]
        if entry["explicit_caption"]:
            text = entry["explicit_caption"]
        else:
            title = entry["topic"] or raw_topic
            hook = extract_slide_overlay(entry["prompts"][1]) if len(entry["prompts"]) > 1 else ""
            parts = [p for p in [title, hook, "Lướt sang xem chi tiết nhé 👉"] if p]
            text = "\n\n".join(parts)
        return stt, truncate_threads_text(text), source_label

    # 4. Nếu là thư mục ngày mới chưa có trong CSV, dùng chủ đề từ tên thư mục
    if raw_topic:
        fallback_text = f"{raw_topic}\n\nLướt sang xem chi tiết nhé 👉"
        return stt, truncate_threads_text(fallback_text), "folder topic"

    return stt, "Cẩm nang xin visa tự túc — Lướt sang xem chi tiết từng bước nhé 👉", "default"


def truncate_threads_text(text: str) -> str:
    """Cắt gọn caption vượt quá giới hạn 500 ký tự của Threads API theo ranh giới đoạn/câu/từ tự nhiên."""
    text = text.strip()
    if len(text) <= MAX_THREADS_TEXT_LEN:
        return text
    limit = MAX_THREADS_TEXT_LEN - 1
    window = text[:limit]
    # Ưu tiên ngắt theo đoạn (\n\n) nếu còn đủ dài (>= 200 ký tự)
    para_cut = window.rfind("\n\n")
    if para_cut >= 200:
        return window[:para_cut].rstrip() + "…"
    # Ưu tiên ngắt theo cuối câu (tránh cắt ngay sau số thứ tự như "2.")
    for sep in (". ", "! ", "? ", "\n"):
        pos = len(window)
        while pos >= 200:
            cut = window.rfind(sep, 0, pos)
            if cut < 200:
                break
            if sep == ". " and cut > 0 and window[cut - 1].isdigit():
                pos = cut
                continue
            end_pos = cut + (1 if sep in (". ", "! ", "? ") else 0)
            return window[:end_pos].rstrip() + "…"
    # Ngắt theo khoảng trắng gần nhất để không cắt ngang giữa từ
    space_cut = window.rfind(" ")
    if space_cut >= 200:
        return window[:space_cut].rstrip() + "…"
    return window.rstrip() + "…"


def api_post(url: str, data: dict[str, str]) -> dict:
    encoded = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(url, data=encoded, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Threads API HTTP {e.code}: {body}") from e


def api_get(url: str) -> dict:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Threads API GET HTTP {e.code}: {body}") from e


def wait_container_finished(container_id: str, token: str, label: str, max_polls: int = 15) -> None:
    status_url = (
        f"{THREADS_API_BASE}/{container_id}?fields=status,error_message"
        f"&access_token={urllib.parse.quote(token)}"
    )
    for _ in range(max_polls):
        time.sleep(3)
        st = api_get(status_url)
        status = st.get("status")
        if status == "FINISHED":
            return
        if status in {"ERROR", "EXPIRED"}:
            raise RuntimeError(f"Threads xử lý {label} ({container_id}) thất bại: {st}")


def publish_carousel_to_threads(user_id: str, token: str, image_urls: list[str], text: str) -> str:
    if len(image_urls) == 1:
        # Dự phòng nếu thư mục ngày chỉ có 1 ảnh
        resp = api_post(
            f"{THREADS_API_BASE}/{user_id}/threads",
            {"media_type": "IMAGE", "image_url": image_urls[0], "text": text, "access_token": token},
        )
        cid = resp.get("id")
        if not cid:
            raise RuntimeError(f"Không nhận được creation_id: {resp}")
        wait_container_finished(cid, token, "single_image")
        pub = api_post(
            f"{THREADS_API_BASE}/{user_id}/threads_publish",
            {"creation_id": cid, "access_token": token},
        )
        return pub["id"]

    # Bước 1: Tạo container con cho từng ảnh
    child_ids: list[str] = []
    for idx, img_url in enumerate(image_urls, start=1):
        c_resp = api_post(
            f"{THREADS_API_BASE}/{user_id}/threads",
            {
                "media_type": "IMAGE",
                "image_url": img_url,
                "is_carousel_item": "true",
                "access_token": token,
            },
        )
        cid = c_resp.get("id")
        if not cid:
            raise RuntimeError(f"Không tạo được child container cho ảnh #{idx}: {c_resp}")
        print(f"  + Đã tạo child container [{idx}/{len(image_urls)}]: {cid}")
        child_ids.append(cid)

    for idx, cid in enumerate(child_ids, start=1):
        wait_container_finished(cid, token, f"slide #{idx}")

    # Bước 2: Tạo parent CAROUSEL container
    parent_resp = api_post(
        f"{THREADS_API_BASE}/{user_id}/threads",
        {
            "media_type": "CAROUSEL",
            "children": ",".join(child_ids),
            "text": text,
            "access_token": token,
        },
    )
    carousel_id = parent_resp.get("id")
    if not carousel_id:
        raise RuntimeError(f"Không nhận được carousel container id: {parent_resp}")
    print(f"  + Đã tạo CAROUSEL container: {carousel_id}, đang chờ Threads hoàn tất xử lý...")
    wait_container_finished(carousel_id, token, "CAROUSEL", max_polls=20)

    # Bước 3: Publish (kèm retry ngắn nếu Meta vừa chuyển sang FINISHED nhưng cần vài giây đồng bộ)
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            pub_resp = api_post(
                f"{THREADS_API_BASE}/{user_id}/threads_publish",
                {
                    "creation_id": carousel_id,
                    "access_token": token,
                },
            )
            post_id = pub_resp.get("id")
            if not post_id:
                raise RuntimeError(f"Không nhận được post_id khi publish carousel: {pub_resp}")
            return post_id
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                print(f"  [RETRY] Chờ thêm 5s trước khi thử publish lại ({exc})...")
                time.sleep(5)
    raise RuntimeError(f"Publish CAROUSEL thất bại sau 3 lần thử: {last_err}")


def load_posted_log() -> dict:
    if POSTED_5IMG_LOG.exists():
        return json.loads(POSTED_5IMG_LOG.read_text(encoding="utf-8"))
    return {"posted": {}}


def save_posted_log(log: dict) -> None:
    POSTED_5IMG_LOG.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    iso_date, date_key = resolve_target_date()
    dry_run = os.environ.get("DRY_RUN", "false").strip().lower() in {"1", "true", "yes"}
    force_repost = os.environ.get("FORCE_REPOST", "false").strip().lower() in {"1", "true", "yes"}

    print(f"=== Threads 5-Image Carousel Poster | Ngày VN: {iso_date} ({date_key.upper()}) | dry_run={dry_run} ===")

    log = load_posted_log()
    if not dry_run and not force_repost and iso_date in log.get("posted", {}):
        print(f"[SKIP] Bộ 5 ảnh ngày {iso_date} ({date_key}) đã được đăng lên Threads: {log['posted'][iso_date]}")
        return 0

    image_urls, meta = fetch_daily_media_manifest(date_key)
    stt, caption, cap_source = build_caption_for_day(date_key, meta)

    print(f"Nguồn caption : {cap_source} (STT={stt})")
    print(f"Số lượng ảnh  : {len(image_urls)} ảnh")
    for i, u in enumerate(image_urls, start=1):
        print(f"  [{i:02d}] {u}")
    print(f"Caption ({len(caption)} ký tự):\n---\n{caption}\n---")

    user_id = os.environ.get("THREADS_USER_ID", "").strip()
    token = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()

    if dry_run:
        print(f"Kiểm tra Secrets: THREADS_USER_ID={'OK' if user_id else 'MISSING'}, THREADS_ACCESS_TOKEN={'OK' if token else 'MISSING'}")
        print("[DRY RUN] Tải manifest 5 ảnh & ghép caption thành công! Không gọi Threads API.")
        return 0

    if not user_id or not token:
        raise EnvironmentError("Thiếu GitHub Secret THREADS_USER_ID hoặc THREADS_ACCESS_TOKEN.")

    post_id = publish_carousel_to_threads(user_id, token, image_urls, caption)
    print(f"[OK] Đã đăng Carousel {len(image_urls)} ảnh lên Threads thành công! post_id={post_id}")

    log.setdefault("posted", {})[iso_date] = {
        "date_key": date_key,
        "stt": stt,
        "image_count": len(image_urls),
        "images": image_urls,
        "caption": caption,
        "threads_post_id": post_id,
        "posted_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    save_posted_log(log)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
