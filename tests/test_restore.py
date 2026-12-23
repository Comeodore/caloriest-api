"""What a restore from a backup leaves: ops/firebase-exit/finish_restore.py. That a phone gives its copy back is in
test_answers.py and test_simulator.py, and restore.sh itself in the rehearsal."""
import json

import pytest

from accounts import finish_restore, start_session
from app.sessions import authenticate
from test_sessions import refused


def test_the_sessions_of_the_backup_are_over_and_the_epoch_is_new(in_database, fake):
    """The backup may hold a session that was replaced since."""
    async def go(pool):
        user, token = await start_session(pool, fake.service(), *fake.sheet())
        await pool.execute("UPDATE users SET revision = 3")
        first = await pool.fetchval("SELECT epoch FROM server_state")
        async with pool.acquire() as conn:
            await finish_restore(conn)
            await refused(authenticate(conn, token), "session_ended")
            second = await conn.fetchval("SELECT epoch FROM server_state")
            again, new = await start_session(pool, fake.service(), *fake.sheet())
            assert again == user and (await authenticate(conn, new)).lineage == {str(first): 3}
            await finish_restore(conn)      # repeated after a failure: every earlier epoch stays in the lineage
        lineage = json.loads(await pool.fetchval("SELECT lineage FROM users"))
        assert second != first and lineage == {str(first): 3, str(second): 3}
    in_database(go)


def test_a_restore_that_dies_changes_nothing(in_database, fake):
    async def go(pool):
        _, token = await start_session(pool, fake.service(), *fake.sheet())
        await pool.execute("CREATE FUNCTION fail() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'x'; END $$")
        await pool.execute("CREATE TRIGGER fail BEFORE DELETE ON sessions EXECUTE FUNCTION fail()")
        before = await pool.fetchval("SELECT epoch FROM server_state")
        async with pool.acquire() as conn:
            with pytest.raises(Exception, match="x"):
                await finish_restore(conn)
            assert await conn.fetchval("SELECT epoch FROM server_state") == before
            await authenticate(conn, token)
        assert await pool.fetchval("SELECT lineage FROM users") == "{}"
    in_database(go)
