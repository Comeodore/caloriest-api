from datetime import date, timedelta

from accounts import finish_restore
from test_answers import CM, measured
from test_new_app import WEIGHT

DAY = "2026-01-01"
OLDER = {"X-Caloriest-Contract": "3"}


def test_what_a_measurement_may_be(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        rows = [measured(f"2026-{month:02}-{day:02}", **{field: value}) for day, field in enumerate(CM, 1)
                for month, value in enumerate((5, 300), 1)]
        assert await anna.change(inserts={"measurements": rows}) == {"revision": 1}
        kept = await anna.ask("GET", "/v1/data", 200)
        assert kept["data"]["measurements"] == sorted(rows, key=lambda row: row["day"])

        async def refused(row, reason):
            answer = await anna.change(422, base=1, inserts={**WEIGHT, "measurements": [measured("2026-03-01", waistCm=80), row]})
            assert answer == {"code": "refused", "reason": reason}, row

        for field in CM:
            for value in (4.9, 300.1):
                await refused(measured("2026-03-02", **{field: value}), "measurements_cm_check")
            await refused(measured("2026-03-02", **{field: 50.25}), f"measurements_{field}")
        await refused(measured("2026-03-02"), "measurements_not_empty_check")
        for day in ("1899-12-31", str(date.today() + timedelta(days=40))):
            await refused(measured(day, waistCm=80), "measurements_day_check")
        for day in ("2026-02-30", "infinity"):
            await refused(measured(day, waistCm=80), "measurements_day")
        assert await anna.ask("GET", "/v1/data", 200) == kept, "a part of a refused change was applied"
    running(scenario)


def test_an_update_of_a_measurement(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        row = measured(DAY, waistCm=80.5, neckCm=38)
        await anna.change(inserts={"measurements": [row]})
        for base, (field, value) in enumerate((("waistCm", 81), ("neckCm", None)), 1):
            row[field] = value
            assert await anna.change(base=base, updates={"measurements": [{"day": DAY, field: value}]}) == {"revision": base + 1}
            kept = await anna.ask("GET", "/v1/data", 200)
            assert kept["data"]["measurements"] == [row]
        assert await anna.change(422, base=3, updates={"measurements": [{"day": DAY, "waistCm": None}]}) == {
            "code": "refused", "reason": "measurements_not_empty_check"}
        assert await anna.ask("GET", "/v1/data", 200) == kept
    running(scenario)


def test_two_phones_that_measure_one_day(running):
    async def scenario(phone, pool):
        first, second = phone(), phone()
        await first.sign_in()
        await first.change(inserts={"measurements": [measured(DAY, waistCm=80.5, neckCm=38)]})
        await second.sign_in()
        assert await second.change(base=1, inserts={"measurements": [measured(DAY, waistCm=81, hipsCm=95.5)]}) == {"revision": 2}
        data = (await second.ask("GET", "/v1/data", 200))["data"]
        assert data["measurements"] == [measured(DAY, waistCm=81, hipsCm=95.5)]
        await second.change(base=2, deletes={"measurements": [DAY]})
        assert (await second.ask("GET", "/v1/data", 200))["data"]["measurements"] == []
    running(scenario)


def test_an_app_that_does_not_know_measurements(running):
    async def scenario(phone, pool):
        anna = phone()
        await anna.sign_in()
        rows = [measured(DAY, waistCm=80.5)]
        await anna.change(inserts={"measurements": rows})
        older, tables = phone(), {"foods", "recipes", "profiles", "dailyTargets", "weights", "diaryEntries"}
        older.headers |= OLDER
        await older.sign_in()
        assert set((await older.ask("GET", "/v1/data", 200))["data"]) == tables
        for section, content in (("inserts", rows), ("updates", [{"day": DAY, "waistCm": 90}]), ("deletes", [DAY])):
            assert await older.change(422, base=1, **{section: {"measurements": content}}) == {"code": "refused", "reason": section}
        assert await older.change(base=1, inserts=WEIGHT) == {"revision": 2}

        async with pool.acquire() as conn:
            await finish_restore(conn)
        old = older.epoch
        await older.sign_in()
        copy = {"epoch": older.epoch, "lineage": {old: 5}, "data": {table: [] for table in tables}}
        given = await older.ask("POST", "/v1/data", 200, json=copy)
        assert set(given["data"]) == tables and given["data"]["weights"] == []
        newer = await older.ask("GET", "/v1/data", 200, headers={"X-Caloriest-Contract": "4"})
        assert newer["data"]["measurements"] == rows
    running(scenario)
