-- No product and no recipe has an emoji. The image that made contract 5 is the first that names none of this; an older one names
-- the columns in every write and cannot be started again after this. The checks of the columns go with them.

DROP TABLE emoji_picks;
ALTER TABLE products DROP COLUMN emoji;
ALTER TABLE foods DROP COLUMN emoji;
ALTER TABLE recipes DROP COLUMN emoji;
