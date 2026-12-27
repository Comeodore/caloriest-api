-- is_liquid says the same since 0002. The image that made 0005 is the first that does not name the column; an older one
-- names it in every upsert and cannot be started again after this.

ALTER TABLE products DROP COLUMN unit;
