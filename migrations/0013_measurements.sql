-- What the user measured on a day, all of it optional. The weight stays in weights and the height in profiles.
-- Works with the previous image, which does not know the table.

CREATE TABLE measurements (
    user_id          uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    day              date NOT NULL,
    neck_cm          numeric(4, 1),
    shoulders_cm     numeric(4, 1),
    chest_cm         numeric(4, 1),
    waist_cm         numeric(4, 1),
    hips_cm          numeric(4, 1),
    biceps_left_cm   numeric(4, 1),
    biceps_right_cm  numeric(4, 1),
    forearm_left_cm  numeric(4, 1),
    forearm_right_cm numeric(4, 1),
    wrist_left_cm    numeric(4, 1),
    wrist_right_cm   numeric(4, 1),
    thigh_left_cm    numeric(4, 1),
    thigh_right_cm   numeric(4, 1),
    calf_left_cm     numeric(4, 1),
    calf_right_cm    numeric(4, 1),
    PRIMARY KEY (user_id, day),
    CONSTRAINT measurements_day_check CHECK (day BETWEEN DATE '1900-01-01' AND CURRENT_DATE + 31),
    -- least and greatest skip what is NULL.
    CONSTRAINT measurements_cm_check CHECK (
        least(neck_cm, shoulders_cm, chest_cm, waist_cm, hips_cm, biceps_left_cm, biceps_right_cm, forearm_left_cm,
              forearm_right_cm, wrist_left_cm, wrist_right_cm, thigh_left_cm, thigh_right_cm, calf_left_cm, calf_right_cm) >= 5
        AND greatest(neck_cm, shoulders_cm, chest_cm, waist_cm, hips_cm, biceps_left_cm, biceps_right_cm, forearm_left_cm,
              forearm_right_cm, wrist_left_cm, wrist_right_cm, thigh_left_cm, thigh_right_cm, calf_left_cm, calf_right_cm) <= 300),
    CONSTRAINT measurements_not_empty_check CHECK (
        num_nonnulls(neck_cm, shoulders_cm, chest_cm, waist_cm, hips_cm, biceps_left_cm, biceps_right_cm, forearm_left_cm,
                     forearm_right_cm, wrist_left_cm, wrist_right_cm, thigh_left_cm, thigh_right_cm, calf_left_cm,
                     calf_right_cm) > 0)
);
