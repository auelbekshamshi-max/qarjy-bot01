"""Қаржы арнасына арналған жартылай автоматты бот.

draft  -> жоба жасап (сурет-карточка + ресми дереккөзбен), иесіне Telegram-ға мақұлдауға жібереді
poll   -> батырма басылғанын тексеріп, мақұлданғанды жариялайды
"""
import calendar
import datetime
import html
import json
import os
import re
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Asia/Almaty")
MARK = "\n———\n"          # жоба мен тақырыпты бөліп тұратын белгі
THREADS_LIMIT = 500
CAPTION_LIMIT = 1024      # Telegram фото тақырыбының шегі
DISCLAIMER = "ℹ️ Білім беру мақсатында, инвестициялық кеңес емес."
NO_SOURCE_WARN = "⚠️ Ресми дереккөз жоқ: жариялар алдында тексеріңіз"

TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
OWNER_ID = int(os.environ.get("TELEGRAM_OWNER_ID", "0") or 0)
CHANNEL = os.environ.get("TELEGRAM_CHANNEL") or "@qarjy_sauat"  # арна аты ашық, әдепкі мән кодта тұр
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-3.8-flash"
THREADS_TOKEN = os.environ.get("THREADS_ACCESS_TOKEN", "")
THREADS_USER_ID = os.environ.get("THREADS_USER_ID", "")
START_DATE = os.environ.get("START_DATE", "")

HERE = os.path.dirname(os.path.abspath(__file__))
CARDS_DIR = os.path.join(HERE, "cards")
STATE_DIR = os.path.join(HERE, "state")
QUEUE_FILE = os.path.join(STATE_DIR, "queue.json")
SLOTS = [("m", 9, "таңертең"), ("e", 18, "кеш")]   # (белгі, сағат, атауы)
CARD_RE = re.compile(r"🖼 ([\w\-]+)")
REPO = os.environ.get("GITHUB_REPOSITORY", "")          # Actions ішінде өздігінен беріледі
BRANCH = os.environ.get("GITHUB_REF_NAME") or "main"

SYSTEM = (
    "Сен қазақстандық қарапайым халыққа арналған қаржы арнасының авторысың. "
    "Тек қазақ тілінде, қарапайым, түсінікті тілмен жаз. Күрделі терминді бірден түсіндір. "
    "Нақты акцияны, компанияны немесе активті сатып алуға/сатуға кеңес БЕРМЕ. "
    "Пайда немесе табыс уәде ЕТПЕ. "
    "Нақты сандарды, лимиттерді, пайыздарды, заң баптарын өзің ойлап таппа: "
    "мәтінде берілмесе, «ресми сайттан тексеріңіз» деп жаз. "
    "Дереккөз сілтемесін өзің жазба, оны бот соңына өзі қосады. "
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


def tg_photo(chat_id, path, caption="", reply_markup=None):
    """Суретті файл ретінде жүктеп жібереді (хостинг керек емес)."""
    data = {"chat_id": chat_id}
    if caption:
        data["caption"] = caption[:CAPTION_LIMIT]
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup)
    with open(path, "rb") as f:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto",
                          data=data, files={"photo": f}, timeout=60)
    res = r.json()
    if not res.get("ok"):
        raise RuntimeError(f"Telegram sendPhoto: {res.get('description')}")
    return res["result"]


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


# ---------- сурет-карточка ----------

def card_path(name):
    return os.path.join(CARDS_DIR, f"{name}.jpg")


def card_url(name):
    """Threads суретті осы ашық сілтеме арқылы алады (репо public болуы керек)."""
    return f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/cards/{name}.jpg" if REPO else ""


def _git(*args):
    return subprocess.run(["git", *args], cwd=HERE, capture_output=True, text=True, timeout=90)


def push_cards(message):
    """Жаңа карточканы репоға жүктейді, сонда Threads оны ашық сілтемемен ала алады."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    try:
        cutoff = (datetime.date.today() - datetime.timedelta(days=14)).isoformat()
        os.makedirs(CARDS_DIR, exist_ok=True)
        os.makedirs(STATE_DIR, exist_ok=True)
        for fn in os.listdir(CARDS_DIR):  # 14 күннен ескі карточкаларды өшіреміз
            if fn[:10] < cutoff:
                os.remove(os.path.join(CARDS_DIR, fn))
        _git("config", "user.name", "qarjy-bot")
        _git("config", "user.email", "bot@users.noreply.github.com")
        _git("add", "-A", "cards", "state")
        if _git("diff", "--staged", "--quiet").returncode == 0:
            return
        _git("commit", "-m", message)
        res = _git("push")
        if res.returncode != 0:
            _git("pull", "--rebase", "--autostash")
            res = _git("push")
        if res.returncode != 0:
            print("git push қатесі:", res.stderr[-300:])
    except Exception as ex:
        print(f"push_cards қатесі: {ex}")


SCENES = [  # (кілт сөздер, сурет сахнасы) — LLM керек емес, токен жұмсалмайды
    (("депозит", "жинақ", "сақта"), "a glass piggy bank filled with gold coins on a growing stack of coins"),
    (("инфляция", "баға"), "a shopping basket shrinking next to a rising price chart arrow"),
    (("несие", "кредит", "карта", "борыш", "қарыз"), "a credit card and a heavy chain with a padlock, calculator nearby"),
    (("пирамида", "алаяқ", "фишинг", "алдау", "қауіп"), "a magnifying glass over a warning shield, a mouse trap with a coin"),
    (("инвест", "акция", "облигация", "биржа", "табыс"), "a green growing plant sprouting from gold coins, upward chart"),
    (("бюджет", "шығын", "жоспар", "жазып"), "a notebook with checklist, calculator, coins and a pen on a desk"),
    (("ақша",), "a stack of gold coins and a wallet on a table"),
]


def scene_for(title):
    t = title.lower()
    for keys, scene in SCENES:
        if any(k in t for k in keys):
            return scene
    return "a wallet, gold coins and a small plant on a clean table"


def ai_image(name, title):
    """Тегін сурет генераторы (Pollinations, кілтсіз). Сәтсіз болса False -> карточка."""
    import urllib.parse
    from io import BytesIO
    from PIL import Image
    prompt = (f"{scene_for(title)}, personal finance illustration, modern flat 3D style, deep navy blue "
              "background with gold accents, soft light, centered, clean, no text, no letters, no logo")
    url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt)
           + f"?width=1080&height=1080&nologo=true&model=flux&seed={abs(hash(name)) % 100000}")
    for attempt in range(2):
        try:
            r = requests.get(url, timeout=(10, 90))
            if r.status_code != 200 or "image" not in r.headers.get("content-type", ""):
                raise RuntimeError(f"{r.status_code}")
            img = Image.open(BytesIO(r.content)).convert("RGB").resize((1080, 1080))
            os.makedirs(CARDS_DIR, exist_ok=True)
            img.save(card_path(name), "JPEG", quality=90)
            return True
        except Exception as ex:
            print(f"AI сурет жасалмады: {str(ex)[:120]}")
            time.sleep(4)
    return False


def build_card(name, title, kicker, source_label=""):
    """Алдымен Gemini суретін, болмаса Pillow карточкасын жасайды; сәтсіз болса None."""
    if ai_image(name, title):
        return name
    try:
        from card import make_card
        make_card(card_path(name), title, kicker, CHANNEL, source_label)
        return name
    except Exception as ex:
        print(f"Карточка жасалмады: {ex}")
        return None


# ---------- Threads ----------

def _threads_once(text, image_url=None):
    base = f"https://graph.threads.net/v1.0/{THREADS_USER_ID}"
    data = {"media_type": "IMAGE" if image_url else "TEXT", "text": text, "access_token": THREADS_TOKEN}
    if image_url:
        data["image_url"] = image_url
    r = requests.post(f"{base}/threads", data=data, timeout=40)
    if r.status_code != 200:
        raise RuntimeError(f"Threads create {r.status_code}: {r.text[:200]}")
    cid = r.json()["id"]
    for _ in range(14):  # контейнер дайын болғанша күтеміз
        time.sleep(5)
        s = requests.get(f"https://graph.threads.net/v1.0/{cid}",
                         params={"fields": "status,error_message", "access_token": THREADS_TOKEN},
                         timeout=30).json()
        st = s.get("status")
        if st == "FINISHED" or st is None:
            break
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Threads контейнер {st}: {s.get('error_message', '')[:150]}")
    r = requests.post(f"{base}/threads_publish", data={
        "creation_id": cid, "access_token": THREADS_TOKEN}, timeout=40)
    if r.status_code != 200:
        raise RuntimeError(f"Threads publish {r.status_code}: {r.text[:200]}")


def threads_publish(text, card=None):
    """Суретпен жариялайды; сурет өтпесе, мәтінмен жариялап, соны хабарлайды. Ескертпе жолын қайтарады."""
    if card and REPO:
        try:
            _threads_once(text, card_url(card))
            return ""
        except Exception as ex:
            note = f"Threads-те суретсіз жарияланды (сурет қатесі: {str(ex)[:120]})"
            _threads_once(text)
            return note
    _threads_once(text)
    return ""


def channel_publish(post, card=None):
    path = card_path(card) if card else None
    if path and os.path.exists(path):
        if len(post) <= CAPTION_LIMIT:
            tg_photo(CHANNEL, path, post)
        else:
            tg_photo(CHANNEL, path)
            tg("sendMessage", chat_id=CHANNEL, text=post)
    else:
        tg("sendMessage", chat_id=CHANNEL, text=post)


def notify(text):
    tg("sendMessage", chat_id=OWNER_ID, text=text[:4000])


DRAFT_IDS = []  # осы іске қосуда жіберілген жоба хабарламалары


def keyboard():
    return {"inline_keyboard": [
        [{"text": "✅ Telegram + Threads", "callback_data": "both"}],
        [{"text": "📨 Тек Telegram", "callback_data": "tg"},
         {"text": "❌ Өткізу", "callback_data": "skip"}],
    ]}


def send_draft(header, post, card=None, warn_source=False):
    over = len(post) - THREADS_LIMIT
    warn = f"\n⚠️ Threads үшін {over} таңба артық. Қысқартып, осы хабарламаға жауап беріңіз." if over > 0 else ""
    if warn_source:
        warn += f"\n{NO_SOURCE_WARN}"
    marker = f" · 🖼 {card}" if card else ""
    text = f"{header} · {len(post)}/{THREADS_LIMIT} таңба{marker}{warn}{MARK}{post}"
    if card and os.path.exists(card_path(card)) and len(text) <= CAPTION_LIMIT:
        res = tg_photo(OWNER_ID, card_path(card), text, keyboard())
    else:
        res = tg("sendMessage", chat_id=OWNER_ID, text=text, reply_markup=keyboard())
    DRAFT_IDS.append(res["message_id"])
    return res["message_id"]


# ---------- жоба жасау ----------

def clean(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def fetch_news(hours=30):
    import feedparser  # тек жаңалық режимінде керек
    path = os.path.join(HERE, "feeds.txt")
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


def domain(url):
    m = re.match(r"https?://(?:www\.)?([^/]+)", url or "")
    return m.group(1) if m else ""


def make_draft():
    from plan import PLAN, INVEST_FROM_DAY
    from sources import find_source
    if not START_DATE:
        raise SystemExit("START_DATE орнатылмаған")
    now = datetime.datetime.now(TZ)
    morning = now.hour < 14
    day = (now.date() - datetime.date.fromisoformat(START_DATE)).days
    if day < 0:
        print("Әлі басталмады")
        return
    slot = "таңертең" if morning else "кеш"
    card_name = f"{now:%Y-%m-%d}-{'m' if morning else 'e'}"

    if day < len(PLAN):
        topic = PLAN[day][0 if morning else 1]
        extra = DISCLAIMER if day >= INVEST_FROM_DAY else ""
        src = find_source(topic)
        tail = f"\n\nДереккөз ({src[0]}): {src[1]}" if src else ""
        limit = THREADS_LIMIT - len(extra) - len(tail) - 20
        post = gemini(
            f"Тақырып: {topic}\n"
            f"Формат: {'қысқа оқу сабағы' if morning else 'қысқа кешкі пост (кеңес/миф/сұрақ-жауап/мысал/тест)'}.\n"
            f"Ұзындығы: {limit} таңбадан аспасын."
        )
        post = shorten_to(post, limit) + tail
        if extra:
            post += "\n\n" + extra
        card = build_card(card_name, topic, f"{day + 1}-күн · {slot}", domain(src[1]) if src else "")
        push_cards(f"card {card_name}") if card else None
        send_draft(f"📝 {day + 1}-күн, {slot}: {topic}", post, card, warn_source=not src)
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
    title = item["title"] if len(item["title"]) <= 140 else item["title"][:137].rstrip() + "…"
    card = build_card(card_name, title, f"Жаңалық · {slot}", domain(item["link"]))
    push_cards(f"card {card_name}") if card else None
    send_draft(f"📰 Жаңалық, {slot}", post, card)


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

def msg_text(msg):
    """Мәтіндік хабарламада text, фотода caption болады."""
    return msg.get("text") or msg.get("caption") or ""


def card_of(text):
    head = text.split(MARK, 1)[0]
    m = CARD_RE.search(head)
    return m.group(1) if m else None


def finish(msg, status, buttons=None, card=None):
    post = msg_text(msg).split(MARK, 1)[1] if MARK in msg_text(msg) else msg_text(msg)
    head = status + (f" · 🖼 {card}" if card else "")
    text = f"{head}{MARK}{post}"
    markup = {"inline_keyboard": buttons or []}
    if msg.get("photo"):
        tg("editMessageCaption", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
           caption=text[:CAPTION_LIMIT], reply_markup=markup)
    else:
        tg("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
           text=text, reply_markup=markup)


def handle_callback(cq):
    if cq["from"]["id"] != OWNER_ID:
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        return
    msg = cq["message"]
    text = msg_text(msg)
    if MARK not in text:
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        notify("⚠️ Батырма басылды, бірақ жоба хабарламасының пішімі танылмады. Жаңа жоба жасап көріңіз.")
        return
    post = text.split(MARK, 1)[1].strip()
    card = card_of(text)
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
        channel_publish(post, card)
    note = ""
    if action in ("both", "threads"):
        try:
            note = threads_publish(post, card)
        except Exception as ex:
            retry = [[{"text": "🔁 Threads-ке қайта жіберу", "callback_data": "threads"}]]
            prefix = "✅ Telegram-ға жарияланды, " if action == "both" else ""
            finish(msg, f"{prefix}⚠️ Threads қатесі: {ex}", retry, card)
            return
    done = {"both": "✅ Telegram + Threads", "tg": "✅ Telegram", "threads": "✅ Threads"}[action]
    finish(msg, f"{done}: жарияланды" + (f"\n⚠️ {note}" if note else ""), None, card)
    return msg["message_id"]


def handle_message(m):
    """Иесі жобаға жауап жазса, сол мәтін жаңа жоба болады (сурет сол күйінде қалады)."""
    if m.get("from", {}).get("id") != OWNER_ID:
        return
    replied = m.get("reply_to_message") or {}
    if MARK in msg_text(replied) and m.get("text"):
        send_draft("✏️ Өңделген жоба", m["text"].strip(), card_of(msg_text(replied)))


# ---------- күндік пакет: 2 постты таңертең бірге мақұлдау ----------

def load_q():
    try:
        with open(QUEUE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def save_q(q):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(QUEUE_FILE, "w", encoding="utf-8") as f:
        json.dump(q, f, ensure_ascii=False, indent=1)


def compose_post(text, topic, day):
    """Дайын мәтінге ресми дереккөзді қосады (мәтін өзі 380 таңбадан аспауы тиіс)."""
    from sources import find_source
    src = find_source(topic)
    tail = f"\n\nДереккөз ({src[0]}): {src[1]}" if src else ""
    return text.strip() + tail, src


def cmd_daily(force=False):
    from posts import POSTS
    if not START_DATE:
        raise SystemExit("START_DATE орнатылмаған")
    now = datetime.datetime.now(TZ)
    target = now.date() + datetime.timedelta(days=1)   # кешке 20:00-де ЕРТЕҢГІ екі постты сұрайды
    today = target.isoformat()
    day = (target - datetime.date.fromisoformat(START_DATE)).days
    q = load_q()
    if q.get("day") == today and not force:
        print("Ертеңгі пакет бұрын жіберілген")
        return q
    if day < 0:
        print("Әлі басталмады")
        return q
    if day >= len(POSTS):
        notify(f"ℹ️ Дайын мәтіндер аяқталды ({len(POSTS)} күн). posts.py-ға жаңа күндер қосыңыз.")
        return q
    posts = []
    for (slot, hour, label), (topic, text) in zip(SLOTS, POSTS[day]):
        post, src = compose_post(text, topic, day)
        name = f"{today}-{slot}"
        card = build_card(name, topic, f"{day + 1}-күн · {label}", domain(src[1]) if src else "")
        posts.append({"slot": slot, "hour": hour, "label": label, "topic": topic, "text": post,
                      "card": card, "src": bool(src), "tg": False, "th": False, "tries": 0})
    q = {"day": today, "approved": False, "skipped": False, "posts": posts, "ctl": None}
    save_q(q)
    push_cards(f"day {today}")
    for p in posts:
        warn = "" if p["src"] else f"\n{NO_SOURCE_WARN}"
        over = len(p["text"]) - THREADS_LIMIT
        if over > 0:
            warn += f"\n⚠️ Threads үшін {over} таңба артық!"
        head = f"{'🌅' if p['slot'] == 'm' else '🌆'} {p['hour']}:00 · {day + 1}-күн · {len(p['text'])}/{THREADS_LIMIT}{warn}"
        text = f"{head}{MARK}{p['text']}"
        if p["card"] and os.path.exists(card_path(p["card"])) and len(text) <= CAPTION_LIMIT:
            tg_photo(OWNER_ID, card_path(p["card"]), text)
        else:
            tg("sendMessage", chat_id=OWNER_ID, text=text[:4000])
    kb = {"inline_keyboard": [[{"text": "✅ Екеуін мақұлдау (Telegram + Threads)", "callback_data": "day_ok"}],
                              [{"text": "❌ Ертең жарияламау", "callback_data": "day_skip"}]]}
    res = tg("sendMessage", chat_id=OWNER_ID, reply_markup=kb,
             text=f"📅 Ертеңгі 2 пост (09:00 және 18:00). Мақұлдасаң, екеуі де өз уақытында екі арнаға жарияланады.")
    q["ctl"] = res["message_id"]
    save_q(q)
    return q


def run_due():
    """Мақұлданған күннің уақыты келген постарын жариялайды. Қайталанса да екі рет жарияламайды."""
    q = load_q()
    now = datetime.datetime.now(TZ)
    if not q or q.get("day") != now.date().isoformat() or not q.get("approved") or q.get("skipped"):
        return False
    changed = False
    for p in q["posts"]:
        if now.hour < p["hour"] or (p["tg"] and p["th"]) or p["tries"] >= 3:
            continue
        p["tries"] += 1
        changed = True
        errs = []
        if not p["tg"]:
            try:
                channel_publish(p["text"], p["card"])
                p["tg"] = True
            except Exception as ex:
                errs.append(f"Telegram: {str(ex)[:150]}")
        if not p["th"]:
            try:
                note = threads_publish(p["text"], p["card"])
                p["th"] = True
                if note:
                    errs.append(note)
            except Exception as ex:
                errs.append(f"Threads: {str(ex)[:150]}")
        ok = "✅" if (p["tg"] and p["th"]) else "⚠️"
        notify(f"{ok} {p['hour']}:00 пост: Telegram {'бар' if p['tg'] else 'жоқ'}, Threads {'бар' if p['th'] else 'жоқ'}"
               + ("\n" + "\n".join(errs) if errs else "") + ("" if ok == "✅" or p["tries"] >= 3 else "\nҚайта талпынамын."))
        save_q(q)
    if changed:
        push_cards(f"published {q['day']}")
    return changed


def handle_day_callback(cq):
    q = load_q()
    today = datetime.datetime.now(TZ).date().isoformat()
    if not q.get("day") or q["day"] < today:
        tg("answerCallbackQuery", callback_query_id=cq["id"], text="Ескірген пакет", show_alert=True)
        return
    ok = cq["data"] == "day_ok"
    q["approved"], q["skipped"] = ok, not ok
    save_q(q)
    push_cards("approval")
    tg("answerCallbackQuery", callback_query_id=cq["id"], text="Қабылданды")
    msg = cq["message"]
    tg("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
       text="✅ Мақұлданды: ертең 09:00 және 18:00 жарияланады." if ok else "❌ Ертең жарияланбайды.")


def cmd_daily_run():
    """08:00-де пакет жіберіп, мақұлдауды WAIT_MINUTES ішінде күтеді."""
    q = cmd_daily(force=os.environ.get("FORCE") == "1")
    deadline = time.time() + WAIT_MINUTES * 60
    offset = None
    while time.time() < deadline and q.get("day") and not q.get("approved") and not q.get("skipped"):
        params = {"timeout": 25, "allowed_updates": ["callback_query"]}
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
            cq = u.get("callback_query")
            if cq and cq["from"]["id"] == OWNER_ID and cq["data"] in ("day_ok", "day_skip"):
                handle_day_callback(cq)
        q = load_q()
    if offset:
        tg("getUpdates", offset=offset, timeout=0)
    run_due()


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
                if u["callback_query"].get("data") in ("day_ok", "day_skip"):
                    if u["callback_query"]["from"]["id"] == OWNER_ID:
                        handle_day_callback(u["callback_query"])
                else:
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
    try:
        run_due()
    except Exception as ex:
        print(f"run_due қатесі: {ex}")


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
    elif cmd == "daily":
        try:
            cmd_daily_run()
        except Exception as ex:
            try:
                notify(f"⚠️ Күндік пакет жасалмады: {str(ex)[:300]}")
            except Exception:
                pass
            raise
    elif cmd == "poll":
        cmd_poll()
    else:
        raise SystemExit("python bot.py daily | poll | draft")
