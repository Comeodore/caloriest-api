-- One fact, one spelling. Works with the previous image: it finds a barcode with and without the zeros, and it lets the
-- unit win over is_liquid, which is what the second statement writes down.
-- updated_at stays: it says when the shop was asked, and orders the products of one barcode.

UPDATE products SET barcode = lpad(barcode, 14, '0') WHERE barcode ~ '^[0-9]{1,13}$';

UPDATE products SET is_liquid = lower(btrim(unit)) IN ('мл', 'ml', 'л', 'l')
WHERE lower(btrim(unit)) IN ('мл', 'ml', 'л', 'l', 'г', 'g', 'гр', 'кг', 'kg')
  AND is_liquid IS DISTINCT FROM (lower(btrim(unit)) IN ('мл', 'ml', 'л', 'l'));

-- Until the column goes (0008), it only repeats is_liquid, as the code writes it.
UPDATE products SET unit = CASE is_liquid WHEN true THEN 'ml' WHEN false THEN 'g' END
WHERE unit IS DISTINCT FROM CASE is_liquid WHEN true THEN 'ml' WHEN false THEN 'g' END;
