"""Упавшая запись под `_write_lock` не оставляет открытой транзакцию на общем
соединении: иначе следующие записи шли внутри зависшей и сыпались
«database is locked» пачкой (28.11.2026)."""

import pytest

import db


@pytest.mark.asyncio
async def test_failed_write_is_rolled_back(fresh_db):
    with pytest.raises(RuntimeError):
        async with db._write_lock:
            await db.conn().execute("CREATE TABLE IF NOT EXISTS t_lock (x INTEGER)")
            await db.conn().commit()
            await db.conn().execute("INSERT INTO t_lock VALUES (1)")
            assert db.conn().in_transaction
            raise RuntimeError("boom")
    assert not db.conn().in_transaction
    assert not db._write_lock.locked()
    cur = await db.conn().execute("SELECT COUNT(*) FROM t_lock")
    assert (await cur.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_successful_write_untouched(fresh_db):
    async with db._write_lock:
        await db.conn().execute("CREATE TABLE IF NOT EXISTS t_lock2 (x INTEGER)")
        await db.conn().execute("INSERT INTO t_lock2 VALUES (1)")
        await db.conn().commit()
    cur = await db.conn().execute("SELECT COUNT(*) FROM t_lock2")
    assert (await cur.fetchone())[0] == 1
