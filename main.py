"""UFC haber botu: RSS -> filtre -> Türkçe post -> X (veya drafts.md); X hesaplarının gönderileri -> Clinch uygulaması."""
import sys
import time
from datetime import datetime

import yaml

from bot import clinch, feeds, images, publish, store, telegram, writer, xfeed, xvideo


def process_new(cfg, db, fetched):
    """Yeni haberleri filtreler ve LLM ile yazar. Kabul edilenler X kuyruğuna girer."""
    cutoff = time.time() - cfg["max_age_hours"] * 3600
    # Eskiden yeniye işlenir.
    candidates = sorted(
        (i for _, items in fetched for i in items if i["published"] >= cutoff),
        key=lambda i: i["published"],
    )
    done = 0
    for item in candidates:
        if done >= cfg.get("max_process_per_run", 10):
            break
        if db.seen(item["link"]):
            continue
        low = item["title"].lower()
        if any(k in low for k in cfg["exclude_keywords"]):
            db.record(item, "filtered")
            continue
        if db.similar(item["title"], cfg.get("similarity_window_hours", 48), cfg.get("similarity_threshold", 0.7)):
            db.record(item, "duplicate")
            print(f"[tekrar] benzer başlık, elendi: {item['title'][:70]}")
            continue
        item["body"] = item.get("body") or feeds.fetch_article(item["link"])
        try:
            result = writer.write_post(item, cfg["llm"], db.recent_posts())
        except writer.LLMError as exc:
            print(f"[llm] {exc}")
            return  # kota bitti veya servis yok; haber sonraki çalıştırmada yeniden denenir
        done += 1
        if result["status"] != "ok":
            db.record(item, result["status"])
            if result["status"] == "duplicate":
                print(f"[tekrar] LLM: yeni bilgi yok, elendi: {item['title'][:70]}")
            continue
        images.find_url(item)
        db.record(item, "queued", result)
        print(f"[yeni] {result['text'].splitlines()[0][:80]}")
        tg = cfg.get("telegram", {})
        if tg.get("enabled"):
            video = xvideo.find_video(item.get("html"), tg.get("only_video", True))
            if video and not db.video_used(video):
                db.set_video(item["link"], video)
                print(f"[xvideo] {video}")


def refresh_avatar(account, xf, db):
    """Hesabın profil fotoğrafını avatar_refresh_days günde bir okur (yeni hesapta hemen)."""
    user = account["username"]
    last = float(db.get_kv(f"avatar_at:{user}") or 0)
    if time.time() - last < xf.get("avatar_refresh_days", 30) * 86400:
        return
    try:
        url = xfeed.fetch_avatar(account)
    except Exception as exc:  # okunamazsa eski adres kalır, sonraki koşuda yeniden denenir
        print(f"[xfeed] @{user} profil fotoğrafı okunamadı: {exc}")
        return
    if url:
        db.set_kv(f"avatar:{user}", url)
    db.set_kv(f"avatar_at:{user}", str(time.time()))
    print(f"[xfeed] @{user} profil fotoğrafı güncellendi.")


def process_x_feed(cfg, db):
    """X hesaplarının yeni gönderilerini okur, LLM ile yazar; yalnızca uygulamaya gider."""
    xf = cfg.get("x_feed", {})
    if not xf.get("enabled"):
        return
    for account in xf.get("accounts", []):
        refresh_avatar(account, xf, db)
        key = f"since_id:{account['username']}"
        try:
            tweets, newest = xfeed.fetch(account, db.get_kv(key), xf)
        except Exception as exc:  # X okuma hatası diğer adımları durdurmasın
            print(f"[xfeed] @{account['username']} okunamadı: {exc}")
            continue
        db.add_tweets(tweets)
        if newest:
            db.set_kv(key, newest)
        print(f"[xfeed] @{account['username']}: {len(tweets)} yeni gönderi")
    recent = db.recent_for_dedup(xf.get("dedup_minutes", 180))
    for t in db.tweets_pending(xf.get("max_process_per_run", 20)):
        t["text"] = xfeed.clean(t["text"])
        if xfeed.letters(t["text"]) < xf.get("min_letters", 25):
            db.set_tweet(t["tweet_id"], "short")  # emoji, tek kelime vb.; haber çıkmaz, LLM'e sorulmaz
            continue
        brief = len(t["text"]) < xf.get("brief_chars", 100)
        try:
            result = writer.write_tweet(t, cfg["llm"], brief)
        except writer.LLMError as exc:
            print(f"[llm] {exc}")
            return  # kalanlar sonraki koşuda yeniden denenir (X'ten tekrar okunmaz)
        if result["ad"]:
            db.set_tweet(t["tweet_id"], "ad", result)
            print(f"[xfeed] reklam, elendi: {result['title'][:60]}")
            continue
        cands = xfeed.candidates(result["fighters"], recent)
        if cands and writer.same_story(result, cands, cfg["llm"]):
            db.set_tweet(t["tweet_id"], "duplicate", result)
            print(f"[xfeed] tekrar, elendi: {result['title'][:60]}")
            continue
        db.set_tweet(t["tweet_id"], "ok", result)
        if result["fighters"]:
            recent.append({k: result[k] for k in ("fighters", "title_en", "summary_en")})
        print(f"[xfeed] {result['title'][:80]}")


def send_to_telegram(cfg, db):
    """Videolu haberlerin metnini ve alıntılanacak X linkini Telegram'a gönderir."""
    tg = cfg.get("telegram", {})
    if not tg.get("enabled"):
        return
    if not telegram.enabled():
        print("[telegram] TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID tanımlı değil, gönderilmiyor.")
        return
    sent = 0
    for row in db.tg_pending(tg.get("per_run", 5)):
        link = row["video_url"].rstrip("/") + "/video/1"  # X'te alıntı yerine videoyu gösterir
        if not telegram.send(f"{row['post_text']}\n\n{link}"):
            break  # kalanlar sonraki koşuda gönderilir
        db.set_tg_status(row["link"], "sent")
        sent += 1
    print(f"[telegram] {sent} videolu post gönderildi.")


def send_to_app(cfg, db):
    """Kabul edilen X gönderilerini uygulamaya gönderir (RSS haberleri uygulamaya gitmez)."""
    if not clinch.enabled():
        print("[clinch] CLINCH_API_URL / CLINCH_API_KEY tanımlı değil, uygulamaya gönderilmiyor.")
        return
    tweets = 0
    for row in db.tweets_app_pending(cfg.get("clinch", {}).get("send_per_run", 20)):
        status = clinch.send_tweet(row)
        if status is None:
            break  # sunucu hatası; kalanlar sonraki koşuda gönderilir
        db.set_tweet_app_status(row["tweet_id"], status)
        tweets += status == "sent"
    print(f"[clinch] {tweets} X gönderisi uygulamaya gönderildi.")


def event_windows(cfg):
    """Config'teki etkinlik aralıkları (TSİ) datetime çiftleri olarak."""
    fmt = "%Y-%m-%d %H:%M"
    return [
        (datetime.strptime(s, fmt).replace(tzinfo=store.TZ), datetime.strptime(e, fmt).replace(tzinfo=store.TZ))
        for s, e in cfg.get("event_windows") or []
    ]


def current_event_window(cfg, now):
    """Şu an içinde bulunulan etkinlik aralığı (başlangıç, bitiş); aralık dışındaysa None."""
    return next(((s, e) for s, e in event_windows(cfg) if s <= now < e), None)


def in_event_window(cfg, now):
    """Şu an config'teki etkinlik aralıklarından birinin içinde mi (TSİ)."""
    return current_event_window(cfg, now) is not None


def fetch_feeds(cfg):
    """Feed'leri okur. event_only kaynaklar yalnızca etkinlik aralığında okunur ve yalnızca aralık
    başladıktan sonra yayımlanan haberleri alınır (aralık açılınca eski haberler kuyruğu doldurmasın)."""
    window = current_event_window(cfg, datetime.now(store.TZ))
    active = [f for f in cfg["feeds"] if window or not f.get("event_only")]
    fetched = feeds.fetch_all(active)
    if not window:
        return fetched
    only = {f["name"] for f in active if f.get("event_only")}
    start = window[0].timestamp()
    return [(name, [i for i in items if i["published"] >= start] if name in only else items)
            for name, items in fetched]


def post_to_x(cfg, db):
    """Kuyruktaki haberleri X kurallarına (saat, aralık, günlük limit) göre paylaşır."""
    now = datetime.now(store.TZ)
    event = in_event_window(cfg, now)
    if event:
        daily_limit = cfg.get("event_daily_limit", cfg["daily_limit"])
        max_per_run = cfg.get("event_max_per_run", cfg["max_per_run"])
        gap = 0
        print("Etkinlik saati: saat aralığı ve post arası süre uygulanmıyor.")
    else:
        daily_limit = cfg["daily_limit"]
        max_per_run = cfg["max_per_run"]
        gap = cfg.get("min_minutes_between_posts", 0) * 60
        start, end = cfg.get("active_hours", [0, 24])
        if not start <= now.hour < end:
            print(f"[x] Aktif saatler dışında ({start}:00-{end}:00 TSİ), post atılmıyor.")
            return
        wait = gap - (time.time() - db.last_post_time())
        if wait > 0:
            print(f"[x] Son posttan beri {gap // 60} dakika geçmedi, {int(wait // 60) + 1} dakika daha bekleniyor.")
            return

    cutoff = time.time() - cfg["max_age_hours"] * 3600
    # Etkinlik saatinde eskiden yeniye (sonuçlar sırasıyla), normal günde önce en güncel olan.
    queue = db.queued(cutoff, newest_first=not event)
    # Normal günde etkinlik penceresinde atılan postlar (örn. gece yarısından sonrası) günlük limite sayılmaz.
    exclude = [] if event else [(s.timestamp(), e.timestamp()) for s, e in event_windows(cfg)]
    remaining = daily_limit - db.published_today(exclude)
    done = 0
    for item in queue:
        if done >= max_per_run or remaining <= 0 or (done and gap):
            break  # normal günde koşu başına en fazla bir post (aralık kuralı)
        image, digest = images.prepare(item, cfg, db)
        post_id = publish.publish(item["post_text"], image, item, item["category"])
        db.mark_posted(item["link"], "draft" if post_id == "draft" else "posted", digest, post_id)
        print(f"[x] {post_id}: {item['post_text'].splitlines()[0][:80]}")
        done += 1
        remaining -= 1
    print(f"[x] Bitti: {done} post, kuyrukta {len(queue) - done}, günlük kalan hak {max(remaining, 0)}.")


def main():
    cfg = yaml.safe_load(open("config.yaml", encoding="utf-8"))
    db = store.Store()
    fetched = fetch_feeds(cfg)
    if not any(items for _, items in fetched):
        print("Hiçbir feed'den kayıt gelmedi.")
        sys.exit(1)
    process_new(cfg, db, fetched)
    process_x_feed(cfg, db)
    send_to_app(cfg, db)
    send_to_telegram(cfg, db)
    post_to_x(cfg, db)


if __name__ == "__main__":
    main()
