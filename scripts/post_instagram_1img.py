#!/usr/bin/env python3
"""
Tự động lấy 1 ảnh vui Facbook Fun theo ngày từ images/ + caption từ Google Sheet / data/captions.csv
và đăng lên Instagram Graph API lúc 11:45 trưa VN.

Tính năng:
- Tự động chuyển ảnh PNG/WebP/RGBA sang RGB JPEG và pad nền trắng về tỉ lệ hợp lệ của Instagram (4:5 = 0.8 đến 1.91:1)
  vào ig_cache/1img/<date_key>.jpg (--prepare-cache trên GitHub Actions) trước khi commit & gọi IG Graph API.
- Tái sử dụng logic tìm ảnh & ghép caption giống hệt scripts/post_to_threads.py.
- Hỗ trợ cả token Instagram Login (IGAA... -> graph.instagram.com/v22.0) lẫn Facebook Login (EAA... -> graph.facebook.com/v22.0).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import post_to_threads as threads_1img  # noqa: E402

IMAGES_DIR = ROOT_DIR / "images"
IG_CACHE_1IMG_DIR = ROOT_DIR / "ig_cache" / "1img"
POSTED_IG_1IMG_LOG = ROOT_DIR / "posted_ig_1img_log.json"

MIN_RATIO = 0.8
MAX_RATIO = 1.91
MAX_IG_CAPTION_LEN = 2200


def get_ig_api_base(token: str) -> str:
    override = os.environ.get("IG_API_BASE", "").strip().rstrip("/")
    if override:
        return override
    if token.startswith("IG"):
        return "https://graph.instagram.com/v22.0"
    return "https://graph.facebook.com/v22.0"


def prepare_ig_jpeg(src_image: Path, date_key: str, quality: int = 92) -> Path:
    from PIL import Image, ImageOps

    dst = IG_CACHE_1IMG_DIR / f"{date_key.lower()}.jpg"
    with Image.open(src_image) as im:
        im = ImageOps.exif_transpose(im)
        old_size = im.size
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

        if (new_w, new_h) != (w, h):
            canvas = Image.new("RGB", (new_w, new_h), (255, 255, 255))
            canvas.paste(im, ((new_w - w) // 2, (new_h - h) // 2))
            im = canvas

        dst.parent.mkdir(parents=True, exist_ok=True)
        im.save(dst, format="JPEG", quality=quality, optimize=True)
        print(f"[CACHE] {src_image.name} ({old_size}) -> ig_cache/1img/{dst.name} ({im.size}, ratio={im.size[0]/im.size[1]:.3f})")
    return dst


def build_cached_image_url(date_key: str) -> str:
    base = os.environ.get("IG_1IMG_BASE_URL", "").strip().rstrip("/")
    filename = f"{date_key.lower()}.jpg"
    if base:
        return f"{base}/{filename}"
    repo = os.environ.get("GITHUB_REPOSITORY", "namduong013/threads-auto-poster").strip()
    ref = os.environ.get("GITHUB_REF_NAME", "main").strip() or "main"
    return f"https://raw.githubusercontent.com/{repo}/{ref}/ig_cache/1img/{filename}"


def wait_url_ready(url: str, timeout_sec: int = 60) -> None:
    deadline = time.time() + timeout_sec
    while True:
        try:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "instagram-1img-poster/1.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                if 200 <= r.status < 300:
                    return
        except Exception as exc:
            if time.time() >= deadline:
                raise RuntimeError(f"URL ảnh JPG chưa truy cập công khai được ({url}): {exc}") from exc
            time.sleep(4)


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


def publish_single_to_instagram(ig_user_id: str, token: str, image_url: str, caption: str) -> str:
    api_base = get_ig_api_base(token)
    print(f"API Endpoint  : {api_base}")

    c_resp = api_post(
        f"{api_base}/{ig_user_id}/media",
        {
            "image_url": image_url,
            "caption": caption[:MAX_IG_CAPTION_LEN],
            "access_token": token,
        },
    )
    creation_id = c_resp.get("id")
    if not creation_id:
        raise RuntimeError(f"Không nhận được creation_id từ Instagram API: {c_resp}")

    status_url = (
        f"{api_base}/{creation_id}?fields=status_code,status"
        f"&access_token={urllib.parse.quote(token)}"
    )
    for _ in range(15):
        time.sleep(3)
        st = api_get(status_url)
        code = (st.get("status_code") or st.get("status") or "").upper()
        if code == "FINISHED":
            break
        if code in {"ERROR", "EXPIRED"}:
            raise RuntimeError(f"Instagram xử lý ảnh thất bại: {st}")

    pub_resp = api_post(
        f"{api_base}/{ig_user_id}/media_publish",
        {
            "creation_id": creation_id,
            "access_token": token,
        },
    )
    media_id = pub_resp.get("id")
    if not media_id:
        raise RuntimeError(f"Không nhận được ig_media_id khi publish: {pub_resp}")
    return media_id


def load_posted_log() -> dict:
    if POSTED_IG_1IMG_LOG.exists():
        return json.loads(POSTED_IG_1IMG_LOG.read_text(encoding="utf-8"))
    return {"posted": {}}


def save_posted_log(log: dict) -> None:
    POSTED_IG_1IMG_LOG.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Đăng 1 ảnh vui Facbook Fun lên Instagram.")
    parser.add_argument("--prepare-cache", action="store_true", help="Chỉ chuyển PNG->JPG & pad 4:5 vào ig_cache/1img/ rồi thoát.")
    args = parser.parse_args()

    year, month, day, iso_date = threads_1img.get_target_date_vn()
    image_path, date_key = threads_1img.find_image_for_date(IMAGES_DIR, year, month, day)

    if args.prepare_cache:
        print(f"=== Prepare IG 1-Image Cache | Ngày VN: {iso_date} ({date_key.upper()}) ===")
        prepare_ig_jpeg(image_path, date_key)
        return 0

    dry_run = os.environ.get("DRY_RUN", "false").strip().lower() in {"1", "true", "yes"}
    force_repost = os.environ.get("FORCE_REPOST", "false").strip().lower() in {"1", "true", "yes"}

    print(f"=== Instagram 1-Image Fun Poster | Ngày VN: {iso_date} ({date_key.upper()}) | dry_run={dry_run} ===")

    log = load_posted_log()
    if not dry_run and not force_repost and iso_date in log.get("posted", {}):
        print(f"[SKIP] Ảnh vui ngày {iso_date} ({date_key}) đã đăng lên Instagram: {log['posted'][iso_date]}")
        return 0

    rows, source = threads_1img.load_captions()
    stt, caption = threads_1img.resolve_stt_and_caption(image_path, date_key, rows)
    image_url = build_cached_image_url(date_key)

    print(f"Nguồn caption : {source}")
    print(f"Ảnh gốc       : {image_path.name}")
    print(f"Ảnh IG (JPG)  : {image_url}")
    print(f"STT khớp được : {stt}")
    print(f"Caption       : {caption}")

    ig_user_id = os.environ.get("IG_USER_ID", "").strip()
    token = os.environ.get("IG_ACCESS_TOKEN", "").strip()

    if dry_run:
        print(f"Kiểm tra Secrets: IG_USER_ID={'OK' if ig_user_id else 'MISSING'}, IG_ACCESS_TOKEN={'OK' if token else 'MISSING'}")
        print("[DRY RUN] Ghép ảnh & caption thành công! Không gọi Instagram API.")
        return 0

    if not ig_user_id or not token:
        raise EnvironmentError("Thiếu GitHub Secret IG_USER_ID hoặc IG_ACCESS_TOKEN.")

    wait_url_ready(image_url)
    media_id = publish_single_to_instagram(ig_user_id, token, image_url, caption)
    print(f"[OK] Đã đăng 1 ảnh vui lên Instagram thành công! ig_media_id={media_id}")

    log.setdefault("posted", {})[iso_date] = {
        "date_key": date_key,
        "stt": stt,
        "source_image": image_path.name,
        "image_url": image_url,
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
