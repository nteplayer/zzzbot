import asyncio
import datetime as dt
import json
import logging
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
import genshin
from cryptography.fernet import Fernet
from dotenv import load_dotenv
from telegram.ext import Application, CommandHandler

load_dotenv()
logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # не писать токен бота в логи

OWNER = int(os.getenv("OWNER_ID", "0"))
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Moscow"))
MSK = dt.timezone(dt.timedelta(hours=3))  # время в сообщениях об энергии
HERE = Path(__file__).parent
DB_FILE, KEY_FILE = HERE / "users.json", HERE / "secret.key"
CODES_URL = "https://hoyo-codes.seria.moe/codes?game={}"

# Основная игра — Zenless Zone Zero. Genshin Impact и Honkai: Star Rail
# остаются доступными как дополнительные поддерживаемые игры.
# Порядок важен: ZZZ отображается первой в ответах и обработке.
GAMES = {
    genshin.Game.ZZZ: ("Zenless Zone Zero", "nap"),
    genshin.Game.GENSHIN: ("Genshin Impact", "genshin"),
    genshin.Game.STARRAIL: ("Honkai: Star Rail", "hkrpg"),
}

if not KEY_FILE.exists():
    KEY_FILE.write_bytes(Fernet.generate_key())
    KEY_FILE.chmod(0o600)
fernet = Fernet(KEY_FILE.read_bytes())
DB = json.loads(DB_FILE.read_text()) if DB_FILE.exists() else {"allowed": [], "users": {}}


def save():
    tmp = DB_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(DB, ensure_ascii=False))
    tmp.replace(DB_FILE)


def allowed(uid: int) -> bool:
    return uid == OWNER or uid in DB["allowed"]


def client_for(user) -> genshin.Client:
    return genshin.Client(fernet.decrypt(user["cookies"].encode()).decode(), lang="ru-ru")


async def accounts(client):
    """По одному аккаунту (самому прокачанному) на каждую игру."""
    best = {}
    for a in await client.get_game_accounts():
        if a.game in GAMES and (a.game not in best or a.level > best[a.game].level):
            best[a.game] = a
    return best


def head(game, a) -> str:
    return f"🎮 {GAMES[game][0]}\n🆔 ({a.uid}) {a.nickname}\n🌍 {a.server_name}\n🏆 Ранг: {a.level}"


async def checkin(client, game, a) -> str:
    client.uids[game] = a.uid
    try:
        r = await client.claim_daily_reward(game=game)
        info = await client.get_reward_info(game=game)
        return (f"{head(game, a)}\n🎁 Награда: {r.name} ×{r.amount}\n"
                f"📅 Отметок за месяц: {info.claimed_rewards}\n📝 Отметка выполнена!")
    except genshin.AlreadyClaimed:
        return f"{head(game, a)}\n📝 Сегодня уже отмечено"
    except genshin.DailyGeetestTriggered:
        return f"{head(game, a)}\n⚠️ Капча, отметься вручную"


async def notes(client, game, a):
    """Возвращает (энергия, максимум, секунд до полной, список дел, объект заметок)."""
    if game == genshin.Game.ZZZ:
        n = await client.get_zzz_notes(a.uid)
        todo = []
        if n.engagement.current < n.engagement.max:
            todo.append(f"Активность: {n.engagement.current}/{n.engagement.max}")
        if not n.scratch_card_completed:
            todo.append("Лотерея не получена")
        bounty = n.hollow_zero.bounty_commission
        if bounty and not bounty.completed:
            todo.append(f"Неделя, Каверна, заказы на награду: {bounty.cur_completed}/{bounty.total}")
        points = n.hollow_zero.investigation_point
        if points and points.num < points.total:
            todo.append(f"Неделя, Каверна, очки исследования: {points.num}/{points.total}")
        if n.weekly_task and not n.weekly_task.completed:
            todo.append(f"Еженедельки: {n.weekly_task.cur_point}/{n.weekly_task.max_point}")
        b = n.battery_charge
        return b.current, b.max, b.seconds_till_full, todo, n
    if game == genshin.Game.STARRAIL:
        n = await client.get_starrail_notes(a.uid)
        todo = []
        if n.current_train_score < n.max_train_score:
            todo.append(f"Ежедневки: {n.current_train_score}/{n.max_train_score}")
        if n.current_rogue_score < n.max_rogue_score:
            todo.append(f"Неделя, вселенная / валютные войны: {n.current_rogue_score}/{n.max_rogue_score}")
        if n.remaining_weekly_discounts:
            todo.append(f"Еженедельные боссы, осталось наград: {n.remaining_weekly_discounts}")
        return (n.current_stamina, n.max_stamina,
                int(n.stamina_recover_time.total_seconds()), todo, n)
    n = await client.get_genshin_notes(a.uid)
    todo = []
    if not n.claimed_commission_reward:
        todo.append(f"Поручения: {n.completed_commissions}/{n.max_commissions}, награда не забрана")
    if n.remaining_resin_discounts:
        todo.append(f"Боссы со скидкой: {n.remaining_resin_discounts}")
    return (n.current_resin, n.max_resin,
            int(n.remaining_resin_recovery_time.total_seconds()), todo, n)


def energy_text(game, a, cur, top, secs) -> str:
    h, rest = divmod(max(secs, 0), 3600)
    when = dt.datetime.now(MSK) + dt.timedelta(seconds=max(secs, 0))
    at = f" (в {when:%H:%M, %d.%m} МСК)" if secs > 0 else ""
    return (f"🎮 {GAMES[game][0]}\n🆔 {a.uid} {a.nickname}\n🌍 {a.server_name}\n"
            f"🔋 Энергия: {cur}/{top}\n🕒 До полной: {h} ч {rest // 60} мин{at}")


async def redeem(client, game, a, code, rewards="") -> tuple[str, bool]:
    title = f"[{GAMES[game][0]}] ({a.uid}) {a.nickname}"
    try:
        await client.redeem_code(code, a.uid, game=game)
        extra = f"\nНаграды: {rewards}" if rewards else ""
        return f"{title}\nКод активирован!\nКод: {code}{extra}", True
    except (genshin.RedemptionClaimed, genshin.RedemptionInvalid):
        return "", True  # старые коды молча пропускаем
    except genshin.GenshinException as e:
        site = {genshin.Game.GENSHIN: "https://genshin.hoyoverse.com/en/gift",
                genshin.Game.STARRAIL: "https://hsr.hoyoverse.com/gift",
                genshin.Game.ZZZ: "https://zenless.hoyoverse.com/redemption"}[game]
        return (f"{title}\n🆕 Новый код {code}, сам активировать не смог: {e.msg}\n"
                f"Вручную: {site}?code={code}"), False


CODE_SITES = {
    genshin.Game.ZZZ: "https://zenless.hoyoverse.com/redemption",
    genshin.Game.STARRAIL: "https://hsr.hoyoverse.com/gift",
}


# ---------- фоновые задачи ----------

async def for_everyone(ctx, action):
    """Выполняет action для каждой игры каждого пользователя; ошибка одного не мешает другим."""
    for tg_id, user in list(DB["users"].items()):
        if not allowed(int(tg_id)):
            continue
        try:
            client = client_for(user)
            found = await accounts(client)
        except genshin.InvalidCookies:
            if not user.get("warned"):
                user["warned"] = True
                save()
                await ctx.bot.send_message(int(tg_id), "🔑 Cookies протухли, пришли новые: /cookies ...")
            continue
        except Exception:
            logging.exception("Не получил аккаунты %s", tg_id)
            continue
        for game, a in found.items():
            async def send(text, chat=int(tg_id)):
                await ctx.bot.send_message(chat, text)
            try:
                await action(send, user, client, game, a)
            except Exception:
                logging.exception("Ошибка: %s %s", tg_id, game)


async def job_checkin(ctx):
    async def act(send, user, client, game, a):
        await send(await checkin(client, game, a))
    await for_everyone(ctx, act)


async def job_energy(ctx):
    async def act(send, user, client, game, a):
        cur, top, secs, _, n = await notes(client, game, a)
        gap = user.get("gap", 40)  # напоминать, когда до максимума осталось gap или меньше
        if game != genshin.Game.GENSHIN and gap and cur >= top - gap:
            await send("📢 Энергия почти полная!\n" + energy_text(game, a, cur, top, secs))
        if game == genshin.Game.ZZZ:
            done = n.video_store_state.name == "REVENUE_AVAILABLE"
            if done and not user.get("shop_done"):
                await send(f"🛒 Видеопрокат\nUID: {a.uid} {a.nickname}\nМагазин распродал кассеты!")
            user["shop_done"] = done
            save()
    await for_everyone(ctx, act)


async def job_codes(ctx):
    lists = {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
        for game, (_, slug) in GAMES.items():
            try:
                async with s.get(CODES_URL.format(slug)) as r:
                    r.raise_for_status()
                    lists[game] = (await r.json())["codes"]
            except Exception:
                logging.exception("Не получил коды для %s", slug)

    async def act(send, user, client, game, a):
        if game not in CODE_SITES:  # о кодах Genshin не пишем
            return
        seen = user.setdefault("codes", [])
        for c in lists.get(game, []):
            key = f"{game.value}:{c['code']}"
            if key in seen:
                continue
            reward = f"\nНаграды: {c['rewards']}" if c.get("rewards") else ""
            await send(f"🆕 Новый код: {GAMES[game][0]}\n{c['code']}{reward}\n"
                       f"Активировать: {CODE_SITES[game]}?code={c['code']}")
            seen.append(key)
            save()
    await for_everyone(ctx, act)


async def job_remind(ctx):
    async def act(send, user, client, game, a):
        todo = (await notes(client, game, a))[3]
        if todo:
            await send(f"⏰ {GAMES[game][0]}, {a.nickname}\n" + "\n".join("• " + t for t in todo))
    await for_everyone(ctx, act)


# ---------- команды ----------

def guarded(fn, need_cookies=False):
    async def wrapper(update, ctx):
        tg_id = update.effective_user.id
        if update.effective_chat.type != "private":
            return
        if not allowed(tg_id):
            await update.message.reply_text(f"Доступ закрыт. Отправь владельцу свой ID: {tg_id}")
        elif need_cookies and str(tg_id) not in DB["users"]:
            await update.message.reply_text("Сначала пришли cookies: /cookies ...")
        else:
            await fn(update, ctx)
    return wrapper


async def cmd_start(update, ctx):
    await update.message.reply_text(
        "🤖 Бот напоминаний HoYoverse\n"
        "⭐ Основная игра: Zenless Zone Zero (ZZZ)\n"
        "Также поддерживаются Genshin Impact и Honkai: Star Rail.\n\n"
        "/cookies СТРОКА: подключить аккаунт\n/status: энергия и дела по всем поддерживаемым играм\n"
        "/daily: ежедневная отметка по всем играм\n"
        "/redeem КОД: активировать код\n"
        "/threshold 40: за сколько до максимума напоминать (0 = выкл)\n"
        "/forget: удалить мои данные\n\n"
        "Владелец бота технически может получить доступ к cookies.")


async def cmd_cookies(update, ctx):
    raw = update.message.text.partition(" ")[2].strip()
    await update.message.delete()  # чтобы cookies не висели в чате
    chat = update.effective_chat.id
    try:
        found = await accounts(genshin.Client(raw))
    except Exception:
        found = None
    if not found:
        await ctx.bot.send_message(chat, "Не получилось войти. Проверь строку cookies.")
        return
    DB["users"][str(update.effective_user.id)] = {"cookies": fernet.encrypt(raw.encode()).decode()}
    save()
    await ctx.bot.send_message(chat, "Подключил:\n\n" + "\n\n".join(head(g, a) for g, a in found.items()))


async def each_game(update, make):
    client = client_for(DB["users"][str(update.effective_user.id)])
    for game, a in (await accounts(client)).items():
        try:
            await update.message.reply_text(await make(client, game, a))
        except genshin.GenshinException as e:
            await update.message.reply_text(f"⚠️ {GAMES[game][0]}: {e.msg}")


async def cmd_status(update, ctx):
    async def make(client, game, a):
        cur, top, secs, todo, n = await notes(client, game, a)
        tail = "\n".join("• " + t for t in todo) or "Всё сделано 🎉"
        limit = ""
        if game == genshin.Game.ZZZ:
            points = n.hollow_zero.investigation_point
            if points:  # показываем всегда, даже когда лимит набран
                limit = f"\n🏅 Каверна, недельный лимит: {points.num}/{points.total}"
        return energy_text(game, a, cur, top, secs) + limit + "\n\n" + tail
    await each_game(update, make)


async def cmd_daily(update, ctx):
    await each_game(update, checkin)


async def cmd_redeem(update, ctx):
    if not ctx.args:
        await update.message.reply_text("Напиши так: /redeem КОД")
        return
    code = ctx.args[0].upper()

    async def make(client, game, a):
        text, _ = await redeem(client, game, a, code)
        await asyncio.sleep(6)
        return text or f"{GAMES[game][0]}: код не подошёл или уже использован"
    await each_game(update, make)


async def cmd_threshold(update, ctx):
    if not ctx.args or not ctx.args[0].isdecimal():
        await update.message.reply_text("Напиши так: /threshold 40")
        return
    DB["users"][str(update.effective_user.id)]["gap"] = int(ctx.args[0])
    save()
    await update.message.reply_text("Сохранил")


async def cmd_forget(update, ctx):
    DB["users"].pop(str(update.effective_user.id), None)
    save()
    await update.message.reply_text("Твои данные удалены")


async def cmd_access(update, ctx):
    if update.effective_user.id != OWNER or not ctx.args or not ctx.args[0].isdecimal():
        return
    friend, ids = int(ctx.args[0]), set(DB["allowed"])
    if update.message.text.startswith("/allow"):
        ids.add(friend)
    else:
        ids.discard(friend)
        DB["users"].pop(str(friend), None)
    DB["allowed"] = list(ids)
    save()
    await update.message.reply_text("Готово")


def main():
    app = Application.builder().token(os.environ["BOT_TOKEN"]).build()
    for name, fn, need in [("start", cmd_start, False), ("cookies", cmd_cookies, False),
                           ("status", cmd_status, True), ("daily", cmd_daily, True),
                           ("redeem", cmd_redeem, True), ("threshold", cmd_threshold, True),
                           ("forget", cmd_forget, False), ("allow", cmd_access, False),
                           ("deny", cmd_access, False)]:
        app.add_handler(CommandHandler(name, guarded(fn, need)))
    q = app.job_queue
    q.run_daily(job_checkin, dt.time(0, 5, tzinfo=TZ))
    q.run_daily(job_remind, dt.time(20, 0, tzinfo=TZ))
    q.run_repeating(job_energy, interval=1800, first=60)
    q.run_repeating(job_codes, interval=6 * 3600, first=20)
    app.run_polling()


if __name__ == "__main__":
    main()
