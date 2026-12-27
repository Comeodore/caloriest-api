"""The HTTP answers are written by hand in the form of the real ones: Google's terms do not let us keep those."""

import asyncio
import json

import httpx
import pytest
from google import genai
from google.genai import types

from app import main
from app.gemini import GeminiClient, read_answer

CODE = "04820000000017"


def copied(**changes) -> dict:
    return {
        "status": "found",
        "product_name": "Печиво",
        "brand": None,
        "source": "https://shop.example/cookies",
        "quote": "450 ккал | Білки 7 г, жири 18,5 г, вуглеводи 64 г",
        "basis_quote": "Поживна цінність на 100 г",
        "basis": "per_100g",
        "portion": None,
        "kcal": 450,
        "kj": None,
        "protein": 7,
        "fat": 18.5,
        "carbs": 64,
        "is_liquid": False,
        "serving_g": None,
        "serving_name": None,
        **changes,
    }


KETCHUP = copied(
    product_name="Кетчуп", quote="27 ккал, білки 0,4 г, жири 0 г, вуглеводи 6,2 г", basis_quote="Порція 28 г",
    basis="per_portion", portion=28, kcal=27, protein=0.4, fat=0, carbs=6.2,
)


def numbers(answer: dict) -> tuple:
    return tuple(answer[key] for key in ("calories", "protein", "fat", "carbs"))


class TestReading:
    def test_numbers_of_100_g_stay_as_printed(self):
        answer, refused = read_answer(copied())

        assert (answer["found"], refused) == (True, None)
        assert numbers(answer) == (450, 7, 18.5, 64)
        assert (answer["product_name"], answer["is_liquid"]) == ("Печиво", False)

    def test_kilojoules_are_converted_here(self):
        answer, _ = read_answer(copied(quote="1 883 кДж, 7 / 18.5 / 64", kcal=None, kj=1883))

        assert numbers(answer) == (450.0, 7, 18.5, 64)

    @pytest.mark.parametrize("energy", ["1883 кДж/450 ккал", "1 883 кДж / 450 ккал", "450ккал(1883кДж)"])
    @pytest.mark.parametrize("kcal, kj", [(450, 1883), (450, None), (None, 1883)])
    def test_a_label_with_both_units(self, energy, kcal, kj):
        quote = f"{energy}, білки 7,0 г, жири 18,5 г, вуглеводи 64,0 г"

        assert numbers(read_answer(copied(quote=quote, kcal=kcal, kj=kj))[0]) == (450, 7, 18.5, 64)

    def test_the_basis_may_stand_beside_the_numbers(self):
        quote = "На 100 г: 450 ккал, 7 / 18,5 / 64"

        assert read_answer(copied(quote=quote, basis_quote=None))[0]["found"] is True

    def test_numbers_of_100_ml_are_never_shown_as_100_g(self):
        assert read_answer(copied(basis="per_100ml", is_liquid=False))[0]["is_liquid"] is True

    def test_a_number_that_is_not_printed_stays_unknown(self):
        answer, _ = read_answer(copied(quote="450 ккал, білки 7, жири 18.5", carbs=None))

        assert numbers(answer) == (450, 7, 18.5, None)

    @pytest.mark.parametrize("status", ["not_found", "ambiguous"])
    def test_no_product(self, status):
        assert read_answer(copied(status=status)) == ({"found": False}, status)


class TestEvidence:
    @pytest.mark.parametrize("changes", [
        {"source": None},
        {"source": ""},
        {"quote": None},
        {"quote": ""},
        {"basis": "unknown"},
        {"kcal": 451},
        {"kj": 1883},
        {"fat": 18},
        {"carbs": -64},
        {"carbs": float("nan")},
        {"basis_quote": None},
        {"basis_quote": "Поживна цінність порції"},
        {"quote": "2167 кДж / 450 ккал, 7 / 18,5 / 64", "kj": 2167},
        {"quote": "Energy 2 167kJ / 450kcal, 7 / 18.5 / 64", "kj": None},
        {"source": "https://www.atbmarket.com/product/cookies"},
    ], ids=str)
    def test_a_product_without_proof_is_not_found(self, changes):
        answer, refused = read_answer(copied(**changes))

        assert answer == {"found": False}
        assert refused

    @pytest.mark.parametrize("kcal, kj", [(450, 1883), (450, 1850), (1, 5), (0, 0), (42, 180)])
    def test_the_two_energies_of_a_label_may_differ_by_rounding(self, kcal, kj):
        assert read_answer(copied(quote=f"{kcal} ккал / {kj} кДж, 7 / 18,5 / 64", kcal=kcal, kj=kj))[0]["found"] is True

    @pytest.mark.parametrize("changes", [
        {"portion": None},
        {"portion": 0},
        {"portion": 5, "basis_quote": "Порція 5 г"},
        {"portion": 25},
        {"basis": "per_100g"},
    ], ids=str)
    def test_a_portion_needs_its_printed_weight(self, changes):
        assert read_answer({**KETCHUP, **changes})[0] == {"found": False}

    @pytest.mark.parametrize("quote, believed", [
        ("EAN 4820000000017, Печиво", True),
        ("Штрихкод: 4 820000 000017", True),
        ("Штрихкод 4820000000024", False),
        ("Печиво", False),
        (None, False),
    ])
    def test_a_barcode_needs_its_digits(self, quote, believed):
        assert read_answer({**copied(), "barcode_quote": quote}, CODE)[0]["found"] is believed


class Google:
    def __init__(self):
        self.requests = []
        self.text = json.dumps(copied())

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.url.path, json.loads(request.content)))
        candidate = {"content": {"role": "model", "parts": [{"text": self.text}]}, "finishReason": "STOP"}
        return httpx.Response(200, json={"candidates": [candidate]})


@pytest.fixture
def google():
    return Google()


@pytest.fixture
def client(google):
    real = GeminiClient("key", "gemini-3.5-flash-lite", timeout=30)
    http = httpx.AsyncClient(transport=httpx.MockTransport(google))
    real._client = genai.Client(api_key="key", http_options=types.HttpOptions(httpx_async_client=http))
    return real


class TestCall:
    def test_a_question_by_name(self, client, google):
        asyncio.run(client.lookup("печиво"))

        (path, body), = google.requests
        config = body["generationConfig"]
        schema = config["responseJsonSchema"]
        fields = list(schema["properties"])
        assert path.endswith("/gemini-3.5-flash-lite:generateContent")
        assert body["contents"][0]["parts"] == [{"text": "печиво"}]
        assert body["tools"] == [{"googleSearch": {}}]
        assert config["thinkingConfig"] == {"thinking_level": "MEDIUM"}
        assert config["responseMimeType"] == "application/json"
        assert schema["required"] == fields
        assert "barcode_quote" not in fields
        assert max(fields.index(f) for f in ("source", "quote", "basis_quote", "basis", "portion")) < fields.index("kcal")

    def test_a_question_by_barcode_wants_the_digits_shown(self, client, google):
        google.text = json.dumps({**copied(), "barcode_quote": "Штрихкод 4820000000017"})

        assert asyncio.run(client.lookup_barcode(CODE))["found"] is True
        body = google.requests[0][1]
        assert body["contents"][0]["parts"] == [{"text": f"Barcode: {CODE}"}]
        assert "barcode_quote" in body["generationConfig"]["responseJsonSchema"]["required"]

        google.text = json.dumps({**copied(), "barcode_quote": "Штрихкод 4820000000024"})
        assert asyncio.run(client.lookup_barcode(CODE)) == {"found": False}


class TestRoute:
    @pytest.fixture(autouse=True)
    def real_client(self, api, client, monkeypatch):
        monkeypatch.setattr(main.lookup, "gemini", client)

    def test_a_portion_is_answered_per_100_g(self, api, google):
        google.text = json.dumps(KETCHUP)

        response = api.get("/v1/ai", params={"q": "кетчуп"})

        assert response.status_code == 200
        assert response.json()["per100g"] == {"kcal": 96.4, "protein": 1.4, "fat": 0, "carbs": 22.1}

    def test_an_answer_without_proof_is_not_found_and_not_stored(self, api, db, google):
        google.text = json.dumps({**KETCHUP, "basis": "per_100g"})

        response = api.get("/v1/ai", params={"q": "кетчуп"})

        assert (response.status_code, response.json()["reason"]) == (404, "no_macros")
        assert db.products == {}

    @pytest.mark.parametrize("text", ["", "I could not", '{"status": "fou', '{"found": true}'])
    def test_an_unreadable_answer_is_an_error_and_nothing_is_remembered(self, api, db, google, text):
        google.text = text

        response = api.get("/v1/ai", params={"q": "кетчуп"})

        assert (response.status_code, response.json()["reason"]) == (502, "ai_error")
        assert (db.products, db.aliases) == ({}, {})
