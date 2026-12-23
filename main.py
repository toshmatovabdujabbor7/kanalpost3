import datetime as dt, difflib, html, json, os, re, sys, time, uuid
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
from google import genai
from google.genai import types

TZ = ZoneInfo("Asia/Tashkent")
TOPIC = os.getenv("TOPIC") or "Tongi salomlar"
TEXT_MODEL = os.getenv("TEXT_MODEL") or "gemini-3.5-flash-lite"
BASE_DIR = Path(__file__).resolve().parent
PHOTO_DIR = Path(os.getenv("PHOTO_DIR") or (BASE_DIR / "assets" / "nature"))
USE_SEARCH = os.getenv("USE_SEARCH", "0") == "1"
APPROVAL_TIMEOUT = int(os.getenv("APPROVAL_TIMEOUT", "300"))
TOKEN = os.environ["BOT_TOKEN"]
ADMIN = int(os.environ["ADMIN_ID"])
RAW_TARGETS = os.getenv("TARGETS") or os.environ.get("CHANNEL_ID", "")
TARGETS = [x.strip() for x in RAW_TARGETS.split(",") if x.strip()]
if not TARGETS:
    raise RuntimeError("TARGETS yoki CHANNEL_ID ko'rsatilmagan")
ai = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
STATE = Path("state.json")
state = (
    json.loads(STATE.read_text())
    if STATE.exists()
    else {"history": [], "draft": None, "offset": 0, "photo_idx": 0}
)

def save():
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1))

def tg(method, files=None, **data):
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/{method}",
            data=data,
            files=files,
            timeout=90,
        ).json()
    except requests.RequestException as e:
        raise RuntimeError(f"Telegram {method}: ulanish xatosi ({type(e).__name__})") from None
    if not r.get("ok"):
        raise RuntimeError(f"Telegram {method}: {r.get('description')}")
    return r["result"]

def _retry_delay(err_text, attempt):
    m = re.search(r"retry(?:In|Delay)['\":\s]+([0-9]+(?:\.[0-9]+)?)s?", err_text, re.I)
    if m:
        return min(65.0, max(2.0, float(m.group(1)) + 1.0))
    return min(60.0, 5.0 * (2 ** attempt))

def ask(prompt, **cfg):
    last_err = None
    for attempt in range(4):
        try:
            r = ai.models.generate_content(
                model=TEXT_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(**cfg),
            )
            time.sleep(2)
            return r.text
        except Exception as e:
            last_err = e
            msg = str(e)
            if "429" in msg or "RESOURCE_EXHAUSTED" in msg or "503" in msg or "UNAVAILABLE" in msg:
                if attempt < 3:
                    time.sleep(_retry_delay(msg, attempt))
                    continue
            raise
    raise last_err

def parse_json(raw):
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
    return json.loads(text)

# 1-agent: izlash
def research():
    if not USE_SEARCH:
        return f"'{TOPIC}' mavzusida samimiy, kundalik hayotga yaqin motivatsion g'oyalar."
    return ask(
        f"'{TOPIC}' mavzusi va motivatsiya bo'yicha 5 ta qisqa, ishonchli g'oya yoz.",
        tools=[types.Tool(google_search=types.GoogleSearch())],
    )

# 2-agent: yozish
def write(notes, feedback):
    old = [h["text"][:120] for h in state["history"][-30:]]
    return parse_json(
        ask(
            f"""Do'stlar uchun Telegram kanaliga qisqa motivatsion post yoz. Mavzu: {TOPIC}.
Til: o'zbek, faqat lotin alifbosi. Uslub: samimiy, iliq, sodda, do'stona.
Format: title (emoji bilan qisqa salom), body (1-2 qisqa abzats), advice (bitta juda qisqa maslahat).
Jami 200-400 belgi. O'ylab topilgan iqtibos va faktlar ishlatma.
G'oyalar: {notes}
Bularni takrorlama: {old}
Oldingi urinish kamchiligi: {feedback}
JSON qaytar: title, body, advice.""",
            response_mime_type="application/json",
        )
    )

def caption(p):
    return f"{p['title']}\n\n{p['body']}\n\n💡 Bugungi maslahat: {p['advice']}"

def _resolve_photo_dir():
    if PHOTO_DIR.exists():
        return PHOTO_DIR
    alt = BASE_DIR / "assets" / "nature"
    if alt.exists():
        return alt
    return None

# 3-agent: tayyor tabiat rasmlaridan navbat bilan tanlash
def pick_nature_photo():
    pdir = _resolve_photo_dir()
    if not pdir:
        print(f"[WARN] Rasm papkasi topilmadi: {PHOTO_DIR.resolve()} (cwd={Path.cwd()})", flush=True)
        return None
    files = sorted(
        [p for p in pdir.iterdir() if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}],
        key=lambda p: p.name.lower(),
    )
    if not files:
        print(f"[WARN] {pdir} ichida rasm fayllari yo'q", flush=True)
        return None
    idx = int(state.get("photo_idx", 0)) % len(files)
    state["photo_idx"] = idx + 1
    chosen = files[idx]
    print(f"[INFO] Tanlangan rasm ({idx + 1}/{len(files)}): {chosen}", flush=True)
    return chosen

# 4-agent: sifat nazorati (mahalliy tezkor tekshiruv)
def check(p):
    text = caption(p)
    length = len(text.encode("utf-16-le")) // 2
    if not 150 <= length <= 500:
        return "Uzunlik 150-500 belgi oralig'ida emas"
    if any("\u0400" <= c <= "\u04ff" for c in text):
        return "Kirill harflari bor"
    for h in state["history"]:
        if difflib.SequenceMatcher(None, text.lower(), h["text"].lower()).ratio() > 0.6:
            return "Oldingi postga juda o'xshash"
    forbidden = ("siyosat", "ekstremizm", "zo'ravonlik", "giyohvand", "qimor", "pornograf", "haqorat")
    low = text.lower()
    if any(w in low for w in forbidden):
        return "Taqiqlangan mavzu aniqlandi"
    return None

def send_msg(chat, text, **extra):
    return tg("sendMessage", chat_id=chat, text=html.escape(text), parse_mode="HTML", **extra)

def send_post(chat, text, photo=None, **extra):
    photo_path = Path(photo) if photo else None
    if photo_path and photo_path.exists() and photo_path.is_file():
        with open(photo_path, "rb") as f:
            return tg(
                "sendPhoto",
                files={"photo": (photo_path.name, f)},
                chat_id=chat,
                caption=html.escape(text[:1024]),
                parse_mode="HTML",
                **extra,
            )
    print(f"[WARN] send_post matn rejimiga tushdi (chat={chat}, photo={photo})", flush=True)
    return send_msg(chat, text, **extra)

def make_draft(date):
    notes, feedback = research(), "yo'q"
    for _ in range(3):
        p = write(notes, feedback)
        feedback = check(p)
        if not feedback:
            break
    else:
        raise RuntimeError(f"3 urinishda sifatdan o'tmadi: {feedback}")
    photo = pick_nature_photo()
    d = {
        "id": uuid.uuid4().hex[:8],
        "date": date,
        "text": caption(p),
        "photo": str(photo) if photo else None,
        "status": "pending",
        "sent_to": [],
    }
    if not photo:
        tg("sendMessage", chat_id=ADMIN, text=f"⚠️ Rasm topilmadi ({PHOTO_DIR}), post matn ko'rinishida yuborildi.")
    keys = {
        "inline_keyboard": [[
            {"text": "✅ Tasdiqlash", "callback_data": "ok:" + d["id"]},
            {"text": "🔁 Qayta yozish", "callback_data": "re:" + d["id"]},
        ]]
    }
    send_post(
        ADMIN,
        d["text"],
        photo=photo,
        reply_markup=json.dumps(keys),
    )
    state["draft"] = d
    save()

def poll(wait):
    for u in tg("getUpdates", offset=state["offset"], timeout=wait):
        state["offset"] = u["update_id"] + 1
        q, d = u.get("callback_query"), state["draft"]
        if not q or q["from"]["id"] != ADMIN:
            continue
        action, _, did = q.get("data", "").partition(":")
        try:
            tg("answerCallbackQuery", callback_query_id=q["id"], text="Qabul qilindi")
        except RuntimeError:
            pass
        if d and did == d["id"] and d["status"] == "pending":
            if action == "ok":
                d["status"] = "approved"
                tg("sendMessage", chat_id=ADMIN, text="Tasdiqlandi ✅")
            elif action == "re":
                make_draft(d["date"])
        save()

# 5-agent: chiqarish
def publish():
    d = state["draft"]
    sent = set(d.get("sent_to", []))
    failed = []
    photo_path = Path(d["photo"]) if d.get("photo") else None
    if not (photo_path and photo_path.exists()):
        photo_path = pick_nature_photo()
        if photo_path:
            d["photo"] = str(photo_path)
    for chat_id in TARGETS:
        if chat_id in sent:
            continue
        try:
            send_post(chat_id, d["text"], photo=photo_path)
            sent.add(chat_id)
            d["sent_to"] = list(sent)
            save()
        except Exception as e:
            failed.append(f"{chat_id}: {e}")
    if failed:
        raise RuntimeError("Ba'zi chatga chiqmadi -> " + "; ".join(failed))
    d["status"] = "published"
    if not any(h["date"] == d["date"] and h["text"] == d["text"] for h in state["history"]):
        state["history"] = (state["history"] + [{"date": d["date"], "text": d["text"]}])[-365:]
    save()

def run(mode):
    now = dt.datetime.now(TZ)
    date = str(now.date() + dt.timedelta(days=1 if now.hour >= 12 else 0))
    if any(h["date"] == date for h in state["history"]) and mode != "test":
        return

    d = state["draft"]
    if mode == "test" or not d or d["date"] != date:
        make_draft(date)

    deadline = time.time() + APPROVAL_TIMEOUT
    poll(0)
    while time.time() < deadline and state["draft"]["status"] == "pending":
        left = deadline - time.time()
        poll(int(min(50, max(1, left))))

    if state["draft"]["status"] == "pending":
        tg("sendMessage", chat_id=ADMIN, text="5 daqiqa o'tdi, tasdiqlanmadi — avtomatik chiqarilmoqda.")
        publish()
    elif state["draft"]["status"] == "approved":
        publish()

if __name__ == "__main__":
    try:
        run(sys.argv[1] if len(sys.argv) > 1 else "test")
    except Exception as e:
        msg = str(e).replace(TOKEN, "***")[:500]
        try:
            tg("sendMessage", chat_id=ADMIN, text=f"Xatolik: {msg}")
        finally:
            sys.exit(msg)
    finally:
        save()
