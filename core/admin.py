from typing import Sequence
from django import forms
from django.contrib import admin
from django.utils.html import format_html

from .models import (
    Blacklist,
    CardTemplate,
    CommandLog,
    DiscordUser,
    FavouriteCard,
    Lineup,
    Logo,
    PremiumRole,
    PromoCode,
    PromoCodeRedemption,
    RateConfig,
    SBC,
    SBCRequirement,
    ServerSettings,
    SpawnRate,
    Trade,
    TradeItem,
    UserCard,
    UserLogo,
    Pack,
    UserPack,
    ObjectiveRewardPoolItem,
    DailyObjectiveTemplate,
    UserDailyObjective,
    SimSeason,
    SimSeasonPlayer,
    TradeObjectiveLog,
    Manager,
    UserManager,
    UserOwnedManager,
    UserOwnedLogo,
    WeeklyObjectiveTemplate,
    UserWeeklyObjective,
    WeeklyObjectiveRewardPoolItem,
    GameEvent,
    UserSBCCompletion,
    PendingPlayerPick,
    UserCardSimStats,
    SimMatchRecord,
    StarPassSeason,
    StarPassTier,
    UserStarPass,
    UserStarPassClaim,
    StreakRewardMilestone,
    UserStreakClaim,
    ReferralMilestone,
    SimTrophyMilestone,
    UserSimTrophyMilestoneClaim,
    TopGGVoteLog,
)


# ── Rate Configuration with Inline Rates ────────────────────


class SpawnRateInline(admin.TabularInline):
    model = SpawnRate
    extra = 0
    fields = ("rarity", "min_ovr", "max_ovr", "weight", "get_percentage")
    readonly_fields = ("get_percentage",)

    @admin.display(description="Effective %")
    def get_percentage(self, obj):
        if obj.pk is None:
            return "—"
        return obj.percentage


@admin.register(RateConfig)
class RateConfigAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("category", "mode", "rates_summary")
    inlines: Sequence[type] = [SpawnRateInline]

    @admin.display(description="Current Rates")
    def rates_summary(self, obj):
        return obj.get_rates_summary()

    def save_model(self, request, obj, form, change):
        """Auto-populate default rates when creating a new config or switching modes."""
        super().save_model(request, obj, form, change)

        # Check if mode changed or if there are no rates yet
        existing_rates = obj.rates.count()
        mode_changed = change and "mode" in form.changed_data

        if mode_changed:
            # Wipe old rates when switching modes
            obj.rates.all().delete()
            existing_rates = 0

        if existing_rates == 0:
            self._populate_defaults(obj)

    def _populate_defaults(self, config):
        """Create default rate entries based on the mode."""
        from core.settings import settings as bot_settings

        if config.mode == "RARITY":
            for rarity, weight in bot_settings.rarity_weights.items():
                SpawnRate.objects.create(
                    config=config, rarity=rarity, weight=weight
                )
        else:
            # OVR mode defaults
            if config.category == "PACK_PREMIUM":
                ovr_defaults = [
                    (86, 87, 50.0),
                    (88, 90, 30.0),
                    (91, 93, 15.0),
                    (94, 96, 5.0),
                ]
            elif config.category == "PACK_EVENT":
                ovr_defaults = [
                    (82, 85, 45.0),
                    (86, 88, 35.0),
                    (89, 91, 15.0),
                    (92, 99, 5.0),
                ]
            else:
                ovr_defaults = [
                    (80, 84, 30.0),
                    (85, 87, 50.0),
                    (88, 90, 15.0),
                    (91, 99, 5.0),
                ]
            for min_ovr, max_ovr, weight in ovr_defaults:
                SpawnRate.objects.create(
                    config=config,
                    min_ovr=min_ovr,
                    max_ovr=max_ovr,
                    weight=weight,
                )


# ── Standard Model Admins ───────────────────────────────────


@admin.register(DiscordUser)
class DiscordUserAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = (
        "discord_id",
        "username",
        "points",
        "xp",
        "daily_streak",
        "wins",
        "losses",
        "cards_collected",
        "is_premium",
        "is_admin",
        "is_inventory_private",
    )
    search_fields = ("discord_id", "username")
    readonly_fields = (
        "get_trade_count",
        "get_catch_count",
        "get_pack_opens",
        "get_bet_count",
        "get_activity_summary",
    )
    fieldsets = (
        (None, {
            "fields": (
                "discord_id", "username", "points", "xp",
                "daily_streak", "longest_daily_streak", "last_streak_date", "streak_cycle_id",
                "wins", "losses", "draws", "cards_collected",
                "is_premium", "is_booster", "is_admin", "is_inventory_private",
            )
        }),
        ("Cooldowns", {
            "fields": (
                "last_pack_daily", "last_pack_weekly",
                "last_pack_event", "last_pack_premium", "last_pack_booster",
            ),
            "classes": ("collapse",),
        }),
        ("Activity Stats (read-only)", {
            "fields": (
                "get_activity_summary",
                "get_trade_count", "get_catch_count",
                "get_pack_opens", "get_bet_count",
            ),
        }),
    )

    @admin.display(description="Completed Trades")
    def get_trade_count(self, obj):
        from django.db.models import Q
        count = Trade.objects.filter(
            Q(initiator=obj) | Q(receiver=obj),
            status="COMPLETED"
        ).count()
        return count

    @admin.display(description="Cards Caught (not traded)")
    def get_catch_count(self, obj):
        return UserCard.objects.filter(owner=obj, traded_by__isnull=True).count()

    @admin.display(description="Packs Opened")
    def get_pack_opens(self, obj):
        pack_commands = [
            "pack_daily", "pack_weekly", "pack_open", "pack_wallet",
            "pack_event", "pack_premium", "pack_booster"
        ]
        count = CommandLog.objects.filter(
            user_id=obj.discord_id,
            command_name__in=pack_commands,
        ).count()
        return count

    @admin.display(description="Wagers/Bets")
    def get_bet_count(self, obj):
        count = CommandLog.objects.filter(
            user_id=obj.discord_id,
            command_name__in=["wager challenge", "wager"],
        ).count()
        return count

    @admin.display(description="Quick Summary")
    def get_activity_summary(self, obj):
        trades = self.get_trade_count(obj)
        catches = self.get_catch_count(obj)
        packs = self.get_pack_opens(obj)
        bets = self.get_bet_count(obj)
        return format_html(
            "<strong>Trades:</strong> {} | <strong>Catches:</strong> {} | "
            "<strong>Packs:</strong> {} | <strong>Bets:</strong> {}",
            trades, catches, packs, bets
        )


@admin.register(CardTemplate)
class CardTemplateAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = (
        "name", "ovr", "rarity", "position", "card_type", "event_name", "is_unobtainable", "premium_type"
    )
    list_editable: Sequence[str] = ("is_unobtainable",)
    list_filter: Sequence[str] = ("is_unobtainable", "rarity", "card_type", "position", "event_name", "premium_type")
    search_fields: Sequence[str] = ("name", "club", "event_name")
    readonly_fields: Sequence[str] = ()
    actions = ["mark_out_of_packs", "restore_to_packs"]
    fieldsets = (
        (None, {
            "fields": (
                "name", "position", "club", "event_name",
                "attack_stat", "defence_stat", "ovr", "rarity",
            )
        }),
        ("Card Type & Availability Options", {
            "fields": ("card_type", "premium_type", "is_unobtainable"),
        }),
        ("Boosts", {
            "fields": ("attack_boost_pct", "defence_boost_pct"),
            "classes": ("collapse",),
        }),
        ("Image", {
            "fields": ("image_base",),
            "classes": ("collapse",),
        }),
    )

    @admin.action(description="🚫 Mark selected cards Out of Packs (Unobtainable)")
    def mark_out_of_packs(self, request, queryset):
        updated = queryset.update(is_unobtainable=True)
        self.message_user(request, f"Marked {updated} card(s) as Out of Packs (still tradeable).")

    @admin.action(description="✅ Restore selected cards to Packs & Spawns")
    def restore_to_packs(self, request, queryset):
        updated = queryset.update(is_unobtainable=False)
        self.message_user(request, f"Restored {updated} card(s) to Packs & Spawns.")

    class Media:
        js = (
            'admin/js/vendor/jquery/jquery.js',
            'admin/js/premium_toggle.js',
        )


@admin.register(UserCard)
class UserCardAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("owner", "template", "upgrade_tier", "refractor", "caught_at")
    list_filter: Sequence[str] = ("upgrade_tier", "refractor", "caught_at")
    search_fields: Sequence[str] = ("owner__username", "template__name", "card_id")


@admin.register(FavouriteCard)
class FavouriteCardAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("owner", "card", "created_at")
    search_fields: Sequence[str] = ("owner__username",)


@admin.register(Logo)
class LogoAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("name", "club", "rarity", "category", "boost_type", "boost_val", "preferred_tactic")
    list_filter: Sequence[str] = ("category", "rarity", "boost_type", "preferred_tactic")
    search_fields: Sequence[str] = ("name", "club")


@admin.register(UserOwnedLogo)
class UserOwnedLogoAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("user", "logo", "acquired_at")
    search_fields: Sequence[str] = ("user__username", "logo__name")


@admin.register(UserLogo)
class UserLogoAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("owner", "logo")
    search_fields: Sequence[str] = ("owner__username", "logo__name")


@admin.register(Lineup)
class LineupAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("owner", "name", "formation", "is_active")


@admin.register(PromoCode)
class PromoCodeAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = (
        "code", "reward_type", "reward_pack", "reward_logo", "reward_manager",
        "reward_pack_amount", "uses", "max_uses", "expires_at"
    )
    list_filter: Sequence[str] = ("reward_type",)
    search_fields: Sequence[str] = ("code",)
    autocomplete_fields: Sequence[str] = ["reward_card", "reward_pack", "reward_logo", "reward_manager"]
    fieldsets = (
        (None, {"fields": ("code", "reward_type", "uses", "max_uses", "expires_at")}),
        ("Points / Specific Card / Logo / Manager", {"fields": ("reward_points", "reward_card", "reward_logo", "reward_manager")}),
        ("Existing Pack Reward (Pack Wallet)", {"fields": ("reward_pack", "reward_pack_amount")}),
        (
            "Inline Customised Pack (Optional — used if Reward Type is Custom Pack & no Existing Pack selected)",
            {
                "fields": (
                    "custom_pack_card_type",
                    "custom_pack_event",
                    "custom_pack_min_ovr",
                    "custom_pack_max_ovr",
                    "custom_pack_rate_category",
                )
            },
        ),
    )


@admin.register(PromoCodeRedemption)
class PromoCodeRedemptionAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("user", "promo_code", "redeemed_at")
    list_filter: Sequence[str] = ("redeemed_at",)
    search_fields: Sequence[str] = ("user__username", "promo_code__code")


@admin.register(ServerSettings)
class ServerSettingsAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = (
        "guild_id",
        "spawn_channel_id",
        "catch_log_channel_id",
        "command_log_channel_id",
    )


@admin.register(Blacklist)
class BlacklistAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("type", "target_id", "reason", "created_at")
    list_filter: Sequence[str] = ("type", "created_at")
    search_fields: Sequence[str] = ("target_id", "reason")


@admin.register(CommandLog)
class CommandLogAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("user_id", "command_name", "guild_id", "timestamp")
    list_filter: Sequence[str] = ("command_name", "timestamp")
    search_fields: Sequence[str] = ("user_id", "guild_id")


class SBCRequirementInline(admin.TabularInline):
    model = SBCRequirement
    extra = 1
    autocomplete_fields: Sequence[str] = ["specific_template"]


@admin.register(GameEvent)
class GameEventAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("name", "slug", "pack", "start_date", "end_date", "is_active", "auto_retire_cards_on_end")
    list_filter: Sequence[str] = ("is_active", "auto_retire_cards_on_end")
    search_fields: Sequence[str] = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}
    autocomplete_fields: Sequence[str] = ["pack"]
    actions = ["retire_event_cards_now"]

    @admin.action(description="🚫 Retire matching event cards (mark Out of Packs) & deactivate event")
    def retire_event_cards_now(self, request, queryset):
        total_cards = 0
        for ev in queryset:
            total_cards += CardTemplate.objects.filter(event_name__iexact=ev.name).update(is_unobtainable=True)
            ev.is_active = False
            ev.save(update_fields=["is_active"])
            ev.sbcs.update(is_active=False)
        self.message_user(request, f"Retired {queryset.count()} event(s) and marked {total_cards} card(s) Out of Packs.")


@admin.register(SBC)
class SBCAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = (
        "name", "event", "reward_card", "reward_pack", "reward_pack_count",
        "is_active", "start_date", "end_date", "max_completions_per_user", "cooldown_hours"
    )
    list_filter: Sequence[str] = ("is_active", "event", "end_date")
    search_fields: Sequence[str] = ("name",)
    autocomplete_fields: Sequence[str] = ["event", "reward_card", "reward_pack"]
    inlines: Sequence[type] = [SBCRequirementInline]


@admin.register(UserSBCCompletion)
class UserSBCCompletionAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("user", "sbc", "completed_at")
    list_filter: Sequence[str] = ("sbc", "completed_at")
    search_fields: Sequence[str] = ("user__username", "sbc__name")


@admin.register(PremiumRole)
class PremiumRoleAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("role_id", "label", "added_at")
    search_fields: Sequence[str] = ("role_id", "label")


class PackAdminForm(forms.ModelForm):
    event_name_filter = forms.MultipleChoiceField(
        choices=[],
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text="Select 1 or MULTIPLE events for this pack/player pick (leave all unchecked for Any Event).",
    )

    class Meta:
        model = Pack
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        try:
            tpl_events = set(
                CardTemplate.objects.exclude(event_name__isnull=True)
                .exclude(event_name="")
                .values_list('event_name', flat=True)
                .distinct()
            )
            game_events = set(GameEvent.objects.values_list("name", flat=True).distinct())
            current_vals = []
            if self.instance and self.instance.pk and self.instance.event_name_filter:
                current_vals = [
                    e.strip() for e in str(self.instance.event_name_filter).split(",") if e.strip()
                ]
            all_events = sorted(tpl_events | game_events | set(current_vals))
            self.fields['event_name_filter'].choices = [(name, name) for name in all_events]
            if not self.is_bound:
                self.initial['event_name_filter'] = current_vals

            rate_configs = list(RateConfig.objects.values_list('category', flat=True).distinct())
            rate_choices = [("", "--- Default ---")] + [(cat, cat) for cat in sorted(rate_configs)]
            self.fields['rate_config_category'] = forms.ChoiceField(
                choices=rate_choices,
                required=False,
                help_text="The category string matching a RateConfig"
            )
        except Exception:
            pass

    def clean_event_name_filter(self):
        selected = self.cleaned_data.get("event_name_filter") or []
        return ", ".join(s.strip() for s in selected if s.strip()) or None


@admin.register(Pack)
class PackAdmin(admin.ModelAdmin):
    form = PackAdminForm
    list_display: Sequence[str] = (
        "name", "code", "is_event_pack", "is_player_pick", "pick_choices",
        "is_weekly_grant", "cooldown_days", "is_premium_only",
        "card_type_filter", "event_name_filter", "min_ovr_filter", "max_ovr_filter",
        "rate_config_category"
    )
    list_editable: Sequence[str] = ("is_weekly_grant", "is_event_pack", "is_player_pick")
    search_fields: Sequence[str] = ("name", "code")
    list_filter: Sequence[str] = ("is_event_pack", "is_player_pick", "is_weekly_grant", "is_premium_only", "card_type_filter")


@admin.register(PendingPlayerPick)
class PendingPlayerPickAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("user", "pack", "is_claimed", "created_at")
    list_filter: Sequence[str] = ("is_claimed", "pack")
    search_fields: Sequence[str] = ("user__username", "pack__name")


@admin.register(UserPack)
class UserPackAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("user", "pack", "stash_count", "last_opened_at", "last_weekly_grant")
    search_fields: Sequence[str] = ("user__username", "user__discord_id", "pack__name")
    list_filter: Sequence[str] = ("pack",)

@admin.register(ObjectiveRewardPoolItem)
class ObjectiveRewardPoolItemAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("name", "reward_type", "amount", "pack", "card", "logo", "manager", "weight")
    list_filter: Sequence[str] = ("reward_type",)
    autocomplete_fields: Sequence[str] = ["pack", "card", "logo", "manager"]


@admin.register(DailyObjectiveTemplate)
class DailyObjectiveTemplateAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("description", "objective_type", "target_amount", "xp_reward")
    list_filter: Sequence[str] = ("objective_type",)


@admin.register(UserDailyObjective)
class UserDailyObjectiveAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("user", "template", "date", "progress", "is_claimed")
    list_filter: Sequence[str] = ("date", "is_claimed", "template__objective_type")
    search_fields: Sequence[str] = ("user__username",)


@admin.register(WeeklyObjectiveRewardPoolItem)
class WeeklyObjectiveRewardPoolItemAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("name", "reward_type", "amount", "pack", "card", "logo", "manager", "weight")
    list_filter: Sequence[str] = ("reward_type",)
    search_fields: Sequence[str] = ("name",)
    autocomplete_fields: Sequence[str] = ["pack", "card", "logo", "manager"]


@admin.register(WeeklyObjectiveTemplate)
class WeeklyObjectiveTemplateAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = (
        "description", "objective_type", "target_amount", "xp_reward",
        "reward_type", "reward_amount", "reward_pack", "reward_card", "reward_logo", "reward_manager"
    )
    list_filter: Sequence[str] = ("objective_type", "reward_type")
    search_fields: Sequence[str] = ("description",)
    autocomplete_fields: Sequence[str] = ["reward_pack", "reward_card", "reward_logo", "reward_manager"]


@admin.register(UserWeeklyObjective)
class UserWeeklyObjectiveAdmin(admin.ModelAdmin):
    list_display: Sequence[str] = ("user", "template", "week_start", "progress", "is_claimed")
    list_filter: Sequence[str] = ("week_start", "is_claimed", "template__objective_type")
    search_fields: Sequence[str] = ("user__username",)


@admin.register(SimSeason)
class SimSeasonAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "started_by_user_id",
        "started_by_username",
        "start_date",
        "end_date",
        "is_active",
    )
    list_filter = ("is_active",)
    search_fields = ("name", "started_by_user_id", "started_by_username")

    def save_model(self, request, obj, form, change):
        if not change and not obj.started_by_user_id and request.user.is_authenticated:
            obj.started_by_user_id = request.user.id
            if not obj.started_by_username:
                obj.started_by_username = request.user.username
        super().save_model(request, obj, form, change)


@admin.register(SimSeasonPlayer)
class SimSeasonPlayerAdmin(admin.ModelAdmin):
    list_display = ("user", "season", "trophies", "wins", "losses", "draws")
    list_filter = ("season",)
    search_fields = ("user__username", "user__discord_id")


@admin.register(TradeObjectiveLog)
class TradeObjectiveLogAdmin(admin.ModelAdmin):
    list_display = ("trade", "user", "date")
    list_filter = ("date",)
    search_fields = ("user__username", "trade__id")


@admin.register(Manager)
class ManagerAdmin(admin.ModelAdmin):
    list_display = (
        "name", "nationality", "rarity", "category",
        "preferred_formation", "formation_boost_type", "formation_boost_pct",
        "preferred_tactic", "tactic_boost_type", "tactic_boost_pct",
    )
    list_filter = ("category", "preferred_formation", "preferred_tactic", "formation_boost_type", "rarity")
    search_fields = ("name", "nationality")


@admin.register(UserOwnedManager)
class UserOwnedManagerAdmin(admin.ModelAdmin):
    list_display = ("user", "manager", "acquired_at")
    search_fields = ("user__username", "manager__name")


@admin.register(UserManager)
class UserManagerAdmin(admin.ModelAdmin):
    list_display = ("owner", "manager")
    search_fields = ("owner__username", "manager__name")


@admin.register(UserCardSimStats)
class UserCardSimStatsAdmin(admin.ModelAdmin):
    list_display = (
        "user_card", "matches_played", "wins", "draws", "losses",
        "goals", "assists", "saves", "clean_sheets", "motm_awards", "yellow_cards", "red_cards"
    )
    search_fields = ("user_card__card_id", "user_card__template__name", "user_card__owner__username")


@admin.register(SimMatchRecord)
class SimMatchRecordAdmin(admin.ModelAdmin):
    list_display = ("home_user", "home_score", "away_score", "away_user", "pen_home_score", "pen_away_score", "winner", "motm_card", "played_at")
    list_filter = ("season", "played_at")
    search_fields = ("home_user__username", "away_user__username")


class StarPassTierInline(admin.TabularInline):
    model = StarPassTier
    extra = 1
    autocomplete_fields: Sequence[str] = [
        "free_pack", "free_card", "free_logo", "free_manager",
        "premium_pack", "premium_card", "premium_logo", "premium_manager",
    ]


@admin.register(StarPassSeason)
class StarPassSeasonAdmin(admin.ModelAdmin):
    list_display = ("name", "is_active", "start_date", "end_date", "started_by_user_id", "started_by_username")
    list_filter = ("is_active",)
    search_fields = ("name",)
    inlines: Sequence[type] = [StarPassTierInline]


@admin.register(UserStarPass)
class UserStarPassAdmin(admin.ModelAdmin):
    list_display = ("user", "season", "xp", "has_premium_pass")
    list_filter = ("season", "has_premium_pass")
    search_fields = ("user__username", "user__discord_id")


@admin.register(UserStarPassClaim)
class UserStarPassClaimAdmin(admin.ModelAdmin):
    list_display = ("user_pass", "tier", "track", "claimed_at")
    list_filter = ("track", "tier__season")


@admin.register(StreakRewardMilestone)
class StreakRewardMilestoneAdmin(admin.ModelAdmin):
    list_display = ("day_number", "name", "reward_type", "amount", "pack", "card", "logo", "manager", "xp_bonus")
    autocomplete_fields: Sequence[str] = ["pack", "card", "logo", "manager"]


@admin.register(UserStreakClaim)
class UserStreakClaimAdmin(admin.ModelAdmin):
    list_display = ("user", "milestone", "cycle_id", "claimed_at")
    list_filter = ("milestone",)
    search_fields = ("user__username",)


@admin.register(ReferralMilestone)
class ReferralMilestoneAdmin(admin.ModelAdmin):
    list_display = ("required_invites", "reward_label", "reward_type", "amount", "pack", "card", "logo", "manager", "is_active")
    list_editable = ("reward_label", "is_active")
    list_filter = ("reward_type", "is_active")
    autocomplete_fields: Sequence[str] = ["pack", "card", "logo", "manager"]


@admin.register(SimTrophyMilestone)
class SimTrophyMilestoneAdmin(admin.ModelAdmin):
    list_display = ("required_trophies", "name", "season", "reward_type", "amount", "pack", "card", "logo", "manager", "is_active")
    list_editable = ("is_active",)
    list_filter = ("season", "reward_type", "is_active")
    autocomplete_fields: Sequence[str] = ["pack", "card", "logo", "manager"]


@admin.register(UserSimTrophyMilestoneClaim)
class UserSimTrophyMilestoneClaimAdmin(admin.ModelAdmin):
    list_display = ("user", "season", "milestone", "claimed_at")
    list_filter = ("season", "milestone")
    search_fields = ("user__username", "user__discord_id")


@admin.register(TopGGVoteLog)
class TopGGVoteLogAdmin(admin.ModelAdmin):
    list_display = ("user", "is_weekend", "packs_granted", "points_granted", "voted_at")
    list_filter = ("is_weekend", "voted_at")
    search_fields = ("user__username", "user__discord_id")


