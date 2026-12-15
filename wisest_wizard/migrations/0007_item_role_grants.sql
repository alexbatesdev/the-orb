DELETE FROM special_roles WHERE purpose = 'statue';

CREATE TABLE item_role_grants (
    operation_id TEXT PRIMARY KEY,
    guild_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    item_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'completed')),
    created_at REAL NOT NULL
);
