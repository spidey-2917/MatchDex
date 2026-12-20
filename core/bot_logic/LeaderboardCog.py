import discord
from asgiref.sync import sync_to_async
from discord import app_commands
from discord.ext import commands

from core.models import (
    DiscordUser,
    SimSeason,
    SimSeasonPlayer,
    StarPassSeason,
    StarPassTier,
    UserStarPass,
)


class LeaderboardCog(commands.Cog, name="Leaderboard"):
    def __init__(self, bot):
        self.bot = bot

    leaderboard_group = app_commands.Group(
        name="leaderboard", description="View Matchdex leaderboards"
    )

    @leaderboard_group.command(name="matches", description="View the classic match leaderboard (by points)")
    async def lb_matches(self, interaction: discord.Interaction):
        await interaction.response.defer()

        top_users = [
            u async for u in DiscordUser.objects.order_by("-points")[:10]
        ]

        if not top_users:
            return await interaction.followup.send("No match data available.")

        embed = discord.Embed(
            title="🏆 Classic Matches Leaderboard",
            color=discord.Color.blue()
        )

        lines = []
        for idx, user in enumerate(top_users, 1):
            name = user.username or f"User {user.discord_id}"
            stats = f"{user.wins}W / {user.draws}D / {user.losses}L"
            lines.append(f"**{idx}.** {name} — **{user.points} pts** ({stats})")

        embed.description = "\n".join(lines)
        await interaction.followup.send(embed=embed)

    @leaderboard_group.command(name="sim_matches", description="View the active Quick Sim season leaderboard (by Trophies)")
    async def lb_sim_matches(self, interaction: discord.Interaction):
        await interaction.response.defer()

        active_season = await SimSeason.objects.filter(is_active=True).afirst()
        if not active_season:
            return await interaction.followup.send(
                "❌ There is no active Quick Sim season right now."
            )

        top_players = [
            p async for p in SimSeasonPlayer.objects.filter(season=active_season)
            .select_related("user")
            .order_by("-trophies")[:10]
        ]

        embed = discord.Embed(
            title=f"🏆 {active_season.name} Leaderboard",
            description="Quick Sim mode rankings based on Trophies.",
            color=discord.Color.gold()
        )

        if not top_players:
            embed.description += "\n\n*No matches played yet this season.*"
            return await interaction.followup.send(embed=embed)

        lines = []
        for idx, player in enumerate(top_players, 1):
            name = player.user.username or f"User {player.user.discord_id}"
            stats = f"{player.wins}W / {player.draws}D / {player.losses}L"
            lines.append(f"**{idx}.** {name} — **{player.trophies} Trophies** ({stats})")

        embed.description += "\n\n" + "\n".join(lines)
        embed.set_footer(text="Check /sim_milestones for automatic ELO cup rewards! VIP Premium earns 2x Cups on wins.")
        await interaction.followup.send(embed=embed)

    @leaderboard_group.command(
        name="xp",
        description="View the Star Pass Seasonal or All-Time XP leaderboard",
    )
    @app_commands.choices(
        scope=[
            app_commands.Choice(name="Active Star Pass Season", value="season"),
            app_commands.Choice(name="All-Time XP", value="all_time"),
        ]
    )
    async def lb_xp(self, interaction: discord.Interaction, scope: str = "season"):
        await interaction.response.defer()

        @sync_to_async
        def _fetch_xp_board():
            active_sp = StarPassSeason.objects.filter(is_active=True).order_by("-start_date").first()
            use_season = (scope == "season" and active_sp is not None)

            if use_season:
                tiers = list(
                    StarPassTier.objects.filter(season=active_sp).order_by("level")
                )

                def _lvl_for(xp_val: int) -> int:
                    lvl = 0
                    for t in tiers:
                        if t.required_xp <= xp_val:
                            lvl = t.level
                    return lvl

                top_rows = list(
                    UserStarPass.objects.filter(season=active_sp, xp__gt=0)
                    .select_related("user")
                    .order_by("-xp", "user_id")[:10]
                )
                entries = [
                    {
                        "name": row.user.username or f"User {row.user.discord_id}",
                        "xp": row.xp,
                        "level": _lvl_for(row.xp),
                        "streak": row.user.daily_streak,
                    }
                    for row in top_rows
                ]

                my_row = UserStarPass.objects.filter(
                    season=active_sp, user__discord_id=interaction.user.id
                ).first()
                my_xp = my_row.xp if my_row else 0
                if my_xp > 0:
                    my_rank = (
                        UserStarPass.objects.filter(season=active_sp, xp__gt=my_xp).count() + 1
                    )
                else:
                    my_rank = None
                return "season", active_sp.name, entries, my_rank, my_xp, _lvl_for(my_xp)

            # All-Time XP
            top_users = list(
                DiscordUser.objects.filter(xp__gt=0).order_by("-xp", "discord_id")[:10]
            )
            entries = [
                {
                    "name": u.username or f"User {u.discord_id}",
                    "xp": u.xp,
                    "streak": u.daily_streak,
                    "best_streak": u.longest_daily_streak,
                }
                for u in top_users
            ]
            me = DiscordUser.objects.filter(discord_id=interaction.user.id).first()
            my_xp = me.xp if me else 0
            my_rank = (
                DiscordUser.objects.filter(xp__gt=my_xp).count() + 1
                if my_xp > 0
                else None
            )
            return "all_time", "All-Time", entries, my_rank, my_xp, None

        mode, title_tag, entries, my_rank, my_xp, my_lvl = await _fetch_xp_board()

        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        if mode == "season":
            embed = discord.Embed(
                title=f"✨ {title_tag} — Star Pass XP Leaderboard",
                description="Earn XP by completing `/objectives`, `/weekly`, and daily streaks!",
                color=discord.Color.gold(),
            )
            if not entries:
                embed.description += "\n\n*No seasonal XP earned yet. Be the first!*"
            else:
                lines = []
                for i, e in enumerate(entries, 1):
                    prefix = medals.get(i, f"**{i}.**")
                    streak_str = f" • 🔥 {e['streak']}d" if e["streak"] > 0 else ""
                    lines.append(
                        f"{prefix} **{e['name']}** — **{e['xp']:,} XP** (Lv.{e['level']}{streak_str})"
                    )
                embed.description += "\n\n" + "\n".join(lines)
            rank_txt = f"Your Rank: #{my_rank} • {my_xp:,} XP (Lv.{my_lvl})" if my_rank else "You haven't earned seasonal XP yet — run /objectives!"
            embed.set_footer(text=rank_txt)
        else:
            note = "*(No active Star Pass season — showing All-Time XP)*\n" if scope == "season" else ""
            embed = discord.Embed(
                title="✨ MatchDex All-Time XP Leaderboard",
                description=f"{note}Lifetime XP earned across Daily/Weekly Objectives and Daily Streaks.",
                color=discord.Color.purple(),
            )
            if not entries:
                embed.description += "\n\n*No XP earned yet. Complete `/objectives` to get on the board!*"
            else:
                lines = []
                for i, e in enumerate(entries, 1):
                    prefix = medals.get(i, f"**{i}.**")
                    streak_str = f" • 🔥 {e['streak']}d (Best: {e['best_streak']}d)" if e["best_streak"] > 0 else ""
                    lines.append(f"{prefix} **{e['name']}** — **{e['xp']:,} XP**{streak_str}")
                embed.description += "\n\n" + "\n".join(lines)
            rank_txt = f"Your All-Time Rank: #{my_rank} • {my_xp:,} XP" if my_rank else "You have 0 XP — run /objectives to start climbing!"
            embed.set_footer(text=rank_txt)

        await interaction.followup.send(embed=embed)


async def setup(bot):
    await bot.add_cog(LeaderboardCog(bot))
