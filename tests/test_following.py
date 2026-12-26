"""Shared recipes: one recipe that two people see, over HTTP on a real Postgres with the rights of the service."""
import asyncio
import uuid

import pytest

from accounts import finish_restore, waits_for_a_lock
from app import main
from test_answers import food, recipe
from test_user_content import JPEG, files_in, upload

PROFILE = {"displayName": "Ann", "sex": "female", "dateOfBirth": "1990-05-05", "heightCm": 170, "activity": "light", "goal": "maintain",
           "targetWeightKg": None, "pacePercent": None, "manualKcal": None, "manualProteinG": None, "manualFatG": None, "manualCarbsG": None}
DAY = {"day": "2026-12-26", "meal": "lunch", "createdAt": "2026-12-26T10:00:00.000Z"}
NUMBERS = ("name", "brand", "source", "catalogSlug", "hasImage", "emoji", "barcode", "isLiquid", "kcalPer100", "proteinPer100",
           "fatPer100", "carbsPer100", "servingG", "packageG")


def entry(**of):
    return {"id": str(uuid.uuid4()), "foodId": None, "recipeId": None, "grams": 150, "kcal": 321.5, "proteinG": None, "fatG": None,
            "carbsG": None, **DAY, **of}


class Person:
    """A phone that always knows the newest revision, and its rows."""

    def __init__(self, phone):
        self.phone, self.revision, self.rows = phone, 0, None

    @classmethod
    async def start(cls, phone, name):
        self = cls(phone(name))
        await self.phone.sign_in()
        await self.look()
        return self

    async def look(self, status=200):
        copy = await self.phone.ask("GET", "/v1/data", 200)
        news = copy["revision"] - self.revision
        self.revision, self.rows = copy["revision"], copy["data"]
        return news

    async def write(self, status=200, **parts):
        answer = await self.phone.change(status, self.revision, **parts)
        if status == 200:
            await self.look()
        return answer

    @property
    def recipes(self):
        return self.rows["recipes"]

    def of(self, recipe):
        """The recipe without its ids: what a person sees."""
        foods = {food["id"]: food for food in self.rows["foods"]}
        return ({name: recipe[name] for name in ("name", "description", "emoji", "isLiquid", "cookedWeightG")},
                [({name: foods[item["foodId"]][name] for name in NUMBERS}, item["grams"]) for item in recipe["ingredients"]])

    async def invite(self, *recipes, status=200):
        answer = await self.phone.ask("POST", "/v1/recipe-invite", status, json={"recipeIds": [each["id"] for each in recipes]})
        return answer.get("token", answer)

    async def join(self, token, status=200):
        answer = await self.phone.ask("POST", f"/v1/recipe-invite/{token}/accept", status)
        await self.look()
        return answer


async def shared(phone, photo=False):
    """Ann's soup of two products, which Bob received."""
    ann, bob = [await Person.start(phone, name) for name in ("ann", "bob")]
    beet = {**food("Beet"), "barcode": "00000000000017", "catalogSlug": "zakaz:17", "hasImage": True, "servingG": 50}
    stock = {**food("Stock"), "inLibrary": False, "proteinPer100": None, "fatPer100": None, "carbsPer100": None}
    soup = {**recipe(beet["id"]), "description": "Boil it", "emoji": "🍲", "photoId": await upload(ann.phone) if photo else None}
    soup["ingredients"].append({"id": str(uuid.uuid4()), "foodId": stock["id"], "grams": 500})
    await ann.write(inserts={"profiles": [PROFILE], "foods": [beet, stock], "recipes": [soup]})
    token = await ann.invite(soup)
    await bob.join(token)
    return ann, bob, soup, token


def test_the_receiver_gets_the_recipe_as_it_is(running):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        mine, = bob.recipes

        assert bob.of(mine) == ann.of(soup)
        assert (mine["isReceived"], mine["authorName"], mine["inLibrary"]) == (True, "Ann", True)
        assert (ann.recipes[0]["isReceived"], ann.recipes[0]["authorName"]) == (False, None)
        assert bob.revision == 1, "one step for one new recipe"
        assert {(row["inLibrary"], row["lastUsedInRecipeAt"]) for row in bob.rows["foods"]} == {(False, None)}, "not among his products"
        ids = {str(value) for value in (soup["id"], ann.phone.user, *(row["id"] for row in ann.rows["foods"]))}
        assert not ids & {mine["id"], *(row["id"] for row in bob.rows["foods"])}, "an id of the author"
    running(scenario)


def test_the_link_before_and_after(running):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        eve = await Person.start(phone, "eve")
        states = {}
        for person in (ann, bob, eve):
            seen = await person.phone.ask("GET", f"/v1/recipe-invite/{token}", 200)
            offer, = seen["recipes"]
            states[person] = offer["state"]
        assert list(states.values()) == ["yours", "added", "new"]
        assert offer["recipe"]["authorName"] == "Ann" and not eve.recipes, "looking adds nothing"
        eve.rows = {"foods": offer["foods"], "recipes": [offer["recipe"]]}
        assert eve.of(offer["recipe"]) == ann.of(soup)
        assert set(offer["recipe"]) == set(ann.recipes[0]) and set(offer["foods"][0]) == set(ann.rows["foods"][0])
        assert soup["id"] not in str(seen) and ann.phone.user not in str(seen)

        again = await bob.join(token)
        assert (again, len(bob.recipes), bob.revision) == ({"recipeIds": [bob.recipes[0]["id"]]}, 1, 1)
        assert await ann.join(token) == {"recipeIds": [soup["id"]]} and len(ann.recipes) == 1
        assert len({str(answer) for answer in await asyncio.gather(*(eve.join(token) for _ in range(4)))}) == 1, "a double tap"
        assert len(eve.recipes) == 1
    running(scenario)


def test_links_that_lead_nowhere(running):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        stranger = {**soup, "id": str(uuid.uuid4())}
        for recipes in ([stranger], [soup, stranger], [bob.recipes[0]]):
            assert await ann.invite(*recipes, status=404) == {"code": "not_found"}
        for wrong in ([], [soup] * 2, [{"id": "x"}], [{"id": str(uuid.uuid4())} for _ in range(16)]):
            assert (await ann.invite(*wrong, status=422))["code"] == "refused"
        old = await ann.invite(soup)
        await pool.execute("UPDATE recipe_invites SET expires_at = now() WHERE token = $1", old)
        gone = [old, "a" * 22]
        await ann.write(updates={"recipes": [{"id": soup["id"], "inLibrary": False, "photoId": None}]})
        for link in [*gone, token]:
            for method, path in (("GET", ""), ("POST", "/accept")):
                assert await bob.phone.ask(method, f"/v1/recipe-invite/{link}{path}", 404) == {"code": "not_found"}
                assert (await bob.phone.ask(method, f"/v1/recipe-invite/{link}{path}", 401, headers={"Authorization": ""}))["code"] == "invalid_token"
    running(scenario)


def test_a_received_recipe_is_shared_on(running):
    """The next person follows the author, whatever becomes of the one who sent the link."""
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        eve = await Person.start(phone, "eve")
        bread = food("Bread")
        await bob.write(inserts={"foods": [bread], "recipes": [toast := {**recipe(bread["id"]), "name": "Toast"}], "profiles": [{**PROFILE, "displayName": "Bob"}]})
        passed_on = await bob.invite(next(row for row in bob.recipes if row["isReceived"]), toast)
        assert [(row["state"], row["recipe"]["authorName"]) for row in (await ann.phone.ask("GET", f"/v1/recipe-invite/{passed_on}", 200))["recipes"]] == [
            ("yours", "Ann"), ("new", "Bob")]
        assert soup["id"] in (await ann.join(passed_on))["recipeIds"] and len(ann.recipes) == 2, "her own soup is not added"
        await eve.join(passed_on)
        assert {(row["name"], row["authorName"]) for row in eve.recipes} == {("Soup", "Ann"), ("Toast", "Bob")}
        assert {row["name"] for row in eve.rows["foods"]} == {"Beet", "Stock", "Bread"}

        await bob.phone.ask("DELETE", "/v1/account", 200)
        await ann.look()
        await ann.write(updates={"recipes": [{"id": soup["id"], "name": "Edited"}]})
        await eve.look()
        assert {(row["name"], row["isReceived"]) for row in eve.recipes} == {("Edited", True), ("Toast", False)}
        assert await eve.phone.ask("GET", f"/v1/recipe-invite/{passed_on}", 404) == {"code": "not_found"}
    running(scenario)


def test_every_edit_of_the_author_arrives(running):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        beet = soup["ingredients"][0]["foodId"]
        salt = food("Salt")
        edits = [
            {"updates": {"recipes": [{"id": soup["id"], "name": "Borscht", "description": None, "cookedWeightG": 700, "isLiquid": True}]}},
            {"updates": {"foods": [{"id": beet, "kcalPer100": 43.25, "proteinPer100": 1, "fatPer100": 2, "carbsPer100": 3}]}},
            {"inserts": {"foods": [salt]}, "updates": {"recipes": [{"id": soup["id"], "ingredients": [
                {"id": str(uuid.uuid4()), "foodId": salt["id"], "grams": 3}, {"id": str(uuid.uuid4()), "foodId": beet, "grams": 99}]}]}},
        ]
        for edit in edits:
            await ann.write(**edit)
            assert await bob.look() == 1 and bob.of(bob.recipes[0]) == ann.of(ann.recipes[0])
        assert sorted(row["name"] for row in bob.rows["foods"]) == ["Beet", "Salt"], "what the recipe no longer has is gone"
        await ann.write(updates={"profiles": [{"displayName": None}]})
        assert await bob.look() == 1 and bob.recipes[0]["authorName"] is None
        for nothing in ({"foods": [{"id": beet, "lastUsedInRecipeAt": "2026-12-26T10:00:00.000Z"}]}, {"profiles": [{"heightCm": 171}]}):
            await ann.write(updates=nothing)
            assert await bob.look() == 0, "nothing of it is his"
    running(scenario)


def test_the_diary_keeps_its_numbers(running):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        await bob.write(inserts={"diaryEntries": [eaten := entry(recipeId=bob.recipes[0]["id"])]})
        await ann.write(updates={"recipes": [{"id": soup["id"], "cookedWeightG": 100}]})
        await bob.look()
        assert bob.rows["diaryEntries"] == [eaten] and not ann.rows["diaryEntries"]
    running(scenario)


def test_the_receiver_can_change_nothing(running):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone, photo=True)
        bread = food("Bread")
        await bob.write(inserts={"foods": [bread]})
        mine, hidden = bob.recipes[0], next(row for row in bob.rows["foods"] if row["name"] == "Beet")
        own = {**recipe(bread["id"]), "name": "Toast"}
        before = bob.rows
        for reason, part in (
            ("received_recipe", {"updates": {"recipes": [{"id": mine["id"], "name": "Mine"}]}}),
            ("received_recipe", {"updates": {"recipes": [{"id": mine["id"], "photoId": None}]}}),
            ("received_recipe", {"updates": {"recipes": [{"id": mine["id"], "ingredients": own["ingredients"]}]}}),
            ("received_recipe", {"updates": {"foods": [{"id": hidden["id"], "name": "Mine"}]}}),
            ("received_recipe", {"updates": {"foods": [{"id": hidden["id"], "inLibrary": True}]}}),
            ("received_product", {"inserts": {"recipes": [recipe(hidden["id"])]}}),
            ("received_product", {"inserts": {"diaryEntries": [entry(foodId=hidden["id"], kcal=10)]}}),
        ):
            assert await bob.write(422, **part) == {"code": "refused", "reason": reason}, part
        assert await bob.phone.ask("DELETE", f"/v1/recipe-image/{soup['photoId']}", 200) == {"deleted": False}
        assert await bob.phone.ask("DELETE", f"/v1/recipe-image/{mine['photoId']}", 409) == {"code": "photo_in_use"}
        await bob.look()
        assert bob.rows == before
        await bob.write(inserts={"recipes": [own]})
    running(scenario)


@pytest.mark.parametrize("eaten", [False, True])
def test_the_receiver_takes_it_out_of_his_list(running, eaten):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        mine = bob.recipes[0]["id"]
        if eaten:
            await bob.write(inserts={"diaryEntries": [entry(recipeId=mine)]})
        known = bob.revision
        answer = await bob.write(**({"updates": {"recipes": [{"id": mine, "inLibrary": False}]}} if eaten else {"deletes": {"recipes": [mine]}}))
        assert answer["revision"] == known + 2, "so that his phone looks at what else changed"
        assert [(row["inLibrary"], row["isReceived"]) for row in bob.recipes] == ([(False, False)] if eaten else [])
        assert len(bob.rows["foods"]) == (2 if eaten else 0), "no product is left behind"

        await ann.look()
        assert len(ann.recipes) == 1 and ann.revision == 1, "the author hears nothing of it"
        await ann.write(updates={"recipes": [{"id": soup["id"], "name": "New"}]})
        assert await bob.look() == 0
        await bob.join(token)
        assert [row["name"] for row in bob.recipes if row["isReceived"]] == ["New"], "the link brings it back"
    running(scenario)


@pytest.mark.parametrize("how", ["deletes it", "hides it", "leaves"])
def test_the_recipe_stays_when_the_author_goes(running, photo_folder, how):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone, photo=True)
        await bob.write(inserts={"diaryEntries": [entry(recipeId=bob.recipes[0]["id"])]})
        before = bob.rows
        if how == "deletes it":
            await ann.write(deletes={"recipes": [soup["id"]]})
        elif how == "hides it":
            await ann.write(updates={"recipes": [{"id": soup["id"], "inLibrary": False, "photoId": None}]})
        else:
            await ann.phone.ask("DELETE", "/v1/account", 200)
        assert await bob.look() == 1
        assert bob.rows == {**before, "recipes": [{**before["recipes"][0], "isReceived": False, "authorName": None}]}
        mine = bob.recipes[0]
        assert (await bob.phone.client.get(f"/v1/recipe-image/{mine['photoId']}")).content == JPEG
        await bob.write(updates={"recipes": [{"id": mine["id"], "name": "Mine now"}], "foods": [{"id": mine["ingredients"][0]["foodId"], "name": "Too"}]})
        eve = await Person.start(phone, "eve")
        await eve.join(await bob.invite(mine))
        assert eve.of(eve.recipes[0]) == bob.of(bob.recipes[0]), "and he can share it"
        assert await pool.fetchval("SELECT count(*) FROM recipe_invites WHERE token = $1", token) == (how != "leaves")
    running(scenario)


def test_the_photo_is_a_copy_that_follows(running, photo_folder):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone, photo=True)
        first = bob.recipes[0]["photoId"]
        assert first != soup["photoId"] and sorted(files_in(photo_folder)) == sorted([f"{first}.jpg", f"{soup['photoId']}.jpg"])
        second = await upload(ann.phone)
        await ann.write(updates={"recipes": [{"id": soup["id"], "photoId": second}]})
        await bob.look()
        mine = bob.recipes[0]["photoId"]
        assert mine not in (first, second) and first not in str(files_in(photo_folder)), "his old copy is gone"
        assert await pool.fetchval("SELECT user_id FROM recipe_images WHERE id = $1", mine) == uuid.UUID(bob.phone.user)

        lost = await upload(ann.phone)
        (photo_folder / f"{lost}.jpg").unlink()
        await ann.write(updates={"recipes": [{"id": soup["id"], "photoId": lost, "name": "Without a file"}]})
        await bob.look()
        assert (bob.recipes[0]["photoId"], bob.recipes[0]["name"]) == (None, "Without a file"), "the recipe is worth more than its photo"
    running(scenario)


def test_two_people_who_follow_each_other_save_at_once(running):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        bread = food("Bread")
        toast = {**recipe(bread["id"]), "name": "Toast"}
        await bob.write(inserts={"foods": [bread], "recipes": [toast]})
        await ann.join(await bob.invite(toast))
        for round_ in range(15):
            save = lambda person, mine: person.phone.client.post("/v1/changes", headers=person.phone.headers, json={  # noqa: E731
                "id": str(uuid.uuid4()), "epoch": person.phone.epoch, "baseRevision": person.revision,
                "updates": {"recipes": [{"id": mine["id"], "name": f"{mine['name']} {round_}"}]}})
            answers = await asyncio.gather(save(ann, soup), save(bob, toast))
            assert {answer.status_code for answer in answers} <= {200, 409}, [answer.text for answer in answers]
            await ann.look()
            await bob.look()
            names = [{(row["name"], row["isReceived"]) for row in person.recipes} for person in (ann, bob)]
            assert {(name, not received) for name, received in names[0]} == names[1]
    running(scenario)


def test_joining_while_the_author_saves(running):
    """Otherwise the receiver would have the version from before the save until the next one."""
    async def scenario(phone, pool):
        ann, bob = [await Person.start(phone, name) for name in ("ann", "bob")]
        beet = food("Beet")
        await ann.write(inserts={"foods": [beet], "recipes": [soup := recipe(beet["id"])]})
        token = await ann.invite(soup)
        async with pool.acquire() as db, db.transaction():
            await db.execute("SELECT FROM users WHERE id = $1 FOR UPDATE", uuid.UUID(ann.phone.user))
            await db.execute("UPDATE recipes SET name = 'Newer' WHERE user_id = $1", uuid.UUID(ann.phone.user))
            joining = asyncio.create_task(bob.join(token))
            await waits_for_a_lock(pool, joining)
        await joining
        assert bob.recipes[0]["name"] == "Newer"
    running(scenario)


def test_a_fault_at_the_receiver_does_not_hold_the_author(running, caplog):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        await pool.execute("ALTER TABLE recipes ADD CONSTRAINT a_fault CHECK (user_id <> '%s' OR name <> 'Trouble')" % bob.phone.user)
        await ann.write(updates={"recipes": [{"id": soup["id"], "name": "Trouble"}]})
        assert await bob.look() == 0 and bob.recipes[0]["name"] == "Soup"
        assert "a received recipe was not brought up to date: a_fault" in caplog.text
        await pool.execute("ALTER TABLE recipes DROP CONSTRAINT a_fault")
        await main.server.every_night()
        assert await bob.look() == 1 and bob.recipes[0]["name"] == "Trouble"
        await main.server.every_night()
        assert await bob.look() == 0
    running(scenario)


def test_what_an_older_image_left_behind(running):
    """It writes and hides recipes and knows no lines. The night after its return settles it, and nobody loses a recipe."""
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        bread = food("Bread")
        await ann.write(inserts={"foods": [bread], "recipes": [toast := {**recipe(bread["id"]), "name": "Toast"}]})
        await bob.join(await ann.invite(toast))
        await pool.execute("UPDATE recipes SET in_library = false, photo_id = NULL WHERE id = $1", uuid.UUID(soup["id"]))
        await pool.execute("UPDATE recipes SET name = 'Rye' WHERE id = $1", uuid.UUID(toast["id"]))
        await main.server.every_night()
        await bob.look()
        assert {(row["name"], row["inLibrary"], row["isReceived"]) for row in bob.recipes} == {("Soup", True, False), ("Rye", True, True)}
    running(scenario)


def test_an_account_that_came_back_from_a_backup(running):
    """Its revision may not rise before its phone has spoken, or newer data on the phone would be lost."""
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        await ann.write(inserts={"recipes": [toast := {**recipe(soup["ingredients"][0]["foodId"]), "name": "Toast"}]})
        await bob.join(await ann.invite(toast))
        async with pool.acquire() as conn:
            await finish_restore(conn)
        backup, known, old_epoch = bob.rows, bob.revision, bob.phone.epoch
        for person in (ann, bob):
            await person.phone.sign_in()
        await ann.write(deletes={"recipes": [toast["id"]]})
        await ann.write(updates={"recipes": [{"id": soup["id"], "name": "Edited"}]})
        assert await bob.look() == 0, "he hears of nothing yet"
        ahead = await bob.phone.ask("GET", "/v1/data", 409, params={"epoch": old_epoch, "knownRevision": known + 3})
        assert ahead["restoredFrom"] == {old_epoch: known}

        # His phone is ahead: after the backup the author had deleted the soup too, and he made it his own.
        own = [{**row, "isReceived": False, "authorName": None, "name": "My " + row["name"]} for row in backup["recipes"]]
        copy = {"epoch": bob.phone.epoch, "lineage": {old_epoch: known + 3}, "data": {**backup, "recipes": own}}
        given = await bob.phone.ask("POST", "/v1/data", 200, json=copy)
        assert {(row["name"], row["isReceived"]) for row in given["data"]["recipes"]} == {("My Soup", False), ("My Toast", False)}
    running(scenario)


def test_a_phone_that_is_not_ahead_catches_up_with_its_first_change(running):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        async with pool.acquire() as conn:
            await finish_restore(conn)
        for person in (ann, bob):
            await person.phone.sign_in()
        await ann.write(updates={"recipes": [{"id": soup["id"], "name": "Edited"}]})
        await bob.look()
        assert bob.recipes[0]["name"] == "Soup"
        known = bob.revision
        assert await bob.write(inserts={"weights": [{"day": "2026-01-01", "kg": 70}]}) == {"revision": known + 2}
        assert bob.recipes[0]["name"] == "Edited"
    running(scenario)


def test_an_author_whose_phone_gives_its_copy_back(running):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        await ann.write(inserts={"recipes": [toast := {**recipe(soup["ingredients"][0]["foodId"]), "name": "Toast"}]})
        await bob.join(await ann.invite(toast))
        rows, known, old_epoch = ann.rows, ann.revision, ann.phone.epoch
        async with pool.acquire() as conn:
            await finish_restore(conn)
        for person in (ann, bob):
            await person.phone.sign_in()
        await bob.write(inserts={"weights": [{"day": "2026-01-01", "kg": 70}]})
        newer = [{**row, "name": "Newer soup"} for row in rows["recipes"] if row["id"] == soup["id"]]
        copy = {"epoch": ann.phone.epoch, "lineage": {old_epoch: known + 1}, "data": {**rows, "recipes": newer}}
        await ann.phone.ask("POST", "/v1/data", 200, json=copy)
        assert await bob.look() == 1
        assert {(row["name"], row["isReceived"]) for row in bob.recipes} == {("Newer soup", True), ("Toast", False)}
        await bob.phone.ask("GET", f"/v1/recipe-invite/{token}", 200)
    running(scenario)


def test_an_older_app(running):
    """Build 40 speaks contract 2: it is an author like any other, and it sees a received recipe as an ordinary one."""
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        for person in (ann, bob):
            person.phone.headers["X-Caloriest-Contract"] = "2"
            await person.look()
            assert not {"isReceived", "authorName"} & set(person.recipes[0])
        await ann.write(updates={"recipes": [{"id": soup["id"], "name": "Edited"}]})
        assert await bob.look() == 1 and bob.of(bob.recipes[0]) == ann.of(ann.recipes[0])
        assert (await bob.write(422, updates={"recipes": [{"id": bob.recipes[0]["id"], "name": "Mine"}]}))["reason"] == "received_recipe"
        assert (await ann.phone.client.get(f"/v1/recipe-share/{token}")).json() == {"v": 2, "d": []}, 'it says "Update Caloriest"'
        await bob.write(deletes={"recipes": [bob.recipes[0]["id"]]})
        assert not bob.recipes
    running(scenario)


def test_twenty_people(running, monkeypatch):
    monkeypatch.setattr("app.sync.MAX_READERS", 1)

    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone)
        eve = await Person.start(phone, "eve")
        assert await eve.join(token, 409) == {"code": "too_many_readers"}
        assert not eve.recipes and eve.revision == 0
    running(scenario)


def test_the_log_names_no_link(running, caplog):
    async def scenario(phone, pool):
        ann, bob, soup, token = await shared(phone, photo=True)
        ours = "\n".join(record.getMessage() for record in caplog.records if record.name.startswith("app."))
        assert not [secret for secret in (token, ann.phone.user, bob.phone.user, soup["photoId"], soup["name"]) if secret in ours]
    caplog.set_level("INFO")
    running(scenario)
