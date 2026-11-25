"""Главный файл. Запускается по расписанию (GitHub Actions) и делает 5 шагов:

  1. myauto.py     → объявления из Грузии по нашим фильтрам
  2. kg_market.py  → медианные цены таких же машин в КР (mashina.kg)
  3. score()       → считаем выгоду каждой машины
  4. pick()        → оставляем хорошие и ещё не отправленные
  5. send()        → подборка в Telegram + запоминаем в state.json

Запуск без отправки (для проверки):  python bot.py --dry-run
"""
import argparse
import html
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import config
import kg_market
import myauto

ROOT = Path(__file__).parent
STATE_FILE = ROOT / "state.json"
BISHKEK = timezone(timedelta(hours=6))


# ── Шаг 3. Оценка ────────────────────────────────────────────
def score(car: dict, market: dict) -> dict:
    s = next(x for x in config.SEARCHES if x["key"] == car["search"])
    kg = kg_market.lookup(market.get(car["search"], {}), car["year"], car["hybrid"])
    landed = car["price"] + s["import_cost_usd"]           # цена «под ключ» в Бишкеке
    car["landed"] = landed
    car["kg"] = kg
    car["margin"] = (kg["median"] - landed) if kg else None
    car["discount"] = (1 - car["price"] / car["pred_usd"]) if car.get("pred_usd") else None
    car["suspicious"] = bool(car["discount"] and car["discount"] >= config.SUSPICIOUS_DISCOUNT)

    # итоговый балл для сортировки: деньги + бонусы
    pts = car["margin"] if car["margin"] is not None else (car["discount"] or 0) * car["price"]
    pts += 1000 if car["awd"] else -1500
    pts += (config.MAX_MILEAGE_KM - car["km"]) / config.MAX_MILEAGE_KM * 1000
    if car["suspicious"]:
        pts -= 3000                                          # слишком дёшево — ниже в списке
    car["score"] = round(pts)
    return car


def is_good(car: dict) -> bool:
    if car["margin"] is not None:
        need = config.MIN_MARGIN_USD if car["awd"] else config.FWD_MIN_MARGIN_USD
        return car["margin"] >= need
    # нет данных по КР — ориентируемся на оценку myauto
    return car["discount"] is not None and car["discount"] >= config.MIN_DISCOUNT_VS_MYAUTO and car["awd"]


# ── Шаг 4. Отбор новых ───────────────────────────────────────
def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"sent": {}}


def save_state(state: dict) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=config.STATE_KEEP_DAYS)).isoformat()
    state["sent"] = {k: v for k, v in state["sent"].items() if v["ts"] >= cutoff}
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1))


def pick(cars: list[dict], state: dict) -> list[dict]:
    fresh = []
    for c in cars:
        prev = state["sent"].get(str(c["id"]))
        if prev is None:
            c["status"] = "new"
        elif prev["price"] - c["price"] >= config.PRICE_DROP_USD:
            c["status"] = "drop"
            c["old_price"] = prev["price"]
        else:
            continue
        if is_good(c):
            fresh.append(c)
    # сначала нормальные варианты по баллу, «подозрительно дешёвые» — в конце
    fresh.sort(key=lambda c: (not c["suspicious"], c["score"]), reverse=True)
    return fresh[: config.TOP_N]


# ── Шаг 5. Telegram ──────────────────────────────────────────
def money(x) -> str:
    return f"${x:,.0f}".replace(",", " ")


def caption(c: dict) -> str:
    e = html.escape
    head = "🆕" if c["status"] == "new" else "📉"
    fuel = "гибрид" if c["hybrid"] else "бензин"
    drive = "4WD ✅" if c["awd"] else "передний ⚠️"
    lines = [
        f"{head} <b>{e(c['title'])} {c['year']}</b> {e(c['trim'][:30])}",
        f"💰 <b>{money(c['price'])}</b>"
        + (f"  (было {money(c['old_price'])})" if c["status"] == "drop" else ""),
        f"🛣 {c['km']:,} км · {c['engine']} {fuel} · {drive}".replace(",", " "),
        f"🎨 {c['color']} · 📍 {e(c['location'])}"
        + (" · не растаможен в GE" if not c["customs_cleared"] else ""),
    ]
    if c["kg"]:
        sign = "+" if c["margin"] >= 0 else "−"
        lines.append(
            f"🇰🇬 В КР такие ≈ {money(c['kg']['median'])} ({c['kg']['n']} объявл., {c['kg']['note']})"
        )
        lines.append(
            f"📦 Под ключ в Бишкеке ≈ {money(c['landed'])} → <b>выгода {sign}{money(abs(c['margin']))}</b>"
        )
    else:
        lines.append("🇰🇬 По КР мало данных для сравнения")
    if c["discount"] is not None:
        d = round(c["discount"] * 100)
        lines.append(f"🤖 Оценка myauto {money(c['pred_usd'])} → {'дешевле' if d >= 0 else 'дороже'} на {abs(d)}%")
    if c["suspicious"]:
        lines.append("⚠️ <b>Подозрительно дёшево</b> — проверь VIN, ДТП, документы")
    lines.append(f'<a href="{c["url"]}">Открыть на myauto.ge</a>')
    return "\n".join(lines)


def header(picks: list[dict], total: int) -> str:
    now = datetime.now(BISHKEK).strftime("%d.%m %H:%M")
    return (f"🚗 <b>Подборка с myauto.ge</b> · {now}\n"
            f"Проверено {total} подходящих объявлений в Грузии, хороших новых: {len(picks)}.\n"
            f"<i>«Под ключ» = цена + примерная доставка и растаможка из config.py</i>")


TG_ATTEMPTS = 3          # сколько раз пробуем отправить одно сообщение
TG_BACKOFF = (3, 10)     # пауза (сек) перед 2-й и 3-й попыткой


def tg(method: str, **payload) -> None:
    """Отправка в Telegram с повторами: обрыв связи, таймаут, 429 и 5xx — пробуем ещё раз.
    Ошибки 4xx (кроме 429) — это ошибка в запросе, повтор не поможет: падаем сразу."""
    token, chat = os.environ["BOT_TOKEN"], os.environ["CHAT_ID"]
    for attempt in range(1, TG_ATTEMPTS + 1):
        last = attempt == TG_ATTEMPTS
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/{method}",
                              data={"chat_id": chat, "parse_mode": "HTML", **payload}, timeout=30)
        except (requests.ConnectionError, requests.Timeout) as e:
            if last:
                raise
            print(f"Telegram {method}: {type(e).__name__}, попытка {attempt}/{TG_ATTEMPTS}, повторяю…")
            time.sleep(TG_BACKOFF[attempt - 1])
            continue
        if r.ok:
            return
        if (r.status_code == 429 or r.status_code >= 500) and not last:
            wait = TG_BACKOFF[attempt - 1]
            if r.status_code == 429:  # Telegram сам говорит, сколько ждать
                try:
                    wait = max(wait, int(r.json()["parameters"]["retry_after"]))
                except (ValueError, KeyError, TypeError):
                    pass
            print(f"Telegram {method}: {r.status_code}, попытка {attempt}/{TG_ATTEMPTS}, жду {wait} с…")
            time.sleep(wait)
            continue
        raise RuntimeError(f"Telegram {method}: {r.status_code} {r.text[:200]}")


def send(picks: list[dict], total: int, dry: bool) -> None:
    if not picks and not config.SEND_EMPTY:
        print("Новых хороших вариантов нет — ничего не отправляем.")
        return
    msgs = [("text", header(picks, total), None)] + [("photo", caption(c), c["photo"]) for c in picks]
    for kind, text, photo in msgs:
        if dry:
            print("─" * 50 + "\n" + text + (f"\n[фото: {photo}]" if photo else ""))
            continue
        if kind == "photo" and photo:
            try:
                tg("sendPhoto", photo=photo, caption=text)
            except RuntimeError:
                tg("sendMessage", text=text, disable_web_page_preview="false")
        else:
            tg("sendMessage", text=text, disable_web_page_preview="true")
        time.sleep(1)


# ── Сборка ───────────────────────────────────────────────────
def run(dry: bool, fixtures: Path | None) -> None:
    raw_ge = raw_kg = None
    if fixtures:
        raw_ge = json.loads((fixtures / "myauto.json").read_text())
        raw_kg = json.loads((fixtures / "mashina.json").read_text())

    cars = myauto.get_cars(raw_by_search=raw_ge)
    market = kg_market.get_market(config.SEARCHES, raw_by_search=raw_kg)
    for c in cars:
        score(c, market)

    state = load_state() if not fixtures else {"sent": {}}
    picks = pick(cars, state)
    print(f"Подходящих по фильтрам: {len(cars)}, в подборку: {len(picks)}")
    send(picks, len(cars), dry)

    if not dry:
        now = datetime.now(timezone.utc).isoformat()
        for c in picks:
            state["sent"][str(c["id"])] = {"price": c["price"], "ts": now}
        save_state(state)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="печатать в консоль, не слать в Telegram")
    ap.add_argument("--fixtures", type=Path, help="папка с сохранёнными ответами API (для теста)")
    a = ap.parse_args()
    try:
        run(a.dry_run or bool(a.fixtures), a.fixtures)
    except requests.HTTPError as e:
        print(f"Ошибка запроса: {e}")
        sys.exit(1)
