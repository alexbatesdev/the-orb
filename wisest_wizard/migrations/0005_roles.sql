CREATE TABLE role_settings (
    guild_id TEXT PRIMARY KEY,
    default_role_id TEXT,
    initialized_at TEXT
);

CREATE TABLE restorable_roles (
    guild_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    PRIMARY KEY (guild_id, role_id)
);

CREATE TABLE special_roles (
    guild_id TEXT NOT NULL,
    purpose TEXT NOT NULL CHECK (purpose IN ('banished', 'statue', 'robe')),
    role_id TEXT NOT NULL,
    PRIMARY KEY (guild_id, purpose, role_id)
);

CREATE TABLE member_role_snapshots (
    guild_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    joined_at TEXT NOT NULL,
    pending INTEGER NOT NULL DEFAULT 0 CHECK (pending IN (0, 1)),
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE member_snapshot_roles (
    guild_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id, role_id),
    FOREIGN KEY (guild_id, user_id)
        REFERENCES member_role_snapshots(guild_id, user_id) ON DELETE CASCADE
);
