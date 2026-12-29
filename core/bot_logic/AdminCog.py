import asyncio
import logging

import discord
from asgiref.sync import sync_to_async
from discord import app_commands
from discord.ext import commands

from core.bot_logic.SpawningCog import CatchView
from core.models import (
    Blacklist,
    CardTemplate,
    CommandLog,
    DiscordUser,
    ServerSettings,
    UserCard,
    SimSeason,
    SimSeasonPlayer,
)
from core.settings import settings
from core.utils import generate_card_image, player_autocomplete, template_autocomplete

log = logging.getLogger("matchdex.admin")


class AdminCog(commands.Cog, name="Admin"):
    """
    Bot owner / admin command group.

    All commands live under /admin and its subgroups.
    The tree is only synced to guilds listed in config.yml → admin.guild-ids,
    so these commands are invisible everywhere else.
    """

    def __init__(self, bot):
        self.bot = bot

    # ── Hierarchy: /admin ────────────────────────────────────
    admin_group = app_commands.Group(
        name="admin",
        description="Owner and admin commands",
        default_permissions=discord.Permissions(administrator=True),
        guild_only=True,
    )
    spawn_group = app_commands.Group(
        name="spawn", description="Card spawning tools", parent=admin_group
    )
    md_group = app_commands.Group(
        name="md", description="Matchdex core admin commands", parent=admin_group
    )
    info_group = app_commands.Group(
        name="info", description="View info for users and guilds", parent=admin_group
    )
    bl_group = app_commands.Group(
        name="blacklist", description="Manage user blacklist", parent=admin_group
    )
    blg_group = app_commands.Group(
        name="blacklist-guild", description="Manage guild blacklist", parent=admin_group
    )
    logs_group = app_commands.Group(
        name="logs", description="Manage logging channels", parent=admin_group
    )
    history_group = app_commands.Group(
        name="history", description="View command/card history", parent=admin_group
    )
    season_group = app_commands.Group(
        name="season", description="Manage Quick Sim seasons", parent=admin_group
    )
    starpass_group = app_commands.Group(
        name="starpass", description="Manage FC Star Pass seasons & XP", parent=admin_group
    )
    server_group = app_commands.Group(
        name="server", description="Manage admin servers", parent=admin_group
    )
    packs_group = app_commands.Group(
        name="packs", description="Manage user packs", parent=admin_group
    )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Cog-level guard: protects EVERY /admin command and nested subgroup automatically."""
        return await self.check_admin(interaction)

    async def check_admin(self, interaction: discord.Interaction) -> bool:
        if not await self.bot.is_admin(interaction.user):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ Only authorized bot admins can use this command.", ephemeral=True
                )
            return False
        return True

    async def check_root_owner(self, interaction: discord.Interaction) -> bool:
        """Tier 0 guard: only Discord App Owner or .env ADMIN_IDS."""
        if not await self.bot.is_root_owner(interaction.user):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "🔒 Only Root Bot Owners (`.env ADMIN_IDS` / App Owner) can use this command.",
                    ephemeral=True,
                )
            return False
        return True

    async def admin_template_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not await self.bot.is_admin(interaction.user):
            return []
        return await template_autocomplete(interaction, current)

    # ══════════════════════════════════════════════════════════
    #  /admin spawn — replaces legacy /admin_spawn + /admin_spawn_card
    # ══════════════════════════════════════════════════════════

    async def event_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Autocomplete for unique event names from CardTemplate."""
        if not await self.bot.is_admin(interaction.user):
            return []
        @sync_to_async
        def get_events():
            qs = CardTemplate.objects.values_list("event_name", flat=True).distinct()
            if current:
                qs = qs.filter(event_name__icontains=current)
            return list(qs[:25])
        
        events = await get_events()
        return [
            app_commands.Choice(name=e, value=e)
            for e in events if e
        ]

    @spawn_group.command(
        name="random", description="Spawn catchable cards in this channel"
    )
    @app_commands.describe(
        count="Number of cards to spawn (1-15)",
        event="Filter spawns to a specific event (optional)",
        min_ovr="Minimum OVR for spawns (optional)",
        max_ovr="Maximum OVR for spawns (optional)",
        include_premium="Allow premium cards to spawn (default False)",
        include_unobtainable="Allow Out-of-Packs (Unobtainable) cards to spawn (default False)",
        refractor="Force a refractor edition on spawned cards (optional)",
    )
    @app_commands.choices(refractor=[
        app_commands.Choice(name="Standard (Normal random roll)", value="NONE"),
        app_commands.Choice(name="Red Edge Refractor (1/50)", value="RED"),
        app_commands.Choice(name="Rainbow Edge Refractor (1/100)", value="RAINBOW"),
        app_commands.Choice(name="Black Edge Refractor (1/250)", value="BLACK"),
        app_commands.Choice(name="Gold Edge Refractor (1/800)", value="GOLD"),
    ])
    @app_commands.autocomplete(event=event_autocomplete)
    async def spawn_random(
        self,
        interaction: discord.Interaction,
        count: int = 5,
        event: str | None = None,
        min_ovr: int | None = None,
        max_ovr: int | None = None,
        include_premium: bool = False,
        include_unobtainable: bool = False,
        refractor: str = "NONE",
    ):
        if not await self.check_admin(interaction):
            return

        if interaction.guild_id and await self.bot.is_guild_blacklisted(interaction.guild_id):
            invite = (getattr(settings, "discord_invite", "") or "").strip()
            appeal = f"Appeal in our support server: {invite}" if invite else "Appeal in our support server."
            await interaction.response.send_message(
                f"This server is **blacklisted** from using this bot.\n{appeal}",
                ephemeral=True
            )
            return

        if not interaction.channel or not isinstance(interaction.channel, discord.abc.Messageable):
            await interaction.response.send_message("This command can only be used in a text channel.", ephemeral=True)
            return

        if min_ovr is not None and max_ovr is not None and min_ovr > max_ovr:
            await interaction.response.send_message("Minimum OVR cannot be greater than Maximum OVR.", ephemeral=True)
            return

        count = max(1, min(count, 15))
        event_label = f" (event: {event})" if event else ""
        ovr_label = f" (OVR {min_ovr}-{max_ovr})" if min_ovr is not None and max_ovr is not None else ""
        premium_label = " [Premium Allowed]" if include_premium else ""
        await interaction.response.send_message(
            f"Spawning {count} card(s){event_label}{ovr_label}{premium_label}…", ephemeral=True
        )

        from core.utils import pick_random_card
        from core.models import CardTemplate
        import random

        spawned = 0
        for _ in range(count):
            @sync_to_async
            def _pick_card():
                from django.db.models import Q
                qs = CardTemplate.objects.all()
                if not include_premium:
                    qs = qs.exclude(Q(card_type="PREMIUM") | Q(rarity__iexact="Premium"))
                if not include_unobtainable:
                    qs = qs.filter(is_unobtainable=False)
                if min_ovr is not None:
                    qs = qs.filter(ovr__gte=min_ovr)
                if max_ovr is not None:
                    qs = qs.filter(ovr__lte=max_ovr)
                if event:
                    qs = qs.filter(event_name__iexact=event)
                
                cards = list(qs)
                if not cards:
                    return None
                return random.choice(cards)

            card = await _pick_card()
                
            if not card:
                await interaction.followup.send(f"Error: Could not find any card matching the criteria (Event: {event}, OVR: {min_ovr}-{max_ovr}).", ephemeral=True)
                break

            image_buffer = await asyncio.to_thread(generate_card_image, card, refractor if refractor != "NONE" else "NONE")
            file = discord.File(fp=image_buffer, filename=f"{card.name}.png")

            embed = discord.Embed(
                title="A new card has spawned!",
                description="Click the button below to catch it!",
                color=discord.Color.gold(),
            )
            embed.set_image(url=f"attachment://{card.name}.png")
            embed.set_footer(
                text=f"Rarity: {card.rarity} | Position: {card.position} | OVR: {card.ovr}"
            )

            view = CatchView(card, force_refractor=(refractor if refractor != "NONE" else None))
            message = await interaction.channel.send(file=file, embed=embed, view=view)
            view.message = message
            spawned += 1
            await asyncio.sleep(0.5)

        await interaction.followup.send(
            f"Done — spawned **{spawned}** card(s).", ephemeral=True
        )

    @spawn_group.command(name="card", description="Spawn a specific named player card")
    @app_commands.autocomplete(player_name=admin_template_autocomplete)
    @app_commands.describe(
        player_name="The player to spawn",
        event="Specific event name (optional)",
        allow_premium="Allow spawning a premium card (default False)",
        refractor="Force a specific refractor edition (optional)",
    )
    @app_commands.choices(refractor=[
        app_commands.Choice(name="Standard (Normal random roll)", value="NONE"),
        app_commands.Choice(name="Red Edge Refractor (1/50)", value="RED"),
        app_commands.Choice(name="Rainbow Edge Refractor (1/100)", value="RAINBOW"),
        app_commands.Choice(name="Black Edge Refractor (1/250)", value="BLACK"),
        app_commands.Choice(name="Gold Edge Refractor (1/800)", value="GOLD"),
    ])
    async def spawn_card(
        self,
        interaction: discord.Interaction,
        player_name: str,
        event: str | None = None,
        allow_premium: bool = False,
        refractor: str = "NONE",
    ):
        if not await self.check_admin(interaction):
            return

        if interaction.guild_id and await self.bot.is_guild_blacklisted(interaction.guild_id):
            invite = (getattr(settings, "discord_invite", "") or "").strip()
            appeal = f"Appeal in our support server: {invite}" if invite else "Appeal in our support server."
            await interaction.response.send_message(
                f"This server is **blacklisted** from using this bot.\n{appeal}",
                ephemeral=True
            )
            return

        if not interaction.channel or not isinstance(interaction.channel, discord.abc.Messageable):
            await interaction.response.send_message("This command can only be used in a text channel.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        @sync_to_async
        def find():
            # Handle autocomplete value (format: Name|Event)
            if "|" in player_name:
                name, ev = player_name.split("|")
                return CardTemplate.objects.filter(name=name, event_name=ev).first()

            qs = CardTemplate.objects.filter(name__icontains=player_name)
            if event:
                qs = qs.filter(event_name__icontains=event)
            return qs.first()

        card = await find()
        if not card:
            search_str = f"**'{player_name}'**"
            if event:
                search_str += f" in event **'{event}'**"
            await interaction.followup.send(
                f"No card found matching {search_str}.", ephemeral=True
            )
            return

        if card.card_type == "PREMIUM" and not allow_premium:
            await interaction.followup.send(
                f"❌ **{card.name}** is a **PREMIUM** card. To spawn it, you must explicitly set `allow_premium: True`.",
                ephemeral=True
            )
            return

        image_buffer = await asyncio.to_thread(generate_card_image, card, refractor if refractor != "NONE" else "NONE")
        file = discord.File(fp=image_buffer, filename=f"{card.name}.png")

        embed = discord.Embed(
            title="A new card has spawned!",
            description="Click the button below to catch it!",
            color=discord.Color.gold(),
        )
        embed.set_image(url=f"attachment://{card.name}.png")
        embed.set_footer(
            text=f"Rarity: {card.rarity} | Position: {card.position} | OVR: {card.ovr}"
        )

        view = CatchView(card, force_refractor=(refractor if refractor != "NONE" else None))
        ref_label = f" [{refractor} Refractor]" if refractor != "NONE" else ""
        await interaction.followup.send(
            f"Spawning **{card.display_name}** ({card.ovr} OVR, {card.rarity})…",
            ephemeral=True,
        )
        message = await interaction.channel.send(file=file, embed=embed, view=view)
        view.message = message

    async def manager_name_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not await self.bot.is_admin(interaction.user):
            return []
        from core.models import Manager
        @sync_to_async
        def get_managers():
            qs = Manager.objects.all()
            if current:
                qs = qs.filter(name__icontains=current)
            return list(qs[:25])
        managers = await get_managers()
        choices = []
        for m in managers:
            prem_tag = " [PREMIUM]" if getattr(m, "category", "DEFAULT") == "PREMIUM" else ""
            choices.append(app_commands.Choice(name=f"{m.name} ({m.rarity}){prem_tag}"[:100], value=m.name))
        return choices

    async def logo_name_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not await self.bot.is_admin(interaction.user):
            return []
        from core.models import Logo
        @sync_to_async
        def get_logos():
            qs = Logo.objects.all()
            if current:
                qs = qs.filter(name__icontains=current)
            return list(qs[:25])
        logos = await get_logos()
        choices = []
        for l in logos:
            prem_tag = " [PREMIUM]" if getattr(l, "category", "DEFAULT") == "PREMIUM" else ""
            choices.append(app_commands.Choice(name=f"{l.name} ({l.rarity}){prem_tag}"[:100], value=l.name))
        return choices

    @spawn_group.command(name="manager", description="Spawn a catchable Manager in this channel")
    @app_commands.describe(
        manager_name="Manager name to spawn (or leave empty for random)",
        rarity="Filter random spawn by manager sub-rarity (optional)",
        category="Filter random spawn by category: Default or Premium (optional)"
    )
    @app_commands.choices(
        rarity=[
            app_commands.Choice(name="Regular (50%)", value="Regular"),
            app_commands.Choice(name="Rare (30%)", value="Rare"),
            app_commands.Choice(name="Legends (15%)", value="Legends"),
            app_commands.Choice(name="GOAT (5%)", value="GOAT"),
        ],
        category=[
            app_commands.Choice(name="Default (Standard)", value="DEFAULT"),
            app_commands.Choice(name="Premium (Unspawnable)", value="PREMIUM"),
        ]
    )
    @app_commands.autocomplete(manager_name=manager_name_autocomplete)
    async def spawn_manager(
        self,
        interaction: discord.Interaction,
        manager_name: str | None = None,
        rarity: str | None = None,
        category: str | None = None,
    ):
        if not await self.check_admin(interaction):
            return

        from core.models import Manager
        if manager_name:
            manager = await Manager.objects.filter(name__icontains=manager_name).afirst()
            if not manager:
                await interaction.response.send_message(
                    f"❌ Manager '{manager_name}' not found.", ephemeral=True
                )
                return
        else:
            @sync_to_async
            def get_mgr():
                qs = Manager.objects.all()
                if category:
                    qs = qs.filter(category=category)
                else:
                    # By default without category, don't randomly spawn premium unless requested
                    qs = qs.exclude(category="PREMIUM")
                if rarity:
                    qs = qs.filter(rarity__iexact=rarity)
                return qs.order_by("?").first()
            manager = await get_mgr()
            if not manager:
                filter_parts = []
                if rarity: filter_parts.append(f"rarity '{rarity}'")
                if category: filter_parts.append(f"category '{category}'")
                filter_str = f" with {', '.join(filter_parts)}" if filter_parts else ""
                await interaction.response.send_message(
                    f"❌ No Managers exist{filter_str} in the database yet. Add managers via the Django admin panel.",
                    ephemeral=True
                )
                return

        spawning_cog = self.bot.get_cog("Spawning")
        if not spawning_cog:
            await interaction.response.send_message("❌ Spawning system unavailable.", ephemeral=True)
            return

        prem_str = " • ⭐ PREMIUM" if getattr(manager, "category", "DEFAULT") == "PREMIUM" else ""
        await interaction.response.send_message(
            f"Spawning manager **{manager.name}** ({manager.rarity}{prem_str})…", ephemeral=True
        )
        await spawning_cog._spawn_manager(interaction.channel, manager=manager, rarity=rarity)

    @spawn_group.command(name="logo", description="Spawn a catchable Club Crest / Logo in this channel")
    @app_commands.describe(
        logo_name="Logo/club name to spawn (or leave empty for random)",
        rarity="Filter random spawn by logo sub-rarity (optional)",
        category="Filter random spawn by category: Default or Premium (optional)"
    )
    @app_commands.choices(
        rarity=[
            app_commands.Choice(name="Regular (50%)", value="Regular"),
            app_commands.Choice(name="Rare (30%)", value="Rare"),
            app_commands.Choice(name="Legends (15%)", value="Legends"),
            app_commands.Choice(name="GOAT (5%)", value="GOAT"),
        ],
        category=[
            app_commands.Choice(name="Default (Standard)", value="DEFAULT"),
            app_commands.Choice(name="Premium (Unspawnable)", value="PREMIUM"),
        ]
    )
    @app_commands.autocomplete(logo_name=logo_name_autocomplete)
    async def spawn_logo(
        self,
        interaction: discord.Interaction,
        logo_name: str | None = None,
        rarity: str | None = None,
        category: str | None = None,
    ):
        if not await self.check_admin(interaction):
            return

        from core.models import Logo
        if logo_name:
            logo = await Logo.objects.filter(name__icontains=logo_name).afirst()
            if not logo:
                await interaction.response.send_message(
                    f"❌ Logo '{logo_name}' not found.", ephemeral=True
                )
                return
        else:
            @sync_to_async
            def get_logo():
                qs = Logo.objects.all()
                if category:
                    qs = qs.filter(category=category)
                else:
                    # By default without category, don't randomly spawn premium unless requested
                    qs = qs.exclude(category="PREMIUM")
                if rarity:
                    qs = qs.filter(rarity__iexact=rarity)
                return qs.order_by("?").first()
            logo = await get_logo()
            if not logo:
                filter_parts = []
                if rarity: filter_parts.append(f"rarity '{rarity}'")
                if category: filter_parts.append(f"category '{category}'")
                filter_str = f" with {', '.join(filter_parts)}" if filter_parts else ""
                await interaction.response.send_message(
                    f"❌ No Logos exist{filter_str} in the database yet. Add logos via the Django admin panel.",
                    ephemeral=True
                )
                return

        spawning_cog = self.bot.get_cog("Spawning")
        if not spawning_cog:
            await interaction.response.send_message("❌ Spawning system unavailable.", ephemeral=True)
            return

        prem_str = " • ⭐ PREMIUM" if getattr(logo, "category", "DEFAULT") == "PREMIUM" else ""
        await interaction.response.send_message(
            f"Spawning logo **{logo.name}** ({logo.rarity}{prem_str})…", ephemeral=True
        )
        await spawning_cog._spawn_logo(interaction.channel, logo=logo, rarity=rarity)

    @admin_group.command(name="give_manager", description="Give a manager directly to a user's collection")
    @app_commands.describe(
        user="User to receive the manager",
        manager_name="Manager name to grant",
    )
    @app_commands.autocomplete(manager_name=manager_name_autocomplete)
    async def give_manager(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        manager_name: str,
    ):
        if not await self.check_admin(interaction):
            return

        from core.models import Manager, UserOwnedManager, UserManager, DiscordUser
        manager = await Manager.objects.filter(name__icontains=manager_name).afirst()
        if not manager:
            return await interaction.response.send_message(
                f"❌ Manager '{manager_name}' not found.", ephemeral=True
            )

        db_user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=user.id, defaults={"username": user.name}
        )
        owned = await UserOwnedManager.objects.acreate(
            user=db_user, manager=manager
        )
        has_eq = await UserManager.objects.filter(owner=db_user).aexists()
        eq_text = ""
        if not has_eq:
            await UserManager.objects.acreate(owner=db_user, manager=manager)
            eq_text = " (Auto-equipped as active manager!)"

        prem_str = " • ⭐ PREMIUM" if getattr(manager, "category", "DEFAULT") == "PREMIUM" else ""
        await interaction.response.send_message(
            f"✅ Added: Manager **{manager.name}** ({manager.rarity}{prem_str}) granted to {user.mention}!{eq_text}",
            ephemeral=False
        )

    @admin_group.command(name="give_logo", description="Give a club crest / logo directly to a user's collection")
    @app_commands.describe(
        user="User to receive the crest/logo",
        logo_name="Logo/club name to grant",
    )
    @app_commands.autocomplete(logo_name=logo_name_autocomplete)
    async def give_logo(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        logo_name: str,
    ):
        if not await self.check_admin(interaction):
            return

        from core.models import Logo, UserOwnedLogo, UserLogo, DiscordUser
        logo = await Logo.objects.filter(name__icontains=logo_name).afirst()
        if not logo:
            return await interaction.response.send_message(
                f"❌ Logo '{logo_name}' not found.", ephemeral=True
            )

        db_user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=user.id, defaults={"username": user.name}
        )
        owned = await UserOwnedLogo.objects.acreate(
            user=db_user, logo=logo
        )
        has_eq = await UserLogo.objects.filter(owner=db_user).aexists()
        eq_text = ""
        if not has_eq:
            await UserLogo.objects.acreate(owner=db_user, logo=logo)
            eq_text = " (Auto-equipped as active crest!)"

        prem_str = " • ⭐ PREMIUM" if getattr(logo, "category", "DEFAULT") == "PREMIUM" else ""
        await interaction.response.send_message(
            f"✅ Added: Logo **{logo.name}** ({logo.rarity}{prem_str}) granted to {user.mention}!{eq_text}",
            ephemeral=False
        )

    # ══════════════════════════════════════════════════════════
    #  /admin give — replaces legacy /give + /give_full
    # ══════════════════════════════════════════════════════════

    @admin_group.command(name="give", description="Give a specific card to a user")
    @app_commands.autocomplete(player_search=admin_template_autocomplete)
    @app_commands.describe(
        user="User to give the card to",
        player_search="Card name, ID, or selection from autocomplete",
        event="Specific event filter (optional)",
        card_type="Filter by card type (optional)",
        refractor="Refractor edition to grant (optional)",
    )
    @app_commands.choices(
        card_type=[
            app_commands.Choice(name="Any / Default", value="ANY"),
            app_commands.Choice(name="Premium", value="PREMIUM"),
            app_commands.Choice(name="Base", value="BASE"),
        ],
        refractor=[
            app_commands.Choice(name="Standard (No Refractor)", value="NONE"),
            app_commands.Choice(name="Red Edge Refractor (1/50)", value="RED"),
            app_commands.Choice(name="Rainbow Edge Refractor (1/100)", value="RAINBOW"),
            app_commands.Choice(name="Black Edge Refractor (1/250)", value="BLACK"),
            app_commands.Choice(name="Gold Edge Refractor (1/800)", value="GOLD"),
        ]
    )
    async def give(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        player_search: str,
        event: str | None = None,
        card_type: str = "ANY",
        refractor: str = "NONE",
    ):
        if not await self.check_admin(interaction):
            return

        db_user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=user.id, defaults={"username": user.name}
        )

        @sync_to_async
        def find():
            import re
            from django.db.models import Q
            clean_val = player_search.strip("# ")
            if clean_val.isdigit():
                c = CardTemplate.objects.filter(id=int(clean_val)).first()
                if c:
                    return c

            qs = CardTemplate.objects.all()
            if card_type and card_type != "ANY":
                qs = qs.filter(card_type__iexact=card_type)
            if event:
                qs = qs.filter(event_name__icontains=event)

            # 1. Pipe format (autocomplete: Name|Event)
            if "|" in player_search:
                name, ev = player_search.split("|", 1)
                match = qs.filter(name__iexact=name, event_name__iexact=ev).first()
                if match:
                    return match
                match = qs.filter(name__icontains=name, event_name__icontains=ev).first()
                if match:
                    return match

            # 2. Display name with event in parens: "Paolo Maldini (Icon)"
            m = re.match(r"^(.*?)\s*\((.*?)\)$", player_search.strip())
            if m:
                base_n, ev_n = m.group(1).strip(), m.group(2).strip()
                match = qs.filter(name__icontains=base_n, event_name__icontains=ev_n).first()
                if match:
                    return match

            # 3. If searching specifically for premium or contains "premium"
            if "premium" in player_search.lower():
                clean_name = re.sub(r"(?i)premium", "", player_search).strip(" -_()[]")
                prem_match = qs.filter(name__icontains=clean_name, card_type="PREMIUM").first()
                if prem_match:
                    return prem_match

            # 4. Try exact match first, then contains, ordered by highest OVR
            exact_match = qs.filter(name__iexact=player_search).order_by("-ovr").first()
            if exact_match:
                return exact_match

            return qs.filter(
                Q(name__icontains=player_search) | Q(event_name__icontains=player_search)
            ).order_by("-ovr").first()

        card = await find()
        if not card:
            await interaction.response.send_message(
                f"No card found matching '{player_search}'.", ephemeral=True
            )
            return

        await UserCard.objects.acreate(owner=db_user, template=card, refractor=refractor)
        db_user.cards_collected += 1
        await db_user.asave()

        ref_txt = f" ({refractor} Refractor)" if refractor != "NONE" else ""
        prem_txt = " ⭐[PREMIUM]" if card.card_type == "PREMIUM" else ""
        await interaction.response.send_message(
            f"Gave **{card.display_name}** ({card.ovr} OVR, {card.rarity}){prem_txt}{ref_txt} to {user.mention}!", ephemeral=True
        )

    @admin_group.command(
        name="give_full", description="Give a player every card in the game"
    )
    @app_commands.describe(include_all="Include ALL types (premium, specials, etc.)")
    async def give_full(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        include_all: bool = False,
    ):
        if not await self.check_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        db_user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=user.id, defaults={"username": user.name}
        )

        @sync_to_async
        def bulk_give():
            from django.db.models import Q
            qs = (
                CardTemplate.objects.all()
                if include_all
                else CardTemplate.objects.exclude(
                    Q(card_type="PREMIUM") | Q(rarity__iexact="Premium") | Q(is_unobtainable=True)
                )
            )
            cards = list(qs)
            created = 0
            for c in cards:
                if not UserCard.objects.filter(owner=db_user, template=c).exists():
                    UserCard.objects.create(owner=db_user, template=c)
                    created += 1
            return created

        count = await bulk_give()
        db_user.cards_collected += count
        await db_user.asave()

        scope = "ALL" if include_all else "non-premium"
        await interaction.followup.send(
            f"Gave {user.mention} every {scope} card ({count} new cards)!"
        )

    # ══════════════════════════════════════════════════════════
    #  /admin status, rarity, cooldown, guilds
    # ══════════════════════════════════════════════════════════

    @admin_group.command(
        name="status", description="Change the bot's presence status or activity text"
    )
    @app_commands.choices(
        status=[
            app_commands.Choice(name="Online", value="online"),
            app_commands.Choice(name="Idle", value="idle"),
            app_commands.Choice(name="Do Not Disturb", value="dnd"),
            app_commands.Choice(name="Invisible", value="invisible"),
        ]
    )
    async def admin_status(
        self,
        interaction: discord.Interaction,
        status: str | None = None,
        text: str | None = None,
    ):
        if not await self.check_admin(interaction):
            return

        stat_map = {
            "online": discord.Status.online,
            "idle": discord.Status.idle,
            "dnd": discord.Status.dnd,
            "invisible": discord.Status.invisible,
        }

        presence = stat_map.get(status, discord.Status.online) if status else None
        activity = discord.Game(name=text) if text else None

        if presence and activity:
            await self.bot.change_presence(status=presence, activity=activity)
        elif presence:
            await self.bot.change_presence(status=presence)
        elif activity:
            await self.bot.change_presence(activity=activity)

        await interaction.response.send_message("Status updated.", ephemeral=True)

    @admin_group.command(
        name="rarity", description="Show the rarity breakdown of all cards"
    )
    async def admin_rarity(self, interaction: discord.Interaction):
        if not await self.check_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        @sync_to_async
        def get_counts():
            from django.db.models import Count

            return list(
                CardTemplate.objects.values("rarity")
                .annotate(count=Count("id"))
                .order_by("-count")
            )

        data = await get_counts()
        lines = [f"• **{row['rarity']}**: {row['count']} cards" for row in data]
        await interaction.followup.send(
            "**Card Rarity Breakdown:**\n" + "\n".join(lines)
        )

    # ══════════════════════════════════════════════════════════
    #  /admin packs
    # ══════════════════════════════════════════════════════════

    async def pack_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not await self.bot.is_admin(interaction.user):
            return []
        from core.models import Pack
        @sync_to_async
        def get_choices():
            qs = Pack.objects.all()
            if current:
                qs = qs.filter(name__icontains=current)
            return list(qs[:25])
        
        packs = await get_choices()
        return [app_commands.Choice(name=p.name, value=p.code) for p in packs]

    @packs_group.command(name="add", description="Add packs to a user's stash")
    @app_commands.autocomplete(pack_name=pack_autocomplete)
    @app_commands.describe(pack_name="The code of the pack", count="Number of packs")
    async def packs_add(
        self,
        interaction: discord.Interaction,
        pack_name: str,
        user: discord.Member,
        count: int = 1,
    ):
        if not await self.check_admin(interaction):
            return
        
        from core.models import Pack, UserPack, DiscordUser
        pack_obj = await Pack.objects.filter(code=pack_name).afirst()
        if not pack_obj:
            return await interaction.response.send_message("Pack not found!", ephemeral=True)
            
        db_user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=user.id, defaults={"username": user.name}
        )
        
        user_pack, _ = await UserPack.objects.aget_or_create(
            user=db_user, pack=pack_obj
        )
        user_pack.stash_count += count
        await user_pack.asave()
        
        await interaction.response.send_message(
            f"✅ Added {count}x **{pack_obj.name}** to {user.mention}'s stash.",
            ephemeral=False
        )

    @admin_group.command(
        name="promo_create",
        description="Create a promo code rewarding an existing pack, custom pack, or points"
    )
    @app_commands.autocomplete(pack_code=pack_autocomplete)
    @app_commands.choices(
        card_type=[
            app_commands.Choice(name="Any", value="ANY"),
            app_commands.Choice(name="Base", value="BASE"),
            app_commands.Choice(name="Icon", value="ICON"),
            app_commands.Choice(name="Event", value="EVENT"),
            app_commands.Choice(name="Premium", value="PREMIUM"),
        ]
    )
    @app_commands.describe(
        code="Promo code string (e.g. SUMMER25)",
        max_uses="Maximum total redemptions (default 100)",
        pack_code="Existing Pack to grant into users' Pack Wallet (optional)",
        amount="Number of packs to grant / cards to roll (default 1)",
        card_type="Custom pack: Card type filter (if no existing pack selected)",
        event_name="Custom pack: Event name filter (optional)",
        min_ovr="Custom pack: Minimum OVR (optional)",
        max_ovr="Custom pack: Maximum OVR (optional)",
        points="Points reward instead of a pack (optional)",
    )
    async def promo_create(
        self,
        interaction: discord.Interaction,
        code: str,
        max_uses: int = 100,
        pack_code: str | None = None,
        amount: int = 1,
        card_type: str = "ANY",
        event_name: str | None = None,
        min_ovr: int | None = None,
        max_ovr: int | None = None,
        points: int | None = None,
    ):
        if not await self.check_admin(interaction):
            return

        from core.models import PromoCode, Pack
        clean_code = code.strip()
        if await PromoCode.objects.filter(code=clean_code).aexists():
            return await interaction.response.send_message(
                f"❌ Promo code `{clean_code}` already exists!", ephemeral=True
            )

        if points and points > 0 and not pack_code and card_type == "ANY" and not event_name and min_ovr is None and max_ovr is None:
            await PromoCode.objects.acreate(
                code=clean_code,
                reward_type="POINTS",
                reward_points=points,
                max_uses=max(1, max_uses),
            )
            return await interaction.response.send_message(
                f"✅ Created promo code `{clean_code}` → **{points} points** (max uses: {max_uses}).",
                ephemeral=True,
            )

        pack_obj = None
        if pack_code:
            pack_obj = await Pack.objects.filter(code=pack_code).afirst()
            if not pack_obj:
                return await interaction.response.send_message(
                    f"❌ Pack with code `{pack_code}` not found!", ephemeral=True
                )

        await PromoCode.objects.acreate(
            code=clean_code,
            reward_type="PACK_CUSTOM",
            reward_pack=pack_obj,
            reward_pack_amount=max(1, amount),
            custom_pack_card_type=card_type,
            custom_pack_event=event_name,
            custom_pack_min_ovr=min_ovr,
            custom_pack_max_ovr=max_ovr,
            max_uses=max(1, max_uses),
        )

        if pack_obj:
            desc = f"**{max(1, amount)}x {pack_obj.name}** (Pack Wallet)"
        else:
            filters = [f"Type: `{card_type}`"]
            if event_name:
                filters.append(f"Event: `{event_name}`")
            if min_ovr is not None:
                filters.append(f"Min OVR: `{min_ovr}`")
            if max_ovr is not None:
                filters.append(f"Max OVR: `{max_ovr}`")
            desc = f"**{max(1, amount)}x Custom Pack** ({', '.join(filters)})"

        await interaction.response.send_message(
            f"✅ Created promo code `{clean_code}` → {desc} (max uses: {max_uses}).",
            ephemeral=True,
        )

    # ══════════════════════════════════════════════════════════
    #  /admin md
    # ══════════════════════════════════════════════════════════

    @md_group.command(name="show", description="Show a card regardless of ownership, and last traded by")
    @app_commands.describe(bot_id="The unique bot ID of the card (e.g. #abcdef)")
    async def md_show(self, interaction: discord.Interaction, bot_id: str):
        if not await self.check_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        @sync_to_async
        def get_card():
            return UserCard.objects.filter(card_id__iexact=bot_id).select_related("template", "owner", "traded_by").first()

        card = await get_card()
        if not card:
            return await interaction.followup.send(f"Card with ID **{bot_id}** not found.", ephemeral=True)

        image_buffer = await asyncio.to_thread(generate_card_image, card.template)
        file = discord.File(fp=image_buffer, filename=f"{card.template.name}.png")

        caught_str = f"Caught on {discord.utils.format_dt(card.caught_at, 'f')} ({discord.utils.format_dt(card.caught_at, 'R')})."

        traded_by_str = ""
        if card.traded_by:
            trader_name = card.traded_by.username or str(card.traded_by.discord_id)
            if interaction.guild:
                member = interaction.guild.get_member(card.traded_by.discord_id)
                if member:
                    trader_name = member.display_name
            traded_by_str = f"\nTraded by: {trader_name} ({card.traded_by.discord_id})"

        owner_name = card.owner.username or str(card.owner.discord_id)
        if interaction.guild:
            member = interaction.guild.get_member(card.owner.discord_id)
            if member:
                owner_name = member.display_name

        content = (
            f"ID: #{card.card_id}\n"
            f"Current Owner: {owner_name} ({card.owner.discord_id})\n"
            f"{caught_str}{traded_by_str}\n\n"
            f"ATK: {card.template.attack_stat}\n"
            f"DEF: {card.template.defence_stat}"
        )

        await interaction.followup.send(content=content, file=file, ephemeral=True)

    @admin_group.command(name="transfer", description="Transfer a specific card from one user to another")
    @app_commands.describe(
        source_user="User who currently owns the card",
        bot_id="The unique bot ID of the card (e.g. #abcdef)",
        target_user="User to transfer the card to"
    )
    async def admin_transfer(self, interaction: discord.Interaction, source_user: str, bot_id: str, target_user: str):
        if not await self.check_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        from core.utils import clear_card_from_lineups
        
        async def resolve_user(user_input: str, create: bool = False):
            clean = user_input.strip("<@!> ")
            if clean.isdigit():
                user_id = int(clean)
                db_user = await DiscordUser.objects.filter(discord_id=user_id).afirst()
                if db_user:
                    return db_user
                if create:
                    try:
                        d_user = await self.bot.fetch_user(user_id)
                        db_user, _ = await DiscordUser.objects.aget_or_create(discord_id=user_id, defaults={"username": d_user.name})
                        return db_user
                    except:
                        pass
            return await DiscordUser.objects.filter(username__iexact=user_input).afirst()

        source_db = await resolve_user(source_user)
        if not source_db:
            return await interaction.followup.send(f"Source user '{source_user}' not found in database.", ephemeral=True)

        target_db = await resolve_user(target_user, create=True)
        if not target_db:
            return await interaction.followup.send(f"Target user '{target_user}' could not be resolved.", ephemeral=True)

        card = await UserCard.objects.filter(card_id__iexact=bot_id, owner=source_db).select_related("template").afirst()
        if not card:
            return await interaction.followup.send(f"Card **{bot_id}** not found in {source_db.username}'s inventory.", ephemeral=True)

        card.owner = target_db
        card.traded_by = source_db
        await card.asave()

        await clear_card_from_lineups(card.id)

        target_db.cards_collected += 1
        await target_db.asave()

        await interaction.followup.send(f"✅ Transferred **{card.template.display_name}** (#{card.card_id}) from **{source_db.username}** to **{target_db.username}**.")

    @admin_group.command(name="transfer_list", description="Transfer all cards from one user to another")
    @app_commands.describe(
        source_user="User whose entire collection will be transferred",
        target_user="User to receive the collection"
    )
    async def admin_transfer_list(self, interaction: discord.Interaction, source_user: str, target_user: str):
        if not await self.check_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        async def resolve_user(user_input: str, create: bool = False):
            clean = user_input.strip("<@!> ")
            if clean.isdigit():
                user_id = int(clean)
                db_user = await DiscordUser.objects.filter(discord_id=user_id).afirst()
                if db_user:
                    return db_user
                if create:
                    try:
                        d_user = await self.bot.fetch_user(user_id)
                        db_user, _ = await DiscordUser.objects.aget_or_create(discord_id=user_id, defaults={"username": d_user.name})
                        return db_user
                    except:
                        pass
            return await DiscordUser.objects.filter(username__iexact=user_input).afirst()

        source_db = await resolve_user(source_user)
        if not source_db:
            return await interaction.followup.send(f"Source user '{source_user}' not found in database.", ephemeral=True)

        target_db = await resolve_user(target_user, create=True)
        if not target_db:
            return await interaction.followup.send(f"Target user '{target_user}' could not be resolved.", ephemeral=True)

        if source_db.discord_id == target_db.discord_id:
            return await interaction.followup.send("Source and target must be different users.", ephemeral=True)

        cards = UserCard.objects.filter(owner=source_db)
        count = await cards.acount()
        
        if count == 0:
            return await interaction.followup.send(f"**{source_db.username}** has no cards to transfer.", ephemeral=True)

        # Clear all cards from source lineups
        from core.models import Lineup
        await Lineup.objects.filter(owner=source_db).adelete()

        # Perform the bulk update
        await cards.aupdate(owner=target_db, traded_by=source_db)

        target_db.cards_collected += count
        await target_db.asave()

        await interaction.followup.send(f"✅ Transferred **{count}** cards from **{source_db.username}** to **{target_db.username}**.")

    @md_group.command(name="count", description="Count cards for a player or globally")
    @app_commands.autocomplete(card_name=admin_template_autocomplete)
    async def md_count(
        self, interaction: discord.Interaction, user: discord.Member | None = None, card_name: str | None = None
    ):
        if not await self.check_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True)
        
        card = None
        if card_name:
            @sync_to_async
            def find():
                if "|" in card_name:
                    name, ev = card_name.split("|", 1)
                    return CardTemplate.objects.filter(name=name, event_name=ev).first()
                return CardTemplate.objects.filter(name__icontains=card_name).first()

            card = await find()
            if not card:
                await interaction.followup.send(
                    f"No card found matching '{card_name}'.", ephemeral=True
                )
                return

        if user:
            u, _ = await DiscordUser.objects.aget_or_create(discord_id=user.id)
            if card:
                count = await UserCard.objects.filter(owner=u, template=card).acount()
                await interaction.followup.send(f"{user.mention} owns **{count}** copies of **{card.display_name}**.")
            else:
                count = await UserCard.objects.filter(owner=u).acount()
                await interaction.followup.send(f"{user.mention} owns **{count}** cards.")
        else:
            if card:
                count = await UserCard.objects.filter(template=card).acount()
                await interaction.followup.send(f"There are **{count}** copies of **{card.display_name}** in existence.")
            else:
                count = await UserCard.objects.all().acount()
                templates = await CardTemplate.objects.all().acount()
                await interaction.followup.send(
                    f"**{count}** cards in existence across **{templates}** templates."
                )

    @md_group.command(
        name="access", description="Grant or revoke admin access for a user"
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Grant", value="grant"),
            app_commands.Choice(name="Revoke", value="revoke"),
        ]
    )
    async def md_access(
        self, interaction: discord.Interaction, user: discord.Member, action: str
    ):
        if not await self.check_root_owner(interaction):
            return

        if action == "revoke":
            if user.id == interaction.user.id:
                await interaction.response.send_message(
                    "You cannot revoke your own access.", ephemeral=True
                )
                return
            if await self.bot.is_root_owner(user) or user.id in self.bot.admin_ids:
                await interaction.response.send_message(
                    f"{user.mention} is an absolute admin (Owner / .env / config.yml) and cannot be revoked here.",
                    ephemeral=True,
                )
                return

        db_user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=user.id, defaults={"username": user.name}
        )

        if action == "grant":
            db_user.is_admin = True
            await db_user.asave()
            await interaction.response.send_message(
                f"✅ Granted admin access to {user.mention}.", ephemeral=True
            )
        else:
            db_user.is_admin = False
            await db_user.asave()
            await interaction.response.send_message(
                f"❌ Revoked admin access from {user.mention}.", ephemeral=True
            )

    @md_group.command(
        name="grant", description="Grant or revoke premium access for a user"
    )
    @app_commands.choices(
        access_type=[
            app_commands.Choice(name="Premium", value="premium"),
        ],
        enabled=[
            app_commands.Choice(name="True", value="true"),
            app_commands.Choice(name="False", value="false"),
        ],
    )
    async def md_grant(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        access_type: str,
        enabled: str,
    ):
        if not await self.check_admin(interaction):
            return

        db_user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=user.id, defaults={"username": user.name}
        )

        grant = enabled == "true"

        if access_type == "premium":
            db_user.is_premium = grant
            await db_user.asave()
            status = "✅ Granted" if grant else "❌ Revoked"
            await interaction.response.send_message(
                f"{status} **Premium** access for {user.mention}.", ephemeral=True
            )

    @md_group.command(
        name="premium_role", description="Add or remove a Discord role that grants premium access"
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Add", value="add"),
            app_commands.Choice(name="Remove", value="remove"),
            app_commands.Choice(name="List", value="list"),
        ]
    )
    @app_commands.describe(
        role="The Discord role to add/remove",
        action="Add, remove, or list premium roles",
    )
    async def md_premium_role(
        self,
        interaction: discord.Interaction,
        action: str,
        role: discord.Role | None = None,
    ):
        if not await self.check_admin(interaction):
            return

        from core.models import PremiumRole

        if action == "list":
            roles = []
            async for pr in PremiumRole.objects.all():
                roles.append(f"• <@&{pr.role_id}> (`{pr.role_id}`) — {pr.label or 'No label'}")
            if roles:
                await interaction.response.send_message(
                    "**Premium Roles:**\n" + "\n".join(roles), ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "No premium roles configured.", ephemeral=True
                )
            return

        if not role:
            await interaction.response.send_message(
                "You must specify a role for add/remove.", ephemeral=True
            )
            return

        if action == "add":
            _, created = await PremiumRole.objects.aget_or_create(
                role_id=role.id, defaults={"label": role.name}
            )
            if created:
                await interaction.response.send_message(
                    f"✅ Added {role.mention} as a premium role.", ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    f"{role.mention} is already a premium role.", ephemeral=True
                )
        elif action == "remove":
            deleted, _ = await PremiumRole.objects.filter(role_id=role.id).adelete()
            if deleted:
                await interaction.response.send_message(
                    f"❌ Removed {role.mention} from premium roles.", ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    f"{role.mention} was not a premium role.", ephemeral=True
                )

    @md_group.command(
        name="reload_blacklist", description="Reload the in-memory blacklist cache"
    )
    async def md_reload_bl(self, interaction: discord.Interaction):
        if not await self.check_admin(interaction):
            return
        await self.bot.load_blacklist_cache()
        await interaction.response.send_message(
            f"Blacklist cache reloaded: {len(self.bot.blacklisted_users)} users, "
            f"{len(self.bot.blacklisted_guilds)} guilds.",
            ephemeral=True,
        )

    @md_group.command(
        name="reload_all_cache", description="GLOBAL: Reload blacklist, config, and RESET all active bot states"
    )
    async def md_reload_all(self, interaction: discord.Interaction):
        if not await self.check_admin(interaction):
            return
        
        await interaction.response.defer(ephemeral=True)
        
        # 1. Reload Blacklist
        await self.bot.load_blacklist_cache()
        
        # 2. Reload Config & refresh admin_ids
        from core.settings import read_settings
        read_settings()
        if hasattr(self.bot, "refresh_admin_ids"):
            self.bot.refresh_admin_ids()
        
        # 3. Clear Spawning Caches
        spawner = self.bot.get_cog("Spawning")
        if spawner:
            spawner.message_counts.clear()
            spawner.last_spawn_time.clear()
            spawner.spawn_thresholds.clear()
        
        # 4. Clear Active Trades
        from core.bot_logic.TradeCog import ACTIVE_TRADES
        from core.models import Trade
        
        # Mark all pending trades as cancelled in DB
        trade_count = len(ACTIVE_TRADES)
        ACTIVE_TRADES.clear()
        await Trade.objects.filter(status="PENDING").aupdate(status="CANCELLED")
        
        # 5. Clear Active Matches
        from core.bot_logic.MatchCog import ACTIVE_MATCHES
        match_count = len(ACTIVE_MATCHES)
        ACTIVE_MATCHES.clear()
        
        # 6. Clear Active Wagers
        wager_cog = self.bot.get_cog("Wagers")
        wager_count = 0
        if wager_cog:
            unique_wagers = list(set(wager_cog.active_wagers.values()))
            wager_count = len(unique_wagers)
            for view in unique_wagers:
                view.status = "🚫 Wager cancelled due to global cache reload."
                for child in view.children:
                    child.disabled = True
                view.stop()
            wager_cog.active_wagers.clear()

        await interaction.followup.send(
            "✅ **Global Cache Reload Complete**\n"
            "- Blacklist refreshed\n"
            "- `config.yml` reloaded\n"
            f"- Spawning timers reset globally\n"
            f"- {trade_count} active trades cancelled\n"
            f"- {match_count} active matches cancelled\n"
            f"- {wager_count} active wagers cancelled",
            ephemeral=True
        )

    @md_group.command(
        name="reload_config", description="Reload settings from config.yml without restart"
    )
    async def md_reload_config(self, interaction: discord.Interaction):
        if not await self.check_admin(interaction):
            return
        
        from core.settings import read_settings
        read_settings()
        if hasattr(self.bot, "refresh_admin_ids"):
            self.bot.refresh_admin_ids()
        
        await interaction.response.send_message(
            "✅ Configuration reloaded from `config.yml` and admin list refreshed!", ephemeral=True
        )

    @md_group.command(
        name="force_sync", description="Hard-reset command cache and spawn timers for this server"
    )
    async def md_force_sync(self, interaction: discord.Interaction):
        if not await self.check_admin(interaction):
            return
        
        await interaction.response.defer(ephemeral=True)
        
        # 1. Reset Spawn Timers for this guild
        spawner = self.bot.get_cog("Spawning")
        if spawner:
            gid = interaction.guild_id
            spawner.message_counts[gid] = 0
            if gid in spawner.last_spawn_time:
                del spawner.last_spawn_time[gid]
            if gid in spawner.spawn_thresholds:
                del spawner.spawn_thresholds[gid]

        # 2. Hard Sync Command Tree
        try:
            # Clear guild-specific tree
            self.bot.tree.clear_commands(guild=interaction.guild)
            # Sync
            await self.bot.tree.sync(guild=interaction.guild)
            await interaction.followup.send("✅ Command cache and spawn timers have been hard-reset for this server!", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Force sync failed: {e}", ephemeral=True)

    @md_group.command(
        name="sync", description="Sync global commands manually (Warning: Ratelimited by Discord)"
    )
    async def md_sync(self, interaction: discord.Interaction):
        if not await self.check_admin(interaction):
            return
        
        await interaction.response.defer(ephemeral=True)
        try:
            # Sync global command tree
            synced = await self.bot.tree.sync()
            await interaction.followup.send(f"✅ Successfully synced {len(synced)} global commands.", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Failed to sync global commands: {e}", ephemeral=True)

    # ══════════════════════════════════════════════════════════
    #  /admin info
    # ══════════════════════════════════════════════════════════

    @info_group.command(name="user", description="Show information about a user")
    async def info_user(self, interaction: discord.Interaction, user: discord.Member):
        if not await self.check_admin(interaction):
            return

        u, _ = await DiscordUser.objects.aget_or_create(
            discord_id=user.id, defaults={"username": user.name}
        )
        embed = discord.Embed(
            title=f"User Info: {user.name}", color=discord.Color.green()
        )
        embed.add_field(name="Discord ID", value=user.id)
        embed.add_field(name="Cards", value=u.cards_collected)
        embed.add_field(name="Points", value=u.points)
        embed.add_field(name="Matches", value=f"{u.wins}W / {u.draws}D / {u.losses}L")
        embed.add_field(name="Premium", value="Yes" if u.is_premium else "No")
        embed.add_field(
            name="Joined",
            value=u.joined_at.strftime("%Y-%m-%d") if u.joined_at else "Unknown",
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @info_group.command(name="guild", description="Show information about a server")
    async def info_guild(
        self, interaction: discord.Interaction, guild_id: str | None = None
    ):
        if not await self.check_admin(interaction):
            return

        target_id = int(guild_id) if guild_id else interaction.guild_id
        target = self.bot.get_guild(target_id)

        embed = discord.Embed(
            title=f"Guild Info: {target.name if target else target_id}",
            color=discord.Color.purple(),
        )
        if target:
            embed.add_field(name="Members", value=target.member_count)
            embed.add_field(name="Owner", value=f"<@{target.owner_id}>")

        setting = await ServerSettings.objects.filter(guild_id=target_id).afirst()
        if setting:
            ch = (
                f"<#{setting.spawn_channel_id}>" if setting.spawn_channel_id else "None"
            )
            embed.add_field(name="Spawn Channel", value=ch)
        else:
            embed.add_field(name="Database Record", value="None")

        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ══════════════════════════════════════════════════════════
    #  /admin blacklist + /admin blacklist-guild
    # ══════════════════════════════════════════════════════════

    @bl_group.command(name="add", description="Add a user to the blacklist")
    async def bl_add(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        reason: str = "No reason provided",
    ):
        if not await self.check_admin(interaction):
            return
        if await self.bot.is_admin(user):
            return await interaction.response.send_message(
                "❌ Cannot blacklist a bot admin or owner. Revoke their admin privileges first.",
                ephemeral=True,
            )
        await Blacklist.objects.aupdate_or_create(
            target_id=user.id, type="USER", defaults={"reason": reason}
        )
        # Update cache immediately
        self.bot.blacklisted_users.add(user.id)
        await interaction.response.send_message(
            f"Added {user.mention} to the blacklist.\nReason: {reason}",
            ephemeral=True,
        )

    @bl_group.command(name="remove", description="Remove a user from the blacklist")
    async def bl_remove(self, interaction: discord.Interaction, user: discord.Member):
        if not await self.check_admin(interaction):
            return
        deleted, _ = await Blacklist.objects.filter(
            target_id=user.id, type="USER"
        ).adelete()
        self.bot.blacklisted_users.discard(user.id)
        if hasattr(self.bot, "_user_check_cache"):
            self.bot._user_check_cache.pop(user.id, None)
        msg = (
            f"Removed {user.mention} from the blacklist."
            if deleted
            else f"{user.mention} was not blacklisted."
        )
        await interaction.response.send_message(msg, ephemeral=True)

    @bl_group.command(name="info", description="Check if a user is blacklisted")
    async def bl_info(self, interaction: discord.Interaction, user: discord.Member):
        if not await self.check_admin(interaction):
            return
        record = await Blacklist.objects.filter(target_id=user.id, type="USER").afirst()
        if record:
            await interaction.response.send_message(
                f"⛔ {user.mention} is **blacklisted**.\nReason: {record.reason}\n"
                f"Date: {record.created_at.strftime('%Y-%m-%d')}",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"✅ {user.mention} is not blacklisted.", ephemeral=True
            )

    @blg_group.command(name="add", description="Add a guild to the blacklist")
    async def blg_add(
        self,
        interaction: discord.Interaction,
        guild_id: str,
        reason: str = "No reason provided",
    ):
        if not await self.check_admin(interaction):
            return
        gid = int(guild_id)
        await Blacklist.objects.aupdate_or_create(
            target_id=gid, type="GUILD", defaults={"reason": reason}
        )
        self.bot.blacklisted_guilds.add(gid)
        spawner = self.bot.get_cog("Spawning")
        if spawner and gid in spawner.enabled_guilds:
            spawner.enabled_guilds.remove(gid)
            
        await interaction.response.send_message(
            f"Added guild `{guild_id}` to the blacklist.\nReason: {reason}",
            ephemeral=True,
        )

    @blg_group.command(name="remove", description="Remove a guild from the blacklist")
    async def blg_remove(self, interaction: discord.Interaction, guild_id: str):
        if not await self.check_admin(interaction):
            return
        gid = int(guild_id)
        deleted, _ = await Blacklist.objects.filter(
            target_id=gid, type="GUILD"
        ).adelete()
        self.bot.blacklisted_guilds.discard(gid)
        if hasattr(self.bot, "_guild_check_cache"):
            self.bot._guild_check_cache.pop(gid, None)
        
        # Check if it should be in enabled_guilds
        setting = await ServerSettings.objects.filter(guild_id=gid).afirst()
        if setting and setting.spawn_channel_id:
            spawner = self.bot.get_cog("Spawning")
            if spawner:
                spawner.enabled_guilds.add(gid)

        msg = (
            f"Removed guild `{guild_id}` from the blacklist."
            if deleted
            else f"Guild `{guild_id}` was not blacklisted."
        )
        await interaction.response.send_message(msg, ephemeral=True)

    @blg_group.command(name="info", description="Check if a guild is blacklisted")
    async def blg_info(self, interaction: discord.Interaction, guild_id: str):
        if not await self.check_admin(interaction):
            return
        record = await Blacklist.objects.filter(
            target_id=int(guild_id), type="GUILD"
        ).afirst()
        if record:
            await interaction.response.send_message(
                f"⛔ Guild `{guild_id}` is **blacklisted**.\nReason: {record.reason}\n"
                f"Date: {record.created_at.strftime('%Y-%m-%d')}",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"✅ Guild `{guild_id}` is not blacklisted.", ephemeral=True
            )

    # ══════════════════════════════════════════════════════════
    #  /admin logs
    # ══════════════════════════════════════════════════════════

    @logs_group.command(
        name="catchlogs", description="Set or clear the catch logs channel"
    )
    async def logs_catch(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ):
        if not await self.check_admin(interaction):
            return
        setting, _ = await ServerSettings.objects.aget_or_create(
            guild_id=interaction.guild_id
        )
        if channel:
            setting.catch_log_channel_id = channel.id
            await setting.asave()
            await interaction.response.send_message(
                f"Catch logs → {channel.mention}.", ephemeral=True
            )
        else:
            setting.catch_log_channel_id = None
            await setting.asave()
            await interaction.response.send_message(
                "Catch logs disabled.", ephemeral=True
            )

    @logs_group.command(
        name="commandlogs", description="Set or clear the command logs channel"
    )
    async def logs_command(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ):
        if not await self.check_admin(interaction):
            return
        setting, _ = await ServerSettings.objects.aget_or_create(
            guild_id=interaction.guild_id
        )
        if channel:
            setting.command_log_channel_id = channel.id
            await setting.asave()
            await interaction.response.send_message(
                f"Command logs → {channel.mention}.", ephemeral=True
            )
        else:
            setting.command_log_channel_id = None
            await setting.asave()
            await interaction.response.send_message(
                "Command logs disabled.", ephemeral=True
            )

    # ══════════════════════════════════════════════════════════
    #  /admin history
    # ══════════════════════════════════════════════════════════

    @history_group.command(
        name="user", description="Show a user's recent catch/pack history"
    )
    async def hist_user(self, interaction: discord.Interaction, user: discord.Member):
        if not await self.check_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        @sync_to_async
        def get_recent():
            return list(
                UserCard.objects.filter(owner__discord_id=user.id)
                .select_related("template")
                .order_by("-caught_at")[:10]
            )

        recent = await get_recent()
        if not recent:
            await interaction.followup.send("This user has no cards.")
            return

        lines = [
            f"• **{c.template.name}** ({c.template.ovr} OVR) — "
            f"ID: `{c.card_id}` — *{c.caught_at.strftime('%Y-%m-%d')}*"
            for c in recent
        ]
        embed = discord.Embed(
            title=f"Recent History: {user.name}",
            description="\n".join(lines),
            color=discord.Color.light_grey(),
        )
        await interaction.followup.send(embed=embed)

    @history_group.command(
        name="card", description="Show the history of a specific card"
    )
    async def hist_card(self, interaction: discord.Interaction, card_id: str):
        if not await self.check_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        card = await (
            UserCard.objects.filter(card_id=card_id)
            .select_related("template", "owner")
            .afirst()
        )
        if not card:
            await interaction.followup.send(f"Card `{card_id}` not found.")
            return

        embed = discord.Embed(
            title=f"Card History: {card.template.name} ({card_id})",
            color=discord.Color.gold(),
        )
        embed.add_field(
            name="Current Owner", value=f"<@{card.owner.discord_id}>", inline=False
        )
        embed.add_field(
            name="Caught At",
            value=card.caught_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
            inline=False,
        )
        await interaction.followup.send(embed=embed)


    # ══════════════════════════════════════════════════════════
    #  /admin server
    # ══════════════════════════════════════════════════════════

    @server_group.command(name="add", description="Add a server to the admin command list (Root Owner only)")
    async def server_add(self, interaction: discord.Interaction, guild_id: str):
        if not await self.check_root_owner(interaction):
            return

        try:
            gid = int(guild_id)
        except ValueError:
            return await interaction.response.send_message("Invalid Server ID.", ephemeral=True)

        if gid in settings.admin_guild_ids:
            return await interaction.response.send_message(f"Server `{gid}` is already in the admin list.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)

        # 1. Update config.yml safely preserving comments
        from pathlib import Path
        path = Path("config.yml")
        if path.exists():
            content = path.read_text(encoding="utf-8")
            lines = content.split('\n')
            for i, line in enumerate(lines):
                if line.strip().startswith("guild-ids:"):
                    lines.insert(i + 1, f"    - {gid}")
                    break
            path.write_text('\n'.join(lines), encoding="utf-8")

        # 2. Update memory & register admin_group on target guild
        settings.admin_guild_ids.append(gid)
        target_guild = discord.Object(id=gid)
        try:
            self.bot.tree.add_command(self.admin_group, guild=target_guild, override=True)
            await self.bot.tree.sync(guild=target_guild)
            await interaction.followup.send(f"✅ Successfully added `{gid}` to dedicated admin servers and synced `/admin` commands!", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"⚠️ Added `{gid}` to config, but failed to sync commands right now: {e}\n\n*Admin commands will be available in that server after the next bot restart.*", ephemeral=True)


    @server_group.command(name="remove", description="Remove a server from the admin command list (Root Owner only)")
    async def server_remove(self, interaction: discord.Interaction, guild_id: str):
        if not await self.check_root_owner(interaction):
            return

        try:
            gid = int(guild_id)
        except ValueError:
            return await interaction.response.send_message("Invalid Server ID.", ephemeral=True)

        if gid not in settings.admin_guild_ids:
            return await interaction.response.send_message(f"Server `{gid}` is not in the admin list.", ephemeral=True)

        await interaction.response.defer(ephemeral=True)

        # 1. Update config.yml safely only within guild-ids section
        from pathlib import Path
        path = Path("config.yml")
        if path.exists():
            content = path.read_text(encoding="utf-8")
            lines = content.split('\n')
            new_lines = []
            in_guild_ids = False
            for line in lines:
                stripped = line.strip()
                if stripped.startswith("guild-ids:"):
                    in_guild_ids = True
                    new_lines.append(line)
                    continue
                if in_guild_ids and stripped and not stripped.startswith("-") and not stripped.startswith("#"):
                    in_guild_ids = False
                if in_guild_ids and stripped == f"- {gid}":
                    continue
                new_lines.append(line)
            path.write_text('\n'.join(new_lines), encoding="utf-8")

        # 2. Update memory & remove admin_group from target guild
        settings.admin_guild_ids.remove(gid)
        target_guild = discord.Object(id=gid)
        try:
            self.bot.tree.remove_command("admin", guild=target_guild)
            await self.bot.tree.sync(guild=target_guild)
            await interaction.followup.send(f"✅ Successfully removed `{gid}` from admin servers and unsynced `/admin` commands!", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"⚠️ Removed `{gid}` from config, but failed to unsync commands right now: {e}\n\n*Admin commands will disappear in that server after the next bot restart.*", ephemeral=True)

    @server_group.command(name="list", description="List the top servers the bot is in")
    async def server_list(self, interaction: discord.Interaction):
        if not await self.check_admin(interaction):
            return
        
        # Sort guilds by member count
        guilds = sorted(self.bot.guilds, key=lambda g: g.member_count or 0, reverse=True)
        total = len(guilds)
        
        # Get spawn status for the top guilds
        from core.models import ServerSettings
        guild_ids = [g.id for g in guilds[:20]]
        
        @sync_to_async
        def get_settings_map():
            return {s.guild_id: s.spawn_channel_id for s in ServerSettings.objects.filter(guild_id__in=guild_ids)}
        
        spawn_map = await get_settings_map()

        embed = discord.Embed(title=f"🌍 Bot Servers ({total} total)", color=discord.Color.blue())
        
        text = ""
        for i, g in enumerate(guilds[:20]):
            has_spawn = "✅" if spawn_map.get(g.id) else "❌"
            text += f"{i+1}. {has_spawn} **{g.name}** (`{g.id}`) - {g.member_count} members\n"
        
        if not text:
            text = "No servers found."
            
        embed.description = text
        embed.set_footer(text=f"Showing top 20 by member count. Total: {total}")
            
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @server_group.command(name="leave", description="Make the bot leave a specific server (Root Owner only)")
    async def server_leave(self, interaction: discord.Interaction, guild_id: str):
        if not await self.check_root_owner(interaction):
            return
        
        try:
            gid = int(guild_id)
            guild = self.bot.get_guild(gid)
            
            if not guild:
                return await interaction.response.send_message(
                    f"❌ Server with ID `{guild_id}` not found in bot's cache.", 
                    ephemeral=True
                )
            
            name = guild.name
            await guild.leave()
            await interaction.response.send_message(
                f"✅ Successfully left **{name}** (`{guild_id}`).", 
                ephemeral=True
            )
        except ValueError:
            await interaction.response.send_message(
                "❌ Please provide a valid numerical Guild ID.", 
                ephemeral=True
            )
        except Exception as e:
            await interaction.response.send_message(
                f"❌ Failed to leave server: {e}", 
                ephemeral=True
            )

    @md_group.command(name="season_end", description="End the current referral season and display top scouts")
    async def md_season_end(self, interaction: discord.Interaction):
        if not await self.check_admin(interaction):
            return

        from core.models import Season, Referral
        from django.db.models import Count
        from django.utils import timezone
        
        active_season = await Season.objects.filter(is_active=True).afirst()
        if not active_season:
            await interaction.response.send_message("❌ There is no active season currently running.", ephemeral=True)
            return

        # Fetch top 10 recruiters for this season
        top_scouts = []
        async for r in Referral.objects.filter(status="COMPLETED", season=active_season).values('inviter__username').annotate(total=Count('id')).order_by('-total')[:10]:
            top_scouts.append(r)

        active_season.is_active = False
        active_season.end_date = timezone.now()
        await active_season.asave()

        # Create new season automatically
        next_season_num = await Season.objects.acount() + 1
        new_season_name = f"Season {next_season_num}"
        await Season.objects.acreate(name=new_season_name, is_active=True)

        embed = discord.Embed(
            title=f"🛑 {active_season.name} has ended!",
            description=f"A new season (**{new_season_name}**) has begun. Here are the top recruiters from {active_season.name}:",
            color=discord.Color.red()
        )

        if not top_scouts:
            embed.add_field(name="Leaderboard", value="No completed referrals this season.", inline=False)
        else:
            board = ""
            for i, scout in enumerate(top_scouts, 1):
                board += f"**{i}.** {scout['inviter__username']} - {scout['total']} invites\n"
            embed.add_field(name="Top 10 Scouts", value=board, inline=False)
            embed.set_footer(text="Please manually distribute any manual rewards to these top scouts.")

        await interaction.response.send_message(embed=embed)


    # ── Seasons ──────────────────────────────────────────────

    @season_group.command(name="start")
    @app_commands.describe(
        name="The name of the new season (e.g. 'Season 1')",
        duration_days="How many days the season will last (1-365)",
    )
    async def admin_season_start(
        self,
        interaction: discord.Interaction,
        name: str,
        duration_days: app_commands.Range[int, 1, 365],
    ):
        """Start a new Quick Sim season and reset all ratings to 1000."""
        if not await self.check_admin(interaction):
            return
        from datetime import timedelta, timezone, datetime
        await interaction.response.defer(ephemeral=False)

        # Deactivate all active seasons
        await SimSeason.objects.filter(is_active=True).aupdate(is_active=False)

        # Create new season
        end_date = datetime.now(timezone.utc) + timedelta(days=duration_days)
        new_season = await SimSeason.objects.acreate(
            name=name,
            started_by_user_id=interaction.user.id,
            started_by_username=interaction.user.name,
            end_date=end_date,
            is_active=True
        )

        embed = discord.Embed(
            title="🏆 New Season Started!",
            description=(
                f"**{new_season.name}** has begun and will last for {duration_days} days.\n"
                f"All Quick Sim ratings have been reset to 1000 Trophies.\n"
                f"Started by: {interaction.user.mention} (`{interaction.user.id}`)"
            ),
            color=discord.Color.gold()
        )
        await interaction.followup.send(embed=embed)

    # ── Star Pass Admin Controls ─────────────────────────────

    @starpass_group.command(name="start", description="Start a new FC Star Pass season with default 15 tiers")
    @app_commands.describe(
        name="Star Pass name (e.g. 'Star Pass Season 1')",
        duration_days="Season duration in days (1-365)",
        seed_default_tiers="Automatically seed 15 balanced XP tiers (default True)",
    )
    async def admin_starpass_start(
        self,
        interaction: discord.Interaction,
        name: str,
        duration_days: app_commands.Range[int, 1, 365] = 30,
        seed_default_tiers: bool = True,
    ):
        if not await self.check_admin(interaction):
            return
        from datetime import timedelta, timezone, datetime
        from core.models import StarPassSeason, StarPassTier, Pack
        await interaction.response.defer(ephemeral=False)

        @sync_to_async
        def create_sp():
            StarPassSeason.objects.filter(is_active=True).update(is_active=False)
            end_date = datetime.now(timezone.utc) + timedelta(days=duration_days)
            season = StarPassSeason.objects.create(
                name=name,
                is_active=True,
                end_date=end_date,
                started_by_user_id=interaction.user.id,
                started_by_username=interaction.user.name,
            )
            if seed_default_tiers:
                daily_pack = Pack.objects.filter(code="daily").first()
                weekly_pack = Pack.objects.filter(code="weekly").first()
                premium_pack = Pack.objects.filter(code="premium").first()
                tiers = []
                for lvl in range(1, 16):
                    req_xp = lvl * 300
                    if lvl % 5 == 0 and premium_pack:
                        f_type, f_amt, f_pack = "PACK", 1, premium_pack
                    elif lvl % 3 == 0 and weekly_pack:
                        f_type, f_amt, f_pack = "PACK", 1, weekly_pack
                    elif lvl % 2 == 0 and daily_pack:
                        f_type, f_amt, f_pack = "PACK", 1, daily_pack
                    else:
                        f_type, f_amt, f_pack = "POINTS", lvl * 300, None

                    p_type = "PACK" if premium_pack and lvl % 5 == 0 else ("PACK" if weekly_pack and lvl % 2 == 0 else "POINTS")
                    p_pack = premium_pack if (premium_pack and lvl % 5 == 0) else (weekly_pack if (weekly_pack and lvl % 2 == 0) else None)
                    p_amt = 2 if (lvl == 15 and p_type == "PACK") else (1 if p_type == "PACK" else lvl * 400)

                    tiers.append(
                        StarPassTier(
                            season=season,
                            level=lvl,
                            required_xp=req_xp,
                            free_reward_type=f_type,
                            free_amount=f_amt,
                            free_pack=f_pack,
                            premium_reward_type=p_type,
                            premium_amount=p_amt,
                            premium_pack=p_pack,
                        )
                    )
                StarPassTier.objects.bulk_create(tiers)
            return season

        season = await create_sp()
        embed = discord.Embed(
            title="🌟 New FC Star Pass Season Started!",
            description=(
                f"**{season.name}** is now live for **{duration_days} days**!\n"
                f"Complete `/objectives` and `/weekly` to earn XP and unlock `/starpass` tiers.\n"
                f"Started by: {interaction.user.mention} (`{interaction.user.id}`)"
            ),
            color=discord.Color.gold(),
        )
        await interaction.followup.send(embed=embed)

    @starpass_group.command(name="end", description="End the currently active FC Star Pass season")
    async def admin_starpass_end(self, interaction: discord.Interaction):
        if not await self.check_admin(interaction):
            return
        from core.models import StarPassSeason
        updated = await StarPassSeason.objects.filter(is_active=True).aupdate(is_active=False)
        if updated:
            await interaction.response.send_message(f"🛑 Ended {updated} active Star Pass season(s).", ephemeral=True)
        else:
            await interaction.response.send_message("ℹ️ No active Star Pass season to end.", ephemeral=True)

    @starpass_group.command(name="grant_xp", description="Grant Star Pass & Profile XP to a user")
    @app_commands.describe(user="Target user", amount="XP amount to award")
    async def admin_starpass_grant_xp(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        amount: app_commands.Range[int, 1, 100000],
    ):
        if not await self.check_admin(interaction):
            return
        from core.objectives import award_user_xp
        db_user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=user.id, defaults={"username": user.name}
        )
        res = await award_user_xp(db_user.discord_id, amount)
        sp_note = f" | Star Pass XP: **{res['season_xp']}**" if res.get("season_name") else ""
        await interaction.response.send_message(
            f"✅ Granted **+{amount} XP** to {user.mention}! (Total XP: **{res['total_xp']}**{sp_note})",
            ephemeral=True,
        )


    @admin_group.command(name="dm", description="Send a DM to all registered users who have bot DMs enabled")
    @app_commands.describe(message="The message to send to everyone")
    async def admin_dm(self, interaction: discord.Interaction, message: str):
        if not await self.check_admin(interaction):
            return
            
        @sync_to_async
        def get_user_count():
            return DiscordUser.objects.filter(dms_enabled=True).count()
            
        count = await get_user_count()
        est_seconds = count * 1.5
        est_time = f"{est_seconds / 60:.1f} minutes" if est_seconds > 60 else f"{est_seconds} seconds"
        
        invoker_id = interaction.user.id

        class ConfirmView(discord.ui.View):
            def __init__(self, bot, message_content, total_count):
                super().__init__(timeout=60)
                self.bot = bot
                self.message_content = message_content
                self.total_count = total_count
                self._started = False

            async def interaction_check(self, btn_interaction: discord.Interaction) -> bool:
                if btn_interaction.user.id != invoker_id or not await self.bot.is_admin(btn_interaction.user):
                    await btn_interaction.response.send_message("❌ Only the invoking Bot Admin can confirm this.", ephemeral=True)
                    return False
                return True
                
            @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
            async def confirm(self, btn_interaction: discord.Interaction, button: discord.ui.Button):
                if self._started:
                    return await btn_interaction.response.send_message("Mass DM already started.", ephemeral=True)
                self._started = True
                self.stop()
                for child in self.children:
                    child.disabled = True
                await btn_interaction.response.edit_message(content="Starting mass DM in the background...", view=self)
                
                async def do_mass_dm():
                    users = await sync_to_async(list)(DiscordUser.objects.filter(dms_enabled=True).values_list('discord_id', flat=True))
                    success = 0
                    failed = 0
                    for uid in users:
                        try:
                            user_obj = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
                            if user_obj:
                                await user_obj.send(self.message_content)
                                success += 1
                        except Exception as e:
                            log.warning(f"Failed to DM {uid}: {e}")
                            failed += 1
                        await asyncio.sleep(1.5)
                    log.info(f"Mass DM completed. Success: {success}, Failed: {failed}")
                
                self.bot.loop.create_task(do_mass_dm())

            @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
            async def cancel(self, btn_interaction: discord.Interaction, button: discord.ui.Button):
                self.stop()
                for child in self.children:
                    child.disabled = True
                await btn_interaction.response.edit_message(content="Cancelled.", view=self)
                
        view = ConfirmView(self.bot, message, count)
        await interaction.response.send_message(
            f"Are you sure you want to send this message to **{count}** users?\n"
            f"Estimated time: **{est_time}** (due to Discord rate limits).\n\n"
            f"**Message preview:**\n{message}", 
            view=view, ephemeral=True
        )


async def setup(bot):
    admin_guilds = [discord.Object(id=int(g)) for g in (settings.admin_guild_ids or [])]
    if admin_guilds:
        await bot.add_cog(AdminCog(bot), guilds=admin_guilds)
    else:
        log.warning("config.yml admin.guild-ids is empty — loading AdminCog globally (protected by cog interaction_check).")
        await bot.add_cog(AdminCog(bot))
