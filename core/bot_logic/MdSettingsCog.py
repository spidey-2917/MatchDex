import io
import json

import discord
from asgiref.sync import sync_to_async
from discord import app_commands
from discord.ext import commands

from core.models import DiscordUser, Lineup, Trade, TradeItem, UserCard, CardTemplate, Referral, Season
from core.utils import player_autocomplete, CardListView, SkipPageModal, clear_card_from_lineups, to_base36, from_base36


class ConfirmDeleteView(discord.ui.View):
    def __init__(self, user_id):
        super().__init__(timeout=60)
        self.user_id = user_id

    @discord.ui.button(
        label="Permanently Delete My Data", style=discord.ButtonStyle.danger
    )
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        if interaction.user.id != self.user_id:
            return await interaction.response.send_message(
                "You cannot act on this.", ephemeral=True
            )

        user = await DiscordUser.objects.filter(discord_id=self.user_id).afirst()
        if not user:
            return await interaction.response.send_message(
                "You don't have an account registered.", ephemeral=True
            )

        from core.models import UserCard, Lineup, FavouriteCard
        # Delete related gameplay data while preserving DiscordUser cooldowns & PromoCodeRedemption history
        await UserCard.objects.filter(owner=user).adelete()
        await Lineup.objects.filter(owner=user).adelete()
        await FavouriteCard.objects.filter(owner=user).adelete()

        # Reset profile stats
        user.points = 0
        user.wins = 0
        user.losses = 0
        user.draws = 0
        user.cards_collected = 0
        await user.asave()

        # Turn off buttons
        for child in self.children:
            child.disabled = True

        await interaction.response.edit_message(
            content="✅ **Account Deleted.** All your cards, lineups, stats, and profile data have been permanently erased from the Matchdex database.",
            view=self,
        )
        self.stop()

class ConfirmGiftView(discord.ui.View):
    def __init__(self, sender_id, recipient, card):
        super().__init__(timeout=60)
        self.sender_id = sender_id
        self.recipient = recipient
        self.card = card
        self._processing = False

    @discord.ui.button(label="Confirm Gift", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.sender_id:
            return await interaction.response.send_message("Only the sender can confirm this.", ephemeral=True)
        if self._processing:
            return await interaction.response.send_message("Already processing…", ephemeral=True)
        self._processing = True

        from django.db import transaction
        from core.models import FavouriteCard

        @sync_to_async
        def atomic_gift():
            with transaction.atomic():
                uc = UserCard.objects.select_for_update().select_related("template").filter(id=self.card.id).first()
                if not uc or uc.owner_id != self.sender_id:
                    return None
                target_user, _ = DiscordUser.objects.get_or_create(
                    discord_id=self.recipient.id, defaults={"username": self.recipient.name}
                )
                sender_user = DiscordUser.objects.select_for_update().get(discord_id=self.sender_id)
                target_locked = DiscordUser.objects.select_for_update().get(discord_id=target_user.discord_id)
                uc.owner = target_locked
                uc.traded_by = sender_user
                uc.save(update_fields=["owner", "traded_by"])
                FavouriteCard.objects.filter(owner=sender_user, card=uc).delete()
                sender_user.cards_collected = max(0, sender_user.cards_collected - 1)
                target_locked.cards_collected += 1
                sender_user.save(update_fields=["cards_collected"])
                target_locked.save(update_fields=["cards_collected"])
                return uc

        transferred = await atomic_gift()
        if not transferred:
            self._processing = False
            return await interaction.response.send_message("You no longer own this card!", ephemeral=True)
        self.card = transferred

        await clear_card_from_lineups(self.card.id)

        for child in self.children:
            child.disabled = True
        
        await interaction.response.edit_message(
            content="🎁 Gift confirmed!",
            view=self
        )

        # Send a PUBLIC message so everyone can see the gift
        if interaction.channel and isinstance(interaction.channel, discord.abc.Messageable):
            await interaction.channel.send(
                f"🎁 **{interaction.user.mention}** gave **{self.card.template.display_name}** "
                f"(`#{self.card.card_id}`) to {self.recipient.mention}!"
            )
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.sender_id:
            return await interaction.response.send_message("Only the sender can cancel this.", ephemeral=True)
            
        await interaction.response.edit_message(content="❌ Gift cancelled.", view=None)
        self.stop()

class ReceiverApprovalView(discord.ui.View):
    def __init__(self, sender_id, recipient, card):
        super().__init__(timeout=60)
        self.sender_id = sender_id
        self.recipient = recipient
        self.card = card
        self._processing = False

    @discord.ui.button(label="Accept Gift", style=discord.ButtonStyle.success)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.recipient.id:
            return await interaction.response.send_message("Only the recipient can accept this.", ephemeral=True)
        if self._processing:
            return await interaction.response.send_message("Already processing…", ephemeral=True)
        self._processing = True

        from django.db import transaction
        from core.models import FavouriteCard

        @sync_to_async
        def atomic_accept():
            with transaction.atomic():
                uc = UserCard.objects.select_for_update().select_related("template").filter(id=self.card.id).first()
                if not uc or uc.owner_id != self.sender_id:
                    return None
                target_user, _ = DiscordUser.objects.get_or_create(
                    discord_id=self.recipient.id, defaults={"username": self.recipient.name}
                )
                sender_user = DiscordUser.objects.select_for_update().get(discord_id=self.sender_id)
                target_locked = DiscordUser.objects.select_for_update().get(discord_id=target_user.discord_id)
                uc.owner = target_locked
                uc.traded_by = sender_user
                uc.save(update_fields=["owner", "traded_by"])
                FavouriteCard.objects.filter(owner=sender_user, card=uc).delete()
                sender_user.cards_collected = max(0, sender_user.cards_collected - 1)
                target_locked.cards_collected += 1
                sender_user.save(update_fields=["cards_collected"])
                target_locked.save(update_fields=["cards_collected"])
                return uc

        transferred = await atomic_accept()
        if not transferred:
            self._processing = False
            return await interaction.response.send_message("The sender no longer owns this card!", ephemeral=True)
        self.card = transferred

        await clear_card_from_lineups(self.card.id)

        for child in self.children:
            child.disabled = True
        
        await interaction.response.edit_message(
            content=f"✅ {interaction.user.mention} accepted the gift!",
            view=self
        )

        if interaction.channel and isinstance(interaction.channel, discord.abc.Messageable):
            await interaction.channel.send(
                f"🎁 **<@{self.sender_id}>** gave **{self.card.template.display_name}** "
                f"(`#{self.card.card_id}`) to {self.recipient.mention}!"
            )
        self.stop()

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.recipient.id:
            return await interaction.response.send_message("Only the recipient can decline this.", ephemeral=True)
            
        await interaction.response.edit_message(content=f"❌ {interaction.user.mention} declined the gift.", view=None)
        self.stop()

class FriendRequestView(discord.ui.View):
    def __init__(self, requester, target):
        super().__init__(timeout=10)
        self.requester = requester
        self.target = target

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success)
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.target.id:
            return await interaction.response.send_message("Only the recipient can accept this.", ephemeral=True)

        user1, _ = await DiscordUser.objects.aget_or_create(discord_id=self.requester.id, defaults={"username": self.requester.name})
        user2, _ = await DiscordUser.objects.aget_or_create(discord_id=self.target.id, defaults={"username": self.target.name})
        
        await user1.friends.aadd(user2)

        for child in self.children:
            child.disabled = True
        
        await interaction.response.edit_message(
            content=f"✅ {self.target.mention} and {self.requester.mention} are now friends!",
            view=self
        )
        self.stop()

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger)
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.target.id:
            return await interaction.response.send_message("Only the recipient can decline this.", ephemeral=True)
            
        await interaction.response.edit_message(content=f"❌ {self.target.mention} declined the friend request.", view=None)
        self.stop()
def _format_card_details(user_card, template, interaction, sim_stats=None) -> str:
    """Shared formatter for /md show and SettingsCardSelect, including Out-of-Packs badge & Sim Career Stats."""
    unob_str = "\n🚫 **Status:** Out of Packs (Unobtainable — Tradeable)" if getattr(template, "is_unobtainable", False) else ""

    if not user_card:
        atk_str = f"ATK: {template.attack_stat}"
        if template.attack_boost_pct > 0:
            atk_str += f" (+{template.attack_boost_pct}%)"
        def_str = f"DEF: {template.defence_stat}"
        if template.defence_boost_pct > 0:
            def_str += f" (+{template.defence_boost_pct}%)"
        return (
            f"Player: **{template.display_name}**\n"
            f"Rarity: **{template.rarity}**{unob_str}\n\n"
            f"{atk_str}\n"
            f"{def_str}"
        )

    refractor = getattr(user_card, "refractor", "NONE")
    tier_boost = 0
    tier_str = ""
    ref_str = ""
    tier = getattr(user_card, "upgrade_tier", "NONE")
    if tier == "SILVER":
        tier_boost = 5
        tier_str = "\nUpgrade Tier: 🥈 Silver (+5% ATK & DEF)"
    elif tier == "GOLD":
        tier_boost = 10
        tier_str = "\nUpgrade Tier: 🥇 Gold (+10% ATK & DEF)"
    elif tier == "DIAMOND":
        tier_boost = 25
        tier_str = "\nUpgrade Tier: 💎 Diamond (+25% ATK & DEF)"

    if refractor != "NONE":
        ref_choices = dict(UserCard.REFRACTOR_CHOICES)
        ref_label = ref_choices.get(refractor, refractor)
        ref_str = f"\nRefractor Edition: ✨ **{ref_label}**"

    caught_str = f"Caught on {discord.utils.format_dt(user_card.caught_at, 'f')} ({discord.utils.format_dt(user_card.caught_at, 'R')})."

    traded_by_str = ""
    if user_card.traded_by:
        trader_name = user_card.traded_by.username or str(user_card.traded_by.discord_id)
        if interaction.guild:
            member = interaction.guild.get_member(user_card.traded_by.discord_id)
            if member:
                trader_name = member.display_name
        traded_by_str = f"\nTraded by: {trader_name}"

    atk_boost = getattr(template, "attack_boost_pct", 0) or 0
    def_boost = getattr(template, "defence_boost_pct", 0) or 0
    total_atk_pct = atk_boost + tier_boost
    total_def_pct = def_boost + tier_boost

    atk_val = template.attack_stat
    if total_atk_pct > 0:
        boosted_atk = int(atk_val * (1 + total_atk_pct / 100.0))
        atk_str = f"ATK: {atk_val} (+{total_atk_pct}% -> **{boosted_atk}**)"
    else:
        atk_str = f"ATK: {atk_val}"

    def_val = template.defence_stat
    if total_def_pct > 0:
        boosted_def = int(def_val * (1 + total_def_pct / 100.0))
        def_str = f"DEF: {def_val} (+{total_def_pct}% -> **{boosted_def}**)"
    else:
        def_str = f"DEF: {def_val}"

    sim_block = ""
    if sim_stats and sim_stats.matches_played > 0:
        gk_part = (
            f" | Saves: **{sim_stats.saves}** | CS: **{sim_stats.clean_sheets}**"
            if template.position == "GK"
            else ""
        )
        pen_part = ""
        if sim_stats.penalties_scored > 0 or sim_stats.penalties_saved > 0:
            pen_part = f"\n🎯 Shootouts: **{sim_stats.penalties_scored}** Pen G | **{sim_stats.penalties_saved}** Pen Saves"
        sim_block = (
            f"\n\n📊 **Sim Career Stats:**\n"
            f"Apps: **{sim_stats.matches_played}** ({sim_stats.wins}W-{sim_stats.draws}D-{sim_stats.losses}L) | "
            f"Avg Rating: **{sim_stats.avg_rating:.2f} ★** | MOTM: **{sim_stats.motm_awards}**\n"
            f"⚽ Goals: **{sim_stats.goals}** | 🅰️ Assists: **{sim_stats.assists}** | "
            f"Shots (OT): **{sim_stats.shots} ({sim_stats.shots_on_target})**{gk_part}"
            f"{pen_part}"
        )

    return (
        f"Player: **{template.display_name}** | #{user_card.card_id}\n"
        f"Rarity: **{template.rarity}**{ref_str}{tier_str}{unob_str}\n"
        f"{caught_str}{traded_by_str}\n\n"
        f"{atk_str}\n"
        f"{def_str}{sim_block}"
    )


class MdSettingsCog(commands.Cog, name="Settings"):
    def __init__(self, bot):
        self.bot = bot

    md_group = app_commands.Group(
        name="md", description="Master configuration and data management commands"
    )

    friend_group = app_commands.Group(
        name="friend", description="Manage your MatchDex friends", parent=md_group
    )

    @friend_group.command(name="add", description="Send a friend request to another user")
    async def friend_add(self, interaction: discord.Interaction, user: discord.Member):
        if user.id == interaction.user.id:
            return await interaction.response.send_message("You cannot add yourself as a friend!", ephemeral=True)
        if user.bot:
            return await interaction.response.send_message("You cannot add bots as friends!", ephemeral=True)

        requester, _ = await DiscordUser.objects.aget_or_create(discord_id=interaction.user.id, defaults={"username": interaction.user.name})
        target, _ = await DiscordUser.objects.aget_or_create(discord_id=user.id, defaults={"username": user.name})

        if await requester.friends.filter(discord_id=target.discord_id).aexists():
            return await interaction.response.send_message(f"You are already friends with {user.mention}!", ephemeral=True)

        view = FriendRequestView(interaction.user, user)
        await interaction.response.send_message(
            f"👋 {user.mention}, **{interaction.user.name}** wants to add you as a friend!\n*(You have 10 seconds to accept)*",
            view=view
        )

    @friend_group.command(name="remove", description="Remove a friend")
    async def friend_remove(self, interaction: discord.Interaction, user: discord.Member):
        requester, _ = await DiscordUser.objects.aget_or_create(discord_id=interaction.user.id, defaults={"username": interaction.user.name})
        target, _ = await DiscordUser.objects.aget_or_create(discord_id=user.id, defaults={"username": user.name})
        
        if not await requester.friends.filter(discord_id=target.discord_id).aexists():
            return await interaction.response.send_message(f"You are not friends with {user.mention}.", ephemeral=True)
            
        await requester.friends.aremove(target)
        await interaction.response.send_message(f"✅ Removed {user.mention} from your friends list.", ephemeral=True)

    @friend_group.command(name="list", description="List all your friends")
    async def friend_list(self, interaction: discord.Interaction):
        requester, _ = await DiscordUser.objects.aget_or_create(discord_id=interaction.user.id, defaults={"username": interaction.user.name})
        
        friends = []
        async for friend in requester.friends.all():
            friends.append(f"<@{friend.discord_id}>")
            
        if not friends:
            return await interaction.response.send_message("You don't have any friends yet! Use `/md friend add`.", ephemeral=True)
            
        embed = discord.Embed(title=f"👥 {interaction.user.name}'s Friends", color=discord.Color.blue())
        embed.description = "\n".join(friends)
        
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @md_group.command(
        name="delete",
        description="Permanently delete your profile and all your cards from the game",
    )
    async def delete(self, interaction: discord.Interaction):
        # We must ask for a strict confirmation
        view = ConfirmDeleteView(interaction.user.id)
        embed = discord.Embed(
            title="⚠️ IRREVERSIBLE ACTION ⚠️",
            description=(
                "You are about to **permanently delete** your Matchdex profile.\n\n"
                "- All of your collected cards will be destroyed.\n"
                "- Your stats (Coins, Wins, Losses) will be wiped.\n"
                "- Your active lineups will be erased.\n\n"
                "**This action cannot be undone. Are you absolutely sure?**"
            ),
            color=discord.Color.red(),
        )
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @md_group.command(
        name="export", description="Export a JSON file of all your user data"
    )
    async def export(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        user = await DiscordUser.objects.filter(discord_id=interaction.user.id).afirst()
        if not user:
            return await interaction.followup.send(
                "You do not have a registered account yet.", ephemeral=True
            )

        # Get cards
        cards = []
        async for c in UserCard.objects.filter(owner=user).select_related("template"):
            cards.append(
                {
                    "card_id": c.card_id,
                    "name": c.template.name,
                    "ovr": c.template.ovr,
                    "rarity": c.template.rarity,
                    "caught_at": c.caught_at.isoformat(),
                }
            )

        data = {
            "discord_id": user.discord_id,
            "username": user.username,
            "stats": {
                "points": user.points,
                "wins": user.wins,
                "losses": user.losses,
                "draws": user.draws,
                "cards_collected": user.cards_collected,
            },
            "inventory": cards,
        }

        file_bytes = io.BytesIO(json.dumps(data, indent=4).encode("utf-8"))
        file = discord.File(
            fp=file_bytes, filename=f"matchdex_export_{user.discord_id}.json"
        )
        await interaction.followup.send(
            "Here is your requested data export:", file=file, ephemeral=True
        )


    @md_group.command(
        name="show", description="Show detailed information about a player card"
    )
    @app_commands.autocomplete(identifier=player_autocomplete)
    @app_commands.describe(identifier="The MatchDex card you want to inspect")
    async def show(self, interaction: discord.Interaction, identifier: str):
        from core.utils import generate_card_image
        import asyncio

        await interaction.response.defer()

        from django.db.models import Q

        @sync_to_async
        def find_card():
            from core.models import UserCardSimStats
            # 1. Try finding by unique UserCard ID
            uc = (
                UserCard.objects.filter(card_id__iexact=identifier, owner__discord_id=interaction.user.id)
                .select_related("template", "owner", "traded_by")
                .first()
            )
            if not uc:
                uc = (
                    UserCard.objects.filter(owner__discord_id=interaction.user.id)
                    .filter(Q(template__name__iexact=identifier) | Q(template__name__icontains=identifier))
                    .select_related("template", "owner", "traded_by")
                    .first()
                )
            if not uc:
                return None, None, None
            sim_stats = UserCardSimStats.objects.filter(user_card=uc).first()
            return uc, uc.template, sim_stats

        user_card, template, sim_stats = await find_card()
        if not template:
            await interaction.followup.send(
                f"Could not find any card matching **{identifier}** in your inventory.",
                ephemeral=True,
            )
            return

        refractor = getattr(user_card, "refractor", "NONE") if user_card else "NONE"
        image_buffer = await asyncio.to_thread(generate_card_image, user_card or template, refractor)
        fname = f"card_{user_card.id if user_card else template.id}.png"
        file = discord.File(fp=image_buffer, filename=fname)

        content = _format_card_details(user_card, template, interaction, sim_stats=sim_stats)
        await interaction.followup.send(content=content, file=file)

    @md_group.command(
        name="list", description="Show a list of your cards with sorting and selection"
    )
    @app_commands.choices(
        sort_by=[
            app_commands.Choice(name="OVR (Highest)", value="ovr"),
            app_commands.Choice(name="Refractors Only", value="refractor"),
            app_commands.Choice(name="Rarity", value="rarity"),
            app_commands.Choice(name="Card Type", value="type"),
            app_commands.Choice(name="Catch Date (Newest)", value="date"),
        ]
    )
    async def list_cards(self, interaction: discord.Interaction, sort_by: str = "ovr", reverse: bool = False, user: str | None = None, event: str | None = None):
        target_db = None
        target_id = None
        target_name = None

        if user:
            if hasattr(user, 'id'):
                user_val = str(user.id)
            else:
                user_val = str(user)
            clean = user_val.strip("<@!> ")
            if clean.isdigit():
                user_id = int(clean)
                target_db = await DiscordUser.objects.filter(discord_id=user_id).afirst()
            if not target_db:
                target_db = await DiscordUser.objects.filter(username__istartswith=user).afirst()
            if not target_db:
                target_db = await DiscordUser.objects.filter(username__icontains=user).afirst()

            if not target_db:
                return await interaction.response.send_message(f"User '{user}' not found.", ephemeral=True)
            
            target_id = target_db.discord_id
            target_name = target_db.username or f"User #{target_id}"
        else:
            target_id = interaction.user.id
            target_name = interaction.user.display_name or interaction.user.name
            target_db, _ = await DiscordUser.objects.aget_or_create(
                discord_id=target_id,
                defaults={"username": target_name},
            )
            if not target_db.username or target_db.username != target_name:
                target_db.username = target_name
                await target_db.asave(update_fields=["username"])

        # Privacy check: if viewing someone else's inventory (defer ephemerally for admin bypass!)
        is_private_admin_view = False
        if target_id != interaction.user.id and target_db.is_inventory_private:
            is_requester_admin = await self.bot.is_admin(interaction.user)
            if not is_requester_admin:
                return await interaction.response.send_message(
                    f"🔒 **{target_name}**'s inventory is set to private.", ephemeral=True
                )
            is_private_admin_view = True

        await interaction.response.defer(ephemeral=is_private_admin_view)

        # Initialize the view which handles fetching and pagination
        view = SettingsCardListView(
            target_db, sort_by, self.bot, reverse,
            ephemeral=is_private_admin_view, requester_id=interaction.user.id, event=event
        )
        await view.update_view(interaction)

    @app_commands.command(
        name="cards", description="Show a list of your cards with sorting, upgrade tiers, and refractors"
    )
    @app_commands.choices(
        sort_by=[
            app_commands.Choice(name="OVR (Highest)", value="ovr"),
            app_commands.Choice(name="Refractors Only", value="refractor"),
            app_commands.Choice(name="Rarity", value="rarity"),
            app_commands.Choice(name="Card Type", value="type"),
            app_commands.Choice(name="Catch Date (Newest)", value="date"),
        ]
    )
    async def cards_cmd(
        self,
        interaction: discord.Interaction,
        sort_by: str = "ovr",
        reverse: bool = False,
        user: str | None = None,
        event: str | None = None,
    ):
        await self.list_cards(interaction, sort_by=sort_by, reverse=reverse, user=user, event=event)

    @app_commands.command(
        name="inventory", description="Show your card inventory with sorting, upgrade tiers, and refractors"
    )
    @app_commands.choices(
        sort_by=[
            app_commands.Choice(name="OVR (Highest)", value="ovr"),
            app_commands.Choice(name="Refractors Only", value="refractor"),
            app_commands.Choice(name="Rarity", value="rarity"),
            app_commands.Choice(name="Card Type", value="type"),
            app_commands.Choice(name="Catch Date (Newest)", value="date"),
        ]
    )
    async def inventory_cmd(
        self,
        interaction: discord.Interaction,
        sort_by: str = "ovr",
        reverse: bool = False,
        user: str | None = None,
        event: str | None = None,
    ):
        await self.list_cards(interaction, sort_by=sort_by, reverse=reverse, user=user, event=event)

    @md_group.command(
        name="give", description="Gift a player card to another user"
    )
    @app_commands.autocomplete(identifier=player_autocomplete)
    @app_commands.describe(
        user="The user you want to give the card to",
        identifier="The MatchDex card you want to give"
    )
    async def give(self, interaction: discord.Interaction, user: discord.Member, identifier: str):
        if user.id == interaction.user.id:
            return await interaction.response.send_message("You cannot give a card to yourself!", ephemeral=True)
        if user.bot:
            return await interaction.response.send_message("You cannot give cards to bots!", ephemeral=True)

        # Find the card
        card = await UserCard.objects.filter(
            card_id__iexact=identifier,
            owner__discord_id=interaction.user.id
        ).select_related("template").afirst()

        if not card:
            return await interaction.response.send_message(
                f"You don't own a card with ID **#{identifier}**.", ephemeral=True
            )

        sender_user, _ = await DiscordUser.objects.aget_or_create(discord_id=interaction.user.id, defaults={"username": interaction.user.name})
        target_user, _ = await DiscordUser.objects.aget_or_create(discord_id=user.id, defaults={"username": user.name})
        
        policy = target_user.donation_policy
        is_friend = await sender_user.friends.filter(discord_id=target_user.discord_id).aexists()
        
        needs_approval = False
        if policy == "PRIVATE":
            needs_approval = True
        elif policy == "FRIENDS" and not is_friend:
            needs_approval = True
            
        if needs_approval:
            view = ReceiverApprovalView(interaction.user.id, user, card)
            await interaction.response.send_message(
                f"🤝 {user.mention}, **{interaction.user.name}** wants to gift you **{card.template.display_name}** (#{card.card_id}). Do you want to receive it?\n*(You have 60 seconds to accept)*",
                view=view,
                ephemeral=False
            )
        else:
            view = ConfirmGiftView(interaction.user.id, user, card)
            await interaction.response.send_message(
                f"🤝 Are you sure you want to give your **{card.template.display_name}** (#{card.card_id}) to {user.mention}?\n"
                "*This action is irreversible!*",
                view=view,
                ephemeral=True
            )

    @md_group.command(name="donation_policy", description="Set who can send you gifts (Open, Friends Only, Private)")
    @app_commands.choices(policy=[
        app_commands.Choice(name="Open (Anyone)", value="OPEN"),
        app_commands.Choice(name="Friends Only", value="FRIENDS"),
        app_commands.Choice(name="Private (Require Approval)", value="PRIVATE"),
    ])
    async def donation_policy(self, interaction: discord.Interaction, policy: str):
        user, _ = await DiscordUser.objects.aget_or_create(discord_id=interaction.user.id, defaults={"username": interaction.user.name})
        user.donation_policy = policy
        await user.asave()
        
        policy_names = {"OPEN": "Open", "FRIENDS": "Friends Only", "PRIVATE": "Private"}
        await interaction.response.send_message(f"✅ Your donation policy has been set to **{policy_names[policy]}**.", ephemeral=True)

    @md_group.command(
        name="privacy", description="Toggle your inventory privacy (hide your collection from others)"
    )
    async def privacy(self, interaction: discord.Interaction):
        db_user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id,
            defaults={"username": interaction.user.name},
        )
        # Toggle
        db_user.is_inventory_private = not db_user.is_inventory_private
        await db_user.asave()

        if db_user.is_inventory_private:
            await interaction.response.send_message(
                "🔒 Your inventory is now **private**. Other users cannot view your card list.\n"
                "*(Bot administrators can still view your inventory.)*",
                ephemeral=True
            )
        else:
            await interaction.response.send_message(
                "🔓 Your inventory is now **public**. Anyone can view your card list.",
                ephemeral=True
            )

    @md_group.command(
        name="dms",
        description="Turn MatchDex bot DM notifications On or Off (On by default)",
    )
    @app_commands.describe(status="Choose On or Off (leave blank to toggle)")
    @app_commands.choices(
        status=[
            app_commands.Choice(name="🔔 On (Receive Bot DMs)", value="on"),
            app_commands.Choice(name="🔕 Off (Mute Bot DMs)", value="off"),
        ]
    )
    async def dms(self, interaction: discord.Interaction, status: str | None = None):
        db_user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id,
            defaults={"username": interaction.user.name},
        )
        if status == "on":
            db_user.dms_enabled = True
        elif status == "off":
            db_user.dms_enabled = False
        else:
            db_user.dms_enabled = not db_user.dms_enabled
        await db_user.asave(update_fields=["dms_enabled"])

        if db_user.dms_enabled:
            await interaction.response.send_message(
                "🔔 Bot DMs are now **ON**. You will receive DM notifications for ELO milestones, referrals, and announcements.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                "🔕 Bot DMs are now **OFF**. MatchDex will no longer send you automated DM notifications.\n"
                "*(You will still receive all rewards automatically in-game!)*",
                ephemeral=True,
            )

    @md_group.command(name="invite", description="View your referral invite code and milestones")
    async def invite(self, interaction: discord.Interaction):
        user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id,
            defaults={"username": interaction.user.name}
        )
        invite_code = to_base36(user.discord_id)
        
        # Count stats
        completed = await Referral.objects.filter(inviter=user, status="COMPLETED").acount()
        pending = await Referral.objects.filter(inviter=user, status="PENDING").acount()
        
        embed = discord.Embed(
            title="🤝 MatchDex Referral Program",
            description=(
                f"Share your invite code with new players to earn rewards!\n"
                f"**Your Invite Code**: `{invite_code}`\n\n"
                f"To use it, the new player must run `/md redeem code:{invite_code}`."
            ),
            color=discord.Color.green()
        )
        embed.add_field(name="Your Stats", value=f"✅ Completed: **{completed}**\n⏳ Pending: **{pending}**\n*(Pending invites complete when the new user opens 25 packs)*", inline=False)
        
        from core.models import ReferralMilestone
        milestones = [
            m async for m in ReferralMilestone.objects.filter(is_active=True).order_by("required_invites")
        ]
        if milestones:
            ms_lines = []
            for m in milestones:
                inv_word = "Invite" if m.required_invites == 1 else "Invites"
                auto_tag = " *(auto-granted)*" if m.reward_type != "INFO_ONLY" else ""
                ms_lines.append(f"**{m.required_invites} {inv_word}**: {m.reward_label}{auto_tag}")
            ms_value = "\n".join(ms_lines)
        else:
            ms_value = "*No referral milestones configured yet.*"

        embed.add_field(name="Milestone Rewards", value=ms_value, inline=False)

        await interaction.response.send_message(embed=embed)

    @md_group.command(name="redeem", description="Redeem an invite code from the person who invited you")
    async def redeem(self, interaction: discord.Interaction, code: str):
        # Decode the base36 code
        try:
            inviter_id = from_base36(code)
        except ValueError:
            await interaction.response.send_message("❌ Invalid invite code format.", ephemeral=True)
            return

        if inviter_id == interaction.user.id:
            await interaction.response.send_message("❌ You cannot redeem your own invite code.", ephemeral=True)
            return

        # Check if the user already redeemed a code
        user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id,
            defaults={"username": interaction.user.name}
        )

        existing_referral = await Referral.objects.filter(invited_user=user).afirst()
        if existing_referral:
            await interaction.response.send_message("❌ You have already redeemed an invite code.", ephemeral=True)
            return
            
        # Check if inviter exists
        inviter = await DiscordUser.objects.filter(discord_id=inviter_id).afirst()
        if not inviter:
            await interaction.response.send_message("❌ The invite code belongs to a user that doesn't exist.", ephemeral=True)
            return

        # Check if they are eligible to redeem (must be relatively new)
        if user.total_packs_opened >= 25:
            await interaction.response.send_message("❌ You are no longer considered a new player (opened >= 25 packs) and cannot redeem an invite code.", ephemeral=True)
            return

        # Get active season
        active_season = await Season.objects.filter(is_active=True).afirst()

        # Create the referral
        await Referral.objects.acreate(
            inviter=inviter,
            invited_user=user,
            status="PENDING",
            season=active_season
        )

        await interaction.response.send_message(f"✅ Successfully linked to **{inviter.username}**! Once you open 25 packs, the referral will be complete.")

    @md_group.command(name="scouts", description="View the top recruiters leaderboard")
    async def scouts(self, interaction: discord.Interaction):
        active_season = await Season.objects.filter(is_active=True).afirst()
        season_filter = {"season": active_season} if active_season else {}

        # We need to group by inviter and count completed
        from django.db.models import Count, Q
        top_scouts = []
        async for r in Referral.objects.filter(status="COMPLETED", **season_filter).values('inviter__username').annotate(total=Count('id')).order_by('-total')[:10]:
            top_scouts.append(r)

        season_name = active_season.name if active_season else "All Time"
        embed = discord.Embed(
            title=f"🏆 Top Scouts Leaderboard ({season_name})",
            color=discord.Color.gold()
        )

        if not top_scouts:
            embed.description = "No completed referrals yet. Be the first!"
        else:
            board = ""
            for i, scout in enumerate(top_scouts, 1):
                board += f"**{i}.** {scout['inviter__username']} - {scout['total']} invites\n"
            embed.description = board

        await interaction.response.send_message(embed=embed)


class SettingsCardSelect(discord.ui.Select):
    def __init__(self, cards):
        options = []
        for c in cards:
            badges = []
            if getattr(c, "upgrade_tier", "NONE") != "NONE":
                badges.append(c.upgrade_tier)
            if getattr(c, "refractor", "NONE") != "NONE":
                badges.append(f"✨{c.refractor}")
            if getattr(c.template, "is_unobtainable", False):
                badges.append("🚫UNOB")
            badge_str = f" [{' | '.join(badges)}]" if badges else ""
            ref_note = f" | ✨{c.refractor} Refractor" if getattr(c, "refractor", "NONE") != "NONE" else ""
            options.append(
                discord.SelectOption(
                    label=f"{c.template.display_name} ({c.template.ovr}){badge_str}"[:100],
                    description=f"#{c.card_id} | {c.template.rarity}{ref_note}"[:100],
                    value=c.card_id,
                )
            )
        super().__init__(placeholder="Select a card to view...", options=options)

    async def callback(self, interaction: discord.Interaction):
        from core.models import UserCard, UserCardSimStats
        from core.utils import generate_card_image
        import asyncio

        await interaction.response.defer()

        card_id = self.values[0]

        @sync_to_async
        def _fetch():
            c = (
                UserCard.objects.filter(card_id=card_id)
                .select_related("template", "owner", "traded_by")
                .first()
            )
            if not c:
                return None, None
            st = UserCardSimStats.objects.filter(user_card=c).first()
            return c, st

        card, sim_stats = await _fetch()
        if not card:
            return await interaction.followup.send("Card not found.", ephemeral=True)

        refractor = getattr(card, "refractor", "NONE")
        image_buffer = await asyncio.to_thread(generate_card_image, card, refractor)
        file = discord.File(fp=image_buffer, filename=f"card_{card.id}.png")

        content = _format_card_details(card, card.template, interaction, sim_stats=sim_stats)
        await interaction.followup.send(content=content, file=file)


class SettingsCardListView(CardListView):
    def add_selection_menu(self, cards):
        if cards:
            select = SettingsCardSelect(cards)
            select.row = 2
            self.add_item(select)


async def setup(bot):
    await bot.add_cog(MdSettingsCog(bot))
