# file: bot.py
import os, re, html, datetime, logging, requests
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, MessageHandler, CommandHandler, filters, ContextTypes

load_dotenv()
logging.basicConfig(level=logging.INFO)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TRELLO_KEY = os.getenv("TRELLO_KEY")
TRELLO_TOKEN = os.getenv("TRELLO_TOKEN")
DEFAULT_BOARD_ID = os.getenv("DEFAULT_BOARD_ID")
DEFAULT_LIST_ID = os.getenv("DEFAULT_LIST_ID")
TIMEZONE = os.getenv("TIMEZONE", "Europe/Paris")
ALLOWED_USER_IDS = {int(x) for x in os.getenv("ALLOWED_USER_IDS", "").split(",") if x.strip().isdigit()}

TRELLO_API = "https://api.trello.com/1"

NAME_RE = re.compile(r"\[(board|list|labels|due|members):\s*([^\]]+)\]", re.I)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Привет! Перешли мне сообщение — создам карточку в Trello.\n"
        "Теги: [board: ...] [list: ...] [labels: a,b] [due: YYYY-MM-DD HH:MM] [members: @user1,@user2]"
    )

def trello_get(url, **params):
    params.update(key=TRELLO_KEY, token=TRELLO_TOKEN)
    r = requests.get(f"{TRELLO_API}{url}", params=params, timeout=15)
    r.raise_for_status()
    return r.json()

def trello_post(url, **data):
    data.update(key=TRELLO_KEY, token=TRELLO_TOKEN)
    r = requests.post(f"{TRELLO_API}{url}", data=data, timeout=20)
    r.raise_for_status()
    return r.json()

def resolve_board_id_by_name(name):
    # Получим список доступных досок аккаунта бота
    boards = trello_get("/members/me/boards", fields="name,id,closed")
    for b in boards:
        if not b.get("closed") and b["name"].strip().lower() == name.strip().lower():
            return b["id"]
    return None

def resolve_list_id(board_id, list_name):
    lists = trello_get(f"/boards/{board_id}/lists", fields="name,id,closed")
    for lst in lists:
        if not lst.get("closed") and lst["name"].strip().lower() == list_name.strip().lower():
            return lst["id"]
    return None

def map_label_names_to_ids(board_id, names):
    names_norm = {n.strip().lower() for n in names if n.strip()}
    if not names_norm:
        return []
    labels = trello_get(f"/boards/{board_id}/labels", fields="id,name,color")
    id_list = []
    for lb in labels:
        if lb["name"] and lb["name"].strip().lower() in names_norm:
            id_list.append(lb["id"])
    return id_list

def map_usernames_to_member_ids(board_id, usernames):
    usernames_norm = {u.lstrip("@").strip().lower() for u in usernames if u.strip()}
    if not usernames_norm:
        return []
    members = trello_get(f"/boards/{board_id}/members", fields="id,username,fullName")
    return [m["id"] for m in members if m["username"].lower() in usernames_norm]

def parse_overrides(text):
    overrides = {}
    for m in NAME_RE.finditer(text or ""):
        key = m.group(1).lower()
        val = m.group(2).strip()
        overrides[key] = val
    return overrides

def parse_due(raw, tz):
    raw = raw.strip()
    # допускаем форматы: YYYY-MM-DD, YYYY-MM-DD HH:MM
    try:
        if len(raw) <= 10:
            dt = datetime.datetime.fromisoformat(raw)
            dt = datetime.datetime(dt.year, dt.month, dt.day, 18, 0)
        else:
            dt = datetime.datetime.fromisoformat(raw.replace(" ", "T"))
        return dt.replace(tzinfo=ZoneInfo(tz)).astimezone(datetime.timezone.utc).isoformat()
    except Exception:
        return None

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg:
        return

    # доступ
    if ALLOWED_USER_IDS and msg.from_user and msg.from_user.id not in ALLOWED_USER_IDS:
        await msg.reply_text("Извини, у тебя нет доступа к этому боту.")
        return

    text = msg.text or msg.caption or ""
    overrides = parse_overrides(text)

    board_id = DEFAULT_BOARD_ID
    if "board" in overrides:
        bid = resolve_board_id_by_name(overrides["board"])
        if bid:
            board_id = bid

    list_id = DEFAULT_LIST_ID
    if "list" in overrides and board_id:
        lid = resolve_list_id(board_id, overrides["list"])
        if lid:
            list_id = lid

    labels = []
    if "labels" in overrides and board_id:
        labels = map_label_names_to_ids(board_id, overrides["labels"].split(","))

    member_ids = []
    if "members" in overrides and board_id:
        member_ids = map_usernames_to_member_ids(board_id, [u.strip() for u in overrides["members"].split(",")])

    due = parse_due(overrides.get("due",""), TIMEZONE) if "due" in overrides else None

    # Заголовок карточки
    title = text.strip()[:100] or "Новая задача"
    # Описание: стараемся сохранить источник
    origin = []
    if msg.forward_origin:
        fo = msg.forward_origin
        if getattr(fo, "sender_user", None):
            origin.append(f"Переслано от: @{fo.sender_user.username or fo.sender_user.full_name}")
        elif getattr(fo, "sender_chat", None):
            origin.append(f"Переслано из чата: {fo.sender_chat.title}")
        elif getattr(fo, "sender_name", None):
            origin.append(f"Переслано от: {fo.sender_name}")
    origin_line = ("\n\n" + "\n".join(origin)) if origin else ""
    desc = (text or "").strip()
    # вырезаем служебные теги из описания
    desc_clean = NAME_RE.sub("", desc).strip() + origin_line

    # Создание карточки
    try:
        card = trello_post(
            "/cards",
            idList=list_id,
            name=title,
            desc=desc_clean or "—",
            due=due or "",
            idLabels=",".join(labels) if labels else "",
            idMembers=",".join(member_ids) if member_ids else "",
            pos="top",
        )

        # Медиа как вложения
        if msg.photo:
            # берём самый большой размер
            file = await msg.photo[-1].get_file()
            fpath = await file.download_to_drive()
            with open(fpath.name, "rb") as f:
                requests.post(
                    f"{TRELLO_API}/cards/{card['id']}/attachments",
                    params={"key": TRELLO_KEY, "token": TRELLO_TOKEN},
                    files={"file": f},
                    data={"name": "photo.jpg"},
                    timeout=60,
                )
        if msg.document and msg.document.file_size < 20 * 1024 * 1024:
            file = await msg.document.get_file()
            fpath = await file.download_to_drive()
            with open(fpath.name, "rb") as f:
                requests.post(
                    f"{TRELLO_API}/cards/{card['id']}/attachments",
                    params={"key": TRELLO_KEY, "token": TRELLO_TOKEN},
                    files={"file": f},
                    data={"name": msg.document.file_name or 'file'},
                    timeout=60,
                )

        await msg.reply_text(f"✅ Задача создана: {card.get('shortUrl')}")
    except Exception as e:
        logging.exception("Trello error")
        await msg.reply_text(f"❌ Не удалось создать карточку в Trello: {html.escape(str(e))}")

def main():
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_message))
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()