"""Шаг 1. Забираем объявления с myauto.ge через их открытый API.

Сайт myauto.ge сам берёт данные отсюда:
  https://api2.myauto.ge/ru/products?Mans=14.350&ProdYearFrom=2020&...
Мы делаем такой же запрос и получаем JSON — без парсинга HTML.
"""
import time
import requests

import config

API = "https://api2.myauto.ge/ru/products"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ru,en;q=0.9",
    "Origin": "https://www.myauto.ge",
    "Referer": "https://www.myauto.ge/",
}

# Локации myauto. parent_loc_id = 1 → машина физически в Грузии.
# Проверено на сайте: 23 = «В пути в Грузию», 21 (parent 29) = «США».
GEORGIA = 1
NOT_IN_GEORGIA = {21, 23, 29}
LOCATIONS = {2: "Тбилиси", 3: "Кутаиси", 4: "Батуми", 13: "Гори", 15: "Рустави",
             30: "Руставский авторынок", 113: "Кавказский авторынок"}


def is_in_georgia(x: dict) -> bool:
    """Строго «В Грузии»: родительская локация = Грузия, не «в пути», не аукционный лот."""
    return (x.get("parent_loc_id") == GEORGIA
            and x.get("location_id") not in NOT_IN_GEORGIA
            and not x.get("is_auction"))


# myauto без входа в аккаунт отдаёт только первые 5 страниц (по 30 объявлений).
# Страница 6 → ошибка 401. Поэтому ищем ПО ОДНОМУ ГОДУ — так каждый запрос короткий.
MAX_FREE_PAGES = 5


def build_params(s: dict, page: int, year: int | None = None) -> dict:
    p = {
        "TypeID": 0, "ForRent": 0, "CurrencyID": 1, "MileageType": 1,
        "SortOrder": 1,                      # сначала свежие
        "Mans": f"{s['man_id']}.{s['model_id']}",
        "MileageTo": config.MAX_MILEAGE_KM,
        "Colors": ".".join(str(c) for c in config.COLORS),
        "Page": page,
    }
    if year:
        p["ProdYearFrom"] = p["ProdYearTo"] = year
    else:
        if s.get("year_from"):
            p["ProdYearFrom"] = s["year_from"]
        if s.get("year_to"):
            p["ProdYearTo"] = s["year_to"]
    if s.get("hybrid_only"):
        p["FuelTypes"] = ".".join(str(f) for f in config.HYBRID_FUEL_IDS)
    return p


def years_of(s: dict) -> list:
    if not s.get("year_from"):
        return [None]                                # без годов — одним запросом
    last = s.get("year_to") or time.localtime().tm_year + 1
    return list(range(s["year_from"], last + 1))


def fetch_search(s: dict) -> list[dict]:
    items = []
    for year in years_of(s):
        for page in range(1, MAX_FREE_PAGES + 1):
            r = requests.get(API, params=build_params(s, page, year), headers=HEADERS, timeout=30)
            if r.status_code == 401:                 # дальше 5-й страницы без входа нельзя
                print(f"[myauto] {s['key']} {year}: страница {page} закрыта (401), берём что есть")
                break
            r.raise_for_status()
            data = r.json()["data"]
            items += data["items"]
            if page >= data["meta"]["last_page"]:
                break
            time.sleep(1)
        time.sleep(0.5)
    return items


def clean_trim(trim: str, title: str) -> str:
    """'Limited    5TDXBRCH1' → 'Limited';  'Toyota Highlander' → ''"""
    words = []
    for w in (trim or "").split():
        if w.lower() in title.lower():
            continue                                  # повтор марки/модели
        if len(w) >= 8 and any(ch.isdigit() for ch in w):
            continue                                  # кусок VIN
        words.append(w)
    return " ".join(words)[:30]


def normalize(x: dict, s: dict) -> dict | None:
    """Приводим объявление к простому виду и отсеиваем неподходящие."""
    price = x.get("price_usd") or 0
    if price <= 0:                                   # «цена договорная» — пропускаем
        return None
    if x.get("color_id") not in config.COLORS:
        return None
    if (x.get("car_run_km") or 0) > config.MAX_MILEAGE_KM:
        return None
    if not is_in_georgia(x):                         # «в пути» / США — никогда
        return None
    in_georgia = True
    hybrid = x.get("fuel_type_id") in config.HYBRID_FUEL_IDS
    if s.get("hybrid_only") and not hybrid:
        return None

    # курс лари: price_value — цена в GEL, price_usd — в $
    gel_rate = (x.get("price_value") or 0) / price if price else 0
    pred_gel = float(x.get("predicted_price") or 0)
    pred_usd = round(pred_gel / gel_rate) if gel_rate > 1 and pred_gel else None

    car_id = x["car_id"]
    return {
        "id": car_id,
        "search": s["key"],
        "title": s["title"].replace(" Hybrid", ""),
        "trim": clean_trim(x.get("car_model"), s["title"]),
        "year": x.get("prod_year"),
        "price": price,
        "km": x.get("car_run_km") or 0,
        "hybrid": hybrid,
        "engine": round((x.get("engine_volume") or 0) / 1000, 1),
        "awd": x.get("drive_type_id") == config.AWD_DRIVE_ID,
        "color": config.COLORS.get(x.get("color_id"), "?"),
        "location": LOCATIONS.get(x.get("location_id"), "Грузия"),
        "in_georgia": in_georgia,
        "customs_cleared": bool(x.get("customs_passed")),
        "pred_usd": pred_usd,
        "posted": (x.get("order_date") or "")[:16],
        "url": f"https://www.myauto.ge/ru/pr/{car_id}",
        "photo": (f"https://static.tnet.ge/myauto/photos/{x['photo']}/large/{car_id}_1.jpg"
                  if x.get("photo") else None),
    }


def get_cars(searches=None, raw_by_search: dict | None = None) -> list[dict]:
    """raw_by_search — для тестов: готовые ответы вместо похода в интернет."""
    cars, seen = [], set()
    for s in searches or config.SEARCHES:
        raw = raw_by_search[s["key"]] if raw_by_search is not None else fetch_search(s)
        for x in raw:
            c = normalize(x, s)
            if c and c["id"] not in seen:
                seen.add(c["id"])
                cars.append(c)
    return cars
