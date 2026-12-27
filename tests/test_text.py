import pytest

from app.merge import merge_results
from app.text import dedup_key


def shop_item(name, brand="Ферма", ean="04820000000017", kcal=117):
    return {"provenance": "zakaz", "ean": ean, "name": name, "brand": brand,
            "per100g": {"kcal": kcal, "protein": 18, "fat": 5, "carbs": 0}}


def silpo_item(name, brand="Ферма", pid="s1"):
    return {"provenance": "silpo", "id": pid, "name": name, "brand": brand,
            "per100g": {"kcal": 117, "protein": 18, "fat": 5, "carbs": 0}}


@pytest.mark.parametrize("one, other", [
    ("Сир кисломолочний 5%", "Сир кисломолочний 9%"),
    ("Сир кисломолочний 5% 350г", "Сир кисломолочний 9% 350г"),
    ("Молоко 1%", "Молоко 2,5%"),
    ("Вершки 10%", "Вершки 1%"),
])
def test_another_fat_content_is_another_product(one, other):
    assert dedup_key(one, "Ферма") != dedup_key(other, "Ферма")


@pytest.mark.parametrize("one, other", [
    ("Сир кисломолочний 5%", "Сир кисломолочний 5,0%"),
    ("Молоко 2,5%", "Молоко 2.50 %"),
    ("Сир кисломолочний 5% 350г", "Сир кисломолочний 5%"),
    ("Сир кисломолочний 5% 350г", "Сир кисломолочний 5% 0,2 кг"),
    ("Йогурт 2% 4 х 100 г", "Йогурт 2%"),
    ("Сирок 9% 90г*6", "Сирок 9%"),
])
def test_the_same_product_has_one_key(one, other):
    assert dedup_key(one, "Ферма") == dedup_key(other, "Ферма")


def test_search_keeps_every_fat_content():
    merged = merge_results(
        [shop_item("Сир кисломолочний Ферма 5% 350г"), shop_item("Сир кисломолочний Ферма 9% 350г", ean="04820000000024")],
        [silpo_item("Сир кисломолочний Ферма 9%"), silpo_item("Сир кисломолочний Ферма 0%", pid="s2")],
    )

    assert [i["slug"] for i in merged] == ["zakaz:04820000000017", "zakaz:04820000000024", "silpo:s2"]
