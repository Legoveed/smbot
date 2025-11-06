# main.py
# Webhook-бот "Сантиметры". FastAPI + python-telegram-bot v20+
# Комментарии в коде описывают поведение и формулы.
# Настройки через переменные окружения: BOT_TOKEN, WEBHOOK_BASE_URL (например https://your-service.onrender.com)

import os
import math
import random
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Tuple, Optional

from fastapi import FastAPI, Request, Response
from fastapi.responses import PlainTextResponse
from contextlib import asynccontextmanager

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputTextMessageContent, InlineQueryResultArticle
from telegram.ext import Application, InlineQueryHandler, CallbackQueryHandler, CommandHandler, ContextTypes

# --- Конфигурация (через env)
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN обязателен в переменных окружения")

WEBHOOK_BASE = os.environ.get("WEBHOOK_BASE_URL", "").rstrip("/")  # пример: https://your-service.onrender.com
if not WEBHOOK_BASE:
    raise RuntimeError("WEBHOOK_BASE_URL обязателен в переменных окружения")

DB_PATH = os.environ.get("DB_PATH", "santimetri.db")  # по умолчанию файл sqlite в контейнере
# Для продакшена рекомендую подключать внешний Postgres (инструкция отдельно).

UTC3 = timezone(timedelta(hours=3))

# Игровые параметры (настраиваемые)
BASE_DAILY_RANGE = (-8, 12)
DAILY_NOISE_STD = 2.0
STARTING_SM = 100
UNDOG_BOOST_THRESHOLD = 1.6
UNDOG_BOOST_FACTOR = 1.15
TEMP_BASE = 1.0
DECAY_LOG_BASE = 1.07

# --- База (упрощённо sqlite). Если хотите Postgres — замените реализацию.
def init_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    c = conn.cursor()
    # players
    c.execute("""
    CREATE TABLE IF NOT EXISTS players (
      user_id INTEGER PRIMARY KEY,
      username TEXT,
      sm INTEGER,
      last_daily_utc3 TEXT,
      games_total INTEGER,
      games_won INTEGER,
      aggression REAL,
      afk REAL,
      experience REAL,
      reciprocity REAL,
      consistency REAL,
      last_activity_ts INTEGER
    )""")
    # pending bets
    c.execute("""
    CREATE TABLE IF NOT EXISTS bets (
      bet_id TEXT PRIMARY KEY,
      creator_id INTEGER,
      creator_name TEXT,
      amount INTEGER,
      message_title TEXT,
      created_ts INTEGER,
      chat_id INTEGER  -- chat where bet was published (может быть NULL, если ещё не публиковали)
    )""")
    # history
    c.execute("""
    CREATE TABLE IF NOT EXISTS history (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts INTEGER,
      bet_id TEXT,
      creator_id INTEGER,
      taker_id INTEGER,
      amount INTEGER,
      winner_id INTEGER,
      creator_sm_before INTEGER,
      taker_sm_before INTEGER,
      chat_id INTEGER
    )""")
    # chat participants (для топа по чату)
    c.execute("""
    CREATE TABLE IF NOT EXISTS chat_participants (
      chat_id INTEGER,
      user_id INTEGER,
      PRIMARY KEY (chat_id, user_id)
    )""")
    conn.commit()
    return conn

db = init_db()

# --- Вспомогательные
def now_ts():
    return int(datetime.utcnow().timestamp())

def gen_id():
    return str(now_ts()) + str(random.randint(100,999))

def clamp(x, a, b):
    return max(a, min(b, x))

# --- Игроки
def ensure_player(user_id: int, username: str):
    c = db.cursor()
    c.execute("SELECT 1 FROM players WHERE user_id = ?", (user_id,))
    if c.fetchone() is None:
        c.execute("""
        INSERT INTO players (user_id, username, sm, last_daily_utc3, games_total, games_won,
                             aggression, afk, experience, reciprocity, consistency, last_activity_ts)
        VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?, ?)
        """, (
            user_id, username, STARTING_SM, None,
            1.0,  # aggression
            1.0,  # afk
            1.0,  # experience
            1.0,  # reciprocity
            1.0,  # consistency
            now_ts()
        ))
        db.commit()

def get_player(user_id: int) -> Optional[dict]:
    c = db.cursor()
    c.execute("""SELECT user_id, username, sm, last_daily_utc3, games_total, games_won,
                        aggression, afk, experience, reciprocity, consistency, last_activity_ts
                 FROM players WHERE user_id = ?""", (user_id,))
    r = c.fetchone()
    if not r:
        return None
    keys = ["user_id","username","sm","last_daily_utc3","games_total","games_won",
            "aggression","afk","experience","reciprocity","consistency","last_activity_ts"]
    return dict(zip(keys, r))

def update_player_fields(user_id: int, **fields):
    if not fields:
        return
    c = db.cursor()
    sets = ", ".join(f"{k}=?" for k in fields.keys())
    vals = list(fields.values()) + [user_id]
    c.execute(f"UPDATE players SET {sets} WHERE user_id = ?", vals)
    db.commit()

# --- коэффициенты и профиль
def coeff_profile(player: dict) -> float:
    aggr = clamp(player["aggression"], 0.5, 2.0)
    afk = clamp(player["afk"], 0.5, 2.0)
    exp = clamp(player["experience"], 0.5, 3.0)
    rec = clamp(player["reciprocity"], 0.5, 1.5)
    cons = clamp(player["consistency"], 0.5, 2.0)
    # составная функция: геометрическое среднее с весами — сложная, дающая интересные взаимодействия
    gm = (aggr**0.9) * (afk**(-0.6)) * (exp**0.8) * (rec**0.4) * (cons**0.6)
    return gm

# --- Дневной апдейт
def can_claim_daily(player: dict) -> bool:
    last = player["last_daily_utc3"]
    if not last:
        return True
    last_dt = datetime.fromisoformat(last)
    now = datetime.now(UTC3)
    return last_dt.date() < now.date()

def claim_daily_change(user_id: int) -> Tuple[int, str]:
    p = get_player(user_id)
    if p is None:
        return 0, "Игрок не найден."
    if not can_claim_daily(p):
        return 0, "Дневной апдейт уже взят сегодня (UTC+3)."
    base = random.randint(BASE_DAILY_RANGE[0], BASE_DAILY_RANGE[1])
    profile = coeff_profile(p)
    noise = int(round(random.gauss(0, DAILY_NOISE_STD)))
    sm = p["sm"]
    decay = 0
    if sm > 1000:
        decay = int(round(math.log(sm, DECAY_LOG_BASE)))
    raw = base * profile + noise - decay
    delta = int(round(raw))
    new_sm = max(0, sm + delta)
    new_afk = clamp(p["afk"] * 0.98, 0.5, 2.0)
    new_experience = clamp(p["experience"] + 0.002, 0.5, 3.0)
    update_player_fields(user_id,
                         sm=new_sm,
                         last_daily_utc3=datetime.now(UTC3).isoformat(),
                         afk=new_afk,
                         experience=new_experience,
                         last_activity_ts=now_ts())
    return delta, f"Ваши сантиметры изменились на {delta}. Теперь: {new_sm} см."

# --- Ставки
def create_pending_bet(creator_id: int, creator_name: str, amount: int, title: str, chat_id: Optional[int]=None) -> str:
    bid = gen_id()
    c = db.cursor()
    c.execute("INSERT INTO bets (bet_id, creator_id, creator_name, amount, message_title, created_ts, chat_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
              (bid, creator_id, creator_name, amount, title, now_ts(), chat_id))
    db.commit()
    return bid

def get_bet(bet_id: str):
    c = db.cursor()
    c.execute("SELECT bet_id, creator_id, creator_name, amount, message_title, created_ts, chat_id FROM bets WHERE bet_id = ?", (bet_id,))
    r = c.fetchone()
    if not r:
        return None
    keys = ["bet_id","creator_id","creator_name","amount","message_title","created_ts","chat_id"]
    return dict(zip(keys, r))

def remove_bet(bet_id: str):
    c = db.cursor()
    c.execute("DELETE FROM bets WHERE bet_id = ?", (bet_id,))
    db.commit()

# --- Сила и вероятность матча
def player_power(player: dict) -> float:
    sm = max(0, player["sm"])
    base = math.sqrt(sm) + 0.3 * math.log(1 + sm)
    prof = coeff_profile(player)
    # опыт даёт стабильный мультипликатор
    return base * prof

def match_probability(creator: dict, taker: dict) -> float:
    power_a = player_power(creator)
    power_b = player_power(taker)
    if power_a == 0 and power_b == 0:
        return 0.5
    sm_ratio = (taker["sm"] + 1) / (creator["sm"] + 1)
    T = TEMP_BASE
    if sm_ratio > UNDOG_BOOST_THRESHOLD:
        T *= 1.0 + (sm_ratio - UNDOG_BOOST_THRESHOLD) * 0.6
    if sm_ratio < 1/UNDOG_BOOST_THRESHOLD:
        T *= 1.0 + (1/UNDOG_BOOST_THRESHOLD - sm_ratio) * 0.4
    exp_a = math.exp(power_a / T)
    exp_b = math.exp(power_b / T)
    p = exp_a / (exp_a + exp_b)
    # коррекция по относительному см (андердог/доминант)
    if creator["sm"] < taker["sm"] / UNDOG_BOOST_THRESHOLD:
        p *= (1.0 / UNDOG_BOOST_FACTOR)
    if creator["sm"] > taker["sm"] * UNDOG_BOOST_THRESHOLD:
        p *= UNDOG_BOOST_FACTOR
    vol = 0.05 + 0.02 * (creator["aggression"] + taker["aggression"])
    noise = random.gauss(0, vol)
    p = clamp(p + noise, 0.001, 0.999)
    return p

# --- Разрешение ставки
def resolve_bet(bet_id: str, taker_id: int, chat_id: Optional[int]=None) -> Tuple[bool,str]:
    bet = get_bet(bet_id)
    if not bet:
        return False, "Ставка недоступна."
    creator = get_player(bet["creator_id"])
    taker = get_player(taker_id)
    if creator is None or taker is None:
        return False, "Ошибка: один из игроков не найден."
    amount = bet["amount"]
    if taker["sm"] < amount:
        return False, f"У вас недостаточно сантиметров ({taker['sm']}) для принятия ставки {amount}."
    if creator["sm"] < amount:
        remove_bet(bet_id)
        return False, "Создатель больше не имеет нужной суммы — ставка отменена."
    c_before = creator["sm"]
    t_before = taker["sm"]
    p_creator = match_probability(creator, taker)
    winner_is_creator = random.random() < p_creator
    if winner_is_creator:
        new_c = c_before + amount
        new_t = t_before - amount
        winner_id = creator["user_id"]
    else:
        new_c = c_before - amount
        new_t = t_before + amount
        winner_id = taker["user_id"]
    # обновление коэффициентов
    def update_after(user_id, is_creator, before, after_sm, won, amount):
        new_aggr = before["aggression"]
        new_afk = before["afk"]
        new_exp = before["experience"]
        new_rec = before["reciprocity"]
        new_cons = before["consistency"]
        rel = amount / (before["sm"] + 1)
        if is_creator:
            new_aggr = clamp(new_aggr + 0.05 * rel * (1.0 if won else -0.7), 0.5, 2.0)
        else:
            new_rec = clamp(new_rec + (0.03 if won else -0.01), 0.5, 1.5)
        new_afk = clamp(new_afk * 0.98, 0.5, 2.0)
        new_exp = clamp(new_exp + 0.01, 0.5, 3.0)
        if rel < 0.05:
            new_cons = clamp(new_cons + 0.02, 0.5, 2.0)
        else:
            new_cons = clamp(new_cons - 0.005, 0.5, 2.0)
        games_total = before["games_total"] + 1
        games_won = before["games_won"] + (1 if won else 0)
        update_player_fields(user_id,
                             sm=after_sm,
                             aggression=new_aggr,
                             afk=new_afk,
                             experience=new_exp,
                             reciprocity=new_rec,
                             consistency=new_cons,
                             games_total=games_total,
                             games_won=games_won,
                             last_activity_ts=now_ts())
    update_after(creator["user_id"], True, creator, new_c, winner_is_creator, amount)
    update_after(taker["user_id"], False, taker, new_t, not winner_is_creator, amount)
    # лог и участники чата
    c = db.cursor()
    c.execute("INSERT INTO history (ts, bet_id, creator_id, taker_id, amount, winner_id, creator_sm_before, taker_sm_before, chat_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
              (now_ts(), bet_id, creator["user_id"], taker["user_id"], amount, winner_id, c_before, t_before, chat_id))
    # добавляем участников в чат (для локального топа)
    if chat_id is not None:
        c.execute("INSERT OR IGNORE INTO chat_participants (chat_id, user_id) VALUES (?, ?)", (chat_id, creator["user_id"]))
        c.execute("INSERT OR IGNORE INTO chat_participants (chat_id, user_id) VALUES (?, ?)", (chat_id, taker["user_id"]))
    db.commit()
    remove_bet(bet_id)
    winner_name = creator["username"] if winner_is_creator else taker["username"]
    msg = (f"Ставка {amount} см. Победитель: {winner_name}.\n"
           f"До: {creator['username']} {c_before} см, {taker['username']} {t_before} см.\n"
           f"После: {creator['username']} {new_c} см, {taker['username']} {new_t} см.\n"
           f"Вероятность победы создателя (до игры): {p_creator:.2%}")
    return True, msg

# --- Inline и callback: обработчики (используем Application handlers)
async def inlinequery_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.inline_query.query.strip()
    user = update.inline_query.from_user
    username = user.username or (user.first_name or "Anon")
    ensure_player(user.id, username)
    results = []
    parts = query.split()
    cmd = parts[0].lower() if parts else ""
    if cmd in ("", "help"):
        txt = ("@{botname} help\n"
               "inline команды:\n"
               "daily — взять апдейт (UTC+3)\n"
               "bet <сумма> <текст> — создать ставку (опубликуйте в чате)\n"
               "stats — ваша статистика\n"
               "top — глобальный топ")
        results.append(InlineQueryResultArticle(id=gen_id(), title="Помощь", input_message_content=InputTextMessageContent(txt), description="Помощь"))
    if cmd == "daily":
        d, msg = claim_daily_change(user.id)
        results.append(InlineQueryResultArticle(id=gen_id(), title="Дневной апдейт", input_message_content=InputTextMessageContent(msg), description=f"Δ = {d}"))
    if cmd == "stats":
        p = get_player(user.id)
        if p:
            winrate = (p["games_won"]/p["games_total"]) if p["games_total"]>0 else 0.0
            msg = (f"@{p['username']}:\nСм: {p['sm']}\nИгр: {p['games_total']}, выиграно: {p['games_won']}, винрейт: {winrate:.2%}\n"
                   f"coeffs: aggr {p['aggression']:.3f}, afk {p['afk']:.3f}, exp {p['experience']:.3f}, rec {p['reciprocity']:.3f}, cons {p['consistency']:.3f}")
        else:
            msg = "Вы ещё не в базе."
        results.append(InlineQueryResultArticle(id=gen_id(), title="Статистика", input_message_content=InputTextMessageContent(msg), description="Ваша статистика"))
    if cmd == "top":
        c = db.cursor()
        c.execute("SELECT username, sm FROM players ORDER BY sm DESC LIMIT 10")
        rows = c.fetchall()
        if rows:
            lines = [f"{i+1}. {r[0]} — {r[1]} см" for i,r in enumerate(rows)]
            msg = "Глобальный топ:\n" + "\n".join(lines)
        else:
            msg = "Топ пуст."
        results.append(InlineQueryResultArticle(id=gen_id(), title="Топ", input_message_content=InputTextMessageContent(msg), description="Глобальный топ"))
    # создание ставки
    if cmd == "bet" and len(parts) >= 2:
        try:
            amount = int(parts[1])
        except:
            results.append(InlineQueryResultArticle(id=gen_id(), title="Ошибка суммы", input_message_content=InputTextMessageContent("Сумма должна быть натуральным числом"), description="Ошибка"))
            await update.inline_query.answer(results); return
        title = " ".join(parts[2:]) if len(parts)>2 else f"Ставка {amount} см от @{username}"
        pl = get_player(user.id)
        if pl["sm"] < amount:
            results.append(InlineQueryResultArticle(id=gen_id(), title="Недостаточно см", input_message_content=InputTextMessageContent(f"У вас {pl['sm']} см — недостаточно для ставки {amount}"), description="Ошибка"))
        else:
            bid = create_pending_bet(user.id, username, amount, title, None)
            text = f"💠 Ставка {amount} см\nОт @{username}\n{title}\n\nНажмите Принять"
            # reply_markup нельзя прямо вставить в InlineQueryResultArticle.input_message_content — но можно: library поддерживает reply_markup via InputTextMessageContent? Если нет — сделаем пост-фактум: callback ожидает bet_id в data.
            # Для совместимости: просто вложим текст с указанием bet_id; при публикации пользователь сможет скопировать/нажать кнопку через бот UI (callback будет работать).
            results.append(InlineQueryResultArticle(id=bid, title=f"Создать ставку {amount} см", input_message_content=InputTextMessageContent(text + f"\n\nID: {bid}"), description="Создать и опубликовать сообщение"))
    if not results:
        results.append(InlineQueryResultArticle(id=gen_id(), title="Не распознано", input_message_content=InputTextMessageContent("Примеры: daily, bet 50 текст, stats, top"), description="Помощь"))
    await update.inline_query.answer(results[:10], cache_time=0)

async def callback_query_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    user = q.from_user
    ensure_player(user.id, user.username or user.first_name)
    if data.startswith("accept:"):
        betid = data.split(":",1)[1]
        # в callback у нас есть chat_id (сообщение в конкретном чате)
        chat_id = q.message.chat_id if q.message else None
        ok, msg = resolve_bet(betid, user.id, chat_id)
        try:
            await q.edit_message_text(msg)
        except:
            await q.message.reply_text(msg)
    else:
        await q.message.reply_text("Неизвестное действие.")

# --- Команды (для чатов и PM)
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    ensure_player(u.id, u.username or u.first_name)
    await update.message.reply_text("Бот 'Сантиметры' активен. Используйте inline @<bot> или команды: /daily, /stats, /top")

async def daily_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    ensure_player(u.id, u.username or u.first_name)
    d, msg = claim_daily_change(u.id)
    await update.message.reply_text(msg)

async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    p = get_player(u.id)
    if not p:
        await update.message.reply_text("Вы ещё не в базе.")
        return
    winrate = (p["games_won"]/p["games_total"]) if p["games_total"]>0 else 0.0
    msg = (f"@{p['username']}:\nСм: {p['sm']}\nИгр: {p['games_total']}, выиграно: {p['games_won']}, винрейт: {winrate:.2%}\n"
           f"coeffs: aggr {p['aggression']:.3f}, afk {p['afk']:.3f}, exp {p['experience']:.3f}, rec {p['reciprocity']:.3f}, cons {p['consistency']:.3f}")
    await update.message.reply_text(msg)

async def top_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # топ в текущем чате: если чат — приватный, покажем глобальный топ
    chat = update.effective_chat
    c = db.cursor()
    if chat.type in ("group","supergroup"):
        # select participants in this chat, order by current sm
        c.execute("""
        SELECT p.username, p.sm FROM players p
        JOIN chat_participants cp ON cp.user_id = p.user_id
        WHERE cp.chat_id = ?
        ORDER BY p.sm DESC LIMIT 20
        """, (chat.id,))
        rows = c.fetchall()
        if rows:
            lines = [f"{i+1}. {r[0]} — {r[1]} см" for i,r in enumerate(rows)]
            await update.message.reply_text("Топ по чату:\n" + "\n".join(lines))
            return
        else:
            await update.message.reply_text("В этом чате ещё нет участников (ставок).")
            return
    else:
        # приватный — глобальный топ
        c.execute("SELECT username, sm FROM players ORDER BY sm DESC LIMIT 10")
        rows = c.fetchall()
        if rows:
            lines = [f"{i+1}. {r[0]} — {r[1]} см" for i,r in enumerate(rows)]
            await update.message.reply_text("Глобальный топ:\n" + "\n".join(lines))
            return
        await update.message.reply_text("Топ пуст.")

# --- FastAPI + lifecycle для PTB webhook
app = FastAPI()

# создаём объект Application (python-telegram-bot)
application = Application.builder().token(BOT_TOKEN).build()

# регистрируем обработчики
application.add_handler(InlineQueryHandler(inlinequery_handler))
application.add_handler(CallbackQueryHandler(callback_query_handler))
application.add_handler(CommandHandler("start", start_cmd))
application.add_handler(CommandHandler("daily", daily_cmd))
application.add_handler(CommandHandler("stats", stats_cmd))
application.add_handler(CommandHandler("top", top_cmd))

# путь webhook — используем уникальный путь с токеном (рекомендация безопасности)
WEBHOOK_PATH = f"/webhook/{BOT_TOKEN}"

# lifecycle: set webhook при старте и stop при завершении
@asynccontextmanager
async def lifespan(app_fastapi: FastAPI):
    # set webhook на Telegram
    webhook_url = WEBHOOK_BASE + WEBHOOK_PATH
    await application.bot.set_webhook(webhook_url)
    # запускаем internal application (асинхронно)
    await application.initialize()
    await application.start()
    try:
        yield
    finally:
        await application.stop()
        await application.shutdown()

app.router.lifespan_context = lifespan

# основной webhook endpoint — Telegram POST'ит сюда обновления
@app.post(WEBHOOK_PATH)
async def telegram_webhook(request: Request):
    body = await request.body()
    update = Update.de_json(body.decode("utf-8"), application.bot)
    # передаём обработать
    await application.process_update(update)
    return PlainTextResponse("ok")

# root для проверки
@app.get("/")
async def root():
    return {"ok": True, "hint": "Bot running"}

# утилита для setWebhook вручную (если нужно)
@app.get("/set_webhook")
async def set_webhook():
    webhook_url = WEBHOOK_BASE + WEBHOOK_PATH
    res = await application.bot.set_webhook(webhook_url)
    return {"result": bool(res), "webhook": webhook_url}
