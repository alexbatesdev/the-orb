CREATE TABLE item_definitions (
    item_id TEXT PRIMARY KEY CHECK (length(trim(item_id)) > 0),
    name TEXT NOT NULL COLLATE BINARY UNIQUE CHECK (length(trim(name)) > 0),
    description TEXT NOT NULL,
    category TEXT NOT NULL CHECK (
        category IN (
            'consumable', 'ingredient', 'equipment', 'dungeon_tile',
            'trap', 'monster', 'treasure', 'spell', 'other'
        )
    ),
    stackable INTEGER NOT NULL CHECK (stackable IN (0, 1)),
    consume_on_use INTEGER NOT NULL DEFAULT 1 CHECK (consume_on_use IN (0, 1)),
    effect_trigger TEXT NOT NULL DEFAULT 'on_use' CHECK (
        effect_trigger IN (
            'on_use', 'on_turn', 'on_enemy_attack', 'before_status',
            'on_combat_start', 'on_explore'
        )
    ),
    effect_json TEXT NOT NULL,
    value INTEGER NOT NULL CHECK (value >= 0),
    cooldown_seconds INTEGER NOT NULL DEFAULT 0 CHECK (cooldown_seconds >= 0)
);

CREATE TABLE item_recipes (
    recipe_id TEXT PRIMARY KEY CHECK (length(trim(recipe_id)) > 0),
    name TEXT NOT NULL COLLATE BINARY UNIQUE CHECK (length(trim(name)) > 0),
    description TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds >= 0)
);

CREATE TABLE recipe_ingredients (
    recipe_id TEXT NOT NULL REFERENCES item_recipes(recipe_id) ON DELETE CASCADE,
    item_id TEXT NOT NULL REFERENCES item_definitions(item_id),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (recipe_id, item_id)
);

CREATE TABLE recipe_outputs (
    recipe_id TEXT NOT NULL REFERENCES item_recipes(recipe_id) ON DELETE CASCADE,
    item_id TEXT NOT NULL REFERENCES item_definitions(item_id),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    instance_name TEXT,
    PRIMARY KEY (recipe_id, item_id),
    CHECK (instance_name IS NULL OR length(trim(instance_name)) > 0)
);

CREATE TABLE inventory_stacks (
    guild_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    item_id TEXT NOT NULL REFERENCES item_definitions(item_id),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (guild_id, owner_id, item_id)
);

CREATE TABLE item_instances (
    instance_id TEXT PRIMARY KEY,
    guild_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    item_id TEXT NOT NULL REFERENCES item_definitions(item_id),
    instance_name TEXT NOT NULL COLLATE BINARY
        CHECK (length(trim(instance_name)) > 0),
    state_json TEXT NOT NULL DEFAULT '{}' CHECK (length(state_json) <= 16384),
    created_at REAL NOT NULL,
    UNIQUE (guild_id, instance_name)
);

CREATE INDEX item_instances_owner_idx
    ON item_instances (guild_id, owner_id, item_id);

CREATE TABLE item_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 0),
    guild_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (
        operation IN (
            'give', 'toss', 'use', 'admin_spawn', 'admin_destroy',
            'craft', 'craft_start', 'craft_complete', 'instance_update'
        )
    ),
    item_id TEXT NOT NULL REFERENCES item_definitions(item_id),
    source_owner_id TEXT,
    target_owner_id TEXT,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    instance_id TEXT,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    UNIQUE (operation_id, sequence)
);

CREATE INDEX item_transactions_owner_idx
    ON item_transactions (guild_id, source_owner_id, created_at);
CREATE INDEX item_transactions_target_idx
    ON item_transactions (guild_id, target_owner_id, created_at);

CREATE TABLE crafting_jobs (
    job_id TEXT PRIMARY KEY,
    guild_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    recipe_id TEXT NOT NULL REFERENCES item_recipes(recipe_id),
    scheduled_effect_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'completed', 'failed', 'cancelled')
    ),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    output_instance_name TEXT
        CHECK (output_instance_name IS NULL OR length(trim(output_instance_name)) > 0),
    created_at REAL NOT NULL,
    completes_at REAL NOT NULL,
    completed_at REAL
);

CREATE INDEX crafting_jobs_owner_idx
    ON crafting_jobs (guild_id, owner_id, status, completes_at);

CREATE TABLE scheduler_runtime (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    last_seen_at REAL NOT NULL,
    stopped_at REAL
);

INSERT INTO item_definitions (
    item_id, name, description, category, stackable, effect_json, value
) VALUES
    (
        'orb', 'Orb',
        'A small sphere that offers a fleeting vision.',
        'other', 1,
        '{"kind":"random_message","messages":["A pale star drifts across the inside of the orb.","The orb shows a door you have not opened yet.","A tiny moon winks from the glass."]}',
        10
    ),
    (
        'fortune_draught', 'Fortune Draught',
        'A potion that offers one brief fortune.',
        'consumable', 1,
        '{"kind":"random_message","messages":["A small kindness will change the shape of your day.","The path clears when you stop chasing the shortcut.","A curious opportunity is closer than it appears."]}',
        5
    ),
    (
        'security_scroll', 'Security Scroll',
        'A scroll bearing a fixed passkey.',
        'consumable', 1,
        '{"kind":"fixed_message","message":"You unfurl the security scroll, it reads: ''The secret passkey is: 4''"}',
        10
    ),
    (
        'wisdom_draught', 'Wisdom Draught',
        'A potion that grants a small amount of wisdom when its reward cooldown allows.',
        'consumable', 1,
        '{"kind":"wisdom_reward"}',
        5
    ),
    (
        'spell_tome', 'Basic Spell Tome',
        'A tome whose spell is not yet available.',
        'spell', 1,
        '{"kind":"unsupported","reason":"phase3"}',
        10
    ),
    (
        'clear_water', 'Clear Water',
        'A simple crafting ingredient.',
        'ingredient', 1,
        '{"kind":"unsupported","reason":"ingredient"}',
        1
    ),
    (
        'moonpetal', 'Moonpetal',
        'A fragrant crafting ingredient that glimmers in dim light.',
        'ingredient', 1,
        '{"kind":"unsupported","reason":"ingredient"}',
        1
    );

UPDATE item_definitions
SET consume_on_use = 0
WHERE item_id = 'spell_tome';

INSERT INTO item_recipes (recipe_id, name, description, duration_seconds) VALUES
    (
        'fortune_draught', 'Fortune Draught',
        'Brew a draught that offers a brief fortune.', 0
    ),
    (
        'wisdom_draught', 'Wisdom Draught',
        'Brew a draught that grants wisdom when its reward cooldown allows.', 60
    );

INSERT INTO recipe_ingredients (recipe_id, item_id, quantity) VALUES
    ('fortune_draught', 'clear_water', 1),
    ('fortune_draught', 'moonpetal', 1),
    ('wisdom_draught', 'clear_water', 1),
    ('wisdom_draught', 'moonpetal', 2);

INSERT INTO recipe_outputs (recipe_id, item_id, quantity) VALUES
    ('fortune_draught', 'fortune_draught', 1),
    ('wisdom_draught', 'wisdom_draught', 1);
