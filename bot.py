import asyncio, io, json, logging, os, random, time, zipfile
from pathlib import Path
import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (BotCommand, BufferedInputFile, CallbackQuery,
                           FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

BOT_TOKEN = os.environ["BOT_TOKEN"]
GH_TOKEN = os.environ["GH_TOKEN"]
GH_REPO = os.environ["GH_REPO"]
GH_BRANCH = os.getenv("GH_BRANCH", "main")
ALLOWED = {int(x) for x in os.getenv("ALLOWED_IDS", "").split(",") if x.strip()}
MAX_MB = 20
EXTS = (".zip", ".rar", ".7z", ".tar", ".tar.gz", ".tgz")
API = "https://api.github.com"
HDR = {"Authorization": f"Bearer {GH_TOKEN}",
       "Accept": "application/vnd.github+json",
       "X-GitHub-Api-Version": "2022-11-28"}

BASE = Path(__file__).parent
BANNER = BASE / "banner.png"
STATS_FILE = BASE / "stats.json"
EFFECT_PARTY = "5046509860389126442"  # анимация 🎉 на сообщении

STEPS = ["📥 Скачиваю архив", "📂 Распаковываю", "🔍 Ищу проект",
         "⚙️ Настраиваю Java", "🔨 Собираю APK", "📤 Упаковываю результат"]
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
TIPS = ["Debug APK можно ставить сразу, без подписи",
        "Первая сборка обычно самая долгая",
        "Проект может лежать хоть в трёх вложенных папках",
        "Gradle качает зависимости, это нормально",
        "Включи установку из неизвестных источников"]

logging.basicConfig(level=logging.INFO)
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
busy: set[int] = set()
started = time.time()
banner_id = None


# ---------- статистика ----------
def load_stats():
    try:
        return json.loads(STATS_FILE.read_text())
    except Exception:
        return {"total": 0, "ok": 0, "users": []}


stats = load_stats()


def save_stats():
    try:
        STATS_FILE.write_text(json.dumps(stats))
    except Exception:
        pass


# ---------- оформление ----------
def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row]
        for row in rows])


def menu_kb():
    return kb([("⚡ Собрать APK", "build")],
              [("📊 Статистика", "stats"), ("📖 Как это работает", "help")],
              [("ℹ️ О боте", "about")])


def back_kb():
    return kb([("⬅️ В меню", "menu")])


def done_kb():
    return kb([("🔁 Собрать ещё", "build"), ("🏠 Меню", "menu")])


MENU_TEXT = (
    "<b>⚡ APK Builder</b>\n"
    "<i>Архив → готовый APK за пару минут</i>\n\n"
    "┌ 📦 zip · rar · 7z · tar\n"
    "├ ☁️ сборка в облаке\n"
    "└ 📲 APK прилетает в чат\n\n"
    "Нажми кнопку или просто кинь архив 👇")


def bar(done, total, width=12):
    filled = round(done / total * width)
    return "▰" * filled + "▱" * (width - filled)


def fmt_time(sec):
    return f"{int(sec) // 60:02d}:{int(sec) % 60:02d}"


def render(title, states, tick, t0):
    done = sum(1 for s in states.values() if s == "ok")
    pct = int(done / len(STEPS) * 100)
    icons = {"ok": "✅", "run": SPIN[tick % len(SPIN)], "fail": "❌"}
    rows = "\n".join(f"{icons.get(states[n], '▫️')} {n}" for n in STEPS)
    tip = TIPS[(tick // 5) % len(TIPS)]
    return (f"<b>{title}</b>\n\n"
            f"<code>{bar(done, len(STEPS))} {pct}%</code>\n"
            f"⏱ <code>{fmt_time(time.time() - t0)}</code>\n\n"
            f"{rows}\n\n<i>💡 {tip}</i>")


async def show(q: CallbackQuery, text, markup):
    m = q.message
    try:
        if m.photo:
            await m.edit_caption(caption=text, reply_markup=markup)
        else:
            await m.edit_text(text, reply_markup=markup)
    except TelegramBadRequest:
        pass


async def safe_edit(msg: Message, text, markup=None):
    try:
        await msg.edit_text(text, reply_markup=markup)
    except Exception:
        pass


async def send_menu(m: Message):
    global banner_id
    if BANNER.exists():
        try:
            photo = banner_id or FSInputFile(BANNER)
            sent = await m.answer_photo(photo, caption=MENU_TEXT,
                                        reply_markup=menu_kb())
            banner_id = sent.photo[-1].file_id
            return
        except Exception:
            logging.exception("banner failed")
    await m.answer(MENU_TEXT, reply_markup=menu_kb())


# ---------- GitHub ----------
async def job_states(c, run_id):
    st = {n: "wait" for n in STEPS}
    r = await c.get(f"{API}/repos/{GH_REPO}/actions/runs/{run_id}/jobs")
    jobs = r.json().get("jobs", [])
    if jobs:
        for s in jobs[0].get("steps", []):
            if s["name"] not in st:
                continue
            if s["status"] == "in_progress":
                st[s["name"]] = "run"
            elif s["status"] == "completed":
                st[s["name"]] = {"success": "ok", "skipped": "wait"}.get(
                    s["conclusion"], "fail")
    return st


async def build(m: Message, data: bytes, fname: str):
    uid = m.from_user.id
    tag = f"b{int(time.time())}-{uid}"
    t0 = time.time()
    zero = {n: "wait" for n in STEPS}
    status = await m.answer(render("☁️ Загружаю в облако", zero, 0, t0))
    release_id, ok = None, False
    async with httpx.AsyncClient(headers=HDR, timeout=180,
                                 follow_redirects=True) as c:
        try:
            r = await c.post(f"{API}/repos/{GH_REPO}/releases",
                             json={"tag_name": tag, "name": tag})
            r.raise_for_status()
            rel = r.json()
            release_id = rel["id"]
            ext = next(e for e in EXTS if fname.lower().endswith(e))
            r = await c.post(rel["upload_url"].split("{")[0],
                             params={"name": "archive" + ext}, content=data,
                             headers={"Content-Type": "application/octet-stream"})
            r.raise_for_status()
            del data

            r = await c.post(
                f"{API}/repos/{GH_REPO}/actions/workflows/build.yml/dispatches",
                json={"ref": GH_BRANCH, "inputs": {"tag": tag}})
            r.raise_for_status()

            await safe_edit(status, render("🚀 Запускаю сборщик", zero, 1, t0))
            run_id = None
            for i in range(30):
                await asyncio.sleep(3)
                await safe_edit(status, render("🚀 Запускаю сборщик", zero, i + 2, t0))
                r = await c.get(f"{API}/repos/{GH_REPO}/actions/runs",
                                params={"event": "workflow_dispatch", "per_page": 20})
                for run in r.json().get("workflow_runs", []):
                    if run.get("display_title") == f"Build {tag}":
                        run_id = run["id"]
                if run_id:
                    break
            if not run_id:
                raise RuntimeError("Сборщик не запустился")

            tick, conclusion = 0, None
            for _ in range(700):
                run = (await c.get(f"{API}/repos/{GH_REPO}/actions/runs/{run_id}")).json()
                states = await job_states(c, run_id)
                if run["status"] == "completed":
                    conclusion = run["conclusion"]
                    break
                await safe_edit(status, render("🔨 Идёт сборка", states, tick, t0))
                tick += 1
                await asyncio.sleep(2.5)

            took = fmt_time(time.time() - t0)
            if conclusion == "success":
                await safe_edit(status, render("✅ Сборка готова", {n: "ok" for n in STEPS}, 0, t0))
                arts = (await c.get(f"{API}/repos/{GH_REPO}/actions/runs/{run_id}/artifacts")).json()["artifacts"]
                z = (await c.get(arts[0]["archive_download_url"])).content
                with zipfile.ZipFile(io.BytesIO(z)) as zf:
                    for n in zf.namelist():
                        if not n.endswith(".apk"):
                            continue
                        blob = zf.read(n)
                        doc = BufferedInputFile(blob, filename=os.path.basename(n))
                        cap = (f"🎉 <b>APK готов!</b>\n"
                               f"📦 {len(blob) / 1e6:.1f} МБ · ⏱ {took}")
                        await m.bot.send_chat_action(m.chat.id, "upload_document")
                        try:
                            await m.answer_document(doc, caption=cap, reply_markup=done_kb(),
                                                    message_effect_id=EFFECT_PARTY)
                        except Exception:
                            await m.answer_document(doc, caption=cap, reply_markup=done_kb())
                ok = True
            else:
                await safe_edit(status, render("❌ Сборка не удалась", await job_states(c, run_id), 0, t0))
                logs = await c.get(f"{API}/repos/{GH_REPO}/actions/runs/{run_id}/logs")
                if logs.status_code == 200:
                    await m.answer_document(
                        BufferedInputFile(logs.content, filename="build-logs.zip"),
                        caption="📄 Логи сборки: открой последние строки шага «Собираю APK»",
                        reply_markup=done_kb())
        except Exception as e:
            logging.exception("build failed")
            await safe_edit(status, f"<b>❌ Ошибка:</b> <code>{e}</code>", done_kb())
        finally:
            try:
                if release_id:
                    await c.delete(f"{API}/repos/{GH_REPO}/releases/{release_id}")
                await c.delete(f"{API}/repos/{GH_REPO}/git/refs/tags/{tag}")
            except Exception:
                pass
    stats["total"] += 1
    stats["ok"] += int(ok)
    if uid not in stats["users"]:
        stats["users"].append(uid)
    save_stats()


# ---------- хендлеры ----------
def allowed(uid):
    return not ALLOWED or uid in ALLOWED


@dp.message(CommandStart())
@dp.message(Command("menu"))
async def start(m: Message):
    if allowed(m.from_user.id):
        await send_menu(m)


@dp.callback_query(F.data.in_({"menu", "build", "help", "about", "stats"}))
async def cb(q: CallbackQuery):
    if not allowed(q.from_user.id):
        return await q.answer()
    if q.data == "stats":
        up = int((time.time() - started) // 60)
        rate = int(stats["ok"] / stats["total"] * 100) if stats["total"] else 0
        text = (f"<b>📊 Статистика</b>\n\n"
                f"🔨 Сборок всего: <b>{stats['total']}</b>\n"
                f"✅ Успешных: <b>{stats['ok']}</b> ({rate}%)\n"
                f"👥 Пользователей: <b>{len(stats['users'])}</b>\n"
                f"🟢 Бот работает: <b>{up // 60} ч {up % 60} мин</b>")
        await show(q, text, back_kb())
    else:
        texts = {
            "menu": (MENU_TEXT, menu_kb()),
            "build": ("<b>📦 Кидай архив</b>\n\n"
                      "Подойдёт <code>.zip .rar .7z .tar</code> с Android Gradle-проектом "
                      f"(до {MAX_MB} МБ).\nСтруктура внутри любая, бот сам найдёт проект.\n\n"
                      "👇 Отправь файл прямо в чат", back_kb()),
            "help": ("<b>📖 Как это работает</b>\n\n"
                     "1️⃣ Ты отправляешь архив\n"
                     "2️⃣ Бот загружает его в облако\n"
                     "3️⃣ Облако находит проект и собирает debug APK\n"
                     "4️⃣ APK приходит тебе в чат", back_kb()),
            "about": ("<b>ℹ️ О боте</b>\n\n"
                      "Сборка идёт на серверах GitHub Actions:\n"
                      "Java 17 + Android SDK.\n\n"
                      "Только Gradle-проекты, только debug APK.", back_kb()),
        }
        text, markup = texts[q.data]
        await show(q, text, markup)
    await q.answer()


@dp.message(F.document)
async def doc(m: Message):
    if not allowed(m.from_user.id):
        return
    d = m.document
    if not d.file_name.lower().endswith(EXTS):
        return await m.answer("⚠️ Нужен архив: zip, rar, 7z или tar.")
    if d.file_size > MAX_MB * 1024 * 1024:
        return await m.answer(f"⚠️ Файл больше {MAX_MB} МБ.")
    if m.from_user.id in busy:
        return await m.answer("⏳ Подожди, предыдущая сборка ещё идёт.")
    busy.add(m.from_user.id)
    try:
        buf = io.BytesIO()
        await bot.download(d, destination=buf)
        await build(m, buf.getvalue(), d.file_name)
    finally:
        busy.discard(m.from_user.id)


async def main():
    try:
        await bot.set_my_commands([BotCommand(command="start", description="Открыть меню"),
                                   BotCommand(command="menu", description="Главное меню")])
        await bot.set_my_short_description("Кинь архив с Android-проектом, получи готовый APK ⚡")
        await bot.set_my_description(
            "⚡ APK Builder\n\nОтправь архив (zip, rar, 7z, tar) с Android-проектом, "
            "а бот соберёт APK в облаке и пришлёт его в чат.")
    except Exception:
        logging.exception("profile setup failed")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
               
