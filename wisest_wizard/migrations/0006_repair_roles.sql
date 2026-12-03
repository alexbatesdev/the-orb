CREATE TABLE IF NOT EXISTS special_roles (
    guild_id TEXT NOT NULL,
    purpose TEXT NOT NULL CHECK (purpose IN ('banished', 'statue', 'robe')),
    role_id TEXT NOT NULL,
    PRIMARY KEY (guild_id, purpose, role_id)
);
