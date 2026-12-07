"""
Бот для GitHub Actions: один проход за запуск (каждые ~5 минут).
За один запуск: 1) отвечает на команды, 2) собирает рынок, 3) шлёт найденные выгодные лоты.
Состояние хранится в папке state/ (её сохраняет workflow).
"""
import html
import json
import logging
import os
import random
import sqlite3
import statistics
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("giftbot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
SOURCE = os.getenv("SOURCE", "mock")                     # mock | marketplace
DEFAULT_DISCOUNT = float(os.getenv("DISCOUNT") or "0.25")  # 0.25 = дешевле на 25%+
MIN_GROUP = int(os.getenv("MIN_GROUP") or "6")           # мин. число других лотов для оценки
REF_DEPTH = 5                                            # эталон = медиана N самых дешёвых лотов
REPORT_EVERY = 6 * 3600                                  # авто-отчёт по рынку
DRY_RUN = os.getenv("DRY_RUN") == "1"                    # для локальной проверки без Telegram
DB_PATH = os.getenv("DB_PATH", "state/gifts.db")


# ───────────── модель и источники данных ─────────────
@dataclass
class Listing:
    id: str
    collection: str
    model: str
    price: float   # TON
    url: str


class Source(ABC):
    @abstractmethod
    def fetch(self) -> list[Listing]:
        """Вернуть все актуальные лоты (цена в TON)."""


class MockSource(Source):
    COLLECTIONS = {"Plush Pepe": 4000, "Heart Locket": 900, "Durov's Cap": 600, "Snoop Dogg": 25}

    def fetch(self) -> list[Listing]:
        out = []
        for col, base in self.COLLECTIONS.items():
            for _ in range(25):
                price = base * random.uniform(0.95, 1.4)
                if random.random() < 0.04:  # редкая «ошибка цены»
                    price = base * random.uniform(0.3, 0.6)
                out.append(Listing(f"{col}-{random.randint(1, 10**6)}", col,
                                   random.choice(["A", "B", "C"]), round(price, 2), "https://t.me/"))
        return out


class MarketplaceSource(Source):
    """
    У Telegram нет официального API рынка подарков. Нужно один раз подключить
    маркетплейс (Portals, Tonnel, MRKT, Getgems...): сделать запрос и привести
    ответ к Listing. Пример:

        r = requests.get("<URL API>", headers={...}, timeout=30)
        r.raise_for_status()
        return [Listing(str(x["id"]), x["collection"], x["model"],
                        float(x["price"]), f"<ссылка>/{x['id']}") for x in r.json()["items"]]
    """

    def fetch(self) -> list[Listing]:
        raise NotImplementedError("Подключи API маркетплейса в MarketplaceSource.fetch")


def make_source() -> Source:
    return MockSource() if SOURCE == "mock" else MarketplaceSource()


# ───────────── хранилище ─────────────
os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
db = sqlite3.connect(DB_PATH)
db.executescript("""
CREATE TABLE IF NOT EXISTS stats(ts INT, collection TEXT, floor REAL, median REAL, cnt INT);
CREATE TABLE IF NOT EXISTS alerted(id TEXT PRIMARY KEY, ts INT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS stats_idx ON stats(collection, ts);
""")


def get_setting(key: str, default: str) -> str:
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(key: str, value: str) -> None:
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))
    db.commit()


# ───────────── Telegram ─────────────
def tg(method: str, **params):
    if DRY_RUN:
        print(f"[DRY] {method}: {json.dumps(params, ensure_ascii=False)[:400]}")
        return {"ok": True, "result": []}
    r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", json=params, timeout=30)
    data = r.json()
    if not data.get("ok"):
        log.error("Telegram %s: %s", method, data)
    return data


def send(text: str, button_url: str | None = None) -> None:
    params = {"chat_id": OWNER_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if button_url:
        params["reply_markup"] = {"inline_keyboard": [[{"text": "Открыть лот", "url": button_url}]]}
    tg("sendMessage", **params)


# ───────────── анализ рынка ─────────────
def reference_price(target: Listing, listings: list[Listing]):
    """Медиана самых дешёвых ДРУГИХ лотов: сначала коллекция+модель, потом вся коллекция."""
    for label, group in (
        ("модель", [l for l in listings if l.collection == target.collection and l.model == target.model]),
        ("коллекция", [l for l in listings if l.collection == target.collection]),
    ):
        others = sorted(l.price for l in group if l.id != target.id)
        if len(others) >= MIN_GROUP:
            return statistics.median(others[:REF_DEPTH]), label
    return None


def find_deals(listings: list[Listing], discount: float):
    deals = []
    for l in listings:
        if l.price <= 0:
            continue
        ref = reference_price(l, listings)
        if not ref:
            continue
        ref_price, basis = ref
        if l.price <= ref_price * (1 - discount):
            deals.append((l, ref_price, 1 - l.price / ref_price, basis))
    return sorted(deals, key=lambda d: d[2], reverse=True)


def record_stats(listings: list[Listing]) -> None:
    now = int(time.time())
    by_col: dict[str, list[float]] = {}
    for l in listings:
        by_col.setdefault(l.collection, []).append(l.price)
    for col, prices in by_col.items():
        db.execute("INSERT INTO stats VALUES(?,?,?,?,?)",
                   (now, col, min(prices), statistics.median(prices), len(prices)))
    # чистим старое, чтобы база не росла
    db.execute("DELETE FROM stats WHERE ts < ?", (now - 30 * 86400,))
    db.execute("DELETE FROM alerted WHERE ts < ?", (now - 14 * 86400,))
    db.commit()


def market_report() -> str:
    cols = db.execute("SELECT DISTINCT collection FROM stats").fetchall()
    if not cols:
        return "Данных пока нет, подожди первый запуск."
    day_ago = int(time.time()) - 86400
    lines = ["<b>📊 Рынок</b>"]
    for (col,) in cols:
        last = db.execute("SELECT floor, median, cnt FROM stats WHERE collection=? ORDER BY ts DESC LIMIT 1",
                          (col,)).fetchone()
        old = db.execute("SELECT floor FROM stats WHERE collection=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                         (col, day_ago)).fetchone()
        change = f" ({(last[0] / old[0] - 1) * 100:+.1f}% за 24ч)" if old and old[0] else ""
        lines.append(f"• <b>{html.escape(col)}</b>: флор {last[0]:.2f} TON{change}, "
                     f"медиана {last[1]:.2f}, лотов {last[2]}")
    return "\n".join(lines)


# ───────────── команды ─────────────
def handle_commands() -> None:
    offset = int(get_setting("offset", "0"))
    data = tg("getUpdates", offset=offset, timeout=0, allowed_updates=["message"])
    for upd in data.get("result", []):
        offset = upd["update_id"] + 1
        msg = upd.get("message") or {}
        if (msg.get("from") or {}).get("id") != OWNER_ID:
            continue
        parts = (msg.get("text") or "").split()
        if not parts:
            continue
        cmd, args = parts[0].split("@")[0].lower(), parts[1:]
        if cmd == "/start":
            send("Бот работает. Проверка рынка идёт раз в ~5 минут, ответы на команды приходят с такой же задержкой.\n"
                 "/market: отчёт по рынку\n/status: настройки\n/discount 30: порог скидки в %\n"
                 "/pause и /resume: пауза/продолжить")
        elif cmd == "/market":
            send(market_report())
        elif cmd == "/status":
            d = float(get_setting("discount", str(DEFAULT_DISCOUNT))) * 100
            paused = get_setting("paused", "0") == "1"
            send(f"Источник: {SOURCE}\nПорог скидки: {d:.0f}%\nСтатус: {'пауза' if paused else 'работает'}")
        elif cmd == "/discount":
            try:
                v = float(args[0]) / 100
                assert 0.05 <= v <= 0.95
                set_setting("discount", str(v))
                send(f"Порог скидки: {v * 100:.0f}%")
            except Exception:
                send("Пример: /discount 30 (от 5 до 95)")
        elif cmd == "/pause":
            set_setting("paused", "1")
            send("Поиск на паузе.")
        elif cmd == "/resume":
            set_setting("paused", "0")
            send("Поиск возобновлён.")
    set_setting("offset", str(offset))


# ───────────── основной проход ─────────────
def scan_market() -> None:
    listings = make_source().fetch()
    record_stats(listings)
    discount = float(get_setting("discount", str(DEFAULT_DISCOUNT)))
    sent = 0
    for l, ref, disc, basis in find_deals(listings, discount):
        if db.execute("SELECT 1 FROM alerted WHERE id=?", (l.id,)).fetchone():
            continue
        db.execute("INSERT INTO alerted VALUES(?,?)", (l.id, int(time.time())))
        db.commit()
        send(f"🔥 <b>{html.escape(l.collection)}</b> · {html.escape(l.model)}\n"
             f"Цена: <b>{l.price:.2f} TON</b>\n"
             f"Эталон ({basis}): {ref:.2f} TON\n"
             f"Дешевле рынка на <b>{disc * 100:.0f}%</b>", l.url)
        sent += 1
        time.sleep(0.3)
        if sent >= 20:   # защита от лавины сообщений
            break
    log.info("лотов: %d, уведомлений: %d", len(listings), sent)


def main() -> None:
    handle_commands()
    if get_setting("paused", "0") == "0":
        try:
            scan_market()
        except Exception:
            log.exception("ошибка при сканировании рынка")
        last = int(get_setting("last_report", "0"))
        if time.time() - last >= REPORT_EVERY:
            send(market_report())
            set_setting("last_report", str(int(time.time())))


if __name__ == "__main__":
    main()
