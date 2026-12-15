# Wisest Wizard

## Running the bot

The project requires Python 3.12 or newer. Install dependencies with
`python -m pip install -r requirements.txt`, copy `.env.example` to `.env`, and
set `DISCORD_TOKEN` to the bot token from the Discord Developer Portal. From
a Bash shell, start the bot with `bash start.sh`. The script starts the full
bot in the foreground, preferring the project's `.venv` if present and otherwise
using Python from `PATH`. Install dependencies into the interpreter it will use.
Stop the bot with Ctrl+C. `python bot.py` and `python -m wisest_wizard` also
remain available.

For development, `bash start.sh --reload` restarts the bot after changes to
Python, JSON, SQL, or text files in `wisest_wizard/`, or changes to `bot.py`
or `.env`. It polls for additions, changes, and deletions; generated caches,
the database, tests, and dependency files are not watched. Dependency changes
must be installed separately, and changes to the reloader itself require
restarting the script manually. Editing an already-applied migration does not
reapply it. Ctrl+C stops the watcher and bot.

Both modes connect to Discord using the configured token, just as they do on
a server. For safe local testing, use a separate Discord bot/token and a
separate `DATABASE_PATH` in your local environment. Do not run two bot processes
against the same database or use the same test token alongside another bot.
Reloading requests a clean shutdown first; in-progress operations may still be
interrupted, and if shutdown times out, the process is forcibly stopped.

On startup, the bot validates its environment, opens the SQLite database at
`DATABASE_PATH` (default: `data/wisest-wizard.sqlite3`), and applies any pending
ordered SQL migrations before connecting to Discord. The database directory is
created automatically and is excluded from Git. Back up the database file
while the bot is stopped. Set `AUDIT_RETENTION_DAYS` to a positive number to
enable bounded daily deletion of older audit records; leave it unset to retain
them.

The bot needs the Message Content and Server Members privileged intents enabled
in the Discord Developer Portal. Server Members lets the bot resolve partial
usernames against the full current member list.

## Server roles

Role management is configured per server and all of its commands require the
Discord `Administrator` permission. The bot needs `Manage Roles`, and its
highest role must be above each role it manages. Roles controlled by Discord
integrations and `@everyone` cannot be assigned by this system.

- `i cast set default role @Role` sets the role assigned to human members when
  they join. Bots are excluded. This does not change existing members.
- `i cast sync default role` assigns the configured role to existing humans.
  The result reports the number assigned and failed; failures are logged.
- `i cast clear default role` stops automatic assignment without removing roles
  from members.
- `i cast allow role restoration @Role` opts a role into restoration.
  `i cast disallow role restoration @Role` disables it; a numeric role ID also
  works for a deleted role. Only explicitly allowed roles are restored.
- `i cast check role settings` lists the configured roles.
- `i cast check saved roles USER_ID` inspects a member's saved snapshot, and
  `i cast clear saved roles USER_ID` deletes it. Use a numeric Discord user ID,
  including for someone who has left. Present members may acquire a new snapshot
  on their next role change or reconciliation.
- `i cast retry role restoration USER_ID` retries a current human member's
  pending restoration. Failed or unavailable roles remain pending and are logged;
  fix the bot's permissions or hierarchy, or disallow the role, then retry.
- `i cast set special role banished @Role` configures the future banished role.
  `i cast set special role robe @Role` adds a robe role; multiple robes can be
  configured. Use `i cast clear special role banished` or `i cast clear
  special role robe ROLE_ID` to remove settings. These settings do not activate
  banishment or robes; those remain Phase 3 work. Future
  banishment must maintain its own state so leaving cannot bypass it.

The bot saves members' role IDs as roles change and when members leave. On
rejoining, it adds the default and currently opted-in saved roles without
removing roles assigned by Discord or other integrations. Discord role changes
and database writes are not atomic; failed assignments remain retryable and
successful assignments are recorded in the audit log. Reconciliation on
startup detects known members who left and rejoined while the bot was offline,
and applies the default to newly observed members who joined after the initial
server scan. The first scan records existing members without silently syncing
the default role. The bot cannot observe a person who both joins and leaves
while it is offline, or reconstruct role changes made before an offline
departure. Review restorable roles carefully: their current permissions and
channel overrides apply on restoration, even if they have changed since opt-in.

### Item role grants

Administrators can create a basic role-granting item without code changes:

```text
i cast create role item @Role consume item-id Item Name
i cast create role item @Role keep item-id Reusable Item Name
```

`consume` removes one item on use; `keep` leaves it in the inventory. Item IDs
and names are globally unique across the bot, but each role effect is configured
per server. New items are stackable, have no crafting recipe or description,
and must be spawned before use.

An administrator can configure a role-grant effect on an existing item,
replacing its previous effect, or remove that grant:

```text
i cast set item role @Role item-id-or-exact-name
i cast check item role item-id-or-exact-name
i cast clear item role item-id-or-exact-name
```

The `role_grant` effect and its per-server role IDs are stored in the item's
`effect_json`. The configured role is granted once to the person who uses the
item; it is not continually enforced or automatically removed. It is restored
on rejoin only if separately opted into role restoration. If the role is
already held, the grant is complete without another Discord change. Item use,
consumption and the pending grant delivery record are saved together before
Discord is contacted. If the grant fails, the item is not refunded; fix the
role, hierarchy or permissions and the user can run `i cast retry item roles`.
Changing or clearing an item effect does not cancel already-pending grants. A
retry may grant the role if it was removed after a previous Discord success but
before completion was recorded.

## Wisdom

Human messages in servers, including bot commands, are scored with the
Animal Crossing (GameCube, North American) letter rules. Only the first
`WISDOM_MAX_CHARS` characters (default 192) count. Positive-quality messages
add `WISDOM_GAIN * quality` to the sender's unbounded wisdom total; zero-quality
messages do not consume the message cooldown. The default message cooldown is
one second and can be tuned with `WISDOM_MESSAGE_COOLDOWN_SECONDS`.

Wisdom decays lazily after the configured grace period. `i cast check wisdom` shows
the caller's current value as a number, without a percentage or another
member's value. `i cast check wis` and `i cast chwi` are shortcuts for the
same check; all three also work with the `cast` prefix. To see the bot's
wisdom, use `i cast check wisdom @bot` (or its name or user ID). Use
`i cast +rep username` or `i cast -rep username` to add
or remove one point of wisdom; both commands share a per-giver, per-server
24-hour cooldown by default and accept current human server members and this
bot, but not other bots. The bot's wisdom never decays and is changed only by
people giving it reputation; bot messages are not scored.
Set `WISDOM_REPUTATION_COOLDOWN_SECONDS` to change it. Remaining time is
displayed in hours, minutes, and seconds, rounded up to the next second. Names are
case-insensitive and can be partial usernames or display names. An exact match
takes precedence, then the shortest matching name; tied matches are selected
randomly. Use a mention or user ID to target a specific member. Successful
reputation commands ping the resolved member. Wisdom cannot fall below zero.

The remaining scoring, decay, reputation, and shared reward-service settings
are listed in `.env.example`. The message and reputation cooldowns, score
normalization, gain, decay, and reward limits are validated at startup.

The trigram table in `wisest_wizard/data/trigrams_bugged.txt` is reproduced
with permission and attribution from Hunter R.'s
[AC Letter Scorer](https://github.com/HunterRDev/AC-Letter-Scorer), which
documents the Animal Crossing letter-scoring behavior and game bug.

## Discord copy

Discord-facing text lives in `wisest_wizard/locales/en.json`. Use
`translate("key", name=value)` from `wisest_wizard.i18n` for replies, errors,
and command help rather than embedding copy in Python. Templates use Python
format placeholders, including numeric formats such as `{value:.3f}`.
Missing keys or placeholders raise errors rather than silently displaying a
fallback. Restart the bot after editing the catalog. English is currently the
only catalog; language selection and other translations are not implemented.
Tests for Discord responses should build expected text with translation keys;
test the formatter separately with synthetic templates rather than asserting
the current catalog wording.

## Foundation structure

- `wisest_wizard/app.py` owns startup, bot lifecycle, shared services, and prefix
  behavior.
- `wisest_wizard/phrases.py` resolves command names and aliases as phrases.
- `wisest_wizard/cogs/` contains loadable command cogs.
- `wisest_wizard/migrations/` contains ordered, transactional SQL migrations.
- `wisest_wizard/database.py` owns the shared async SQLite connection and
  transaction boundary.
- `wisest_wizard/services/` contains reusable persistence, cooldown, audit,
  scheduled-effect, interaction-event, and wisdom-reward contracts.

Feature cogs should use shared services instead of issuing ad hoc database
queries. Combine state changes and `AuditService.record_in_transaction` in the
same database transaction when both must succeed together. Scheduled handlers
must be registered by a bounded effect type and be safe to retry: a crash
after a Discord side effect but before its completion is recorded can result
in at-least-once delivery. Run a single bot process against a database; the
scheduler recovers in-flight rows and pauses remaining timer durations during
bot downtime. A clean shutdown records the exact stop time; after an unclean
shutdown, a heartbeat provides the downtime estimate. The scheduler is not
designed for multiple active bot processes sharing the same SQLite file.
Interaction events use a bounded event-type enum and unique event IDs so reward
handling can identify duplicate events without storing generic event payloads.

Phase 2 explicit item wisdom effects and crafting call `WisdomRewardService`
with typed interaction events, source enums, stable event IDs, and
identifier-only context. Each automatic reward event type has its own
per-user/guild cooldown; explicit item wisdom effects are not subject to that
reward cooldown. Later phases should use the same
service for game, daily, and dungeon rewards rather than modifying wisdom
directly.

Commands can declare multiword names and aliases directly with
`@commands.command(name="check wisdom", aliases=["check wis", "chwi"])`.
The router matches whole words case-insensitively, accepts whitespace between
words, and selects the longest registered phrase before handing any remaining
arguments to Discord.py. Declare phrases using single spaces between words;
duplicate command names or aliases fail registration. Registering a top-level
phrase also rejects conflicts with already registered group subcommands, and
adding a group rejects conflicts with existing top-level phrases. Standard
command checks, cooldowns, and help apply.

## Items and crafting

Item definitions have stable IDs and exact, case-sensitive display names.
Inventories are isolated by server and member. Stacks and total inventory size
are uncapped; quantities must be positive whole numbers. An omitted quantity
means one. Members use exact item names rather than IDs. Recipients can be
identified by a mention or a case-insensitive substring of their username or
server display name. Exact names win, followed by the shortest matching name;
ties are selected randomly, so use a mention to target a specific member.
Self-gifts do not transfer items; they produce a playful response that alternates
hands for each member per server while the bot is running. As a rejected
transfer, a self-gift does not check item ownership. Bot recipients are rejected.
Successful gifts and administrator spawn/destroy commands ping the resolved
recipient or target.

Use these commands:

- `i cast check inventory` to view your items and quantities in an embed.
  Its accent matches your displayed server role color; large inventories are
  sent as multiple pages. Emoji in item names are displayed as part of the name.
- `i cast give Item Name to @member [quantity]` to transfer items immediately.
- `i cast toss Item Name [quantity]` to remove items.
- `i cast use Item Name` to use one item.
- `i cast recipes` to view ingredients, outputs, and durations.
- `i cast craft Recipe Name [quantity]` to craft; use `as Unique Name` before
  the optional quantity when a recipe creates a unique item.
- `i cast check crafting` to inspect crafts in progress and any failed crafts.

Enter quantities as plain numbers, such as `i cast give Orb to @member 3`.
For `give`, `toss`, and `craft`, a final number is interpreted as the quantity.
If the target, item, recipe, or unique output name ends in a separate number,
add an explicit quantity, for example `i cast toss Orb 2 1` for one `Orb 2`.

Transfers and successful inventory operations update state and the item
transaction history atomically. User-created unique instances have names that
are unique across the server; users select them by name, while internal IDs are
kept for persistence and administrator operations. Administrative `spawn item`
and `destroy item` require the Discord `Administrator` permission and accept an
item ID or exact name. For example:

```text
i cast spawn item @member 3 moonpetal
i cast destroy item @member 1 moonpetal
```

The Phase 2 starter items are:

- **Orb:** returns one short, randomly selected vision from a fixed message pool.
- **Fortune Draught:** returns a short fortune from a fixed message pool.
- **Security Scroll:** displays the planned fixed passkey response; it does not
  implement the later security mechanics.
- **Wisdom Draught:** grants a wisdom effect on every use, currently using the
  configured `WISDOM_REWARD_GAIN`.
- **Basic Spell Tome:** spell unlocks are a Phase 3 feature. Using this tome
  reports that it is unavailable and does not consume it.

Using an item does not automatically award wisdom; only an explicit item effect
can do so. Items can have individual per-user, per-server use cooldowns.
Successful crafts may grant wisdom subject to the crafting reward cooldown;
a cooldown-limited reward does not undo a successful craft. Item consumption,
cooldowns, item history, and eligible wisdom rewards are committed before the
bot sends its Discord response; a Discord send failure does not restore an
item or retry the side effect.

The starter recipes are:

- **Fortune Draught:** one Clear Water and one Moonpetal; crafted immediately.
- **Wisdom Draught:** one Clear Water and two Moonpetals; takes 60 seconds of
  bot uptime. Remaining time pauses while the bot is offline, including across
  restarts.

When a recipe lacks ingredients, the bot lists each missing item and the
additional quantity needed for the requested batch; no ingredients are consumed.
Timed ingredients are consumed when the job starts. Outputs become available
when the scheduled completion transaction succeeds. Crafted item values are
stored as reference values for a future economy only; Phase 2 does not add
Gold, selling, shops, or a gold ledger. Ingredient acquisition is through
administrator spawning until later gameplay systems provide other sources.
Orb visions and fortunes are intentionally small Phase 2 behaviors, not the
full Phase 3 spell systems.

Each member can have one timed craft in progress per server. A batch counts as
one craft, and immediate recipes do not use a slot. Completed, failed, and
cancelled crafts no longer occupy a slot; failed crafts remain visible in
`check crafting` so the problem can be reported. Additional crafting slots
from upgrades or equipment are a future possibility, not implemented yet.

## Planned features

- admin commands
  - banish
    - User given the banished role and can only message in the abyss channel
  - unbanish
    - Removes the banished role from a user, allowing them to message normally again
  - create item
    - Allows an admin to create a new item that can be added to the inventory system
    - Admin can specify item name, description, and effects
      - not sure how the effects will be implemented
  - alter item
    - Allows an admin to modify an existing item's properties such as name, description, and effects
  - spawn item
    - Allows an admin to spawn an item into a user's inventory
  - destroy item
    - Allows an admin to permanently remove an item from a user's inventory
  - content moderation
    - Deactivate user-created content, making it unavailable without permanently deleting it
    - Destroy user-created content permanently
    - List all user-created content submitted by a specified user
    - Restore deactivated content when appropriate
    - Record moderator actions and reasons

- karma system branded as "wisdom"
  - linear karma decay on inactive after 1 week
  - karma gain on send messages
    - follows animal crossing gamecube letter grading system
  - "+rep" and "-rep" commands for people to give or remove wisdom from current server members
    - one-per-day cooldown per giver, shared by both commands
- inventory system
  - check inventory
    - shows the users inventory
  - give item
    - Allows a user to give an item from their inventory to another user
  - toss item
    - Allows a user to remove an item from their inventory
  - use item
    - Allows a user to use an item from their inventory, triggering its effect
  - items:
    - dungeon tiles, traps, monsters, etc.
    - colored robes (role color)
    - pocket glitter (makes the current channels text history hidden for a certain duration)
    - spell tomes (fun commands locked behind reading the tomes)
      - uwu, explosion, roll, summon cat
      - The more annoying or intrusive a spell, the more expensive it is in the shop currency (Gold)
    - orb (for pondering) 
      - see random visions
    - seance item
      - Creates a thread that acts as a link between any channel and the thread, allowing communication with wizards banished to the void through the seance item
      - This includes the abyss, letting players communicate with wizards banished there
    - projection stone
      - Upon creation user can store a string of text within the stone, which can later be reproduced by casting the stone
      - this can be used for silly image embeds or prompts
      - An emote can be set that globalizes a projection stone once enough users react with it, making it usable by all users who have the projection spell.
      - Users can list all active global projection stones
      - Moderators can deactivate, destroy, or restore projection stones
- shop
  - currency is what? (not wisdom)
    - Gold (G)
  - check gold command
    - Shows the user's current wealth in the shop currency (Gold)
  - pay command
    - Allows a user to give a specified amount of shop currency (Gold) to another user
  - card packs
    - Allows a user to buy randomized packs containing items from a configured pool
    - Dungeon tiles, traps, monsters, treasures, and other dungeon items can be obtained from packs
  - trade offer
    - Allows a user to propose a trade with another user, specifying items and/or shop currency (Gold) to exchange
    - The other user can accept or decline the trade offer
- dungeon maker port
  - Allows users to create, manage, and play ascii/text-based dungeons within Discord
  - Dungeon tiles, traps, monsters, treasures, and equipment are ordinary inventory items
  - First port the basic DungeonMakerV2 gameplay before adding expansions
  - Raid rewards come from randomized item pools, mostly crafting items with rare artifacts possible
  - Later dungeon gear includes tools and trinkets with effects; armor is out of scope for now
  - Later expansions can add additional room types, tile behaviors, encounters, and dungeon systems
  - Players can invade each other's dungeons
  - Maybe integrate with shop?
    - sell dungeon tiles
    - sell dungeon traps
    - sell dungeon monsters
    - sell treasures
      - owner of dungeon gets reward if treasure is not claimed by invaders
- potion brewing
  - allows a user to brew potions using ingredients from their inventory
    - start with the minecraft brewing system as a base
  - sell potions for shop currency (Gold)
  - use them in dungeon invasions
- crafting?
  - ingredient combinations
  - id have to make up a bunch of items and crafting trees
  - could integrate with potion brewing and dungeon maker for ingredients and crafted items
  - could also integrate with the shop for selling crafted items
  - make main money loop be crafting artifacts and selling/high-alch'ing them
- claim daily
  - Allows a user to claim their daily reward of wisdom, gold, and one card pack
  - User must have gained enough karma/wisdom in the past 24 rolling hours to claim the daily reward
  - The daily reward also has a 24 hour cooldown
  - The reward includes some wisdom and gold, with amounts scaled to recent activity
- pocket dimension
  - Creates a thread in the current channel
- toys/silly spells
  - magic missile
    - Casts explode at the specified user after a random delay from 5 minutes to 2 weeks
    - a wizard can only have one active magic missile at a time
  - dither command
  - ponder command
    - magic 8 ball style responses
  - uwu
    - UWUify text, defaults to previous message in channel
  - explosion/explode
    - Respond with a random explosion gif
    - optionally provide image to overlay explosion gif over the image
    - optionally ping a user to overlay the explosion on their profile picture (and ping them)
  - summon cat
    - Respond with a random cat image, potentially from cataas
  - timestamp
    - convert a human time string input into a discord timestamp
  - games
    - connect 4
    - tictactoe
    - mancala
    - knucklebones
    - guessthenumber
  - roll
    - Roll a number of dice with a specified number of sides, defaults to 6
  - calculate
  - coinflip
  - flame text
    - Converts the input text into a flaming style text effect
  - babel
    - Looks up which book in the libary of babel contains the specified text
    - Returns the book's location and a link to view it
    - I think I want this to be needlessly complex and flexible
    - allow finding books with the title, or containing specific text
  - define
    - Looks up the definition of a specified word
    - Returns the word's meaning, part of speech, and example usage if available
  - up thumber
    - replies with a random thumbs up image
  - down thumber
    - replies with a random thumbs down image
  - read fortune
    - Responds with a random fortune message
  - conjure security scroll
    - Places the "security scroll" item in the user's inventory
    - Using the security scroll item replies with the following message: "You unfurl the security scroll, it reads: 'The secret passkey is: 4'"
  - auto react
    - Automatically reacts to messages with matching content with a specified emoji
  - auto reply
    - Automatically replies to messages with matching content with a specified response
  - whisper to the void
    - sends a message to the abyss
  - listen to the void
    - Casts a 30 second net that returns any messages sent for the next 30 seconds after it is cast
