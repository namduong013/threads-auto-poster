#!/usr/bin/env python3
"""
Tự động lấy bài viết Cẩm nang mới nhất từ https://onvisa.pages.dev/sitemap.xml
và đăng lên Threads API kèm thẻ Link Preview (link_attachment).

Luồng xử lý:
1. Đọc sitemap.xml, lọc toàn bộ <url> có path /cam-nang/<slug> kèm <lastmod>.
2. Chuẩn hóa URL về đúng domain chính https://onvisa.pages.dev/cam-nang/<slug>
   (loại bỏ hoàn toàn subdomain preview dạng xxxx.onvisa.pages.dev và dấu / cuối).
3. Chọn bài mới nhất theo lastmod giảm dần (ưu tiên bài đứng trước nếu trùng ngày),
   hoặc lấy đúng TARGET_SLUG nếu được truyền.
4. Fetch HTML tại https://onvisa.pages.dev/cam-nang/<slug>/, decode HTML entities và trích xuất:
   - title: og:title hoặc <title> (bỏ đuôi "| visaON")
   - sapo: ưu tiên <p> ngay sau <h1> trong <noscript><article>, fallback og:description / meta[name="description"]
   - hashtag: tự gắn 1 hashtag ngắn theo quốc gia (ưu tiên slug trước, rồi mới tới title/sapo)
5. Đăng lên Threads (media_type=TEXT, text=sapo + "\n\n" + hashtag <= 500 ký tự, link_attachment=url).
   Nếu API từ chối link_attachment thì fallback đặt link ở dòng cuối trong text.
6. Lưu lịch sử slug đã đăng vào data/threads-cam-nang-posted.json để chống đăng trùng.
"""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT_DIR / "data" / "threads-cam-nang-posted.json"

MAIN_DOMAIN = "https://onvisa.pages.dev"
SITEMAP_URL = f"{MAIN_DOMAIN}/sitemap.xml"
THREADS_API_BASE = "https://graph.threads.net/v1.0"
MAX_THREADS_TEXT_LEN = 500

# Thứ tự ưu tiên nhận diện hashtag quốc gia
HASHTAG_RULES: list[tuple[str, str]] = [
    (r"(?:^|[^a-z0-9])(my|usa|ds-160|b1-b2)(?:$|[^a-z0-9])", "#visaMy"),
    (r"(?:^|[^a-z0-9])(uc|australia|subclass-600)(?:$|[^a-z0-9])", "#visaUc"),
    (r"(?:^|[^a-z0-9])(canada|can-plus)(?:$|[^a-z0-9])", "#visaCanada"),
    (r"(?:^|[^a-z0-9])(anh|uk|ukvi)(?:$|[^a-z0-9])", "#visaAnh"),
    (r"(?:^|[^a-z0-9])(new-zealand)(?:$|[^a-z0-9])", "#visaNewZealand"),
    (r"(?:^|[^a-z0-9])(schengen|chau-au)(?:$|[^a-z0-9])", "#visaSchengen"),
]

# Các mẫu có dấu tiếng Việt để khớp chính xác trong title/sapo
HASHTAG_TEXT_RULES: list[tuple[str, str]] = [
    (r"(?i)(?:^|\W)(mỹ|my|usa|ds-160|b1-b2|b1/b2)(?:$|\W)", "#visaMy"),
    (r"(?i)(?:^|\W)(úc|uc|australia|subclass\s*600|subclass-600)(?:$|\W)", "#visaUc"),
    (r"(?i)(?:^|\W)(canada|can\+|can-plus)(?:$|\W)", "#visaCanada"),
    (r"(?i)(?:^|\W)(anh|uk|ukvi)(?:$|\W)", "#visaAnh"),
    (r"(?i)(?:^|\W)(new\s*zealand|new-zealand)(?:$|\W)", "#visaNewZealand"),
    (r"(?i)(?:^|\W)(schengen|châu\s*âu|chau-au)(?:$|\W)", "#visaSchengen"),
]


def http_get_text(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "onvisa-threads-cam-nang/1.0 (+https://onvisa.pages.dev)",
            "Accept": "text/html,application/xml,text/xml,*/*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace")


def normalize_cam_nang_url(raw_loc: str) -> tuple[str, str] | None:
    """
    Nhận <loc> bất kỳ (kể cả preview subdomain dạng 0faa40f6.onvisa.pages.dev).
    Trả về (slug, canonical_url) nếu đúng path /cam-nang/<slug>, ngược lại trả về None.
    """
    parsed = urllib.parse.urlparse(raw_loc.strip())
    path = parsed.path.rstrip("/")
    m = re.fullmatch(r"/cam-nang/([^/]+)", path)
    if not m:
        return None
    slug = m.group(1).strip()
    if not slug:
        return None
    canonical_url = f"{MAIN_DOMAIN}/cam-nang/{slug}"
    return slug, canonical_url


def fetch_cam_nang_articles_from_sitemap() -> list[dict[str, str]]:
    xml_text = http_get_text(SITEMAP_URL)
    root = ET.fromstring(xml_text)

    articles: list[dict[str, str]] = []
    seen_slugs: set[str] = set()
    for url_el in root.iter():
        if not url_el.tag.endswith("url"):
            continue
        loc_text = ""
        lastmod_text = ""
        for child in url_el:
            if child.tag.endswith("loc") and child.text:
                loc_text = child.text.strip()
            elif child.tag.endswith("lastmod") and child.text:
                lastmod_text = child.text.strip()
        if not loc_text:
            continue
        norm_res = normalize_cam_nang_url(loc_text)
        if not norm_res:
            continue
        slug, canonical_url = norm_res
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)
        articles.append(
            {
                "slug": slug,
                "url": canonical_url,
                "lastmod": lastmod_text,
            }
        )

    # Python sort là stable -> nếu trùng lastmod sẽ giữ nguyên thứ tự đứng trước trong sitemap
    articles.sort(key=lambda item: item["lastmod"], reverse=True)
    return articles


def strip_tags(s: str) -> str:
    return re.sub(r"<[^>]+>", " ", s)


def clean_text(s: str) -> str:
    s = html_lib.unescape(s)
    s = strip_tags(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def strip_urls(s: str) -> str:
    s = re.sub(r"https?://\S+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\bwww\.\S+", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+([.,;:!?])", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def extract_meta_content(page_html: str, attr_name: str, attr_value: str) -> str:
    # Bắt cả trường hợp property/name đứng trước hoặc sau content
    pattern_1 = re.compile(
        rf'<meta[^>]+{attr_name}\s*=\s*["\']{re.escape(attr_value)}["\'][^>]+content\s*=\s*["\'](.*?)["\'][^>]*>',
        re.IGNORECASE | re.DOTALL,
    )
    m = pattern_1.search(page_html)
    if m:
        return clean_text(m.group(1))
    pattern_2 = re.compile(
        rf'<meta[^>]+content\s*=\s*["\'](.*?)["\'][^>]+{attr_name}\s*=\s*["\']{re.escape(attr_value)}["\'][^>]*>',
        re.IGNORECASE | re.DOTALL,
    )
    m = pattern_2.search(page_html)
    if m:
        return clean_text(m.group(1))
    return ""


def parse_article_html(page_html: str) -> tuple[str, str]:
    # 1. Title: og:title hoặc <title>, bỏ đuôi "| visaON"
    raw_title = extract_meta_content(page_html, "property", "og:title")
    if not raw_title:
        m_title = re.search(r"<title[^>]*>(.*?)</title>", page_html, re.IGNORECASE | re.DOTALL)
        if m_title:
            raw_title = clean_text(m_title.group(1))
    title = re.sub(r"\s*\|\s*visaON\s*$", "", raw_title, flags=re.IGNORECASE).strip()

    # 2. Sapo: ưu tiên <p> ngay sau <h1> trong <noscript><article>
    sapo = ""
    m_ns = re.search(r"<noscript[^>]*>\s*<article[^>]*>(.*?)</article>\s*</noscript>", page_html, re.IGNORECASE | re.DOTALL)
    if m_ns:
        article_html = m_ns.group(1)
        m_p = re.search(r"<h1[^>]*>.*?</h1>\s*<p[^>]*>(.*?)</p>", article_html, re.IGNORECASE | re.DOTALL)
        if m_p:
            sapo = strip_urls(clean_text(m_p.group(1)))

    # Fallback: og:description -> meta[name="description"]
    if not sapo:
        og_desc = extract_meta_content(page_html, "property", "og:description")
        if og_desc:
            sapo = strip_urls(og_desc)
    if not sapo:
        meta_desc = extract_meta_content(page_html, "name", "description")
        if meta_desc:
            sapo = strip_urls(meta_desc)

    return title, sapo


def detect_hashtag(slug: str, title: str, sapo: str) -> str:
    slug_low = slug.lower()
    for pattern, tag in HASHTAG_RULES:
        if re.search(pattern, slug_low):
            return tag

    combined = f"{title} {sapo}"
    for pattern, tag in HASHTAG_TEXT_RULES:
        if re.search(pattern, combined):
            return tag

    return "#visaON"


def truncate_at_boundary(text: str, max_len: int) -> str:
    text = text.strip()
    if len(text) <= max_len:
        return text
    if max_len <= 1:
        return text[:max_len]
    limit = max_len - 1
    window = text[:limit]
    for sep in (". ", "! ", "? ", "\n"):
        pos = len(window)
        while pos >= int(max_len * 0.5):
            cut = window.rfind(sep, 0, pos)
            if cut < int(max_len * 0.5):
                break
            if sep == ". " and cut > 0 and window[cut - 1].isdigit():
                pos = cut
                continue
            end_pos = cut + (1 if sep in (". ", "! ", "? ") else 0)
            return window[:end_pos].rstrip() + "…"
    space_cut = window.rfind(" ")
    if space_cut >= int(max_len * 0.4):
        return window[:space_cut].rstrip() + "…"
    return window.rstrip() + "…"


def build_threads_text(sapo: str, hashtag: str, fallback_link: str = "") -> str:
    suffix = f"\n\n{hashtag}"
    if fallback_link:
        suffix = f"\n\n{hashtag}\n{fallback_link}"
    budget = MAX_THREADS_TEXT_LEN - len(suffix)
    body = truncate_at_boundary(sapo, max(20, budget))
    return f"{body}{suffix}"


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"posted": {}}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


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


def publish_text_to_threads(user_id: str, token: str, sapo: str, hashtag: str, link: str) -> tuple[str, bool, str]:
    """
    Trả về (post_id, used_link_attachment, final_text).
    Ưu tiên link_attachment; nếu API từ chối thì fallback gắn link ở dòng cuối trong text.
    """
    text_primary = build_threads_text(sapo, hashtag)
    used_link_attachment = True
    final_text = text_primary

    try:
        create_resp = api_post(
            f"{THREADS_API_BASE}/{user_id}/threads",
            {
                "media_type": "TEXT",
                "text": text_primary,
                "link_attachment": link,
                "access_token": token,
            },
        )
    except RuntimeError as exc:
        print(f"[WARN] link_attachment không được chấp nhận ({exc}). Chuyển sang fallback gắn link dòng cuối.")
        used_link_attachment = False
        final_text = build_threads_text(sapo, hashtag, fallback_link=link)
        create_resp = api_post(
            f"{THREADS_API_BASE}/{user_id}/threads",
            {
                "media_type": "TEXT",
                "text": final_text,
                "access_token": token,
            },
        )

    creation_id = create_resp.get("id")
    if not creation_id:
        raise RuntimeError(f"Không nhận được creation_id từ Threads API: {create_resp}")

    status_url = (
        f"{THREADS_API_BASE}/{creation_id}?fields=status,error_message"
        f"&access_token={urllib.parse.quote(token)}"
    )
    for _ in range(10):
        time.sleep(2)
        st = api_get(status_url)
        status = st.get("status")
        if status == "FINISHED":
            break
        if status in {"ERROR", "EXPIRED"}:
            raise RuntimeError(f"Threads xử lý container thất bại: {st}")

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

    return post_id, used_link_attachment, final_text


def main() -> int:
    dry_run = os.environ.get("DRY_RUN", "false").strip().lower() in {"1", "true", "yes"}
    force = os.environ.get("FORCE", "false").strip().lower() in {"1", "true", "yes"}
    target_slug = os.environ.get("TARGET_SLUG", "").strip().strip("/")

    print(f"=== Threads Cam Nang Auto-Poster | dry_run={dry_run} | force={force} | target_slug={target_slug!r} ===")

    articles = fetch_cam_nang_articles_from_sitemap()
    if not articles:
        raise RuntimeError(f"Không tìm thấy bài /cam-nang/<slug> nào trong {SITEMAP_URL}")

    if target_slug:
        matched = [a for a in articles if a["slug"] == target_slug]
        chosen = matched[0] if matched else {"slug": target_slug, "url": f"{MAIN_DOMAIN}/cam-nang/{target_slug}", "lastmod": ""}
    else:
        chosen = articles[0]

    slug = chosen["slug"]
    link = chosen["url"]
    lastmod = chosen["lastmod"]

    state = load_state()
    if not dry_run and not force and slug in state.get("posted", {}):
        print(f"[SKIP] Bài '{slug}' đã được đăng trước đó: {state['posted'][slug]}")
        return 0

    fetch_url = f"{link}/"
    page_html = http_get_text(fetch_url)
    title, sapo = parse_article_html(page_html)
    if not sapo:
        sapo = title
    hashtag = detect_hashtag(slug, title, sapo)
    preview_text = build_threads_text(sapo, hashtag)

    print(f"slug    : {slug}")
    print(f"lastmod : {lastmod}")
    print(f"title   : {title}")
    print(f"hashtag : {hashtag}")
    print(f"link    : {link}")
    print(f"text ({len(preview_text)} ký tự):\n---\n{preview_text}\n---")

    if dry_run:
        user_id = os.environ.get("THREADS_USER_ID", "").strip()
        token = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
        print(f"Secrets : THREADS_USER_ID={'OK' if user_id else 'MISSING'}, THREADS_ACCESS_TOKEN={'OK' if token else 'MISSING'}")
        print("[DRY RUN] Lấy bài & định dạng thành công! Không gọi Threads API.")
        return 0

    user_id = os.environ.get("THREADS_USER_ID", "").strip()
    token = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
    if not user_id or not token:
        raise EnvironmentError("Thiếu GitHub Secret THREADS_USER_ID hoặc THREADS_ACCESS_TOKEN.")

    post_id, used_link_attachment, final_text = publish_text_to_threads(user_id, token, sapo, hashtag, link)

    permalink = ""
    try:
        info = api_get(
            f"{THREADS_API_BASE}/{post_id}?fields=id,permalink&access_token={urllib.parse.quote(token)}"
        )
        permalink = info.get("permalink", "")
    except Exception as exc:
        print(f"[WARN] Không lấy được permalink ({exc})")

    print(f"[OK] Đã đăng bài Cẩm nang lên Threads! post_id={post_id} | link_attachment={used_link_attachment}")
    if permalink:
        print(f"permalink: {permalink}")

    state.setdefault("posted", {})[slug] = {
        "title": title,
        "lastmod": lastmod,
        "link": link,
        "hashtag": hashtag,
        "used_link_attachment": used_link_attachment,
        "text": final_text,
        "threads_post_id": post_id,
        "permalink": permalink,
        "posted_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    save_state(state)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
