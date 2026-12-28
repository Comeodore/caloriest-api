-- The body weight that the calculated target was made for. NULL: no phone has recorded it yet.
-- Works with the previous image, which does not know the column.

ALTER TABLE profiles
    ADD COLUMN calculated_for_kg numeric(4, 1),
    ADD CONSTRAINT profiles_calculated_for_kg_check CHECK (calculated_for_kg BETWEEN 30 AND 220);
