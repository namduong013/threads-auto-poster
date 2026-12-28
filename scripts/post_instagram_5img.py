#!/usr/bin/env python3
"""
Tự động lấy bộ 5 ảnh theo ngày (vd: 28dec -> slide_01.jpg..slide_05.jpg từ nguồn OnVisa Marketing 5IMG
trên GitHub Pages namduong013/tiktok-auto-poster) và đăng dạng Carousel lên Instagram Graph API lúc 07:30 sáng VN.

Khác với Threads:
- Instagram hỗ trợ caption tối đa 2.200 ký tự -> giữ NGUYÊN VĂN đầy đủ caption ở cột G (captions_5img.csv / Google Sheet).
- Tự động kiểm tra định dạng JPEG và tỉ lệ khung hình (4:5 = 0.8 đến 1.91:1); nếu ảnh lệch dù chỉ 1px
  (vd: 895x1120 = 0.7991), có chế độ --prepare-cache để pad nền trắng chuẩn 4:5 vào ig_cache/5img/<date>/ trước khi push.
- Hỗ trợ cả token Instagram Login (IGAA... -> graph.instagram.com/v22.0) lẫn Facebook Login (EAA... -> graph.facebook.com/v22.0).
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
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
POSTED_IG_5IMG_LOG = ROOT_DIR / "posted_ig_5img_log.json"
IG_CACHE_DIR = ROOT_DIR / "ig_cache" / "5img"

DEFAULT_MEDIA_BASE_URL = "https://namduong013.github.io/tiktok-auto-poster/media"
DEFAULT_5IMG_SHEET_ID = "1su65BqBB7XlbbGw1c7p6oODTKqR6t6WLxYi10s8hTb4"
DEFAULT_5IMG_SHEET_GID = "0"

MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
MAX_IG_CAPTION_LEN = 2200
MAX_CAROUSEL_ITEMS = 10
MIN_RATIO = 0.8    # 4:5 portrait
MAX_RATIO = 1.91   # landscape

DATE_TO_STT_5IMG: dict[str, int] = {
    "15dec": 9,
    "16dec": 10,
}


def norm(s: str) -> str:
    s = unicodedata.normalize("NFC", s).lower()
    return re.sub(r"[^\w]", "", s, flags=re.UNICODE)


def get_ig_api_base(token: str) -> str:
    override = os.environ.get("IG_API_BASE", "").strip().rstrip("/")
    if override:
        return override
    if token.startswith("IG"):
        return "https://graph.instagram.com/v22.0"
    return "https://graph.facebook.com/v22.0"


def resolve_target_date() -> tuple[str, str]:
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
        raise ValueError(f"TARGET_DATE không hợp lệ: '{raw}' (dùng YYYY-MM-DD hoặc 28dec)")
    return now_vn.strftime("%Y-%m-%d"), f"{now_vn.day}{MONTHS[now_vn.month - 1]}"


def fetch_daily_media_manifest(date_key: str) -> tuple[list[str], dict]:
    base_url = os.environ.get("MEDIA_BASE_URL", DEFAULT_MEDIA_BASE_URL).strip().rstrip("/")
    day_url = f"{base_url}/{date_key.lower()}"
    meta_url = f"{day_url}/meta.json"

    try:
        req = urllib.request.Request(meta_url, headers={"User-Agent": "instagram-5img-poster/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
        slides = meta.get("slides") or []
        if slides:
            urls = [f"{day_url}/{urllib.parse.quote(item['slide'])}" for item in slides[:MAX_CAROUSEL_ITEMS]]
            return urls, meta
    except Exception as exc:
        print(f"[WARN] Không đọc được {meta_url} ({exc}), chuyển sang dò slide_XX.jpg.")

    probed_urls: list[str] = []
    for idx in range(1, MAX_CAROUSEL_ITEMS + 1):
        candidate = f"{day_url}/slide_{idx:02d}.jpg"
        try:
            req = urllib.request.Request(candidate, method="HEAD", headers={"User-Agent": "instagram-5img-poster/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                if 200 <= resp.status < 300:
                    probed_urls.append(candidate)
                    continue
        except Exception:
            break

    if not probed_urls:
        raise FileNotFoundError(f"Không tìm thấy bộ ảnh cho ngày '{date_key}' tại {day_url}/.")
    return probed_urls, {"date_key": date_key, "topic": "", "slides": []}


def pad_to_ig_jpeg(raw_bytes: bytes, dst: Path, quality: int = 92) -> tuple[bool, tuple[int, int], tuple[int, int]]:
    """
    Chuyển sang RGB JPEG và pad nền trắng tối thiểu nếu tỉ lệ ngoài [0.8, 1.91].
    Trả về (modified, old_size, new_size).
    """
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(raw_bytes)) as im:
        im = ImageOps.exif_transpose(im)
        orig_fmt = (im.format or "").upper()
        old_size = im.size
        needs_convert = orig_fmt != "JPEG" or im.mode != "RGB"

        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            bg = Image.new("RGB", im.size, (255, 255, 255))
            rgba = im.convert("RGBA")
            bg.paste(rgba, mask=rgba.split()[3])
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")

        w, h = im.size
        ratio = w / float(h)
        new_w, new_h = w, h
        if ratio < MIN_RATIO:
            new_w = math.ceil(h * MIN_RATIO)
        elif ratio > MAX_RATIO:
            new_h = math.ceil(w / MAX_RATIO)

        needs_pad = (new_w, new_h) != (w, h)
        if needs_pad:
            canvas = Image.new("RGB", (new_w, new_h), (255, 255, 255))
            canvas.paste(im, ((new_w - w) // 2, (new_h - h) // 2))
            im = canvas

        dst.parent.mkdir(parents=True, exist_ok=True)
        im.save(dst, format="JPEG", quality=quality, optimize=True)
        return (needs_convert or needs_pad), old_size, im.size


def prepare_cache_if_needed(date_key: str, image_urls: list[str]) -> list[str]:
    """
    Kiểm tra 5 ảnh gốc; nếu ảnh nào lệch tỉ lệ IG (< 0.8 hoặc > 1.91) hoặc không phải JPEG
    thì pad nền trắng chuẩn 4:5 lưu vào ig_cache/5img/<date_key>/slide_XX.jpg và trả về URL mới trên repo.
    """
    repo = os.environ.get("GITHUB_REPOSITORY", "namduong013/threads-auto-poster").strip()
    ref = os.environ.get("GITHUB_REF_NAME", "main").strip() or "main"
    final_urls: list[str] = []
    cached_count = 0

    for idx, src_url in enumerate(image_urls, start=1):
        req = urllib.request.Request(src_url, headers={"User-Agent": "instagram-5img-poster/1.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read()

        dst = IG_CACHE_DIR / date_key.lower() / f"slide_{idx:02d}.jpg"
        modified, old_sz, new_sz = pad_to_ig_jpeg(raw, dst)
        if modified:
            cached_count += 1
            raw_url = f"https://raw.githubusercontent.com/{repo}/{ref}/ig_cache/5img/{date_key.lower()}/slide_{idx:02d}.jpg"
            print(f"  [PAD] slide_{idx:02d}: {old_sz} -> {new_sz} (ratio={new_sz[0]/new_sz[1]:.3f}) => {raw_url}")
            final_urls.append(raw_url)
        else:
            if dst.exists():
                dst.unlink()
            final_urls.append(src_url)

    if cached_count == 0:
        day_cache = IG_CACHE_DIR / date_key.lower()
        if day_cache.exists() and not any(day_cache.iterdir()):
            day_cache.rmdir()
    return final_urls


def resolve_urls_from_cache(date_key: str, source_urls: list[str]) -> list[str]:
    repo = os.environ.get("GITHUB_REPOSITORY", "namduong013/threads-auto-poster").strip()
    ref = os.environ.get("GITHUB_REF_NAME", "main").strip() or "main"
    resolved: list[str] = []
    for idx, src_url in enumerate(source_urls, start=1):
        local_cached = IG_CACHE_DIR / date_key.lower() / f"slide_{idx:02d}.jpg"
        if local_cached.exists():
            resolved.append(
                f"https://raw.githubusercontent.com/{repo}/{ref}/ig_cache/5img/{date_key.lower()}/slide_{idx:02d}.jpg"
            )
        else:
            resolved.append(src_url)
    return resolved


def load_5img_sheet_rows() -> tuple[list[list[str]], str]:
    sheet_id = os.environ.get("GOOGLE_SHEET_5IMG_ID", "").strip() or DEFAULT_5IMG_SHEET_ID
    gid = os.environ.get("GOOGLE_SHEET_5IMG_GID", "").strip() or DEFAULT_5IMG_SHEET_GID
    if sheet_id:
        try:
            url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"
            req = urllib.request.Request(url, headers={"User-Agent": "instagram-5img-poster/1.0"})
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


def truncate_ig_caption(text: str) -> str:
    text = text.strip()
    if len(text) <= MAX_IG_CAPTION_LEN:
        return text
    window = text[: MAX_IG_CAPTION_LEN - 1]
    cut = window.rfind("\n\n")
    if cut >= 1500:
        return window[:cut].rstrip() + "…"
    space = window.rfind(" ")
    return (window[:space] if space >= 1500 else window).rstrip() + "…"


def build_caption_for_day(date_key: str, meta: dict) -> tuple[int | None, str, str]:
    """Lấy NGUYÊN VĂN đầy đủ caption cột G (tối đa 2.200 ký tự) khi có; nếu trống (STT 1-30) mới ghép từ Topic + hook."""
    rows, source_label = load_5img_sheet_rows()
    header = [c.strip().lower() for c in rows[0]] if rows else []
    caption_col_idx = header.index("caption") if "caption" in header else (6 if len(header) >= 7 else -1)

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

    stt: int | None = None
    for s in meta.get("slides") or []:
        m = re.search(r"stt[\s_-]*(\d+)", s.get("original_name", ""), re.IGNORECASE)
        if m:
            stt = int(m.group(1))
            break

    if stt is None:
        stt = DATE_TO_STT_5IMG.get(date_key.lower())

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
            return stt, truncate_ig_caption(entry["explicit_caption"]), source_label
        title = entry["topic"] or raw_topic
        hook = extract_slide_overlay(entry["prompts"][1]) if len(entry["prompts"]) > 1 else ""
        parts = [p for p in [title, hook, "Lướt sang xem chi tiết nhé 👉"] if p]
        return stt, truncate_ig_caption("\n\n".join(parts)), source_label

    if raw_topic:
        return stt, truncate_ig_caption(f"{raw_topic}\n\nLướt sang xem chi tiết nhé 👉"), "folder topic"

    return stt, "Cẩm nang xin visa tự túc — Lướt sang xem chi tiết từng bước nhé 👉", "default"


def api_post(url: str, data: dict[str, str]) -> dict:
    encoded = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(url, data=encoded, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Instagram API HTTP {e.code}: {body}") from e


def api_get(url: str) -> dict:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Instagram API GET HTTP {e.code}: {body}") from e


def wait_container_finished(api_base: str, container_id: str, token: str, label: str, max_polls: int = 18) -> None:
    status_url = (
        f"{api_base}/{container_id}?fields=status_code,status"
        f"&access_token={urllib.parse.quote(token)}"
    )
    for _ in range(max_polls):
        time.sleep(3)
        st = api_get(status_url)
        code = (st.get("status_code") or st.get("status") or "").upper()
        if code == "FINISHED":
            return
        if code in {"ERROR", "EXPIRED"}:
            raise RuntimeError(f"Instagram xử lý {label} ({container_id}) thất bại: {st}")


def wait_urls_ready(urls: list[str], timeout_sec: int = 60) -> None:
    deadline = time.time() + timeout_sec
    for u in urls:
        while True:
            try:
                req = urllib.request.Request(u, method="HEAD", headers={"User-Agent": "instagram-5img-poster/1.0"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    if 200 <= r.status < 300:
                        break
            except Exception as exc:
                if time.time() >= deadline:
                    raise RuntimeError(f"URL ảnh chưa truy cập công khai được ({u}): {exc}") from exc
                time.sleep(4)


def publish_carousel_to_instagram(ig_user_id: str, token: str, image_urls: list[str], caption: str) -> str:
    api_base = get_ig_api_base(token)
    print(f"API Endpoint  : {api_base}")

    child_ids: list[str] = []
    for idx, img_url in enumerate(image_urls, start=1):
        c_resp = api_post(
            f"{api_base}/{ig_user_id}/media",
            {
                "image_url": img_url,
                "is_carousel_item": "true",
                "access_token": token,
            },
        )
        cid = c_resp.get("id")
        if not cid:
            raise RuntimeError(f"Không tạo được child container cho ảnh #{idx}: {c_resp}")
        print(f"  + Đã tạo IG child container [{idx}/{len(image_urls)}]: {cid}")
        child_ids.append(cid)

    for idx, cid in enumerate(child_ids, start=1):
        wait_container_finished(api_base, cid, token, f"slide #{idx}")

    parent_resp = api_post(
        f"{api_base}/{ig_user_id}/media",
        {
            "media_type": "CAROUSEL",
            "children": ",".join(child_ids),
            "caption": caption,
            "access_token": token,
        },
    )
    carousel_id = parent_resp.get("id")
    if not carousel_id:
        raise RuntimeError(f"Không tạo được IG CAROUSEL container: {parent_resp}")
    print(f"  + Đã tạo IG CAROUSEL container: {carousel_id}, chờ xử lý...")
    wait_container_finished(api_base, carousel_id, token, "CAROUSEL", max_polls=20)

    last_err: Exception | None = None
    for attempt in range(3):
        try:
            pub_resp = api_post(
                f"{api_base}/{ig_user_id}/media_publish",
                {
                    "creation_id": carousel_id,
                    "access_token": token,
                },
            )
            media_id = pub_resp.get("id")
            if not media_id:
                raise RuntimeError(f"Không nhận được media id khi publish: {pub_resp}")
            return media_id
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                print(f"  [RETRY] Chờ 5s trước khi thử publish lại ({exc})...")
                time.sleep(5)
    raise RuntimeError(f"Publish IG CAROUSEL thất bại sau 3 lần thử: {last_err}")


def load_posted_log() -> dict:
    if POSTED_IG_5IMG_LOG.exists():
        return json.loads(POSTED_IG_5IMG_LOG.read_text(encoding="utf-8"))
    return {"posted": {}}


def save_posted_log(log: dict) -> None:
    POSTED_IG_5IMG_LOG.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Đăng Carousel 5 ảnh lên Instagram.")
    parser.add_argument("--prepare-cache", action="store_true", help="Chỉ tải & pad trắng chuẩn 4:5 vào ig_cache/5img/<date>/ rồi thoát.")
    args = parser.parse_args()

    iso_date, date_key = resolve_target_date()
    dry_run = os.environ.get("DRY_RUN", "false").strip().lower() in {"1", "true", "yes"}
    force_repost = os.environ.get("FORCE_REPOST", "false").strip().lower() in {"1", "true", "yes"}

    if args.prepare_cache:
        print(f"=== Prepare IG 5-Image Cache | Ngày VN: {iso_date} ({date_key.upper()}) ===")
        source_urls, _ = fetch_daily_media_manifest(date_key)
        prepare_cache_if_needed(date_key, source_urls)
        return 0

    print(f"=== Instagram 5-Image Carousel Poster | Ngày VN: {iso_date} ({date_key.upper()}) | dry_run={dry_run} ===")

    log = load_posted_log()
    if not dry_run and not force_repost and iso_date in log.get("posted", {}):
        print(f"[SKIP] Bộ 5 ảnh ngày {iso_date} ({date_key}) đã được đăng lên Instagram: {log['posted'][iso_date]}")
        return 0

    source_urls, meta = fetch_daily_media_manifest(date_key)
    image_urls = resolve_urls_from_cache(date_key, source_urls)
    stt, caption, cap_source = build_caption_for_day(date_key, meta)

    print(f"Nguồn caption : {cap_source} (STT={stt})")
    print(f"Số lượng ảnh  : {len(image_urls)} ảnh")
    for i, u in enumerate(image_urls, start=1):
        print(f"  [{i:02d}] {u}")
    print(f"Caption ({len(caption)} ký tự):\n---\n{caption}\n---")

    ig_user_id = os.environ.get("IG_USER_ID", "").strip()
    token = os.environ.get("IG_ACCESS_TOKEN", "").strip()

    if dry_run:
        print(f"Kiểm tra Secrets: IG_USER_ID={'OK' if ig_user_id else 'MISSING'}, IG_ACCESS_TOKEN={'OK' if token else 'MISSING'}")
        print("[DRY RUN] Ghép 5 ảnh & caption đầy đủ thành công! Không gọi Instagram API.")
        return 0

    if not ig_user_id or not token:
        raise EnvironmentError("Thiếu GitHub Secret IG_USER_ID hoặc IG_ACCESS_TOKEN.")

    wait_urls_ready(image_urls)
    media_id = publish_carousel_to_instagram(ig_user_id, token, image_urls, caption)
    print(f"[OK] Đã đăng Carousel {len(image_urls)} ảnh lên Instagram thành công! ig_media_id={media_id}")

    log.setdefault("posted", {})[iso_date] = {
        "date_key": date_key,
        "stt": stt,
        "image_count": len(image_urls),
        "images": image_urls,
        "caption": caption,
        "ig_media_id": media_id,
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
