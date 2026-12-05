"""Қаржы арнасына арналған жартылай автоматты бот.

draft  -> жоба жасап, иесіне Telegram-ға мақұлдауға жібереді
poll   -> батырма басылғанын тексеріп, мақұлданғанды жариялайды
"""
import calendar
import datetime
import html
import os
import re
import sys
import time
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Asia/Almaty")
MARK = "\n———\n"          # жоба мен тақырыпты бөліп тұратын белгі
THREADS_LIMIT = 500
DISCLAIMER = "ℹ️ Білім беру мақсатында, инвестициялық кеңес емес."

TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
OWNER_ID = int(os.environ.get("TELEGRAM_OWNER_ID", "0") or 0)
CHANNEL = os.environ.get("TELEGRAM_CHANNEL") or "@qarjy_sauat"  # арна аты ашық, әдепкі мән кодта тұр
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-3.8-flash"
THREADS_TOKEN = os.environ.get("THREADS_ACCESS_TOKEN", "")
THREADS_USER_ID = os.environ.get("THREADS_USER_ID", "")
START_DATE = os.environ.get("START_DATE", "")

SYSTEM = (
    "Сен қазақстандық қарапайым халыққа арналған қаржы арнасының авторысың. "
    "Тек қазақ тілінде, қарапайым, түсінікті тілмен жаз. Күрделі терминді бірден түсіндір. "
    "Нақты акцияны, компанияны немесе активті сатып алуға/сатуға кеңес БЕРМЕ. "
    "Пайда немесе табыс уәде ЕТПЕ. "
    "Нақты сандарды, лимиттерді, пайыздарды, заң баптарын өзің ойлап таппа: "
    "мәтінде берілмесе, «ресми сайттан тексеріңіз» деп жаз. "
    "Постта көп дегенде 1-2 эмодзи және көп дегенде 2 хэштег болсын. "
    "Тек пост мәтінін қайтар, түсініктеме немесе тырнақша қоспа."
)


def tg(method, **params):
    r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", json=params, timeout=40)
    data = r.json()
    if not data.get("ok"):
        if method == "answerCallbackQuery":
            return None  # кешіккен батырма жауабы ескіреді, бұл қате емес
        raise RuntimeError(f"Telegram {method}: {data.get('description')}")
    return data["result"]


FALLBACK_MODELS = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-2.5-flash-lite"]


def _gemini_call(model, prompt):
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        headers={"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"},
        json={
            "systemInstruction": {"parts": [{"text": SYSTEM}]},
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.7},
        },
        timeout=(10, 60),
    )
    if r.status_code != 200:
        raise RuntimeError(f"Gemini {model} {r.status_code}: {r.text[:150]}")
    parts = r.json()["candidates"][0]["content"]["parts"]
    text = "".join(p.get("text", "") for p in parts).strip()
    if not text:
        raise RuntimeError(f"Gemini {model}: бос жауап")
    return text


def gemini(prompt):
    """Негізгі модель баяу/қолжетімсіз болса, қайталап, қосалқы модельдерге көшеді."""
    models = [GEMINI_MODEL] + [m for m in FALLBACK_MODELS if m != GEMINI_MODEL]
    last = None
    for model in models:
        for attempt in range(2):
            try:
                return _gemini_call(model, prompt)
            except Exception as ex:
                last = ex
                time.sleep(3)
    raise RuntimeError(f"Gemini жауап бермеді: {str(last)[:200]}")


def threads_publish(text):
    base = f"https://graph.threads.net/v1.0/{THREADS_USER_ID}"
    r = requests.post(f"{base}/threads", data={
        "media_type": "TEXT", "text": text, "access_token": THREADS_TOKEN}, timeout=40)
    if r.status_code != 200:
        raise RuntimeError(f"Threads create {r.status_code}: {r.text[:200]}")
    creation_id = r.json()["id"]
    time.sleep(5)
    r = requests.post(f"{base}/threads_publish", data={
        "creation_id": creation_id, "access_token": THREADS_TOKEN}, timeout=40)
    if r.status_code != 200:
        raise RuntimeError(f"Threads publish {r.status_code}: {r.text[:200]}")


def notify(text):
    tg("sendMessage", chat_id=OWNER_ID, text=text[:4000])


DRAFT_IDS = []  # осы іске қосуда жіберілген жоба хабарламалары


def keyboard():
    return {"inline_keyboard": [
        [{"text": "✅ Telegram + Threads", "callback_data": "both"}],
        [{"text": "📨 Тек Telegram", "callback_data": "tg"},
         {"text": "❌ Өткізу", "callback_data": "skip"}],
    ]}


def send_draft(header, post):
    over = len(post) - THREADS_LIMIT
    warn = f"\n⚠️ Threads үшін {over} таңба артық. Қысқартып, осы хабарламаға жауап беріңіз." if over > 0 else ""
    text = f"{header} · {len(post)}/{THREADS_LIMIT} таңба{warn}{MARK}{post}"
    res = tg("sendMessage", chat_id=OWNER_ID, text=text, reply_markup=keyboard())
    DRAFT_IDS.append(res["message_id"])
    return res["message_id"]


# ---------- жоба жасау ----------

def clean(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def fetch_news(hours=30):
    import feedparser  # тек жаңалық режимінде керек
    path = os.path.join(os.path.dirname(__file__), "feeds.txt")
    urls = [l.strip() for l in open(path, encoding="utf-8") if l.strip() and not l.startswith("#")]
    cutoff = time.time() - hours * 3600
    items = []
    for url in urls:
        try:
            feed = feedparser.parse(url)
        except Exception:
            continue
        for e in feed.entries[:10]:
            t = e.get("published_parsed") or e.get("updated_parsed")
            if t and calendar.timegm(t) < cutoff:
                continue
            items.append({"title": clean(e.get("title")), "link": e.get("link", ""),
                          "summary": clean(e.get("summary"))[:500]})
    return items[:15]


def shorten_to(post, limit):
    if len(post) <= limit:
        return post
    return gemini(f"Мына постты мағынасын сақтап, {limit} таңбадан қысқа етіп қайта жаз:\n\n{post}")


def make_draft():
    from plan import PLAN, INVEST_FROM_DAY
    if not START_DATE:
        raise SystemExit("START_DATE орнатылмаған")
    now = datetime.datetime.now(TZ)
    morning = now.hour < 14
    day = (now.date() - datetime.date.fromisoformat(START_DATE)).days
    if day < 0:
        print("Әлі басталмады")
        return
    slot = "таңертең" if morning else "кеш"

    if day < len(PLAN):
        topic = PLAN[day][0 if morning else 1]
        extra = DISCLAIMER if day >= INVEST_FROM_DAY else ""
        limit = THREADS_LIMIT - len(extra) - 20
        post = gemini(
            f"Тақырып: {topic}\n"
            f"Формат: {'қысқа оқу сабағы' if morning else 'қысқа кешкі пост (кеңес/миф/сұрақ-жауап/мысал/тест)'}.\n"
            f"Ұзындығы: {limit} таңбадан аспасын."
        )
        post = shorten_to(post, limit)
        if extra:
            post += "\n\n" + extra
        send_draft(f"📝 {day + 1}-күн, {slot}: {topic}", post)
        return

    # жаңалық режимі
    items = fetch_news()
    if not items:
        notify("ℹ️ Жаңалық режимі: feeds.txt-ке RSS сілтемелерін қосыңыз немесе соңғы 30 сағатта жаңалық болмады.")
        return
    listing = "\n".join(f"{i + 1}. {it['title']} — {it['summary']}" for i, it in enumerate(items))
    pick = gemini(
        "Төмендегі жаңалықтардан Қазақстандағы қарапайым адамға ең пайдалысын (қаржы, ақша, инвестиция) таңда. "
        f"Тек бір санды жаз.\n\n{listing}"
    )
    m = re.search(r"\d+", pick)
    idx = int(m.group()) - 1 if m else 0
    item = items[idx if 0 <= idx < len(items) else 0]
    tail = f"\n\nДереккөз: {item['link']}\n{DISCLAIMER}"
    limit = THREADS_LIMIT - len(tail) - 20
    if morning:
        task = "Осы жаңалықты қарапайым тілмен қысқаша айтып бер."
    else:
        task = "Осы жаңалықты түсіну үшін қажет бір қаржы ұғымын қарапайым тілмен түсіндір."
    post = gemini(
        f"{task}\nЖаңалық: {item['title']}. {item['summary']}\n"
        f"Тек осы мәтіндегі фактілерді қолдан. Ұзындығы: {max(limit, 120)} таңбадан аспасын."
    )
    post = shorten_to(post, max(limit, 120)) + tail
    send_draft(f"📰 Жаңалық, {slot}", post)


# ---------- мақұлдауды күту ----------

WAIT_MINUTES = int(os.environ.get("WAIT_MINUTES") or 20)


def wait_for_approval():
    """Жобаны жібергеннен кейін батырма басылғанша күтіп, басқан бойда жариялайды."""
    deadline = time.time() + WAIT_MINUTES * 60
    offset = None
    finished = None
    while time.time() < deadline and finished is None:
        params = {"timeout": 25, "allowed_updates": ["callback_query", "message"]}
        if offset:
            params["offset"] = offset
        try:
            updates = tg("getUpdates", **params)
        except Exception as ex:
            print(f"getUpdates error: {ex}")
            time.sleep(5)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            try:
                if "callback_query" in u:
                    mid = handle_callback(u["callback_query"])
                    if mid in DRAFT_IDS and finished is None:
                        finished = mid
                elif "message" in u:
                    handle_message(u["message"])
            except Exception as ex:
                print(f"error: {ex}")
                try:
                    notify(f"⚠️ Қате: {ex}")
                except Exception:
                    pass
    if offset:
        try:
            tg("getUpdates", offset=offset, timeout=0)  # өңделгенді растау
        except Exception:
            pass
    for mid in DRAFT_IDS:
        if mid != finished:
            try:
                tg("editMessageReplyMarkup", chat_id=OWNER_ID, message_id=mid,
                   reply_markup={"inline_keyboard": []})
            except Exception:
                pass
    if finished is None:
        notify(f"⏰ {WAIT_MINUTES} минут күттім, батырма басылмады. Жоба жарияланбады. "
               "Келесі жоба кестеде келеді немесе Actions → Run workflow арқылы жаңасын жасаңыз.")


def cmd_draft():
    make_draft()
    if DRAFT_IDS:
        wait_for_approval()


# ---------- мақұлдауды өңдеу ----------

def finish(msg, status, buttons=None):
    body = msg.get("text", "")
    post = body.split(MARK, 1)[1] if MARK in body else body
    tg("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
       text=f"{status}{MARK}{post}", reply_markup={"inline_keyboard": buttons or []})


def handle_callback(cq):
    if cq["from"]["id"] != OWNER_ID:
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        return
    msg = cq["message"]
    text = msg.get("text", "")
    if MARK not in text:
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        notify("⚠️ Батырма басылды, бірақ жоба хабарламасының пішімі танылмады. Жаңа жоба жасап көріңіз.")
        return
    post = text.split(MARK, 1)[1].strip()
    action = cq["data"]

    if action == "skip":
        tg("answerCallbackQuery", callback_query_id=cq["id"], text="Өткізілді")
        finish(msg, "❌ Өткізілді")
        return msg["message_id"]
    if action in ("both", "threads") and len(post) > THREADS_LIMIT:
        tg("answerCallbackQuery", callback_query_id=cq["id"], show_alert=True,
           text=f"Threads үшін {len(post) - THREADS_LIMIT} таңба артық. Қысқартып, жауап беріңіз.")
        return

    tg("answerCallbackQuery", callback_query_id=cq["id"], text="Жариялануда...")
    if action in ("both", "tg"):
        tg("sendMessage", chat_id=CHANNEL, text=post)
    if action in ("both", "threads"):
        try:
            threads_publish(post)
        except Exception as ex:
            retry = [[{"text": "🔁 Threads-ке қайта жіберу", "callback_data": "threads"}]]
            note = "✅ Telegram-ға жарияланды, " if action == "both" else ""
            finish(msg, f"{note}⚠️ Threads қатесі: {ex}", retry)
            return
    done = {"both": "✅ Telegram + Threads", "tg": "✅ Telegram", "threads": "✅ Threads"}[action]
    finish(msg, f"{done}: жарияланды")
    return msg["message_id"]


def handle_message(m):
    """Иесі жобаға жауап жазса, сол мәтін жаңа жоба болады."""
    if m.get("from", {}).get("id") != OWNER_ID:
        return
    replied = m.get("reply_to_message") or {}
    if MARK in replied.get("text", "") and m.get("text"):
        send_draft("✏️ Өңделген жоба", m["text"].strip())


def cmd_poll():
    updates = tg("getUpdates", timeout=0, allowed_updates=["callback_query", "message"])
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    clicks = sum(1 for u in updates if "callback_query" in u)
    print(f"updates={len(updates)} clicks={clicks} manual={manual}")
    if manual:
        if clicks:
            notify(f"🔎 Poll іске қосылды: {clicks} батырма басуы табылды, өңделуде.")
        else:
            notify("🔎 Poll іске қосылды, бірақ басылған батырма табылмады. "
                   "Жобадағы батырманы қайта басып, poll-ды тағы іске қосыңыз.")
    last = None
    for u in updates:
        last = u["update_id"]
        try:
            if "callback_query" in u:
                handle_callback(u["callback_query"])
            elif "message" in u:
                handle_message(u["message"])
        except Exception as ex:
            print(f"error: {ex}")
            try:
                notify(f"⚠️ Қате: {ex}")
            except Exception:
                pass
    if last is not None:
        tg("getUpdates", offset=last + 1, timeout=0)  # өңделгенді растау


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "draft":
        try:
            cmd_draft()
        except Exception as ex:
            try:
                notify(f"⚠️ Жоба жасалмады: {str(ex)[:300]}")
            except Exception:
                pass
            raise
    elif cmd == "poll":
        cmd_poll()
    else:
        raise SystemExit("python bot.py draft | poll")
