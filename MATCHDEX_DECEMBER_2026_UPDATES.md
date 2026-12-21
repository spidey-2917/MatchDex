# MatchDex — December 2026 Major Update Changelog (Wave 1 + Wave 2)

**Release Date:** December 2026  
**Migrations Added:** `0040` → `0044`  
**Codebase Delta:** 23 modified files + 5 new migrations (`+7,788` / `-2,040` lines)  
**Verification Status:** Passed `manage.py check` (0 issues) & **117,700+ automated simulations & assertions**

---

## Table of Contents
1. [Security, Role Hierarchy & Anti-Exploit Hardening](#1-security-role-hierarchy--anti-exploit-hardening)
2. [Pack Engine, Snowscape 96-OVR Fix, Unobtainables & Multi-Event Packs](#2-pack-engine-snowscape-96-ovr-fix-unobtainables--multi-event-packs)
3. [Animated Player Picks & Multi-Pack Opening](#3-animated-player-picks--multi-pack-opening)
4. [Event-Duration SBCs & Flexible Event Requirements](#4-event-duration-sbcs--flexible-event-requirements)
5. [Quick Sim Overhaul: Player Stats, 3×3 Penalties, Unranked Mode & ELO Grind Milestones](#5-quick-sim-overhaul-player-stats-3x3-penalties-unranked-mode--elo-grind-milestones)
6. [5-Penalty Wagers & Bulk Wager Add](#6-5-penalty-wagers--bulk-wager-add)
7. [FC Star Pass, Task XP, Repeating 15-Day Streaks & XP Leaderboard](#7-fc-star-pass-task-xp-repeating-15-day-streaks--xp-leaderboard)
8. [Multiple Lineups, Auto-Subs & Full Logo/Manager Inventory Lists](#8-multiple-lineups-auto-subs--full-logomanager-inventory-lists)
9. [Dashboard-Editable Invites, Promo Codes & Top.gg Integration](#9-dashboard-editable-invites-promo-codes--topgg-integration)
10. [Command Cleanup (Removed Redundant / Broken Commands)](#10-command-cleanup-removed-redundant--broken-commands)
11. [Database Models, Migrations & Django Admin Summary](#11-database-models-migrations--django-admin-summary)
12. [Automated QA & Verification Summary](#12-automated-qa--verification-summary)

---

## 1. Security, Role Hierarchy & Anti-Exploit Hardening

- **Dedicated Admin-Server Lockdown (`AdminCog.py`, `run_bot.py`):**
  - `/admin` and all subgroups (including `/admin season start`) are strictly bound to `config.yml -> admin.guild-ids`, marked `guild_only=True` with `default_permissions=Administrator`, and protected by a cog-level `interaction_check` so normal users can never see or invoke admin commands.
  - Added **Tier 0 Root Owner** (`check_root_owner`) protection (Discord App Owner + `.env ADMIN_IDS`) on sensitive admin actions.
  - Recorded `SimSeason.started_by_user_id` (`0040`) whenever an admin starts a Quick Sim season so the panel tracks who launched each season.
  - Guarded all 5 admin autocompletes against unauthorized users.
- **Guild Config Permissions (`GuildConfigCog.py`):**
  - Enforced `default_permissions=Administrator` and `guild_only=True` on `/config`.
- **Global Blacklist & Exploit Fixes (`run_bot.py`, `TradeCog.py`, `SpawningCog.py`, `PackCog.py`, `TeamCog.py`):**
  - Global `BaseView` and `Modal` monkey-patch runs `blacklist_check` across every button, dropdown, Components V2 view, and modal.
  - Atomic `select_for_update()` locking on card trades, wager transfers, `/upgrade`, pack openings, promo redemptions, and objective/Star Pass claims.
  - Blocked self-claiming dropped cards/logos, fixed promo-code reset edge cases, prevented leaking `/admin` or `/promo` arguments into guild command logs, and made admin inspections of private inventories ephemeral.

---

## 2. Pack Engine, Snowscape 96-OVR Fix, Unobtainables & Multi-Event Packs

- **96-OVR Premium Pack Fix (`core/utils.py`, `core/migrations/0042`):**
  - Raised `PACK_PREMIUM` OVR cap to `96` safely.
  - Centralized `base_pool_queryset()` permanently excludes `card_type="PREMIUM"`, `rarity="Premium"`, `premium_type` cards, `rarity="Custom"`, `event_name="Custom"`, and `is_unobtainable=True` cards across all OVR/rarity roll branches.
- **Snowscape 96-OVR Spawn-Rate Inversion Fixed (`core/utils.py`):**
  - Eliminated the unweighted `extra_base.order_by("?")` fallback and upward `I -> III` tier stepping that caused 96-OVR `Ultimate III` cards to spawn more often than lower-OVR cards when `PACK_EVENT` `RateConfig` lacked `Elite`/`Mythic`/`Ultimate` entries.
  - `pick_random_card()` now rolls strictly by configured rarity weights over `candidate_pool` (falling back to `settings.rarity_weights`) and steps only downward across non-empty tiers.
- **Out-of-Packs / Unobtainables (`core/models.py`, `core/admin.py`, `core/utils.py`):**
  - Added `CardTemplate.is_unobtainable` toggle next to Premium without overwriting the card's original rarity.
  - Unobtainable cards never appear in wild spawns or standard packs, while remaining **100% tradeable and playable** in lineups.
  - Added bulk Django Admin action (`Mark selected cards Out of Packs (Unobtainable)`) and `[OUT OF PACKS]` badges in `/md show`, `/md list`, `/completion`, and exports.
  - **Stashed Old Event Pack Honor:** Players who already earned an event pack in `/pack_wallet` before the event ended can still pull that event's cards when opening their stashed pack (`allow_unobtainable=True`).
- **Multi-Event Packs & Picks (`core/models.py`, `core/admin.py`, `core/utils.py`):**
  - Widened `Pack.event_name_filter` to 500 characters with a Django Admin checkbox multi-select (`PackAdminForm`) and `Pack.get_event_names()`.
  - Pulling from a multi-event pack filters cards via `OR` across all selected events.

---

## 3. Animated Player Picks & Multi-Pack Opening

- **Animated 3–4 Card Player Picks (`core/utils.py`, `core/bot_logic/PackCog.py`):**
  - Configure any `Pack` in Django Admin with `is_player_pick=True`, `pick_choices=3` or `4`, and 1 or multiple events.
  - Dynamically renders an animated Pillow walkout reveal GIF (`generate_player_pick_gif`, ~25 frames, ~263 KB).
  - Persists rolled choices in `PendingPlayerPick` to prevent reroll exploits and automatically claims a card if the user goes AFK.
- **Multi-Pack Opening (`core/bot_logic/PackCog.py`):**
  - Added `amount` (`1–10`) parameter to `/pack_open`.
  - Added `Open 1x`, `Open 5x`, and `Open Nx` buttons inside `/pack_wallet`.
  - Uses atomic stash deduction, rolls all packs in a single batch, and highlights the best walkout pull image.

---

## 4. Event-Duration SBCs & Flexible Event Requirements

- **Live Event Windows & Auto-Retirement (`core/models.py`, `core/utils.py`, `core/bot_logic/SBCCog.py`):**
  - Added `GameEvent` model (`name`, `slug`, `start_date`, `end_date`, `pack`, `auto_retire_cards_on_end`).
  - `get_active_sbcs_queryset()` enforces live event start/end windows with countdown timers; expired events automatically retire their cards to `is_unobtainable=True` via `retire_expired_events()`.
  - Fixed `sbc_obj` crash, added `UserSBCCompletion` atomic completion/cooldown tracking, and added favourite/lineup submission protection.
- **Flexible Event Requirements (`core/models.py`, `core/bot_logic/SBCCog.py`):**
  - Added `SBCRequirement.required_event` (supports single or comma-separated events, e.g., *"92+ OVR from Snowscape"* or *"90+ OVR from EventA, EventB"*).
  - SBCs support giving `Pack` rewards (`SBC.reward_pack`) in addition to player card rewards.

---

## 5. Quick Sim Overhaul: Player Stats, 3x3 Penalties, Unranked Mode & ELO Grind Milestones

- **Per-Player Career Sim Stats (`core/bot_logic/quick_sim.py`, `core/bot_logic/MatchCog.py`, `core/bot_logic/MdSettingsCog.py`):**
  - Tracks goals, assists, shots, shots on target, saves, goals conceded, clean sheets, yellow/red cards (fixing straight-red double yellow counting), 3.0–10.0 match ratings, and MOTM awards.
  - Batch-persists career stats to `UserCardSimStats` and match logs to `SimMatchRecord`.
  - Added an interactive **Player Stats** box-score button at full time (Classic & Components V2), `/sim_stats [member] [card]`, and career stat sections inside `/md show` & `/md list`.
- **Optional 3x3 Goal Grid Penalty Shootout (`core/bot_logic/MatchCog.py`):**
  - Added `penalties` option on `/match_sim`: `Off (Draws Allowed)` (default), `3 Rounds`, or `5 Rounds`.
  - Interactive blind 3×3 grid where shooter and keeper secretly pick cells (25s AFK auto-pick, early FIFA clinch, Sudden Death).
  - Uses exact **50.0% save / 50.0% score** fairness across all 9 cells (column dive + 25% reach).
- **Unranked Match Sim Mode (`core/bot_logic/MatchCog.py`):**
  - Added `mode` parameter on `/match_sim`: `Ranked (Trophies & Milestones)` (default) vs `Unranked (Friendly — No Trophy Change)`.
  - Unranked matches skip trophy/point updates and display an `(Unranked Friendly)` indicator throughout the match.
- **Sim ELO Grind Milestones & 2x VIP Premium Cups (`core/models.py`, `core/bot_logic/MatchCog.py`, `core/bot_logic/LeaderboardCog.py`):**
  - Added dashboard-configurable `SimTrophyMilestone` (auto-seeded at `1100`, `1200`, `1350`, `1500` cups in `0044`) and double-claim-proof `UserSimTrophyMilestoneClaim`.
  - Reaching a threshold automatically grants the configured reward (Points / Pack / Card / Logo / Manager), sends a DM inbox notification, and posts an unlock line in the match result.
  - Added `/sim_milestones` ladder viewer and footer reminder on `/leaderboard sim_matches`.
  - **2× Trophies for VIP Premium:** Players with `is_premium=True` or a configured `PremiumRole` earn **2× positive trophy gains** on ranked wins (`✨2× VIP`).

---

## 6. 5-Penalty Wagers & Bulk Wager Add

- **5-Penalty Suspenseful Wagers (`core/bot_logic/WagerCog.py`):**
  - Replaced single-kick predictable outcomes with an independent **5-penalty shootout** featuring FIFA early mathematical clinches (3–5 rounds) and Sudden Death.
  - Both players kick independently per round—eliminating line-1 outcome predictability while keeping symmetric **50/50** win odds.
  - Added Accept/Decline challenge gate, pre-shootout & atomic transfer ownership verification, confirm/resolving locks, and automatic FavouriteCard/Lineup cleanup on transfer.
- **Bulk Wager Add (`core/bot_logic/WagerCog.py`):**
  - Added `/wager_bulk_add` and `/wager bulk_add` with multi-select card picker + **Add All on Page** button (respecting the 25-card wager limit and favourite/lineup lock guards).

---

## 7. FC Star Pass, Task XP, Repeating 15-Day Streaks & XP Leaderboard

- **Task XP & FC Star Pass (`core/models.py`, `core/objectives.py`, `core/bot_logic/ObjectivesCog.py`, `core/bot_logic/AdminCog.py`):**
  - Completing Daily and Weekly objectives awards XP toward both lifetime `DiscordUser.xp` and active `StarPassSeason` (`UserStarPass`).
  - Added `/starpass` paginated viewer with **Claim Next** and **Claim All** buttons (Free & Premium tracks), plus `/admin starpass` management commands.
  - Fixed ephemeral claim button disable issues and added reward pool filtering against Unobs and expired event packs.
- **Repeating 15-Day Daily Streaks (`core/objectives.py`, `core/migrations/0042`):**
  - Completing all daily tasks builds a continuous streak and triggers guaranteed milestone rewards on **Day 3, Day 7, and Day 15**, automatically cycling every 15 days (`Day 18 -> Day 3`, `Day 22 -> Day 7`, `Day 30 -> Day 15`) while preserving the total streak count.
- **Logos & Managers in All Objective Rewards (`core/models.py`, `core/objectives.py`, `core/bot_logic/ObjectivesCog.py`):**
  - Added `LOGO` and `MANAGER` reward types across Daily pools, Weekly pools/templates, Streak milestones, and Star Pass tiers via unified atomic `grant_reward()`.
- **XP Leaderboard (`core/bot_logic/LeaderboardCog.py`, `core/bot_logic/GeneralCog.py`):**
  - Added `/leaderboard xp` (Active Star Pass Season & All-Time XP) with level, streak, and caller rank footer.
  - Added XP, Streak, and Star Pass summaries to `/stats`.

---

## 8. Multiple Lineups, Auto-Subs & Full Logo/Manager Inventory Lists

- **Multiple Named Lineups (`core/bot_logic/TeamCog.py`):**
  - Users can create and manage up to **5 named lineups** via `/team_create`, `/team_select`, `/team_list` (with quick-switch dropdown), and `/team_delete`.
  - `/team_view` displays the active lineup name.
- **Auto-Subs on `/team_auto` (`core/bot_logic/TeamCog.py`):**
  - `/team_auto` now fills `sub1`, `sub2`, and `sub3` automatically with the highest-OVR remaining non-XI players.
- **Full Logo & Manager List System (`core/bot_logic/TeamCog.py`, `core/bot_logic/GeneralCog.py`, `core/bot_logic/InfoCog.py`):**
  - Upgraded `/logo list` (`/logos`) and `/manager list` (`/managers`) to match `/md list`: `Case/When` rarity ranking (`GOAT > Legends > Rare > Regular`), reverse order, privacy-enforced user lookup, full filters (rarity, category, boost type, tactic, search), dropdown inspection, and 1-click Quick Equip buttons.
  - Confirmed duplicate logos and managers are preserved across spawns, claims, trades, and rewards (never overwritten/lost).
  - Added Logo & Manager totals to `/collection` and completion percentages to `/completion`.
  - Added owned-item autocompletes on equip commands and 1h `/logo drop` cooldown with self-claim guard.

---

## 9. Dashboard-Editable Invites, Promo Codes & Top.gg Integration

- **Dashboard-Editable `/md invite` Rewards (`core/models.py`, `core/admin.py`, `core/bot_logic/MdSettingsCog.py`, `core/bot_logic/PackCog.py`):**
  - Added `ReferralMilestone` model (auto-seeded for `1, 3, 5, 10, 25` invites in `0044`) editable in Django Admin, rendered dynamically by `/md invite`, with optional automatic reward granting and DM notifications.
- **Logos & Managers in Promo Codes (`core/models.py`, `core/admin.py`, `core/bot_logic/PackCog.py`):**
  - Added `LOGO` and `MANAGER` reward options (`reward_logo`, `reward_manager`) to `PromoCode` with rendered logo/manager images on `/promo` redemption.
- **Top.gg Webhook & Server-Count Sync (`core/views.py`, `matchdex_web/urls.py`, `core/bot_logic/GeneralCog.py`):**
  - Added HMAC-authenticated `POST /webhooks/topgg/` receiver (`TOPGG_WEBHOOK_AUTH`), granting **1× Daily/Base Pack + 250 pts** (**2× on Top.gg Weekends**) atomically and logging every vote in `TopGGVoteLog`.
  - Added optional 30-minute background server-count auto-poster task when `TOPGG_API_TOKEN` is configured.

---

## 10. Command Cleanup (Removed Redundant / Broken Commands)

- Removed `/admin guilds` and `/admin cooldown` (`AdminCog.py`).
- Removed duplicate `/favourite` (`InfoCog.py`) — kept `/favorite` and `/lock`.
- Removed broken `/logo remove` and `/manager remove` (`TeamCog.py`) — kept `/logo unequip` and `/manager unequip`.

---

## 11. Database Models, Migrations & Django Admin Summary

### New Migrations (`core/migrations/`)
1. `0040_simseason_started_by_user_id_and_more.py` — Tracks admin user ID who started a Sim Season.
2. `0041_gameevent_pendingplayerpick_simmatchrecord_and_more.py` — `GameEvent`, `UserSBCCompletion`, `PendingPlayerPick`, `UserCardSimStats`, `SimMatchRecord`, `StarPassSeason`, `StarPassTier`, `UserStarPass`, `UserStarPassClaim`, `StreakRewardMilestone`, `UserStreakClaim`, `CardTemplate.is_unobtainable`, `Pack` pick/event flags, `DiscordUser` XP & streak fields.
3. `0042_seed_streaks_and_fix_premium_pack.py` — Seeds default 3/7/15-day Streak Milestones and updates `PACK_PREMIUM` OVR cap to `96`.
4. `0043_objectiverewardpoolitem_logo_and_more.py` — `ReferralMilestone`, `SimTrophyMilestone`, `UserSimTrophyMilestoneClaim`, `TopGGVoteLog`, `PromoCode` logo/manager FKs, `SBCRequirement.required_event`, `Pack.event_name_filter` (500 chars), Logo/Manager FKs across objective & Star Pass models.
5. `0044_seed_referrals_and_sim_milestones.py` — Seeds default Referral Milestones (`1, 3, 5, 10, 25`) and Sim Trophy Milestones (`1100, 1200, 1350, 1500` cups).

### Modified Core & Web Files (23 Files)
- **Backend & Web:** `core/models.py`, `core/admin.py`, `core/utils.py`, `core/objectives.py`, `core/settings.py`, `core/views.py`, `matchdex_web/urls.py`, `core/management/commands/run_bot.py`
- **Discord Cogs & Sim Engine:** `AdminCog.py`, `GeneralCog.py`, `GuildConfigCog.py`, `InfoCog.py`, `LeaderboardCog.py`, `MatchCog.py`, `MdSettingsCog.py`, `ObjectivesCog.py`, `PackCog.py`, `SBCCog.py`, `SpawningCog.py`, `TeamCog.py`, `TradeCog.py`, `WagerCog.py`, `quick_sim.py`

---

## 12. Automated QA & Verification Summary

All tests ran cleanly with zero errors and spotless DB teardown:
- **Django Integrity:** `python manage.py check` (0 issues), `makemigrations --check --dry-run` (No changes detected), all 23 modules imported cleanly.
- **Security & Command Signatures:** Verified `/admin` & `/config` permission/guild locks, non-admin autocomplete blocking, and removal of deprecated commands.
- **5,000 Snowscape Event Rolls:** 0 Custom/Premium leaks; strict rarity curve verified (`87 OVR = 4,588 > 91 OVR = 346 > 94 OVR = 57 > 96 OVR = 9`).
- **2,000 96-OVR `PACK_PREMIUM` Rolls:** 0 Premium/Custom/Unob leaks, 719 legitimate 96-OVR pulls.
- **500 Multi-Event Pack Rolls + `PackAdminForm`:** Balanced pulls across selected events only (`EvA = 268`, `EvB = 232`, `EvC = 0`).
- **90,000 3×3 Penalty Kicks (10k/cell):** Every cell scored within `49.82%–50.74%` (exact 50/50 fairness).
- **10,000 5-Pen Wager Shootouts:** `50.72%` win balance, FIFA early clinches verified (`3R=231`, `4R=2,379`, `5R=4,748`, `SD=2,642`), zero line-1 predictability (`65.73%` vs `66.00%`).
- **200 Full 90-Minute Match Sims + Batch Persistence:** Verified goal sums, clean sheets, straight-red fix, MOTM, and `UserCardSimStats` / `SimMatchRecord` persistence.
- **18-Day Repeating Streak + Star Pass + ELO Grind Milestones:** Verified Days `3, 7, 15, 18` repeat cycle, `1100/1200/1350` auto-grants with double-claim protection, and 2× VIP check.
- **Logo/Manager Retention, Multi-Lineups, SBC Event Filter & Top.gg Webhook:** Verified duplicate logo retention (`count == 2`), multi-lineup switching + 3 unique auto-subs, `92+ OVR from <event>` matching, and Top.gg `401` auth guard + `1×`/`2×` weekend rewards.
