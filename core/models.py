import uuid
import typing

from django.db import models
from django.db.models.signals import pre_save
from django.dispatch import receiver
from django.utils import timezone


def utc_today():
    return timezone.now().date()


class TypedModel(models.Model):
    objects = models.Manager()

    if typing.TYPE_CHECKING:
        from django.core.exceptions import ObjectDoesNotExist
        DoesNotExist: type[ObjectDoesNotExist]

    class Meta:
        abstract = True


def generate_short_id():
    return f"~{uuid.uuid4().hex[:7]}"


class DiscordUser(TypedModel):
    discord_id = models.BigIntegerField(unique=True, primary_key=True)
    username = models.CharField(max_length=100, blank=True, null=True)
    points = models.IntegerField(default=0)
    wins = models.IntegerField(default=0)
    losses = models.IntegerField(default=0)
    draws = models.IntegerField(default=0)
    cards_collected = models.IntegerField(default=0)
    is_premium = models.BooleanField(default=False)
    is_booster = models.BooleanField(default=False)
    is_admin = models.BooleanField(default=False)
    is_inventory_private = models.BooleanField(default=False)
    joined_at = models.DateTimeField(auto_now_add=True)
    total_packs_opened = models.IntegerField(default=0)
    
    DONATION_CHOICES = [
        ("OPEN", "Open"),
        ("FRIENDS", "Friends Only"),
        ("PRIVATE", "Private"),
    ]
    donation_policy = models.CharField(max_length=10, choices=DONATION_CHOICES, default="OPEN")
    friends = models.ManyToManyField("self", blank=True, symmetrical=True)

    last_pack_daily = models.DateTimeField(null=True, blank=True)
    last_pack_weekly = models.DateTimeField(null=True, blank=True)
    last_pack_event = models.DateTimeField(null=True, blank=True)
    last_pack_premium = models.DateTimeField(null=True, blank=True)
    last_pack_booster = models.DateTimeField(null=True, blank=True)
    has_completed_tutorial = models.BooleanField(default=False)
    last_card_drop = models.DateTimeField(null=True, blank=True)
    last_logo_drop = models.DateTimeField(null=True, blank=True)
    last_manager_drop = models.DateTimeField(null=True, blank=True)
    dms_enabled = models.BooleanField(
        default=True,
        help_text="Whether the bot may send DM notifications to this user",
    )

    # Progression: XP & Daily Streak
    xp = models.PositiveIntegerField(default=0, db_index=True)
    daily_streak = models.PositiveIntegerField(default=0)
    longest_daily_streak = models.PositiveIntegerField(default=0)
    last_streak_date = models.DateField(null=True, blank=True)
    streak_cycle_id = models.PositiveIntegerField(default=1)

    def __str__(self):
        return f"{self.username} ({self.discord_id})"


class PremiumRole(TypedModel):
    """Discord role IDs that automatically grant premium access to /pack_premium."""
    role_id = models.BigIntegerField(unique=True)
    label = models.CharField(
        max_length=100, blank=True,
        help_text="Optional label (e.g. 'Server Booster', 'Patreon T1')"
    )
    added_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.label or 'Role'} ({self.role_id})"


class CardTemplate(TypedModel):
    CARD_TYPES = [
        ("BASE", "Base Card"),
        ("ICON", "Icon Card"),
        ("EVENT", "Event Card"),
        ("PREMIUM", "Premium Card"),
    ]

    POSITIONS = [
        ("LW", "Left Wing"),
        ("ST", "Striker"),
        ("RW", "Right Wing"),
        ("CAM", "Attacking Midfielder"),
        ("CM", "Central Midfielder"),
        ("CDM", "Central Defensive Midfielder"),
        ("LB", "Left Back"),
        ("CB", "Center Back"),
        ("RB", "Right Back"),
        ("GK", "Goalkeeper"),
    ]

    RARITIES = [
        ("Common I", "Common I (11.00%)"),
        ("Common II", "Common II (10.50%)"),
        ("Common III", "Common III (8.50%)"),
        ("Uncommon I", "Uncommon I (8.40%)"),
        ("Uncommon II", "Uncommon II (8.35%)"),
        ("Uncommon III", "Uncommon III (8.25%)"),
        ("Rare I", "Rare I (7.00%)"),
        ("Rare II", "Rare II (6.70%)"),
        ("Rare III", "Rare III (6.30%)"),
        ("Elite I", "Elite I (5.00%)"),
        ("Elite II", "Elite II (4.70%)"),
        ("Elite III", "Elite III (4.30%)"),
        ("Epic I", "Epic I (2.50%)"),
        ("Epic II", "Epic II (2.00%)"),
        ("Epic III", "Epic III (1.50%)"),
        ("Legendary I", "Legendary I (1.40%)"),
        ("Legendary II", "Legendary II (1.35%)"),
        ("Legendary III", "Legendary III (1.25%)"),
        ("Mythic I", "Mythic I (0.40%)"),
        ("Mythic II", "Mythic II (0.30%)"),
        ("Mythic III", "Mythic III (0.20%)"),
        ("Ultimate I", "Ultimate I (0.06%)"),
        ("Ultimate II", "Ultimate II (0.03%)"),
        ("Ultimate III", "Ultimate III (0.01%)"),
        ("Premium", "Premium"),
    ]

    PREMIUM_TYPES = [
        ("CUSTOM", "Custom"),
        ("SBC", "SBC"),
        ("PAID", "Paid"),
    ]

    name = models.CharField(max_length=100)
    position = models.CharField(max_length=5, choices=POSITIONS)
    attack_stat = models.IntegerField()
    defence_stat = models.IntegerField()
    attack_boost_pct = models.IntegerField(default=0, help_text="Percentage boost for attack (e.g. 5 for 5%)")
    defence_boost_pct = models.IntegerField(default=0, help_text="Percentage boost for defence")
    ovr = models.IntegerField(blank=True, null=True)
    rarity = models.CharField(max_length=20, choices=RARITIES, blank=True)
    event_name = models.CharField(max_length=100, default="Base")
    club = models.CharField(max_length=100)
    card_type = models.CharField(max_length=10, choices=CARD_TYPES, default="BASE")
    premium_type = models.CharField(max_length=10, choices=PREMIUM_TYPES, blank=True, null=True, help_text="Backend only classification for Premium cards")
    is_unobtainable = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name="Out of Packs (Unobtainable)",
        help_text="If checked, this card cannot appear in packs, wild spawns, or random pools, but existing copies remain tradeable and playable."
    )
    image_base = models.ImageField(upload_to="card_templates/", blank=True, null=True)

    @property
    def display_name(self):
        if self.event_name and self.event_name.lower() != "base":
            return f"{self.name} ({self.event_name})"
        return self.name

    def __str__(self):
        return f"{self.name} - {self.ovr} {self.rarity} ({self.card_type})"


@receiver(pre_save, sender=CardTemplate)
def update_ovr_and_rarity(sender, instance, **kwargs):
    # Only auto-calculate OVR if not provided or zero
    if not instance.ovr:
        instance.ovr = max(instance.attack_stat, instance.defence_stat)


class UserCard(TypedModel):
    card_id = models.CharField(
        max_length=8, unique=True, default=generate_short_id, editable=False
    )
    owner = models.ForeignKey(
        DiscordUser, on_delete=models.CASCADE, related_name="inventory"
    )
    template = models.ForeignKey(CardTemplate, on_delete=models.CASCADE)
    traded_by = models.ForeignKey(
        DiscordUser, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='cards_traded_away',
        help_text="The user who last traded this card to the current owner"
    )
    caught_at = models.DateTimeField(auto_now_add=True)
    UPGRADE_TIERS = [
        ("NONE", "Standard"),
        ("SILVER", "Silver (+5%)"),
        ("GOLD", "Gold (+10%)"),
        ("DIAMOND", "Diamond (+25%)"),
    ]
    upgrade_tier = models.CharField(max_length=10, choices=UPGRADE_TIERS, default="NONE")

    REFRACTOR_CHOICES = [
        ("NONE", "None"),
        ("RED", "Red Edge (1/50)"),
        ("RAINBOW", "Rainbow Edge (1/100)"),
        ("BLACK", "Black Edge (1/250)"),
        ("GOLD", "Gold Edge (1/800)"),
    ]
    refractor = models.CharField(max_length=10, choices=REFRACTOR_CHOICES, default="NONE")

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        if not self.card_id or self.card_id == "TEMP":
            self.card_id = generate_short_id()
        super().save(*args, **kwargs)
        if is_new and (not self.card_id or self.card_id == "TEMP" or self.card_id.startswith("~")):
            from core.utils import to_base36
            self.card_id = to_base36(self.id)
            super().save(update_fields=["card_id"])

    def __str__(self):
        return f"[{self.card_id}] {self.owner.username}'s {self.template.name}"


class FavouriteCard(TypedModel):
    owner = models.ForeignKey(
        DiscordUser, on_delete=models.CASCADE, related_name="favourites"
    )
    card = models.ForeignKey(
        UserCard, on_delete=models.CASCADE, related_name="favourited_by"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("owner", "card")

    def __str__(self):
        return f"{self.owner.username} ❤️ {self.card.template.name}"


class Logo(TypedModel):
    RARITIES = [
        ("Regular", "Regular"),
        ("Rare", "Rare"),
        ("Legends", "Legends"),
        ("GOAT", "GOAT"),
    ]
    CATEGORY_CHOICES = [
        ("DEFAULT", "Default"),
        ("PREMIUM", "Premium"),
    ]
    BOOST_CHOICES = [
        ("FLAT", "Flat Stat Boost"),
        ("ATTACK", "Attack Boost"),
        ("DEFENCE", "Defence Boost"),
        ("BALANCED", "Balanced (Attack & Defence)"),
        ("COUNTER", "Counter Attack"),
    ]
    name = models.CharField(max_length=100)
    club = models.CharField(max_length=100, blank=True, null=True)
    rarity = models.CharField(max_length=20, choices=RARITIES, default="Regular")
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default="DEFAULT")
    bonus = models.IntegerField(default=1)  # For backwards compatibility with duel matches
    boost_type = models.CharField(max_length=20, choices=BOOST_CHOICES, default="FLAT")
    boost_val = models.IntegerField(default=2, help_text="Percentage or flat bonus")
    preferred_tactic = models.CharField(max_length=20, default="ALL", help_text="Tactic that activates logo boost or ALL")
    image = models.ImageField(upload_to="logos/", blank=True, null=True)

    @property
    def is_premium(self):
        return self.category == "PREMIUM"

    def __str__(self):
        prem = " [PREMIUM]" if self.category == "PREMIUM" else ""
        return f"{self.name} ({self.rarity}){prem}"


class UserOwnedLogo(TypedModel):
    user = models.ForeignKey(
        DiscordUser, on_delete=models.CASCADE, related_name="owned_logos"
    )
    logo = models.ForeignKey(Logo, on_delete=models.CASCADE)
    acquired_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user.username}'s Logo: {self.logo.name}"


class UserLogo(TypedModel):
    owner = models.OneToOneField(
        DiscordUser, on_delete=models.CASCADE, related_name="equipped_logo"
    )
    logo = models.ForeignKey(Logo, on_delete=models.CASCADE)

    def __str__(self):
        return f"{self.owner.username}'s Equipped Logo: {self.logo.name}"


class Lineup(TypedModel):
    owner = models.ForeignKey(DiscordUser, on_delete=models.CASCADE)
    name = models.CharField(max_length=50, default="Lineup 1")
    is_active = models.BooleanField(default=False)
    formation = models.CharField(
        max_length=20, default="433"
    )  # e.g. 433_attack, 442_diamond

    TACTIC_CHOICES = [
        ("balanced", "Balanced"),
        ("attacking", "Attacking"),
        ("defensive", "Defensive"),
        ("possession", "Possession"),
        ("counter", "Counter Attack"),
    ]
    tactic = models.CharField(
        max_length=20, choices=TACTIC_CHOICES, default="balanced"
    )

    # Slots for 11 players
    gk = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_gk",
    )
    df1 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_df1",
    )
    df2 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_df2",
    )
    df3 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_df3",
    )
    df4 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_df4",
    )
    df5 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_df5",
    )
    md1 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_md1",
    )
    md2 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_md2",
    )
    md3 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_md3",
    )
    md4 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_md4",
    )
    md5 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_md5",
    )
    at1 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_at1",
    )
    at2 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_at2",
    )
    at3 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_at3",
    )
    at4 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_at4",
    )

    # 3 substitute slots
    sub1 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_sub1",
    )
    sub2 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_sub2",
    )
    sub3 = models.ForeignKey(
        UserCard,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="slot_sub3",
    )


class PromoCode(TypedModel):
    REWARD_TYPES = [
        ("POINTS", "Points"),
        ("PACK_DAILY", "Daily Pack (Base)"),
        ("PACK_WEEKLY", "Weekly Pack (Icon)"),
        ("PACK_EVENT", "Event Pack (Event)"),
        ("PACK_PREMIUM", "Premium Pack (Icon/Event)"),
        ("PACK_CUSTOM", "Custom / Existing Pack"),
        ("CARD", "Specific Card"),
        ("LOGO", "Club Logo"),
        ("MANAGER", "Manager"),
    ]

    code = models.CharField(max_length=50, unique=True)
    reward_type = models.CharField(max_length=20, choices=REWARD_TYPES)
    reward_points = models.IntegerField(default=0, help_text="Amount of points if reward type is POINTS")
    reward_card = models.ForeignKey(
        CardTemplate, 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True, 
        help_text="Select a specific card if reward type is Specific Card"
    )
    reward_logo = models.ForeignKey(
        "Logo",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="Select a specific club logo if reward type is Club Logo"
    )
    reward_manager = models.ForeignKey(
        "Manager",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="Select a specific manager if reward type is Manager"
    )
    reward_pack = models.ForeignKey(
        "Pack",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="Select any existing/custom Pack from the database (grants to user's pack wallet)"
    )
    reward_pack_amount = models.IntegerField(
        default=1,
        help_text="Number of packs to grant (or cards to roll for inline custom pack)"
    )
    custom_pack_card_type = models.CharField(
        max_length=20,
        choices=[("ANY", "Any")] + CardTemplate.CARD_TYPES,
        default="ANY",
        help_text="Inline custom pack card type (used if reward_type is Custom Pack and no existing Pack is selected)"
    )
    custom_pack_event = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text="Inline custom pack event name filter"
    )
    custom_pack_min_ovr = models.IntegerField(
        blank=True,
        null=True,
        help_text="Inline custom pack minimum OVR"
    )
    custom_pack_max_ovr = models.IntegerField(
        blank=True,
        null=True,
        help_text="Inline custom pack maximum OVR"
    )
    custom_pack_rate_category = models.CharField(
        max_length=50,
        blank=True,
        null=True,
        help_text="Optional RateConfig category (e.g. PACK, PACK_PREMIUM) for inline custom pack"
    )
    uses = models.IntegerField(default=0)
    max_uses = models.IntegerField(default=100)
    expires_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.code


class PromoCodeRedemption(TypedModel):
    """Tracks which users have redeemed which promo codes — one redemption per user per code."""
    user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="promo_redemptions")
    promo_code = models.ForeignKey(PromoCode, on_delete=models.CASCADE, related_name="redemptions")
    redeemed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user", "promo_code")

    def __str__(self):
        return f"{self.user.username} redeemed {self.promo_code.code}"


class ServerSettings(TypedModel):
    guild_id = models.BigIntegerField(unique=True)
    spawn_channel_id = models.BigIntegerField(null=True, blank=True)
    catch_log_channel_id = models.BigIntegerField(null=True, blank=True)
    command_log_channel_id = models.BigIntegerField(null=True, blank=True)

    def __str__(self):
        return f"Server {self.guild_id}"


class Blacklist(TypedModel):
    TYPES = [("USER", "User"), ("GUILD", "Guild")]
    target_id = models.BigIntegerField()
    type = models.CharField(max_length=5, choices=TYPES)
    reason = models.TextField(default="No reason provided")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("target_id", "type")

    def __str__(self):
        return f"{self.type} {self.target_id} — {self.reason}"


class CommandLog(TypedModel):
    guild_id = models.BigIntegerField()
    user_id = models.BigIntegerField()
    command_name = models.CharField(max_length=100)
    timestamp = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user_id} used /{self.command_name} in {self.guild_id}"


class Trade(TypedModel):
    initiator = models.ForeignKey(
        DiscordUser, on_delete=models.CASCADE, related_name="trades_initiated"
    )
    receiver = models.ForeignKey(
        DiscordUser, on_delete=models.CASCADE, related_name="trades_received"
    )
    channel_id = models.BigIntegerField(null=True, blank=True)
    message_id = models.BigIntegerField(null=True, blank=True)
    state_data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        max_length=20,
        default="PENDING",
        choices=[
            ("PENDING", "Pending"),
            ("COMPLETED", "Completed"),
            ("CANCELLED", "Cancelled"),
        ],
    )

    def __str__(self):
        return f"Trade between {self.initiator.username} and {self.receiver.username} - {self.status}"


class TradeItem(TypedModel):
    trade = models.ForeignKey(Trade, on_delete=models.CASCADE, related_name="items")
    card = models.ForeignKey(UserCard, on_delete=models.CASCADE)
    sender = models.ForeignKey(
        DiscordUser, on_delete=models.CASCADE, related_name="sent_trade_items"
    )
    receiver = models.ForeignKey(
        DiscordUser, on_delete=models.CASCADE, related_name="received_trade_items"
    )

    def __str__(self):
        return f"{self.card.template.name} sent by {self.sender.username}"


class RateConfig(TypedModel):
    MODES = [("RARITY", "By Rarity"), ("OVR", "By OVR Range")]

    category = models.CharField(max_length=50, unique=True, help_text="Category or unique slug for this rate config (e.g. PACK_SUMMER)")
    mode = models.CharField(max_length=10, choices=MODES, default="RARITY")

    class Meta:
        verbose_name = "Rate Configuration"
        verbose_name_plural = "Rate Configurations"

    def __str__(self):
        return f"{self.category} — {self.get_mode_display()}"

    def get_rates_summary(self):
        """Build a human-readable summary of active rates with percentages."""
        rates = self.rates.all()
        if not rates.exists():
            return "No rates configured (using config.yml defaults)"
        total = sum(r.weight for r in rates)
        if total == 0:
            return "All weights are 0"
        parts = []
        for r in rates:
            if self.mode == "RARITY":
                parts.append(f"{r.rarity}: {r.percentage}")
            else:
                pct = (r.weight / total) * 100
                parts.append(f"OVR {r.min_ovr}–{r.max_ovr}: {pct:.1f}%")
        return " | ".join(parts)


class SpawnRate(TypedModel):
    config = models.ForeignKey(
        RateConfig, on_delete=models.CASCADE, related_name="rates"
    )

    # For Rarity mode
    rarity = models.CharField(
        max_length=20, choices=CardTemplate.RARITIES, blank=True, null=True,
        help_text="Used when mode is 'By Rarity'"
    )

    # For OVR mode
    min_ovr = models.IntegerField(
        blank=True, null=True, help_text="Min OVR (inclusive). Used when mode is 'By OVR Range'"
    )
    max_ovr = models.IntegerField(
        blank=True, null=True, help_text="Max OVR (inclusive). Used when mode is 'By OVR Range'"
    )

    weight = models.FloatField(
        default=1.0, help_text="Relative weight. Higher = more likely to drop."
    )

    class Meta:
        verbose_name = "Drop Rate"
        verbose_name_plural = "Drop Rates"
        ordering = ["-weight"]

    def __str__(self):
        if self.config.mode == "RARITY":
            return f"{self.rarity}: {self.weight}"
        return f"OVR {self.min_ovr}–{self.max_ovr}: {self.weight}"

    @property
    def percentage(self):
        rates = self.config.rates.all()
        total = sum(r.weight for r in rates)
        if total == 0:
            return "0%"
        
        if self.config.mode == "RARITY" and self.rarity:
            parts = self.rarity.split()
            if len(parts) > 1:
                base_name = parts[0]
                category_total = sum(r.weight for r in rates if r.rarity and r.rarity.startswith(base_name))
                if category_total > 0:
                    sub_pct = (self.weight / category_total) * 100
                    cat_pct = (category_total / total) * 100
                    return f"{sub_pct:.1f}% (of {cat_pct:.1f}% {base_name})"
        
        return f"{(self.weight / total) * 100:.1f}%"


class GameEvent(TypedModel):
    """Time-bound in-game event governing Event Pack SBC availability and optional card retirement."""
    name = models.CharField(max_length=100, unique=True, help_text="Matches CardTemplate.event_name (e.g. 'TOTY 26')")
    slug = models.SlugField(max_length=60, unique=True)
    pack = models.ForeignKey(
        'Pack', on_delete=models.SET_NULL, null=True, blank=True, related_name="events",
        help_text="Corresponding Event Pack for this event"
    )
    start_date = models.DateTimeField(db_index=True)
    end_date = models.DateTimeField(db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    auto_retire_cards_on_end = models.BooleanField(
        default=True,
        help_text="If True, cards with matching event_name are marked Out of Packs once the event ends"
    )

    @property
    def is_currently_live(self) -> bool:
        now = timezone.now()
        return self.is_active and self.start_date <= now <= self.end_date

    def __str__(self):
        return f"{self.name} ({'Live' if self.is_currently_live else 'Inactive'})"


class SBC(TypedModel):
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True, null=True)
    event = models.ForeignKey(
        GameEvent, on_delete=models.SET_NULL, blank=True, null=True, related_name="sbcs",
        help_text="Optional linked Event — SBC is only available while this event is live"
    )
    reward_card = models.ForeignKey(
        CardTemplate, on_delete=models.CASCADE, related_name="sbc_rewards",
        blank=True, null=True,
        help_text="Specific card reward (leave blank if rewarding a pack instead)"
    )
    reward_pack = models.ForeignKey(
        'Pack', on_delete=models.SET_NULL,
        blank=True, null=True, related_name="sbc_rewards",
        help_text="Reward pack to stash (leave blank if rewarding a card instead)"
    )
    reward_pack_count = models.IntegerField(
        default=1,
        help_text="Number of packs to stash as reward"
    )
    is_active = models.BooleanField(default=True)
    start_date = models.DateTimeField(blank=True, null=True)
    end_date = models.DateTimeField(blank=True, null=True)
    max_completions_per_user = models.IntegerField(
        default=0, help_text="0 = unlimited/repeatable while active"
    )
    cooldown_hours = models.FloatField(
        default=0.0, help_text="Optional cooldown between completions in hours (0 = no cooldown)"
    )

    def __str__(self):
        return f"{self.name} (Active: {self.is_active})"


class UserSBCCompletion(TypedModel):
    user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="sbc_completions")
    sbc = models.ForeignKey(SBC, on_delete=models.CASCADE, related_name="completions")
    completed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["user", "sbc", "-completed_at"])]

    def __str__(self):
        return f"{self.user.username} completed {self.sbc.name}"


class SBCRequirement(TypedModel):
    sbc = models.ForeignKey(SBC, on_delete=models.CASCADE, related_name="requirements")
    quantity = models.IntegerField(default=1)

    # Flexible Requirement Fields
    specific_template = models.ForeignKey(
        CardTemplate, on_delete=models.CASCADE, blank=True, null=True, related_name="+"
    )
    min_ovr = models.IntegerField(blank=True, null=True)
    required_rarity = models.CharField(
        max_length=20, choices=CardTemplate.RARITIES, blank=True, null=True
    )
    required_club = models.CharField(max_length=100, blank=True, null=True)
    required_event = models.CharField(
        max_length=255, blank=True, null=True,
        help_text="Require card from specific event(s), comma-separated (e.g. 'Snowscape' or 'Snowscape, TOTY')"
    )
    required_position = models.CharField(
        max_length=5, choices=CardTemplate.POSITIONS, blank=True, null=True
    )

    def __str__(self):
        conditions = []
        if self.specific_template:
            conditions.append(f"Template: {self.specific_template.name} ({self.specific_template.ovr})")
        if self.min_ovr:
            conditions.append(f"{self.min_ovr}+ OVR")
        if self.required_event:
            conditions.append(f"Event: {self.required_event}")
        if self.required_rarity:
            conditions.append(f"Rarity: {self.required_rarity}")
        if self.required_club:
            conditions.append(f"Club: {self.required_club}")
        if self.required_position:
            conditions.append(f"Position: {self.required_position}")
        
        cond_str = ", ".join(conditions) if conditions else "Any Card"
        return f"{self.quantity}x [{cond_str}]"


class Pack(TypedModel):
    name = models.CharField(max_length=100, help_text="Display name of the pack")
    code = models.CharField(max_length=50, unique=True, help_text="Unique slug for commands (e.g., 'summer', 'daily')")
    cooldown_days = models.FloatField(default=1.0)
    is_premium_only = models.BooleanField(default=False)
    is_weekly_grant = models.BooleanField(
        default=False,
        help_text="If True, all users automatically receive this pack once every 7 days in their pack wallet"
    )
    is_event_pack = models.BooleanField(
        default=False,
        db_index=True,
        help_text="If True, obtainable only via active Event SBC (plus admin commands & message rewards)"
    )
    is_player_pick = models.BooleanField(
        default=False,
        help_text="If True, opening reveals an animated multi-card Player Pick instead of a single card"
    )
    pick_choices = models.PositiveSmallIntegerField(
        default=3,
        help_text="Number of cards presented to pick from (e.g. 3 or 4)"
    )
    
    CARD_TYPE_CHOICES = [("ANY", "Any"), ("ICON_EVENT", "Icon or Event")] + CardTemplate.CARD_TYPES
    card_type_filter = models.CharField(max_length=20, choices=CARD_TYPE_CHOICES, default="ANY")
    event_name_filter = models.CharField(
        max_length=500, blank=True, null=True,
        help_text="Require specific event(s) — select multiple on the dashboard or separate with commas (e.g. 'Snowscape, TOTY')"
    )
    min_ovr_filter = models.IntegerField(
        blank=True, null=True,
        help_text="Minimum OVR for cards in this pack (inclusive)"
    )
    max_ovr_filter = models.IntegerField(
        blank=True, null=True,
        help_text="Maximum OVR for cards in this pack (inclusive)"
    )
    
    rate_config_category = models.CharField(
        max_length=50, 
        blank=True, 
        null=True,
        help_text="The category string matching a RateConfig (e.g., PACK, PACK_PREMIUM, or PACK_CUSTOM)"
    )

    def get_event_names(self) -> list[str]:
        """Returns a cleaned list of configured event names for this pack (supports multi-event packs)."""
        if not self.event_name_filter:
            return []
        return [e.strip() for e in str(self.event_name_filter).split(",") if e.strip()]

    def __str__(self):
        return f"{self.name} ({self.code})"


class UserPack(TypedModel):
    user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="packs")
    pack = models.ForeignKey(Pack, on_delete=models.CASCADE)
    stash_count = models.IntegerField(default=0, help_text="Number of packs the user has stashed (bypasses cooldown)")
    last_opened_at = models.DateTimeField(null=True, blank=True)
    last_weekly_grant = models.DateTimeField(
        null=True, blank=True,
        help_text="Timestamp of when the user was last granted their weekly free pack"
    )

    class Meta:
        unique_together = ("user", "pack")

    def __str__(self):
        return f"{self.user.username} - {self.pack.name} ({self.stash_count})"


class PendingPlayerPick(TypedModel):
    """Persists an active unopened Player Pick so users cannot re-roll by dismissing or timing out."""
    user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="pending_picks")
    pack = models.ForeignKey(Pack, on_delete=models.CASCADE)
    offered_cards = models.JSONField(default=list, help_text="List of {template_id, refractor} dicts")
    created_at = models.DateTimeField(auto_now_add=True)
    is_claimed = models.BooleanField(default=False, db_index=True)

    class Meta:
        indexes = [models.Index(fields=["user", "is_claimed"])]

    def __str__(self):
        return f"{self.user.username} - Pending {self.pack.name} ({'Claimed' if self.is_claimed else 'Open'})"


class Season(TypedModel):
    name = models.CharField(max_length=100, unique=True, help_text="e.g., 'Season 1'")
    is_active = models.BooleanField(default=False)
    start_date = models.DateTimeField(auto_now_add=True)
    end_date = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.name} (Active: {self.is_active})"


class Referral(TypedModel):
    STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("COMPLETED", "Completed"),
    ]
    inviter = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="referrals_sent")
    invited_user = models.OneToOneField(DiscordUser, on_delete=models.CASCADE, related_name="referral_received")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING")
    season = models.ForeignKey(Season, on_delete=models.SET_NULL, null=True, blank=True, related_name="referrals")
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.inviter.username} -> {self.invited_user.username} ({self.status})"


class ReferralMilestone(TypedModel):
    """Dashboard-configurable invite milestone rewards shown in /md invite and awarded on completion."""
    REWARD_TYPES = [
        ("INFO_ONLY", "Manual / Ticket Reward (Text Only)"),
        ("POINTS", "Points (Auto-Grant)"),
        ("PACK", "Pack / Player Pick (Auto-Grant)"),
        ("CARD", "Specific Card (Auto-Grant)"),
        ("LOGO", "Club Logo (Auto-Grant)"),
        ("MANAGER", "Manager (Auto-Grant)"),
    ]
    required_invites = models.PositiveIntegerField(unique=True, help_text="Number of completed invites required (e.g. 1, 3, 5, 10, 25)")
    reward_label = models.CharField(max_length=150, help_text="Display text shown on /md invite (e.g. 'Rare Card', '2x Event Pack')")
    reward_type = models.CharField(max_length=20, choices=REWARD_TYPES, default="INFO_ONLY")
    amount = models.IntegerField(default=1)
    pack = models.ForeignKey("Pack", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    card = models.ForeignKey("CardTemplate", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    logo = models.ForeignKey("Logo", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    manager = models.ForeignKey("Manager", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["required_invites"]

    def __str__(self):
        return f"{self.required_invites} Invite(s): {self.reward_label}"


class ObjectiveRewardPoolItem(TypedModel):
    REWARD_TYPES = [
        ("POINTS", "Points"),
        ("PACK", "Pack"),
        ("CARD", "Specific Card"),
        ("LOGO", "Club Logo"),
        ("MANAGER", "Manager"),
    ]
    name = models.CharField(max_length=100)
    reward_type = models.CharField(max_length=20, choices=REWARD_TYPES)
    amount = models.IntegerField(default=1, help_text="Amount of points or packs")
    pack = models.ForeignKey("Pack", on_delete=models.SET_NULL, null=True, blank=True)
    card = models.ForeignKey("CardTemplate", on_delete=models.SET_NULL, null=True, blank=True)
    logo = models.ForeignKey("Logo", on_delete=models.SET_NULL, null=True, blank=True)
    manager = models.ForeignKey("Manager", on_delete=models.SET_NULL, null=True, blank=True)
    weight = models.IntegerField(default=10, help_text="Higher weight = more likely to drop")

    def __str__(self):
        return f"{self.name} (Weight: {self.weight})"


class DailyObjectiveTemplate(TypedModel):
    OBJECTIVE_TYPES = [
        ("open_pack", "Open Packs"),
        ("perform_trade", "Perform Trades"),
        ("play_match", "Play Matches"),
        ("finish_sbc", "Finish SBC"),
        ("claim_card", "Claim Cards"),
        ("play_wager", "Play Wagers"),
    ]
    objective_type = models.CharField(max_length=20, choices=OBJECTIVE_TYPES)
    target_amount = models.IntegerField(default=1)
    description = models.CharField(max_length=200, help_text="e.g. Play 3 matches")
    xp_reward = models.PositiveIntegerField(default=100, help_text="Star Pass & Profile XP awarded on claim")

    def __str__(self):
        return f"{self.description} ({self.objective_type}: {self.target_amount})"


class UserDailyObjective(TypedModel):
    user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="daily_objectives")
    template = models.ForeignKey(DailyObjectiveTemplate, on_delete=models.CASCADE)
    date = models.DateField(default=utc_today)
    progress = models.IntegerField(default=0)
    is_claimed = models.BooleanField(default=False)

    class Meta:
        unique_together = ("user", "template", "date")
        indexes = [models.Index(fields=["user", "date"])]

    def __str__(self):
        return f"{self.user.username} - {self.template.description} - {self.date}"


class WeeklyObjectiveRewardPoolItem(TypedModel):
    REWARD_TYPES = [
        ("POINTS", "Points"),
        ("PACK", "Pack"),
        ("CARD", "Specific Card"),
        ("LOGO", "Club Logo"),
        ("MANAGER", "Manager"),
    ]
    name = models.CharField(max_length=100)
    reward_type = models.CharField(max_length=20, choices=REWARD_TYPES)
    amount = models.IntegerField(default=1000, help_text="Amount of points or packs")
    pack = models.ForeignKey("Pack", on_delete=models.SET_NULL, null=True, blank=True)
    card = models.ForeignKey("CardTemplate", on_delete=models.SET_NULL, null=True, blank=True)
    logo = models.ForeignKey("Logo", on_delete=models.SET_NULL, null=True, blank=True)
    manager = models.ForeignKey("Manager", on_delete=models.SET_NULL, null=True, blank=True)
    weight = models.IntegerField(default=10, help_text="Higher weight = more likely to drop")

    def __str__(self):
        return f"[Weekly] {self.name} (Weight: {self.weight})"


class WeeklyObjectiveTemplate(TypedModel):
    objective_type = models.CharField(max_length=20, choices=DailyObjectiveTemplate.OBJECTIVE_TYPES)
    target_amount = models.IntegerField(default=5)
    description = models.CharField(max_length=200, help_text="e.g. Win 10 matches this week")

    REWARD_CHOICES = [
        ("DEFAULT_POOL", "Draw from Weekly Reward Pool"),
        ("POINTS", "Specific Points"),
        ("PACK", "Specific Pack"),
        ("CARD", "Specific Card"),
        ("LOGO", "Specific Club Logo"),
        ("MANAGER", "Specific Manager"),
    ]
    reward_type = models.CharField(max_length=20, choices=REWARD_CHOICES, default="DEFAULT_POOL")
    reward_amount = models.IntegerField(default=500, help_text="Points amount or number of packs if specified")
    reward_pack = models.ForeignKey("Pack", on_delete=models.SET_NULL, null=True, blank=True, help_text="Specific pack reward (optional)")
    reward_card = models.ForeignKey("CardTemplate", on_delete=models.SET_NULL, null=True, blank=True, help_text="Specific card reward (optional)")
    reward_logo = models.ForeignKey("Logo", on_delete=models.SET_NULL, null=True, blank=True, help_text="Specific club logo reward (optional)")
    reward_manager = models.ForeignKey("Manager", on_delete=models.SET_NULL, null=True, blank=True, help_text="Specific manager reward (optional)")
    xp_reward = models.PositiveIntegerField(default=300, help_text="Star Pass & Profile XP awarded on claim")

    def __str__(self):
        return f"{self.description} ({self.objective_type}: {self.target_amount})"


class UserWeeklyObjective(TypedModel):
    user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="weekly_objectives")
    template = models.ForeignKey(WeeklyObjectiveTemplate, on_delete=models.CASCADE)
    week_start = models.DateField(help_text="Monday of the active week")
    progress = models.IntegerField(default=0)
    is_claimed = models.BooleanField(default=False)

    class Meta:
        unique_together = ("user", "template", "week_start")
        indexes = [models.Index(fields=["user", "week_start"])]

    def __str__(self):
        return f"{self.user.username} - {self.template.description} - Week {self.week_start}"


class SimSeason(TypedModel):
    name = models.CharField(max_length=100)
    started_by_user_id = models.BigIntegerField(
        null=True,
        blank=True,
        help_text="User ID (Discord ID or Panel User ID) of the person who started this season"
    )
    started_by_username = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        help_text="Username of the person who started this season"
    )
    start_date = models.DateTimeField(auto_now_add=True)
    end_date = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class SimSeasonPlayer(TypedModel):
    season = models.ForeignKey(SimSeason, on_delete=models.CASCADE, related_name="players")
    user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="sim_seasons")
    trophies = models.IntegerField(default=1000)
    wins = models.IntegerField(default=0)
    losses = models.IntegerField(default=0)
    draws = models.IntegerField(default=0)

    class Meta:
        unique_together = ("season", "user")
        indexes = [models.Index(fields=["season", "-trophies"])]

    def __str__(self):
        return f"{self.user.username} - {self.season.name} ({self.trophies} Trophies)"


class UserCardSimStats(TypedModel):
    """Career Quick Sim statistics for an individual owned UserCard."""
    user_card = models.OneToOneField(UserCard, on_delete=models.CASCADE, related_name="sim_stats")
    matches_played = models.PositiveIntegerField(default=0)
    wins = models.PositiveIntegerField(default=0)
    draws = models.PositiveIntegerField(default=0)
    losses = models.PositiveIntegerField(default=0)
    goals = models.PositiveIntegerField(default=0, db_index=True)
    assists = models.PositiveIntegerField(default=0, db_index=True)
    shots = models.PositiveIntegerField(default=0)
    shots_on_target = models.PositiveIntegerField(default=0)
    saves = models.PositiveIntegerField(default=0, db_index=True)
    goals_conceded = models.PositiveIntegerField(default=0)
    clean_sheets = models.PositiveIntegerField(default=0)
    yellow_cards = models.PositiveIntegerField(default=0)
    red_cards = models.PositiveIntegerField(default=0)
    motm_awards = models.PositiveIntegerField(default=0, db_index=True)
    penalties_scored = models.PositiveIntegerField(default=0)
    penalties_saved = models.PositiveIntegerField(default=0)
    rating_sum = models.FloatField(default=0.0)

    class Meta:
        indexes = [
            models.Index(fields=["-goals"]),
            models.Index(fields=["-assists"]),
            models.Index(fields=["-saves"]),
            models.Index(fields=["-motm_awards"]),
        ]

    @property
    def avg_rating(self) -> float:
        return round(self.rating_sum / self.matches_played, 2) if self.matches_played > 0 else 0.0

    def __str__(self):
        return f"SimStats: {self.user_card.template.name} (#{self.user_card.card_id}) - {self.goals}G {self.assists}A"


class SimMatchRecord(TypedModel):
    """Completed Quick Sim match audit & summary record."""
    season = models.ForeignKey(SimSeason, on_delete=models.SET_NULL, null=True, blank=True, related_name="matches")
    home_user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="sim_matches_home")
    away_user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="sim_matches_away")
    home_score = models.PositiveSmallIntegerField(default=0)
    away_score = models.PositiveSmallIntegerField(default=0)
    pen_home_score = models.PositiveSmallIntegerField(null=True, blank=True)
    pen_away_score = models.PositiveSmallIntegerField(null=True, blank=True)
    winner = models.ForeignKey(DiscordUser, on_delete=models.SET_NULL, null=True, blank=True, related_name="sim_matches_won")
    motm_card = models.ForeignKey(UserCard, on_delete=models.SET_NULL, null=True, blank=True, related_name="motm_matches")
    motm_rating = models.FloatField(null=True, blank=True)
    played_at = models.DateTimeField(auto_now_add=True, db_index=True)

    def __str__(self):
        pen = f" ({self.pen_home_score}-{self.pen_away_score} pens)" if self.pen_home_score is not None else ""
        return f"{self.home_user.username} {self.home_score}-{self.away_score}{pen} {self.away_user.username}"


class StarPassSeason(TypedModel):
    """FC-style Star Pass season with XP progression tiers."""
    name = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True, db_index=True)
    start_date = models.DateTimeField(auto_now_add=True)
    end_date = models.DateTimeField(null=True, blank=True)
    started_by_user_id = models.BigIntegerField(null=True, blank=True)
    started_by_username = models.CharField(max_length=100, null=True, blank=True)

    def __str__(self):
        return f"{self.name} ({'Active' if self.is_active else 'Ended'})"


class StarPassTier(TypedModel):
    REWARD_TYPES = [
        ("NONE", "None"),
        ("POINTS", "Points"),
        ("PACK", "Pack / Player Pick"),
        ("CARD", "Specific Card"),
        ("LOGO", "Club Logo"),
        ("MANAGER", "Manager"),
    ]
    season = models.ForeignKey(StarPassSeason, on_delete=models.CASCADE, related_name="tiers")
    level = models.PositiveIntegerField()
    required_xp = models.PositiveIntegerField(help_text="Cumulative seasonal XP required to unlock this level")

    free_reward_type = models.CharField(max_length=20, choices=REWARD_TYPES, default="POINTS")
    free_amount = models.IntegerField(default=500)
    free_pack = models.ForeignKey(Pack, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    free_card = models.ForeignKey(CardTemplate, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    free_logo = models.ForeignKey("Logo", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    free_manager = models.ForeignKey("Manager", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    premium_reward_type = models.CharField(max_length=20, choices=REWARD_TYPES, default="NONE")
    premium_amount = models.IntegerField(default=1)
    premium_pack = models.ForeignKey(Pack, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    premium_card = models.ForeignKey(CardTemplate, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    premium_logo = models.ForeignKey("Logo", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    premium_manager = models.ForeignKey("Manager", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        unique_together = ("season", "level")
        ordering = ["level"]

    def __str__(self):
        return f"{self.season.name} - Lv.{self.level} ({self.required_xp} XP)"


class UserStarPass(TypedModel):
    season = models.ForeignKey(StarPassSeason, on_delete=models.CASCADE, related_name="participants")
    user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="star_passes")
    xp = models.PositiveIntegerField(default=0)
    has_premium_pass = models.BooleanField(default=False)

    class Meta:
        unique_together = ("season", "user")
        indexes = [models.Index(fields=["season", "-xp", "user"])]

    def __str__(self):
        return f"{self.user.username} - {self.season.name} ({self.xp} XP)"


class UserStarPassClaim(TypedModel):
    TRACK_CHOICES = [("FREE", "Free"), ("PREMIUM", "Premium")]
    user_pass = models.ForeignKey(UserStarPass, on_delete=models.CASCADE, related_name="claims")
    tier = models.ForeignKey(StarPassTier, on_delete=models.CASCADE)
    track = models.CharField(max_length=10, choices=TRACK_CHOICES, default="FREE")
    claimed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user_pass", "tier", "track")

    def __str__(self):
        return f"{self.user_pass.user.username} claimed Lv.{self.tier.level} ({self.track})"


class StreakRewardMilestone(TypedModel):
    """Guaranteed daily streak milestone rewards (e.g. Day 3, Day 7, Day 15 — repeats every 15 days)."""
    REWARD_TYPES = [
        ("POINTS", "Points"),
        ("PACK", "Pack / Player Pick"),
        ("CARD", "Specific Card"),
        ("LOGO", "Club Logo"),
        ("MANAGER", "Manager"),
    ]
    day_number = models.PositiveIntegerField(unique=True, help_text="Cycle day (e.g. 3, 7, 15)")
    name = models.CharField(max_length=100)
    reward_type = models.CharField(max_length=20, choices=REWARD_TYPES, default="POINTS")
    amount = models.IntegerField(default=1000)
    pack = models.ForeignKey(Pack, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    card = models.ForeignKey(CardTemplate, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    logo = models.ForeignKey("Logo", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    manager = models.ForeignKey("Manager", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    xp_bonus = models.PositiveIntegerField(default=150)

    class Meta:
        ordering = ["day_number"]

    def __str__(self):
        return f"Day {self.day_number}: {self.name}"


class SimTrophyMilestone(TypedModel):
    """Dashboard-configurable ELO / Trophy grind milestones with automatic inbox rewards."""
    REWARD_TYPES = [
        ("POINTS", "Points"),
        ("PACK", "Pack / Player Pick"),
        ("CARD", "Specific Card"),
        ("LOGO", "Club Logo"),
        ("MANAGER", "Manager"),
    ]
    season = models.ForeignKey(
        SimSeason, on_delete=models.CASCADE, null=True, blank=True, related_name="trophy_milestones",
        help_text="Leave blank to apply to ALL Quick Sim seasons automatically"
    )
    required_trophies = models.PositiveIntegerField(db_index=True, help_text="Trophy / cup threshold (e.g. 1100, 1200, 1350)")
    name = models.CharField(max_length=100, help_text="e.g. 'Division III Promotion — 1100 Cups'")
    reward_type = models.CharField(max_length=20, choices=REWARD_TYPES, default="POINTS")
    amount = models.IntegerField(default=1000)
    pack = models.ForeignKey(Pack, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    card = models.ForeignKey(CardTemplate, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    logo = models.ForeignKey("Logo", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    manager = models.ForeignKey("Manager", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["required_trophies"]

    def __str__(self):
        scope = self.season.name if self.season_id else "All Seasons"
        return f"{self.required_trophies} 🏆 — {self.name} ({scope})"


class UserSimTrophyMilestoneClaim(TypedModel):
    user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="sim_milestone_claims")
    season = models.ForeignKey(SimSeason, on_delete=models.CASCADE, related_name="milestone_claims")
    milestone = models.ForeignKey(SimTrophyMilestone, on_delete=models.CASCADE)
    claimed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user", "season", "milestone")

    def __str__(self):
        return f"{self.user.username} claimed {self.milestone.required_trophies}🏆 ({self.season.name})"


class TopGGVoteLog(TypedModel):
    """Audit log of Top.gg vote webhook callbacks."""
    user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="topgg_votes")
    is_weekend = models.BooleanField(default=False)
    packs_granted = models.PositiveSmallIntegerField(default=1)
    points_granted = models.IntegerField(default=250)
    voted_at = models.DateTimeField(auto_now_add=True, db_index=True)

    def __str__(self):
        return f"{self.user.username} voted on Top.gg ({'Weekend 2x' if self.is_weekend else 'Standard'})"


class UserStreakClaim(TypedModel):
    user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE, related_name="streak_claims")
    milestone = models.ForeignKey(StreakRewardMilestone, on_delete=models.CASCADE)
    cycle_id = models.PositiveIntegerField(default=1)
    claimed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user", "milestone", "cycle_id")

    def __str__(self):
        return f"{self.user.username} claimed Day {self.milestone.day_number} (Cycle {self.cycle_id})"


class TradeObjectiveLog(TypedModel):
    trade = models.ForeignKey(Trade, on_delete=models.CASCADE)
    user = models.ForeignKey(DiscordUser, on_delete=models.CASCADE)
    date = models.DateField(auto_now_add=True)

    class Meta:
        unique_together = ("trade", "user")

    def __str__(self):
        return f"Trade #{self.trade.id} - {self.user.username}"


class Manager(TypedModel):
    RARITY_CHOICES = [
        ("Regular", "Regular"),
        ("Rare", "Rare"),
        ("Legends", "Legends"),
        ("GOAT", "GOAT"),
    ]
    CATEGORY_CHOICES = [
        ("DEFAULT", "Default"),
        ("PREMIUM", "Premium"),
    ]
    name = models.CharField(max_length=100)
    nationality = models.CharField(max_length=100, blank=True, null=True)
    rarity = models.CharField(max_length=20, choices=RARITY_CHOICES, default="Regular")
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default="DEFAULT")
    image = models.ImageField(upload_to="managers/", blank=True, null=True)

    preferred_formation = models.CharField(
        max_length=20, default="433", help_text="Preferred formation e.g. 433, 442, or ALL"
    )
    BOOST_CHOICES = [
        ("ATTACKING", "Attacking Boost"),
        ("DEFENCE", "Defence Boost"),
        ("BALANCED", "Balanced (Attack & Defence)"),
        ("COUNTER_ATTACKING", "Counter Attacking Boost"),
        ("NONE", "No Boost"),
    ]
    boost_type = models.CharField(
        max_length=20, choices=BOOST_CHOICES, default="ATTACKING",
        help_text="Legacy/Default boost type"
    )
    formation_boost_type = models.CharField(
        max_length=20, choices=BOOST_CHOICES, default="ATTACKING",
        help_text="Boost applied when formation matches"
    )
    formation_boost_pct = models.IntegerField(
        default=5, help_text="Percentage boost when formation matches (e.g. 5 for 5%)"
    )

    TACTIC_CHOICES = [
        ("ALL", "Any Tactic"),
        ("balanced", "Balanced"),
        ("attacking", "Attacking"),
        ("defensive", "Defensive"),
        ("possession", "Possession"),
        ("counter", "Counter Attack"),
    ]
    preferred_tactic = models.CharField(
        max_length=20, choices=TACTIC_CHOICES, default="ALL",
        help_text="Tactic that triggers tactic boost, or ALL"
    )
    tactic_boost_type = models.CharField(
        max_length=20, choices=BOOST_CHOICES, default="NONE",
        help_text="Boost applied when team tactic matches"
    )
    tactic_boost_pct = models.IntegerField(
        default=0, help_text="Percentage boost when tactic matches"
    )

    @property
    def is_premium(self):
        return self.category == "PREMIUM"

    def __str__(self):
        prem = " [PREMIUM]" if self.category == "PREMIUM" else ""
        return f"{self.name} ({self.rarity}){prem}"


class UserOwnedManager(TypedModel):
    user = models.ForeignKey(
        DiscordUser, on_delete=models.CASCADE, related_name="owned_managers"
    )
    manager = models.ForeignKey(Manager, on_delete=models.CASCADE)
    acquired_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user.username}'s Manager: {self.manager.name}"


class UserManager(TypedModel):
    owner = models.OneToOneField(DiscordUser, on_delete=models.CASCADE, related_name="equipped_manager")
    manager = models.ForeignKey(Manager, on_delete=models.CASCADE)

    def __str__(self):
        return f"{self.owner.username}'s Equipped Manager: {self.manager.name}"

