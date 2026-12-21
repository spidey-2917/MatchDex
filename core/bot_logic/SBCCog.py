import discord
from asgiref.sync import sync_to_async
from django.db import models
from discord import app_commands
from discord.ext import commands

from core.models import SBC, CardTemplate, DiscordUser, SBCRequirement, UserCard
from core.objectives import update_objective_progress
from core.utils import CardListView, clear_card_from_lineups


ACTIVE_SBC_SESSIONS = {}


def meets_requirement(card, req):
    if req.specific_template_id and card.template_id != req.specific_template_id:
        return False
    if req.min_ovr and (card.template.ovr or 0) < req.min_ovr:
        return False
    if req.required_rarity and card.template.rarity != req.required_rarity:
        return False
    if req.required_club and (card.template.club or "").strip().lower() != req.required_club.strip().lower():
        return False
    if getattr(req, "required_event", None):
        allowed_events = [e.strip().lower() for e in str(req.required_event).split(",") if e.strip()]
        card_ev = (card.template.event_name or "").strip().lower()
        if allowed_events and card_ev not in allowed_events:
            return False
    if req.required_position and card.template.position != req.required_position:
        return False
    return True


class SBCAddSelect(discord.ui.Select):
    def __init__(self, cards):
        options = [
            discord.SelectOption(
                label=f"{c.template.display_name} ({c.template.ovr})",
                description=f"ID: {c.card_id} | {c.template.rarity}",
                value=c.card_id,
            )
            for c in cards
        ]
        super().__init__(
            placeholder="Select cards to submit...",
            options=options,
            min_values=1,
            max_values=len(options),
        )

    async def callback(self, interaction: discord.Interaction):
        if isinstance(self.view, SBCAddView):
            await self.view.add_selected_cards(interaction, self.values)


class SBCAddView(CardListView):
    def __init__(self, user_db, bot, sbc_id, valid_card_ids, required_total, cog=None):
        super().__init__(user_db, "ovr", bot, reverse=False, ephemeral=True)
        self.sbc_id = sbc_id
        self.valid_card_ids = valid_card_ids
        self.required_total = required_total
        self.cog = cog
        self._submitting = False

    async def get_page_cards(self):
        @sync_to_async
        def fetch():
            qs = UserCard.objects.filter(owner=self.user_db, card_id__in=self.valid_card_ids).select_related("template")
            qs = qs.order_by("-template__ovr", "-caught_at")
            self.total_cards = qs.count()
            start = self.page * self.page_size
            end = start + self.page_size
            return list(qs[start:end])
        return await fetch()

    def add_selection_menu(self, cards):
        if cards:
            select = SBCAddSelect(cards)
            select.row = 2
            self.add_item(select)

    def add_utility_buttons(self, interaction):
        session = ACTIVE_SBC_SESSIONS.get(interaction.user.id)
        selected_count = len(session["selected_cards"]) if session else 0

        status_btn = discord.ui.Button(
            label=f"Selected: {selected_count} / {self.required_total}",
            style=discord.ButtonStyle.secondary,
            disabled=True,
            row=1
        )
        self.add_item(status_btn)

        if selected_count >= self.required_total:
            submit_btn = discord.ui.Button(label="Submit SBC", style=discord.ButtonStyle.success, row=1)
            async def cb_submit(interaction_submit: discord.Interaction):
                # Concurrency guard
                if self._submitting:
                    return await interaction_submit.response.send_message(
                        "Already submitting…", ephemeral=True
                    )
                self._submitting = True
                try:
                    if self.cog:
                        await self.cog.execute_sbc(interaction_submit, self.sbc_id)
                finally:
                    self._submitting = False
            submit_btn.callback = cb_submit
            self.add_item(submit_btn)
        else:
            cancel_btn = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.danger, row=1)
            async def cb_cancel(interaction_cancel: discord.Interaction):
                ACTIVE_SBC_SESSIONS.pop(interaction_cancel.user.id, None)
                await interaction_cancel.response.edit_message(content="🛑 SBC Cancelled.", view=None)
                self.stop()
            cancel_btn.callback = cb_cancel
            self.add_item(cancel_btn)

    async def add_selected_cards(self, interaction, card_ids):
        await interaction.response.defer(ephemeral=True)
        session = ACTIVE_SBC_SESSIONS.get(interaction.user.id)
        if not session or session["sbc_id"] != self.sbc_id:
            return await interaction.followup.send("SBC session expired.", ephemeral=True)

        added = 0
        for cid in card_ids:
            if cid not in session["selected_cards"]:
                session["selected_cards"].append(cid)
                added += 1

        await interaction.followup.send(f"Added {added} card(s).", ephemeral=True)
        await self.update_view(interaction)


def get_active_sbcs_queryset(now=None):
    """Returns only currently live SBCs (enforcing is_active, start/end dates, and linked GameEvent window)."""
    from django.db.models import Q
    from django.utils import timezone
    from core.utils import retire_expired_events

    retire_expired_events()
    now = now or timezone.now()
    return SBC.objects.filter(is_active=True).filter(
        Q(start_date__isnull=True) | Q(start_date__lte=now),
        Q(end_date__isnull=True) | Q(end_date__gte=now),
    ).filter(
        Q(event__isnull=True)
        | (
            Q(event__is_active=True)
            & Q(event__start_date__lte=now)
            & Q(event__end_date__gte=now)
        )
    )


class SBCCog(commands.Cog, name="Squad Building Challenges"):
    def __init__(self, bot):
        self.bot = bot
        self._autofill_locks: set[int] = set()  # user IDs currently auto-filling

    async def sbc_autocomplete(self, interaction: discord.Interaction, current: str):
        @sync_to_async
        def get_sbcs():
            qs = get_active_sbcs_queryset().select_related("event")
            if current:
                qs = qs.filter(name__icontains=current)
            return list(qs[:25])

        sbcs = await get_sbcs()
        choices = []
        for s in sbcs:
            ev_tag = f" [{s.event.name}]" if s.event_id else ""
            choices.append(app_commands.Choice(name=f"{s.name}{ev_tag}"[:100], value=str(s.id)))
        return choices

    @app_commands.command(name="sbc", description="Complete a Squad Building Challenge")
    @app_commands.autocomplete(sbc_id=sbc_autocomplete)
    async def sbc_cmd(self, interaction: discord.Interaction, sbc_id: str):
        await interaction.response.defer(ephemeral=True)
        from django.utils import timezone
        from core.models import FavouriteCard, Lineup, UserSBCCompletion

        @sync_to_async
        def load_sbc_context():
            now = timezone.now()
            sbc_obj = get_active_sbcs_queryset(now).select_related("event", "reward_card", "reward_pack").prefetch_related("requirements__specific_template").filter(id=int(sbc_id)).first()
            if not sbc_obj:
                return None, "INACTIVE", None, None, None, None

            user, _ = DiscordUser.objects.get_or_create(discord_id=interaction.user.id, defaults={"username": interaction.user.name})

            # Check per-user completion cap & cooldown
            if sbc_obj.max_completions_per_user > 0:
                done_count = UserSBCCompletion.objects.filter(user=user, sbc=sbc_obj).count()
                if done_count >= sbc_obj.max_completions_per_user:
                    return sbc_obj, f"LIMIT:{sbc_obj.max_completions_per_user}", user, [], [], None
            if sbc_obj.cooldown_hours and sbc_obj.cooldown_hours > 0:
                last_comp = UserSBCCompletion.objects.filter(user=user, sbc=sbc_obj).order_by("-completed_at").first()
                if last_comp:
                    elapsed_h = (now - last_comp.completed_at).total_seconds() / 3600.0
                    if elapsed_h < sbc_obj.cooldown_hours:
                        rem_ts = int(last_comp.completed_at.timestamp() + sbc_obj.cooldown_hours * 3600)
                        return sbc_obj, f"COOLDOWN:{rem_ts}", user, [], [], None

            # Exclude locked/favourited cards and active lineup cards from SBC auto-fill & sacrifice
            fav_ids = set(FavouriteCard.objects.filter(owner=user).values_list("card_id", flat=True))
            lineup_ids = set()
            for lu in Lineup.objects.filter(owner=user):
                for slot in ["gk", "df1", "df2", "df3", "df4", "df5", "md1", "md2", "md3", "md4", "md5", "at1", "at2", "at3", "at4", "sub1", "sub2", "sub3"]:
                    cid = getattr(lu, f"{slot}_id", None)
                    if cid:
                        lineup_ids.add(cid)
            protected_ids = fav_ids | lineup_ids

            cards = list(
                UserCard.objects.filter(owner=user)
                .exclude(id__in=protected_ids)
                .select_related("template")
                .order_by("template__ovr")
            )
            requirements = list(sbc_obj.requirements.all())
            return sbc_obj, "OK", user, cards, requirements, protected_ids

        try:
            int(sbc_id)
        except ValueError:
            return await interaction.followup.send("Invalid SBC selected.", ephemeral=True)

        sbc, status, user, inventory, requirements, _ = await load_sbc_context()
        if status == "INACTIVE":
            return await interaction.followup.send("❌ This SBC is no longer active or its Event has ended.", ephemeral=True)
        if status.startswith("LIMIT:"):
            cap = status.split(":", 1)[1]
            return await interaction.followup.send(f"❌ You have reached the maximum completions (**{cap}x**) for **{sbc.name}**.", ephemeral=True)
        if status.startswith("COOLDOWN:"):
            rem_ts = status.split(":", 1)[1]
            return await interaction.followup.send(f"⏳ **{sbc.name}** is on cooldown! Try again <t:{rem_ts}:R>.", ephemeral=True)

        if not requirements:
            return await interaction.followup.send("This SBC has no requirements configured.", ephemeral=True)

        # Greedy verification consuming matched cards per requirement accurately
        available_cards = list(inventory)
        fulfilled = True
        missing_text = ""
        valid_card_ids = set()

        for req in requirements:
            all_matching = [c for c in inventory if meets_requirement(c, req)]
            for c in all_matching:
                valid_card_ids.add(c.card_id)

            consumed = []
            for card in list(available_cards):
                if len(consumed) >= req.quantity:
                    break
                if meets_requirement(card, req):
                    consumed.append(card)
                    available_cards.remove(card)

            if len(consumed) < req.quantity:
                fulfilled = False
                missing_text += f"❌ You need {req.quantity}x {req}. You only have {len(consumed)} eligible unlocked cards.\n"
            else:
                missing_text += f"✅ You have enough for {req.quantity}x {req}.\n"

        end_dt = sbc.event.end_date if (sbc.event_id and sbc.event.end_date) else sbc.end_date
        desc = sbc.description or "Complete the requirements to earn the reward!"
        if sbc.event_id:
            desc += f"\n🎉 **Event:** {sbc.event.name}"
        if end_dt:
            desc += f"\n⏰ **Ends:** <t:{int(end_dt.timestamp())}:R>"
        desc += "\n*(❤️ Locked/Favourited cards and squad lineup cards are protected.)*"

        embed = discord.Embed(
            title=f"SBC: {sbc.name}",
            description=desc,
            color=discord.Color.blue()
        )
        
        # Split missing_text into chunks of max 1024 characters without breaking lines
        lines = missing_text.splitlines()
        chunk = ""
        first_field = True
        for line in lines:
            if len(chunk) + len(line) + 2 > 1024:
                embed.add_field(name="Requirements Check" if first_field else "Requirements Check (cont.)", value=chunk, inline=False)
                chunk = line + "\n"
                first_field = False
            else:
                chunk += line + "\n"
        if chunk:
            embed.add_field(name="Requirements Check" if first_field else "Requirements Check (cont.)", value=chunk, inline=False)
        
        # Build reward display
        @sync_to_async
        def get_reward_info():
            reward_text = ""
            if sbc.reward_card_id:
                reward_text += f"🎁 {sbc.reward_card.name}"
            if sbc.reward_pack_id:
                pack_name = sbc.reward_pack.name
                pack_count = sbc.reward_pack_count
                if reward_text:
                    reward_text += f"\n📦 {pack_count}x {pack_name} pack(s)"
                else:
                    reward_text = f"📦 {pack_count}x {pack_name} pack(s)"
            if not reward_text:
                reward_text = "No reward configured"
            return reward_text

        reward_text = await get_reward_info()
        embed.add_field(name="Reward", value=reward_text, inline=False)

        if not fulfilled:
            return await interaction.followup.send(embed=embed, ephemeral=True)

        # Initialize session
        ACTIVE_SBC_SESSIONS[interaction.user.id] = {
            "sbc_id": sbc.id,
            "selected_cards": [],
        }

        view = discord.ui.View()
        
        start_btn = discord.ui.Button(label="Manual Selection", style=discord.ButtonStyle.primary)
        async def cb_start(interaction_start: discord.Interaction):
            ACTIVE_SBC_SESSIONS[interaction_start.user.id]["selected_cards"] = []
            required_total = sum(r.quantity for r in requirements)
            list_view = SBCAddView(user, self.bot, sbc.id, list(valid_card_ids), required_total, cog=self)
            await list_view.update_view(interaction_start)
        start_btn.callback = cb_start
        view.add_item(start_btn)

        autofill_btn = discord.ui.Button(label="Auto-Fill & Submit", style=discord.ButtonStyle.success)
        async def cb_autofill(interaction_autofill: discord.Interaction):
            # Concurrency guard
            if interaction_autofill.user.id in self._autofill_locks:
                return await interaction_autofill.response.send_message(
                    "Already processing your SBC…", ephemeral=True
                )
            self._autofill_locks.add(interaction_autofill.user.id)
            try:
                await interaction_autofill.response.defer(ephemeral=True)
                # Greedy auto-fill: lowest OVR non-refractor first
                to_submit = []
                avail = sorted(
                    inventory,
                    key=lambda c: (0 if getattr(c, "refractor", "NONE") == "NONE" else 1, c.template.ovr or 0),
                )
                for req in requirements:
                    needed = req.quantity
                    for card in list(avail):
                        if needed <= 0:
                            break
                        if meets_requirement(card, req):
                            to_submit.append(card.card_id)
                            avail.remove(card)
                            needed -= 1

                ACTIVE_SBC_SESSIONS[interaction_autofill.user.id]["selected_cards"] = to_submit
                await self.execute_sbc(interaction_autofill, sbc.id)
            finally:
                self._autofill_locks.discard(interaction_autofill.user.id)
        autofill_btn.callback = cb_autofill
        view.add_item(autofill_btn)

        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    async def execute_sbc(self, interaction: discord.Interaction, sbc_id: int):
        session = ACTIVE_SBC_SESSIONS.get(interaction.user.id)
        if not session or session["sbc_id"] != sbc_id:
            if not interaction.response.is_done():
                await interaction.response.send_message("SBC session expired.", ephemeral=True)
            else:
                await interaction.followup.send("SBC session expired.", ephemeral=True)
            return

        selected_ids = session["selected_cards"]

        def validate_and_execute():
            from django.db import transaction
            from django.utils import timezone
            from core.models import FavouriteCard, Lineup, UserPack, UserSBCCompletion

            now = timezone.now()
            with transaction.atomic():
                sbc = (
                    get_active_sbcs_queryset(now)
                    .select_for_update(of=("self",))
                    .select_related("event", "reward_card", "reward_pack")
                    .filter(id=sbc_id)
                    .first()
                )
                if not sbc:
                    return False, "This SBC has ended or is no longer active.", None, ""

                user = DiscordUser.objects.select_for_update().get(discord_id=interaction.user.id)

                if sbc.max_completions_per_user > 0:
                    if UserSBCCompletion.objects.filter(user=user, sbc=sbc).count() >= sbc.max_completions_per_user:
                        return False, f"You have reached the completion limit ({sbc.max_completions_per_user}x) for this SBC.", None, ""

                if sbc.cooldown_hours and sbc.cooldown_hours > 0:
                    last_comp = UserSBCCompletion.objects.filter(user=user, sbc=sbc).order_by("-completed_at").first()
                    if last_comp and (now - last_comp.completed_at).total_seconds() < sbc.cooldown_hours * 3600:
                        return False, "This SBC is currently on cooldown.", None, ""

                fav_ids = set(FavouriteCard.objects.filter(owner=user).values_list("card_id", flat=True))
                lineup_ids = set()
                for lu in Lineup.objects.filter(owner=user):
                    for slot in ["gk", "df1", "df2", "df3", "df4", "df5", "md1", "md2", "md3", "md4", "md5", "at1", "at2", "at3", "at4", "sub1", "sub2", "sub3"]:
                        cid = getattr(lu, f"{slot}_id", None)
                        if cid:
                            lineup_ids.add(cid)

                cards = list(
                    UserCard.objects.select_for_update()
                    .filter(owner=user, card_id__in=selected_ids)
                    .select_related("template")
                )
                for c in cards:
                    if c.id in fav_ids:
                        return False, f"**{c.template.display_name}** is locked/favourited and cannot be sacrificed.", None, ""
                    if c.id in lineup_ids:
                        return False, f"**{c.template.display_name}** is in your squad lineup. Remove it first.", None, ""

                requirements = list(sbc.requirements.select_related("specific_template").all())
                if len(cards) != sum(r.quantity for r in requirements):
                    return False, "You selected an incorrect number of cards (or one is no longer owned).", None, ""

                avail = list(cards)
                for req in requirements:
                    needed = req.quantity
                    for card in list(avail):
                        if needed <= 0:
                            break
                        if meets_requirement(card, req):
                            avail.remove(card)
                            needed -= 1
                    if needed > 0:
                        return False, f"Your selected cards do not fulfill the requirement: {req}", None, ""

                # Delete submitted cards atomically & update cards_collected
                submitted_count = len(cards)
                UserCard.objects.filter(id__in=[c.id for c in cards]).delete()

                reward_card = None
                added_cards = 0
                if sbc.reward_card_id:
                    reward_card = UserCard.objects.create(owner=user, template=sbc.reward_card)
                    added_cards = 1

                pack_reward_text = ""
                if sbc.reward_pack_id:
                    user_pack, _ = UserPack.objects.select_for_update().get_or_create(
                        user=user, pack=sbc.reward_pack
                    )
                    user_pack.stash_count += max(1, sbc.reward_pack_count)
                    user_pack.save(update_fields=["stash_count"])
                    pack_label = "Player Pick(s)" if getattr(sbc.reward_pack, "is_player_pick", False) else "pack(s)"
                    pack_reward_text = f"\n📦 **{max(1, sbc.reward_pack_count)}x {sbc.reward_pack.name}** {pack_label} added to your `/pack_wallet`!"

                user.cards_collected = max(0, user.cards_collected - submitted_count + added_cards)
                user.save(update_fields=["cards_collected"])

                UserSBCCompletion.objects.create(user=user, sbc=sbc)
                return True, sbc, reward_card, pack_reward_text

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        success, result, reward_card, pack_reward_text = await sync_to_async(validate_and_execute)()
        if not success:
            await interaction.followup.send(f"❌ SBC Failed: {result}", ephemeral=True)
            return

        user = await DiscordUser.objects.aget(discord_id=interaction.user.id)
        await update_objective_progress(user, "finish_sbc")

        ACTIVE_SBC_SESSIONS.pop(interaction.user.id, None)

        parts = ["🎉 **SBC Completed!** You submitted your cards"]
        if reward_card:
            parts.append(f" and received **{reward_card.template.display_name} ({reward_card.template.ovr})**!")
        else:
            parts.append("!")
        if pack_reward_text:
            parts.append(pack_reward_text)
        parts.append("\nCheck your inventory or `/pack_wallet`.")

        await interaction.followup.send("".join(parts), ephemeral=True)


async def setup(bot):
    await bot.add_cog(SBCCog(bot))
