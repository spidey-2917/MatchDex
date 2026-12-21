import asyncio
import io
from datetime import timedelta

import discord
from asgiref.sync import sync_to_async
from discord import app_commands
from discord.ext import commands, tasks
from django.db import IntegrityError, models, transaction
from django.db.models import F
from django.utils import timezone

from core.models import (
    CardTemplate,
    DiscordUser,
    Pack,
    PendingPlayerPick,
    PromoCode,
    PromoCodeRedemption,
    Referral,
    ReferralMilestone,
    ServerSettings,
    UserCard,
    UserLogo,
    UserManager,
    UserOwnedLogo,
    UserOwnedManager,
    UserPack,
)
from core.objectives import grant_reward, update_objective_progress
from core.utils import (
    generate_card_image,
    generate_logo_image,
    generate_manager_image,
    generate_player_pick_gif,
    pick_random_card,
    pick_random_cards,
    retire_expired_events,
    roll_refractor,
)

REFRACTOR_LABELS = {
    "NONE": "",
    "RED": "🔴 Red Edge",
    "RAINBOW": "🌈 Rainbow Edge",
    "BLACK": "🖤 Black Edge",
    "GOLD": "🟡 Gold Edge",
}


async def check_and_grant_weekly_packs(user: DiscordUser) -> list[str]:
    """
    Checks all non-event packs configured with is_weekly_grant=True.
    Event packs (is_event_pack=True) are strictly excluded and may only be obtained
    via Event SBCs, admin commands, or message rewards.
    Atomically credits 1 pack to user's wallet if 7 days have elapsed.
    """
    @sync_to_async
    def _grant():
        now = timezone.now()
        weekly_packs = list(
            Pack.objects.filter(is_weekly_grant=True, is_event_pack=False)
        )
        if not weekly_packs:
            return []

        granted_names = []
        with transaction.atomic():
            for pack in weekly_packs:
                user_pack, _ = UserPack.objects.select_for_update().get_or_create(
                    user=user, pack=pack
                )
                should_grant = False
                if user_pack.last_weekly_grant is None:
                    if user.last_pack_event and now < user.last_pack_event + timedelta(days=7):
                        user_pack.last_weekly_grant = user.last_pack_event
                        user_pack.save(update_fields=["last_weekly_grant"])
                        should_grant = False
                    else:
                        should_grant = True
                elif now >= user_pack.last_weekly_grant + timedelta(days=7):
                    should_grant = True

                if should_grant:
                    user_pack.stash_count = F("stash_count") + 1
                    user_pack.last_weekly_grant = now
                    user_pack.save(update_fields=["stash_count", "last_weekly_grant"])
                    granted_names.append(pack.name)
        return granted_names

    return await _grant()


async def _log_pack_catch(interaction: discord.Interaction, card: CardTemplate, refractor: str = "NONE"):
    if not interaction.guild:
        return
    settings = await ServerSettings.objects.filter(guild_id=interaction.guild.id).afirst()
    if settings and settings.catch_log_channel_id:
        log_channel = interaction.client.get_channel(settings.catch_log_channel_id)
        if log_channel:
            ref_tag = f" • {REFRACTOR_LABELS[refractor]}" if refractor in REFRACTOR_LABELS and refractor != "NONE" else ""
            log_embed = discord.Embed(
                title="New Card Caught!",
                description=f"**{interaction.user.name}** packed **{card.display_name}** ({card.ovr} OVR • {card.rarity}{ref_tag})",
                color=discord.Color.green(),
                timestamp=timezone.now(),
            )
            try:
                await log_channel.send(embed=log_embed)
            except discord.Forbidden:
                pass


async def _check_referral_milestone(bot, user_discord_id: int, total_packs_opened: int, prev_packs_opened: int | None = None):
    crossed = (
        prev_packs_opened < 25 <= total_packs_opened
        if prev_packs_opened is not None
        else total_packs_opened == 25
    )
    if not crossed:
        return

    @sync_to_async
    def _complete():
        with transaction.atomic():
            user = DiscordUser.objects.filter(discord_id=user_discord_id).first()
            if not user:
                return None
            pending_ref = (
                Referral.objects.select_for_update()
                .select_related("inviter")
                .filter(invited_user=user, status="PENDING")
                .first()
            )
            if not pending_ref:
                return None
            pending_ref.status = "COMPLETED"
            pending_ref.completed_at = timezone.now()
            pending_ref.save(update_fields=["status", "completed_at"])

            inviter = DiscordUser.objects.select_for_update().get(
                discord_id=pending_ref.inviter.discord_id
            )
            completed_count = Referral.objects.filter(
                inviter=inviter, status="COMPLETED"
            ).count()

            milestone = (
                ReferralMilestone.objects.select_related("pack", "card", "logo", "manager")
                .filter(required_invites=completed_count, is_active=True)
                .first()
            )
            if not milestone:
                return None

            auto_granted_text = None
            if milestone.reward_type != "INFO_ONLY":
                auto_granted_text = grant_reward(
                    inviter,
                    milestone.reward_type,
                    amount=milestone.amount,
                    pack=milestone.pack,
                    card=milestone.card,
                    logo=milestone.logo,
                    manager=milestone.manager,
                )
            return inviter.discord_id, user.username, completed_count, milestone.reward_label, auto_granted_text, bool(inviter.dms_enabled)

    res = await _complete()
    if not res:
        return
    inviter_discord_id, invitee_name, completed_count, reward_label, auto_granted_text, dms_on = res
    if not dms_on:
        return
    try:
        inviter_discord = await bot.fetch_user(inviter_discord_id)
        if auto_granted_text:
            body = (
                f"🎉 **Referral Milestone Reached!**\n"
                f"Your invitee **{invitee_name}** has completed the 25-pack requirement.\n"
                f"You reached **{completed_count} completed invite(s)** and automatically received: {auto_granted_text}!"
            )
        else:
            body = (
                f"🎉 **Referral Milestone Reached!**\n"
                f"Your invitee **{invitee_name}** has completed the 25-pack requirement.\n"
                f"You reached **{completed_count} completed invite(s)** and are eligible for **{reward_label}**!\n\n"
                f"**Please open a ticket in our support server to claim your reward.**"
            )
        await inviter_discord.send(body)
    except Exception:
        pass


class PlayerPickView(discord.ui.View):
    """Interactive owner-locked picker for 3-4 card animated Player Picks."""

    def __init__(
        self,
        bot,
        owner_discord_id: int,
        pending_pick_id: int,
        pack_name: str,
        offered_cards: list[tuple[CardTemplate, str]],
    ):
        super().__init__(timeout=120)
        self.bot = bot
        self.owner_discord_id = owner_discord_id
        self.pending_pick_id = pending_pick_id
        self.pack_name = pack_name
        self.offered_cards = offered_cards  # [(CardTemplate, refractor), ...]
        self.message: discord.Message | None = None
        self._claimed = False

        for idx, (card, ref) in enumerate(offered_cards):
            ref_icon = ""
            if ref == "GOLD":
                ref_icon = " 🟡"
            elif ref == "BLACK":
                ref_icon = " 🖤"
            elif ref == "RAINBOW":
                ref_icon = " 🌈"
            elif ref == "RED":
                ref_icon = " 🔴"

            label = f"#{idx + 1} {card.name} ({card.ovr}){ref_icon}"[:80]
            style = (
                discord.ButtonStyle.success
                if card.ovr >= 91 or ref != "NONE"
                else discord.ButtonStyle.primary
            )
            btn = discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"ppick_{pending_pick_id}_{idx}",
            )
            btn.callback = self._make_callback(idx)
            self.add_item(btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if hasattr(self.bot, "blacklist_check"):
            if not await self.bot.blacklist_check(interaction):
                return False
        if interaction.user.id != self.owner_discord_id:
            await interaction.response.send_message(
                "Only the owner of this Player Pick can choose a card!",
                ephemeral=True,
            )
            return False
        return True

    def _disable_all(self):
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    def _make_callback(self, idx: int):
        async def _cb(interaction: discord.Interaction):
            if self._claimed:
                return await interaction.response.send_message(
                    "You have already claimed a card from this Player Pick!",
                    ephemeral=True,
                )
            self._claimed = True
            await interaction.response.defer()

            card, ref = self.offered_cards[idx]

            @sync_to_async
            def _claim_atomic():
                with transaction.atomic():
                    pending = (
                        PendingPlayerPick.objects.select_for_update(of=("self",))
                        .select_related("user")
                        .filter(id=self.pending_pick_id)
                        .first()
                    )
                    if not pending or pending.is_claimed:
                        return None, None, None
                    pending.is_claimed = True
                    pending.save(update_fields=["is_claimed"])

                    user = DiscordUser.objects.select_for_update().get(discord_id=pending.user_id)
                    new_card = UserCard.objects.create(owner=user, template_id=card.id, refractor=ref)
                    user.cards_collected = F("cards_collected") + 1
                    user.save(update_fields=["cards_collected"])
                    user.refresh_from_db(fields=["cards_collected", "total_packs_opened"])
                    return user, card, new_card

            try:
                user_obj, claimed_card, new_user_card = await _claim_atomic()
            except Exception:
                self._claimed = False
                return await interaction.followup.send(
                    "❌ Something went wrong claiming your card — please click the button again!",
                    ephemeral=True,
                )

            if not claimed_card:
                return await interaction.followup.send(
                    "This Player Pick was already claimed.", ephemeral=True
                )

            self._disable_all()
            if self.message:
                try:
                    await self.message.edit(view=self)
                except Exception:
                    pass

            try:
                await update_objective_progress(user_obj, ["open_pack", "claim_card"])
            except Exception:
                pass
            try:
                await _log_pack_catch(interaction, claimed_card, ref)
            except Exception:
                pass

            img_buf = await asyncio.to_thread(generate_card_image, claimed_card, ref)
            file = discord.File(fp=img_buf, filename=f"pick_{claimed_card.id}.png")
            ref_txt = f"\n✨ **Refractor:** {REFRACTOR_LABELS[ref]}" if ref != "NONE" else ""
            card_id_txt = f" (`#{new_user_card.card_id}`)" if new_user_card else ""
            embed = discord.Embed(
                title=f"🎁 {self.pack_name} — Card Claimed!",
                description=f"You chose **{claimed_card.display_name}**{card_id_txt} ({claimed_card.ovr} OVR • {claimed_card.position})!{ref_txt}",
                color=discord.Color.gold() if claimed_card.ovr >= 90 else discord.Color.green(),
            )
            embed.set_image(url=f"attachment://pick_{claimed_card.id}.png")
            embed.set_footer(text=f"OVR: {claimed_card.ovr} | Rarity: {claimed_card.rarity}")
            await interaction.followup.send(file=file, embed=embed)
            self.stop()

        return _cb

    async def on_timeout(self):
        if self._claimed:
            return
        self._claimed = True

        # Auto-claim the highest OVR card so the player never loses a deducted pack
        best_idx = max(
            range(len(self.offered_cards)),
            key=lambda i: (self.offered_cards[i][0].ovr, self.offered_cards[i][1] != "NONE"),
        )
        card, ref = self.offered_cards[best_idx]

        @sync_to_async
        def _auto_claim():
            with transaction.atomic():
                pending = (
                    PendingPlayerPick.objects.select_for_update(of=("self",))
                    .select_related("user")
                    .filter(id=self.pending_pick_id)
                    .first()
                )
                if not pending or pending.is_claimed:
                    return None
                pending.is_claimed = True
                pending.save(update_fields=["is_claimed"])

                user = DiscordUser.objects.select_for_update().get(discord_id=pending.user_id)
                UserCard.objects.create(owner=user, template_id=card.id, refractor=ref)
                user.cards_collected = F("cards_collected") + 1
                user.save(update_fields=["cards_collected"])
                return user

        user_obj = await _auto_claim()
        self._disable_all()
        if user_obj:
            try:
                await update_objective_progress(user_obj, ["open_pack", "claim_card"])
            except Exception:
                pass
        if self.message:
            try:
                await self.message.edit(
                    content=f"⏰ Time's up! Auto-claimed the highest OVR card: **{card.display_name}** ({card.ovr} OVR).",
                    view=self,
                )
            except Exception:
                pass


class PackCog(commands.Cog, name="Packs"):
    def __init__(self, bot):
        self.bot = bot
        self.weekly_pack_distribution.start()

    def cog_unload(self):
        self.weekly_pack_distribution.cancel()

    @tasks.loop(hours=6)
    async def weekly_pack_distribution(self):
        """Periodically grant configured non-event weekly packs to users in the background."""
        try:
            has_weekly = await Pack.objects.filter(
                is_weekly_grant=True, is_event_pack=False
            ).aexists()
            if not has_weekly:
                return
            async for user in DiscordUser.objects.all():
                await check_and_grant_weekly_packs(user)
        except Exception:
            pass

    @weekly_pack_distribution.before_loop
    async def before_weekly_pack_distribution(self):
        await self.bot.wait_until_ready()

    async def open_player_pick(
        self,
        interaction: discord.Interaction,
        user: DiscordUser,
        pack_obj: Pack,
        card_filter_type=None,
        cooldown_days=None,
        event_name_filter=None,
        min_ovr_filter=None,
        max_ovr_filter=None,
    ):
        """Opens or resumes an animated 3-4 card Player Pick."""
        await sync_to_async(retire_expired_events)()

        category = pack_obj.rate_config_category or "PACK"
        if card_filter_type is None and pack_obj.card_type_filter != "ANY":
            card_filter_type = pack_obj.card_type_filter
        if event_name_filter is None and pack_obj.event_name_filter:
            event_name_filter = pack_obj.event_name_filter
        if min_ovr_filter is None and pack_obj.min_ovr_filter is not None:
            min_ovr_filter = pack_obj.min_ovr_filter
        if max_ovr_filter is None and pack_obj.max_ovr_filter is not None:
            max_ovr_filter = pack_obj.max_ovr_filter

        pick_count = max(2, min(5, getattr(pack_obj, "pick_choices", 3) or 3))

        @sync_to_async
        def _prepare_or_resume_pick():
            now = timezone.now()
            with transaction.atomic():
                locked_user = DiscordUser.objects.select_for_update().get(discord_id=user.discord_id)

                # Anti-reroll: resume any existing unclaimed pick for this user+pack
                existing = (
                    PendingPlayerPick.objects.select_for_update()
                    .filter(user=locked_user, pack=pack_obj, is_claimed=False)
                    .order_by("-created_at")
                    .first()
                )
                if existing and existing.offered_cards:
                    t_ids = [entry["template_id"] for entry in existing.offered_cards]
                    t_map = {t.id: t for t in CardTemplate.objects.filter(id__in=t_ids)}
                    restored = []
                    for entry in existing.offered_cards:
                        tpl = t_map.get(entry["template_id"])
                        if tpl:
                            restored.append((tpl, entry.get("refractor", "NONE")))
                    if restored:
                        return "resumed", existing.id, restored, locked_user.total_packs_opened

                # Deduct stashed pack atomically
                user_pack = (
                    UserPack.objects.select_for_update()
                    .filter(user=locked_user, pack=pack_obj)
                    .first()
                )
                used_stash = bool(user_pack and user_pack.stash_count > 0)

                if not used_stash:
                    if cooldown_days:
                        last_redeem = user_pack.last_opened_at if user_pack else None
                        if last_redeem and now < last_redeem + timedelta(days=cooldown_days):
                            return "cooldown", (last_redeem + timedelta(days=cooldown_days)) - now, None, 0
                    else:
                        return "no_stash", None, None, 0

                # Locked Decision #1: stashed event picks can pull retired cards of that event
                allow_unob = bool(used_stash and event_name_filter)
                rolled_templates = pick_random_cards(
                    category,
                    count=pick_count,
                    card_type_filter=card_filter_type,
                    event_name_filter=event_name_filter,
                    min_ovr_filter=min_ovr_filter,
                    max_ovr_filter=max_ovr_filter,
                    allow_unobtainable=allow_unob,
                )
                if not rolled_templates:
                    return "no_cards", None, None, 0

                offered = [(tpl, roll_refractor()) for tpl in rolled_templates]
                payload = [
                    {"template_id": tpl.id, "refractor": ref} for tpl, ref in offered
                ]
                pending = PendingPlayerPick.objects.create(
                    user=locked_user,
                    pack=pack_obj,
                    offered_cards=payload,
                )

                if used_stash:
                    user_pack.stash_count = F("stash_count") - 1
                    user_pack.last_opened_at = now
                    user_pack.save(update_fields=["stash_count", "last_opened_at"])
                elif user_pack:
                    user_pack.last_opened_at = now
                    user_pack.save(update_fields=["last_opened_at"])
                else:
                    UserPack.objects.create(
                        user=locked_user, pack=pack_obj, stash_count=0, last_opened_at=now
                    )

                locked_user.total_packs_opened = F("total_packs_opened") + 1
                locked_user.save(update_fields=["total_packs_opened"])
                locked_user.refresh_from_db(fields=["total_packs_opened"])
                return "created", pending.id, offered, locked_user.total_packs_opened

        status, payload, offered, total_opened = await _prepare_or_resume_pick()

        if status == "no_stash":
            msg = f"You don't have any **{pack_obj.name}** in your wallet! Check `/pack_wallet`."
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
            return
        if status == "cooldown":
            rem = payload
            total_hours = int(rem.total_seconds()) // 3600
            days, hours = divmod(total_hours, 24)
            minutes = (int(rem.total_seconds()) % 3600) // 60
            wait_str = f"**{days}d {hours}h {minutes}m**" if days > 0 else f"**{hours}h {minutes}m**"
            msg = f"You need to wait {wait_str} before opening another **{pack_obj.name}**!"
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
            return
        if status == "no_cards":
            msg = "No eligible cards available for this Player Pick yet!"
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
            return

        if not interaction.response.is_done():
            await interaction.response.defer()

        if status == "created":
            await _check_referral_milestone(self.bot, user.discord_id, total_opened)

        pending_id = payload
        gif_buf = await asyncio.to_thread(
            generate_player_pick_gif,
            offered,
            f"{pack_obj.name} — Pick 1 of {len(offered)}",
        )
        file = discord.File(fp=gif_buf, filename=f"player_pick_{pending_id}.gif")

        lines = []
        for idx, (card, ref) in enumerate(offered, start=1):
            ref_tag = f" • {REFRACTOR_LABELS[ref]}" if ref != "NONE" else ""
            unob_tag = " 🚫" if getattr(card, "is_unobtainable", False) else ""
            lines.append(
                f"**#{idx}. {card.display_name}**{unob_tag} — **{card.ovr} OVR** • `{card.position}` • {card.rarity}{ref_tag}"
            )

        resumed_note = "\n*(Resumed your pending unclaimed Player Pick)*" if status == "resumed" else ""
        embed = discord.Embed(
            title=f"✨ {pack_obj.name} — Choose 1 of {len(offered)}!",
            description="\n".join(lines) + resumed_note,
            color=discord.Color.gold(),
        )
        embed.set_image(url=f"attachment://player_pick_{pending_id}.gif")
        embed.set_footer(text="Click a button below within 2 minutes to claim your player! (Auto-claims highest OVR on timeout)")

        view = PlayerPickView(
            bot=self.bot,
            owner_discord_id=interaction.user.id,
            pending_pick_id=pending_id,
            pack_name=pack_obj.name,
            offered_cards=offered,
        )
        msg = await interaction.followup.send(file=file, embed=embed, view=view, wait=True)
        view.message = msg

    async def open_pack(
        self,
        interaction: discord.Interaction,
        pack_type,
        card_filter_type=None,
        cooldown_days=None,
        event_name_filter=None,
        min_ovr_filter=None,
        max_ovr_filter=None,
        amount: int = 1,
    ):
        await sync_to_async(retire_expired_events)()

        user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id, defaults={"username": interaction.user.name}
        )

        pack_obj = await Pack.objects.filter(
            models.Q(code__iexact=pack_type) | models.Q(name__iexact=pack_type)
        ).afirst()

        # Route Player Pick packs to the animated 3-4 card picker (1 interactive pick at a time)
        if pack_obj and getattr(pack_obj, "is_player_pick", False):
            return await self.open_player_pick(
                interaction,
                user=user,
                pack_obj=pack_obj,
                card_filter_type=card_filter_type,
                cooldown_days=cooldown_days,
                event_name_filter=event_name_filter,
                min_ovr_filter=min_ovr_filter,
                max_ovr_filter=max_ovr_filter,
            )

        requested_amount = max(1, min(10, int(amount or 1)))
        category = "PACK_PREMIUM" if str(pack_type).lower() == "premium" else "PACK"
        eff_card_filter = card_filter_type
        eff_event_filter = event_name_filter
        eff_min_ovr = min_ovr_filter
        eff_max_ovr = max_ovr_filter

        if pack_obj:
            if pack_obj.rate_config_category:
                category = pack_obj.rate_config_category
            if eff_card_filter is None and pack_obj.card_type_filter != "ANY":
                eff_card_filter = pack_obj.card_type_filter
            if eff_event_filter is None and pack_obj.event_name_filter:
                eff_event_filter = pack_obj.event_name_filter
            if eff_min_ovr is None and pack_obj.min_ovr_filter is not None:
                eff_min_ovr = pack_obj.min_ovr_filter
            if eff_max_ovr is None and pack_obj.max_ovr_filter is not None:
                eff_max_ovr = pack_obj.max_ovr_filter

        last_redeem_attr = f"last_pack_{pack_type}"

        @sync_to_async
        def _execute_open_atomic():
            now = timezone.now()
            with transaction.atomic():
                locked_user = DiscordUser.objects.select_for_update().get(discord_id=user.discord_id)
                prev_total = locked_user.total_packs_opened
                user_pack = None
                used_stash = False
                if pack_obj:
                    user_pack = (
                        UserPack.objects.select_for_update()
                        .filter(user=locked_user, pack=pack_obj)
                        .first()
                    )
                    if user_pack and user_pack.stash_count > 0:
                        used_stash = True

                # Cooldown check (stashed wallet packs bypass cooldown)
                last_redeem = getattr(locked_user, last_redeem_attr, None)
                if last_redeem is None and user_pack and user_pack.last_opened_at:
                    last_redeem = user_pack.last_opened_at

                if not used_stash and cooldown_days and last_redeem:
                    if now < last_redeem + timedelta(days=cooldown_days):
                        return "cooldown", (last_redeem + timedelta(days=cooldown_days)) - now, [], prev_total, prev_total
                elif not used_stash and cooldown_days is None:
                    return "no_stash", None, [], prev_total, prev_total

                # Multi-pack only uses available stash count; cooldown-based opens always open 1
                actual_count = min(requested_amount, user_pack.stash_count) if (used_stash and user_pack) else 1

                # Locked Decision #1: stashed old event packs honor earned event cards
                allow_unob = bool(used_stash and eff_event_filter)
                pulls: list[tuple[CardTemplate, str]] = []
                for _ in range(actual_count):
                    c = pick_random_card(
                        category,
                        card_type_filter=eff_card_filter,
                        event_name_filter=eff_event_filter,
                        min_ovr_filter=eff_min_ovr,
                        max_ovr_filter=eff_max_ovr,
                        allow_unobtainable=allow_unob,
                    )
                    if c:
                        pulls.append((c, roll_refractor()))

                if not pulls:
                    return "no_cards", None, [], prev_total, prev_total

                opened_n = len(pulls)
                for c, ref in pulls:
                    UserCard.objects.create(owner=locked_user, template=c, refractor=ref)

                if used_stash and user_pack:
                    user_pack.stash_count = F("stash_count") - opened_n
                    user_pack.last_opened_at = now
                    user_pack.save(update_fields=["stash_count", "last_opened_at"])
                else:
                    if hasattr(locked_user, last_redeem_attr):
                        setattr(locked_user, last_redeem_attr, now)
                    elif user_pack:
                        user_pack.last_opened_at = now
                        user_pack.save(update_fields=["last_opened_at"])

                locked_user.cards_collected = F("cards_collected") + opened_n
                locked_user.total_packs_opened = F("total_packs_opened") + opened_n
                update_fields = ["cards_collected", "total_packs_opened"]
                if not used_stash and hasattr(locked_user, last_redeem_attr):
                    update_fields.append(last_redeem_attr)
                locked_user.save(update_fields=update_fields)
                locked_user.refresh_from_db(fields=["cards_collected", "total_packs_opened"])
                return "ok", locked_user, pulls, prev_total, locked_user.total_packs_opened

        status, info, pulls, prev_opened, total_opened = await _execute_open_atomic()

        if status == "cooldown":
            remaining = info
            total_hours = int(remaining.total_seconds()) // 3600
            days, hours = divmod(total_hours, 24)
            minutes = (int(remaining.total_seconds()) % 3600) // 60
            pack_label = pack_obj.name if pack_obj else pack_type
            if days > 0:
                msg = f"You need to wait **{days}d {hours}h {minutes}m** before opening another {pack_label} pack!"
            else:
                msg = f"You need to wait **{hours}h {minutes}m** before opening another {pack_label} pack!"
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
            return

        if status == "no_stash":
            pack_label = pack_obj.name if pack_obj else pack_type
            msg = f"You don't have any **{pack_label}** packs left in your wallet!"
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
            return

        if status == "no_cards":
            msg = "No cards available in this pack category yet!"
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
            return

        if not interaction.response.is_done():
            await interaction.response.defer()

        locked_user = info
        opened_n = len(pulls)
        await update_objective_progress(locked_user, ["open_pack", "claim_card"], amount=opened_n)
        await _check_referral_milestone(self.bot, locked_user.discord_id, total_opened, prev_packs_opened=prev_opened)

        pack_title = pack_obj.name if pack_obj else f"{str(pack_type).capitalize()} Pack"

        if opened_n == 1:
            card, rolled_ref = pulls[0]
            await _log_pack_catch(interaction, card, rolled_ref)
            image_buffer = await asyncio.to_thread(generate_card_image, card, rolled_ref)
            filename = f"pack_{card.id}.png"
            file = discord.File(fp=image_buffer, filename=filename)

            ref_line = f"\n✨ **Refractor Pull:** {REFRACTOR_LABELS[rolled_ref]}" if rolled_ref != "NONE" else ""
            embed = discord.Embed(
                title=f"New {pack_title} Opened!",
                description=f"You got **{card.display_name}**!{ref_line}",
                color=discord.Color.gold() if rolled_ref != "NONE" or card.ovr >= 90 else discord.Color.blue(),
            )
            embed.set_image(url=f"attachment://{filename}")
            embed.set_footer(text=f"OVR: {card.ovr} | Rarity: {card.rarity}")
            await interaction.followup.send(file=file, embed=embed)
        else:
            # Multi-pack summary sorted by OVR + highlight image of best pull
            sorted_pulls = sorted(
                pulls,
                key=lambda x: ((x[0].ovr or 0), x[1] != "NONE"),
                reverse=True,
            )
            best_card, best_ref = sorted_pulls[0]
            await _log_pack_catch(interaction, best_card, best_ref)

            lines = []
            for idx, (c, r) in enumerate(sorted_pulls, 1):
                ref_tag = f" • {REFRACTOR_LABELS[r]}" if r != "NONE" else ""
                star = " 🌟" if idx == 1 else ""
                lines.append(
                    f"**{idx}. {c.display_name}**{star} — **{c.ovr} OVR** • `{c.position}` • {c.rarity}{ref_tag}"
                )

            image_buffer = await asyncio.to_thread(generate_card_image, best_card, best_ref)
            filename = f"pack_best_{best_card.id}.png"
            file = discord.File(fp=image_buffer, filename=filename)

            embed = discord.Embed(
                title=f"🎉 Opened {opened_n}x {pack_title}!",
                description="\n".join(lines)[:4000],
                color=discord.Color.gold() if (best_card.ovr or 0) >= 90 or best_ref != "NONE" else discord.Color.blue(),
            )
            embed.set_image(url=f"attachment://{filename}")
            embed.set_footer(text=f"Walkout Highlight: {best_card.display_name} ({best_card.ovr} OVR • {best_card.rarity})")
            await interaction.followup.send(file=file, embed=embed)

    @app_commands.command(
        name="pack_daily", description="Pack a daily base player card"
    )
    async def pack_daily(self, interaction: discord.Interaction):
        await self.open_pack(
            interaction, "daily", card_filter_type="BASE", cooldown_days=1
        )

    @app_commands.command(name="pack_weekly", description="Pack a weekly icon card")
    async def pack_weekly(self, interaction: discord.Interaction):
        await self.open_pack(
            interaction, "weekly", card_filter_type="ICON", cooldown_days=7
        )

    @app_commands.command(
        name="pack_premium",
        description="Pack a random icon or event card (Every 2 days)",
    )
    async def pack_premium(self, interaction: discord.Interaction):
        user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id, defaults={"username": interaction.user.name}
        )

        has_premium_role = False
        if not user.is_premium and isinstance(interaction.user, discord.Member):
            from core.models import PremiumRole
            premium_role_ids = set()
            async for pr in PremiumRole.objects.all():
                premium_role_ids.add(pr.role_id)
            has_premium_role = any(
                role.id in premium_role_ids for role in interaction.user.roles
            )

        if not user.is_premium and not has_premium_role:
            await interaction.response.send_message(
                "This pack is only for Premium members!", ephemeral=True
            )
            return
        await self.open_pack(
            interaction, "premium", card_filter_type=["ICON", "EVENT"], cooldown_days=2
        )

    @app_commands.command(name="promo", description="Enter a promo code for a reward")
    async def promo(self, interaction: discord.Interaction, code: str):
        await interaction.response.defer(ephemeral=False)

        user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id, defaults={"username": interaction.user.name}
        )

        @sync_to_async
        def _redeem_atomic():
            now = timezone.now()
            with transaction.atomic():
                promo = (
                    PromoCode.objects.select_for_update(of=("self",))
                    .select_related("reward_card", "reward_pack", "reward_logo", "reward_manager")
                    .filter(code=code)
                    .first()
                )
                if not promo:
                    return "invalid", None
                if promo.expires_at and promo.expires_at < now:
                    return "expired", None
                if promo.uses >= promo.max_uses:
                    return "max_uses", None

                locked_user = DiscordUser.objects.select_for_update().get(discord_id=user.discord_id)

                # Claim redemption record FIRST (unique_together prevents double-redeem race)
                try:
                    PromoCodeRedemption.objects.create(user=locked_user, promo_code=promo)
                except IntegrityError:
                    return "already_used", None

                if promo.reward_type == "POINTS":
                    locked_user.points = F("points") + promo.reward_points
                    locked_user.save(update_fields=["points"])
                    promo.uses = F("uses") + 1
                    promo.save(update_fields=["uses"])
                    return "POINTS", promo.reward_points

                elif promo.reward_type == "CARD":
                    card_template = promo.reward_card
                    if not card_template:
                        raise ValueError("NO_CARD_ASSIGNED")
                    UserCard.objects.create(owner=locked_user, template=card_template)
                    locked_user.cards_collected = F("cards_collected") + 1
                    locked_user.save(update_fields=["cards_collected"])
                    promo.uses = F("uses") + 1
                    promo.save(update_fields=["uses"])
                    return "CARD", card_template

                elif promo.reward_type == "LOGO":
                    logo_obj = promo.reward_logo
                    if not logo_obj:
                        raise ValueError("NO_LOGO_ASSIGNED")
                    qty = max(1, getattr(promo, "reward_pack_amount", 1) or 1)
                    for _ in range(qty):
                        UserOwnedLogo.objects.create(user=locked_user, logo=logo_obj)
                    if not UserLogo.objects.filter(owner=locked_user).exists():
                        UserLogo.objects.create(owner=locked_user, logo=logo_obj)
                    promo.uses = F("uses") + 1
                    promo.save(update_fields=["uses"])
                    return "LOGO", (logo_obj, qty)

                elif promo.reward_type == "MANAGER":
                    mgr_obj = promo.reward_manager
                    if not mgr_obj:
                        raise ValueError("NO_MANAGER_ASSIGNED")
                    qty = max(1, getattr(promo, "reward_pack_amount", 1) or 1)
                    for _ in range(qty):
                        UserOwnedManager.objects.create(user=locked_user, manager=mgr_obj)
                    if not UserManager.objects.filter(owner=locked_user).exists():
                        UserManager.objects.create(owner=locked_user, manager=mgr_obj)
                    promo.uses = F("uses") + 1
                    promo.save(update_fields=["uses"])
                    return "MANAGER", (mgr_obj, qty)

                elif promo.reward_type == "PACK_CUSTOM" or (
                    promo.reward_type.startswith("PACK_") and promo.reward_pack_id
                ):
                    amount = max(1, getattr(promo, "reward_pack_amount", 1) or 1)
                    if promo.reward_pack:
                        up, _ = UserPack.objects.select_for_update().get_or_create(
                            user=locked_user, pack=promo.reward_pack
                        )
                        up.stash_count = F("stash_count") + amount
                        up.save(update_fields=["stash_count"])
                        up.refresh_from_db(fields=["stash_count"])
                        promo.uses = F("uses") + 1
                        promo.save(update_fields=["uses"])
                        return "PACK_WALLET", (promo.reward_pack.name, amount, up.stash_count)

                    category = getattr(promo, "custom_pack_rate_category", None) or "PACK"
                    type_filter = (
                        promo.custom_pack_card_type
                        if getattr(promo, "custom_pack_card_type", "ANY") != "ANY"
                        else None
                    )
                    event_filter = getattr(promo, "custom_pack_event", None) or None
                    min_ovr = getattr(promo, "custom_pack_min_ovr", None)
                    max_ovr = getattr(promo, "custom_pack_max_ovr", None)

                    pulled_cards = []
                    for _ in range(amount):
                        c = pick_random_card(
                            category,
                            card_type_filter=type_filter,
                            event_name_filter=event_filter,
                            min_ovr_filter=min_ovr,
                            max_ovr_filter=max_ovr,
                        )
                        if c:
                            pulled_cards.append((c, roll_refractor()))

                    if not pulled_cards:
                        raise ValueError("NO_CUSTOM_CARDS")

                    for c, ref in pulled_cards:
                        UserCard.objects.create(owner=locked_user, template=c, refractor=ref)
                    locked_user.cards_collected = F("cards_collected") + len(pulled_cards)
                    locked_user.save(update_fields=["cards_collected"])
                    promo.uses = F("uses") + 1
                    promo.save(update_fields=["uses"])
                    return "PACK_CUSTOM_CARDS", pulled_cards

                elif promo.reward_type.startswith("PACK_"):
                    pack_category = promo.reward_type[5:].lower()
                    pack_obj = Pack.objects.filter(code=pack_category).first()
                    category = (
                        pack_obj.rate_config_category
                        if pack_obj and pack_obj.rate_config_category
                        else "PACK"
                    )
                    type_filter = (
                        pack_obj.card_type_filter
                        if pack_obj and pack_obj.card_type_filter != "ANY"
                        else None
                    )
                    event_filter = pack_obj.event_name_filter if pack_obj else None
                    min_ovr = pack_obj.min_ovr_filter if pack_obj else None
                    max_ovr = pack_obj.max_ovr_filter if pack_obj else None

                    if not pack_obj:
                        if pack_category == "daily":
                            type_filter = "BASE"
                        elif pack_category == "weekly":
                            type_filter = "ICON"
                        elif pack_category == "event":
                            type_filter = "EVENT"
                        elif pack_category == "premium":
                            type_filter = ["ICON", "EVENT"]
                            category = "PACK_PREMIUM"

                    card = pick_random_card(
                        category,
                        card_type_filter=type_filter,
                        event_name_filter=event_filter,
                        min_ovr_filter=min_ovr,
                        max_ovr_filter=max_ovr,
                    )
                    if not card:
                        raise ValueError("NO_PACK_CARDS")

                    ref = roll_refractor()
                    UserCard.objects.create(owner=locked_user, template=card, refractor=ref)
                    locked_user.cards_collected = F("cards_collected") + 1
                    locked_user.save(update_fields=["cards_collected"])
                    promo.uses = F("uses") + 1
                    promo.save(update_fields=["uses"])
                    return "PACK_SINGLE", (pack_category, card, ref)

                else:
                    raise ValueError("UNKNOWN_TYPE")

        try:
            res_type, data = await _redeem_atomic()
        except ValueError as e:
            err_code = str(e)
            err_map = {
                "NO_CARD_ASSIGNED": "This promo code has no card assigned!",
                "NO_LOGO_ASSIGNED": "This promo code has no club logo assigned!",
                "NO_MANAGER_ASSIGNED": "This promo code has no manager assigned!",
                "NO_CUSTOM_CARDS": "No cards available matching this custom promo pack!",
                "NO_PACK_CARDS": "No cards available for this promo!",
                "UNKNOWN_TYPE": "Unknown reward type for this promo code.",
            }
            return await interaction.followup.send(
                err_map.get(err_code, "Failed to redeem promo code."), ephemeral=True
            )

        if res_type == "invalid":
            return await interaction.followup.send("Invalid promo code!", ephemeral=True)
        if res_type == "expired":
            return await interaction.followup.send("This promo code has expired!", ephemeral=True)
        if res_type == "max_uses":
            return await interaction.followup.send(
                "This promo code has reached its maximum uses!", ephemeral=True
            )
        if res_type == "already_used":
            return await interaction.followup.send(
                "You have already redeemed this promo code!", ephemeral=True
            )

        if res_type == "POINTS":
            await interaction.followup.send(
                f"🎁 Promo code redeemed! You received **{data} points**.",
                ephemeral=True,
            )
        elif res_type == "CARD":
            card_template = data
            image_buffer = await asyncio.to_thread(generate_card_image, card_template)
            fname = f"promo_{card_template.id}.png"
            file = discord.File(fp=image_buffer, filename=fname)
            embed = discord.Embed(
                title="Promo Code Redeemed!",
                description=f"You received a specific card: **{card_template.display_name}**!",
                color=discord.Color.green(),
            )
            embed.set_image(url=f"attachment://{fname}")
            embed.set_footer(text=f"OVR: {card_template.ovr} | Rarity: {card_template.rarity}")
            await interaction.followup.send(file=file, embed=embed)
        elif res_type == "LOGO":
            logo_obj, qty = data
            image_buffer = await asyncio.to_thread(generate_logo_image, logo_obj)
            fname = f"promo_logo_{logo_obj.id}.png"
            file = discord.File(fp=image_buffer, filename=fname)
            qty_txt = f"**{qty}x** " if qty > 1 else ""
            embed = discord.Embed(
                title="🛡️ Promo Code Redeemed: Club Logo!",
                description=f"You received {qty_txt}**{logo_obj.name}** ({logo_obj.rarity})!\nUse `/logos` or `/logo equip` to equip it.",
                color=discord.Color.gold(),
            )
            embed.set_image(url=f"attachment://{fname}")
            await interaction.followup.send(file=file, embed=embed)
        elif res_type == "MANAGER":
            mgr_obj, qty = data
            image_buffer = await asyncio.to_thread(generate_manager_image, mgr_obj)
            fname = f"promo_mgr_{mgr_obj.id}.png"
            file = discord.File(fp=image_buffer, filename=fname)
            qty_txt = f"**{qty}x** " if qty > 1 else ""
            embed = discord.Embed(
                title="👔 Promo Code Redeemed: Manager!",
                description=f"You received {qty_txt}**{mgr_obj.name}** ({mgr_obj.rarity})!\nUse `/managers` or `/manager equip` to equip them.",
                color=discord.Color.gold(),
            )
            embed.set_image(url=f"attachment://{fname}")
            await interaction.followup.send(file=file, embed=embed)
        elif res_type == "PACK_WALLET":
            pack_name, amount, new_stash = data
            embed = discord.Embed(
                title="🎁 Promo Code Redeemed!",
                description=(
                    f"You received **{amount}x {pack_name}** in your Pack Wallet!\n"
                    f"You now have **{new_stash}x** stashed.\n\n"
                    f"Use `/pack_wallet` to open your pack(s) anytime!"
                ),
                color=discord.Color.green(),
            )
            await interaction.followup.send(embed=embed)
        elif res_type == "PACK_CUSTOM_CARDS":
            pulled_cards = data
            if len(pulled_cards) == 1:
                card, ref = pulled_cards[0]
                image_buffer = await asyncio.to_thread(generate_card_image, card, ref)
                fname = f"promo_{card.id}.png"
                file = discord.File(fp=image_buffer, filename=fname)
                ref_line = f"\n✨ **Refractor:** {REFRACTOR_LABELS[ref]}" if ref != "NONE" else ""
                embed = discord.Embed(
                    title="🎁 Promo Code Redeemed: Custom Pack!",
                    description=f"You got **{card.display_name}**!{ref_line}",
                    color=discord.Color.green(),
                )
                embed.set_image(url=f"attachment://{fname}")
                embed.set_footer(text=f"OVR: {card.ovr} | Rarity: {card.rarity}")
                await interaction.followup.send(file=file, embed=embed)
            else:
                lines = [
                    f"• **{c.display_name}** ({c.ovr} OVR • {c.rarity}"
                    + (f" • {REFRACTOR_LABELS[r]}" if r != "NONE" else "")
                    + ")"
                    for c, r in pulled_cards
                ]
                embed = discord.Embed(
                    title=f"🎁 Promo Code Redeemed: Custom Pack ({len(pulled_cards)}x)!",
                    description="\n".join(lines)[:4000],
                    color=discord.Color.green(),
                )
                await interaction.followup.send(embed=embed)
        elif res_type == "PACK_SINGLE":
            pack_category, card, ref = data
            image_buffer = await asyncio.to_thread(generate_card_image, card, ref)
            fname = f"promo_{card.id}.png"
            file = discord.File(fp=image_buffer, filename=fname)
            ref_line = f"\n✨ **Refractor:** {REFRACTOR_LABELS[ref]}" if ref != "NONE" else ""
            embed = discord.Embed(
                title=f"Promo Code Redeemed: {pack_category.capitalize()} Pack!",
                description=f"You got **{card.display_name}**!{ref_line}",
                color=discord.Color.green(),
            )
            embed.set_image(url=f"attachment://{fname}")
            embed.set_footer(text=f"OVR: {card.ovr} | Rarity: {card.rarity}")
            await interaction.followup.send(file=file, embed=embed)

    async def pack_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id, defaults={"username": interaction.user.name}
        )
        await check_and_grant_weekly_packs(user)

        @sync_to_async
        def get_choices():
            user_packs = {
                up.pack_id: up.stash_count
                for up in UserPack.objects.filter(user=user, stash_count__gt=0)
            }
            pending_pack_ids = set(
                PendingPlayerPick.objects.filter(user=user, is_claimed=False)
                .values_list("pack_id", flat=True)
            )
            qs = Pack.objects.all()
            if current:
                qs = qs.filter(
                    models.Q(name__icontains=current) | models.Q(code__icontains=current)
                )
            packs = list(qs)
            choices = []
            for p in packs:
                count = user_packs.get(p.id, 0)
                has_pending = p.id in pending_pack_ids
                # Hide event-exclusive packs the user does not own and has no pending pick for
                if p.is_event_pack and count == 0 and not has_pending:
                    continue
                pick_tag = " [PICK]" if getattr(p, "is_player_pick", False) else ""
                if has_pending:
                    label = f"{p.name}{pick_tag} (⏳ Resume Pick!)"
                elif count > 0:
                    label = f"{p.name}{pick_tag} ({count}x available)"
                else:
                    label = f"{p.name}{pick_tag} (0 in wallet)"
                choices.append(app_commands.Choice(name=label[:100], value=p.code))
                if len(choices) >= 25:
                    break
            return choices

        return await get_choices()

    @app_commands.command(
        name="pack_open", description="Open one or multiple stashed packs from your wallet by name"
    )
    @app_commands.describe(
        pack_name="Name of the pack in your wallet",
        amount="How many packs to open at once (1–10; Player Picks open 1 at a time)",
    )
    @app_commands.autocomplete(pack_name=pack_autocomplete)
    async def pack_open(
        self,
        interaction: discord.Interaction,
        pack_name: str,
        amount: app_commands.Range[int, 1, 10] = 1,
    ):
        user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id, defaults={"username": interaction.user.name}
        )

        await check_and_grant_weekly_packs(user)

        pack_obj = await Pack.objects.filter(
            models.Q(code__iexact=pack_name) | models.Q(name__iexact=pack_name)
        ).afirst()
        if not pack_obj:
            return await interaction.response.send_message("Pack not found!", ephemeral=True)

        # Allow resuming an unclaimed PendingPlayerPick even if stash_count is now 0
        has_pending = False
        if getattr(pack_obj, "is_player_pick", False):
            has_pending = await PendingPlayerPick.objects.filter(
                user=user, pack=pack_obj, is_claimed=False
            ).aexists()

        if not has_pending:
            user_pack = await UserPack.objects.filter(user=user, pack=pack_obj).afirst()
            if not user_pack or user_pack.stash_count <= 0:
                return await interaction.response.send_message(
                    f"You don't have any **{pack_obj.name}** packs in your wallet! Check `/pack_wallet` to see your inventory.",
                    ephemeral=True,
                )

        c_filter = pack_obj.card_type_filter if pack_obj.card_type_filter != "ANY" else None

        await self.open_pack(
            interaction,
            pack_type=pack_obj.code,
            card_filter_type=c_filter,
            cooldown_days=None,
            event_name_filter=pack_obj.event_name_filter or None,
            min_ovr_filter=pack_obj.min_ovr_filter,
            max_ovr_filter=pack_obj.max_ovr_filter,
            amount=amount,
        )

    # ══════════════════════════════════════════════════════════
    #  /pack_wallet — View and open stashed packs & pending picks
    # ══════════════════════════════════════════════════════════

    @app_commands.command(
        name="pack_wallet", description="View your stashed packs and open them"
    )
    async def pack_wallet(self, interaction: discord.Interaction):
        user, _ = await DiscordUser.objects.aget_or_create(
            discord_id=interaction.user.id, defaults={"username": interaction.user.name}
        )

        await check_and_grant_weekly_packs(user)

        @sync_to_async
        def get_wallet_data():
            stashed = list(
                UserPack.objects.filter(user=user, stash_count__gt=0)
                .select_related("pack")
                .order_by("-stash_count")
            )
            pending = list(
                PendingPlayerPick.objects.filter(user=user, is_claimed=False)
                .select_related("pack")
                .order_by("-created_at")
            )
            return stashed, pending

        stashed, pending_picks = await get_wallet_data()

        if not stashed and not pending_picks:
            return await interaction.response.send_message(
                "📦 Your pack wallet is empty! Earn packs through Event SBCs, Star Pass, Daily Streaks, or admin grants.",
                ephemeral=True,
            )

        embed = discord.Embed(
            title="📦 Pack Wallet",
            description="Your stashed packs and Player Picks. Select one below to open or resume!",
            color=discord.Color.blue(),
        )

        seen_codes = set()
        options = []

        for pp in pending_picks:
            if not pp.pack or pp.pack.code in seen_codes:
                continue
            seen_codes.add(pp.pack.code)
            embed.add_field(
                name=f"⏳ {pp.pack.name} (Pending Pick!)",
                value="Unclaimed Player Pick waiting for your selection",
                inline=True,
            )
            options.append(
                discord.SelectOption(
                    label=f"⏳ Resume {pp.pack.name}"[:100],
                    description="Resume your unfinished Player Pick",
                    value=pp.pack.code,
                )
            )

        for up in stashed:
            pick_badge = "🎁 " if getattr(up.pack, "is_player_pick", False) else ""
            embed.add_field(
                name=f"{pick_badge}{up.pack.name}",
                value=f"**{up.stash_count}x** available",
                inline=True,
            )
            if up.pack.code not in seen_codes and len(options) < 25:
                seen_codes.add(up.pack.code)
                options.append(
                    discord.SelectOption(
                        label=f"{pick_badge}{up.pack.name} ({up.stash_count}x)"[:100],
                        description=f"Open one {up.pack.name}"[:100],
                        value=up.pack.code,
                    )
                )

        select = discord.ui.Select(
            placeholder="Choose a pack or pick to open...",
            options=options[:25],
        )

        cog_ref = self
        owner_id = interaction.user.id

        async def on_select(select_interaction: discord.Interaction):
            if select_interaction.user.id != owner_id:
                return await select_interaction.response.send_message(
                    "Only the wallet owner can open these packs.", ephemeral=True
                )
            pack_code = select.values[0]
            pack_obj = await Pack.objects.filter(code=pack_code).afirst()
            if not pack_obj:
                return await select_interaction.response.send_message("Pack not found!", ephemeral=True)

            has_pending = False
            if getattr(pack_obj, "is_player_pick", False):
                has_pending = await PendingPlayerPick.objects.filter(
                    user=user, pack=pack_obj, is_claimed=False
                ).aexists()

            if not has_pending:
                user_pack = await UserPack.objects.filter(
                    user=user, pack=pack_obj, stash_count__gt=0
                ).afirst()
                if not user_pack:
                    return await select_interaction.response.send_message(
                        "You don't have any of these packs left!", ephemeral=True
                    )

            c_filter = pack_obj.card_type_filter if pack_obj.card_type_filter != "ANY" else None

            # If player owns multiple of a regular pack, offer quick 1x / 5x / All (max 10) buttons!
            if not getattr(pack_obj, "is_player_pick", False) and not has_pending and user_pack and user_pack.stash_count > 1:
                avail = user_pack.stash_count
                max_open = min(10, avail)
                qty_view = discord.ui.View(timeout=60)

                def _make_qty_btn(qty: int, label: str, style: discord.ButtonStyle):
                    b = discord.ui.Button(label=label, style=style)

                    async def _cb(btn_it: discord.Interaction):
                        if btn_it.user.id != owner_id:
                            return await btn_it.response.send_message("Not your wallet.", ephemeral=True)
                        for ch in qty_view.children:
                            if isinstance(ch, discord.ui.Button):
                                ch.disabled = True
                        await cog_ref.open_pack(
                            btn_it,
                            pack_type=pack_obj.code,
                            card_filter_type=c_filter,
                            cooldown_days=None,
                            event_name_filter=pack_obj.event_name_filter or None,
                            min_ovr_filter=pack_obj.min_ovr_filter,
                            max_ovr_filter=pack_obj.max_ovr_filter,
                            amount=qty,
                        )

                    b.callback = _cb
                    return b

                qty_view.add_item(_make_qty_btn(1, "Open 1x", discord.ButtonStyle.primary))
                if avail >= 5:
                    qty_view.add_item(_make_qty_btn(5, "Open 5x", discord.ButtonStyle.success))
                qty_view.add_item(_make_qty_btn(max_open, f"Open {max_open}x", discord.ButtonStyle.danger))
                return await select_interaction.response.send_message(
                    f"📦 You have **{avail}x {pack_obj.name}**. How many would you like to open?",
                    view=qty_view,
                    ephemeral=True,
                )

            await cog_ref.open_pack(
                select_interaction,
                pack_type=pack_obj.code,
                card_filter_type=c_filter,
                cooldown_days=None,
                event_name_filter=pack_obj.event_name_filter or None,
                min_ovr_filter=pack_obj.min_ovr_filter,
                max_ovr_filter=pack_obj.max_ovr_filter,
                amount=1,
            )

        select.callback = on_select

        view = discord.ui.View(timeout=120)
        view.add_item(select)

        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


async def setup(bot):
    await bot.add_cog(PackCog(bot))
