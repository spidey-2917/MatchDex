import asyncio
import random

import discord
from asgiref.sync import sync_to_async
from discord import app_commands
from discord.ext import commands
from discord.ui import LayoutView, Container, TextDisplay, Separator, Button, ActionRow
from django.db import transaction
from django.db.models import Q

from core.models import (
    DiscordUser,
    Lineup,
    PremiumRole,
    SimMatchRecord,
    SimSeason,
    SimSeasonPlayer,
    SimTrophyMilestone,
    UserCard,
    UserCardSimStats,
    UserLogo,
    UserSimTrophyMilestoneClaim,
)
from core.objectives import grant_reward, update_objective_progress
from core.utils import player_autocomplete
from core.bot_logic.quick_sim import (
    build_team_data,
    render_momentum_bar,
    render_pitch_radar,
    simulate_match,
    MatchSimulationSession,
    MatchResult,
    TeamData,
)


# ════════════════════════════════════════════════════════════════
#  3x3 GOAL GRID PENALTY SHOOTOUT ENGINE (EXACT 50/50 FAIR ODDS)
# ════════════════════════════════════════════════════════════════

PENALTY_CELLS = [
    (0, 0, 0, "Top-L", "↖️"),
    (1, 0, 1, "Top-C", "⬆️"),
    (2, 0, 2, "Top-R", "↗️"),
    (3, 1, 0, "Mid-L", "⬅️"),
    (4, 1, 1, "Center", "🎯"),
    (5, 1, 2, "Mid-R", "➡️"),
    (6, 2, 0, "Low-L", "↙️"),
    (7, 2, 1, "Low-C", "⬇️"),
    (8, 2, 2, "Low-R", "↘️"),
]
PENALTY_CELL_MAP = {c[0]: c for c in PENALTY_CELLS}


def resolve_penalty_3x3(shooter_cell: int, keeper_cell: int) -> tuple[bool, str]:
    """
    Resolves a single 3x3 Goal Grid penalty kick with exact 50.0% save / 50.0% goal odds
    across ALL 9 cells (uniform opponent distribution):
      - Exact cell match (1/9): SAVED (clean catch)
      - Same column, different row (2/9): SAVED (lane covered)
      - Different column (6/9): 25% fingertip save (1.5/9) / 75% GOAL (4.5/9)
      => Total Save = 4.5/9 = 50.0%, Total Goal = 4.5/9 = 50.0% on every cell!
    Returns (scored: bool, outcome_text: str).
    """
    s_cell = max(0, min(8, int(shooter_cell)))
    k_cell = max(0, min(8, int(keeper_cell)))
    s_col = s_cell % 3
    k_col = k_cell % 3

    if s_cell == k_cell:
        return False, "🧤 **SAVED!** Exact read — the keeper caught it cleanly!"
    if s_col == k_col:
        return False, "🧤 **SAVED!** The keeper dove into the right lane and parried it away!"
    if random.random() < 0.25:
        return False, "🧤 **FINGERTIP SAVE!** Incredible full-stretch reach across goal!"
    return True, "⚽ **GOAL!** Buried past the outstretched keeper!"


def render_penalty_grid_result(shooter_cell: int, keeper_cell: int, scored: bool) -> str:
    """Renders a visual 3x3 goal diagram revealing shooter & keeper selections."""
    rows = []
    for r in range(3):
        cells = []
        for c in range(3):
            idx = r * 3 + c
            if idx == shooter_cell and idx == keeper_cell:
                cells.append("🧤")
            elif idx == shooter_cell:
                cells.append("⚽" if scored else "💥")
            elif idx == keeper_cell:
                cells.append("🧤")
            else:
                cells.append("⬜")
        rows.append(" ".join(cells))
    return "```\n┌───────────┐\n│ " + " │\n│ ".join(rows) + " │\n└───────────┘\n```"


class PenaltyKickView(discord.ui.View):
    """Blind simultaneous 3x3 Goal Grid picker for one penalty kick."""

    def __init__(self, shooter_user_id: int, keeper_user_id: int, timeout: float = 25.0):
        super().__init__(timeout=timeout)
        self.shooter_user_id = shooter_user_id
        self.keeper_user_id = keeper_user_id
        self.shooter_choice: int | None = None
        self.keeper_choice: int | None = None
        self.done_event = asyncio.Event()

        for cell_idx, row, col, label, emoji in PENALTY_CELLS:
            btn = discord.ui.Button(
                label=label,
                emoji=emoji,
                style=discord.ButtonStyle.secondary,
                row=row,
            )
            btn.callback = self._make_cb(cell_idx, label)
            self.add_item(btn)

    def _make_cb(self, cell_idx: int, label: str):
        async def _cb(interaction: discord.Interaction):
            uid = interaction.user.id
            if uid == self.shooter_user_id:
                if self.shooter_choice is not None:
                    return await interaction.response.send_message(
                        "You already locked in your shot!", ephemeral=True
                    )
                self.shooter_choice = cell_idx
                await interaction.response.send_message(
                    f"🎯 Shot target locked in: **{label}**!", ephemeral=True
                )
            elif uid == self.keeper_user_id:
                if self.keeper_choice is not None:
                    return await interaction.response.send_message(
                        "You already locked in your dive!", ephemeral=True
                    )
                self.keeper_choice = cell_idx
                await interaction.response.send_message(
                    f"🧤 Keeper dive locked in: **{label}**!", ephemeral=True
                )
            else:
                return await interaction.response.send_message(
                    "Only the two managers in this shootout can pick!", ephemeral=True
                )

            if self.shooter_choice is not None and self.keeper_choice is not None:
                self.done_event.set()
                self.stop()

        return _cb

    async def on_timeout(self):
        self.done_event.set()


# ════════════════════════════════════════════════════════════════
#  PLAYER STATS BOX SCORE & BATCH PERSISTENCE
# ════════════════════════════════════════════════════════════════

def build_match_box_score_embed(
    result: MatchResult,
    p1_name: str,
    p2_name: str,
    penalty_result: dict | None = None,
) -> discord.Embed:
    """Formats a detailed match player-stats box score embed."""
    pen_str = ""
    if penalty_result:
        pen_str = f"  *(Pens: {penalty_result['home_pens']} - {penalty_result['away_pens']})*"

    motm = result.motm
    motm_line = ""
    if motm:
        motm_side = p1_name if motm.get("side") == "home" else p2_name
        motm_line = (
            f"\n⭐ **Man of the Match:** **{motm['name']}** ({motm_side}) — **{motm['rating']:.1f} ★**"
            f" ({motm['goals']}G, {motm['assists']}A"
            + (f", {motm['saves']} Sv" if motm.get("position") == "GK" else "")
            + ")"
        )

    embed = discord.Embed(
        title="📊 Quick Sim — Player Match Stats",
        description=f"## {p1_name}  `{result.home_score} - {result.away_score}`  {p2_name}{pen_str}{motm_line}",
        color=discord.Color.blue(),
    )

    def _fmt_side(stats_list: list[dict]) -> str:
        if not stats_list:
            return "*No player data*"
        # Sort by rating descending so standout performers appear first
        ordered = sorted(stats_list, key=lambda x: (-x["rating"], -x["goals"], -x["assists"]))
        lines = []
        for s in ordered:
            star = "⭐" if s.get("is_motm") else ""
            cards = ("🟨" * s.get("yellow_cards", 0)) + ("🟥" * s.get("red_cards", 0))
            if s["position"] == "GK":
                cs_tag = " 🧱CS" if s.get("clean_sheet") else ""
                stat_part = f"Sv:{s['saves']} GA:{s['goals_conceded']}{cs_tag}"
            else:
                parts = []
                if s["goals"]:
                    parts.append(f"⚽{s['goals']}")
                if s["assists"]:
                    parts.append(f"🅰️{s['assists']}")
                parts.append(f"Sh:{s['shots']}({s['shots_on_target']})")
                stat_part = " ".join(parts)
            line = f"`{s['position']:<3}` **{s['short_name'][:15]}**{star} — {stat_part} {cards} **[{s['rating']:.1f}★]**"
            if sum(len(l) + 1 for l in lines) + len(line) > 1000:
                break
            lines.append(line)
        return "\n".join(lines)

    embed.add_field(name=f"🔵 {p1_name}", value=_fmt_side(result.home_player_stats), inline=False)
    embed.add_field(name=f"🔴 {p2_name}", value=_fmt_side(result.away_player_stats), inline=False)
    embed.set_footer(text="Career stats are automatically saved! Check /sim_stats or /md show.")
    return embed


class MatchStatsButtonView(discord.ui.View):
    """Post-match button allowing anyone in the channel to view the detailed player box score ephemerally."""

    def __init__(self, stats_embed: discord.Embed):
        super().__init__(timeout=600)
        self.stats_embed = stats_embed

    @discord.ui.button(label="Player Stats", emoji="📊", style=discord.ButtonStyle.primary)
    async def show_stats(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(embed=self.stats_embed, ephemeral=True)


async def _member_is_vip_premium(member, db_user: DiscordUser) -> bool:
    """Returns True if user has VIP Premium via DB flag or any PremiumRole."""
    if db_user and db_user.is_premium:
        return True
    if isinstance(member, discord.Member):
        prem_ids = {pr.role_id async for pr in PremiumRole.objects.all()}
        if any(r.id in prem_ids for r in member.roles):
            return True
    return False


async def check_and_grant_sim_milestones(
    bot,
    discord_id: int,
    season_id: int,
    new_trophies: int,
) -> list[tuple[str, int, str]]:
    """
    Atomically checks all active SimTrophyMilestones crossed at `new_trophies`
    for `season_id`, grants any unclaimed rewards, and DMs the user's inbox!
    Returns list of (milestone_name, required_trophies, reward_text).
    """
    from django.db import IntegrityError

    @sync_to_async
    def _grant_crossed():
        with transaction.atomic():
            locked_user = DiscordUser.objects.select_for_update().filter(
                discord_id=discord_id
            ).first()
            if not locked_user:
                return [], False
            milestones = list(
                SimTrophyMilestone.objects.filter(
                    is_active=True, required_trophies__lte=new_trophies
                )
                .filter(Q(season__isnull=True) | Q(season_id=season_id))
                .select_related("pack", "card", "logo", "manager")
                .order_by("required_trophies")
            )
            if not milestones:
                return [], bool(locked_user.dms_enabled)
            already_ids = set(
                UserSimTrophyMilestoneClaim.objects.filter(
                    user=locked_user, season_id=season_id
                ).values_list("milestone_id", flat=True)
            )
            granted = []
            for ms in milestones:
                if ms.id in already_ids:
                    continue
                try:
                    with transaction.atomic():
                        UserSimTrophyMilestoneClaim.objects.create(
                            user=locked_user, season_id=season_id, milestone=ms
                        )
                        r_txt = grant_reward(
                            locked_user,
                            ms.reward_type,
                            amount=ms.amount,
                            pack=ms.pack,
                            card=ms.card,
                            logo=ms.logo,
                            manager=ms.manager,
                        )
                    granted.append((ms.name, ms.required_trophies, r_txt))
                    already_ids.add(ms.id)
                except IntegrityError:
                    pass
            return granted, bool(locked_user.dms_enabled)

    awarded, dms_on = await _grant_crossed()
    if awarded and dms_on and bot:
        try:
            discord_user = bot.get_user(discord_id) or await bot.fetch_user(discord_id)
            if discord_user:
                lines = [
                    f"• **{cups:,} 🏆 — {name}**: {r_txt}"
                    for name, cups, r_txt in awarded
                ]
                await discord_user.send(
                    "📬 **Sim ELO Milestone Reward(s) Unlocked!**\n"
                    f"You reached **{new_trophies:,} Trophies** in Quick Sim and automatically received:\n"
                    + "\n".join(lines)
                )
        except Exception:
            pass
    return awarded


@sync_to_async
def persist_sim_stats(
    p1_id: int,
    p2_id: int,
    result: MatchResult,
    winner_side: str,  # "home", "away", or "draw"
    penalty_result: dict | None = None,
):
    """
    Batch-persists SimMatchRecord and all participating cards' UserCardSimStats
    inside a single atomic transaction (scales cleanly to large userbases).
    """
    pen_goals = (penalty_result or {}).get("pen_goals", {})
    pen_saves = (penalty_result or {}).get("pen_saves", {})

    with transaction.atomic():
        home_user = DiscordUser.objects.filter(discord_id=p1_id).first()
        away_user = DiscordUser.objects.filter(discord_id=p2_id).first()
        if not home_user or not away_user:
            return

        active_season = SimSeason.objects.filter(is_active=True).first()
        motm = result.motm or {}
        motm_uc_id = motm.get("user_card_id")
        if motm_uc_id and not UserCard.objects.filter(id=motm_uc_id).exists():
            motm_uc_id = None

        winner_user = (
            home_user if winner_side == "home"
            else (away_user if winner_side == "away" else None)
        )

        SimMatchRecord.objects.create(
            season=active_season,
            home_user=home_user,
            away_user=away_user,
            home_score=result.home_score,
            away_score=result.away_score,
            pen_home_score=(penalty_result or {}).get("home_pens") if penalty_result else None,
            pen_away_score=(penalty_result or {}).get("away_pens") if penalty_result else None,
            winner=winner_user,
            motm_card_id=motm_uc_id,
            motm_rating=float(motm.get("rating", 0.0) or 0.0) if motm else None,
        )

        # Collect all participating UserCard IDs
        entries = []
        for s in result.home_player_stats:
            if s.get("user_card_id"):
                entries.append(("home", s))
        for s in result.away_player_stats:
            if s.get("user_card_id"):
                entries.append(("away", s))

        if not entries:
            return

        uc_ids = list({s["user_card_id"] for _, s in entries})
        existing_uc_ids = set(
            UserCard.objects.filter(id__in=uc_ids).values_list("id", flat=True)
        )
        if not existing_uc_ids:
            return

        existing_stats = {
            st.user_card_id: st
            for st in UserCardSimStats.objects.select_for_update().filter(
                user_card_id__in=existing_uc_ids
            )
        }

        missing_objs = [
            UserCardSimStats(user_card_id=ucid)
            for ucid in existing_uc_ids
            if ucid not in existing_stats
        ]
        if missing_objs:
            UserCardSimStats.objects.bulk_create(missing_objs, ignore_conflicts=True)
            existing_stats = {
                st.user_card_id: st
                for st in UserCardSimStats.objects.select_for_update().filter(
                    user_card_id__in=existing_uc_ids
                )
            }

        to_update = []
        seen_uc = set()
        for side, s in entries:
            ucid = s["user_card_id"]
            if ucid not in existing_stats or ucid in seen_uc:
                continue
            seen_uc.add(ucid)
            st = existing_stats[ucid]
            st.matches_played += 1
            if winner_side == side:
                st.wins += 1
            elif winner_side == "draw":
                st.draws += 1
            else:
                st.losses += 1

            st.goals += int(s.get("goals", 0))
            st.assists += int(s.get("assists", 0))
            st.shots += int(s.get("shots", 0))
            st.shots_on_target += int(s.get("shots_on_target", 0))
            st.saves += int(s.get("saves", 0))
            st.goals_conceded += int(s.get("goals_conceded", 0))
            if s.get("clean_sheet"):
                st.clean_sheets += 1
            st.yellow_cards += int(s.get("yellow_cards", 0))
            st.red_cards += int(s.get("red_cards", 0))
            if s.get("is_motm"):
                st.motm_awards += 1
            st.rating_sum += float(s.get("rating", 6.0))
            st.penalties_scored += int(pen_goals.get(ucid, 0))
            st.penalties_saved += int(pen_saves.get(ucid, 0))
            to_update.append(st)

        if to_update:
            UserCardSimStats.objects.bulk_update(
                to_update,
                [
                    "matches_played", "wins", "draws", "losses",
                    "goals", "assists", "shots", "shots_on_target",
                    "saves", "goals_conceded", "clean_sheets",
                    "yellow_cards", "red_cards", "motm_awards",
                    "rating_sum", "penalties_scored", "penalties_saved",
                ],
            )

# Formation -> how many of each slot type are needed
FORMATION_SLOTS = {
    "442": {"gk": 1, "df": 4, "md": 4, "at": 2},
    "433": {"gk": 1, "df": 4, "md": 3, "at": 3},
    "352": {"gk": 1, "df": 3, "md": 5, "at": 2},
    "4231": {"gk": 1, "df": 4, "md": 5, "at": 1},
    "541": {"gk": 1, "df": 5, "md": 4, "at": 1},
    "4141": {"gk": 1, "df": 4, "md": 5, "at": 1},
    "343": {"gk": 1, "df": 3, "md": 4, "at": 3},
    "424": {"gk": 1, "df": 4, "md": 2, "at": 4},
}

ACTIVE_MATCHES = {}
ACTIVE_QUICKSIMS = {}  # track running sims to prevent duplicates


# ── DB helpers (all wrapped for async) ──────────────────────────


@sync_to_async
def load_lineup_cards(uid):
    lineup = Lineup.objects.select_related(
        "gk__template",
        "df1__template",
        "df2__template",
        "df3__template",
        "df4__template",
        "df5__template",
        "md1__template",
        "md2__template",
        "md3__template",
        "md4__template",
        "md5__template",
        "at1__template",
        "at2__template",
        "at3__template",
        "at4__template",
        "sub1__template",
        "sub2__template",
        "sub3__template",
    ).get(owner__discord_id=uid, is_active=True)
    cards = [
        getattr(lineup, s)
        for s in [
            "gk",
            "df1",
            "df2",
            "df3",
            "df4",
            "df5",
            "md1",
            "md2",
            "md3",
            "md4",
            "md5",
            "at1",
            "at2",
            "at3",
            "at4",
        ]
        if getattr(lineup, s)
    ]
    subs = [getattr(lineup, s) for s in ["sub1", "sub2", "sub3"] if getattr(lineup, s)]
    return cards, subs


@sync_to_async
def get_logo_bonus(uid):
    try:
        ul = UserLogo.objects.select_related("logo").get(owner__discord_id=uid)
        rarity_bonus = {
            "Regular": 0,
            "Rare": 1,
            "Legends": 2,
            "GOAT": 3,
        }.get(ul.logo.rarity, 0)
        prem_bonus = 3 if getattr(ul.logo, "category", "DEFAULT") == "PREMIUM" else 0
        base_val = ul.logo.boost_val if ul.logo.boost_val is not None else (ul.logo.bonus or 1)
        return base_val + rarity_bonus + prem_bonus
    except UserLogo.DoesNotExist:
        return 0


@sync_to_async
def get_user_crest(uid):
    try:
        ul = UserLogo.objects.select_related("logo").get(owner__discord_id=uid)
        return ul.logo
    except UserLogo.DoesNotExist:
        return None


@sync_to_async
def get_manager(uid):
    try:
        from core.models import UserManager
        um = UserManager.objects.select_related("manager").get(owner__discord_id=uid)
        return um.manager
    except UserManager.DoesNotExist:
        return None


# ════════════════════════════════════════════════════════════════
#  STEP 1 — Accept challenge
# ════════════════════════════════════════════════════════════════


class AcceptView(discord.ui.View):
    def __init__(self, p1, p2, cog):
        super().__init__(timeout=60)
        self.p1, self.p2, self.cog = p1, p2, cog
        self._processing = False

    @discord.ui.button(label="Accept Match", style=discord.ButtonStyle.success)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.p2.id:
            return await interaction.response.send_message(
                "Only the challenged player can accept!", ephemeral=True
            )
        if self._processing:
            return await interaction.response.send_message(
                "Already processing…", ephemeral=True
            )
        self._processing = True
        self.stop()
        await interaction.response.defer()
        await self.cog.start_match(interaction, self.p1, self.p2)


# ════════════════════════════════════════════════════════════════
#  STEP 2 — Chooser picks Attack/Defence  (public buttons, private result)
# ════════════════════════════════════════════════════════════════


class RoleView(discord.ui.View):
    """Public message with Attack / Defence / Sub buttons. Only the chooser can interact."""

    def __init__(self, match_id, cog, chooser_id):
        super().__init__(timeout=120)
        self.match_id = match_id
        self.cog = cog
        self.chooser_id = chooser_id
        self.used = False

    @discord.ui.button(label="⚔️ Attack", style=discord.ButtonStyle.danger)
    async def attack_btn(self, interaction: discord.Interaction, btn):
        if interaction.user.id != self.chooser_id:
            return await interaction.response.send_message(
                "It's not your turn to choose!", ephemeral=True
            )
        if self.used:
            return await interaction.response.send_message(
                "You already chose!", ephemeral=True
            )
        self.used = True
        self.stop()
        # Disable buttons on the public message so nobody else can click
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        await interaction.response.edit_message(view=self)
        await self._pick_card(interaction, is_attack=True)

    @discord.ui.button(label="🛡️ Defence", style=discord.ButtonStyle.primary)
    async def defence_btn(self, interaction: discord.Interaction, btn):
        if interaction.user.id != self.chooser_id:
            return await interaction.response.send_message(
                "It's not your turn to choose!", ephemeral=True
            )
        if self.used:
            return await interaction.response.send_message(
                "You already chose!", ephemeral=True
            )
        self.used = True
        self.stop()
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        await interaction.response.edit_message(view=self)
        await self._pick_card(interaction, is_attack=False)

    @discord.ui.button(label="🔄 Sub", style=discord.ButtonStyle.secondary)
    async def sub_btn(self, interaction: discord.Interaction, btn):
        if interaction.user.id != self.chooser_id:
            return await interaction.response.send_message(
                "It's not your turn!", ephemeral=True
            )
        m = ACTIVE_MATCHES.get(self.match_id)
        if not m:
            return await interaction.response.send_message(
                "Match not found.", ephemeral=True
            )
        p = "p1" if self.chooser_id == m["p1_id"] else "p2"
        if m[f"{p}_subs_used"] >= 3 or not m[f"{p}_subs"]:
            return await interaction.response.send_message(
                "No substitutions left!", ephemeral=True
            )
        opts = [
            discord.SelectOption(
                label=f"{c.template.name} ({c.template.position})",
                value=str(c.id),
                description=f"ATT {c.template.attack_stat} | DEF {c.template.defence_stat}",
            )
            for c in m[f"{p}_subs"]
        ]
        v = discord.ui.View()
        v.add_item(SubSelect(self.match_id, self.chooser_id, opts, self.cog))
        await interaction.response.send_message(
            "Pick a sub to bring on:", view=v, ephemeral=True
        )

    async def _pick_card(self, interaction, is_attack):
        m = ACTIVE_MATCHES.get(self.match_id)
        if not m:
            return
        p = "p1" if self.chooser_id == m["p1_id"] else "p2"
        cards = m[f"{p}_cards"]
        if not cards:
            await interaction.followup.send("No cards left!", ephemeral=True)
            return
        opts = [
            discord.SelectOption(
                label=f"{c.template.name} ({c.template.position})",
                value=str(c.id),
                description=f"ATT {c.template.attack_stat} | DEF {c.template.defence_stat}",
            )
            for c in cards[:25]
        ]
        v = discord.ui.View()
        v.add_item(
            CardSelect(self.match_id, self.chooser_id, is_attack, opts, self.cog)
        )
        # EPHEMERAL followup — only the chooser sees their card list
        await interaction.followup.send(
            f"Select your card to **{'ATTACK' if is_attack else 'DEFEND'}**:",
            view=v,
            ephemeral=True,
        )


# ════════════════════════════════════════════════════════════════
#  Card select dropdown (used for BOTH chooser and responder)
# ════════════════════════════════════════════════════════════════


class CardSelect(discord.ui.Select):
    def __init__(self, match_id, player_id, is_attack, options, cog):
        super().__init__(placeholder="Pick your card...", options=options)
        self.match_id = match_id
        self.player_id = player_id
        self.is_attack = is_attack
        self.cog = cog

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.player_id:
            return await interaction.response.send_message(
                "Not your pick!", ephemeral=True
            )
        m = ACTIVE_MATCHES.get(self.match_id)
        if not m:
            return await interaction.response.send_message(
                "Match expired.", ephemeral=True
            )

        card_id = int(self.values[0])
        p = "p1" if self.player_id == m["p1_id"] else "p2"
        card = next((c for c in m[f"{p}_cards"] if c.id == card_id), None)
        if not card:
            return await interaction.response.send_message(
                "Card not in your hand!", ephemeral=True
            )

        role = "ATTACK" if self.is_attack else "DEFENCE"
        m[f"{p}_choice"] = {"card": card, "stat_type": role}
        m[f"{p}_cards"] = [c for c in m[f"{p}_cards"] if c.id != card_id]

        # Private confirmation
        await interaction.response.edit_message(
            content=f"✅ You picked **{card.template.name}** as **{role}**!", view=None
        )

        # Check if both have chosen
        if m["p1_choice"] and m["p2_choice"]:
            await self.cog.resolve_round(self.match_id)
        else:
            # The other player still needs to pick — prompt them
            await self.cog.prompt_responder(self.match_id)


class SubSelect(discord.ui.Select):
    def __init__(self, match_id, player_id, options, cog):
        super().__init__(placeholder="Pick a substitute...", options=options)
        self.match_id = match_id
        self.player_id = player_id
        self.cog = cog

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.player_id:
            return await interaction.response.send_message("Not yours!", ephemeral=True)
        m = ACTIVE_MATCHES.get(self.match_id)
        if not m:
            return
        p = "p1" if self.player_id == m["p1_id"] else "p2"
        sub_id = int(self.values[0])
        sub = next((c for c in m[f"{p}_subs"] if c.id == sub_id), None)
        if not sub:
            return await interaction.response.send_message(
                "Sub unavailable!", ephemeral=True
            )
        m[f"{p}_cards"].append(sub)
        m[f"{p}_subs"] = [c for c in m[f"{p}_subs"] if c.id != sub_id]
        m[f"{p}_subs_used"] += 1
        await interaction.response.edit_message(
            content=f"🔄 **{sub.template.name}** subbed on! ({3 - m[f'{p}_subs_used']} left)",
            view=None,
        )


# ════════════════════════════════════════════════════════════════
#  STEP 3 — Responder picks (button → ephemeral dropdown)
# ════════════════════════════════════════════════════════════════


class ResponderView(discord.ui.View):
    """Public message telling the responder to pick. Only they can click."""

    def __init__(self, match_id, responder_id, forced_role, cog):
        super().__init__(timeout=120)
        self.match_id = match_id
        self.responder_id = responder_id
        self.forced_role = forced_role
        self.cog = cog
        self.used = False

    @discord.ui.button(label="🃏 Pick Your Card", style=discord.ButtonStyle.success)
    async def pick(self, interaction: discord.Interaction, btn):
        if interaction.user.id != self.responder_id:
            return await interaction.response.send_message(
                "This isn't your turn!", ephemeral=True
            )
        if self.used:
            return await interaction.response.send_message(
                "You already picked!", ephemeral=True
            )
        self.used = True
        self.stop()
        # Disable buttons so nobody else can click
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True
        await interaction.response.edit_message(view=self)

        m = ACTIVE_MATCHES.get(self.match_id)
        if not m:
            return
        p = "p1" if self.responder_id == m["p1_id"] else "p2"
        cards = m[f"{p}_cards"]
        if not cards:
            await interaction.followup.send("No cards left!", ephemeral=True)
            return
        is_att = self.forced_role == "ATTACK"
        opts = [
            discord.SelectOption(
                label=f"{c.template.name} ({c.template.position})",
                value=str(c.id),
                description=f"ATT {c.template.attack_stat} | DEF {c.template.defence_stat}",
            )
            for c in cards[:25]
        ]
        v = discord.ui.View()
        v.add_item(CardSelect(self.match_id, self.responder_id, is_att, opts, self.cog))
        # EPHEMERAL followup — only the responder sees their cards
        await interaction.followup.send(
            f"Select your card for **{self.forced_role}**:", view=v, ephemeral=True
        )

    @discord.ui.button(label="🔄 Sub First", style=discord.ButtonStyle.secondary)
    async def sub_first(self, interaction: discord.Interaction, btn):
        if interaction.user.id != self.responder_id:
            return await interaction.response.send_message(
                "Not your turn!", ephemeral=True
            )
        m = ACTIVE_MATCHES.get(self.match_id)
        if not m:
            return await interaction.response.send_message(
                "Match expired.", ephemeral=True
            )
        p = "p1" if self.responder_id == m["p1_id"] else "p2"
        if m[f"{p}_subs_used"] >= 3 or not m[f"{p}_subs"]:
            return await interaction.response.send_message(
                "No subs left!", ephemeral=True
            )
        opts = [
            discord.SelectOption(
                label=f"{c.template.name} ({c.template.position})",
                value=str(c.id),
                description=f"ATT {c.template.attack_stat} | DEF {c.template.defence_stat}",
            )
            for c in m[f"{p}_subs"]
        ]
        v = discord.ui.View()
        v.add_item(SubSelect(self.match_id, self.responder_id, opts, self.cog))
        await interaction.response.send_message("Pick a sub:", view=v, ephemeral=True)


def format_tactic_badge(tactic: str) -> str:
    """Returns a friendly badge with emoji for the active strategy."""
    t = (tactic or "balanced").lower()
    badges = {
        "attacking": "⚔️ Attack",
        "defensive": "🛡️ Defend",
        "balanced": "⚖️ Balanced",
        "counter": "⚡ Counter",
        "possession": "🔄 Possession",
    }
    return badges.get(t, f"⚖️ {t.title()}")


class MatchTacticsView(discord.ui.View):
    """
    Real-time interactive tactical switchboard for MatchDex Quick Sim matches.
    Allows both managers (p1 = home, p2 = away) to adjust their team strategy midgame.
    Buttons dynamically update line ratings in MatchSimulationSession and announce changes.
    """

    def __init__(self, session: MatchSimulationSession, p1: discord.Member, p2: discord.Member):
        super().__init__(timeout=360)
        self.session = session
        self.p1 = p1
        self.p2 = p2
        self.tactical_events: list[str] = []

    async def _change_strategy(
        self,
        interaction: discord.Interaction,
        tactic_key: str,
        tactic_name: str,
        emoji: str,
        details: str,
    ):
        if interaction.user.id == self.p1.id:
            team_side = "home"
            team = self.session.home
        elif interaction.user.id == self.p2.id:
            team_side = "away"
            team = self.session.away
        else:
            return await interaction.response.send_message(
                "❌ Only the managers playing this match can adjust team tactics!",
                ephemeral=True,
            )

        if self.session.is_finished:
            return await interaction.response.send_message(
                "🏁 The match is already over!",
                ephemeral=True,
            )

        if team.tactic.lower() == tactic_key.lower():
            return await interaction.response.send_message(
                f"ℹ️ **{team.display_name}** is already using the **{emoji} {tactic_name}** strategy!",
                ephemeral=True,
            )

        # Apply tactical change and recalculate team line ratings immediately
        self.session.change_tactic(team_side, tactic_key)

        minute = self.session.current_minute
        announcement = (
            f"`{minute}'` 📋 **TACTICAL CHANGE!** **{team.display_name}** switches to "
            f"**{emoji} {tactic_name}**!"
        )
        self.tactical_events.append(announcement)

        await interaction.response.send_message(
            f"✅ **Tactical Strategy Updated!**\n"
            f"**{team.display_name}** shifted to **{emoji} {tactic_name}**!\n"
            f"*{details}*",
            ephemeral=True,
        )

    @discord.ui.button(label="Attack", emoji="⚔️", style=discord.ButtonStyle.danger, row=0)
    async def btn_attack(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._change_strategy(
            interaction, "attacking", "Attack", "⚔️",
            "Boosts attacking line (+10% Attack, -10% Defence)."
        )

    @discord.ui.button(label="Defend", emoji="🛡️", style=discord.ButtonStyle.primary, row=0)
    async def btn_defend(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._change_strategy(
            interaction, "defensive", "Defend", "🛡️",
            "Strengthens defensive backline (+10% Defence, -15% Attack, +35% counter chance)."
        )

    @discord.ui.button(label="Balanced", emoji="⚖️", style=discord.ButtonStyle.secondary, row=0)
    async def btn_balanced(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._change_strategy(
            interaction, "balanced", "Balanced", "⚖️",
            "Neutral line distribution across all areas."
        )

    @discord.ui.button(label="Counter", emoji="⚡", style=discord.ButtonStyle.success, row=0)
    async def btn_counter(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._change_strategy(
            interaction, "counter", "Counter", "⚡",
            "Solid defence (+8% Def) with maximum clearance counter-attack rate (45%)."
        )

    @discord.ui.button(label="Possession", emoji="🔄", style=discord.ButtonStyle.secondary, row=0)
    async def btn_possession(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._change_strategy(
            interaction, "possession", "Possession", "🔄",
            "Controls midfield play (+15% Midfield) to dominate possession and tempo."
        )

class MatchTacticsLayoutView(LayoutView):
    """
    Discord Components V2 layout for MatchDex Quick Sim.
    Builds native card containers, sections, text displays, separators,
    and interactive tactical buttons without using legacy embeds.
    """
    def __init__(self, session: MatchSimulationSession, p1: discord.Member, p2: discord.Member):
        super().__init__(timeout=360)
        self.session = session
        self.p1 = p1
        self.p2 = p2
        self.tactical_events: list[str] = []

        # Tactical Buttons
        self.btn_attack = Button(label="Attack", emoji="⚔️", style=discord.ButtonStyle.danger)
        self.btn_attack.callback = self._btn_attack_cb

        self.btn_defend = Button(label="Defend", emoji="🛡️", style=discord.ButtonStyle.primary)
        self.btn_defend.callback = self._btn_defend_cb

        self.btn_balanced = Button(label="Balanced", emoji="⚖️", style=discord.ButtonStyle.secondary)
        self.btn_balanced.callback = self._btn_balanced_cb

        self.btn_counter = Button(label="Counter", emoji="⚡", style=discord.ButtonStyle.success)
        self.btn_counter.callback = self._btn_counter_cb

        self.btn_possession = Button(label="Possession", emoji="🔄", style=discord.ButtonStyle.primary)
        self.btn_possession.callback = self._btn_possession_cb

        self.btn_row = ActionRow(
            self.btn_attack, self.btn_defend, self.btn_balanced, self.btn_counter, self.btn_possession
        )
        self.final_stats_embed: discord.Embed | None = None
        self.btn_stats = Button(label="Player Stats", emoji="📊", style=discord.ButtonStyle.primary)
        self.btn_stats.callback = self._btn_stats_cb
        self.stats_row = ActionRow(self.btn_stats)

    async def _btn_stats_cb(self, interaction: discord.Interaction):
        if self.final_stats_embed:
            await interaction.response.send_message(embed=self.final_stats_embed, ephemeral=True)
        else:
            await interaction.response.send_message("Player stats are not ready yet.", ephemeral=True)

    async def _change_strategy(
        self,
        interaction: discord.Interaction,
        tactic_key: str,
        tactic_name: str,
        emoji: str,
        details: str,
    ):
        if interaction.user.id == self.p1.id:
            team_side = "home"
            team = self.session.home
        elif interaction.user.id == self.p2.id:
            team_side = "away"
            team = self.session.away
        else:
            return await interaction.response.send_message(
                "❌ Only the managers playing this match can adjust team tactics!",
                ephemeral=True,
            )

        if self.session.is_finished:
            return await interaction.response.send_message(
                "🏁 The match is already over!",
                ephemeral=True,
            )

        if team.tactic.lower() == tactic_key.lower():
            return await interaction.response.send_message(
                f"ℹ️ **{team.display_name}** is already using the **{emoji} {tactic_name}** strategy!",
                ephemeral=True,
            )

        self.session.change_tactic(team_side, tactic_key)
        minute = self.session.current_minute
        announcement = (
            f"`{minute}'` 📋 **TACTICAL CHANGE!** **{team.display_name}** switches to "
            f"**{emoji} {tactic_name}**!"
        )
        self.tactical_events.append(announcement)

        await interaction.response.send_message(
            f"✅ **Tactical Strategy Updated!**\n"
            f"**{team.display_name}** shifted to **{emoji} {tactic_name}**!\n"
            f"*{details}*",
            ephemeral=True,
        )

    async def _btn_attack_cb(self, it):
        await self._change_strategy(it, "attacking", "Attack", "⚔️", "Boosts attacking line (+10% Attack, -10% Defence).")

    async def _btn_defend_cb(self, it):
        await self._change_strategy(it, "defensive", "Defend", "🛡️", "Strengthens defensive backline (+10% Defence, -15% Attack, +35% counter chance).")

    async def _btn_balanced_cb(self, it):
        await self._change_strategy(it, "balanced", "Balanced", "⚖️", "Neutral line distribution across all areas.")

    async def _btn_counter_cb(self, it):
        await self._change_strategy(it, "counter", "Counter", "⚡", "Solid defence (+8% Def) with maximum clearance counter-attack rate (45%).")

    async def _btn_possession_cb(self, it):
        await self._change_strategy(it, "possession", "Possession", "🔄", "Controls midfield play (+15% Midfield) to dominate possession and tempo.")

    def update_layout(
        self,
        p1_name: str,
        p2_name: str,
        p1_trophies,
        p2_trophies,
        score_home: int,
        score_away: int,
        status_badge: str,
        phase_title: str,
        p1_crest: str,
        p2_crest: str,
        p1_mgr: str,
        p2_mgr: str,
        tactic_home: str,
        tactic_away: str,
        radar_line: str,
        zone_desc: str,
        mom_str: str,
        stats_str: str,
        goalscorers: list[str],
        recent_feed: list[str],
        result_text: str | None = None,
        accent_color: discord.Color = discord.Color.gold(),
        is_final: bool = False,
        final_stats_embed: discord.Embed | None = None,
    ):
        self.clear_items()
        if final_stats_embed is not None:
            self.final_stats_embed = final_stats_embed

        if is_final:
            for btn in [self.btn_attack, self.btn_defend, self.btn_balanced, self.btn_counter, self.btn_possession]:
                btn.disabled = True

        items = [
            TextDisplay(f"# 🏟️ MatchDex Quick Sim — {status_badge}"),
            Separator(visible=True),
            TextDisplay(f"## {p1_name} ({p1_trophies} 🏆)  ` {score_home} - {score_away} `  ({p2_trophies} 🏆) {p2_name}"),
            TextDisplay(
                f"> **{phase_title}**\n"
                f"🛡️ Crests: {p1_crest} ─ {p2_crest}\n"
                f"👔 Managers: {p1_mgr} ─ {p2_mgr}\n"
                f"📋 Strategies: **{p1_name}** [{tactic_home}] ─ [{tactic_away}] **{p2_name}**"
            ),
            Separator(visible=True),
            TextDisplay(f"### 📍 Pitch Action Radar\n{radar_line}\n{zone_desc}"),
            Separator(visible=True),
            TextDisplay(f"### 📊 Momentum & Possession\n{mom_str}\n\n### 🎯 Match Stats\n{stats_str}"),
        ]

        if goalscorers:
            items.append(Separator(visible=True))
            items.append(TextDisplay("### ⚽ Goalscorers\n" + "\n".join(goalscorers[-6:])))

        comm_content = "### 📜 Live Commentary Feed\n" + ("\n".join(recent_feed) if recent_feed else "`0'` Match starting...")
        items.append(Separator(visible=True))
        items.append(TextDisplay(comm_content))

        if result_text:
            items.append(Separator(visible=True))
            items.append(TextDisplay(f"### 🏆 Final Result\n{result_text}"))

        main_container = Container(*items, accent_color=accent_color)
        self.add_item(main_container)
        self.add_item(self.btn_row)
        if is_final and self.final_stats_embed:
            self.add_item(self.stats_row)



# ════════════════════════════════════════════════════════════════
#  THE COG
# ════════════════════════════════════════════════════════════════


class MatchCog(commands.Cog, name="Matches"):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(
        name="match_start", description="Challenge another user to a Matchdex game"
    )
    async def match_start(
        self, interaction: discord.Interaction, opponent: discord.Member
    ):
        await interaction.response.defer()

        if opponent.id == interaction.user.id:
            return await interaction.followup.send(
                "You can't challenge yourself!", ephemeral=True
            )
        if opponent.bot:
            return await interaction.followup.send(
                "You can't challenge a bot!", ephemeral=True
            )

        # Already in a match (normal or quick sim)?
        for m in ACTIVE_MATCHES.values():
            if interaction.user.id in (m["p1_id"], m["p2_id"]):
                return await interaction.followup.send(
                    "You're already in a match!", ephemeral=True
                )
            if opponent.id in (m["p1_id"], m["p2_id"]):
                return await interaction.followup.send(
                    f"**{opponent.name}** is already in a match!", ephemeral=True
                )

        if interaction.user.id in ACTIVE_QUICKSIMS:
            return await interaction.followup.send(
                "You're already in a Quick Sim!", ephemeral=True
            )
        if opponent.id in ACTIVE_QUICKSIMS:
            return await interaction.followup.send(
                f"**{opponent.name}** is already in a Quick Sim!", ephemeral=True
            )

        # Lineup check
        async def has_full_lineup(uid):
            user, _ = await DiscordUser.objects.aget_or_create(discord_id=uid)
            lineup = await Lineup.objects.filter(owner=user, is_active=True).afirst()
            if not lineup or not lineup.gk_id:
                return False
            req = FORMATION_SLOTS.get(
                lineup.formation, {"gk": 1, "df": 4, "md": 3, "at": 3}
            )
            if (
                sum(1 for i in range(1, 6) if getattr(lineup, f"df{i}_id", None))
                < req["df"]
            ):
                return False
            if (
                sum(1 for i in range(1, 6) if getattr(lineup, f"md{i}_id", None))
                < req["md"]
            ):
                return False
            if (
                sum(1 for i in range(1, 5) if getattr(lineup, f"at{i}_id", None))
                < req["at"]
            ):
                return False
            return True

        if not await has_full_lineup(interaction.user.id):
            return await interaction.followup.send(
                "You don't have a full lineup!", ephemeral=True
            )
        if not await has_full_lineup(opponent.id):
            return await interaction.followup.send(
                f"**{opponent.name}** doesn't have a full lineup.", ephemeral=True
            )

        await interaction.followup.send(
            f"⚔️ {opponent.mention}, you have been challenged by {interaction.user.mention}!",
            view=AcceptView(interaction.user, opponent, self),
        )

    @app_commands.command(name="match_cancel", description="Cancel your active match or Quick Sim")
    async def match_cancel(self, interaction: discord.Interaction):
        await interaction.response.defer()

        # Check normal matches first
        match_id_to_cancel = None
        for mid, m in ACTIVE_MATCHES.items():
            if interaction.user.id in (m["p1_id"], m["p2_id"]):
                match_id_to_cancel = mid
                break

        if match_id_to_cancel:
            m = ACTIVE_MATCHES[match_id_to_cancel]
            await interaction.followup.send(
                f"❌ The match between **{m['p1_name']}** and **{m['p2_name']}** has been canceled by {interaction.user.mention}."
            )
            del ACTIVE_MATCHES[match_id_to_cancel]
            return

        # Check Quick Sims
        if interaction.user.id in ACTIVE_QUICKSIMS:
            ACTIVE_QUICKSIMS[interaction.user.id] = "cancelled"
            await interaction.followup.send(
                f"❌ Quick Sim cancelled by {interaction.user.mention}."
            )
            return

        await interaction.followup.send(
            "You do not have an active match to cancel.", ephemeral=True
        )

    # ── Start the match ─────────────────────────────────────────
    async def start_match(self, interaction, p1, p2):
        mid = f"match_{p1.id}_{p2.id}"
        p1_cards, p1_subs = await load_lineup_cards(p1.id)
        p2_cards, p2_subs = await load_lineup_cards(p2.id)
        channel = interaction.channel

        ACTIVE_MATCHES[mid] = {
            "p1_id": p1.id,
            "p2_id": p2.id,
            "p1_name": p1.display_name,
            "p2_name": p2.display_name,
            "p1_cards": p1_cards,
            "p2_cards": p2_cards,
            "p1_subs": p1_subs,
            "p2_subs": p2_subs,
            "p1_subs_used": 0,
            "p2_subs_used": 0,
            "round": 1,
            "p1_score": 0,
            "p2_score": 0,
            "p1_choice": None,
            "p2_choice": None,
            "chooser_id": p1.id,
            "channel": channel,
            "highlights": [],
            "main_message": None,
        }
        await self.send_round(mid)

    # ── Send round prompt ───────────────────────────────────────
    async def send_round(self, mid):
        m = ACTIVE_MATCHES[mid]
        ch = m["channel"]
        chooser_id = m["chooser_id"]

        embed = discord.Embed(
            title="🏟️ MatchDex Match Simulation",
            description=(
                f"**{m['p1_name']}** {m['p1_score']} - {m['p2_score']} **{m['p2_name']}**\n\n"
                f"**Round {m['round']}**\n"
                f"<@{chooser_id}> — choose ⚔️ Attack or 🛡️ Defence!"
            ),
            color=discord.Color.gold(),
        )
        if m["highlights"]:
            # Keep last 15 highlights
            hl_text = "\n".join(m["highlights"][-15:])
            embed.add_field(name="Match Highlights:", value=hl_text, inline=False)

        view = RoleView(mid, self, chooser_id)
        if m.get("main_message"):
            await m["main_message"].edit(embed=embed, view=view)
        else:
            m["main_message"] = await ch.send(embed=embed, view=view)

    # ── Prompt the responder (after chooser has picked) ─────────
    async def prompt_responder(self, mid):
        m = ACTIVE_MATCHES.get(mid)
        if not m:
            return
        # Figure out who hasn't chosen yet
        if m["p1_choice"] and not m["p2_choice"]:
            responder_id = m["p2_id"]
            chooser_role = m["p1_choice"]["stat_type"]
        elif m["p2_choice"] and not m["p1_choice"]:
            responder_id = m["p1_id"]
            chooser_role = m["p2_choice"]["stat_type"]
        else:
            return  # shouldn't happen

        # Forced opposite role
        forced = "DEFENCE" if chooser_role == "ATTACK" else "ATTACK"

        embed = discord.Embed(
            title="🏟️ MatchDex Match Simulation",
            description=(
                f"**{m['p1_name']}** {m['p1_score']} - {m['p2_score']} **{m['p2_name']}**\n\n"
                f"**Round {m['round']}**\n"
                f"<@{responder_id}>, your opponent has chosen! Pick your card for **{forced}**:"
            ),
            color=discord.Color.gold(),
        )
        if m["highlights"]:
            hl_text = "\n".join(m["highlights"][-15:])
            embed.add_field(name="Match Highlights:", value=hl_text, inline=False)

        view = ResponderView(mid, responder_id, forced, self)
        if m.get("main_message"):
            await m["main_message"].edit(embed=embed, view=view)
        else:
            m["main_message"] = await m["channel"].send(embed=embed, view=view)

    # ── Resolve round ───────────────────────────────────────────
    async def resolve_round(self, mid):
        m = ACTIVE_MATCHES.get(mid)
        if not m:
            return
        ch = m["channel"]
        p1c, p2c = m["p1_choice"], m["p2_choice"]

        b1 = await get_logo_bonus(m["p1_id"])
        b2 = await get_logo_bonus(m["p2_id"])

        def stat_val(choice, boost):
            if not choice or not choice["card"]:
                return 0
            c = choice["card"]
            return (
                c.template.attack_stat
                if choice["stat_type"] == "ATTACK"
                else c.template.defence_stat
            ) + boost

        v1, v2 = stat_val(p1c, b1), stat_val(p2c, b2)
        n1 = p1c["card"].template.name if p1c and p1c["card"] else "—"
        n2 = p2c["card"].template.name if p2c and p2c["card"] else "—"
        r1 = p1c["stat_type"] if p1c else "?"
        r2 = p2c["stat_type"] if p2c else "?"

        if v1 > v2:
            m["p1_score"] += 1
            line = f"**{m['p1_name']}** wins"
            m["chooser_id"] = m["p1_id"]
        elif v2 > v1:
            m["p2_score"] += 1
            line = f"**{m['p2_name']}** wins"
            m["chooser_id"] = m["p2_id"]
        else:
            line = "Draw"

        emoji1 = "⚔️" if r1 == "ATTACK" else "🛡️"
        emoji2 = "⚔️" if r2 == "ATTACK" else "🛡️"
        
        highlight = f"⏱️ **Round {m['round']}**: {n1} ({v1} {emoji1}) vs {n2} ({v2} {emoji2}) ➔ {line}!"
        m["highlights"].append(highlight)

        m["p1_choice"] = None
        m["p2_choice"] = None
        m["round"] += 1

        if m["round"] > 11:
            await self.end_match(mid)
        else:
            await self.send_round(mid)

    # ── End match ───────────────────────────────────────────────
    async def end_match(self, mid):
        m = ACTIVE_MATCHES.get(mid)
        if not m:
            return
        ch = m["channel"]
        s1, s2 = m["p1_score"], m["p2_score"]

        async def award(uid, pts, win, draw):
            u = await DiscordUser.objects.aget(discord_id=uid)
            u.points += pts
            if win:
                u.wins += 1
            elif draw:
                u.draws += 1
            else:
                u.losses += 1
            await u.asave()
            await update_objective_progress(u, "play_match")

        if s1 > s2:
            txt = f"🏆 **{m['p1_name']}** wins! (+3 pts)"
            await award(m["p1_id"], 3, True, False)
            await award(m["p2_id"], 0, False, False)
        elif s2 > s1:
            txt = f"🏆 **{m['p2_name']}** wins! (+3 pts)"
            await award(m["p2_id"], 3, True, False)
            await award(m["p1_id"], 0, False, False)
        else:
            txt = "🤝 **Draw!** Both get 1 point."
            await award(m["p1_id"], 1, False, True)
            await award(m["p2_id"], 1, False, True)

        embed = discord.Embed(title="🏟️ MATCH OVER!", color=discord.Color.red())
        embed.description = f"**{m['p1_name']}** {s1} - {s2} **{m['p2_name']}**\n\n{txt}"
        
        if m["highlights"]:
            hl_text = ""
            for h in reversed(m["highlights"][-15:]):
                # +1 for newline, +3 for "..." if we want to add it, but just fitting the lines is fine.
                if len(hl_text) + len(h) + 1 > 1020:
                    hl_text = "...\n" + hl_text
                    break
                hl_text = h + "\n" + hl_text if hl_text else h
                
            embed.add_field(name="Match Highlights:", value=hl_text, inline=False)

        if m.get("main_message"):
            await m["main_message"].edit(embed=embed, view=None)
        else:
            await ch.send(embed=embed)
        del ACTIVE_MATCHES[mid]

    # ════════════════════════════════════════════════════════════
    #  QUICK SIM — /match_sim command
    # ════════════════════════════════════════════════════════════

    @app_commands.command(
        name="match_sim",
        description="Challenge another user to a Quick Sim match — simulates a full 90-minute game!"
    )
    @app_commands.describe(
        opponent="The manager you want to challenge",
        mode="Ranked (Trophies & ELO Milestones) or Unranked Friendly (default: Ranked)",
        penalties="Optional 3x3 Goal Grid penalty shootout if the match ends in a draw (default: Off)",
        use_v2="Test with Discord Components V2 (card containers, sections & separators)",
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="🏆 Ranked (Trophies & Milestones)", value="ranked"),
            app_commands.Choice(name="🤝 Unranked (Friendly — No Trophy Change)", value="unranked"),
        ],
        penalties=[
            app_commands.Choice(name="Off (Draws Allowed)", value=0),
            app_commands.Choice(name="3 Rounds (3x3 Goal Grid)", value=3),
            app_commands.Choice(name="5 Rounds (3x3 Goal Grid)", value=5),
        ],
    )
    async def match_sim(
        self,
        interaction: discord.Interaction,
        opponent: discord.Member,
        mode: str = "ranked",
        penalties: int = 0,
        use_v2: bool = False,
    ):
        await interaction.response.defer()

        if opponent.id == interaction.user.id:
            return await interaction.followup.send(
                "You can't challenge yourself!", ephemeral=True
            )
        if opponent.bot:
            return await interaction.followup.send(
                "You can't challenge a bot!", ephemeral=True
            )

        # Check not already in a quicksim or regular match
        for m in ACTIVE_MATCHES.values():
            if interaction.user.id in (m["p1_id"], m["p2_id"]):
                return await interaction.followup.send(
                    "You're already in a match!", ephemeral=True
                )
            if opponent.id in (m["p1_id"], m["p2_id"]):
                return await interaction.followup.send(
                    f"**{opponent.name}** is already in a match!", ephemeral=True
                )

        for uid in ACTIVE_QUICKSIMS:
            if interaction.user.id == uid or opponent.id == uid:
                return await interaction.followup.send(
                    "One of you is already in a Quick Sim!", ephemeral=True
                )

        if not await has_full_sim_lineup(interaction.user.id):
            return await interaction.followup.send(
                "You don't have a full lineup!", ephemeral=True
            )
        if not await has_full_sim_lineup(opponent.id):
            return await interaction.followup.send(
                f"**{opponent.name}** doesn't have a full lineup.", ephemeral=True
            )

        is_ranked = (mode != "unranked")
        notes = []
        notes.append("🏆 **Mode:** Ranked" if is_ranked else "🤝 **Mode:** Unranked Friendly (No Trophy Change)")
        if penalties in (3, 5):
            notes.append(f"🎯 **Penalties on Draw:** {penalties} Rounds (3×3 Goal Grid)")
        if use_v2:
            notes.append("*(Discord Components V2 enabled)*")
        note_str = "\n" + " • ".join(notes)

        accept_view = QuickSimAcceptView(
            interaction.user, opponent, self, use_v2=use_v2, penalty_rounds=penalties, is_ranked=is_ranked
        )
        msg = await interaction.followup.send(
            f"⚡ {opponent.mention}, you have been challenged to a "
            f"**Quick Sim** by {interaction.user.mention}!{note_str}",
            view=accept_view,
            wait=True,
        )
        accept_view.message = msg

    @app_commands.command(
        name="sim_milestones",
        description="View Quick Sim ELO trophy milestones and automatic grind rewards",
    )
    async def sim_milestones(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=False)

        @sync_to_async
        def _fetch():
            season = SimSeason.objects.filter(is_active=True).first()
            if not season:
                return None, None, [], set()
            DiscordUser.objects.get_or_create(
                discord_id=interaction.user.id,
                defaults={"username": interaction.user.name},
            )
            sp, _ = SimSeasonPlayer.objects.get_or_create(
                user_id=interaction.user.id, season=season, defaults={"trophies": 1000}
            )
            milestones = list(
                SimTrophyMilestone.objects.filter(is_active=True)
                .filter(Q(season__isnull=True) | Q(season=season))
                .select_related("pack", "card", "logo", "manager")
                .order_by("required_trophies")
            )
            claimed_ids = set(
                UserSimTrophyMilestoneClaim.objects.filter(
                    user_id=interaction.user.id, season=season
                ).values_list("milestone_id", flat=True)
            )
            return season, sp, milestones, claimed_ids

        season, sp, milestones, claimed_ids = await _fetch()
        if not season:
            return await interaction.followup.send(
                "❌ There is no active Quick Sim season right now.", ephemeral=True
            )

        def _fmt_ms_reward(ms):
            if ms.reward_type == "POINTS":
                return f"{ms.amount:,} Points"
            if ms.reward_type == "PACK":
                return f"{max(1, ms.amount)}x {ms.pack.name}" if ms.pack else "Pack"
            if ms.reward_type == "CARD":
                return ms.card.display_name if ms.card else "Card"
            if ms.reward_type == "LOGO":
                return f"🛡️ {ms.logo.name}" if ms.logo else "Club Logo"
            if ms.reward_type == "MANAGER":
                return f"👔 {ms.manager.name}" if ms.manager else "Manager"
            return ms.reward_type

        embed = discord.Embed(
            title=f"🏆 {season.name} — ELO Grind Milestones",
            description=(
                f"Your Current ELO: **{sp.trophies:,} 🏆** ({sp.wins}W-{sp.draws}D-{sp.losses}L)\n"
                f"📬 Rewards are **automatically sent to your account & DM inbox** the moment you reach each threshold!\n"
                f"✨ **VIP Premium Bonus:** Premium members earn **2× Trophies** on ranked wins!"
            ),
            color=discord.Color.gold(),
        )
        if not milestones:
            embed.add_field(
                name="No Milestones Configured",
                value="Admins haven't added trophy milestones yet.",
                inline=False,
            )
        else:
            lines = []
            for ms in milestones:
                if ms.id in claimed_ids:
                    icon = "✅ Claimed"
                elif sp.trophies >= ms.required_trophies:
                    icon = "🟢 Reached"
                else:
                    diff = ms.required_trophies - sp.trophies
                    icon = f"🔒 {diff:,} 🏆 away"
                lines.append(
                    f"**{ms.required_trophies:,} 🏆 — {ms.name}**\n"
                    f"└ Reward: **{_fmt_ms_reward(ms)}** • Status: {icon}"
                )
            embed.add_field(name="🎯 Trophy Ladder", value="\n".join(lines)[:1024], inline=False)

        embed.set_footer(text="Play Ranked /match_sim matches to climb the ladder!")
        await interaction.followup.send(embed=embed)

    @app_commands.command(
        name="sim_stats",
        description="View Quick Sim career player stats for your club or a specific card",
    )
    @app_commands.describe(
        member="Optional user whose club sim stats to view",
        card="Optional Card ID or player name to inspect a single card's sim career",
    )
    @app_commands.autocomplete(card=player_autocomplete)
    async def sim_stats(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
        card: str | None = None,
    ):
        target = member or interaction.user
        is_private_admin_view = False
        if target.id != interaction.user.id:
            target_db = await DiscordUser.objects.filter(discord_id=target.id).afirst()
            if not target_db:
                return await interaction.response.send_message(
                    f"📊 **{target.display_name}** has no Quick Sim stats yet.", ephemeral=True
                )
            if target_db.is_inventory_private:
                if not await self.bot.is_admin(interaction.user):
                    return await interaction.response.send_message(
                        f"🔒 **{target.display_name}**'s profile is private.", ephemeral=True
                    )
                is_private_admin_view = True
        else:
            target_db, _ = await DiscordUser.objects.aget_or_create(
                discord_id=target.id, defaults={"username": target.name}
            )

        await interaction.response.defer(ephemeral=is_private_admin_view)

        if card:
            clean = card.strip("# ")

            @sync_to_async
            def _fetch_card_stats():
                uc = (
                    UserCard.objects.filter(owner=target_db, card_id__iexact=clean)
                    .select_related("template")
                    .first()
                )
                if not uc:
                    uc = (
                        UserCard.objects.filter(owner=target_db)
                        .filter(Q(template__name__iexact=clean) | Q(template__name__icontains=clean))
                        .select_related("template")
                        .first()
                    )
                if not uc:
                    return None, None
                st = UserCardSimStats.objects.filter(user_card=uc).first()
                return uc, st

            uc, st = await _fetch_card_stats()
            if not uc:
                return await interaction.followup.send(
                    f"❌ Could not find card **{card}** in **{target.display_name}**'s inventory.",
                    ephemeral=True,
                )
            if not st or st.matches_played == 0:
                return await interaction.followup.send(
                    f"📊 **{uc.template.display_name}** (`#{uc.card_id}`) has not played any Quick Sim matches yet!",
                    ephemeral=True,
                )

            win_rate = (st.wins / st.matches_played * 100.0) if st.matches_played else 0.0
            embed = discord.Embed(
                title=f"📊 Sim Career: {uc.template.display_name} (#{uc.card_id})",
                description=f"**Owner:** {target.display_name} • **Pos:** `{uc.template.position}` • **OVR:** {uc.template.ovr}",
                color=discord.Color.gold() if st.avg_rating >= 7.5 else discord.Color.blue(),
            )
            embed.add_field(
                name="🏟️ Record & Form",
                value=(
                    f"Appearances: **{st.matches_played}**\n"
                    f"Record: **{st.wins}W - {st.draws}D - {st.losses}L** ({win_rate:.1f}% win)\n"
                    f"Avg Rating: **{st.avg_rating:.2f} ★** • MOTM: **{st.motm_awards}**"
                ),
                inline=True,
            )
            embed.add_field(
                name="⚔️ Attacking & Discipline",
                value=(
                    f"Goals: **{st.goals}** • Assists: **{st.assists}**\n"
                    f"Shots (OT): **{st.shots} ({st.shots_on_target})**\n"
                    f"Cards: **{st.yellow_cards} 🟨 / {st.red_cards} 🟥**"
                ),
                inline=True,
            )
            if uc.template.position == "GK" or st.saves > 0 or st.penalties_saved > 0 or st.penalties_scored > 0:
                embed.add_field(
                    name="🧤 Goalkeeping & Shootouts",
                    value=(
                        f"Saves: **{st.saves}** • Conceded: **{st.goals_conceded}** • Clean Sheets: **{st.clean_sheets}**\n"
                        f"Shootout Goals: **{st.penalties_scored}** • Shootout Saves: **{st.penalties_saved}**"
                    ),
                    inline=False,
                )
            return await interaction.followup.send(embed=embed, ephemeral=is_private_admin_view)

        # Club-wide Sim Stats Hub
        @sync_to_async
        def _fetch_club_stats():
            base = UserCardSimStats.objects.filter(
                user_card__owner=target_db, matches_played__gt=0
            ).select_related("user_card", "user_card__template")

            top_scorers = list(base.filter(goals__gt=0).order_by("-goals", "-assists", "-matches_played")[:5])
            top_assists = list(base.filter(assists__gt=0).order_by("-assists", "-goals", "-matches_played")[:5])
            top_gks = list(base.filter(Q(saves__gt=0) | Q(clean_sheets__gt=0)).order_by("-clean_sheets", "-saves")[:3])
            top_motm = list(base.filter(motm_awards__gt=0).order_by("-motm_awards", "-rating_sum")[:3])
            recent_matches = list(
                SimMatchRecord.objects.filter(Q(home_user=target_db) | Q(away_user=target_db))
                .select_related("home_user", "away_user", "motm_card", "motm_card__template")
                .order_by("-played_at")[:5]
            )
            return top_scorers, top_assists, top_gks, top_motm, recent_matches

        top_scorers, top_assists, top_gks, top_motm, recent_matches = await _fetch_club_stats()

        if not (top_scorers or top_assists or top_gks or top_motm or recent_matches):
            return await interaction.followup.send(
                f"📊 **{target.display_name}** has no recorded Quick Sim player stats yet! Play a `/match_sim` match to begin tracking.",
                ephemeral=True,
            )

        embed = discord.Embed(
            title=f"📊 {target.display_name}'s Club Quick Sim Stats",
            description="*Use `/sim_stats card:<player>` for an individual player's full career breakdown.*",
            color=discord.Color.blue(),
        )

        if top_scorers:
            embed.add_field(
                name="⚽ Top Goalscorers",
                value="\n".join(
                    f"**{i}.** {st.user_card.template.display_name} (`#{st.user_card.card_id}`) — **{st.goals}G** in {st.matches_played} apps ({st.avg_rating:.1f}★)"
                    for i, st in enumerate(top_scorers, 1)
                ),
                inline=False,
            )
        if top_assists:
            embed.add_field(
                name="🅰️ Top Playmakers (Assists)",
                value="\n".join(
                    f"**{i}.** {st.user_card.template.display_name} (`#{st.user_card.card_id}`) — **{st.assists}A** in {st.matches_played} apps"
                    for i, st in enumerate(top_assists, 1)
                ),
                inline=False,
            )
        if top_gks:
            embed.add_field(
                name="🧤 Top Goalkeepers",
                value="\n".join(
                    f"**{i}.** {st.user_card.template.display_name} — **{st.saves} Saves** | **{st.clean_sheets} CS** ({st.matches_played} apps)"
                    for i, st in enumerate(top_gks, 1)
                ),
                inline=True,
            )
        if top_motm:
            embed.add_field(
                name="⭐ Most MOTM Awards",
                value="\n".join(
                    f"**{i}.** {st.user_card.template.display_name} — **{st.motm_awards} MOTM** ({st.avg_rating:.1f}★)"
                    for i, st in enumerate(top_motm, 1)
                ),
                inline=True,
            )
        if recent_matches:
            m_lines = []
            for mr in recent_matches:
                is_home = mr.home_user_id == target_db.discord_id
                opp = mr.away_user.username if is_home else mr.home_user.username
                my_s = mr.home_score if is_home else mr.away_score
                op_s = mr.away_score if is_home else mr.home_score
                pen_txt = ""
                if mr.pen_home_score is not None and mr.pen_away_score is not None:
                    my_p = mr.pen_home_score if is_home else mr.pen_away_score
                    op_p = mr.pen_away_score if is_home else mr.pen_home_score
                    pen_txt = f" ({my_p}-{op_p}p)"
                if mr.winner_id is None:
                    res_icon = "🟡 D"
                elif mr.winner_id == target_db.discord_id:
                    res_icon = "🟢 W"
                else:
                    res_icon = "🔴 L"
                motm_txt = f" • ⭐ {mr.motm_card.template.name}" if mr.motm_card else ""
                m_lines.append(f"{res_icon} `{my_s}-{op_s}{pen_txt}` vs **{opp}**{motm_txt}")
            embed.add_field(name="🕒 Recent Sim Matches", value="\n".join(m_lines), inline=False)

        await interaction.followup.send(embed=embed, ephemeral=is_private_admin_view)

    @app_commands.command(
        name="sim_trophies",
        description="View your or another user's Quick Sim trophies"
    )
    async def sim_trophies(self, interaction: discord.Interaction, member: discord.Member | None = None):
        target = member or interaction.user
        
        from core.models import SimSeason, SimSeasonPlayer
        active_season = await SimSeason.objects.filter(is_active=True).afirst()
        if not active_season:
            return await interaction.response.send_message("There is no active Quick Sim season.", ephemeral=True)
            
        await DiscordUser.objects.aget_or_create(
            discord_id=target.id, defaults={"username": target.name}
        )
        sp, _ = await SimSeasonPlayer.objects.aget_or_create(user_id=target.id, season=active_season, defaults={'trophies': 1000})
        
        embed = discord.Embed(
            title=f"🏆 {target.display_name}'s Trophies",
            description=f"**{sp.trophies}** Trophies\nWins: {sp.wins} | Losses: {sp.losses} | Draws: {sp.draws}",
            color=discord.Color.blue()
        )
        await interaction.response.send_message(embed=embed)


    @app_commands.command(
        name="sim_demo_v2",
        description="Demo test: Preview a simulated match rendered with Discord Components V2!"
    )
    async def sim_demo_v2(self, interaction: discord.Interaction):
        if interaction.user.id in ACTIVE_QUICKSIMS:
            return await interaction.response.send_message(
                "You already have a Quick Sim or demo match running!", ephemeral=True
            )
        await interaction.response.defer()
        ACTIVE_QUICKSIMS[interaction.user.id] = True
        try:
            await self._run_sim_demo_v2(interaction)
        finally:
            ACTIVE_QUICKSIMS.pop(interaction.user.id, None)

    async def _run_sim_demo_v2(self, interaction: discord.Interaction):

        # Build user team (or fallback demo team)
        p1 = interaction.user
        from core.models import CardTemplate, UserCard, Lineup
        from core.bot_logic.quick_sim import PlayerSnapshot

        try:
            p1_cards, p1_tactic, p1_formation = await load_lineup_for_sim(p1.id)
        except Exception:
            # Fallback demo squad if user has no full lineup
            p1_cards = [
                PlayerSnapshot("Courtois", "GK", 20, 89, 89),
                PlayerSnapshot("Van Dijk", "CB", 30, 89, 89),
                PlayerSnapshot("Dias", "CB", 25, 88, 88),
                PlayerSnapshot("Walker", "RB", 65, 84, 84),
                PlayerSnapshot("Robertson", "LB", 70, 85, 85),
                PlayerSnapshot("De Bruyne", "CM", 88, 65, 91),
                PlayerSnapshot("Rodri", "CDM", 75, 89, 90),
                PlayerSnapshot("Bellingham", "CAM", 87, 78, 90),
                PlayerSnapshot("Salah", "RW", 90, 45, 89),
                PlayerSnapshot("Haaland", "ST", 92, 40, 91),
                PlayerSnapshot("Vinicius Jr", "LW", 90, 35, 90),
            ]
            p1_tactic = "balanced"
            p1_formation = "433"

        # CPU Rival Squad
        cpu_cards = [
            PlayerSnapshot("Alisson", "GK", 20, 89, 89),
            PlayerSnapshot("Rudiger", "CB", 30, 87, 87),
            PlayerSnapshot("Saliba", "CB", 28, 87, 87),
            PlayerSnapshot("Hakimi", "RB", 72, 80, 84),
            PlayerSnapshot("Davies", "LB", 75, 78, 84),
            PlayerSnapshot("Modric", "CM", 84, 72, 87),
            PlayerSnapshot("Kimmich", "CDM", 80, 84, 88),
            PlayerSnapshot("Musiala", "CAM", 88, 60, 88),
            PlayerSnapshot("Saka", "RW", 88, 62, 87),
            PlayerSnapshot("Mbappe", "ST", 93, 36, 91),
            PlayerSnapshot("Son", "LW", 89, 42, 87),
        ]

        b1 = await get_logo_bonus(p1.id)
        p1_logo = await get_user_crest(p1.id)
        p1_manager = await get_manager(p1.id)

        home = build_team_data(
            p1_cards, p1.display_name, tactic=p1_tactic, logo_bonus=b1,
            manager=p1_manager, formation=p1_formation, logo=p1_logo
        )
        away = build_team_data(cpu_cards, "Rival Dream XI", tactic="counter", logo_bonus=3, manager=None, formation="433")

        session = MatchSimulationSession(home, away)
        view = MatchTacticsLayoutView(session, p1, p1)

        radar_line, zone_desc = render_pitch_radar(2, "possession", p1.display_name, "Rival Dream XI")
        initial_mom = render_momentum_bar(int(round(session.current_home_momentum)), p1.display_name, "Rival Dream XI")

        p1_mgr_txt = f"**{p1_manager.name}**" if p1_manager else "*No Manager*"
        p1_crest_txt = f"**{p1_logo.name}**" if p1_logo else "*No Crest*"

        view.update_layout(
            p1_name=p1.display_name, p2_name="Rival Dream XI",
            p1_trophies=1000, p2_trophies=1000,
            score_home=0, score_away=0,
            status_badge="⏱️ 0' • 1st Half", phase_title="🟢 KICK OFF (V2 DEMO)!",
            p1_crest=p1_crest_txt, p2_crest="Rival FC (+3)",
            p1_mgr=p1_mgr_txt, p2_mgr="Carlo Ancelotti",
            tactic_home=format_tactic_badge(home.tactic), tactic_away=format_tactic_badge(away.tactic),
            radar_line=radar_line, zone_desc=zone_desc,
            mom_str=initial_mom, stats_str="Shots (OT): **0 (0)** ─ **0 (0)**\nCards: **0 🟨** ─ **0 🟨**",
            goalscorers=[], recent_feed=["`0'` 🟢 Demo match kickoff! Discord Components V2 rendering active."],
            accent_color=discord.Color.gold(),
            is_final=False,
        )

        msg = await interaction.followup.send(view=view, wait=True)

        displayed_events = []
        running_home = 0
        running_away = 0
        running_h_shots = 0
        running_a_shots = 0
        running_h_sot = 0
        running_a_sot = 0
        running_h_cards = []
        running_a_cards = []
        goalscorers = []
        step_idx = 0

        while not session.is_finished:
            while view.tactical_events:
                displayed_events.append(view.tactical_events.pop(0))

            batch = session.step()
            step_idx += 1
            if not batch:
                if session.is_finished:
                    break
                continue

            last_event = batch[-1]
            for event in batch:
                if event.event_type == "goal":
                    if event.team_side == "home":
                        running_home += 1
                    else:
                        running_away += 1
                    sc_txt = f"⚽ `{event.minute}'` {event.scorer_name}"
                    if event.assist_name:
                        sc_txt += f" *(Assist: {event.assist_name})*"
                    goalscorers.append(sc_txt)

                if getattr(event, "is_shot", False):
                    if event.team_side == "home":
                        running_h_shots += 1
                        if getattr(event, "is_shot_on_target", False):
                            running_h_sot += 1
                    else:
                        running_a_shots += 1
                        if getattr(event, "is_shot_on_target", False):
                            running_a_sot += 1

                card_type = getattr(event, "card_type", None)
                if card_type:
                    if event.team_side == "home":
                        running_h_cards.append(card_type)
                    else:
                        running_a_cards.append(card_type)

                if event.event_type != "full_time":
                    displayed_events.append(f"`{event.minute}'` {event.text}")

            while view.tactical_events:
                displayed_events.append(view.tactical_events.pop(0))

            is_final = session.is_finished

            if is_final:
                status_badge = "🏁 FULL TIME"
                embed_color = discord.Color.dark_grey()
            elif last_event.event_type == "half_time":
                status_badge = "⏱️ HALF TIME"
                embed_color = discord.Color.purple()
            elif last_event.minute <= 45:
                status_badge = f"⏱️ {last_event.minute}' • 1st Half"
                embed_color = discord.Color.gold()
            else:
                status_badge = f"⏱️ {last_event.minute}' • 2nd Half"
                embed_color = discord.Color.gold()

            phase_title = getattr(last_event, "phase_title", "") or "⚡ ACTION IN PROGRESS"

            radar_line, zone_desc = render_pitch_radar(
                getattr(last_event, "zone", 2),
                last_event.event_type,
                p1.display_name,
                "Rival Dream XI",
            )
            mom_str = render_momentum_bar(
                getattr(last_event, "home_momentum", int(round(session.current_home_momentum))),
                p1.display_name,
                "Rival Dream XI",
            )

            h_disc = f"{running_h_cards.count('yellow')} 🟨" + (f" {running_h_cards.count('red')} 🟥" if running_h_cards.count('red') else "")
            a_disc = f"{running_a_cards.count('yellow')} 🟨" + (f" {running_a_cards.count('red')} 🟥" if running_a_cards.count('red') else "")
            stats_str = f"Shots (OT): **{running_h_shots} ({running_h_sot})** ─ **{running_a_shots} ({running_a_sot})**\nCards: **{h_disc}** ─ **{a_disc}**"

            view.update_layout(
                p1_name=p1.display_name, p2_name="Rival Dream XI",
                p1_trophies=1000, p2_trophies=1000,
                score_home=running_home, score_away=running_away,
                status_badge=status_badge, phase_title=phase_title,
                p1_crest=p1_crest_txt, p2_crest="Rival FC (+3)",
                p1_mgr=p1_mgr_txt, p2_mgr="Carlo Ancelotti",
                tactic_home=format_tactic_badge(home.tactic), tactic_away=format_tactic_badge(away.tactic),
                radar_line=radar_line, zone_desc=zone_desc,
                mom_str=mom_str, stats_str=stats_str,
                goalscorers=goalscorers, recent_feed=displayed_events[-4:],
                accent_color=embed_color,
                is_final=is_final,
            )

            try:
                await msg.edit(view=view)
            except discord.HTTPException:
                pass

            if not is_final:
                is_ht = any(e.event_type == "half_time" for e in batch)
                await asyncio.sleep(4 if is_ht else 2)

        res = session.get_result()
        s1, s2 = res.home_score, res.away_score
        if s1 > s2:
            res_txt = f"🏆 **{p1.display_name}** wins the Components V2 Demo Match!"
        elif s2 > s1:
            res_txt = f"🏆 **Rival Dream XI** wins the Components V2 Demo Match!"
        else:
            res_txt = "🤝 **Draw!** Both teams fought to a standstill."

        view.update_layout(
            p1_name=p1.display_name, p2_name="Rival Dream XI",
            p1_trophies=1000, p2_trophies=1000,
            score_home=s1, score_away=s2,
            status_badge="🏁 FULL TIME", phase_title="FULL TIME",
            p1_crest=p1_crest_txt, p2_crest="Rival FC (+3)",
            p1_mgr=p1_mgr_txt, p2_mgr="Carlo Ancelotti",
            tactic_home=format_tactic_badge(home.tactic), tactic_away=format_tactic_badge(away.tactic),
            radar_line=radar_line, zone_desc=zone_desc,
            mom_str=mom_str, stats_str=stats_str,
            goalscorers=goalscorers, recent_feed=displayed_events[-4:],
            result_text=res_txt,
            accent_color=discord.Color.dark_grey(),
            is_final=True,
        )
        try:
            await msg.edit(view=view)
        except discord.HTTPException:
            pass


    # ── Interactive 3x3 Penalty Shootout Runner ──────────────────

    async def run_penalty_shootout(
        self,
        channel,
        p1: discord.Member,
        p2: discord.Member,
        home_team: TeamData,
        away_team: TeamData,
        rounds: int = 5,
    ) -> dict | None:
        """
        Runs an interactive blind 3x3 Goal Grid penalty shootout between p1 (home) and p2 (away).
        Exact 50/50 save/score fairness across all 9 cells; supports early clinch, Sudden Death,
        25s AFK auto-pick, and /match_cancel.
        Returns dict with winner_side, home_pens, away_pens, pen_goals, pen_saves, or None if cancelled.
        """
        def _ordered_takers(team: TeamData):
            pool = [p for p in team.players if not p.is_sent_off and p.position != "GK"]
            if not pool:
                pool = list(team.players)
            pool.sort(key=lambda p: (p.attack, p.ovr), reverse=True)
            return pool

        home_takers = _ordered_takers(home_team)
        away_takers = _ordered_takers(away_team)
        home_gk = home_team.gk or (home_team.players[0] if home_team.players else None)
        away_gk = away_team.gk or (away_team.players[0] if away_team.players else None)

        home_pens = 0
        away_pens = 0
        home_kicks_taken = 0
        away_kicks_taken = 0
        dots = {"home": [], "away": []}
        pen_goals: dict[int, int] = {}
        pen_saves: dict[int, int] = {}
        history: list[str] = []

        shootout_msg = await channel.send(
            embed=discord.Embed(
                title="🎯 PENALTY SHOOTOUT!",
                description=(
                    f"It's level after 90 minutes! **{p1.display_name}** and **{p2.display_name}** "
                    f"head to a **{rounds}-round 3×3 Goal Grid Penalty Shootout**!\n"
                    f"*Both players secretly pick a cell on the 3×3 grid (25s per kick). Exact 50/50 fair odds!*"
                ),
                color=discord.Color.gold(),
            )
        )
        await asyncio.sleep(2.5)

        def _is_cancelled():
            return (
                ACTIVE_QUICKSIMS.get(p1.id) == "cancelled"
                or ACTIVE_QUICKSIMS.get(p2.id) == "cancelled"
            )

        def _check_early_clinch() -> str | None:
            rem_home = max(0, rounds - home_kicks_taken)
            rem_away = max(0, rounds - away_kicks_taken)
            if home_pens > away_pens + rem_away:
                return "home"
            if away_pens > home_pens + rem_home:
                return "away"
            return None

        async def _execute_kick(side: str, kick_label: str, taker_idx: int) -> bool:
            nonlocal home_pens, away_pens, home_kicks_taken, away_kicks_taken
            if _is_cancelled():
                return False

            if side == "home":
                shooter_member, keeper_member = p1, p2
                taker = home_takers[taker_idx % len(home_takers)]
                keeper = away_gk
            else:
                shooter_member, keeper_member = p2, p1
                taker = away_takers[taker_idx % len(away_takers)]
                keeper = home_gk

            keeper_name = keeper.name if keeper else "Goalkeeper"
            prompt_embed = discord.Embed(
                title=f"🎯 Penalty Shootout — {kick_label}",
                description=(
                    f"## {p1.display_name} `{home_pens} - {away_pens}` {p2.display_name}\n"
                    f"🔵 {''.join(dots['home']) or '—'}  |  🔴 {''.join(dots['away']) or '—'}\n\n"
                    f"👟 **Shooter:** {shooter_member.mention} — **{taker.name}** ({taker.ovr} OVR)\n"
                    f"🧤 **Keeper:** {keeper_member.mention} — **{keeper_name}**\n\n"
                    f"👇 **Both players: click a target cell on the 3×3 goal grid below! (25s)**"
                ),
                color=discord.Color.gold(),
            )
            if history:
                prompt_embed.add_field(
                    name="Recent Kicks", value="\n".join(history[-5:]), inline=False
                )

            kick_view = PenaltyKickView(shooter_member.id, keeper_member.id, timeout=25.0)
            try:
                await shootout_msg.edit(embed=prompt_embed, view=kick_view)
            except discord.HTTPException:
                pass

            await kick_view.done_event.wait()
            if _is_cancelled():
                return False

            s_auto = kick_view.shooter_choice is None
            k_auto = kick_view.keeper_choice is None
            s_cell = random.randint(0, 8) if s_auto else kick_view.shooter_choice
            k_cell = random.randint(0, 8) if k_auto else kick_view.keeper_choice

            scored, flavor = resolve_penalty_3x3(s_cell, k_cell)
            s_label = PENALTY_CELL_MAP[s_cell][3] + (" *(auto)*" if s_auto else "")
            k_label = PENALTY_CELL_MAP[k_cell][3] + (" *(auto)*" if k_auto else "")

            if side == "home":
                home_kicks_taken += 1
                if scored:
                    home_pens += 1
                    dots["home"].append("⚽")
                    if taker.user_card_id:
                        pen_goals[taker.user_card_id] = pen_goals.get(taker.user_card_id, 0) + 1
                else:
                    dots["home"].append("❌")
                    if keeper and keeper.user_card_id:
                        pen_saves[keeper.user_card_id] = pen_saves.get(keeper.user_card_id, 0) + 1
            else:
                away_kicks_taken += 1
                if scored:
                    away_pens += 1
                    dots["away"].append("⚽")
                    if taker.user_card_id:
                        pen_goals[taker.user_card_id] = pen_goals.get(taker.user_card_id, 0) + 1
                else:
                    dots["away"].append("❌")
                    if keeper and keeper.user_card_id:
                        pen_saves[keeper.user_card_id] = pen_saves.get(keeper.user_card_id, 0) + 1

            icon = "⚽" if scored else "🧤"
            history.append(f"{icon} **{taker.name}** ({shooter_member.display_name}): {s_label} vs {k_label}")

            grid_vis = render_penalty_grid_result(s_cell, k_cell, scored)
            reveal_embed = discord.Embed(
                title=f"🎯 Penalty Shootout — {kick_label}",
                description=(
                    f"## {p1.display_name} `{home_pens} - {away_pens}` {p2.display_name}\n"
                    f"🔵 {''.join(dots['home']) or '—'}  |  🔴 {''.join(dots['away']) or '—'}\n\n"
                    f"🎯 Shot: **{s_label}**  |  🧤 Dive: **{k_label}**\n"
                    f"{grid_vis}\n{flavor}"
                ),
                color=discord.Color.green() if scored else discord.Color.red(),
            )
            try:
                await shootout_msg.edit(embed=reveal_embed, view=None)
            except discord.HTTPException:
                pass
            await asyncio.sleep(2.5)
            return True

        # Regulation Rounds (3 or 5)
        winner_side: str | None = None
        for r in range(rounds):
            if not await _execute_kick("home", f"Round {r + 1}/{rounds} (Home)", r):
                return None
            winner_side = _check_early_clinch()
            if winner_side:
                break
            if not await _execute_kick("away", f"Round {r + 1}/{rounds} (Away)", r):
                return None
            winner_side = _check_early_clinch()
            if winner_side:
                break

        # Sudden Death if still tied
        sd_round = 0
        while not winner_side and home_pens == away_pens:
            sd_round += 1
            t_idx = rounds + sd_round - 1
            if not await _execute_kick("home", f"⚡ Sudden Death #{sd_round} (Home)", t_idx):
                return None
            if not await _execute_kick("away", f"⚡ Sudden Death #{sd_round} (Away)", t_idx):
                return None
            if home_pens > away_pens:
                winner_side = "home"
            elif away_pens > home_pens:
                winner_side = "away"
            elif sd_round >= 15:
                winner_side = random.choice(["home", "away"])

        if not winner_side:
            winner_side = "home" if home_pens > away_pens else "away"

        win_member = p1 if winner_side == "home" else p2
        final_pen_embed = discord.Embed(
            title="🏆 PENALTY SHOOTOUT COMPLETE!",
            description=(
                f"## {p1.display_name} `{home_pens} - {away_pens}` {p2.display_name}\n"
                f"🔵 {''.join(dots['home'])}  |  🔴 {''.join(dots['away'])}\n\n"
                f"🏆 **{win_member.display_name}** wins the shootout **{home_pens}-{away_pens}**!"
            ),
            color=discord.Color.gold(),
        )
        if history:
            final_pen_embed.add_field(
                name="Shootout Log", value="\n".join(history[-10:])[:1024], inline=False
            )
        try:
            await shootout_msg.edit(embed=final_pen_embed, view=None)
        except discord.HTTPException:
            pass

        return {
            "winner_side": winner_side,
            "home_pens": home_pens,
            "away_pens": away_pens,
            "pen_goals": pen_goals,
            "pen_saves": pen_saves,
        }

    # ── Quick Sim live-feed runner ───────────────────────────────

    async def run_quicksim_live(
        self,
        interaction,
        p1,
        p2,
        use_v2: bool = False,
        penalty_rounds: int = 0,
        is_ranked: bool = True,
    ):
        """Run the simulation and live-update a Discord embed every ~3 seconds."""
        ch = interaction.channel

        # Lock both players
        ACTIVE_QUICKSIMS[p1.id] = True
        ACTIVE_QUICKSIMS[p2.id] = True

        try:
            from core.models import SimSeason, SimSeasonPlayer
            active_season = await SimSeason.objects.filter(is_active=True).afirst()
            if active_season:
                sp1, _ = await SimSeasonPlayer.objects.aget_or_create(user_id=p1.id, season=active_season, defaults={'trophies': 1000})
                sp2, _ = await SimSeasonPlayer.objects.aget_or_create(user_id=p2.id, season=active_season, defaults={'trophies': 1000})
                p1_trophies = sp1.trophies
                p2_trophies = sp2.trophies
            else:
                p1_trophies = "N/A"
                p2_trophies = "N/A"

            # Load lineups
            p1_cards, p1_tactic, p1_formation = await load_lineup_for_sim(p1.id)
            p2_cards, p2_tactic, p2_formation = await load_lineup_for_sim(p2.id)

            b1 = await get_logo_bonus(p1.id)
            b2 = await get_logo_bonus(p2.id)
            p1_logo = await get_user_crest(p1.id)
            p2_logo = await get_user_crest(p2.id)
            

                    
            p1_manager = await get_manager(p1.id)
            p2_manager = await get_manager(p2.id)

            def format_mgr_badge(m):
                if not m:
                    return "*No Manager*"
                prem = " ⭐" if getattr(m, "category", "DEFAULT") == "PREMIUM" else ""
                return f"**{m.name}** ({m.rarity}{prem})"

            def format_crest_badge(lg):
                if not lg:
                    return "*No Crest*"
                prem = " ⭐" if getattr(lg, "category", "DEFAULT") == "PREMIUM" else ""
                return f"**{lg.name}** (+{lg.boost_val}{prem})"

            p1_mgr_txt = format_mgr_badge(p1_manager)
            p2_mgr_txt = format_mgr_badge(p2_manager)
            p1_crest_txt = format_crest_badge(p1_logo)
            p2_crest_txt = format_crest_badge(p2_logo)

            home = build_team_data(
                p1_cards, p1.display_name, tactic=p1_tactic, logo_bonus=b1,
                manager=p1_manager, formation=p1_formation, logo=p1_logo
            )
            away = build_team_data(
                p2_cards, p2.display_name, tactic=p2_tactic, logo_bonus=b2,
                manager=p2_manager, formation=p2_formation, logo=p2_logo
            )

            # Interactive live simulation session ported from RFM27
            session = MatchSimulationSession(home, away)

            # ── Live Feed (RFM Moving Graphic Interface) ──────
            radar_line, zone_desc = render_pitch_radar(
                2, "possession", p1.display_name, p2.display_name
            )
            initial_mom = render_momentum_bar(
                int(round(session.current_home_momentum)),
                p1.display_name,
                p2.display_name,
            )

            mode_tag = "" if is_ranked else " (Unranked Friendly)"
            if use_v2:
                view = MatchTacticsLayoutView(session, p1, p2)
                view.update_layout(
                    p1_name=p1.display_name, p2_name=p2.display_name,
                    p1_trophies=p1_trophies, p2_trophies=p2_trophies,
                    score_home=0, score_away=0,
                    status_badge="⏱️ 0' • 1st Half" + ("" if is_ranked else " • 🤝 Unranked"),
                    phase_title="🟢 KICK OFF!",
                    p1_crest=p1_crest_txt, p2_crest=p2_crest_txt,
                    p1_mgr=p1_mgr_txt, p2_mgr=p2_mgr_txt,
                    tactic_home=format_tactic_badge(home.tactic), tactic_away=format_tactic_badge(away.tactic),
                    radar_line=radar_line, zone_desc=zone_desc,
                    mom_str=initial_mom, stats_str="Shots (OT): **0 (0)** ─ **0 (0)**\nCards: **0 🟨** ─ **0 🟨**",
                    goalscorers=[], recent_feed=["`0'` 🟢 The referee blows the whistle! Match is underway!"],
                    accent_color=discord.Color.gold(),
                    is_final=False,
                )
                msg = await ch.send(view=view)
            else:
                view = MatchTacticsView(session, p1, p2)
                embed = discord.Embed(
                    title=f"🏟️ MatchDex Quick Sim{mode_tag} — Kick Off!",
                    description=(
                        f"## {p1.display_name} ({p1_trophies} 🏆)  ` 0 - 0 `  ({p2_trophies} 🏆) {p2.display_name}\n"
                        f"> **⏱️ 0' • 1st Half** • **🟢 KICK OFF!**\n\n"
                        f"🛡️ Crests: {p1_crest_txt} ─ {p2_crest_txt}\n"
                        f"👔 Managers: {p1_mgr_txt} ─ {p2_mgr_txt}\n"
                        f"📋 Strategies: **{home.display_name}** [{format_tactic_badge(home.tactic)}] ─ [{format_tactic_badge(away.tactic)}] **{away.display_name}**"
                    ),
                    color=discord.Color.gold(),
                )
                embed.add_field(
                    name="📍 Pitch Action Radar",
                    value=f"{radar_line}\n{zone_desc}",
                    inline=False,
                )
                embed.add_field(
                    name="📊 Momentum & Possession",
                    value=initial_mom,
                    inline=True,
                )
                embed.add_field(
                    name="🎯 Match Stats",
                    value="Shots (OT): **0 (0)** ─ **0 (0)**\nCards: **0 🟨** ─ **0 🟨**",
                    inline=True,
                )
                embed.add_field(
                    name="📜 Live Commentary Feed",
                    value="`0'` 🟢 The referee blows the whistle! Match is underway!",
                    inline=False,
                )
                embed.set_footer(text="⚡ MatchDex Quick Sim • RFM27 Match Engine • Midgame Tactics Active")
                msg = await ch.send(embed=embed, view=view)

            displayed_events: list[str] = []
            running_home = 0
            running_away = 0
            running_h_shots = 0
            running_a_shots = 0
            running_h_sot = 0
            running_a_sot = 0
            running_h_cards: list[str] = []
            running_a_cards: list[str] = []
            goalscorers: list[str] = []

            step_idx = 0
            while not session.is_finished:
                # Check if match was cancelled
                if (
                    ACTIVE_QUICKSIMS.get(p1.id) == "cancelled"
                    or ACTIVE_QUICKSIMS.get(p2.id) == "cancelled"
                ):
                    if use_v2:
                        view.update_layout(
                            p1_name=p1.display_name, p2_name=p2.display_name,
                            p1_trophies=p1_trophies, p2_trophies=p2_trophies,
                            score_home=running_home, score_away=running_away,
                            status_badge="❌ CANCELLED", phase_title="MATCH CANCELLED",
                            p1_crest=p1_crest_txt, p2_crest=p2_crest_txt,
                            p1_mgr=p1_mgr_txt, p2_mgr=p2_mgr_txt,
                            tactic_home=format_tactic_badge(home.tactic), tactic_away=format_tactic_badge(away.tactic),
                            radar_line=radar_line, zone_desc=zone_desc,
                            mom_str=initial_mom, stats_str="Match Cancelled",
                            goalscorers=goalscorers, recent_feed=displayed_events[-4:],
                            result_text="❌ The match was cancelled.",
                            accent_color=discord.Color.red(),
                            is_final=True,
                        )
                        try:
                            await msg.edit(view=view)
                        except discord.HTTPException:
                            pass
                    else:
                        for child in view.children:
                            if hasattr(child, "disabled"):
                                child.disabled = True
                        embed = discord.Embed(
                            title="🏟️ MatchDex Quick Sim — Cancelled",
                            description="The match was cancelled.",
                            color=discord.Color.red(),
                        )
                        try:
                            await msg.edit(embed=embed, view=view)
                        except discord.HTTPException:
                            pass
                    return

                # Harvest any manager tactical updates that were clicked
                while view.tactical_events:
                    displayed_events.append(view.tactical_events.pop(0))

                batch = session.step()
                step_idx += 1
                if not batch:
                    if session.is_finished:
                        break
                    continue

                last_event = batch[-1]
                for event in batch:
                    if event.event_type == "goal":
                        if event.team_side == "home":
                            running_home += 1
                        else:
                            running_away += 1
                        scorer_txt = f"⚽ `{event.minute}'` {event.scorer_name}"
                        if event.assist_name:
                            scorer_txt += f" *(Assist: {event.assist_name})*"
                        goalscorers.append(scorer_txt)

                    if getattr(event, "is_shot", False):
                        if event.team_side == "home":
                            running_h_shots += 1
                            if getattr(event, "is_shot_on_target", False):
                                running_h_sot += 1
                        else:
                            running_a_shots += 1
                            if getattr(event, "is_shot_on_target", False):
                                running_a_sot += 1

                    card_type = getattr(event, "card_type", None)
                    if card_type:
                        if event.team_side == "home":
                            running_h_cards.append(card_type)
                        else:
                            running_a_cards.append(card_type)

                    if event.event_type != "full_time":
                        displayed_events.append(f"`{event.minute}'` {event.text}")

                # Harvest any additional tactical events added during step processing
                while view.tactical_events:
                    displayed_events.append(view.tactical_events.pop(0))

                is_final = session.is_finished

                # Determine match status badge & period
                if is_final:
                    status_badge = "🏁 FULL TIME"
                elif last_event.event_type == "half_time":
                    status_badge = "⏱️ HALF TIME"
                elif last_event.minute <= 45:
                    status_badge = f"⏱️ {last_event.minute}' • 1st Half"
                else:
                    status_badge = f"⏱️ {last_event.minute}' • 2nd Half"

                # Embed Color based on action
                if is_final:
                    embed_color = discord.Color.dark_grey()
                elif any(e.event_type == "goal" for e in batch):
                    embed_color = discord.Color.green()
                elif any(getattr(e, "card_type", None) for e in batch):
                    embed_color = discord.Color.orange()
                elif any(e.event_type == "save" for e in batch):
                    embed_color = discord.Color.blue()
                elif last_event.event_type == "half_time":
                    embed_color = discord.Color.purple()
                else:
                    embed_color = discord.Color.gold()

                embed = discord.Embed(
                    title=f"🏟️ MatchDex Quick Sim{mode_tag} — {'Full Time!' if is_final else 'Live Match'}",
                    color=embed_color,
                )

                # Header Description
                phase_title = getattr(last_event, "phase_title", "") or "⚡ ACTION IN PROGRESS"
                score_header = (
                    f"## {p1.display_name} ({p1_trophies} 🏆)  ` {running_home} - {running_away} `  ({p2_trophies} 🏆) {p2.display_name}\n"
                    f"> **{status_badge}** • **{phase_title}**\n\n"
                    f"🛡️ Crests: {p1_crest_txt} ─ {p2_crest_txt}\n"
                    f"👔 Managers: {p1_mgr_txt} ─ {p2_mgr_txt}\n"
                    f"📋 Strategies: **{home.display_name}** [{format_tactic_badge(home.tactic)}] ─ [{format_tactic_badge(away.tactic)}] **{away.display_name}**"
                )
                embed.description = score_header

                # 1. Pitch Action Radar Field
                radar_line, zone_desc = render_pitch_radar(
                    getattr(last_event, "zone", 2),
                    last_event.event_type,
                    p1.display_name,
                    p2.display_name,
                )
                embed.add_field(
                    name="📍 Pitch Action Radar",
                    value=f"{radar_line}\n{zone_desc}",
                    inline=False,
                )

                # 2. Momentum Field
                mom_str = render_momentum_bar(
                    getattr(last_event, "home_momentum", int(round(session.current_home_momentum))),
                    p1.display_name,
                    p2.display_name,
                )
                embed.add_field(
                    name="📊 Momentum & Possession",
                    value=mom_str,
                    inline=True,
                )

                # 3. Match Stats Field
                h_yellows = running_h_cards.count("yellow")
                h_reds = running_h_cards.count("red")
                a_yellows = running_a_cards.count("yellow")
                a_reds = running_a_cards.count("red")

                h_disc = f"{h_yellows} 🟨" + (f" {h_reds} 🟥" if h_reds else "")
                a_disc = f"{a_yellows} 🟨" + (f" {a_reds} 🟥" if a_reds else "")

                stats_str = (
                    f"Shots (OT): **{running_h_shots} ({running_h_sot})** ─ **{running_a_shots} ({running_a_sot})**\n"
                    f"Cards: **{h_disc}** ─ **{a_disc}**"
                )
                embed.add_field(
                    name="🎯 Match Stats",
                    value=stats_str,
                    inline=True,
                )

                # 4. Goalscorers Field (if any)
                if goalscorers:
                    embed.add_field(
                        name="⚽ Goalscorers",
                        value="\n".join(goalscorers[-6:]),
                        inline=False,
                    )

                # 5. Live Commentary Feed
                recent_feed = displayed_events[-4:]
                embed.add_field(
                    name="📜 Live Commentary Feed",
                    value="\n".join(recent_feed) if recent_feed else "`0'` Match starting...",
                    inline=False,
                )

                if is_final:
                    embed.set_footer(
                        text="⚡ MatchDex Quick Sim • RFM27 Match Engine • Full Time"
                    )
                    if not use_v2:
                        for child in view.children:
                            if hasattr(child, "disabled"):
                                child.disabled = True
                elif last_event.event_type == "half_time":
                    embed.set_footer(
                        text="⚡ Half-Time Break • Adjust your team strategies below before 2nd Half!"
                    )
                else:
                    embed.set_footer(
                        text=f"⚡ MatchDex Quick Sim • Midgame Tactics Active • Phase {step_idx}/{session.total_phases}"
                    )

                if use_v2:
                    view.update_layout(
                        p1_name=p1.display_name, p2_name=p2.display_name,
                        p1_trophies=p1_trophies, p2_trophies=p2_trophies,
                        score_home=running_home, score_away=running_away,
                        status_badge=status_badge, phase_title=phase_title,
                        p1_crest=p1_crest_txt, p2_crest=p2_crest_txt,
                        p1_mgr=p1_mgr_txt, p2_mgr=p2_mgr_txt,
                        tactic_home=format_tactic_badge(home.tactic), tactic_away=format_tactic_badge(away.tactic),
                        radar_line=radar_line, zone_desc=zone_desc,
                        mom_str=mom_str, stats_str=stats_str,
                        goalscorers=goalscorers, recent_feed=recent_feed,
                        accent_color=embed_color,
                        is_final=is_final,
                    )
                    try:
                        await msg.edit(view=view)
                    except discord.HTTPException:
                        pass
                else:
                    try:
                        await msg.edit(embed=embed, view=view)
                    except discord.HTTPException:
                        pass

                if not is_final:
                    is_ht = any(e.event_type == "half_time" for e in batch)
                    sleep_time = 6 if is_ht else 3
                    await asyncio.sleep(sleep_time)

            # Get final match result (computes player ratings & MOTM)
            result = session.get_result()
            s1, s2 = result.home_score, result.away_score

            # Optional 3x3 Penalty Shootout if tied at 90' and challenger enabled penalties
            penalty_result = None
            if s1 == s2 and penalty_rounds in (3, 5):
                penalty_result = await self.run_penalty_shootout(
                    ch, p1, p2, home, away, rounds=penalty_rounds
                )
                if penalty_result is None:
                    # Cancelled during shootout
                    return

            if penalty_result:
                winner_side = penalty_result["winner_side"]
            elif s1 > s2:
                winner_side = "home"
            elif s2 > s1:
                winner_side = "away"
            else:
                winner_side = "draw"

            # Batch-persist SimMatchRecord & UserCardSimStats
            try:
                await persist_sim_stats(p1.id, p2.id, result, winner_side, penalty_result=penalty_result)
            except Exception as exc:
                print(f"[MatchCog] Error persisting sim stats: {exc}")

            # ── Awards ────────────────────────────────────────
            active_season = await SimSeason.objects.filter(is_active=True).afirst()
            pen_suffix = (
                f" *(won {penalty_result['home_pens']}-{penalty_result['away_pens']} on pens)*"
                if penalty_result
                else ""
            )

            if not is_ranked:
                if winner_side == "home":
                    result_txt = f"🏆 **{p1.display_name}** wins{pen_suffix}!\n🤝 *Unranked Friendly — No trophies or points changed.*"
                elif winner_side == "away":
                    result_txt = f"🏆 **{p2.display_name}** wins{pen_suffix}!\n🤝 *Unranked Friendly — No trophies or points changed.*"
                else:
                    result_txt = "🤝 **Draw!** *(Unranked Friendly — No trophies or points changed.)*"
            elif active_season:
                sp1, _ = await SimSeasonPlayer.objects.aget_or_create(
                    user_id=p1.id, season=active_season,
                    defaults={'trophies': 1000}
                )
                sp2, _ = await SimSeasonPlayer.objects.aget_or_create(
                    user_id=p2.id, season=active_season,
                    defaults={'trophies': 1000}
                )

                u1 = await DiscordUser.objects.aget(discord_id=p1.id)
                u2 = await DiscordUser.objects.aget(discord_id=p2.id)
                p1_vip = await _member_is_vip_premium(p1, u1)
                p2_vip = await _member_is_vip_premium(p2, u2)

                ea = 1 / (1 + 10 ** ((sp2.trophies - sp1.trophies) / 400))
                eb = 1 / (1 + 10 ** ((sp1.trophies - sp2.trophies) / 400))
                k = 32

                if winner_side == "home":
                    sa, sb = 1, 0
                    sp1.wins += 1
                    sp2.losses += 1
                elif winner_side == "away":
                    sa, sb = 0, 1
                    sp1.losses += 1
                    sp2.wins += 1
                else:
                    sa, sb = 0.5, 0.5
                    sp1.draws += 1
                    sp2.draws += 1

                change_a = round(k * (sa - ea))
                change_b = round(k * (sb - eb))

                # 2x Trophies Boost for VIP Premium players on positive gains!
                p1_boosted = False
                p2_boosted = False
                if change_a > 0 and p1_vip:
                    change_a *= 2
                    p1_boosted = True
                if change_b > 0 and p2_vip:
                    change_b *= 2
                    p2_boosted = True

                sp1.trophies += change_a
                sp2.trophies += change_b
                p1_trophies = sp1.trophies
                p2_trophies = sp2.trophies

                await sp1.asave()
                await sp2.asave()

                await update_objective_progress(u1, "play_match")
                await update_objective_progress(u2, "play_match")

                # Automatic ELO Grind Milestone rewards (sent directly + DM inbox)
                ms1 = await check_and_grant_sim_milestones(self.bot, p1.id, active_season.id, sp1.trophies)
                ms2 = await check_and_grant_sim_milestones(self.bot, p2.id, active_season.id, sp2.trophies)

                def format_change(c, boosted=False):
                    base = f"+{c}" if c > 0 else str(c)
                    return f"{base} ✨2× VIP" if boosted else base

                if winner_side == "home":
                    result_txt = f"🏆 **{p1.display_name}** wins{pen_suffix}! ({format_change(change_a, p1_boosted)} Trophies)\n"
                    result_txt += f"❌ **{p2.display_name}** loses. ({format_change(change_b, p2_boosted)} Trophies)"
                elif winner_side == "away":
                    result_txt = f"🏆 **{p2.display_name}** wins{pen_suffix}! ({format_change(change_b, p2_boosted)} Trophies)\n"
                    result_txt += f"❌ **{p1.display_name}** loses. ({format_change(change_a, p1_boosted)} Trophies)"
                else:
                    result_txt = (
                        f"🤝 **Draw!**\n"
                        f"{p1.display_name}: {format_change(change_a, p1_boosted)} Trophies\n"
                        f"{p2.display_name}: {format_change(change_b, p2_boosted)} Trophies"
                    )

                for member_obj, unlocked in ((p1, ms1), (p2, ms2)):
                    for ms_name, cups, r_txt in unlocked:
                        result_txt += f"\n📬 **{member_obj.display_name}** unlocked **{cups:,}🏆 {ms_name}** → {r_txt}!"

            else:
                async def award(uid, pts, win, draw):
                    u = await DiscordUser.objects.aget(discord_id=uid)
                    u.points += pts
                    if win:
                        u.wins += 1
                    elif draw:
                        u.draws += 1
                    else:
                        u.losses += 1
                    await u.asave()
                    await update_objective_progress(u, "play_match")

                if winner_side == "home":
                    result_txt = f"🏆 **{p1.display_name}** wins{pen_suffix}! (+3 pts)"
                    await award(p1.id, 3, True, False)
                    await award(p2.id, 0, False, False)
                elif winner_side == "away":
                    result_txt = f"🏆 **{p2.display_name}** wins{pen_suffix}! (+3 pts)"
                    await award(p2.id, 3, True, False)
                    await award(p1.id, 0, False, False)
                else:
                    result_txt = "🤝 **Draw!** Both get 1 point."
                    await award(p1.id, 1, False, True)
                    await award(p2.id, 1, False, True)

            if result.motm:
                m_side = p1.display_name if result.motm.get("side") == "home" else p2.display_name
                result_txt += f"\n⭐ **MOTM:** **{result.motm['name']}** ({m_side}) — **{result.motm['rating']:.1f} ★**"

            box_score_embed = build_match_box_score_embed(
                result, p1.display_name, p2.display_name, penalty_result=penalty_result
            )

            if use_v2:
                view.update_layout(
                    p1_name=p1.display_name, p2_name=p2.display_name,
                    p1_trophies=p1_trophies, p2_trophies=p2_trophies,
                    score_home=s1, score_away=s2,
                    status_badge="🏁 FULL TIME", phase_title="FULL TIME",
                    p1_crest=p1_crest_txt, p2_crest=p2_crest_txt,
                    p1_mgr=p1_mgr_txt, p2_mgr=p2_mgr_txt,
                    tactic_home=format_tactic_badge(home.tactic), tactic_away=format_tactic_badge(away.tactic),
                    radar_line=radar_line, zone_desc=zone_desc,
                    mom_str=mom_str, stats_str=stats_str,
                    goalscorers=goalscorers, recent_feed=recent_feed,
                    result_text=result_txt,
                    accent_color=discord.Color.dark_grey(),
                    is_final=True,
                    final_stats_embed=box_score_embed,
                )
                try:
                    await msg.edit(view=view)
                except discord.HTTPException:
                    pass
            else:
                # Rebuild Full Time V1 header with updated post-match trophies & score
                embed.title = f"🏟️ MatchDex Quick Sim{mode_tag} — Full Time!"
                embed.color = discord.Color.dark_grey()
                embed.description = (
                    f"## {p1.display_name} ({p1_trophies} 🏆)  ` {s1} - {s2} `  ({p2_trophies} 🏆) {p2.display_name}\n"
                    f"> **🏁 FULL TIME** • **FULL TIME**\n\n"
                    f"🛡️ Crests: {p1_crest_txt} ─ {p2_crest_txt}\n"
                    f"👔 Managers: {p1_mgr_txt} ─ {p2_mgr_txt}\n"
                    f"📋 Strategies: **{home.display_name}** [{format_tactic_badge(home.tactic)}] ─ [{format_tactic_badge(away.tactic)}] **{away.display_name}**"
                )
                safe_result = result_txt if len(result_txt) <= 1024 else (result_txt[:1020] + "...")
                embed.add_field(name="Result", value=safe_result, inline=False)
                stats_view = MatchStatsButtonView(box_score_embed)
                try:
                    await msg.edit(embed=embed, view=stats_view)
                except discord.HTTPException as exc:
                    print(f"[MatchCog] V1 full-time embed edit failed: {exc}")
                    try:
                        fallback_emb = discord.Embed(
                            title=f"🏟️ MatchDex Quick Sim{mode_tag} — Full Time!",
                            description=(
                                f"## {p1.display_name} ({p1_trophies} 🏆)  ` {s1} - {s2} `  ({p2_trophies} 🏆) {p2.display_name}\n\n"
                                f"{safe_result}"
                            ),
                            color=discord.Color.gold(),
                        )
                        await ch.send(embed=fallback_emb, view=stats_view)
                    except Exception:
                        pass

        finally:
            ACTIVE_QUICKSIMS.pop(p1.id, None)
            ACTIVE_QUICKSIMS.pop(p2.id, None)


# ════════════════════════════════════════════════════════════════
#  QUICK SIM — Views & helpers (module-level, used by MatchCog)
# ════════════════════════════════════════════════════════════════


async def has_full_sim_lineup(uid: int) -> bool:
    user, _ = await DiscordUser.objects.aget_or_create(discord_id=uid)
    lineup = await Lineup.objects.filter(owner=user, is_active=True).afirst()
    if not lineup or not lineup.gk_id:
        return False
    req = FORMATION_SLOTS.get(lineup.formation, {"gk": 1, "df": 4, "md": 3, "at": 3})
    if sum(1 for i in range(1, 6) if getattr(lineup, f"df{i}_id", None)) < req["df"]:
        return False
    if sum(1 for i in range(1, 6) if getattr(lineup, f"md{i}_id", None)) < req["md"]:
        return False
    if sum(1 for i in range(1, 5) if getattr(lineup, f"at{i}_id", None)) < req["at"]:
        return False
    return True


class QuickSimAcceptView(discord.ui.View):
    def __init__(
        self,
        p1: discord.Member,
        p2: discord.Member,
        cog: MatchCog,
        use_v2: bool = False,
        penalty_rounds: int = 0,
        is_ranked: bool = True,
    ):
        super().__init__(timeout=60)
        self.p1, self.p2, self.cog = p1, p2, cog
        self.use_v2 = use_v2
        self.penalty_rounds = penalty_rounds
        self.is_ranked = is_ranked
        self._processing = False
        self.message: discord.Message | None = None

    @discord.ui.button(label="⚡ Accept Quick Sim", style=discord.ButtonStyle.success)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.p2.id:
            return await interaction.response.send_message(
                "Only the challenged player can accept!", ephemeral=True
            )
        if self._processing:
            return await interaction.response.send_message(
                "Already processing…", ephemeral=True
            )

        # Re-verify neither player entered another match/sim while invite was open
        for m in ACTIVE_MATCHES.values():
            if self.p1.id in (m["p1_id"], m["p2_id"]) or self.p2.id in (m["p1_id"], m["p2_id"]):
                return await interaction.response.send_message(
                    "❌ One of you is already in an active match!", ephemeral=True
                )
        if self.p1.id in ACTIVE_QUICKSIMS or self.p2.id in ACTIVE_QUICKSIMS:
            return await interaction.response.send_message(
                "❌ One of you is already in an active Quick Sim!", ephemeral=True
            )

        if not await has_full_sim_lineup(self.p1.id) or not await has_full_sim_lineup(self.p2.id):
            return await interaction.response.send_message(
                "❌ One of the squads is no longer a complete 11-player lineup!", ephemeral=True
            )

        self._processing = True
        self.stop()
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        await interaction.response.edit_message(view=self)
        await self.cog.run_quicksim_live(
            interaction,
            self.p1,
            self.p2,
            use_v2=self.use_v2,
            penalty_rounds=self.penalty_rounds,
            is_ranked=self.is_ranked,
        )

    @discord.ui.button(label="❌ Decline", style=discord.ButtonStyle.secondary)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.p2.id:
            return await interaction.response.send_message(
                "Only the challenged player can decline!", ephemeral=True
            )
        if self._processing:
            return await interaction.response.send_message("Already handled.", ephemeral=True)
        self._processing = True
        self.stop()
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        await interaction.response.edit_message(
            content=f"❌ {self.p2.display_name} declined the Quick Sim challenge.",
            view=self,
        )

    async def on_timeout(self):
        if self._processing:
            return
        self._processing = True
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if self.message:
            try:
                await self.message.edit(
                    content=f"⏰ Quick Sim challenge from {self.p1.mention} to {self.p2.mention} expired.",
                    view=self,
                )
            except Exception:
                pass


@sync_to_async
def load_lineup_for_sim(uid):
    """Load a user's active lineup cards + tactic for the sim engine."""
    lineup = Lineup.objects.select_related(
        "gk__template",
        "df1__template", "df2__template", "df3__template",
        "df4__template", "df5__template",
        "md1__template", "md2__template", "md3__template",
        "md4__template", "md5__template",
        "at1__template", "at2__template", "at3__template", "at4__template",
    ).get(owner__discord_id=uid, is_active=True)

    cards = [
        getattr(lineup, s)
        for s in [
            "gk", "df1", "df2", "df3", "df4", "df5",
            "md1", "md2", "md3", "md4", "md5",
            "at1", "at2", "at3", "at4",
        ]
        if getattr(lineup, s)
    ]
    return cards, lineup.tactic, lineup.formation




async def setup(bot):
    await bot.add_cog(MatchCog(bot))

