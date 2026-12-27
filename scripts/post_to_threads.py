#!/usr/bin/env python3
"""
Tự động lấy ảnh + caption theo ngày (giờ Việt Nam UTC+7) và đăng lên Threads API.

Nguồn caption (ưu tiên):
1. Nếu có GOOGLE_SHEET_ID (hoặc biến môi trường): tải trực tiếp dạng CSV từ Google Sheets công khai (read-only).
2. Nếu không có hoặc lỗi mạng: đọc file local data/captions.csv trong repo.

Thứ tự ưu tiên ghép ảnh <-> caption:
1. Tên file có "stt<số>" (vd: 22dec_stt8.png)
2. Bảng DATE_TO_STT bên dưới
3. Tên file có "Day-<số>" (vd: Day-01_2026-12-12_DAU-VISA.jpg)
4. Phần chữ sau ngày trong tên file khớp với phần đầu Caption (cột D)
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
IMAGES_DIR = ROOT_DIR / "images"
LOCAL_CSV = ROOT_DIR / "data" / "captions.csv"
POSTED_LOG = ROOT_DIR / "posted_log.json"
DEFAULT_GOOGLE_SHEET_ID = "1wwnF1ktc0gfGEl9OYpbCxJlDJKUF_EIpKv9AELnOBxE"
DEFAULT_GOOGLE_SHEET_GID = "0"

MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}

# Map dự phòng giống hệt zapier-workflow/workflow.ts
DATE_TO_STT: dict[str, int] = {
    "13dec": 1,
    "14dec": 2,
    "15dec": 4,
    "16dec": 6,
    "17dec": 3,
    "13jan": 30,
}

THREADS_API_BASE = "https://graph.threads.net/v1.0"


def norm(s: str) -> str:
    s = unicodedata.normalize("NFC", s).lower()
    return re.sub(r"[^\w]", "", s, flags=re.UNICODE)


def get_target_date_vn() -> tuple[int, int, int, str]:
    raw = os.environ.get("TARGET_DATE", "").strip()
    if raw and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        y, m, d = map(int, raw.split("-"))
        return y, m, d, raw
    now_vn = datetime.now(timezone.utc) + timedelta(hours=7)
    return now_vn.year, now_vn.month, now_vn.day, now_vn.strftime("%Y-%m-%d")


def find_image_for_date(images_dir: Path, year: int, month: int, day: int) -> tuple[Path, str]:
    date_key = f"{day}{MONTHS[month - 1]}"
    iso_date = f"{year:04d}-{month:02d}-{day:02d}"
    date_prefix = re.compile(rf"^0?{day}{MONTHS[month - 1]}(?![a-z])", re.IGNORECASE)

    if not images_dir.exists():
        raise FileNotFoundError(f"Không tìm thấy thư mục ảnh: {images_dir}")

    files = sorted(
        [p for p in images_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS],
        key=lambda p: p.name.lower(),
    )

    # Ưu tiên 1: tên bắt đầu bằng 22dec / 05jan...
    matches = [p for p in files if date_prefix.match(p.name)]
    if matches:
        return matches[0], date_key

    # Ưu tiên 2: tên chứa YYYY-MM-DD (vd Day-01_2026-12-12_DAU-VISA.jpg)
    matches = [p for p in files if iso_date in p.name]
    if matches:
        return matches[0], date_key

    raise FileNotFoundError(f"Không tìm thấy ảnh cho ngày {iso_date} ({date_key}) trong {images_dir}")


def load_rows_from_google_sheet(sheet_id: str, gid: str = DEFAULT_GOOGLE_SHEET_GID) -> list[dict[str, str]]:
    url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"
    req = urllib.request.Request(url, headers={"User-Agent": "threads-auto-poster/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(raw)))


def load_rows_from_local_csv(csv_path: Path) -> list[dict[str, str]]:
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def load_captions() -> tuple[list[dict[str, str]], str]:
    sheet_id = os.environ.get("GOOGLE_SHEET_ID", "").strip() or DEFAULT_GOOGLE_SHEET_ID
    gid = os.environ.get("GOOGLE_SHEET_GID", "").strip() or DEFAULT_GOOGLE_SHEET_GID
    if sheet_id:
        try:
            rows = load_rows_from_google_sheet(sheet_id, gid)
            if rows:
                return rows, f"Google Sheet ({sheet_id}, gid={gid})"
        except Exception as exc:
            print(f"[WARN] Không tải được Google Sheet ({exc}), chuyển sang đọc CSV local.")
    if not LOCAL_CSV.exists():
        raise FileNotFoundError(f"Không tìm thấy file CSV: {LOCAL_CSV}")
    return load_rows_from_local_csv(LOCAL_CSV), str(LOCAL_CSV)


def get_col(row: dict[str, str], keys: list[str], fallback_idx: int) -> str:
    for k in keys:
        for rk, rv in row.items():
            if rk and rk.strip().lower() == k.lower():
                return (rv or "").strip()
    values = list(row.values())
    if 0 <= fallback_idx < len(values):
        return (values[fallback_idx] or "").strip()
    return ""


def resolve_stt_and_caption(image_path: Path, date_key: str, rows: list[dict[str, str]]) -> tuple[int, str]:
    name = image_path.name
    stem = image_path.stem

    stt: int | None = None

    # 1. stt<số> trong tên file
    m = re.search(r"stt[\s_-]*(\d+)", name, re.IGNORECASE)
    if m:
        stt = int(m.group(1))

    # 2. Bảng DATE_TO_STT
    if stt is None:
        stt = DATE_TO_STT.get(date_key.lower())

    # 3. Day-<số> trong tên file
    if stt is None:
        m = re.search(r"day[\s_-]*(\d+)", name, re.IGNORECASE)
        if m:
            stt = int(m.group(1))

    # 4. Khớp nội dung sau ngày với cột Caption
    if stt is None:
        cleaned = re.sub(rf"^0?{re.escape(date_key)}", "", stem, flags=re.IGNORECASE)
        text_norm = norm(cleaned)
        if len(text_norm) >= 10:
            for r in rows:
                cap = get_col(r, ["Caption"], 3)
                cap_norm = norm(cap)
                if cap_norm and (cap_norm.startswith(text_norm) or text_norm.startswith(cap_norm[: min(len(cap_norm), len(text_norm))])):
                    stt_val = get_col(r, ["STT"], 0)
                    if stt_val.isdigit():
                        stt = int(stt_val)
                        break

    if stt is None:
        raise ValueError(
            f'Không xác định được STT/caption cho file "{name}". '
            f'Hãy thêm "stt<số>" vào tên file (vd {date_key}_stt8.png) hoặc bổ sung DATE_TO_STT.'
        )

    for r in rows:
        stt_val = get_col(r, ["STT"], 0)
        if stt_val.isdigit() and int(stt_val) == stt:
            caption = get_col(r, ["Caption"], 3)
            if not caption:
                raise ValueError(f"STT {stt} không có nội dung Caption.")
            return stt, caption

    raise ValueError(f"Không tìm thấy dòng STT={stt} trong dữ liệu caption.")


def build_public_image_url(image_path: Path) -> str:
    base = os.environ.get("IMAGE_BASE_URL", "").strip().rstrip("/")
    encoded_name = urllib.parse.quote(image_path.name)
    if base:
        return f"{base}/{encoded_name}"

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    ref = os.environ.get("GITHUB_REF_NAME", "main").strip() or "main"
    if not repo:
        raise ValueError("Thiếu GITHUB_REPOSITORY hoặc IMAGE_BASE_URL để tạo public URL cho ảnh.")
    return f"https://raw.githubusercontent.com/{repo}/{ref}/images/{encoded_name}"


def load_posted_log() -> dict:
    if POSTED_LOG.exists():
        return json.loads(POSTED_LOG.read_text(encoding="utf-8"))
    return {"posted": {}}


def save_posted_log(log: dict) -> None:
    POSTED_LOG.write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def api_post(url: str, data: dict[str, str]) -> dict:
    encoded = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(url, data=encoded, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Threads API HTTP {e.code}: {body}") from e


def api_get(url: str) -> dict:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def publish_to_threads(user_id: str, token: str, image_url: str, text: str) -> str:
    # Bước 1: tạo media container
    create_resp = api_post(
        f"{THREADS_API_BASE}/{user_id}/threads",
        {
            "media_type": "IMAGE",
            "image_url": image_url,
            "text": text,
            "access_token": token,
        },
    )
    creation_id = create_resp.get("id")
    if not creation_id:
        raise RuntimeError(f"Không nhận được creation_id từ Threads API: {create_resp}")

    # Chờ Threads tải ảnh & xử lý container
    status_url = (
        f"{THREADS_API_BASE}/{creation_id}?fields=status,error_message"
        f"&access_token={urllib.parse.quote(token)}"
    )
    for _ in range(10):
        time.sleep(3)
        st = api_get(status_url)
        status = st.get("status")
        if status == "FINISHED":
            break
        if status == "ERROR":
            raise RuntimeError(f"Threads xử lý ảnh thất bại: {st}")

    # Bước 2: publish
    pub_resp = api_post(
        f"{THREADS_API_BASE}/{user_id}/threads_publish",
        {
            "creation_id": creation_id,
            "access_token": token,
        },
    )
    post_id = pub_resp.get("id")
    if not post_id:
        raise RuntimeError(f"Không nhận được post_id khi publish: {pub_resp}")
    return post_id


def main() -> int:
    year, month, day, iso_date = get_target_date_vn()
    dry_run = os.environ.get("DRY_RUN", "false").strip().lower() in {"1", "true", "yes"}

    print(f"=== Threads Auto-Poster | Ngày (VN): {iso_date} | dry_run={dry_run} ===")

    log = load_posted_log()
    if not dry_run and iso_date in log.get("posted", {}):
        print(f"[SKIP] Ngày {iso_date} đã được đăng trước đó: {log['posted'][iso_date]}")
        return 0

    image_path, date_key = find_image_for_date(IMAGES_DIR, year, month, day)
    rows, source = load_captions()
    stt, caption = resolve_stt_and_caption(image_path, date_key, rows)

    print(f"Nguồn caption : {source}")
    print(f"Ảnh           : {image_path.name}")
    print(f"STT khớp được : {stt}")
    print(f"Caption       : {caption}")

    if dry_run:
        repo = os.environ.get("GITHUB_REPOSITORY", "<owner>/<repo>")
        ref = os.environ.get("GITHUB_REF_NAME", "main")
        preview_url = os.environ.get("IMAGE_BASE_URL", "").strip()
        if preview_url:
            preview_url = f"{preview_url.rstrip('/')}/{urllib.parse.quote(image_path.name)}"
        else:
            preview_url = f"https://raw.githubusercontent.com/{repo}/{ref}/images/{urllib.parse.quote(image_path.name)}"
        print(f"Image URL dự kiến: {preview_url}")
        print("[DRY RUN] Ghép ảnh + caption thành công. Không gọi Threads API.")
        return 0

    user_id = os.environ.get("THREADS_USER_ID", "").strip()
    token = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
    if not user_id or not token:
        raise EnvironmentError("Thiếu GitHub Secret THREADS_USER_ID hoặc THREADS_ACCESS_TOKEN.")

    image_url = build_public_image_url(image_path)
    print(f"Đang đăng với image_url: {image_url}")
    post_id = publish_to_threads(user_id, token, image_url, caption)
    print(f"[OK] Đã đăng Threads thành công! post_id={post_id}")

    log.setdefault("posted", {})[iso_date] = {
        "stt": stt,
        "image": image_path.name,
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
