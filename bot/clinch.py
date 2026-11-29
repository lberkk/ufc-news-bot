"""Kabul edilen haberleri Clinch uygulamasının veritabanına gönderir."""
import json
import os
from datetime import datetime, timezone

import requests

CATEGORIES = {"Maç duyurusu": "fight_announcement", "Sakatlık": "injury", "Sonuç": "result"}


def enabled():
    return bool(os.environ.get("CLINCH_API_URL") and os.environ.get("CLINCH_API_KEY"))


def _payload(row):
    payload = {
        "source_url": row["link"],
        "source_name": row["source"],
        "ai_title_tr": row["ai_title"],
        "ai_summary_tr": row["ai_summary"],
        "ai_title_en": row["ai_title_en"],
        "ai_summary_en": row["ai_summary_en"],
        "published_at": _iso(row["published"]),
        "category": CATEGORIES.get(row["category"], "general"),
        "fighter_names": json.loads(row["fighters"] or "[]"),
    }
    if row.get("image_url"):
        payload["image_url"] = row["image_url"]
    return payload


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tweet_payload(row):
    """X gönderisi: tweet_id olduğu için sunucu bunu X akışı tablosuna yazar."""
    return {
        "tweet_id": row["tweet_id"],
        "tweet_url": row["tweet_url"],
        "author_name": row["author_name"],
        "author_username": row["author_username"],
        "author_avatar_url": row.get("author_avatar_url"),
        "ai_title_tr": row["ai_title"],
        "ai_summary_tr": row["ai_summary"],
        "ai_title_en": row["ai_title_en"],
        "ai_summary_en": row["ai_summary_en"],
        "published_at": _iso(row["created_at"]),
        "media_type": row["media_type"] or "none",
        "media_url": row["media_url"],
        "video_url": row.get("video_url"),
        "media_width": row.get("media_width"),
        "media_height": row.get("media_height"),
        "fighter_names": json.loads(row["fighters"] or "[]"),
    }


def send_tweet(row):
    return send(row, _tweet_payload(row))


def send(row, payload=None):
    """'sent', 'rejected' (400: bir daha denenmez) veya None (sonraki koşuda yeniden denenir) döner."""
    headers = {"Content-Type": "application/json", "x-api-key": os.environ["CLINCH_API_KEY"]}
    payload = payload or _payload(row)
    for attempt in range(2):
        try:
            r = requests.post(os.environ["CLINCH_API_URL"], headers=headers, json=payload, timeout=15)
        except requests.RequestException as exc:
            print(f"[clinch] bağlantı hatası: {exc}")
            continue
        if r.status_code in (200, 201):
            return "sent"
        print(f"[clinch] HTTP {r.status_code}: {r.text[:200]}")
        if r.status_code == 400:
            return "rejected"
        if r.status_code < 500:
            return None  # 401 vb.: anahtar düzelince yeniden denenir
    return None
