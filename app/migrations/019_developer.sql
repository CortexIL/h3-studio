-- Developer: an account that may use the add-ons still being tried out (the
-- Lab page and its presets). Admins always may; an admin switches it on for
-- anyone else on the Admin page. Not a third role: a developer is otherwise an
-- ordinary user, and an admin is already one.
ALTER TABLE users ADD COLUMN IF NOT EXISTS is_developer BOOLEAN NOT NULL DEFAULT false;
