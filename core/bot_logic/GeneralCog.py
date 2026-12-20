import asyncio
import io
import json
import logging
import os
import urllib.request

import discord
from asgiref.sync import sync_to_async
from discord import app_commands
from discord.ext import commands, tasks

from core.models import CardTemplate, DiscordUser, FavouriteCard, UserCard
from core.utils import generate_card_image, player_autocomplete

log = logging.getLogger("matchdex.general")


class GeneralCog(commands.Cog, name="General"):
    def __init__(self, bot):
        self.bot = bot
        if os.environ.get("TOPGG_API_TOKEN", "").strip():
            self.post_topgg_stats.start()

    def cog_unload(self):
        if self.post_topgg_stats.is_running():
            self.post_topgg_stats.cancel()

    @tasks.loop(minutes=30)
    async def post_topgg_stats(self):
        """Posts bot guild count to Top.gg every 30 minutes when TOPGG_API_TOKEN is configured."""
        token = os.environ.get("TOPGG_API_TOKEN", "").strip()
        if not token or not self.bot.user:
            return
        bot_id = self.bot.user.id
        server_count = len(self.bot.guilds)

        def _post():
            req = urllib.request.Request(
                url=f"https://top.gg/api/bots/{bot_id}/stats",
                data=json.dumps({"server_count": server_count}).encode("utf-8"),
                headers={
                    "Authorization": token,
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status

        try:
            status = await asyncio.to_thread(_post)
            log.info(f"Posted server_count={server_count} to Top.gg (HTTP {status}).")
        except Exception as exc:
            log.warning(f"Failed to post stats to Top.gg: {exc}")

    @post_topgg_stats.before_loop
    async def before_post_topgg_stats(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name="stats", description="Show your basic stats, XP, and daily streak")
    async def stats(self, interaction: discord.Interaction):
        user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id,
            defaults={"username": interaction.user.name},
        )

        @sync_to_async
        def _extra():
            from core.models import StarPassSeason, StarPassTier, UserStarPass
            season = StarPassSeason.objects.filter(is_active=True).order_by("-start_date").first()
            if not season:
                return None
            usp = UserStarPass.objects.filter(user=user, season=season).first()
            s_xp = usp.xp if usp else 0
            top_tier = (
                StarPassTier.objects.filter(season=season, required_xp__lte=s_xp)
                .order_by("-level")
                .first()
            )
            lvl = top_tier.level if top_tier else 0
            return season.name, lvl, s_xp

        pass_info = await _extra()

        embed = discord.Embed(
            title=f"Stats for {interaction.user.name}",
            color=discord.Color.orange(),
        )
        embed.add_field(name="Points", value=f"{user.points:,}")
        embed.add_field(
            name="Wins / Losses / Draws",
            value=f"{user.wins} / {user.losses} / {user.draws}",
        )
        embed.add_field(name="Cards Caught", value=f"{user.cards_collected:,}")
        embed.add_field(name="✨ Total XP", value=f"{user.xp:,} XP")
        embed.add_field(
            name="🔥 Daily Streak",
            value=f"**{user.daily_streak}** days (Best: {user.longest_daily_streak})",
        )
        if pass_info:
            s_name, lvl, s_xp = pass_info
            embed.add_field(
                name=f"⭐ {s_name}",
                value=f"Level **{lvl}** ({s_xp:,} XP)",
            )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="collection", description="Show your card, logo, and manager collection summary")
    async def collection(self, interaction: discord.Interaction, user: discord.Member | None = None):
        target_user = user or interaction.user
        is_private_admin_view = False
        if target_user.id == interaction.user.id:
            db_user, _ = await DiscordUser.objects.aget_or_create(
                discord_id=target_user.id,
                defaults={"username": target_user.name},
            )
        else:
            db_user = await DiscordUser.objects.filter(discord_id=target_user.id).afirst()
            if not db_user:
                return await interaction.response.send_message(
                    f"📦 **{target_user.display_name}** doesn't have a collection yet.",
                    ephemeral=True,
                )
            if db_user.is_inventory_private:
                is_requester_admin = await self.bot.is_admin(interaction.user)
                if not is_requester_admin:
                    return await interaction.response.send_message(
                        f"🔒 **{target_user.display_name}**'s inventory is set to private.", ephemeral=True
                    )
                is_private_admin_view = True

        await interaction.response.defer(ephemeral=is_private_admin_view)

        from core.models import TradeItem, UserCard, UserOwnedLogo, UserOwnedManager
        from django.db.models import Count

        @sync_to_async
        def get_stats():
            total = UserCard.objects.filter(owner=db_user).count()
            
            received = UserCard.objects.filter(
                owner=db_user,
                id__in=TradeItem.objects.filter(receiver=db_user).values('card_id')
            ).count()
            
            caught = total - received
            
            event_qs = UserCard.objects.filter(owner=db_user).exclude(template__event_name="Base")
            total_specials = event_qs.count()
            
            event_breakdown = list(
                event_qs.values('template__event_name')
                .annotate(count=Count('id'))
                .order_by('-count')
            )

            logos_total = UserOwnedLogo.objects.filter(user=db_user).count()
            logos_unique = UserOwnedLogo.objects.filter(user=db_user).values("logo_id").distinct().count()
            mgrs_total = UserOwnedManager.objects.filter(user=db_user).count()
            mgrs_unique = UserOwnedManager.objects.filter(user=db_user).values("manager_id").distinct().count()
            
            return total, caught, received, total_specials, event_breakdown, (logos_total, logos_unique), (mgrs_total, mgrs_unique)

        total, caught, received, total_specials, event_breakdown, logo_stats, mgr_stats = await get_stats()

        embed = discord.Embed(
            title=f"{target_user.display_name}'s Collection",
            color=discord.Color.blue()
        )
        
        embed.add_field(
            name="Total Collection",
            value=f"**Total Cards:** {total:,} ({caught:,} caught, {received:,} received from trade)\n"
                  f"**Total Events:** {total_specials:,}\n"
                  f"🛡️ **Club Crests (Logos):** {logo_stats[0]:,} ({logo_stats[1]:,} unique) • Use `/logos`\n"
                  f"👔 **Managers:** {mgr_stats[0]:,} ({mgr_stats[1]:,} unique) • Use `/managers`",
            inline=False
        )

        if event_breakdown:
            event_text = ""
            import json
            import os
            from core.settings import settings

            emoji_map = {
                "Shiny": "✨",
                "Christmas": "🎄",
                "Christmas_white": "❄️",
                "Ramadan_white": "☪️",
                "Diwali_white": "🕯️",
                "Halloween_white": "🦇",
                "Halloween": "🎃",
                "Eid_white": "🌙",
                "Icon": "🏆",
                "TOTY": "⭐",
                "TOTS": "🔥",
                "UCL": "⚽",
            }
            try:
                json_path = os.path.join(settings.BASE_DIR, "core", "event_emojis.json")
                if os.path.exists(json_path):
                    with open(json_path, "r", encoding="utf-8") as f:
                        custom_map = json.load(f)
                        if isinstance(custom_map, dict):
                            emoji_map.update(custom_map)
            except Exception:
                pass
            
            for item in event_breakdown:
                name = item['template__event_name']
                count = item['count']
                emoji = emoji_map.get(name, "🔹")
                # Fallback for names containing the key
                if emoji == "🔹":
                    for key, val in emoji_map.items():
                        if key.lower() in name.lower():
                            emoji = val
                            break
                
                event_text += f"{emoji} {name}: {count:,}\n"
            
            embed.add_field(name="Events:", value=event_text or "None", inline=False)
        else:
            embed.add_field(name="Events:", value="No event cards collected yet.", inline=False)

        await interaction.followup.send(embed=embed)

    @app_commands.command(
        name="last", description="Show your most recently caught card"
    )
    async def last(self, interaction: discord.Interaction):
        user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id,
            defaults={"username": interaction.user.name},
        )

        @sync_to_async
        def get_last_card():
            return (
                UserCard.objects.filter(owner=user)
                .select_related("template")
                .order_by("-caught_at")
                .first()
            )

        card = await get_last_card()
        if not card:
            await interaction.response.send_message(
                "You haven't caught any cards yet!", ephemeral=True
            )
            return

        await interaction.response.defer()

        image_buffer = await asyncio.to_thread(generate_card_image, card, card.refractor)
        fname = f"card_{card.id}.png"
        file = discord.File(fp=image_buffer, filename=fname)

        embed = discord.Embed(
            title=f"Last Caught: {card.template.name}",
            color=discord.Color.purple(),
        )
        embed.add_field(name="Position", value=card.template.position, inline=True)
        embed.add_field(name="OVR", value=str(card.template.ovr), inline=True)
        embed.add_field(name="Rarity", value=card.template.rarity, inline=True)
        if card.refractor and card.refractor != "NONE":
            ref_label = dict(UserCard.REFRACTOR_CHOICES).get(card.refractor, card.refractor)
            embed.add_field(name="Refractor", value=f"✨ {ref_label}", inline=True)
        if card.upgrade_tier and card.upgrade_tier != "NONE":
            embed.add_field(name="Upgrade Tier", value=card.upgrade_tier, inline=True)
        embed.add_field(name="Card ID", value=card.card_id, inline=True)
        embed.add_field(
            name="Caught At",
            value=card.caught_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
            inline=True,
        )
        embed.set_image(url=f"attachment://{fname}")

        await interaction.followup.send(file=file, embed=embed)

    @app_commands.command(name="vote", description="Vote for MatchDex on Top.gg and receive rewards")
    async def vote(self, interaction: discord.Interaction):
        bot_id = self.bot.user.id if self.bot.user else 1344605994326523934
        vote_url = f"https://top.gg/bot/{bot_id}/vote"

        embed = discord.Embed(
            title="🗳️ Vote for MatchDex on Top.gg!",
            description=(
                "Support the bot by voting on Top.gg and earn exclusive rewards!\n\n"
                "**🎁 Voting Rewards:**\n"
                "• **1x Free Base Pack** (or 2x on Top.gg Weekends!)\n"
                "• **250 Bonus Points**\n"
                "• Multiplier boost on streak votes!\n\n"
                f"[👉 **Click here to vote on Top.gg**]({vote_url})"
            ),
            color=discord.Color.gold(),
        )
        embed.set_footer(text="You can vote once every 12 hours.")

        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Vote on Top.gg", url=vote_url, style=discord.ButtonStyle.link, emoji="🗳️"))
        await interaction.response.send_message(embed=embed, view=view)

    @app_commands.command(name="tutorial", description="Learn how MatchDex works and receive your Starter Pack of 11 cards!")
    async def tutorial(self, interaction: discord.Interaction):
        await interaction.response.defer()

        from core.models import CardTemplate, Lineup, UserCard
        user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id,
            defaults={"username": interaction.user.name},
        )

        starter_pack_granted = False
        starter_cards = []

        if not user.has_completed_tutorial:
            @sync_to_async
            def grant_starter_pack():
                from django.db import transaction
                from django.db.models import Q
                with transaction.atomic():
                    locked_user = DiscordUser.objects.select_for_update().get(discord_id=user.discord_id)
                    if locked_user.has_completed_tutorial:
                        return None
                    # Pick 11 cards: 1 GK, 4 DEF, 3 MID, 3 ATT (Base, non-premium, obtainable, starter OVR <= 86)
                    base_pool = CardTemplate.objects.filter(
                        card_type="BASE", is_unobtainable=False
                    ).exclude(Q(rarity__iexact="Premium") | (Q(premium_type__isnull=False) & ~Q(premium_type="")))
                    ucl_pool = base_pool.filter(event_name__icontains="UCL")
                    pool = ucl_pool if ucl_pool.exists() else base_pool

                    gk_qs = list(pool.filter(position="GK", ovr__lte=86).order_by("?")[:1])
                    if not gk_qs:
                        gk_qs = list(pool.filter(position="GK").order_by("?")[:1])

                    def_qs = list(pool.filter(position__in=["CB", "LB", "RB", "LWB", "RWB"], ovr__lte=86).order_by("?")[:4])
                    if len(def_qs) < 4:
                        def_qs = list(pool.filter(position__in=["CB", "LB", "RB", "LWB", "RWB"]).order_by("?")[:4])

                    mid_qs = list(pool.filter(position__in=["CM", "CDM", "CAM", "LM", "RM"], ovr__lte=86).order_by("?")[:3])
                    if len(mid_qs) < 3:
                        mid_qs = list(pool.filter(position__in=["CM", "CDM", "CAM", "LM", "RM"]).order_by("?")[:3])

                    att_qs = list(pool.filter(position__in=["ST", "CF", "RW", "LW"], ovr__lte=86).order_by("?")[:3])
                    if len(att_qs) < 3:
                        att_qs = list(pool.filter(position__in=["ST", "CF", "RW", "LW"]).order_by("?")[:3])

                    selected = gk_qs + def_qs + mid_qs + att_qs
                    if len(selected) < 11:
                        existing_ids = [t.id for t in selected]
                        needed = 11 - len(selected)
                        fillers = list(pool.exclude(id__in=existing_ids).order_by("?")[:needed])
                        selected.extend(fillers)

                    created_cards = []
                    for tmpl in selected:
                        uc = UserCard.objects.create(owner=locked_user, template=tmpl)
                        created_cards.append(uc)

                    locked_user.cards_collected += len(created_cards)
                    locked_user.has_completed_tutorial = True
                    locked_user.save(update_fields=["cards_collected", "has_completed_tutorial"])

                    if created_cards and not Lineup.objects.filter(owner=locked_user).exists():
                        Lineup.objects.create(
                            owner=locked_user,
                            name="Main Squad",
                            is_active=True,
                            formation="433",
                            tactic="balanced",
                            gk=created_cards[0] if len(created_cards) > 0 else None,
                            df1=created_cards[1] if len(created_cards) > 1 else None,
                            df2=created_cards[2] if len(created_cards) > 2 else None,
                            df3=created_cards[3] if len(created_cards) > 3 else None,
                            df4=created_cards[4] if len(created_cards) > 4 else None,
                            md1=created_cards[5] if len(created_cards) > 5 else None,
                            md2=created_cards[6] if len(created_cards) > 6 else None,
                            md3=created_cards[7] if len(created_cards) > 7 else None,
                            at1=created_cards[8] if len(created_cards) > 8 else None,
                            at2=created_cards[9] if len(created_cards) > 9 else None,
                            at3=created_cards[10] if len(created_cards) > 10 else None,
                        )
                    return created_cards

            res_cards = await grant_starter_pack()
            if res_cards is not None:
                starter_cards = res_cards
                starter_pack_granted = True

        embed = discord.Embed(
            title="📖 Welcome to MatchDex — Beginner's Guide",
            description=(
                "**MatchDex** is a football card collecting and simulation bot where you build your dream club, "
                "compete in tactical simulations, sign world-class managers, and collect rare refractors!\n\n"
                "**Core Gameplay Commands:**\n"
                "• `📦 /drop` — Drop a random card, manager, or logo (1h cooldown)\n"
                "• `⚔️ /match_sim <opponent>` — Play simulated matches with tactics, stats & optional penalties\n"
                "• `📊 /sim_stats` — View your players' simulated career goals, assists, saves & MOTMs\n"
                "• `📋 /team_view` — View your active squad, formation, and manager synergy\n"
                "• `👔 /managers` & `/manager equip` — Browse, filter & equip tactical coaches\n"
                "• `🛡️ /logos` & `/logo equip` — Browse, filter & equip club crests for rating boosts\n"
                "• `⚡ /dupes & /upgrade` — Burn duplicate cards for Silver (+5%), Gold (+10%), & Diamond (+25%) boosts\n"
                "• `🎯 /objectives, /weekly & /starpass` — Earn XP, build daily streaks & climb Star Pass tiers\n"
                "• `🏆 /leaderboard xp` — Compete on the XP leaderboard\n"
                "• `❤️ /favorite` — View and showcase your top 10 favorite cards\n"
                "• `🗳️ /vote` — Vote on Top.gg every 12h for bonus packs and points"
            ),
            color=discord.Color.green(),
        )

        if starter_pack_granted and starter_cards:
            roster_lines = []
            for c in starter_cards:
                roster_lines.append(f"• **{c.template.name}** ({c.template.ovr} OVR | {c.template.position})")
            embed.add_field(
                name="🎁 Starter Pack Granted! (11 Starting Cards)",
                value="\n".join(roster_lines) + "\n\n✅ *These 11 players have been automatically slotted into your starting lineup! Check them out with `/team_view`.*",
                inline=False
            )
        else:
            embed.set_footer(text="ℹ️ You have already claimed your starter pack. Keep playing with /drop and /quick_sim!")

        await interaction.followup.send(embed=embed)


async def setup(bot):
    await bot.add_cog(GeneralCog(bot))
