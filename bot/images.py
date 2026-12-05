"""Feed görselini indirir, kontrol eder ve yüklemeye hazırlar."""
import hashlib
import io
import re
import time

import requests
from PIL import Image

UA = {"User-Agent": "Mozilla/5.0 (compatible; ufc-news-bot/1.0)"}
BROWSER = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/131.0 Safari/537.36",
    "Accept": "image/jpeg,image/png,image/*;q=0.8,*/*;q=0.5",
}
MAX_BYTES = 5 * 1024 * 1024
PROXIES = [  # sırayla denenir; adres şemasız ("host/yol") verilir
    "https://i0.wp.com/{}",  # WordPress/Jetpack görsel CDN'i
    "https://wsrv.nl/?url={}",
]


def _og_image(page_url):
    try:
        html = requests.get(page_url, headers=UA, timeout=20).text[:200000]
    except requests.RequestException:
        return None
    for pat in (r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)',
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']'):
        m = re.search(pat, html)
        if m:
            return m.group(1)
    return None

def _download(url, referer):
    """(raw_bytes, PIL.Image) döner; olmazsa (None, None).
    Bazı CDN'ler (Cloudflare) GitHub Actions IP'lerine zaman zaman görsel yerine HTML döndürür;
    bu yüzden tarayıcı başlıklarıyla birkaç kez yeniden denenir."""
    attempts = [UA, BROWSER | {"Referer": referer}, BROWSER | {"Referer": referer}]
    for i, headers in enumerate(attempts):
        if i:
            time.sleep(2 * i)
        try:
            r = requests.get(url, headers=headers, timeout=30)
        except requests.RequestException as exc:
            print(f"[image] indirilemedi (deneme {i + 1}/{len(attempts)}): {exc}")
            continue
        try:
            img = Image.open(io.BytesIO(r.content))
            img.load()
            return r.content, img
        except Exception as exc:
            print(f"[image] görsel değil (deneme {i + 1}/{len(attempts)}): HTTP {r.status_code}, "
                  f"{r.headers.get('content-type')}, {len(r.content)} bayt, başı: {r.content[:80]!r} ({exc})")
    return _via_proxy(url)


def _via_proxy(url):
    """Doğrudan indirme engellenince görseli herkese açık görsel proxy'leri üzerinden çeker;
    istek farklı bir sunucudan gittiği için Cloudflare'in Actions IP engeline genelde takılmaz."""
    bare = url.split("://", 1)[-1]
    for proxy in PROXIES:
        proxied = proxy.format(bare)
        try:
            r = requests.get(proxied, headers=UA, timeout=30)
            img = Image.open(io.BytesIO(r.content))
            img.load()
            print(f"[image] proxy üzerinden indirildi: {proxied.split('/')[2]}")
            return r.content, img
        except Exception as exc:
            print(f"[image] proxy başarısız ({proxied.split('/')[2]}): {exc}")
    return None, None


def find_url(item):
    """Haberin görsel adresi: feed'deki görsel, yoksa sayfanın og:image etiketi."""
    if not item.get("image"):
        item["image"] = _og_image(item["link"])
    return item["image"]


def prepare(item, cfg, store):
    """(jpeg_bytes, sha256) döner; kullanılabilir görsel yoksa (None, None)."""
    if cfg.get("image_mode", "feed") != "feed" or item["source"] in cfg.get("image_blocklist", []):
        return None, None
    url = item.get("image") or _og_image(item["link"])
    if not url:
        return None, None
    item["image"] = url
    raw, img = _download(url, item["link"])
    if img is None:
        return None, None
    digest = hashlib.sha256(raw).hexdigest()
    if store.image_hash_count(digest) >= 3:  # site logosu / varsayılan kapak
        print("[image] tekrar eden görsel, atlandı")
        return None, None
    if img.width < cfg.get("image_min_width", 600):
        print(f"[image] çok küçük ({img.width}px), atlandı")
        return None, None
    img = img.convert("RGB")
    if img.width > 2048:
        img = img.resize((2048, round(img.height * 2048 / img.width)))
    for quality in (90, 80, 70):
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
        if buf.tell() <= MAX_BYTES:
            return buf.getvalue(), digest
    return None, None
