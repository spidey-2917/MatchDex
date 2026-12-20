import asyncio
import random

import discord
from asgiref.sync import sync_to_async
from discord import app_commands
from discord.ext import commands
from django.db import transaction

from core.models import DiscordUser, FavouriteCard, Lineup, UserCard
from core.objectives import update_objective_progress
from core.utils import CardListView


# ── Pure 5-Penalty Shootout Simulator (FIFA Clinch + Zero Predictability) ──

def roll_wager_kick() -> tuple[str, bool]:
    """
    Independently rolls one penalty kick outcome.
    65% GOAL, 25% SAVED, 10% MISSED.
    Returns (outcome_code, scored_bool).
    """
    r = random.random()
    if r < 0.65:
        return "GOAL", True
    elif r < 0.90:
        return "SAVED", False
    return "MISS", False


def simulate_wager_shootout(regulation_rounds: int = 5) -> dict:
    """
    Simulates an exciting 5-penalty wager shootout:
    - 5 regulation rounds where BOTH players independently roll each kick (zero line-1 predictability).
    - FIFA early mathematical clinch: stops immediately if one player can no longer be caught.
    - If still tied after 5 kicks each, enters Sudden Death rounds until one finishes ahead.
    - Exact 50.0% / 50.0% fair odds between player A and player B.
    """
    num_regulation_rounds = max(1, int(regulation_rounds or 5))
    first_key = random.choice(["A", "B"])
    second_key = "B" if first_key == "A" else "A"

    scores = {"A": 0, "B": 0}
    kicks_taken = {"A": 0, "B": 0}
    rounds = []

    def _is_clinched() -> bool:
        rem_a = max(0, num_regulation_rounds - kicks_taken["A"])
        rem_b = max(0, num_regulation_rounds - kicks_taken["B"])
        return (scores["A"] > scores["B"] + rem_b) or (scores["B"] > scores["A"] + rem_a)

    for r_num in range(1, num_regulation_rounds + 1):
        round_kicks = []
        out1, scored1 = roll_wager_kick()
        kicks_taken[first_key] += 1
        if scored1:
            scores[first_key] += 1
        round_kicks.append((first_key, out1, scored1))

        if not _is_clinched():
            out2, scored2 = roll_wager_kick()
            kicks_taken[second_key] += 1
            if scored2:
                scores[second_key] += 1
            round_kicks.append((second_key, out2, scored2))

        rounds.append({
            "round": r_num,
            "sudden_death": False,
            "kicks": round_kicks,
            "score_after": dict(scores),
        })
        if _is_clinched():
            break

    sd_num = 0
    while scores["A"] == scores["B"]:
        sd_num += 1
        out1, scored1 = roll_wager_kick()
        if scored1:
            scores[first_key] += 1
        out2, scored2 = roll_wager_kick()
        if scored2:
            scores[second_key] += 1
        rounds.append({
            "round": num_regulation_rounds + sd_num,
            "sd_index": sd_num,
            "sudden_death": True,
            "kicks": [
                (first_key, out1, scored1),
                (second_key, out2, scored2),
            ],
            "score_after": dict(scores),
        })
        if sd_num >= 20:
            break

    winner_key = "A" if scores["A"] > scores["B"] else (
        "B" if scores["B"] > scores["A"] else random.choice(["A", "B"])
    )
    return {
        "winner_key": winner_key,
        "loser_key": "B" if winner_key == "A" else "A",
        "num_regulation_rounds": num_regulation_rounds,
        "first_key": first_key,
        "rounds": rounds,
        "scores": scores,
    }


def _format_stake_field(cards: list) -> str:
    if not cards:
        return "Empty"
    lines = []
    total_len = 0
    for idx, c in enumerate(cards):
        ref_tag = " ✨" if getattr(c, "refractor", "NONE") != "NONE" else ""
        line = f"• `#{c.card_id}` **{c.template.name}** ({c.template.ovr}){ref_tag}"
        if total_len + len(line) + 35 > 1000:
            remaining = len(cards) - idx
            lines.append(f"*...and {remaining} more card(s)*")
            break
        lines.append(line)
        total_len += len(line) + 1
    return "\n".join(lines)


class WagerInviteView(discord.ui.View):
    """Consent gate so challengers cannot grief-lock other players into active wagers."""

    def __init__(self, cog, challenger: discord.Member, target: discord.Member):
        super().__init__(timeout=60)
        self.cog = cog
        self.challenger = challenger
        self.target = target
        self.message: discord.Message | None = None
        self._resolved = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if hasattr(self.cog.bot, "blacklist_check"):
            if not await self.cog.bot.blacklist_check(interaction):
                return False
        if interaction.user.id not in (self.challenger.id, self.target.id):
            await interaction.response.send_message(
                "This wager challenge isn't for you!", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="✅ Accept Wager", style=discord.ButtonStyle.success)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.target.id:
            return await interaction.response.send_message(
                f"Only {self.target.mention} can accept this challenge!", ephemeral=True
            )
        if self._resolved:
            return await interaction.response.send_message("Challenge already handled.", ephemeral=True)

        if self.challenger.id in self.cog.active_wagers or self.target.id in self.cog.active_wagers:
            self._resolved = True
            for child in self.children:
                child.disabled = True
            await interaction.response.edit_message(
                content="❌ One of you is already in another active wager.", view=self
            )
            self.stop()
            return

        self._resolved = True
        self.stop()

        @sync_to_async
        def init_users():
            DiscordUser.objects.get_or_create(
                discord_id=self.challenger.id,
                defaults={"username": self.challenger.name},
            )
            DiscordUser.objects.get_or_create(
                discord_id=self.target.id,
                defaults={"username": self.target.name},
            )

        await init_users()

        arena = WagerArena(self.cog, self.challenger, self.target)
        self.cog.active_wagers[self.challenger.id] = arena
        self.cog.active_wagers[self.target.id] = arena

        await interaction.response.edit_message(
            content=None, embed=arena.generate_embed(), view=arena
        )
        arena.message = interaction.message

    @discord.ui.button(label="❌ Decline", style=discord.ButtonStyle.danger)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self._resolved:
            return await interaction.response.send_message("Challenge already handled.", ephemeral=True)
        self._resolved = True
        for child in self.children:
            child.disabled = True
        who = interaction.user.display_name
        await interaction.response.edit_message(
            content=f"🚫 Wager challenge cancelled/declined by **{who}**.",
            embed=None,
            view=self,
        )
        self.stop()

    async def on_timeout(self):
        if self._resolved:
            return
        self._resolved = True
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(
                    content=f"⏰ Wager challenge from {self.challenger.mention} to {self.target.mention} expired.",
                    embed=None,
                    view=self,
                )
            except Exception:
                pass


class WagerArena(discord.ui.View):
    def __init__(self, cog, user_a: discord.Member, user_b: discord.Member):
        super().__init__(timeout=600)  # 10 mins interaction timeout
        self.cog = cog
        self.user_a = user_a
        self.user_b = user_b

        self.stakes = {"A": [], "B": []}
        self.locked = {"A": False, "B": False}
        self.confirmed = {"A": False, "B": False}
        self.confirm_mode = False
        self.message = None
        self.status = "Waiting for players to build their stakes..."
        self.completed = False
        self._resolving = False

        self.remove_item(self.btn_confirm)
        self.remove_item(self.btn_decline)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if hasattr(self.cog.bot, "blacklist_check"):
            if not await self.cog.bot.blacklist_check(interaction):
                return False
        if interaction.user.id not in (self.user_a.id, self.user_b.id):
            await interaction.response.send_message(
                "You are not part of this wager!", ephemeral=True
            )
            return False
        return True

    def end_wager_state(self):
        self.completed = True
        if self.cog.active_wagers.get(self.user_a.id) is self:
            self.cog.active_wagers.pop(self.user_a.id, None)
        if self.cog.active_wagers.get(self.user_b.id) is self:
            self.cog.active_wagers.pop(self.user_b.id, None)

    async def on_timeout(self):
        if self._resolving or self.completed:
            return
        self.status = "⏰ Wager timed out after 10 minutes of inactivity."
        for child in self.children:
            child.disabled = True
        self.end_wager_state()
        if self.message:
            try:
                await self.message.edit(embed=self.generate_embed(), view=self)
            except Exception:
                pass

    def generate_embed(self):
        desc = (
            f"{self.user_a.mention} vs {self.user_b.mention}\n\n"
            f"Use `/wager add <player>` to add cards to your stake.\n\n"
            f"**Status:**\n{self.status}"
        )
        embed = discord.Embed(
            title="🏟️ WAGER ARENA 🏟️",
            description=desc[:4000],
            color=discord.Color.red(),
        )

        # Format A
        if self.confirm_mode:
            state_a = "✔️ Confirmed" if self.confirmed["A"] else "⏳ Waiting..."
        else:
            state_a = "🔒 LOCKED" if self.locked["A"] else "🔓 Unlocked"

        embed.add_field(
            name=f"🔵 {self.user_a.display_name}'s Stake\n{state_a}",
            value=_format_stake_field(self.stakes["A"]),
            inline=True,
        )

        # Format B
        if self.confirm_mode:
            state_b = "✔️ Confirmed" if self.confirmed["B"] else "⏳ Waiting..."
        else:
            state_b = "🔒 LOCKED" if self.locked["B"] else "🔓 Unlocked"

        embed.add_field(
            name=f"🔴 {self.user_b.display_name}'s Stake\n{state_b}",
            value=_format_stake_field(self.stakes["B"]),
            inline=True,
        )

        embed.set_footer(text="MatchDex • 5-Penalty Wager Showdown (+ Sudden Death)")
        return embed

    def get_user_key(self, user_id):
        if user_id == self.user_a.id:
            return "A"
        if user_id == self.user_b.id:
            return "B"
        return None

    def transition_to_confirm(self):
        self.confirm_mode = True
        self.status = "✅ Both players locked! Now confirm to start the shootout."
        self.remove_item(self.btn_lock)
        self.remove_item(self.btn_clear)
        self.remove_item(self.btn_cancel)
        self.add_item(self.btn_confirm)
        self.add_item(self.btn_decline)

    async def update_message(self, interaction=None):
        embed = self.generate_embed()
        if interaction and not interaction.response.is_done():
            try:
                await interaction.message.edit(embed=embed, view=self)
            except Exception:
                await interaction.edit_original_response(embed=embed, view=self)
        elif self.message:
            try:
                await self.message.edit(embed=embed, view=self)
            except Exception:
                pass

    @discord.ui.button(label="🟢 Lock / Unlock", style=discord.ButtonStyle.green, row=0)
    async def btn_lock(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        key = self.get_user_key(interaction.user.id)
        if not key:
            return await interaction.response.send_message(
                "You are not part of this wager!", ephemeral=True
            )
        if self.confirm_mode or self._resolving or self.completed:
            return await interaction.response.send_message(
                "This wager is already locked for confirmation!", ephemeral=True
            )

        self.locked[key] = not self.locked[key]

        if self.locked["A"] and self.locked["B"]:
            self.transition_to_confirm()
        await interaction.response.defer()
        await self.update_message()

    @discord.ui.button(
        label="🔄 Clear Stake", style=discord.ButtonStyle.secondary, row=1
    )
    async def btn_clear(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        key = self.get_user_key(interaction.user.id)
        if not key:
            return await interaction.response.send_message(
                "You are not part of this wager!", ephemeral=True
            )
        if self.confirm_mode or self._resolving or self.completed:
            return await interaction.response.send_message(
                "Cannot clear stakes after both sides locked!", ephemeral=True
            )
        if self.locked[key]:
            return await interaction.response.send_message(
                "You cannot clear stakes while locked! Unlock first.", ephemeral=True
            )

        self.stakes[key] = []
        await interaction.response.defer()
        await self.update_message()

    @discord.ui.button(label="❌ Cancel Wager", style=discord.ButtonStyle.danger, row=1)
    async def btn_cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        key = self.get_user_key(interaction.user.id)
        if not key:
            return await interaction.response.send_message(
                "You are not part of this wager!", ephemeral=True
            )
        if self._resolving or self.completed:
            return await interaction.response.send_message(
                "This wager is already resolving or completed!", ephemeral=True
            )

        self.status = f"🚫 Wager cancelled by {interaction.user.display_name}."
        for child in self.children:
            child.disabled = True

        self.end_wager_state()
        await interaction.response.defer()
        await self.update_message()

    @discord.ui.button(label="✅ Confirm", style=discord.ButtonStyle.success, row=0)
    async def btn_confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        key = self.get_user_key(interaction.user.id)
        if not key:
            return await interaction.response.send_message(
                "You are not part of this wager!", ephemeral=True
            )
        if self._resolving or self.completed:
            return await interaction.response.send_message(
                "This wager is already resolving!", ephemeral=True
            )
        if self.confirmed[key]:
            return await interaction.response.send_message(
                "You have already confirmed!", ephemeral=True
            )

        self.confirmed[key] = True

        if self.confirmed["A"] and self.confirmed["B"]:
            self._resolving = True
            self.status = "⚽ Both players confirmed! Verifying stakes & preparing shootout..."
            for child in self.children:
                child.disabled = True
            await interaction.response.defer()
            await self.update_message()
            await self.resolve_wager()
        else:
            await interaction.response.defer()
            await self.update_message()

    @discord.ui.button(label="❌ Decline", style=discord.ButtonStyle.danger, row=0)
    async def btn_decline(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        key = self.get_user_key(interaction.user.id)
        if not key:
            return await interaction.response.send_message(
                "You are not part of this wager!", ephemeral=True
            )
        if self._resolving or self.completed:
            return await interaction.response.send_message(
                "This wager is already resolving or completed!", ephemeral=True
            )

        self.status = f"🚫 Wager declined by {interaction.user.display_name}."
        for child in self.children:
            child.disabled = True

        self.end_wager_state()
        await interaction.response.defer()
        await self.update_message()

    async def resolve_wager(self):
        if self.completed:
            return
        self._resolving = True

        ids_a = [c.id for c in self.stakes["A"]]
        ids_b = [c.id for c in self.stakes["B"]]

        try:
            # Step 1: Pre-shootout ownership check so invalid stakes never even animate
            @sync_to_async
            def _verify_pre_stakes():
                ok_a = UserCard.objects.filter(
                    id__in=ids_a, owner__discord_id=self.user_a.id
                ).count() == len(ids_a)
                ok_b = UserCard.objects.filter(
                    id__in=ids_b, owner__discord_id=self.user_b.id
                ).count() == len(ids_b)
                return ok_a and ok_b

            if not await _verify_pre_stakes():
                self.status = (
                    "❌ **Wager Aborted!** One or more staked cards are no longer owned by their original player. "
                    "No cards were transferred."
                )
                await self.update_message()
                return

            # Step 2: Simulate suspenseful 1-3 independent rounds (+ Sudden Death if tied)
            sim = simulate_wager_shootout()
            winner_key = sim["winner_key"]
            loser_key = sim["loser_key"]
            winner_user = self.user_a if winner_key == "A" else self.user_b
            loser_user = self.user_b if winner_key == "A" else self.user_a

            user_map = {"A": self.user_a, "B": self.user_b}
            running_scores = {"A": 0, "B": 0}
            dots = {"A": [], "B": []}
            log_lines: list[str] = []

            def _render_live(extra_line: str = "") -> str:
                sb = (
                    f"**Score:** 🔵 {self.user_a.display_name} `{running_scores['A']}` - `{running_scores['B']}` {self.user_b.display_name} 🔴\n"
                    f"🔵 {''.join(dots['A']) or '—'} | 🔴 {''.join(dots['B']) or '—'}"
                )
                recent = log_lines[-8:]
                if extra_line:
                    recent = recent + [extra_line]
                return sb + "\n\n" + "\n".join(recent)

            await asyncio.sleep(1.2)

            for r in sim["rounds"]:
                if r["sudden_death"]:
                    log_lines.append(f"⚡ **SUDDEN DEATH — Round {r['sd_index']}**")
                else:
                    log_lines.append(f"🎯 **Penalty {r['round']} / 5**")

                for kicker_key, outcome, scored in r["kicks"]:
                    kicker = user_map[kicker_key]
                    self.status = _render_live(
                        f"👟 {kicker.display_name} steps up to the penalty spot..."
                    )
                    await self.update_message()
                    await asyncio.sleep(1.0)

                    if outcome == "GOAL":
                        running_scores[kicker_key] += 1
                        dots[kicker_key].append("⚽")
                        res_txt = f"⚽ **{kicker.display_name}** SCORES!"
                    elif outcome == "SAVED":
                        dots[kicker_key].append("🧤")
                        res_txt = f"🧤 **{kicker.display_name}**'s shot is SAVED!"
                    else:
                        dots[kicker_key].append("💨")
                        res_txt = f"💨 **{kicker.display_name}** fires WIDE!"

                    log_lines.append(res_txt)
                    self.status = _render_live()
                    await self.update_message()
                    await asyncio.sleep(0.9)

            # Step 3: Atomic ownership verification & transfer
            loser_card_ids = ids_b if winner_key == "A" else ids_a

            @sync_to_async
            def _atomic_transfer():
                with transaction.atomic():
                    # Lock both users deterministically to prevent deadlocks
                    u_ids = sorted([self.user_a.id, self.user_b.id])
                    locked_users = {
                        u.discord_id: u
                        for u in DiscordUser.objects.select_for_update().filter(
                            discord_id__in=u_ids
                        )
                    }
                    user_a_db = locked_users.get(self.user_a.id)
                    user_b_db = locked_users.get(self.user_b.id)
                    if not user_a_db or not user_b_db:
                        return "MISSING_USER", None, None

                    all_ids = sorted(set(ids_a + ids_b))
                    locked_cards = {
                        c.id: c
                        for c in UserCard.objects.select_for_update().filter(id__in=all_ids)
                    }

                    # Verify BOTH sides STILL own 100% of their staked cards
                    for cid in ids_a:
                        c = locked_cards.get(cid)
                        if not c or c.owner_id != user_a_db.discord_id:
                            return "OWNERSHIP_CHANGED", None, None
                    for cid in ids_b:
                        c = locked_cards.get(cid)
                        if not c or c.owner_id != user_b_db.discord_id:
                            return "OWNERSHIP_CHANGED", None, None

                    winner_db = user_a_db if winner_key == "A" else user_b_db
                    loser_db = user_b_db if winner_key == "A" else user_a_db

                    if loser_card_ids:
                        UserCard.objects.filter(id__in=loser_card_ids).update(owner=winner_db)
                        FavouriteCard.objects.filter(card_id__in=loser_card_ids).delete()

                        # Clear transferred cards from all lineup slots
                        slot_fields = [
                            "gk", "df1", "df2", "df3", "df4", "df5",
                            "md1", "md2", "md3", "md4", "md5",
                            "at1", "at2", "at3", "at4",
                            "sub1", "sub2", "sub3",
                        ]
                        for sf in slot_fields:
                            Lineup.objects.filter(**{f"{sf}_id__in": loser_card_ids}).update(
                                **{sf: None}
                            )

                        transferred_n = len(loser_card_ids)
                        winner_db.cards_collected += transferred_n
                        loser_db.cards_collected = max(0, loser_db.cards_collected - transferred_n)
                        winner_db.save(update_fields=["cards_collected"])
                        loser_db.save(update_fields=["cards_collected"])

                    return "OK", winner_db, loser_db

            tx_status, winner_db, loser_db = await _atomic_transfer()
            if tx_status != "OK":
                self.status = (
                    "❌ **Wager Aborted During Transfer!** A staked card was moved or deleted mid-shootout. "
                    "No cards were transferred."
                )
                await self.update_message()
                return

            if ids_a or ids_b:
                await update_objective_progress(winner_db, "play_wager")
                await update_objective_progress(loser_db, "play_wager")

            final_board = _render_live()
            self.status = (
                f"{final_board}\n\n"
                f"🏆 **{winner_user.mention} WINS THE SHOWDOWN ({running_scores['A']}-{running_scores['B']})!** 🏆\n"
                f"All staked cards have been transferred to the winner."
            )
            await self.update_message()
        finally:
            self.end_wager_state()


class WagerBulkAddSelect(discord.ui.Select):
    def __init__(self, cards):
        options = [
            discord.SelectOption(
                label=f"{c.template.display_name} ({c.template.ovr})"[:100],
                description=f"ID: #{c.card_id} | {c.template.rarity}"[:100],
                value=c.card_id,
            )
            for c in cards[:25]
        ]
        super().__init__(
            placeholder="Select cards to add to your wager stake...",
            options=options,
            min_values=1,
            max_values=len(options),
        )

    async def callback(self, interaction: discord.Interaction):
        if isinstance(self.view, WagerBulkAddView):
            await self.view.add_selected_cards(interaction, self.values)


class WagerBulkAddView(CardListView):
    def __init__(self, user_db, sort_by, bot, arena: WagerArena, reverse=False, event=None):
        super().__init__(
            user_db, sort_by, bot, reverse=reverse, ephemeral=True, requester_id=user_db.discord_id, event=event
        )
        self.arena = arena

    def add_selection_menu(self, cards):
        if cards:
            select = WagerBulkAddSelect(cards)
            select.row = 2
            self.add_item(select)

    def add_utility_buttons(self, interaction):
        add_all_btn = discord.ui.Button(
            label="Add All on Page", style=discord.ButtonStyle.success, row=1
        )

        async def cb_add_all(it: discord.Interaction):
            card_ids = [c.card_id for c in self.current_cards]
            await self.add_selected_cards(it, card_ids)

        add_all_btn.callback = cb_add_all
        self.add_item(add_all_btn)

        quit_btn = discord.ui.Button(label="Done", style=discord.ButtonStyle.primary, row=1)

        async def cb_quit(it: discord.Interaction):
            await it.response.edit_message(content="✅ Finished adding cards to wager.", view=None)
            self.stop()

        quit_btn.callback = cb_quit
        self.add_item(quit_btn)

    async def add_selected_cards(self, interaction: discord.Interaction, card_ids: list[str]):
        await interaction.response.defer(ephemeral=True)
        arena = self.arena
        if arena.completed or arena._resolving or arena.confirm_mode:
            return await interaction.followup.send(
                "This wager is locked, resolving, or already finished!", ephemeral=True
            )
        key = arena.get_user_key(interaction.user.id)
        if not key:
            return await interaction.followup.send("You are not part of this wager!", ephemeral=True)
        if arena.locked[key]:
            return await interaction.followup.send(
                "Your wager is locked! Unlock it first.", ephemeral=True
            )

        existing_ids = {c.id for c in arena.stakes["A"]} | {c.id for c in arena.stakes["B"]}
        remaining_slots = max(0, 25 - len(arena.stakes[key]))
        if remaining_slots == 0:
            return await interaction.followup.send(
                "You already reached the **25 card** maximum stake limit!", ephemeral=True
            )

        @sync_to_async
        def _fetch_cards():
            return list(
                UserCard.objects.filter(
                    owner__discord_id=interaction.user.id, card_id__in=card_ids
                ).select_related("template")
            )

        owned_cards = await _fetch_cards()
        added = 0
        for c in owned_cards:
            if added >= remaining_slots:
                break
            if c.id in existing_ids:
                continue
            arena.stakes[key].append(c)
            existing_ids.add(c.id)
            added += 1

        if added > 0:
            await arena.update_message()
            cap_note = " (hit 25-card stake cap)" if len(arena.stakes[key]) >= 25 else ""
            await interaction.followup.send(
                f"✅ Added **{added}** card(s) to your wager stake{cap_note}!", ephemeral=True
            )
        else:
            await interaction.followup.send(
                "No new cards were added (already staked or not owned).", ephemeral=True
            )


class WagerCog(commands.Cog, name="Wagers"):
    def __init__(self, bot):
        self.bot = bot
        self.active_wagers = {}  # Maps user_id -> WagerArena view instance

    wager_group = app_commands.Group(
        name="wager", description="Commands for the Wager Arena"
    )

    @wager_group.command(
        name="challenge",
        description="Challenge another user to a Wager Arena shootout!",
    )
    async def challenge(self, interaction: discord.Interaction, user: discord.Member):
        if user.id == interaction.user.id:
            return await interaction.response.send_message(
                "You cannot challenge yourself!", ephemeral=True
            )

        if user.bot:
            return await interaction.response.send_message(
                "You cannot challenge a bot!", ephemeral=True
            )

        if interaction.user.id in self.active_wagers or user.id in self.active_wagers:
            return await interaction.response.send_message(
                "One of you is already in an active wager! Finish or cancel it first.",
                ephemeral=True,
            )

        invite_view = WagerInviteView(self, interaction.user, user)
        embed = discord.Embed(
            title="⚔️ Wager Arena Challenge!",
            description=(
                f"{interaction.user.mention} has challenged {user.mention} to a **Wager Arena Penalty Showdown**!\n\n"
                f"{user.mention}, click **Accept Wager** within 60 seconds to enter the arena."
            ),
            color=discord.Color.orange(),
        )
        await interaction.response.send_message(
            content=user.mention, embed=embed, view=invite_view
        )
        invite_view.message = await interaction.original_response()

    async def card_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        @sync_to_async
        def get_matching_cards():
            qs = UserCard.objects.filter(
                owner__discord_id=interaction.user.id
            ).select_related("template")
            if current:
                qs = qs.filter(template__name__icontains=current)
            return list(qs[:25])

        cards = await get_matching_cards()
        choices = []
        for c in cards:
            name_display = f"{c.template.name} ({c.template.ovr} OVR) - ID: {c.card_id}"
            choices.append(
                app_commands.Choice(name=name_display[:100], value=c.card_id)
            )
        return choices

    @wager_group.command(
        name="add", description="Add a player from your collection to your active wager"
    )
    @app_commands.autocomplete(card_id=card_autocomplete)
    async def add(self, interaction: discord.Interaction, card_id: str):
        view = self.active_wagers.get(interaction.user.id)
        if not view or view.completed:
            return await interaction.response.send_message(
                "You are not part of an active wager!", ephemeral=True
            )

        if view.confirm_mode or view._resolving:
            return await interaction.response.send_message(
                "Cannot add cards once both sides have locked for confirmation!",
                ephemeral=True,
            )

        key = view.get_user_key(interaction.user.id)
        if view.locked[key]:
            return await interaction.response.send_message(
                "Your wager is locked! Unlock it first.", ephemeral=True
            )

        if len(view.stakes[key]) >= 25:
            return await interaction.response.send_message(
                "You can stake at most **25 cards** in a single wager.", ephemeral=True
            )

        clean_id = card_id.strip("# ")

        @sync_to_async
        def get_card():
            return (
                UserCard.objects.filter(
                    card_id__iexact=clean_id, owner__discord_id=interaction.user.id
                )
                .select_related("template")
                .first()
            )

        card = await get_card()
        if not card:
            return await interaction.response.send_message(
                f"You don't own a card with ID `{clean_id}`.", ephemeral=True
            )

        all_staked = [c.id for c in view.stakes["A"]] + [
            c.id for c in view.stakes["B"]
        ]
        if card.id in all_staked:
            return await interaction.response.send_message(
                "That card is already in the wager!", ephemeral=True
            )

        view.stakes[key].append(card)

        await interaction.response.send_message(
            f"Added **{card.template.name}** (`#{card.card_id}`) to your wager stakes!",
            ephemeral=True,
        )
        await view.update_message()

    async def _run_bulk_add(
        self,
        interaction: discord.Interaction,
        sort_by: str = "ovr",
        reverse: bool = False,
        event: str | None = None,
    ):
        arena = self.active_wagers.get(interaction.user.id)
        if not arena or arena.completed:
            return await interaction.response.send_message(
                "You are not part of an active wager!", ephemeral=True
            )
        if arena.confirm_mode or arena._resolving:
            return await interaction.response.send_message(
                "Cannot add cards once both sides have locked for confirmation!",
                ephemeral=True,
            )
        key = arena.get_user_key(interaction.user.id)
        if arena.locked[key]:
            return await interaction.response.send_message(
                "Your wager is locked! Unlock it first.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
        user_db, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id, defaults={"username": interaction.user.name}
        )
        bulk_view = WagerBulkAddView(
            user_db, sort_by, self.bot, arena=arena, reverse=reverse, event=event
        )
        await bulk_view.update_view(interaction)

    @wager_group.command(
        name="bulk_add",
        description="Add multiple cards at once to your active wager via a list menu",
    )
    @app_commands.choices(
        sort_by=[
            app_commands.Choice(name="OVR (Highest)", value="ovr"),
            app_commands.Choice(name="Rarity", value="rarity"),
            app_commands.Choice(name="Card Type", value="type"),
            app_commands.Choice(name="Catch Date (Newest)", value="date"),
        ]
    )
    async def wager_bulk_add_sub(
        self,
        interaction: discord.Interaction,
        sort_by: str = "ovr",
        reverse: bool = False,
        event: str | None = None,
    ):
        await self._run_bulk_add(interaction, sort_by=sort_by, reverse=reverse, event=event)

    @app_commands.command(
        name="wager_bulk_add",
        description="Add multiple cards at once to your active wager via a list menu",
    )
    @app_commands.choices(
        sort_by=[
            app_commands.Choice(name="OVR (Highest)", value="ovr"),
            app_commands.Choice(name="Rarity", value="rarity"),
            app_commands.Choice(name="Card Type", value="type"),
            app_commands.Choice(name="Catch Date (Newest)", value="date"),
        ]
    )
    async def wager_bulk_add_top(
        self,
        interaction: discord.Interaction,
        sort_by: str = "ovr",
        reverse: bool = False,
        event: str | None = None,
    ):
        await self._run_bulk_add(interaction, sort_by=sort_by, reverse=reverse, event=event)

    @wager_group.command(name="cancel", description="Cancel your active wager")
    async def cancel(self, interaction: discord.Interaction):
        view = self.active_wagers.get(interaction.user.id)
        if not view or view.completed:
            return await interaction.response.send_message(
                "You are not part of an active wager!", ephemeral=True
            )

        if view._resolving:
            return await interaction.response.send_message(
                "Cannot cancel — the shootout is already underway!", ephemeral=True
            )

        view.status = (
            f"🚫 Wager cancelled by {interaction.user.display_name} via command."
        )
        for child in view.children:
            child.disabled = True

        view.end_wager_state()
        await interaction.response.send_message(
            "✅ Your active wager has been cancelled.", ephemeral=True
        )
        await view.update_message()


async def setup(bot):
    await bot.add_cog(WagerCog(bot))
