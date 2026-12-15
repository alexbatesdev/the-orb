# Implementation Plan

This is a planning document. It describes the intended implementation order
without committing to exact command names, schemas, or timelines.

The project is a personal Discord bot for one server. The phases are ordered
around reusable foundations and feature dependencies rather than the order in
the feature backlog.

## Difficulty scale

- **1/5 — Small:** A mostly self-contained command or utility.
- **2/5 — Moderate:** A command with validation, permissions, or a small
  external integration.
- **3/5 — Substantial:** Persistence, multiple commands, or time-dependent
  behavior.
- **4/5 — Complex:** Multiple systems, Discord interaction state, or significant
  abuse/error handling.
- **5/5 — Major subsystem:** A game or system with substantial state, testing,
  and balancing requirements.

## Phase 0: Bot and persistence foundation

**Goal:** Establish the infrastructure that every later phase can use.

**Difficulty: 3/5**

- Organize commands into modules/cogs.
- Add SQLite persistence and migrations.
- Add transaction helpers for atomic updates.
- Add configuration loading and validation.
- Add shared permission checks.
- Add persistent cooldowns.
- Add common command error handling.
- Add audit logging for administrative and economy actions.
- Add a persistent scheduled-effect framework for future delayed spells.
- Define a shared interaction event vocabulary for cross-system rewards.

This phase should remain small and should not include user-facing gameplay
beyond basic health/diagnostic commands.

## Phase 1: Wisdom / karma

**Goal:** Implement the first persistent progression system.

**Difficulty: 4/5**

- Port the Animal Crossing letter scoring algorithm.
- Add the bugged trigram table and lookup behavior.
- Add unit tests for each scoring rule.
- Store per-user wisdom.
- Apply cooldowns and lazy inactivity decay.
- Add the wisdom display command.
- Add `+rep` and `-rep`.
- Add abuse protections and an auditable reputation ledger.
- Ignore bot messages and direct messages; allow people to give this bot
  reputation without decay, while rejecting other bot targets.
- Add a centralized wisdom reward service that other subsystems can call.
- Define reward events and source metadata for explicit item effects, crafting, games,
  dungeons, ownership, and other meaningful interactions.
- Add source-specific cooldowns, diminishing returns, or activity limits.
- Record every non-message wisdom reward with its source and context.
- Add tests for repeated interactions and reward caps.

The detailed technical design lives in
[KARMA_PLAN.md](./KARMA_PLAN.md).

Wisdom is a cross-system foundation. Later phases should integrate with the
reward service rather than creating their own unrelated reward calculations.

## Role management foundation (side quest)

The shared role service provides per-server default roles for human joins,
explicit bulk synchronization, opt-in restoration of saved member roles, and
configurable banished and robe role IDs. Item role assignment is represented
as a `role_grant` item effect. See the README for commands,
permissions, recovery behavior, and offline limitations. The configured
gameplay roles do not themselves implement the Phase 3 mechanics below.

## Phase 2: Item and inventory core

**Goal:** Build the item system early so later spells, rewards, and gameplay can
use it.

**Difficulty: 4/5**

- Define global item definitions.
- Support stackable inventory quantities by default.
- Support unique item instances when an item stores state.
- Scope inventories and item transactions by guild and member; use exact,
  case-sensitive item names, with stable IDs available to administrators.
  Resolve member names case-insensitively by closest substring match.
- Leave stack sizes and total inventory capacity uncapped; require positive
  whole-number quantities.
- Add inventory display.
- Add item giving.
- Add item tossing.
- Add item use.
- Add atomic inventory transfers.
- Add item cooldowns and consumption rules.
- Add basic admin spawn and destroy commands.
- Require the Discord `Administrator` permission for administrative spawning
  and destroying.
- Add item transaction logging.
- Define bounded item triggers and allowlisted actions without implementing
  dungeon-specific combat behavior yet.
- Define craftable item recipes.
- Consume crafting ingredients atomically.
- Produce stackable or unique crafted items.
- Support immediate and timed crafting; pause remaining timer duration while
  the bot is offline, and make completion idempotent.
- Limit members to one active timed craft per guild, with an extension point
  for future equipment or upgrades to increase capacity.
- Add crafted item values.
- Start with a small recipe set, including potion-like items.
- Support dungeon tiles, traps, monsters, treasures, and equipment as item
  categories.
- Use stable item identifiers and extensible item metadata for future dungeon
  mechanics.

The first items should be simple and useful for testing:

- Orb
- Fortune item
- Security scroll
- Wisdom-granting item
- Basic spell tome

Item behavior should use safe, data-driven actions where possible, with
controlled handlers for complex effects. Arbitrary Python code must not execute
from item data. Phase 2 grants wisdom for explicit item effects and successful
crafting through the shared reward service. The initial Orb, Fortune Draught,
and Security Scroll have limited fixed-message behavior; the Basic Spell Tome
remains unusable until Phase 3 implements spell unlocks.

## Phase 3: Purgatory and item-powered fun

**Goal:** Add the bot's core wizard theme and simple entertainment features
around the item system.

**Difficulty: 3/5**

### Purgatory mechanics

- Banish users to the abyss.
- Unbanish users.
- Create and manage the banished role.
- Restrict banished users to the abyss channel.
- Add pocket dimensions as temporary threads.
- Add colored robes and role-color handling.

Use the shared role service and configured role IDs for these mechanics.
Banishment must maintain persistent state independently of ordinary opt-in
role restoration so leaving and returning cannot bypass a banishment.

### Item-powered spells

- Spell tomes and command unlocks.
- Orb visions.
- Security scroll.
- Fortune effects.
- Wisdom and gold rewards from item effects.
- Basic role-granting items.

### Simple fun spells and utilities

- Roll
- Coinflip
- Ponder
- Read fortune
- Summon cat
- Explosion
- Uwu
- Timestamp
- Up thumber
- Down thumber
- Dither
- Basic games such as guess-the-number and tic-tac-toe

The most advanced delayed spell, magic missile, should wait until the
persistent scheduler has been exercised by simpler delayed effects.

## Phase 4: Gold economy and daily rewards

**Goal:** Add the second progression currency and the basic reward loop.

**Difficulty: 3/5**

- Add gold balances.
- Add a gold transaction ledger.
- Add the gold balance command.
- Add gold payments.
- Add item sell values.
- Add randomized shop card packs.
- Define weighted item pools for each pack.
- Generate pack contents server-side.
- Record pack purchases and generated contents in the transaction log.
- Decide how duplicate items and pack rarity tiers work.
- Add the daily wisdom and gold reward.
- Include one daily card pack in the daily reward.
- Require recent wisdom activity for daily claims.
- Add the 24-hour claim cooldown.
- Cap activity-based reward scaling.
- Add wisdom rewards for claiming a daily and other intentional economy
  interactions where appropriate.

The daily reward should be implemented after wisdom, gold, and randomized card
packs exist, but before the larger dungeon economy.

## Phase 5: Immediate trades and advanced item administration

**Goal:** Allow users and administrators to manage item economies safely.

**Difficulty: 4/5**

- Add confirmed immediate item/gold trades.
- Validate both sides at confirmation time.
- Exchange all assets in one database transaction.
- Add admin item creation.
- Add global item alteration.
- Add enable/disable state for item definitions.
- Add configurable item-effect actions.
- Add moderator/admin audit history.
- Retain small wisdom rewards for crafting, subject to source-specific limits;
  item use grants wisdom only through explicit item effects.

Trades should exchange assets immediately. They do not need escrow or pending
inventory reservations.

The previously mentioned instance-only alteration mode is not part of the
current plan.

## Phase 6: Persistent delayed effects and chat relays

**Goal:** Implement communication and timer-heavy features separately from
ordinary items and fun commands.

**Difficulty: 4/5**

- Make delayed effects survive bot restarts.
- Define downtime behavior for timers.
- Add configurable timer extensions or compensation.
- Implement magic missile.
- Implement whisper to the void.
- Implement listen to the void.
- Implement seance threads and channel/thread relays.
- Add relay cleanup, loop prevention, permissions, and rate limits.

This phase is intentionally separate because relays have different risks from
ordinary item effects: privacy, message forwarding, concurrency, cleanup, and
moderation.

## Phase 7: User-generated content and moderation

**Goal:** Introduce persistent content created by users only after the core
systems are stable.

**Difficulty: 4/5**

- Add a shared content status model.
- Support active, deactivated, and destroyed states.
- Add moderator action logging.
- Add moderator content listings by user.
- Add deactivation and permanent destruction.
- Add restoration only for deactivated content.
- Add pagination and permission checks.

Initial content types:

- Projection stones
- Auto-reply rules
- Auto-reaction rules
- Dungeon names and descriptions

Normal users should be able to list active global projection stones and other
content intentionally published for public use. Global projection stones do not
need a separate moderation or approval action; their existing globalization
mechanism is sufficient.

Moderators should be able to deactivate or destroy projection stones and other
stored user content. Destroyed content is not restorable.

## Phase 8: Projection stones and public content

**Goal:** Build the most stateful non-dungeon user-created content.

**Difficulty: 4/5**

- Store text and optional media/embed data in unique projection stone instances.
- Cast a projection stone.
- Configure its globalization reaction.
- Make a stone global after the required reaction threshold.
- List active global projection stones.
- Prevent deactivated or destroyed stones from being cast or listed.
- Add moderator listings and actions.

This phase is separate from the general moderation framework because
projection stones have their own publication and reaction state.

## Phase 9: Basic DungeonMakerV2 port

**Goal:** Port the original dungeon game as a small, playable foundation before
adding new systems.

**Difficulty: 5/5**

The source project is
[DungeonMakerV2](https://github.com/alexbatesdev/DungeonMakerV2).

### Domain port

- Port dungeon, room, player, and monster concepts.
- Preserve the useful source gameplay rules where practical.
- Separate game logic from Discord command/rendering code.
- Add persistent dungeon and run state.

### Discord integration

- Create and edit dungeons.
- Render rooms and dungeon state in Discord.
- Add movement and gameplay commands or controls.
- Add dungeon publishing.
- Add dungeon ownership.
- Validate dungeon layouts.

### Moderation

- Allow moderators to condemn a dungeon.
- Replace a condemned dungeon with a one-room preset.
- Disable the owner's ability to edit it.
- Record the moderator, reason, and timestamp.
- Do not retain a copy of the condemned dungeon.
- Do not restore the original dungeon after condemnation.

The basic port should be complete and playable before any of the following
expansion systems are started.

## Phase 10: Dungeon expansion and raid rewards

**Goal:** Expand the basic dungeon port using the shared item and reward
systems.

**Difficulty: 5/5**

### Shared item integration

- Represent dungeon tiles, traps, monsters, treasures, and equipment as
  ordinary items.
- Place item references into dungeon layouts and encounters.
- Consume or award dungeon items through the shared inventory system.
- Allow existing item effects to work in dungeon runs.
- Sell dungeon-related items through the shop and randomized card packs.

### Raid rewards

- Award wisdom to players for intentional dungeon participation.
- Award wisdom to dungeon owners when their dungeons are played.
- Define random reward pools for successful raids.
- Make most raid rewards ordinary crafting ingredients or other useful items.
- Add a low-probability chance for rare artifacts.
- Generate raid rewards server-side and record the result.
- Define player and owner reward bundles that can include wisdom, gold, or
  items.

### Dungeon growth and incentives

- Add persistent dungeon growth/progression state.
- Add garden-like passive dungeon growth.
- Add dedicated wisdom-boosting tiles for activities such as daily claims,
  messaging, and raiding.
- Add worship rooms with incentives for players who reach them.
- Add rewards for dungeon owners who stop raiders before they reach worship
  rooms.

### Dungeon gear

- Add tools as items with active effects that trigger when used on the
  player's turn in combat.
- Add trinkets as items with passive effects triggered by game events.
- Support passive triggers such as:
  - Every turn
  - When an enemy attacks
  - Before a status ailment is applied
  - When combat begins
  - When the player explores or reveals an area
- Support preventative effects, such as blocking poison.
- Support persistent player modifiers, such as:
  - Always acting first
  - Increased damage
  - Expanded map visibility
- Define deterministic ordering for multiple effects.
- Define how prevention, replacement, stacking, and conflicting modifiers
  resolve.
- Do not add armor in the initial dungeon gear expansion.

Passive trinkets should be treated as a high-complexity feature. They require
an event-driven effect engine, combat and exploration hooks, status-effect
resolution, modifier calculations, and comprehensive interaction tests.

### Moderation and economy expansion

- Sell dungeon tiles, traps, monsters, and treasures through the shop.
- Reward dungeon owners for appropriate unclaimed treasure.
- Apply existing content moderation to dungeon-created content.

The basic dungeon port remains a prerequisite for all of these expansion
systems.

## Deferred or optional features

These are intentionally not assigned to an early phase:

- Library of Babel integration
- Complex games such as Mancala and Knucklebones
- Image compositing for explosion effects
- Fully flexible natural-language calculator behavior
- Large crafting trees
- Additional social automation

## Phase dependency summary

```text
Phase 0 Foundation
    |
    +--> Phase 1 Wisdom
    |        |
    |        +--> Phase 4 Gold and daily rewards
    |
    +--> Phase 2 Items
             |
             +--> Phase 3 Purgatory and fun spells
             |
             +--> Phase 5 Trades and item administration
             +--> Phase 6 Timers and chat relays
             |
             +--> Phase 7 Moderation framework
                      |
                      +--> Phase 8 Projection stones
                      |
                      +--> Phase 9 Basic dungeon port
                               |
                               +--> Phase 10 Dungeon expansion
```
