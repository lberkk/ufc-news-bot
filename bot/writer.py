"""Haberi LLM ile Türkçe posta çevirir. Sağlayıcılar sırayla denenir."""
import json
import os
import re

import anthropic
import requests

SYSTEM = """You write UFC/MMA news for two outlets: a short Turkish post for an X account, and a faithful Turkish translation of the article for a mobile news app.
You will receive the title and summary of an English news article. Rules for all texts:
- Write the Turkish texts in natural, fluent Turkish, in a plain news register.
- Use only information present in the article. Never add facts, dates, results or opinions that are not in it.
- Keep fighter names, event names and numbers exactly as written in the source.
- English headlines and previews describe upcoming fights in the present tense ("clash", "square off", "faces", "defends"). Treat a fight as already finished only if the article states its outcome (who won and how). Otherwise it has not happened yet: write it in the Turkish future tense ("karşılaşacak", "savunacak"), never in the past tense.
- In the X post text, write your own sentences; do not translate the headline word for word.
- No emojis, hashtags, links, exclamation marks or questions.
- The post text must be at most {limit} characters.
- Use exactly these Turkish terms (English = Turkish):
{glossary}
- Keep these terms in English, exactly as written in the source: {keep}.
- Never replace a technique or finish name with a different one; use the name the article uses.
- Apart from the terms kept in English and proper names, do not leave English words in the text (write "efsane", not "legend"; "tecrübeli", not "veteran").
- Give judges' scores only together with who they favored; if unsure, state only the decision type.
- Set skip=true if the article is not about the UFC or UFC fighters (skip PFL, Bellator, ONE and other promotions unless a UFC fighter or the UFC itself is central to the story).
- Reaction and opinion articles: statements by current or former UFC fighters named in the article count as new facts. Write who said what, naming them, and do not restate the result. Set skip=true if the reactions or opinions are those of journalists, the site's staff, analysts or fans (columns, analysis pieces, staff roundtables).
- title: a short Turkish headline for the app (at most 70 characters) that condenses the article's title. Keep the key facts (who, what, event); drop secondary details. Do not add information.
- title_en: the same short headline in English (at most 70 characters), condensed from the original title. Do not add information.
- summary: a faithful Turkish translation of the full article text, paragraph by paragraph and sentence by sentence. Do not summarize, shorten, merge, reorder, add, comment or interpret: every sentence of the source appears once, with the same meaning, in the same order. Keep the same paragraph breaks (separate paragraphs with a blank line). Translate quotes as quotes. Natural Turkish word order is fine, but the content must stay identical. The glossary, names, numbers and tense rules apply; the character limit does not.
- fighters: the full names of the fighters the article mentions, exactly as written in the source.
- When skip is true, leave text, title, title_en and summary empty.

Examples of the expected post style:
- "Fighter A, UFC 400'de hafif sıklet kemeri için Fighter B ile karşılaşacak. Maç, 12 Aralık'taki etkinliğin ana karşılaşması olacak."
- "Fighter C, dizinden sakatlandığı için cumartesi günkü maçından çekildi. UFC, yerine geçecek isim için arayışta."

Return only this JSON:
{{"skip": false, "category": "Maç duyurusu|Sonuç|Sakatlık|Transfer|Açıklama|Diğer", "text": "...", "title": "...", "title_en": "...", "summary": "...", "fighters": ["..."]}}"""


TWEET_SYSTEM = """You prepare posts from MMA news accounts on X for a mobile news app in Turkish and in English.
You will receive the text of one post. The post text itself is shown in the app as the summary in its own language;
you write the headlines and the translation. Rules:
- Use only information present in the post. Never add facts, dates, results or opinions that are not in it.
- Keep fighter names, event names and numbers exactly as written in the post.
- Treat a fight as already finished only if the post states its outcome; otherwise write it in the future tense.
- Write Turkish in natural, fluent Turkish, in a plain news register. Use exactly these Turkish terms (English = Turkish):
{glossary}
- Keep these terms in English, exactly as written in the source: {keep}.
- No emojis, hashtags, links, exclamation marks or questions in the headlines.
- lang: the language of the post as a two-letter code ("tr", "en", ...).
- title: a short headline in Turkish (at most 70 characters), even if the post is in another language. title_en: the same headline in English (at most 70 characters).
- If the post is marked as short, the headline is the post itself, only lightly edited (fix punctuation, drop "SON DAKİKA"-style labels, drop hashtag signs); do not expand it. title is this headline in Turkish (translate it if the post is not in Turkish); title_en is it in English.
- text_tr: a faithful Turkish translation of the full post, sentence by sentence; leave it empty if the post is in Turkish.
- text_en: a faithful English translation of the full post, sentence by sentence; leave it empty if the post is in English.
- fighters: the full names of the fighters the post mentions, as written in the post.
- ad: true if the post is an advertisement or promotion rather than news: discount or campaign codes, subscription offers,
  sponsored products, betting/odds promotions, giveaways, merchandise or the account promoting its own channels.
  A post that reports news about a broadcaster or a deal (for example "S Sport will broadcast UFC") is news, not an ad.

Return only this JSON:
{{"lang": "tr", "title": "...", "title_en": "...", "text_tr": "", "text_en": "...", "fighters": ["..."], "ad": false}}"""


class LLMError(Exception):
    pass


def _call_anthropic(provider, messages):
    key = os.environ.get(provider["key_env"], "")
    if not key:
        raise LLMError(f"{provider['key_env']} tanımlı değil")
    client = anthropic.Anthropic(api_key=key, timeout=180.0, max_retries=1)
    try:
        r = client.messages.create(
            model=provider["model"],
            max_tokens=16000,
            system=messages[0]["content"],
            messages=messages[1:],
            output_config={"effort": "low"},
        )
    except (anthropic.APIStatusError, anthropic.APIConnectionError) as exc:
        raise LLMError(f"{type(exc).__name__}: {exc}") from exc
    if r.stop_reason == "refusal":
        raise LLMError("model yanıt vermeyi reddetti")
    return next((b.text for b in r.content if b.type == "text"), "")


def _call(provider, messages):
    if provider.get("type") == "anthropic":
        return _call_anthropic(provider, messages)
    key = os.environ.get(provider["key_env"], "")
    if not key:
        raise LLMError(f"{provider['key_env']} tanımlı değil")
    body = {"model": provider["model"], "messages": messages, "temperature": 0.3}
    if provider.get("reasoning_effort"):
        body["reasoning_effort"] = provider["reasoning_effort"]
    r = requests.post(
        provider["base_url"].rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {key}"}, json=body, timeout=180,
    )
    if r.status_code != 200:
        raise LLMError(f"HTTP {r.status_code}: {r.text[:200]}")
    return r.json()["choices"][0]["message"]["content"]


def _parse(raw):
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        raise LLMError("JSON bulunamadı")
    return json.loads(m.group(0), strict=False)


def _app_fields(data, item):
    fields = {k: (data.get(k) or "").strip() for k in ("title", "summary")}
    if "http" in " ".join(fields.values()).lower():
        return None
    # İngilizce: başlık LLM ile kısaltılmış, metin kaynaktaki gibi.
    fields["title_en"] = (data.get("title_en") or "").strip() or item["title"]
    fields["summary_en"] = (item.get("body") or item.get("summary") or "").strip()
    if not all(fields.values()):
        return None
    fighters = [f.strip() for f in data.get("fighters") or [] if isinstance(f, str) and f.strip()]
    return {**fields, "fighters": fighters, "category": data.get("category") or "Diğer"}


def write_post(item, cfg, call=_call):
    """Sonuç sözlüğü döner: {"status": "ok"|"skipped", "text", "category", "title", "summary", "title_en", "summary_en", "fighters"}."""
    limit = cfg["max_chars"]
    glossary = "\n".join(f"  {en} = {tr}" for en, tr in cfg.get("glossary", {}).items())
    keep = ", ".join(cfg.get("keep_english", []))
    messages = [
        {"role": "system", "content": SYSTEM.format(limit=limit, glossary=glossary, keep=keep)},
        {"role": "user", "content": f"Title: {item['title']}\nSummary: {item['summary']}\nArticle text (translate this fully for summary):\n{item.get('body', '')}"},
    ]
    last = None
    for provider in cfg["providers"]:
        for attempt in range(2):
            try:
                data = _parse(call(provider, messages))
            except (LLMError, ValueError, KeyError, requests.RequestException) as exc:
                last = f"{provider['name']}: {exc}"
                print(f"[llm] {last}")
                break  # bu sağlayıcı çalışmıyor, sıradakine geç
            if data.get("skip"):
                return {"status": "skipped"}
            app = _app_fields(data, item)
            text = (data.get("text") or "").strip()
            post_ok = text and len(text) <= limit and "http" not in text.lower()
            if app and post_ok:
                return {"status": "ok", "text": text, **app}
            if not app:
                last = f"{provider['name']}: başlık veya çeviri eksik"
                fix = "The title or summary is missing or contains a link. Fill both and return the same JSON format."
            else:
                last = f"{provider['name']}: geçersiz post ({len(text)} karakter)"
                fix = f"The post text exceeds {limit} characters or contains a link. Shorten it and return the same JSON format."
            print(f"[llm] {last}")
            messages = messages[:2] + [
                {"role": "assistant", "content": json.dumps(data, ensure_ascii=False)},
                {"role": "user", "content": fix},
            ]
    raise LLMError(f"Hiçbir sağlayıcı sonuç vermedi. Son hata: {last}")


def write_tweet(tweet, cfg, brief=False, call=_call):
    """X gönderisinden uygulama alanlarını üretir: {"title", "summary", "title_en", "summary_en", "fighters", "ad"}.

    Özet, gönderinin kendi dilinde gönderi metninin kendisidir; diğer dil LLM çevirisidir."""
    glossary = "\n".join(f"  {en} = {tr}" for en, tr in cfg.get("glossary", {}).items())
    keep = ", ".join(cfg.get("keep_english", []))
    note = " (short)" if brief else ""
    messages = [
        {"role": "system", "content": TWEET_SYSTEM.format(glossary=glossary, keep=keep)},
        {"role": "user", "content": f"Account: {tweet['author_name']} (@{tweet['author_username']})\nPost{note}:\n{tweet['text']}"},
    ]
    last = None
    for provider in cfg["providers"]:
        msgs = messages
        for attempt in range(2):
            try:
                data = _parse(call(provider, msgs))
            except (LLMError, ValueError, KeyError, requests.RequestException) as exc:
                last = f"{provider['name']}: {exc}"
                print(f"[llm] {last}")
                break  # bu sağlayıcı çalışmıyor, sıradakine geç
            lang = (data.get("lang") or "").strip().lower()
            fields = {
                "title": (data.get("title") or "").strip(),
                "title_en": (data.get("title_en") or "").strip(),
                "summary": tweet["text"] if lang == "tr" else (data.get("text_tr") or "").strip(),
                "summary_en": tweet["text"] if lang == "en" else (data.get("text_en") or "").strip(),
            }
            llm_text = " ".join(v for k, v in fields.items() if v != tweet["text"])
            # Türkçe olmayan gönderide Türkçe başlık İngilizce başlıkla aynıysa büyük ihtimalle çevrilmemiştir.
            # Yalnızca ilk denemede itiraz edilir: "A vs B" gibi başlıklar iki dilde gerçekten aynı olabilir.
            untranslated = (attempt == 0 and lang != "tr"
                            and fields["title"].casefold() == fields["title_en"].casefold())
            if all(fields.values()) and "http" not in llm_text.lower() and not untranslated:
                fighters = [f.strip() for f in data.get("fighters") or [] if isinstance(f, str) and f.strip()]
                return {**fields, "fighters": fighters, "ad": data.get("ad") is True}
            if untranslated:
                last = f"{provider['name']}: Türkçe başlık çevrilmemiş"
                fix = "title must be in Turkish; it is currently the same as title_en. Translate it and return the same JSON format."
            else:
                last = f"{provider['name']}: başlık veya çeviri eksik"
                fix = "A headline or translation is missing or contains a link. Fill all fields and return the same JSON format."
            print(f"[llm] {last}")
            msgs = messages + [
                {"role": "assistant", "content": json.dumps(data, ensure_ascii=False)},
                {"role": "user", "content": fix},
            ]
    raise LLMError(f"Hiçbir sağlayıcı sonuç vermedi. Son hata: {last}")


DEDUP_SYSTEM = """You check a news app for duplicate stories about MMA.
You will receive a NEW post and a numbered list of EARLIER stories that mention at least one of the same fighters.
Decide whether the NEW post reports the same information as any EARLIER story, even if worded differently or in another language.
- duplicate=true: the NEW post gives the same fact, result, announcement or the same quote/statement as an earlier story, and adds nothing important.
- duplicate=false: the NEW post gives different information, even if it is about the same fighter, the same event or the same interview (for example a different quote from the same interview).

Return only this JSON:
{"duplicate": true, "of": 1}"""


def same_story(new, candidates, cfg, call=_call):
    """Yeni gönderi, adaylardan biriyle aynı bilgiyi mi veriyor? Sağlayıcıların hepsi başarısızsa False
    (gönderi kaybolmasın)."""
    earlier = "\n\n".join(
        f"{i}. {c['title_en']}\n{c['summary_en'][:600]}" for i, c in enumerate(candidates, 1))
    messages = [
        {"role": "system", "content": DEDUP_SYSTEM},
        {"role": "user", "content": f"NEW:\n{new['title_en']}\n{new['summary_en'][:600]}\n\nEARLIER:\n{earlier}"},
    ]
    for provider in cfg["providers"]:
        try:
            data = _parse(call(provider, messages))
        except (LLMError, ValueError, KeyError, requests.RequestException) as exc:
            print(f"[llm] tekrar kontrolü, {provider['name']}: {exc}")
            continue
        return data.get("duplicate") is True
    print("[llm] tekrar kontrolü yapılamadı; gönderi kabul edildi")
    return False
