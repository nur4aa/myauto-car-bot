"""Шаг 2. Смотрим, почём такие же машины продаются в Кыргызстане (mashina.kg).

У mashina.kg есть внутренний API, которым пользуется сам сайт:
  https://mashina.kg/api/mbank-proxy/v1/ads/listings?category_id=1&groups=[...]
Берём объявления по модели и годам и считаем МЕДИАНУ цены
отдельно для каждого «год + гибрид/бензин».
Медиана, а не среднее — чтобы пара странных объявлений (битые, «под заказ») не ломала цифру.
"""
import json
import statistics
import time
import requests

API = "https://mashina.kg/api/mbank-proxy/v1/ads/listings"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "application/json",
    "Accept-Language": "ru",
    "Referer": "https://mashina.kg/",
}
MAX_KG_MILEAGE = 150_000   # сильно «уставшие» машины в КР не берём в сравнение
MIN_SAMPLES = 3            # меньше 3 объявлений — цифра ненадёжная


def fetch_listings(make: str, model: str, year_from: int | None, year_to: int | None,
                   max_pages: int = 8) -> list[dict]:
    year = {}
    if year_from:
        year["gte"] = year_from
    if year_to:
        year["lte"] = year_to
    attrs = {"make": {"in": make}, "model": {"in": model}}
    if year:
        attrs["year"] = year
    groups = json.dumps([{"attributes": attrs}], ensure_ascii=False, separators=(",", ":"))
    out = []
    for page in range(1, max_pages + 1):
        r = requests.get(API, params={"category_id": 1, "groups": groups, "page": page, "size": 100},
                         headers=HEADERS, timeout=30)
        if r.status_code in (401, 403) and out:      # дальние страницы закрыты — берём что есть
            break
        r.raise_for_status()
        data = r.json()
        out += data["items"]
        if page >= (data.get("pages") or 1):
            break
        time.sleep(1)
    return out


def parse_item(i: dict) -> dict | None:
    attrs = {a["slug"]: (a.get("value_number") if a.get("value_number") is not None
                         else a.get("value_text_norm")) for a in i.get("attributes", [])}
    usd = next((p["amount"] for p in i.get("prices", []) if p.get("currency") == "USD"), 0)
    year = attrs.get("year")
    if not usd or not year:
        return None
    title = i.get("title", "")
    return {
        "year": int(year),
        "km": int(attrs.get("mileage") or 0),
        "usd": float(usd),
        "hybrid": "hyb" in title.lower() or "гибрид" in title.lower(),
        "title": title,
    }


def build_index(rows: list[dict]) -> dict:
    """{(год, гибрид): {"median": $, "n": шт}}"""
    groups: dict = {}
    for r in rows:
        if r["km"] > MAX_KG_MILEAGE:
            continue
        groups.setdefault((r["year"], r["hybrid"]), []).append(r["usd"])
    index = {}
    for key, prices in groups.items():
        med = statistics.median(prices)
        clean = [p for p in prices if 0.6 * med <= p <= 1.6 * med]   # отрезаем выбросы
        if clean:
            index[key] = {"median": round(statistics.median(clean)), "n": len(clean)}
    return index


def lookup(index: dict, year: int, hybrid: bool) -> dict | None:
    """Цена в КР для того же года; если данных мало — берём соседние годы."""
    hit = index.get((year, hybrid))
    if hit and hit["n"] >= MIN_SAMPLES:
        return {**hit, "note": f"{year}"}
    near = [index[k] for k in ((year - 1, hybrid), (year, hybrid), (year + 1, hybrid)) if k in index]
    n = sum(h["n"] for h in near)
    if n >= MIN_SAMPLES:
        med = round(sum(h["median"] * h["n"] for h in near) / n)
        return {"median": med, "n": n, "note": f"{year - 1}–{year + 1}"}
    return None


def get_market(searches, raw_by_search: dict | None = None) -> dict:
    """{ключ_поиска: index}. Если mashina.kg недоступен — пустой index (бот не падает)."""
    market = {}
    for s in searches:
        try:
            raw = (raw_by_search[s["key"]] if raw_by_search is not None else
                   fetch_listings(s["kg_make"], s["kg_model"], s.get("year_from"), s.get("year_to")))
            rows = [r for r in (parse_item(i) for i in raw) if r]
            market[s["key"]] = build_index(rows)
        except Exception as e:                       # noqa: BLE001
            print(f"[kg_market] {s['key']}: не удалось получить цены КР: {e}")
            market[s["key"]] = {}
    return market
