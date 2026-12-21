import datetime

import discord
from asgiref.sync import sync_to_async
from discord import app_commands
from discord.ext import commands
from django.utils import timezone

from core.models import (
    DiscordUser,
    PremiumRole,
    StarPassSeason,
    StarPassTier,
    StreakRewardMilestone,
    UserStarPass,
    UserStarPassClaim,
)
from core.objectives import (
    claim_objective_reward,
    claim_starpass_rewards,
    claim_weekly_objective_reward,
    get_or_assign_daily_objectives,
    get_or_assign_weekly_objectives,
)


def _format_tier_reward(rtype: str, amount: int, pack, card, logo=None, manager=None) -> str:
    if rtype == "NONE":
        return "—"
    if rtype == "POINTS":
        return f"{amount:,} pts"
    if rtype == "PACK":
        return f"{max(1, amount)}x {pack.name}" if pack else "Pack"
    if rtype == "CARD":
        return f"{card.display_name}" if card else "Card"
    if rtype == "LOGO":
        return f"🛡️ {logo.name}" if logo else "Club Logo"
    if rtype == "MANAGER":
        return f"👔 {manager.name}" if manager else "Manager"
    return rtype


async def _user_has_premium_role(member) -> bool:
    if not isinstance(member, discord.Member):
        return False
    role_ids = {pr.role_id async for pr in PremiumRole.objects.all()}
    return any(r.id in role_ids for r in member.roles)


def _format_claim_celebration(res: dict, kind: str = "Daily") -> str:
    lines = [
        f"🎉 **{kind} Objective Claimed!**",
        f"🎁 Reward: {res['reward_text']}",
        f"✨ XP Earned: **+{res['xp_awarded']:,} XP** (Total: **{res['total_xp']:,} XP**)",
    ]
    if res.get("season_name"):
        lines.append(f"⭐ **{res['season_name']}** XP: **{res['season_xp']:,} XP**")
    if res.get("newly_unlocked_levels"):
        lvls = ", ".join(f"Lv.{lv}" for lv in res["newly_unlocked_levels"])
        lines.append(f"🆙 **Star Pass Unlocked:** {lvls}! Claim in `/starpass`!")

    si = res.get("streak_info")
    if si:
        lines.append(
            f"\n🔥 **All Daily Tasks Complete!** Streak is now **Day {si['streak_day']}** (Cycle Day {si['cycle_day']}/15)!"
        )
        if si.get("milestone_name"):
            lines.append(
                f"🏆 **STREAK MILESTONE REACHED — {si['milestone_name']}!**\n"
                f"🎁 Bonus: {si['milestone_reward_text']} + **+{si['milestone_xp']} XP**!"
            )
    return "\n".join(lines)


class StarPassView(discord.ui.View):
    """Interactive FC Star Pass track viewer with pagination and Claim Next / Claim All buttons."""

    def __init__(self, bot, discord_id: int, username: str, has_premium_role: bool):
        super().__init__(timeout=180)
        self.bot = bot
        self.discord_id = discord_id
        self.username = username
        self.has_premium_role = has_premium_role
        self.page = 0
        self.page_size = 5
        self._busy = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if hasattr(self.bot, "blacklist_check"):
            if not await self.bot.blacklist_check(interaction):
                return False
        if interaction.user.id != self.discord_id:
            await interaction.response.send_message(
                "Only the owner of this Star Pass view can interact with it.",
                ephemeral=True,
            )
            return False
        return True

    async def build_embed_and_controls(self):
        @sync_to_async
        def _load():
            now = timezone.now()
            season = StarPassSeason.objects.filter(is_active=True).order_by("-start_date").first()
            if season and season.end_date and season.end_date < now:
                season.is_active = False
                season.save(update_fields=["is_active"])
                season = None
            if not season:
                return None

            user, _ = DiscordUser.objects.get_or_create(
                discord_id=self.discord_id, defaults={"username": self.username}
            )
            usp, _ = UserStarPass.objects.get_or_create(season=season, user=user)
            tiers = list(
                StarPassTier.objects.filter(season=season)
                .select_related(
                    "free_pack", "free_card", "free_logo", "free_manager",
                    "premium_pack", "premium_card", "premium_logo", "premium_manager",
                )
                .order_by("level")
            )
            claims = set(
                UserStarPassClaim.objects.filter(user_pass=usp).values_list("tier_id", "track")
            )
            can_prem = bool(usp.has_premium_pass or user.is_premium or self.has_premium_role)
            return season, user, usp, tiers, claims, can_prem

        data = await _load()
        if not data:
            return None, False

        season, user, usp, tiers, claims, can_prem = data
        total_pages = max(1, (len(tiers) + self.page_size - 1) // self.page_size)
        self.page = max(0, min(self.page, total_pages - 1))

        # Determine current level & next tier XP
        curr_level = 0
        next_tier = None
        claimable_count = 0
        for t in tiers:
            if t.required_xp <= usp.xp:
                curr_level = t.level
                if t.free_reward_type != "NONE" and (t.id, "FREE") not in claims:
                    claimable_count += 1
                if can_prem and t.premium_reward_type != "NONE" and (t.id, "PREMIUM") not in claims:
                    claimable_count += 1
            elif next_tier is None:
                next_tier = t

        if next_tier:
            prev_req = 0
            for t in tiers:
                if t.level < next_tier.level:
                    prev_req = t.required_xp
            span = max(1, next_tier.required_xp - prev_req)
            prog = max(0, min(span, usp.xp - prev_req))
            filled = round((prog / span) * 14)
            bar = "█" * filled + "░" * (14 - filled)
            progress_line = f"`{bar}` **{usp.xp:,} / {next_tier.required_xp:,} XP** → Lv.{next_tier.level}"
        else:
            progress_line = f"`██████████████` **MAX LEVEL REACHED!** ({usp.xp:,} XP)"

        end_line = (
            f"Ends <t:{int(season.end_date.timestamp())}:R>"
            if season.end_date
            else "Ongoing Season"
        )
        prem_status = "⭐ **Premium Track Unlocked**" if can_prem else "🔓 Free Track *(Premium members unlock bonus row)*"

        embed = discord.Embed(
            title=f"🌟 FC Star Pass — {season.name}",
            description=(
                f"**Level {curr_level}** • Seasonal XP: **{usp.xp:,}** • Total XP: **{user.xp:,}**\n"
                f"{progress_line}\n"
                f"{prem_status} • {end_line}"
            ),
            color=discord.Color.gold(),
        )

        if not tiers:
            embed.add_field(
                name="No Tiers Configured",
                value="Admins haven't added Star Pass tiers to this season yet.",
                inline=False,
            )
        else:
            start = self.page * self.page_size
            slice_tiers = tiers[start : start + self.page_size]
            for t in slice_tiers:
                unlocked = usp.xp >= t.required_xp
                free_txt = _format_tier_reward(t.free_reward_type, t.free_amount, t.free_pack, t.free_card, t.free_logo, t.free_manager)
                prem_txt = _format_tier_reward(t.premium_reward_type, t.premium_amount, t.premium_pack, t.premium_card, t.premium_logo, t.premium_manager)

                if t.free_reward_type == "NONE":
                    f_icon = "—"
                elif (t.id, "FREE") in claims:
                    f_icon = "✅ Claimed"
                elif unlocked:
                    f_icon = "🟢 Ready!"
                else:
                    f_icon = "🔒 Locked"

                lines = [f"🆓 **Free:** {free_txt} ({f_icon})"]
                if t.premium_reward_type != "NONE":
                    if (t.id, "PREMIUM") in claims:
                        p_icon = "✅ Claimed"
                    elif unlocked and can_prem:
                        p_icon = "🟢 Ready!"
                    elif unlocked:
                        p_icon = "⭐ Premium Only"
                    else:
                        p_icon = "🔒 Locked"
                    lines.append(f"⭐ **Premium:** {prem_txt} ({p_icon})")

                embed.add_field(
                    name=f"Level {t.level} — {t.required_xp:,} XP",
                    value="\n".join(lines),
                    inline=False,
                )

        embed.set_footer(
            text=f"Page {self.page + 1}/{total_pages} • Complete /objectives & /weekly to earn XP • /leaderboard xp"
        )

        # Rebuild buttons
        self.clear_items()
        prev_btn = discord.ui.Button(
            label="◀ Prev", style=discord.ButtonStyle.secondary, disabled=(self.page == 0), row=0
        )
        next_btn = discord.ui.Button(
            label="Next ▶", style=discord.ButtonStyle.secondary, disabled=(self.page + 1 >= total_pages), row=0
        )
        claim_next_btn = discord.ui.Button(
            label="Claim Next",
            emoji="🎁",
            style=discord.ButtonStyle.success,
            disabled=(claimable_count == 0),
            row=0,
        )
        claim_all_btn = discord.ui.Button(
            label=f"Claim All ({claimable_count})",
            emoji="✨",
            style=discord.ButtonStyle.primary,
            disabled=(claimable_count == 0),
            row=0,
        )

        async def _cb_prev(it: discord.Interaction):
            self.page = max(0, self.page - 1)
            emb, _ = await self.build_embed_and_controls()
            await it.response.edit_message(embed=emb, view=self)

        async def _cb_next(it: discord.Interaction):
            self.page += 1
            emb, _ = await self.build_embed_and_controls()
            await it.response.edit_message(embed=emb, view=self)

        async def _cb_claim(it: discord.Interaction, all_mode: bool):
            if self._busy:
                return await it.response.send_message("Processing…", ephemeral=True)
            self._busy = True
            try:
                status, claimed = await claim_starpass_rewards(
                    self.discord_id, claim_all=all_mode, has_premium_role=self.has_premium_role
                )
                emb, _ = await self.build_embed_and_controls()
                if emb:
                    await it.response.edit_message(embed=emb, view=self)
                else:
                    await it.response.defer()
                if status == "OK" and claimed:
                    await it.followup.send(
                        "🎉 **Star Pass Rewards Claimed!**\n" + "\n".join(f"• {c}" for c in claimed),
                        ephemeral=True,
                    )
                else:
                    await it.followup.send(
                        "ℹ️ No unclaimed unlocked Star Pass rewards right now.", ephemeral=True
                    )
            finally:
                self._busy = False

        prev_btn.callback = _cb_prev
        next_btn.callback = _cb_next
        claim_next_btn.callback = lambda it: _cb_claim(it, False)
        claim_all_btn.callback = lambda it: _cb_claim(it, True)

        self.add_item(prev_btn)
        self.add_item(next_btn)
        self.add_item(claim_next_btn)
        self.add_item(claim_all_btn)
        return embed, True


class ObjectivesCog(commands.Cog, name="Objectives"):
    def __init__(self, bot):
        self.bot = bot

    async def _build_daily_embed(self, interaction: discord.Interaction, user: DiscordUser, objs: list):
        @sync_to_async
        def _streak_meta():
            u = DiscordUser.objects.get(discord_id=user.discord_id)
            milestones = list(StreakRewardMilestone.objects.order_by("day_number"))
            return u, milestones

        fresh_user, milestones = await _streak_meta()
        today = timezone.now().date()
        banked_today = (fresh_user.last_streak_date == today)
        cycle_day = ((fresh_user.daily_streak - 1) % 15) + 1 if fresh_user.daily_streak > 0 else 0

        next_ms = next((m for m in milestones if m.day_number > cycle_day), None)
        if not next_ms and milestones:
            next_ms = milestones[0]

        ms_labels = ", ".join(f"Day {m.day_number}" for m in milestones) if milestones else "Day 3, Day 7, Day 15"
        next_txt = (
            f"Next Milestone: **{next_ms.name}** (Day {next_ms.day_number}/15)"
            if next_ms
            else ""
        )
        today_badge = "✅ Today's streak banked!" if banked_today else "⏳ Finish & claim all 3 tasks today to extend streak!"

        embed = discord.Embed(
            title=f"🎯 Daily Objectives for {interaction.user.display_name}",
            color=discord.Color.gold(),
            description=(
                "Complete these tasks before UTC midnight to earn rewards & **Star Pass XP**!\n"
                f"🔥 **Daily Streak:** **{fresh_user.daily_streak} days** (Best: {fresh_user.longest_daily_streak}) • "
                f"Cycle: **{cycle_day}/15**\n"
                f"{today_badge}\n"
                f"🏆 Guaranteed Streak Milestones ({ms_labels} — repeating every 15 days) • {next_txt}"
            ),
        )

        for idx, obj in enumerate(objs):
            xp_val = getattr(obj.template, "xp_reward", 100) or 100
            if obj.is_claimed:
                status = "✅ Claimed"
            elif obj.progress >= obj.template.target_amount:
                status = "🟢 Ready to Claim!"
            else:
                status = f"In Progress ({obj.progress}/{obj.template.target_amount})"

            embed.add_field(
                name=f"{idx + 1}. {obj.template.description}",
                value=f"Status: **{status}** • Reward: Prize Pool + **+{xp_val} XP**",
                inline=False,
            )

        embed.set_footer(text="Tip: Check /weekly, /starpass, and /leaderboard xp!")
        return embed

    @app_commands.command(name="objectives", description="View and claim your daily objectives, XP, and streak progress")
    async def objectives(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id,
            defaults={"username": interaction.user.name},
        )

        objs = await get_or_assign_daily_objectives(user)
        if not objs:
            return await interaction.followup.send("No daily objectives are currently configured for the bot.")

        embed = await self._build_daily_embed(interaction, user, objs)
        view = discord.ui.View(timeout=180)
        cog_ref = self

        for idx, obj in enumerate(objs):
            if obj.progress >= obj.template.target_amount and not obj.is_claimed:
                btn = discord.ui.Button(
                    label=f"Claim #{idx + 1}",
                    style=discord.ButtonStyle.success,
                    custom_id=f"claim_obj_{obj.id}",
                )

                async def claim_callback(intx: discord.Interaction, obj_id=obj.id, target_btn=btn):
                    await intx.response.defer()
                    res = await claim_objective_reward(user, obj_id)
                    if res:
                        target_btn.disabled = True
                        target_btn.style = discord.ButtonStyle.secondary
                        target_btn.label = "Claimed"
                        refreshed_objs = await get_or_assign_daily_objectives(user)
                        new_embed = await cog_ref._build_daily_embed(interaction, user, refreshed_objs)
                        await intx.edit_original_response(embed=new_embed, view=view)
                        await intx.followup.send(_format_claim_celebration(res, "Daily"), ephemeral=True)
                    else:
                        await intx.followup.send(
                            "❌ Could not claim reward. You may have already claimed it.",
                            ephemeral=True,
                        )

                btn.callback = claim_callback
                view.add_item(btn)

        await interaction.followup.send(embed=embed, view=view)

    @app_commands.command(name="weekly", description="View and claim your weekly objectives (resets every Monday)")
    async def weekly(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id,
            defaults={"username": interaction.user.name},
        )

        objs = await get_or_assign_weekly_objectives(user)
        if not objs:
            return await interaction.followup.send("No weekly objectives are currently configured for the bot.")

        today = timezone.now().date()
        monday = today - timezone.timedelta(days=today.weekday())
        next_monday = monday + timezone.timedelta(days=7)
        reset_dt = datetime.datetime.combine(next_monday, datetime.time.min, tzinfo=datetime.timezone.utc)
        reset_ts = int(reset_dt.timestamp())

        def _build_weekly_embed(cur_objs):
            emb = discord.Embed(
                title=f"📅 Weekly Objectives for {interaction.user.display_name}",
                color=discord.Color.purple(),
                description=f"Complete these high-tier challenges for boosted rewards & **Star Pass XP**!\nResets every Monday (<t:{reset_ts}:R>).",
            )
            for idx, o in enumerate(cur_objs):
                xp_val = getattr(o.template, "xp_reward", 300) or 300
                if o.is_claimed:
                    status = "✅ Claimed"
                elif o.progress >= o.template.target_amount:
                    status = "🟢 Ready to Claim!"
                else:
                    status = f"In Progress ({o.progress}/{o.template.target_amount})"
                emb.add_field(
                    name=f"{idx + 1}. {o.template.description}",
                    value=f"Status: **{status}** • Reward: Weekly Prize + **+{xp_val} XP**",
                    inline=False,
                )
            emb.set_footer(text="Claiming weekly objectives advances your /starpass and /leaderboard xp!")
            return emb

        embed = _build_weekly_embed(objs)
        view = discord.ui.View(timeout=180)

        for idx, obj in enumerate(objs):
            if obj.progress >= obj.template.target_amount and not obj.is_claimed:
                btn = discord.ui.Button(
                    label=f"Claim #{idx + 1}",
                    style=discord.ButtonStyle.success,
                    custom_id=f"claim_weekly_{obj.id}",
                )

                async def claim_weekly_callback(intx: discord.Interaction, obj_id=obj.id, target_btn=btn):
                    await intx.response.defer()
                    res = await claim_weekly_objective_reward(user, obj_id)
                    if res:
                        target_btn.disabled = True
                        target_btn.style = discord.ButtonStyle.secondary
                        target_btn.label = "Claimed"
                        refreshed = await get_or_assign_weekly_objectives(user)
                        await intx.edit_original_response(embed=_build_weekly_embed(refreshed), view=view)
                        await intx.followup.send(_format_claim_celebration(res, "Weekly"), ephemeral=True)
                    else:
                        await intx.followup.send(
                            "❌ Could not claim reward. You may have already claimed it.",
                            ephemeral=True,
                        )

                btn.callback = claim_weekly_callback
                view.add_item(btn)

        await interaction.followup.send(embed=embed, view=view)

    @app_commands.command(name="starpass", description="View your FC Star Pass progress and claim unlocked tier rewards")
    async def starpass(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        has_prem_role = await _user_has_premium_role(interaction.user)
        view = StarPassView(
            self.bot,
            discord_id=interaction.user.id,
            username=interaction.user.name,
            has_premium_role=has_prem_role,
        )
        embed, ok = await view.build_embed_and_controls()
        if not ok or not embed:
            return await interaction.followup.send(
                "🌟 There is no active **FC Star Pass** season right now! You still earn permanent XP from `/objectives` and `/weekly` toward `/leaderboard xp`.",
                ephemeral=True,
            )
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)


async def setup(bot):
    await bot.add_cog(ObjectivesCog(bot))
