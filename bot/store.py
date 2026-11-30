"""SQLite durumu: görülen haberler, kuyruk, atılan postlar, uygulama gönderimleri."""
import json
import re
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Istanbul")

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    link TEXT PRIMARY KEY, source TEXT, title TEXT, norm TEXT,
    seen_at REAL, status TEXT, post_text TEXT, image_url TEXT,
    image_hash TEXT, post_id TEXT
);
-- X hesaplarından okunan gönderiler (yalnızca uygulamaya gider).
-- status: pending (LLM bekliyor) | ok | duplicate | ad (reklam) | short (çok kısa/içeriksiz) | error
CREATE TABLE IF NOT EXISTS tweets (
    tweet_id TEXT PRIMARY KEY, tweet_url TEXT, author_name TEXT, author_username TEXT,
    text TEXT, created_at REAL, media_type TEXT, media_url TEXT, seen_at REAL, status TEXT,
    ai_title TEXT, ai_summary TEXT, ai_title_en TEXT, ai_summary_en TEXT, fighters TEXT,
    app_status TEXT
);
-- Hesap başına: en son okunan gönderi kimliği (since_id:<hesap>), profil fotoğrafı (avatar:<hesap>)
-- ve fotoğrafın en son okunduğu zaman (avatar_at:<hesap>).
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""
# Sonradan eklenen sütunlar; eski state.db'ye otomatik eklenir.
NEW_COLUMNS = {
    "published": "REAL", "posted_at": "REAL", "category": "TEXT",
    "ai_title": "TEXT", "ai_summary": "TEXT", "ai_title_en": "TEXT", "ai_summary_en": "TEXT",
    "fighters": "TEXT", "app_status": "TEXT", "video_url": "TEXT", "tg_status": "TEXT",
}
# tweets tablosuna sonradan eklenen sütunlar.
NEW_TWEET_COLUMNS = {"video_url": "TEXT", "media_width": "INTEGER", "media_height": "INTEGER"}
# status: filtered | duplicate | skipped | queued (X sırasında) | posted | draft
ACCEPTED = "('queued','posted','draft')"


def normalize(title):
    return re.sub(r"[^a-z0-9 ]", "", title.lower()).strip()


class Store:
    def __init__(self, path="state.db"):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(items)")}
        for name, kind in NEW_COLUMNS.items():
            if name not in have:
                self.db.execute(f"ALTER TABLE items ADD COLUMN {name} {kind}")
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(tweets)")}
        for name, kind in NEW_TWEET_COLUMNS.items():
            if name not in have:
                self.db.execute(f"ALTER TABLE tweets ADD COLUMN {name} {kind}")
        self.db.commit()

    def seen(self, link):
        return self.db.execute("SELECT 1 FROM items WHERE link=?", (link,)).fetchone() is not None

    def record(self, item, status, result=None):
        """Yeni haberi kaydeder. result: writer.write_post çıktısı (kabul edilen haberlerde)."""
        r = result or {}
        self.db.execute(
            "INSERT OR REPLACE INTO items (link, source, title, norm, seen_at, status, post_text, "
            "image_url, published, category, ai_title, ai_summary, ai_title_en, ai_summary_en, fighters) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (item["link"], item["source"], item["title"], normalize(item["title"]), time.time(),
             status, r.get("text"), item.get("image"), item.get("published"), r.get("category"),
             r.get("title"), r.get("summary"), r.get("title_en"), r.get("summary_en"), json.dumps(r["fighters"], ensure_ascii=False) if "fighters" in r else None),
        )
        self.db.commit()

    def mark_posted(self, link, status, image_hash, post_id):
        self.db.execute(
            "UPDATE items SET status=?, image_hash=?, post_id=?, posted_at=? WHERE link=?",
            (status, image_hash, post_id, time.time(), link),
        )
        self.db.commit()

    def set_app_status(self, link, status):
        self.db.execute("UPDATE items SET app_status=? WHERE link=?", (status, link))
        self.db.commit()

    def set_video(self, link, video_url):
        self.db.execute("UPDATE items SET video_url=? WHERE link=?", (video_url, link))
        self.db.commit()

    def video_used(self, video_url):
        return self.db.execute("SELECT 1 FROM items WHERE video_url=?", (video_url,)).fetchone() is not None

    def set_tg_status(self, link, status):
        self.db.execute("UPDATE items SET tg_status=? WHERE link=?", (status, link))
        self.db.commit()

    def tg_pending(self, limit):
        """Telegram'a gönderilmeyi bekleyen videolu haberler (eskiden yeniye)."""
        rows = self.db.execute(
            "SELECT link, post_text, video_url FROM items "
            "WHERE status='queued' AND video_url IS NOT NULL AND tg_status IS NULL "
            "ORDER BY COALESCE(published, seen_at) LIMIT ?", (limit,),
        )
        return [dict(r) for r in rows]

    def queued(self, since, newest_first):
        """X'e gönderilmeyi bekleyen haberler."""
        order = "DESC" if newest_first else "ASC"
        rows = self.db.execute(
            "SELECT link, source, title, image_url AS image, post_text, category, "
            "COALESCE(published, seen_at) AS published FROM items "
            # Videolu haberler Telegram üzerinden elle paylaşılır; bot X'e ayrıca atmaz.
            f"WHERE status='queued' AND video_url IS NULL AND COALESCE(published, seen_at)>=? ORDER BY COALESCE(published, seen_at) {order}",
            (since,),
        )
        return [dict(r) for r in rows]

    def app_pending(self, limit):
        """Uygulamaya gönderilmeyi bekleyen, alanları dolu haberler (eskiden yeniye)."""
        rows = self.db.execute(
            "SELECT link, source, image_url, category, ai_title, ai_summary, ai_title_en, ai_summary_en, fighters, "
            "COALESCE(published, seen_at) AS published FROM items "
            f"WHERE status IN {ACCEPTED} AND ai_summary_en IS NOT NULL AND app_status IS NULL "
            "ORDER BY COALESCE(published, seen_at) LIMIT ?", (limit,),
        )
        return [dict(r) for r in rows]

    def published_today(self, exclude=()):
        """Türkiye saatiyle bugün gece yarısından beri atılan post sayısı.
        exclude: sayılmayacak (başlangıç, bitiş) epoch aralıkları (örn. etkinlik pencereleri)."""
        now = datetime.now(TZ)
        since = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        rows = self.db.execute(
            "SELECT COALESCE(posted_at, seen_at) FROM items WHERE COALESCE(posted_at, seen_at)>? AND status='posted'", (since,)
        ).fetchall()
        return sum(1 for (t,) in rows if not any(s <= t < e for s, e in exclude))

    def last_post_time(self):
        """Son atılan postun zamanı (epoch); hiç yoksa 0."""
        row = self.db.execute(
            "SELECT MAX(COALESCE(posted_at, seen_at)) FROM items WHERE status='posted'"
        ).fetchone()
        return row[0] or 0

    # ---------- X akışı
    def get_kv(self, key):
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_kv(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, value))
        self.db.commit()

    def add_tweets(self, tweets):
        """Yeni okunan gönderileri LLM sırasına ekler (aynı kimlik ikinci kez eklenmez)."""
        self.db.executemany(
            "INSERT OR IGNORE INTO tweets (tweet_id, tweet_url, author_name, author_username, text, "
            "created_at, media_type, media_url, video_url, media_width, media_height, seen_at, status) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pending')",
            [(t["tweet_id"], t["tweet_url"], t["author_name"], t["author_username"], t["text"],
              t["created_at"], t["media_type"], t["media_url"], t.get("video_url"),
              t.get("media_width"), t.get("media_height"), time.time()) for t in tweets],
        )
        self.db.commit()

    def tweets_pending(self, limit):
        rows = self.db.execute(
            "SELECT * FROM tweets WHERE status='pending' ORDER BY created_at LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    def set_tweet(self, tweet_id, status, result=None):
        r = result or {}
        self.db.execute(
            "UPDATE tweets SET status=?, ai_title=?, ai_summary=?, ai_title_en=?, ai_summary_en=?, "
            "fighters=? WHERE tweet_id=?",
            (status, r.get("title"), r.get("summary"), r.get("title_en"), r.get("summary_en"),
             json.dumps(r["fighters"], ensure_ascii=False) if "fighters" in r else None, tweet_id),
        )
        self.db.commit()

    def recent_for_dedup(self, minutes):
        """Son N dakikada kabul edilen haber ve gönderiler: dövüşçüler, İngilizce başlık ve metin."""
        since = time.time() - minutes * 60
        rows = self.db.execute(
            "SELECT fighters, ai_title_en, ai_summary_en FROM items "
            f"WHERE seen_at>? AND status IN {ACCEPTED} AND fighters IS NOT NULL "
            "UNION ALL SELECT fighters, ai_title_en, ai_summary_en FROM tweets "
            "WHERE seen_at>? AND status='ok' AND fighters IS NOT NULL",
            (since, since),
        )
        out = [{"fighters": json.loads(r[0]), "title_en": r[1] or "", "summary_en": r[2] or ""} for r in rows]
        return [r for r in out if r["fighters"]]

    def tweets_app_pending(self, limit):
        """Uygulamaya gönderilecek gönderiler; hesabın kayıtlı profil fotoğrafıyla birlikte."""
        rows = self.db.execute(
            "SELECT t.*, kv.value AS author_avatar_url FROM tweets t "
            "LEFT JOIN kv ON kv.key = 'avatar:' || t.author_username "
            "WHERE t.status='ok' AND t.app_status IS NULL ORDER BY t.created_at LIMIT ?",
            (limit,))
        return [dict(r) for r in rows]

    def set_tweet_app_status(self, tweet_id, status):
        self.db.execute("UPDATE tweets SET app_status=? WHERE tweet_id=?", (status, tweet_id))
        self.db.commit()

    def image_hash_count(self, h):
        return self.db.execute("SELECT COUNT(*) FROM items WHERE image_hash=?", (h,)).fetchone()[0]
