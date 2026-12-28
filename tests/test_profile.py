from test_answers import PROFILE
from test_measurements import OLDER

CALCULATED = {**PROFILE, "calculatedForKg": 70.5}


async def profile(phone, **more):
    row, = (await phone.ask("GET", "/v1/data", 200, **more))["data"]["profiles"]
    return row


def test_the_weight_that_a_target_was_calculated_for(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        await anna.change(inserts={"profiles": [CALCULATED]})
        assert await profile(anna) == CALCULATED
        for base, value in enumerate((None, 30, 220), 1):
            await anna.change(base=base, updates={"profiles": [{"calculatedForKg": value}]})
            assert await profile(anna) == {**PROFILE, "calculatedForKg": value}
        for value, reason in ((29.9, "profiles_calculated_for_kg_check"), (220.1, "profiles_calculated_for_kg_check"),
                              (70.25, "profiles_calculatedForKg")):
            for parts in ({"inserts": {"profiles": [{**PROFILE, "calculatedForKg": value}]}},
                          {"updates": {"profiles": [{"calculatedForKg": value}]}}):
                assert await anna.change(422, base=4, **parts) == {"code": "refused", "reason": reason}, value
    running(scenario)


def test_an_app_that_does_not_know_that_weight(running):
    async def scenario(phone, pool):
        anna, older = phone(), phone()
        await anna.sign_in()
        await anna.change(inserts={"profiles": [CALCULATED]})
        older.headers |= OLDER
        await older.sign_in()
        known = {name: value for name, value in PROFILE.items() if name != "calculatedForKg"}
        assert await profile(older) == known
        assert await older.change(422, base=1, updates={"profiles": [{"calculatedForKg": 71}]}) == {
            "code": "refused", "reason": "profiles_fields"}
        by_hand = {"manualKcal": 2000, "manualProteinG": 120, "manualFatG": 70, "manualCarbsG": 200}
        await older.change(base=1, inserts={"profiles": [{**known, "heightCm": 171}]})
        await older.change(base=2, updates={"profiles": [by_hand]})
        assert await profile(older) == {**known, "heightCm": 171, **by_hand}
        assert await profile(older, headers={"X-Caloriest-Contract": "4"}) == {**CALCULATED, "heightCm": 171, **by_hand}
    running(scenario)
