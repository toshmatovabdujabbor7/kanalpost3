import datetime as dt, difflib, html, json, os, sys, time, uuid
from pathlib import Path
from zoneinfo import ZoneInfo
import requests
from google import genai
from google.genai import types

TZ = ZoneInfo("Asia/Tashkent")
TOPIC = os.getenv("TOPIC") or "Tongi salomlar"
TEXT_MODEL = os.getenv("TEXT_MODEL") or "gemini-3.5-flash"
IMAGE_MODEL = os.getenv("IMAGE_MODEL") or "gemini-3.1-flash-image"
TOKEN = os.environ["BOT_TOKEN"]
ADMIN = int(os.environ["ADMIN_ID"])
CHANNEL = os.environ["CHANNEL_ID"]
ai = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
STATE, IMAGE = Path("state.json"), Path("draft.png")
state = json.loads(STATE.read_text()) if STATE.exists() else {"history": [], "draft": None, "offset": 0}

def save():
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1))

def tg(method, files=None, **data):
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", data=data, files=files, timeout=90).json()
    except requests.RequestException as e:
        raise RuntimeError(f"Telegram {method}: ulanish xatosi ({type(e).__name__})") from None
    if not r.get("ok"):
        raise RuntimeError(f"Telegram {method}: {r.get('description')}")
    return r["result"]

def ask(prompt, **cfg):
    r = ai.models.generate_content(model=TEXT_MODEL, contents=prompt, config=types.GenerateContentConfig(**cfg))
    return r.text

# 1-agent: izlash
def research():
    return ask(f"Internetdan '{TOPIC}' mavzusi va motivatsiya bo'yicha foydali, ishonchli g'oyalarni izla. "
               "5 ta qisqa g'oya yoz.", tools=[types.Tool(google_search=types.GoogleSearch())])

# 2-agent: yozish
def write(notes, feedback):
    old = [h["text"][:150] for h in state["history"][-60:]]
    return json.loads(ask(f"""Do'stlar uchun Telegram kanaliga motivatsion post yoz. Mavzu: {TOPIC}.
Til: o'zbek, faqat lotin alifbosi. Uslub: samimiy, iliq, sodda, do'stona.
Format: title (emoji bilan qisqa salom), body (2-3 qisqa abzats), advice (bitta aniq maslahat),
image_prompt (ingliz tilida: realistik tongi tabiat manzarasi, odamlarsiz, yozuvsiz).
Jami 400-800 belgi. O'ylab topilgan iqtibos va faktlar ishlatma.
G'oyalar: {notes}
Bularni takrorlama: {old}
Oldingi urinish kamchiligi: {feedback}
JSON qaytar: title, body, advice, image_prompt.""", response_mime_type="application/json"))

def caption(p):
    return f"{p['title']}\n\n{p['body']}\n\n💡 Bugungi maslahat: {p['advice']}"

# 4-agent: sifat nazorati
def check(p):
    text = caption(p)
    if not 300 <= len(text.encode("utf-16-le")) // 2 <= 1000:
        return "Uzunlik 300-1000 belgi oralig'ida emas"
    if any("\u0400" <= c <= "\u04ff" for c in text):
        return "Kirill harflari bor"
    for h in state["history"]:
        if difflib.SequenceMatcher(None, text.lower(), h["text"].lower()).ratio() > 0.6:
            return "Oldingi postga juda o'xshash"
    v = json.loads(ask(f"""Sen qat'iy muharrirsan. Matnni tekshir: imlo; O'zbekistonda taqiqlangan yoki
xavfli mavzular (siyosat, diniy targ'ibot, ekstremizm, zo'ravonlik, giyohvandlik, qimor,
pornografiya, haqorat, kamsitish) yo'qligi; oldingi postlar g'oyasini takrorlamasligi.
Oldingilar: {[h['text'][:150] for h in state['history'][-60:]]}
Matn: {text}
JSON qaytar: ok (true/false), reason.""", response_mime_type="application/json"))
    return None if v.get("ok") is True else v.get("reason", "Muharrir rad etdi")

# 3-agent: rasm
def draw(prompt):
    r = ai.models.generate_content(
        model=IMAGE_MODEL,
        contents=f"Photorealistic nature landscape, no people, no text. {prompt}",
        config=types.GenerateContentConfig(response_modalities=["IMAGE"],
                                           image_config=types.ImageConfig(aspect_ratio="4:5")))
    for part in r.candidates[0].content.parts:
        if part.inline_data:
            IMAGE.write_bytes(part.inline_data.data)
            return
    raise RuntimeError("Rasm yaratilmadi")

def send_photo(chat, text, **extra):
    with IMAGE.open("rb") as f:
        return tg("sendPhoto", files={"photo": f}, chat_id=chat, caption=html.escape(text), parse_mode="HTML", **extra)

def make_draft(date):
    notes, feedback = research(), "yo'q"
    for _ in range(3):
        p = write(notes, feedback)
        feedback = check(p)
        if not feedback:
            break
    else:
        raise RuntimeError(f"3 urinishda sifatdan o'tmadi: {feedback}")
    draw(p["image_prompt"])
    d = {"id": uuid.uuid4().hex[:8], "date": date, "text": caption(p), "status": "pending"}
    keys = {"inline_keyboard": [[{"text": "✅ Tasdiqlash", "callback_data": "ok:" + d["id"]},
                                 {"text": "🔁 Qayta yozish", "callback_data": "re:" + d["id"]}]]}
    send_photo(ADMIN, d["text"], reply_markup=json.dumps(keys))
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
            pass  # eski tugma bosilishi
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
    send_photo(CHANNEL, d["text"])
    d["status"] = "published"
    state["history"] = (state["history"] + [{"date": d["date"], "text": d["text"]}])[-365:]
    save()

def run(mode):
    now = dt.datetime.now(TZ)
    date = str(now.date() + dt.timedelta(days=1 if now.hour >= 12 else 0))
    if any(h["date"] == date for h in state["history"]) and mode != "test":
        return
    d = state["draft"]
    if mode == "test" or not d or d["date"] != date or not IMAGE.exists():
        make_draft(date)
    if mode == "morning":
        target = now.replace(hour=6, minute=0, second=0, microsecond=0)
        poll(0)
        while (left := (target - dt.datetime.now(TZ)).total_seconds()) > 0:
            poll(int(min(50, left)) or 1)
        if state["draft"]["status"] == "approved":
            publish()
        else:
            tg("sendMessage", chat_id=ADMIN, text="Post tasdiqlanmagan, kanalga chiqarilmadi.")
    else:
        end = time.time() + 3 * 3600
        while time.time() < end and state["draft"]["status"] == "pending":
            poll(50)
        if mode == "test" and state["draft"]["status"] == "approved":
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
