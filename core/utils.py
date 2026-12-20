import io
import os
import random

import discord
from asgiref.sync import sync_to_async
from django.db import models
from discord import app_commands
from django.conf import settings as django_settings
from PIL import Image, ImageDraw, ImageFont

from core.settings import settings

from .models import CardTemplate, DiscordUser, UserCard


async def player_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    from core.models import DiscordUser, UserCard

    user, _ = await DiscordUser.objects.aget_or_create(
        discord_id=interaction.user.id, defaults={"username": interaction.user.name}
    )

    @sync_to_async
    def get_choices():
        qs = UserCard.objects.filter(owner=user).select_related("template")
        if current:
            # Search by ID or Name
            qs = qs.filter(
                models.Q(card_id__icontains=current)
                | models.Q(template__name__icontains=current)
            )
        return list(qs[:25])

    cards = await get_choices()
    choices = []
    for c in cards:
        name = c.template.display_name
        label = f"#{c.card_id} {name} ({c.template.ovr} OVR)"
        choices.append(app_commands.Choice(name=label, value=c.card_id))
    return choices


async def template_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    from core.models import CardTemplate
    from django.db.models import Q

    @sync_to_async
    def get_choices():
        qs = CardTemplate.objects.all()
        if current:
            qs = qs.filter(
                Q(name__icontains=current)
                | Q(event_name__icontains=current)
                | Q(card_type__icontains=current)
                | Q(rarity__icontains=current)
            )
        return list(qs.order_by("-ovr")[:25])

    templates = await get_choices()
    choices = []
    for t in templates:
        prem_badge = " ⭐[PREMIUM]" if t.card_type == "PREMIUM" else ""
        unob_badge = " 🚫[UNOB]" if getattr(t, "is_unobtainable", False) else ""
        label = f"{t.display_name} ({t.ovr} OVR, {t.rarity}){prem_badge}{unob_badge}"[:100]
        val = f"{t.name}|{t.event_name}" if t.event_name else t.name
        choices.append(app_commands.Choice(name=label, value=val))
    return choices


SOFIFA_POS_MAP = {
    "ST": "ST",
    "LS": "ST",
    "RS": "ST",
    "CF": "ST",
    "RW": "RW",
    "RF": "RW",
    "LW": "LW",
    "LF": "LW",
    "CAM": "CAM",
    "LAM": "CAM",
    "RAM": "CAM",
    "CM": "CM",
    "LCM": "CM",
    "RCM": "CM",
    "CDM": "CDM",
    "LDM": "CDM",
    "RDM": "CDM",
    "CB": "CB",
    "LCB": "CB",
    "RCB": "CB",
    "LB": "LB",
    "LWB": "LB",
    "RB": "RB",
    "RWB": "RB",
    "GK": "GK",
}


def map_sofifa_pos(pos_str):
    """Maps a SoFIFA position string (e.g. 'CAM') to our model's choices."""
    return SOFIFA_POS_MAP.get(pos_str.upper(), "ST")


def get_drop_config(category):
    """
    Fetch the current drop rate configuration from the database.
    Falls back to config.yml settings if no database entries exist.
    """
    from .models import RateConfig

    config = RateConfig.objects.filter(category=category).first()
    if not config:
        # No config in DB at all — fall back to config.yml rarity weights
        return "RARITY", settings.rarity_weights

    rates = config.rates.all()

    if config.mode == "RARITY":
        if not rates.exists():
            return "RARITY", settings.rarity_weights
        weights = {r.rarity: r.weight for r in rates if r.rarity}
        if not weights:
            return "RARITY", settings.rarity_weights
        return "RARITY", weights
    else:
        # mode == 'OVR'
        if not rates.exists():
            return "RARITY", settings.rarity_weights
        ovr_ranges = [
            (r.min_ovr, r.max_ovr, r.weight)
            for r in rates
            if r.min_ovr is not None and r.max_ovr is not None
        ]
        if not ovr_ranges:
            return "RARITY", settings.rarity_weights
        return "OVR", ovr_ranges


def get_fallback_rarities(rolled_rarity):
    if not rolled_rarity or " " not in rolled_rarity:
        return [rolled_rarity]
    try:
        base_category, level = rolled_rarity.split(" ", 1)
        if level not in ("I", "II", "III"):
            return [rolled_rarity]
    except Exception:
        return [rolled_rarity]

    # Step downward/nearest instead of jumping upward from I -> III
    order_map = {
        "I": ["I", "II", "III"],
        "II": ["II", "I", "III"],
        "III": ["III", "II", "I"],
    }
    return [f"{base_category} {lvl}" for lvl in order_map[level]]


def _parse_event_names(event_name_filter) -> list[str]:
    """Parses a single event name, comma-separated string, or iterable into a cleaned list."""
    if not event_name_filter:
        return []
    if isinstance(event_name_filter, (list, tuple, set)):
        out = []
        for item in event_name_filter:
            if item:
                out.extend(p.strip() for p in str(item).split(",") if p.strip())
        return out
    return [p.strip() for p in str(event_name_filter).split(",") if p.strip()]


def base_pool_queryset(allow_premium: bool = False, allow_unobtainable: bool = False):
    """
    Central safe CardTemplate pool for ALL random spawns, packs, picks, and fallbacks.
    Guarantees PREMIUM cards (by card_type, rarity, OR premium_type), CUSTOM cards,
    and Out-of-Packs (is_unobtainable) cards can NEVER leak into regular pools even at 96-99 OVR caps.
    """
    from django.db.models import Q
    qs = CardTemplate.objects.all()
    if not allow_premium:
        qs = qs.exclude(
            Q(card_type="PREMIUM")
            | Q(rarity__iexact="Premium")
            | Q(rarity__iexact="Custom")
            | Q(event_name__iexact="Custom")
            | (Q(premium_type__isnull=False) & ~Q(premium_type=""))
        )
    if not allow_unobtainable:
        qs = qs.filter(is_unobtainable=False)
    return qs


def retire_expired_events() -> int:
    """Marks cards of ended GameEvents (with auto_retire_cards_on_end=True) Out of Packs & deactivates expired event SBCs."""
    from django.utils import timezone
    from .models import GameEvent
    now = timezone.now()
    ended_events = list(GameEvent.objects.filter(is_active=True, end_date__lt=now))
    retired_cards = 0
    for ev in ended_events:
        if ev.auto_retire_cards_on_end:
            retired_cards += CardTemplate.objects.filter(
                event_name__iexact=ev.name, is_unobtainable=False
            ).update(is_unobtainable=True)
        ev.is_active = False
        ev.save(update_fields=["is_active"])
        ev.sbcs.filter(is_active=True).update(is_active=False)
    return retired_cards


def pick_random_card(
    category,
    card_type_filter=None,
    event_name_filter=None,
    min_ovr_filter=None,
    max_ovr_filter=None,
    strict=False,
    allow_unobtainable=False,
    exclude_ids=None,
):
    """
    Pick a random card based on the current drop rate configuration.
    Strictly excludes PREMIUM cards (unless explicitly requested) and is_unobtainable cards
    (unless allow_unobtainable=True, e.g. for already-stashed old event packs).
    """
    mode, weights = get_drop_config(category)

    # Normalize ICON_EVENT shorthand
    if card_type_filter == "ICON_EVENT":
        card_type_filter = ["ICON", "EVENT"]
    elif card_type_filter == "ANY":
        card_type_filter = None

    allow_premium = (
        card_type_filter == "PREMIUM"
        or (isinstance(card_type_filter, list) and "PREMIUM" in card_type_filter)
    )

    safe_base = base_pool_queryset(
        allow_premium=allow_premium, allow_unobtainable=allow_unobtainable
    )
    if exclude_ids:
        safe_base = safe_base.exclude(id__in=exclude_ids)

    event_names = _parse_event_names(event_name_filter)

    def _apply_extra_filters(qs):
        from django.db.models import Q
        if event_names:
            ev_q = Q()
            for ev in event_names:
                ev_q |= Q(event_name__iexact=ev)
            qs = qs.filter(ev_q)
        if min_ovr_filter is not None:
            qs = qs.filter(ovr__gte=min_ovr_filter)
        if max_ovr_filter is not None:
            qs = qs.filter(ovr__lte=max_ovr_filter)
        return qs

    allowed_types = None
    if card_type_filter:
        if isinstance(card_type_filter, list):
            allowed_types = list(card_type_filter)
            possible = ["BASE", "ICON", "EVENT"]
            all_weights = [90, 7, 3]
            filtered_types = [t for t in possible if t in allowed_types]
            filtered_weights = [w for t, w in zip(possible, all_weights) if t in allowed_types]
            chosen_type = (
                random.choices(filtered_types, weights=filtered_weights, k=1)[0]
                if filtered_types
                else random.choice(allowed_types)
            )
        else:
            allowed_types = [card_type_filter]
            chosen_type = card_type_filter
    else:
        if event_names:
            chosen_type = None
        else:
            chosen_type = random.choices(["BASE", "ICON", "EVENT"], weights=[90, 7, 3], k=1)[0]

    def _pick_from_qs(qs):
        if not qs or not qs.exists():
            return None
        random_card = qs.order_by("?").first()
        if not random_card:
            return None
        similar_cards = qs.filter(
            rarity=random_card.rarity,
            ovr=random_card.ovr,
            card_type=random_card.card_type,
        )
        return similar_cards.annotate(num_owned=models.Count("usercard")).order_by("num_owned", "?").first()

    # Build the exact eligible candidate pool first so rarity/OVR weights are ALWAYS
    # applied over the actual matching cards (prevents 96-OVR/high-rarity event cards
    # from ever getting unweighted uniform fallback probability!).
    extra_base = _apply_extra_filters(safe_base)
    if chosen_type and extra_base.filter(card_type=chosen_type).exists():
        candidate_pool = extra_base.filter(card_type=chosen_type)
    elif allowed_types and extra_base.filter(card_type__in=allowed_types).exists():
        candidate_pool = extra_base.filter(card_type__in=allowed_types)
    elif not allowed_types and extra_base.exists():
        candidate_pool = extra_base
    elif not strict and not event_names and min_ovr_filter is None and max_ovr_filter is None:
        if allowed_types and safe_base.filter(card_type__in=allowed_types).exists():
            candidate_pool = safe_base.filter(card_type__in=allowed_types)
        else:
            candidate_pool = safe_base
    else:
        return None

    if not candidate_pool.exists():
        return None

    def _roll_by_rarity_weights(pool, weight_map: dict):
        """Rolls strictly over rarities present in `pool` using true rarity weights."""
        present = list(pool.values_list("rarity", flat=True).distinct())
        if not present:
            return None
        valid_r = []
        valid_w = []
        for r in present:
            if not allow_premium and (r or "").lower() in ("premium", "custom"):
                continue
            w = weight_map.get(r)
            if w is None or w <= 0:
                w = settings.rarity_weights.get(r, 0.0001)
            valid_r.append(r)
            valid_w.append(float(max(w, 1e-6)))
        if not valid_r:
            return None
        rolled = random.choices(valid_r, weights=valid_w, k=1)[0]
        return pool.filter(rarity=rolled)

    if mode == "RARITY":
        if strict:
            rarity = random.choices(list(weights.keys()), weights=list(weights.values()), k=1)[0]
            qs = candidate_pool.filter(rarity=rarity)
            return _pick_from_qs(qs)
        qs = _roll_by_rarity_weights(candidate_pool, weights)
        return _pick_from_qs(qs)
    else:
        # mode == 'OVR'
        if strict:
            chosen_range = random.choices(weights, weights=[w[2] for w in weights], k=1)[0]
            qs = candidate_pool.filter(ovr__gte=chosen_range[0], ovr__lte=chosen_range[1])
            return _pick_from_qs(qs)

        # Evaluate only OVR buckets that actually contain eligible cards in candidate_pool
        non_empty_buckets = []
        bucket_weights = []
        for lo, hi, w in weights:
            if w > 0 and candidate_pool.filter(ovr__gte=lo, ovr__lte=hi).exists():
                non_empty_buckets.append((lo, hi))
                bucket_weights.append(float(w))

        if non_empty_buckets:
            chosen_lo, chosen_hi = random.choices(non_empty_buckets, weights=bucket_weights, k=1)[0]
            bucket_qs = candidate_pool.filter(ovr__gte=chosen_lo, ovr__lte=chosen_hi)
            # Inside an OVR bucket, still respect rarity hierarchy if multiple rarities coexist
            qs = _roll_by_rarity_weights(bucket_qs, settings.rarity_weights) or bucket_qs
            return _pick_from_qs(qs)

        # Fallback if pool OVRs fall outside all RateConfig buckets: STILL rarity-weighted!
        qs = _roll_by_rarity_weights(candidate_pool, settings.rarity_weights)
        return _pick_from_qs(qs)


def pick_random_cards(
    category,
    count: int = 3,
    card_type_filter=None,
    event_name_filter=None,
    min_ovr_filter=None,
    max_ovr_filter=None,
    allow_unobtainable: bool = False,
):
    """Roll `count` distinct eligible CardTemplates for a Player Pick (gracefully falls back if pool < count)."""
    picked = []
    seen_ids = []
    for _ in range(count):
        c = pick_random_card(
            category,
            card_type_filter=card_type_filter,
            event_name_filter=event_name_filter,
            min_ovr_filter=min_ovr_filter,
            max_ovr_filter=max_ovr_filter,
            allow_unobtainable=allow_unobtainable,
            exclude_ids=seen_ids,
        )
        if not c:
            c = pick_random_card(
                category,
                card_type_filter=card_type_filter,
                event_name_filter=event_name_filter,
                min_ovr_filter=min_ovr_filter,
                max_ovr_filter=max_ovr_filter,
                allow_unobtainable=allow_unobtainable,
            )
        if c:
            picked.append(c)
            seen_ids.append(c.id)
    return picked


def get_random_rarity():
    """Deprecated: Use pick_random_card instead. Kept for minimal compatibility."""
    rarities = list(settings.rarity_weights.keys())
    weights = list(settings.rarity_weights.values())
    return random.choices(rarities, weights=weights, k=1)[0]


def get_random_card_by_rarity(rarity):
    """Deprecated: Use pick_random_card instead. Strictly excludes Premium & Unobtainable cards."""
    safe_base = base_pool_queryset(allow_premium=False, allow_unobtainable=False)
    chosen_type = random.choices(["BASE", "ICON", "EVENT"], weights=[90, 7, 3], k=1)[0]

    fallback_rarities = get_fallback_rarities(rarity)
    cards = None
    for r_candidate in fallback_rarities:
        candidate_qs = safe_base.filter(card_type=chosen_type, rarity=r_candidate)
        if candidate_qs.exists():
            cards = candidate_qs
            break

    if not cards:
        fallback_qs = safe_base.filter(card_type=chosen_type)
        if fallback_qs.exists():
            cards = fallback_qs
        else:
            last_resort_qs = safe_base.filter(card_type="BASE")
            cards = last_resort_qs if last_resort_qs.exists() else safe_base

    return cards.order_by("?").first()


def roll_refractor() -> str:
    """Roll for exclusive card art refractor variations."""
    r = random.randint(1, 800)
    if r == 1:
        return "GOLD"       # 1/800 Gold Edge
    if r % 250 == 0:
        return "BLACK"      # 1/250 Black Edge
    if r % 100 == 0:
        return "RAINBOW"    # 1/100 Rainbow Edge
    if r % 50 == 0:
        return "RED"        # 1/50 Red Edge
    return "NONE"


def apply_refractor_border(img: Image.Image, refractor: str) -> Image.Image:
    """Applies a metallic/gradient border on the card for Refractor variations."""
    if not refractor or refractor == "NONE":
        return img
    img = img.convert("RGBA")
    draw = ImageDraw.Draw(img)
    w, h = img.size
    border_width = max(6, int(min(w, h) * 0.03))

    if refractor == "RED":
        for i in range(border_width):
            col = (220, 20 + i * 4, 40, 255)
            draw.rectangle([i, i, w - 1 - i, h - 1 - i], outline=col)
    elif refractor == "GOLD":
        for i in range(border_width):
            col = (255, 215 - i * 3, 0, 255)
            draw.rectangle([i, i, w - 1 - i, h - 1 - i], outline=col)
    elif refractor == "BLACK":
        for i in range(border_width):
            val = 20 if i < border_width - 2 else 140
            draw.rectangle([i, i, w - 1 - i, h - 1 - i], outline=(val, val, val, 255))
    elif refractor == "RAINBOW":
        colors = [
            (255, 0, 0), (255, 127, 0), (255, 255, 0),
            (0, 255, 0), (0, 150, 255), (120, 0, 255)
        ]
        step = max(1, border_width // len(colors))
        for i in range(border_width):
            c_idx = min(len(colors) - 1, i // step)
            col = colors[c_idx] + (255,)
            draw.rectangle([i, i, w - 1 - i, h - 1 - i], outline=col)

    return img.convert("RGB")


def generate_card_image(card_input, refractor: str = "NONE"):
    # Support both CardTemplate and UserCard
    card_template = getattr(card_input, "template", card_input)
    card_refractor = getattr(card_input, "refractor", refractor) or refractor

    # If a custom image was uploaded in the admin panel, use it directly
    img = None
    if card_template.image_base and card_template.image_base.name:
        try:
            image_path = os.path.join(
                django_settings.MEDIA_ROOT, card_template.image_base.name
            )
            img = Image.open(image_path).convert("RGB")
            img.thumbnail((800, 1200), Image.Resampling.LANCZOS)
        except (OSError, IOError, FileNotFoundError):
            pass

    if img is None:
        # Fallback: generated text-based card
        width, height = 400, 600
        rarity_colors = {
            "Common": (169, 169, 169),
            "Uncommon": (34, 139, 34),
            "Rare": (30, 144, 255),
            "Epic": (138, 43, 226),
            "Legendary": (255, 215, 0),
            "Premium": (220, 20, 60),
        }

        base_rarity = card_template.rarity.split()[0] if card_template.rarity else ""
        color = rarity_colors.get(base_rarity, (255, 255, 255))
        img = Image.new("RGB", (width, height), color=color)
        draw = ImageDraw.Draw(img)

        try:
            font_large = ImageFont.truetype("arial.ttf", 40)
            font_small = ImageFont.truetype("arial.ttf", 20)
        except (OSError, IOError):
            font_large = ImageFont.load_default()
            font_small = ImageFont.load_default()

        draw.text((20, 20), card_template.name, fill=(0, 0, 0), font=font_large)
        draw.text((20, 80), f"OVR: {card_template.ovr}", fill=(0, 0, 0), font=font_large)
        draw.text(
            (20, 140), f"POS: {card_template.position}", fill=(0, 0, 0), font=font_small
        )
        draw.text(
            (20, 170),
            f"ATT: {card_template.attack_stat}  DEF: {card_template.defence_stat}",
            fill=(0, 0, 0),
            font=font_small,
        )
        draw.text((20, 200), f"CLUB: {card_template.club}", fill=(0, 0, 0), font=font_small)
        draw.text((20, 550), card_template.rarity.upper(), fill=(0, 0, 0), font=font_large)

    # Apply refractor border if applicable
    if card_refractor and card_refractor != "NONE":
        img = apply_refractor_border(img, card_refractor)

    buffer = io.BytesIO()
    img.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return buffer


def generate_manager_image(manager):
    """Generates or loads the card design image for a manager."""
    img = None
    if manager.image:
        try:
            if hasattr(manager.image, "path") and os.path.exists(manager.image.path):
                img = Image.open(manager.image.path).convert("RGB")
            elif manager.image.name:
                image_path = os.path.join(django_settings.MEDIA_ROOT, manager.image.name)
                if os.path.exists(image_path):
                    img = Image.open(image_path).convert("RGB")
                else:
                    img = Image.open(manager.image).convert("RGB")
            if img:
                img.thumbnail((800, 1200), Image.Resampling.LANCZOS)
        except Exception:
            pass

    if img is None:
        width, height = 400, 600
        rarity_colors = {
            "Regular": (160, 170, 185),
            "Rare": (30, 144, 255),
            "Legends": (255, 215, 0),
            "GOAT": (220, 20, 60),
        }
        color = rarity_colors.get(manager.rarity, (160, 170, 185))
        img = Image.new("RGB", (width, height), color=(20, 24, 30))
        draw = ImageDraw.Draw(img)

        # Draw decorative card frame
        border_width = 8
        for i in range(border_width):
            draw.rectangle([i, i, width - 1 - i, height - 1 - i], outline=color)

        try:
            font_title = ImageFont.truetype("arial.ttf", 34)
            font_sub = ImageFont.truetype("arial.ttf", 22)
            font_body = ImageFont.truetype("arial.ttf", 18)
        except (OSError, IOError):
            font_title = ImageFont.load_default()
            font_sub = ImageFont.load_default()
            font_body = ImageFont.load_default()

        # Title
        header_text = "👔 ⭐ PREMIUM MANAGER" if getattr(manager, "category", "DEFAULT") == "PREMIUM" else "👔 MANAGER"
        draw.text((25, 30), header_text, fill=color, font=font_sub)
        draw.text((25, 65), manager.name, fill=(255, 255, 255), font=font_title)
        rarity_str = f"Rarity: {manager.rarity.upper()}"
        if getattr(manager, "category", "DEFAULT") == "PREMIUM":
            rarity_str += " • [PREMIUM]"
        draw.text((25, 120), rarity_str, fill=color, font=font_sub)
        draw.text((25, 155), f"Nationality: {manager.nationality or 'Unknown'}", fill=(200, 200, 200), font=font_body)

        # Inner tactician badge card
        draw.rectangle([25, 210, width - 25, 520], fill=(30, 36, 45), outline=color)
        draw.text((45, 230), "TACTICAL SPECIFICATIONS", fill=color, font=font_sub)
        draw.text((45, 280), f"Formation: {manager.preferred_formation.upper()}", fill=(255, 255, 255), font=font_body)
        draw.text((45, 315), f"Formation Synergy: +{manager.formation_boost_pct}%", fill=(100, 255, 100), font=font_body)
        draw.text((45, 345), f"Boost Type: {manager.formation_boost_type}", fill=(200, 200, 200), font=font_body)

        tactic_name = getattr(manager, "get_preferred_tactic_display", lambda: manager.preferred_tactic)()
        draw.text((45, 400), f"Tactic: {tactic_name}", fill=(255, 255, 255), font=font_body)
        if manager.tactic_boost_pct > 0 and manager.tactic_boost_type != "NONE":
            draw.text((45, 435), f"Tactic Synergy: +{manager.tactic_boost_pct}%", fill=(100, 255, 100), font=font_body)
            draw.text((45, 465), f"Boost Type: {manager.tactic_boost_type}", fill=(200, 200, 200), font=font_body)
        else:
            draw.text((45, 435), "Tactic Boost: None", fill=(150, 150, 150), font=font_body)

        draw.text((25, 545), "MATCHDEX TACTICAL LEADERSHIP", fill=(120, 130, 140), font=font_body)

    buffer = io.BytesIO()
    img.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return buffer


def generate_logo_image(logo):
    """Generates or loads the card design image for a club crest / logo."""
    img = None
    if logo.image:
        try:
            if hasattr(logo.image, "path") and os.path.exists(logo.image.path):
                img = Image.open(logo.image.path).convert("RGB")
            elif logo.image.name:
                image_path = os.path.join(django_settings.MEDIA_ROOT, logo.image.name)
                if os.path.exists(image_path):
                    img = Image.open(image_path).convert("RGB")
                else:
                    img = Image.open(logo.image).convert("RGB")
            if img:
                img.thumbnail((800, 1200), Image.Resampling.LANCZOS)
        except Exception:
            pass

    if img is None:
        width, height = 400, 600
        rarity_colors = {
            "Regular": (160, 170, 185),
            "Rare": (30, 144, 255),
            "Legends": (255, 215, 0),
            "GOAT": (220, 20, 60),
        }
        color = rarity_colors.get(logo.rarity, (160, 170, 185))
        img = Image.new("RGB", (width, height), color=(18, 22, 28))
        draw = ImageDraw.Draw(img)

        # Draw decorative card border
        border_width = 8
        for i in range(border_width):
            draw.rectangle([i, i, width - 1 - i, height - 1 - i], outline=color)

        try:
            font_title = ImageFont.truetype("arial.ttf", 32)
            font_sub = ImageFont.truetype("arial.ttf", 22)
            font_body = ImageFont.truetype("arial.ttf", 18)
        except (OSError, IOError):
            font_title = ImageFont.load_default()
            font_sub = ImageFont.load_default()
            font_body = ImageFont.load_default()

        # Header
        header_text = "🛡️ ⭐ PREMIUM CREST" if getattr(logo, "category", "DEFAULT") == "PREMIUM" else "🛡️ CLUB CREST"
        draw.text((25, 30), header_text, fill=color, font=font_sub)
        club_display = logo.club or logo.name
        draw.text((25, 65), club_display[:22], fill=(255, 255, 255), font=font_title)
        rarity_str = f"Rarity: {logo.rarity.upper()}"
        if getattr(logo, "category", "DEFAULT") == "PREMIUM":
            rarity_str += " • [PREMIUM]"
        draw.text((25, 115), rarity_str, fill=color, font=font_sub)

        # Center Shield Graphic
        shield_box = [60, 165, width - 60, 365]
        draw.rectangle(shield_box, fill=(28, 34, 44), outline=color, width=3)
        draw.text((115, 245), "🛡️ CREST", fill=color, font=font_title)

        # Synergy info card
        draw.rectangle([25, 390, width - 25, 520], fill=(25, 30, 38), outline=color)
        draw.text((45, 405), "CLUB SYNERGY BONUSES", fill=color, font=font_sub)
        val_unit = "" if logo.boost_type == "FLAT" else "%"
        draw.text((45, 440), f"Boost: +{logo.boost_val}{val_unit} {logo.boost_type}", fill=(100, 255, 100), font=font_body)
        pref_t = getattr(logo, "preferred_tactic", "ALL")
        draw.text((45, 470), f"Preferred Tactic: {pref_t}", fill=(200, 200, 200), font=font_body)

        draw.text((25, 545), "MATCHDEX OFFICIAL CLUB CREST", fill=(120, 130, 140), font=font_body)

    buffer = io.BytesIO()
    img.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return buffer


def _load_safe_font(size: int):
    for font_name in ("arial.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(font_name, size)
        except (OSError, IOError):
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def generate_player_pick_gif(cards_with_refractors: list[tuple], title: str = "PLAYER PICK") -> io.BytesIO:
    """
    Generate an animated GIF revealing 3 or 4 cards side-by-side:
    pulsing mystery backs -> staggered horizontal flip -> rarity walkout flash -> final showcase.
    """
    n = max(1, min(len(cards_with_refractors), 4))
    card_w, card_h = (210, 315) if n <= 3 else (180, 270)
    gap = 24
    pad_x = 32
    top_bar = 66
    bottom_bar = 54
    canvas_w = pad_x * 2 + n * card_w + (n - 1) * gap
    canvas_h = top_bar + card_h + bottom_bar

    font_title = _load_safe_font(26)
    font_badge = _load_safe_font(18)
    font_sub = _load_safe_font(15)

    # Render front faces once
    fronts = []
    ovrs = []
    for tmpl, ref in cards_with_refractors[:n]:
        buf = generate_card_image(tmpl, refractor=ref or "NONE")
        face = Image.open(buf).convert("RGBA").resize((card_w, card_h), Image.Resampling.LANCZOS)
        fronts.append(face)
        ovrs.append(getattr(tmpl, "ovr", 0) or 0)

    best_idx = ovrs.index(max(ovrs)) if ovrs else 0

    def _make_card_back(pulse: float) -> Image.Image:
        b = Image.new("RGBA", (card_w, card_h), (18, 22, 34, 255))
        d = ImageDraw.Draw(b)
        gold_val = int(175 + 75 * pulse)
        border_col = (gold_val, int(gold_val * 0.82), 55, 255)
        d.rectangle([2, 2, card_w - 3, card_h - 3], outline=border_col, width=4)
        d.rectangle([12, 12, card_w - 13, card_h - 13], outline=(70, 82, 110, 255), width=2)
        cx, cy = card_w // 2, card_h // 2
        d.ellipse([cx - 34, cy - 34, cx + 34, cy + 34], fill=(28, 36, 56, 255), outline=border_col, width=3)
        d.text((cx - 10, cy - 16), "?", fill=border_col, font=font_title)
        d.text((cx - 48, card_h - 46), "MATCHDEX", fill=(180, 190, 215, 255), font=font_sub)
        return b

    def _make_backdrop(flash_slot: int | None = None, flash_alpha: float = 0.0) -> Image.Image:
        bg = Image.new("RGBA", (canvas_w, canvas_h), (11, 14, 23, 255))
        d = ImageDraw.Draw(bg)
        # Subtle stadium spotlight bands
        d.rectangle([0, 0, canvas_w, top_bar - 6], fill=(17, 22, 36, 255))
        d.line([(0, top_bar - 6), (canvas_w, top_bar - 6)], fill=(215, 175, 55, 255), width=2)
        d.text((pad_x, 18), f"✨ {title.upper()}", fill=(255, 215, 90, 255), font=font_title)
        if flash_slot is not None and flash_alpha > 0:
            x0 = pad_x + flash_slot * (card_w + gap)
            glow = int(255 * flash_alpha)
            d.rectangle(
                [x0 - 8, top_bar - 8, x0 + card_w + 8, top_bar + card_h + 8],
                outline=(255, 225, 110, glow),
                width=6,
            )
        return bg

    frames = []
    durations = []

    # Stage 1: Mystery pulse (4 frames)
    for step in range(4):
        pulse = 0.5 + 0.5 * (1 if step % 2 == 0 else -1)
        frame = _make_backdrop()
        back = _make_card_back(pulse)
        d = ImageDraw.Draw(frame)
        for i in range(n):
            x = pad_x + i * (card_w + gap)
            frame.paste(back, (x, top_bar), back)
            d.text((x + card_w // 2 - 22, top_bar + card_h + 14), f"PICK #{i+1}", fill=(160, 170, 195, 255), font=font_sub)
        frames.append(frame.convert("P", palette=Image.ADAPTIVE, colors=256))
        durations.append(160)

    # Stage 2: Sequential horizontal flip reveal (Slot 0 -> n-1)
    revealed = [False] * n
    static_back = _make_card_back(0.6)
    flip_scales = [0.65, 0.20, 0.25, 0.70, 1.0]
    for slot in range(n):
        for s_idx, scale in enumerate(flip_scales):
            is_front = s_idx >= 2
            is_flash = (slot == best_idx and s_idx in (3, 4))
            frame = _make_backdrop(flash_slot=best_idx if is_flash else None, flash_alpha=0.9 if s_idx == 3 else 0.5)
            d = ImageDraw.Draw(frame)
            for i in range(n):
                x = pad_x + i * (card_w + gap)
                if revealed[i]:
                    frame.paste(fronts[i], (x, top_bar), fronts[i])
                elif i == slot:
                    src = fronts[i] if is_front else static_back
                    w_scaled = max(12, int(card_w * scale))
                    resized = src.resize((w_scaled, card_h), Image.Resampling.BILINEAR)
                    offset = (card_w - w_scaled) // 2
                    frame.paste(resized, (x + offset, top_bar), resized)
                else:
                    frame.paste(static_back, (x, top_bar), static_back)

                if revealed[i] or (i == slot and is_front):
                    tmpl, ref = cards_with_refractors[i]
                    tag = f"#{i+1} • {tmpl.ovr} {tmpl.position}"
                    col = (255, 220, 95, 255) if i == best_idx else (235, 240, 255, 255)
                    d.text((x + 6, top_bar + card_h + 12), tag[:24], fill=col, font=font_badge)
                else:
                    d.text((x + card_w // 2 - 22, top_bar + card_h + 14), f"PICK #{i+1}", fill=(140, 150, 175, 255), font=font_sub)

            frames.append(frame.convert("P", palette=Image.ADAPTIVE, colors=256))
            durations.append(75 if s_idx < 4 else 220)
        revealed[slot] = True

    # Final hold frame (stays on revealed pick board with loop=1)
    final_frame = _make_backdrop(flash_slot=best_idx, flash_alpha=0.85)
    d = ImageDraw.Draw(final_frame)
    for i in range(n):
        x = pad_x + i * (card_w + gap)
        final_frame.paste(fronts[i], (x, top_bar), fronts[i])
        tmpl, ref = cards_with_refractors[i]
        ref_txt = f" ✨" if ref and ref != "NONE" else ""
        tag = f"#{i+1} • {tmpl.ovr} {tmpl.position}{ref_txt}"
        col = (255, 220, 95, 255) if i == best_idx else (235, 240, 255, 255)
        d.text((x + 6, top_bar + card_h + 12), tag[:24], fill=col, font=font_badge)
    frames.append(final_frame.convert("P", palette=Image.ADAPTIVE, colors=256))
    durations.append(3500)

    out = io.BytesIO()
    frames[0].save(
        out,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=1,
        optimize=True,
    )
    out.seek(0)
    return out


async def catch_card(user_id, card_template):
    user, created = await DiscordUser.objects.aget_or_create(discord_id=user_id)
    ref = roll_refractor()
    user_card = await UserCard.objects.acreate(owner=user, template=card_template, refractor=ref)
    user.cards_collected += 1
    await user.asave()
    return user_card


def to_base36(n: int) -> str:
    """Convert an integer to a base36 string."""
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if n == 0:
        return "0"
    res = ""
    while n > 0:
        n, rem = divmod(n, 36)
        res = chars[rem] + res
    return res


def from_base36(s: str) -> int:
    """Convert a base36 string to an integer."""
    return int(s, 36)



async def clear_card_from_lineups(user_card_id: int):
    """
    Find all Lineup records that reference this specific UserCard ID
    and set those slots to NULL.
    """
    from django.db.models import Q

    from .models import Lineup

    # Search across all 14 slots + 3 subs
    query = Q(gk_id=user_card_id) | Q(df1_id=user_card_id) | Q(df2_id=user_card_id) | \
            Q(df3_id=user_card_id) | Q(df4_id=user_card_id) | Q(df5_id=user_card_id) | \
            Q(md1_id=user_card_id) | Q(md2_id=user_card_id) | Q(md3_id=user_card_id) | \
            Q(md4_id=user_card_id) | Q(md5_id=user_card_id) | Q(at1_id=user_card_id) | \
            Q(at2_id=user_card_id) | Q(at3_id=user_card_id) | Q(at4_id=user_card_id) | \
            Q(sub1_id=user_card_id) | Q(sub2_id=user_card_id) | Q(sub3_id=user_card_id)

    @sync_to_async
    def clear():
        Lineup.objects.filter(gk_id=user_card_id).update(gk_id=None)
        Lineup.objects.filter(df1_id=user_card_id).update(df1_id=None)
        Lineup.objects.filter(df2_id=user_card_id).update(df2_id=None)
        Lineup.objects.filter(df3_id=user_card_id).update(df3_id=None)
        Lineup.objects.filter(df4_id=user_card_id).update(df4_id=None)
        Lineup.objects.filter(df5_id=user_card_id).update(df5_id=None)
        Lineup.objects.filter(md1_id=user_card_id).update(md1_id=None)
        Lineup.objects.filter(md2_id=user_card_id).update(md2_id=None)
        Lineup.objects.filter(md3_id=user_card_id).update(md3_id=None)
        Lineup.objects.filter(md4_id=user_card_id).update(md4_id=None)
        Lineup.objects.filter(md5_id=user_card_id).update(md5_id=None)
        Lineup.objects.filter(at1_id=user_card_id).update(at1_id=None)
        Lineup.objects.filter(at2_id=user_card_id).update(at2_id=None)
        Lineup.objects.filter(at3_id=user_card_id).update(at3_id=None)
        Lineup.objects.filter(at4_id=user_card_id).update(at4_id=None)
        Lineup.objects.filter(sub1_id=user_card_id).update(sub1_id=None)
        Lineup.objects.filter(sub2_id=user_card_id).update(sub2_id=None)
        Lineup.objects.filter(sub3_id=user_card_id).update(sub3_id=None)

    await clear()


class SkipPageModal(discord.ui.Modal, title="Skip to Page"):
    page_input = discord.ui.TextInput(
        label="Enter Page Number",
        placeholder="e.g. 5",
        min_length=1,
        max_length=5,
    )

    def __init__(self, view, interaction):
        super().__init__()
        self.view = view
        self.original_interaction = interaction

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        bot = interaction.client
        if hasattr(bot, "blacklist_check"):
            return await bot.blacklist_check(interaction)
        return True

    async def on_submit(self, interaction: discord.Interaction):
        try:
            target_page = int(self.page_input.value)
            total_pages = (self.view.total_cards + self.view.page_size - 1) // self.view.page_size
            
            if 1 <= target_page <= total_pages:
                self.view.page = target_page - 1
                await interaction.response.defer()
                await self.view.update_view(self.original_interaction)
            else:
                await interaction.response.send_message(f"Invalid page! Please enter a number between 1 and {total_pages}.", ephemeral=True)
        except ValueError:
            await interaction.response.send_message("Please enter a valid numerical page number.", ephemeral=True)


class CardListView(discord.ui.View):
    """
    Reusable base view for listing cards with pagination.
    Subclasses should override add_selection_menu to customize behavior.
    """
    def __init__(self, user_db, sort_by, bot, reverse=False, ephemeral=False, requester_id=None, event: str | None = None):
        super().__init__(timeout=180)
        self.user_db = user_db
        self.sort_by = sort_by
        self.bot = bot
        self.reverse = reverse
        self.ephemeral = ephemeral
        self.requester_id = requester_id
        self.event = event
        self.page = 0
        self.page_size = 25
        self.total_cards = 0
        self.current_cards = []

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        bot = interaction.client
        if hasattr(bot, "blacklist_check"):
            if not await bot.blacklist_check(interaction):
                return False
        allowed_user_id = self.requester_id or self.user_db.discord_id
        if interaction.user.id != allowed_user_id:
            await interaction.response.send_message(
                "Only the user who opened this list can control it.", ephemeral=True
            )
            return False
        return True

    async def get_page_cards(self):
        from .models import UserCard
        @sync_to_async
        def fetch():
            qs = UserCard.objects.filter(owner=self.user_db).select_related("template")
            
            if getattr(self, 'event', None):
                qs = qs.filter(template__event_name__icontains=self.event)

            if self.sort_by == "ovr":
                order = ["-template__ovr", "-caught_at"]
                if self.reverse: order = ["template__ovr", "caught_at"]
                qs = qs.order_by(*order)
            elif self.sort_by == "rarity":
                from django.db.models import Case, When, IntegerField
                rarity_order = [r[0] for r in CardTemplate.RARITIES]
                rank_whens = [When(template__rarity=r_name, then=idx) for idx, r_name in enumerate(rarity_order)]
                qs = qs.annotate(
                    rarity_rank=Case(*rank_whens, default=0, output_field=IntegerField())
                )
                order = ["-rarity_rank", "-template__ovr"]
                if self.reverse:
                    order = ["rarity_rank", "template__ovr"]
                qs = qs.order_by(*order)
            elif self.sort_by == "type":
                order = ["-template__card_type", "-template__ovr"]
                if self.reverse: order = ["template__card_type", "template__ovr"]
                qs = qs.order_by(*order)
            elif self.sort_by == "refractor":
                order = ["-template__ovr", "-caught_at"]
                if self.reverse: order = ["template__ovr", "caught_at"]
                qs = qs.exclude(refractor="NONE").order_by(*order)
            elif self.sort_by == "date":
                order = ["-caught_at"]
                if self.reverse: order = ["caught_at"]
                qs = qs.order_by(*order)
            else:
                order = ["-template__ovr", "-caught_at"]
                if self.reverse: order = ["template__ovr", "caught_at"]
                qs = qs.order_by(*order)
            
            self.total_cards = qs.count()
            start = self.page * self.page_size
            end = start + self.page_size
            return list(qs[start:end])

        return await fetch()

    def add_selection_menu(self, cards):
        # To be overridden by subclasses
        pass

    def add_utility_buttons(self, interaction):
        # To be overridden by subclasses
        quit_btn = discord.ui.Button(label="Quit", style=discord.ButtonStyle.danger, row=1)
        async def cb_quit(it):
            await it.response.edit_message(content="🛑 List closed.", embed=None, view=None)
            self.stop()
        quit_btn.callback = cb_quit
        self.add_item(quit_btn)

    async def update_view(self, interaction: discord.Interaction):
        self.current_cards = await self.get_page_cards()
        total_pages = (self.total_cards + self.page_size - 1) // self.page_size
        
        if not self.current_cards and self.page == 0:
            msg = "You have no cards!"
            if getattr(self, "event", None):
                msg = f"You have no cards from the **{self.event}** event!"
            elif self.sort_by == "refractor":
                msg = "You have no refractor cards in your inventory!"
            if interaction.response.is_done():
                await interaction.edit_original_response(content=msg, embed=None, view=None)
            else:
                await interaction.response.send_message(msg, ephemeral=self.ephemeral)
            return

        self.clear_items()

        # Row 0: Pagination Controls
        first_btn = discord.ui.Button(label="<<", style=discord.ButtonStyle.secondary, disabled=(self.page == 0), row=0)
        prev_btn = discord.ui.Button(label="...", style=discord.ButtonStyle.primary, disabled=(self.page == 0), row=0)
        curr_page_btn = discord.ui.Button(label=str(self.page + 1), style=discord.ButtonStyle.primary, disabled=True, row=0)
        next_page_val = self.page + 2 if self.page + 1 < total_pages else "-"
        next_page_btn = discord.ui.Button(label=str(next_page_val), style=discord.ButtonStyle.secondary, disabled=(next_page_val == "-"), row=0)
        last_btn = discord.ui.Button(label=">>", style=discord.ButtonStyle.secondary, disabled=(self.page + 1 >= total_pages), row=0)

        async def cb_first(it):
            self.page = 0
            await it.response.defer()
            await self.update_view(interaction)
        async def cb_prev(it):
            self.page = max(0, self.page - 1)
            await it.response.defer()
            await self.update_view(interaction)
        async def cb_next(it):
            self.page = min(total_pages - 1, self.page + 1)
            await it.response.defer()
            await self.update_view(interaction)
        async def cb_last(it):
            self.page = total_pages - 1
            await it.response.defer()
            await self.update_view(interaction)

        first_btn.callback, prev_btn.callback, next_page_btn.callback, last_btn.callback = cb_first, cb_prev, cb_next, cb_last
        for btn in [first_btn, prev_btn, curr_page_btn, next_page_btn, last_btn]: self.add_item(btn)

        # Row 1: Utility
        skip_btn = discord.ui.Button(label="Skip to page...", style=discord.ButtonStyle.secondary, row=1)
        async def cb_skip(it): await it.response.send_modal(SkipPageModal(self, interaction))
        skip_btn.callback = cb_skip
        self.add_item(skip_btn)
        
        self.add_utility_buttons(interaction)

        # Row 2+: Selection
        self.add_selection_menu(self.current_cards)

        has_dropdown = any(isinstance(child, discord.ui.Select) for child in self.children)

        username_str = getattr(self.user_db, "username", None) or f"User #{getattr(self.user_db, 'discord_id', 'Unknown')}"
        hint = "\n*Select any card from the dropdown menu below to view details.*" if has_dropdown else ""
        embed = discord.Embed(
            title=f"🃏 {username_str}'s Card Inventory",
            description=f"**Page {self.page + 1} of {max(1, total_pages)}** • Total Cards: **{self.total_cards}**{hint}",
            color=discord.Color.blue()
        )

        lines = []
        for c in self.current_cards:
            tier_badge = f" `[{c.upgrade_tier}]`" if getattr(c, "upgrade_tier", "NONE") != "NONE" else ""
            ref_badge = f" `[✨{c.refractor}]`" if getattr(c, "refractor", "NONE") != "NONE" else ""
            pos = getattr(c.template, "position", "CM")
            ovr = getattr(c.template, "ovr", 0)
            lines.append(f"`#{c.card_id}` **{c.template.display_name}** ({ovr} {pos}) • {c.template.rarity}{tier_badge}{ref_badge}")

        # When a dropdown menu is present, only show the dropdown menu — omit raw text name fields
        if not has_dropdown and lines:
            chunks = []
            curr_chunk = []
            curr_len = 0
            for line in lines:
                if curr_len + len(line) + 1 > 1000:
                    chunks.append("\n".join(curr_chunk))
                    curr_chunk = [line]
                    curr_len = len(line)
                else:
                    curr_chunk.append(line)
                    curr_len += len(line) + 1
            if curr_chunk:
                chunks.append("\n".join(curr_chunk))

            for i, chunk in enumerate(chunks):
                field_name = "Cards on this page" if i == 0 else f"Cards on this page (cont. {i+1})"
                embed.add_field(name=field_name, value=chunk, inline=False)

        if interaction.response.is_done():
            await interaction.edit_original_response(content=None, embed=embed, view=self)
        else:
            await interaction.response.send_message(embed=embed, view=self, ephemeral=self.ephemeral)
