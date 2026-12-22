# Threads Auto-Poster (visaOn — Facbook Fun)

Repo tự động lấy **ảnh + caption theo ngày** (giờ Việt Nam `UTC+7`) và đăng lên **Threads** lúc **11:45 sáng hàng ngày** (`45 4 * * *` UTC) bằng **GitHub Actions**.

## Cấu trúc thư mục

```text
threads-auto-poster/
├── .github/workflows/post-threads.yml   # Lịch chạy tự động 11:45 VN hàng ngày
├── scripts/post_to_threads.py           # Script ghép ảnh + caption & gọi Threads API
├── data/captions.csv                    # Bản CSV backup từ ke-hoach-content-facebook-30-ngay-visaon.csv
├── images/                              # Chứa ảnh đăng theo ngày (vd: 22dec ....png)
└── posted_log.json                      # Tự ghi lịch sử để chống đăng trùng
```

## Cách hoạt động (ảnh + text kết hợp thế nào?)

Script hỗ trợ **cả hai nguồn text** (ưu tiên Google Sheet nếu bạn cấu hình `GOOGLE_SHEET_ID`, nếu không sẽ tự đọc `data/captions.csv`):

- Thứ tự ưu tiên tìm **ảnh** cho ngày hôm nay (giờ VN):
  1. Tên bắt đầu bằng ngày ngắn như `22dec`, `23dec`, `05jan`...
  2. Tên chứa ngày ISO `YYYY-MM-DD` như `Day-01_2026-12-12_DAU-VISA.jpg`.
- Thứ tự ưu tiên ghép **caption** từ cột `Caption` (cột D):
  1. Tên file có `stt<số>` (vd: `22dec_stt8.png`).
  2. Bảng `DATE_TO_STT` trong `scripts/post_to_threads.py`.
  3. Tên file có `Day-<số>`.
  4. Phần chữ sau ngày trong tên file khớp với phần đầu cột `Caption`.

## Thiết lập nhanh để chạy trên GitHub

1. **Tạo repo GitHub** (khuyên dùng **Public** để `raw.githubusercontent.com` trả URL ảnh công khai cho Threads API tải về; nếu dùng **Private**, hãy set thêm biến `IMAGE_BASE_URL` trỏ tới nơi host ảnh public như Cloudflare R2/S3/Drive CDN).
2. **Đẩy code lên GitHub**:
   ```powershell
   cd "g:\My Drive\OnVisa Marketing\Facbook Fun\threads-auto-poster"
   git init
   git add .
   git commit -m "Initial Threads auto-poster"
   git branch -M main
   git remote add origin https://github.com/<USERNAME>/<REPO>.git
   git push -u origin main
   ```
3. **Thêm Secrets** trong `Settings → Secrets and variables → Actions → Secrets`:
   - `THREADS_USER_ID`: Threads User ID của bạn.
   - `THREADS_ACCESS_TOKEN`: Long-lived Threads Access Token (quyền `threads_basic`, `threads_content_publish`).
4. **Bật quyền xem công khai cho Google Sheet** `1wwnF1ktc0gfGEl9OYpbCxJlDJKUF_EIpKv9AELnOBxE` (*Share → Anyone with the link → Viewer*) để GitHub Actions đọc trực tiếp cột **D (`Caption`)**. (Hiện tại sheet đang ở chế độ riêng tư nên trả về `401 Unauthorized`; khi chưa mở quyền, script sẽ tự fallback về `data/captions.csv` trong repo.)
5. **Chạy thử an toàn**: vào tab **Actions** → chọn workflow **Daily Post to Threads (11:45 VN)** → **Run workflow** với `dry_run = true`.

## Lưu ý nhỏ

- GitHub Actions cron chạy theo giờ UTC: `45 4 * * *` = **11:45 sáng giờ Việt Nam** (UTC+7). Thực tế có thể trễ vài phút khi GitHub bận.
- Meta Threads Graph API **bắt buộc `image_url` phải là URL HTTPS công khai**. Không thể upload file binary trực tiếp từ máy.
