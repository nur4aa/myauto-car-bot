"""Быстрые проверки логики. Запуск: python -m pytest tests -q  (или python tests/test_bot.py)"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import bot, config, kg_market, myauto  # noqa: E402

FX = ROOT / "tests" / "fixtures"


def load():
    ge = json.loads((FX / "myauto.json").read_text())
    kg = json.loads((FX / "mashina.json").read_text())
    cars = myauto.get_cars(raw_by_search=ge)
    market = kg_market.get_market(config.SEARCHES, raw_by_search=kg)
    return [bot.score(c, market) for c in cars]


def test_filters():
    cars = load()
    assert cars, "должны быть машины"
    for c in cars:
        assert c["price"] > 0 and c["km"] <= config.MAX_MILEAGE_KM
        assert c["color"] in config.COLORS.values()
        assert c["in_georgia"]                      # «в пути» и США отсеяны
        if c["search"] == "hl":
            assert c["hybrid"]
        if c["search"] == "crv":
            assert 2020 <= c["year"] <= 2022


def test_state_new_drop_skip():
    cars = load()
    picks = bot.pick(cars, {"sent": {}})
    assert picks and all(p["status"] == "new" for p in picks)
    first = picks[0]
    # уже отправляли по той же цене → не повторяем
    st = {"sent": {str(first["id"]): {"price": first["price"], "ts": "2099"}}}
    assert first["id"] not in [p["id"] for p in bot.pick(load(), st)]
    # цена упала на $500 → показываем снова как 📉
    st = {"sent": {str(first["id"]): {"price": first["price"] + 500, "ts": "2099"}}}
    again = [p for p in bot.pick(load(), st) if p["id"] == first["id"]]
    assert again and again[0]["status"] == "drop"


def test_only_in_georgia():
    ge = json.loads((FX / "myauto.json").read_text())
    transit = [x["car_id"] for s in ge.values() for x in s if x["parent_loc_id"] != 1]
    assert transit, "в тестовых данных есть машины «в пути»"
    ids = {c["id"] for c in myauto.get_cars(raw_by_search=ge)}
    assert not ids & set(transit)
    assert not myauto.is_in_georgia({"parent_loc_id": 1, "location_id": 23})


def test_params():
    p = myauto.build_params(config.SEARCHES[1], 1)
    assert p["Mans"] == "41.1105" and p["FuelTypes"] == "6.11" and p["Colors"] == "1.12.13"
    assert "ProdYearTo" not in p
    p = myauto.build_params(config.SEARCHES[1], 1, year=2021)
    assert p["ProdYearFrom"] == p["ProdYearTo"] == 2021
    assert myauto.years_of(config.SEARCHES[0]) == [2020, 2021, 2022]


def test_trim_and_caption():
    assert myauto.clean_trim("Limited    5TDXBRCH1", "Toyota Highlander") == "Limited"
    assert myauto.clean_trim("Toyota Highlander", "Toyota Highlander") == ""
    for c in bot.pick(load(), {"sent": {}}):
        assert len(bot.caption(c)) < 1024           # лимит подписи к фото в Telegram


def test_kg_index():
    rows = [{"year": 2021, "km": 50000, "usd": u, "hybrid": True} for u in (30000, 31000, 32000, 5000)]
    idx = kg_market.build_index(rows)
    assert idx[(2021, True)]["median"] == 31000     # $5000 — выброс, отрезан


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
