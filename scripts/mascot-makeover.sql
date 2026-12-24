-- Equip and activate the 10 official Houdini mascot accounts for the AI cast,
-- replacing the legacy djia account with official Cadence (id=3, character=3).
-- Run with psql -v ON_ERROR_STOP=1 and reconnect bot sessions after commit.
BEGIN;
SET LOCAL lock_timeout = '5s';
LOCK TABLE penguin IN SHARE ROW EXCLUSIVE MODE;

CREATE TEMP TABLE mascot_outfit (
    id integer PRIMARY KEY,
    username text NOT NULL,
    nickname text NOT NULL,
    character integer NOT NULL,
    color integer NOT NULL,
    head integer,
    face integer,
    neck integer,
    body integer,
    hand integer,
    feet integer
) ON COMMIT DROP;

INSERT INTO mascot_outfit (id, username, nickname, character, color, head, face, neck, body, hand, feet) VALUES
    (1,  'rockhopper',  'Rockhopper',  1,  5,  442,  152,  161, 4946, 5020, NULL),
    (2,  'aunt arctic', 'Tia Arctic',  2,  2, 1044, 2007, NULL, 4814, NULL, NULL),
    (3,  'cadence',     'Cadence',     3, 10, 1032, NULL, 3011, NULL, 1034, 1033),
    (4,  'gary',        'Gary',        4,  1, NULL,  115, NULL, 4022, NULL, NULL),
    (5,  'franky',      'Franky',      5,  7, 1000, NULL, NULL, 4382, 5024, 6000),
    (6,  'petey k',     'Petey K',     6,  2, 1273, 2034, 3016, 4381, NULL, 6078),
    (7,  'g billy',     'G Billy',     7,  1, 1275, NULL, NULL, 4384, 5107, 6080),
    (8,  'stompin bob', 'Stompin Bob', 8,  5, 1274, NULL, NULL, 4383, 5025, NULL),
    (9,  'sensei',      'Sensei',      9, 14, 1068, 2009, NULL, 4885, NULL, 6177),
    (16, 'rookie',      'Rookie',     16,  2, 1257, 2030, NULL, 4365, NULL, NULL);

CREATE TEMP TABLE mascot_outfit_items ON COMMIT DROP AS
SELECT outfit.id AS penguin_id, slot.item_id, slot.item_type
FROM mascot_outfit AS outfit
CROSS JOIN LATERAL (VALUES (outfit.color, 1), (outfit.head, 2), (outfit.face, 3),
                           (outfit.neck, 4), (outfit.body, 5), (outfit.hand, 6),
                           (outfit.feet, 7)) AS slot(item_id, item_type)
WHERE slot.item_id IS NOT NULL;

DO $$
BEGIN
    IF (SELECT count(*) FROM mascot_outfit m JOIN penguin p ON p.id = m.id AND lower(p.username) = m.username) <> 10 THEN
        RAISE EXCEPTION 'Expected all 10 official Houdini mascot accounts to exist';
    END IF;
    IF EXISTS (SELECT 1 FROM mascot_outfit_items AS slot LEFT JOIN item
               ON (item.id, item.type) = (slot.item_id, slot.item_type)
               WHERE item.id IS NULL) THEN
        RAISE EXCEPTION 'A mascot clothing item is missing or has the wrong type';
    END IF;
END $$;

INSERT INTO penguin_item (penguin_id, item_id)
SELECT slot.penguin_id, slot.item_id
FROM mascot_outfit_items AS slot
ON CONFLICT (penguin_id, item_id) DO NOTHING;

UPDATE penguin AS p SET
    nickname = outfit.nickname,
    active = TRUE,
    approval_es = TRUE,
    character = outfit.character,
    color = outfit.color,
    head = outfit.head,
    face = outfit.face,
    neck = outfit.neck,
    body = outfit.body,
    hand = outfit.hand,
    feet = outfit.feet
FROM mascot_outfit AS outfit
WHERE p.id = outfit.id;

-- Retire legacy DJ account so only official Cadence (id=3) appears in the Night Club.
UPDATE penguin SET active = FALSE WHERE username = 'djia';

COMMIT;
