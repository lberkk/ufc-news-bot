"""Belirlenen X hesaplarının yeni gönderilerini okur (yalnızca uygulamaya gider).

Ücret: X API okunan her gönderi için ücret alır. since_id sayesinde her gönderi bir kez okunur.
Kullanıcı bilgisi (author_id expansion) istenmez; o da ayrıca ücretlidir. Hesap adı config'ten gelir.
"""
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from bot import publish

API = "https://api.x.com/2"


EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D\u20E3]")


def clean(text):
    """t.co linklerini, emojileri ve fazla boşlukları temizler (satır sonları korunur)."""
    text = re.sub(r"https?://t\.co/\S+", "", text or "")
    text = EMOJI.sub("", text)
    lines = (re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def letters(text):
    return sum(c.isalpha() for c in text or "")


def _video_url(media):
    """Oynatılacak adres: HLS akışı (kaliteyi internet hızına göre ayarlar); yoksa en yüksek bit hızlı mp4."""
    variants = media.get("variants") or []
    for v in variants:
        if v.get("content_type") == "application/x-mpegURL" and v.get("url"):
            return v["url"]
    mp4 = [v for v in variants if v.get("content_type") == "video/mp4" and v.get("url")]
    return max(mp4, key=lambda v: v.get("bit_rate") or 0)["url"] if mp4 else None


def _media(tweet, media_by_key):
    """Uygulamanın medya alanları. Fotoğrafta media_url görselin kendisi; video/GIF'te media_url
    kapak görseli, video_url oynatılacak adres. media_width/height: piksel boyutu (yoksa None)."""
    for key in (tweet.get("attachments") or {}).get("media_keys") or []:
        m = media_by_key.get(key) or {}
        size = {"media_width": m.get("width"), "media_height": m.get("height")}
        if m.get("type") == "photo" and m.get("url"):
            return {"media_type": "photo", "media_url": m["url"], "video_url": None, **size}
        if m.get("type") in ("video", "animated_gif"):
            video = _video_url(m)
            if m.get("preview_image_url") or video:
                return {"media_type": "video", "media_url": m.get("preview_image_url"), "video_url": video, **size}
    return {"media_type": "none", "media_url": None, "video_url": None, "media_width": None, "media_height": None}


def fetch_avatar(account, session=None):
    """Hesabın profil fotoğrafının adresi (400x400). Kullanıcı okuması: istek başına $0.010."""
    session = session or publish._session()
    r = session.get(f"{API}/users/by/username/{account['username']}",
                    params={"user.fields": "profile_image_url"}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    url = ((r.json().get("data") or {}).get("profile_image_url") or "").strip()
    return url.replace("_normal.", "_400x400.") or None


def fetch(account, since_id, cfg, session=None):
    """Hesabın since_id'den sonraki gönderilerini eskiden yeniye döner.

    (tweets, newest_id) döner; yeni gönderi yoksa ([], since_id).
    """
    params = {
        "query": f"from:{account['username']} -is:retweet -is:reply",
        "max_results": max(10, min(100, cfg.get("max_results", 20))),
        "tweet.fields": "created_at,attachments,note_tweet",
        "expansions": "attachments.media_keys",
        "media.fields": "type,url,preview_image_url,variants,width,height",
    }
    if since_id:
        params["since_id"] = since_id
    else:  # ilk okuma: geçmiş haftayı değil yalnızca son birkaç saati al
        start = datetime.now(timezone.utc) - timedelta(hours=cfg.get("first_run_hours", 2))
        params["start_time"] = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    session = session or publish._session()
    r = session.get(f"{API}/tweets/search/recent", params=params, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    body = r.json()
    data = body.get("data") or []
    media_by_key = {m["media_key"]: m for m in (body.get("includes") or {}).get("media") or []}
    tweets = []
    for t in reversed(data):  # API yeniden eskiye döner
        created = datetime.fromisoformat(t["created_at"].replace("Z", "+00:00"))
        tweets.append({
            "tweet_id": t["id"],
            "tweet_url": f"https://x.com/{account['username']}/status/{t['id']}",
            "author_name": account["name"],
            "author_username": account["username"],
            "text": clean((t.get("note_tweet") or {}).get("text") or t.get("text")),
            "created_at": created.timestamp(),
            **_media(t, media_by_key),
        })
    newest = (body.get("meta") or {}).get("newest_id") or since_id
    return tweets, newest


def _tokens(name):
    """İsmin küçük harfli, aksansız, en az 3 harfli kelimeleri ("Georges St-Pierre" -> ["georges", "pierre"])."""
    plain = unicodedata.normalize("NFKD", name.lower().replace("ı", "i"))
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return [w for w in re.split(r"[^a-z0-9]+", plain) if len(w) >= 3]


def _word_match(a, b):
    """Kelimeler aynı ya da biri diğerinin en az 4 harfli öneki ("volk" ~ "volkanovski")."""
    short, long_ = sorted((a, b), key=len)
    return a == b or (len(short) >= 4 and long_.startswith(short))


def same_fighter(a, b):
    """İki isim aynı dövüşçüyü gösteriyor mu? Tek kelimelik isim ("Ilia") diğerinin herhangi bir
    kelimesiyle eşleşir; iki tam isimde birinin soyadı diğerinin bir kelimesiyle eşleşmeli
    ("Topuria kardeşler" ~ "Ilia Topuria"; Jon Jones ile Jon Anik eşleşmez)."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    if len(ta) == 1 or len(tb) == 1:
        return any(_word_match(x, y) for x in ta for y in tb)
    return any(_word_match(ta[-1], y) for y in tb) or any(_word_match(x, tb[-1]) for x in ta)


def candidates(fighters, recent):
    """Yakın zamanda kabul edilmiş kayıtlardan en az bir ortak dövüşçüsü olanlar."""
    return [r for r in recent
            if any(same_fighter(f, g) for f in fighters for g in r["fighters"])]
