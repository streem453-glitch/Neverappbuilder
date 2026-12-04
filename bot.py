import asyncio, io, os, time, zipfile, logging
import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery,
                           InlineKeyboardButton, InlineKeyboardMarkup, Message)

BOT_TOKEN = os.environ["8888761395:AAGzYb03dMoJz2yO158IwKnlAUYAwS4kxQc"]
GH_TOKEN = os.environ["GH_TOKEN"]          # fine-grained PAT на репозиторий-сборщик
GH_REPO = os.environ["GH_REPO"]            # "username/apk-builder"
GH_BRANCH = os.getenv("GH_BRANCH", "main")
ALLOWED = {int(x) for x in os.getenv("ALLOWED_IDS", "").split(",") if x.strip()}
MAX_MB = 20
EXTS = (".zip", ".rar", ".7z", ".tar", ".tar.gz", ".tgz")
API = "https://api.github.com"
HDR = {"Authorization": f"Bearer {GH_TOKEN}",
       "Accept": "application/vnd.github+json",
       "X-GitHub-Api-Version": "2022-11-28"}

STEPS = ["📥 Скачиваю архив", "📂 Распаковываю", "🔍 Ищу проект",
         "⚙️ Настраиваю Java", "🔨 Собираю APK", "📤 Упаковываю результат"]
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

logging.basicConfig(level=logging.INFO)
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
busy: set[int] = set()


def menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📦 Собрать APK", callback_data="build")],
        [InlineKeyboardButton(text="📖 Как это работает", callback_data="help"),
         InlineKeyboardButton(text="ℹ️ О боте", callback_data="about")],
    ])


def back():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")]])


MENU_TEXT = (
    "<b>⚡️ APK Builder</b>\n<i>Архив → готовый APK за пару минут</i>\n\n"
    "┏ 📦 zip · rar · 7z · tar\n"
    "┣ ☁️ сборка в облаке\n"
    "┗ 📲 APK прилетает прямо в чат\n\n"
    "Жми кнопку или просто кидай архив 👇")


def render(title, states, tick):
    done = sum(1 for s in states.values() if s == "ok")
    filled = round(done / len(STEPS) * 10)
    pct = int(done / len(STEPS) * 100)
    bar = "▰" * filled + "▱" * (10 - filled)
    icons = {"ok": "✅", "run": SPIN[tick % len(SPIN)], "fail": "❌"}
    rows = "\n".join(f"{icons.get(states[n], '▫️')} {n}" for n in STEPS)
    return f"<b>{title}</b>\n\n<code>{bar} {pct}%</code>\n\n{rows}"


async def safe_edit(msg: Message, text: str):
    try:
        await msg.edit_text(text)
    except (TelegramBadRequest, Exception):
        pass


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
    tag = f"b{int(time.time())}-{m.from_user.id}"
    status = await m.answer("<b>☁️ Загружаю архив в облако…</b>")
    release_id = None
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

            r = await c.post(
                f"{API}/repos/{GH_REPO}/actions/workflows/build.yml/dispatches",
                json={"ref": GH_BRANCH, "inputs": {"tag": tag}})
            r.raise_for_status()

            await safe_edit(status, "<b>🚀 Запускаю сборщик…</b>")
            run_id = None
            for _ in range(30):
                await asyncio.sleep(3)
                r = await c.get(f"{API}/repos/{GH_REPO}/actions/runs",
                                params={"event": "workflow_dispatch",
                                        "per_page": 20})
                for run in r.json().get("workflow_runs", []):
                    if run.get("display_title") == f"Build {tag}":
                        run_id = run["id"]
                if run_id:
                    break
            if not run_id:
                raise RuntimeError("Сборщик не запустился")

            tick, conclusion = 0, None
            for _ in range(700):  # ~35 минут
                run = (await c.get(f"{API}/repos/{GH_REPO}/actions/runs/{run_id}")).json()
                states = await job_states(c, run_id)
                if run["status"] == "completed":
                    conclusion = run["conclusion"]
                    break
                await safe_edit(status, render("🔨 Идёт сборка", states, tick))
                tick += 1
                await asyncio.sleep(3)

            if conclusion == "success":
                await safe_edit(status, render("✅ Сборка готова", {n: "ok" for n in STEPS}, 0))
                arts = (await c.get(f"{API}/repos/{GH_REPO}/actions/runs/{run_id}/artifacts")).json()["artifacts"]
                z = (await c.get(arts[0]["archive_download_url"])).content
                with zipfile.ZipFile(io.BytesIO(z)) as zf:
                    for n in zf.namelist():
                        if n.endswith(".apk"):
                            await m.answer_document(
                                BufferedInputFile(zf.read(n), filename=os.path.basename(n)),
                                caption="📲 <b>Твой APK готов!</b>")
            else:
                await safe_edit(status, render("❌ Сборка не удалась", await job_states(c, run_id), 0))
                logs = await c.get(f"{API}/repos/{GH_REPO}/actions/runs/{run_id}/logs")
                if logs.status_code == 200:
                    await m.answer_document(
                        BufferedInputFile(logs.content, filename="build-logs.zip"),
                        caption="📄 Логи сборки (открой в них последние строки шага «Собираю APK»)")
        except Exception as e:
            logging.exception("build failed")
            await safe_edit(status, f"<b>❌ Ошибка:</b> <code>{e}</code>")
        finally:
            try:
                if release_id:
                    await c.delete(f"{API}/repos/{GH_REPO}/releases/{release_id}")
                await c.delete(f"{API}/repos/{GH_REPO}/git/refs/tags/{tag}")
            except Exception:
                pass


def allowed(uid):
    return not ALLOWED or uid in ALLOWED


@dp.message(CommandStart())
async def start(m: Message):
    if allowed(m.from_user.id):
        await m.answer(MENU_TEXT, reply_markup=menu())


@dp.callback_query(F.data.in_({"menu", "build", "help", "about"}))
async def cb(q: CallbackQuery):
    texts = {
        "menu": (MENU_TEXT, menu()),
        "build": ("<b>📦 Кидай архив</b>\n\nПодойдёт .zip .rar .7z .tar с Android Gradle-проектом "
                  f"(до {MAX_MB} МБ). Структура внутри любая.", back()),
        "help": ("<b>📖 Как это работает</b>\n\n1️⃣ Отправляешь архив\n2️⃣ Бот находит Gradle-проект\n"
                 "3️⃣ Облако собирает debug APK\n4️⃣ Получаешь файл в чат", back()),
        "about": ("<b>ℹ️ О боте</b>\n\nСборка идёт на серверах GitHub Actions: "
                  "Java 17 + Android SDK. Только Gradle-проекты.", back()),
    }
    text, kb = texts[q.data]
    await safe_edit(q.message, text)
    try:
        await q.message.edit_reply_markup(reply_markup=kb)
    except Exception:
        pass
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
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
