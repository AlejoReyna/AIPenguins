-- Five disco party guests (party dress + wig). Run with bot sessions stopped.
BEGIN;
LOCK TABLE penguin IN SHARE ROW EXCLUSIVE MODE;

DO $$
DECLARE
    names text[] := ARRAY['fiestalila','fiestasol','fiestamar','fiestaverde','fiestaglam'];
    missing int;
BEGIN
    SELECT count(*) INTO missing FROM penguin WHERE lower(username) = ANY(names);
    IF missing <> 5 THEN
        RAISE EXCEPTION 'Register the five party guest accounts first (scripts/prepare-party-guests.py)';
    END IF;
    IF (SELECT count(*) FROM item WHERE (id, type) IN
        ((253,5),(784,5),(4067,5),(796,5),(4068,5),(650,2),(652,2),(656,2),(657,2),(1544,2))) <> 10 THEN
        RAISE EXCEPTION 'Required dress / wig items missing from catalog';
    END IF;
END $$;

INSERT INTO penguin_item (penguin_id, item_id)
SELECT p.id, outfit.item_id
FROM penguin AS p
JOIN (VALUES
    ('fiestalila', 253), ('fiestalila', 657),
    ('fiestasol', 784), ('fiestasol', 652),
    ('fiestamar', 4067), ('fiestamar', 656),
    ('fiestaverde', 796), ('fiestaverde', 650),
    ('fiestaglam', 4068), ('fiestaglam', 1544))
     AS outfit(username, item_id) ON lower(p.username) = outfit.username
ON CONFLICT (penguin_id, item_id) DO NOTHING;

UPDATE penguin SET
    nickname = CASE lower(username)
        WHEN 'fiestalila' THEN 'Lila'
        WHEN 'fiestasol' THEN 'Sol'
        WHEN 'fiestamar' THEN 'Mar'
        WHEN 'fiestaverde' THEN 'Vera'
        WHEN 'fiestaglam' THEN 'Glam' END,
    head = CASE lower(username)
        WHEN 'fiestalila' THEN 657 WHEN 'fiestasol' THEN 652 WHEN 'fiestamar' THEN 656
        WHEN 'fiestaverde' THEN 650 WHEN 'fiestaglam' THEN 1544 END,
    body = CASE lower(username)
        WHEN 'fiestalila' THEN 253 WHEN 'fiestasol' THEN 784 WHEN 'fiestamar' THEN 4067
        WHEN 'fiestaverde' THEN 796 WHEN 'fiestaglam' THEN 4068 END
WHERE lower(username) IN ('fiestalila','fiestasol','fiestamar','fiestaverde','fiestaglam');
COMMIT;