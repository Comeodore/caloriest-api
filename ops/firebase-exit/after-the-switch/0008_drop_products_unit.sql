-- AFTER RELEASE N. Move it into migrations/ in the release after the one that stopped reading and writing the column, and
-- only when that release runs and no older image will be started again: an older one names the column in every upsert.

ALTER TABLE products DROP COLUMN unit;
