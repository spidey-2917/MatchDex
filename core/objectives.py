import logging
import random
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from core.models import (
    DailyObjectiveTemplate,
    DiscordUser,
    GameEvent,
    ObjectiveRewardPoolItem,
    StarPassSeason,
    StarPassTier,
    StreakRewardMilestone,
    UserCard,
    UserDailyObjective,
    UserLogo,
    UserManager,
    UserOwnedLogo,
    UserOwnedManager,
    UserPack,
    UserStarPass,
    UserStarPassClaim,
    UserStreakClaim,
    UserWeeklyObjective,
    WeeklyObjectiveRewardPoolItem,
    WeeklyObjectiveTemplate,
)
from core.utils import roll_refractor

log = logging.getLogger("matchdex.objectives")


# ════════════════════════════════════════════════════════════════
#  UNIFIED REWARD GRANTING & SAFE POOL FILTERING
# ════════════════════════════════════════════════════════════════

def grant_reward(
    locked_user: DiscordUser,
    reward_type: str,
    amount: int = 0,
    pack=None,
    card=None,
    logo=None,
    manager=None,
) -> str:
    """
    Grants a reward (POINTS, PACK, CARD, LOGO, or MANAGER) inside an active transaction
    where locked_user is already locked via select_for_update().
    Returns a clean human-readable reward string.
    """
    rtype = (reward_type or "POINTS").upper()
    if rtype == "POINTS":
        pts = max(0, int(amount or 0))
        locked_user.points += pts
        locked_user.save(update_fields=["points"])
        return f"**{pts:,} Points**"

    if rtype == "PACK":
        if pack:
            count = max(1, int(amount or 1))
            up, _ = UserPack.objects.select_for_update().get_or_create(
                user=locked_user, pack=pack
            )
            up.stash_count = F("stash_count") + count
            up.save(update_fields=["stash_count"])
            return f"**{count}x {pack.name}**"
        locked_user.points += 500
        locked_user.save(update_fields=["points"])
        return "**500 Bonus Points**"

    if rtype == "CARD":
        if card:
            ref = roll_refractor()
            UserCard.objects.create(owner=locked_user, template=card, refractor=ref)
            locked_user.cards_collected += 1
            locked_user.save(update_fields=["cards_collected"])
            ref_tag = f" ✨[{ref}]" if ref != "NONE" else ""
            return f"**{card.display_name} ({card.rarity})**{ref_tag}"
        locked_user.points += 500
        locked_user.save(update_fields=["points"])
        return "**500 Bonus Points**"

    if rtype == "LOGO":
        if logo:
            count = max(1, int(amount or 1))
            for _ in range(count):
                UserOwnedLogo.objects.create(user=locked_user, logo=logo)
            if not UserLogo.objects.filter(owner=locked_user).exists():
                UserLogo.objects.create(owner=locked_user, logo=logo)
            qty = f"{count}x " if count > 1 else ""
            return f"🛡️ **{qty}{logo.name}** ({logo.rarity} Logo)"
        locked_user.points += 500
        locked_user.save(update_fields=["points"])
        return "**500 Bonus Points**"

    if rtype == "MANAGER":
        if manager:
            count = max(1, int(amount or 1))
            for _ in range(count):
                UserOwnedManager.objects.create(user=locked_user, manager=manager)
            if not UserManager.objects.filter(owner=locked_user).exists():
                UserManager.objects.create(owner=locked_user, manager=manager)
            qty = f"{count}x " if count > 1 else ""
            return f"👔 **{qty}{manager.name}** ({manager.rarity} Manager)"
        locked_user.points += 500
        locked_user.save(update_fields=["points"])
        return "**500 Bonus Points**"

    return "Reward"


def _filter_safe_pool_items(items: list) -> list:
    """
    Filters reward pool items so Out-of-Packs (is_unobtainable) cards and
    ended Event Packs never drop from generic objective pools.
    """
    now = timezone.now()
    live_event_pack_ids = set(
        GameEvent.objects.filter(
            is_active=True, start_date__lte=now, end_date__gte=now, pack__isnull=False
        ).values_list("pack_id", flat=True)
    )
    safe = []
    for item in items:
        if item.reward_type == "CARD" and item.card and getattr(item.card, "is_unobtainable", False):
            continue
        if item.reward_type == "PACK" and item.pack and getattr(item.pack, "is_event_pack", False):
            if item.pack_id not in live_event_pack_ids:
                continue
        safe.append(item)
    return safe


# ════════════════════════════════════════════════════════════════
#  XP & FC STAR PASS PROGRESSION
# ════════════════════════════════════════════════════════════════

def _get_active_starpass_season():
    now = timezone.now()
    season = StarPassSeason.objects.filter(is_active=True).order_by("-start_date").first()
    if season and season.end_date and season.end_date < now:
        season.is_active = False
        season.save(update_fields=["is_active"])
        return None
    return season


def _sync_award_user_xp(locked_user: DiscordUser, amount: int) -> dict:
    """
    Awards XP to locked_user (must be inside transaction.atomic() with locked_user locked).
    Updates both lifetime DiscordUser.xp and active StarPassSeason UserStarPass.xp.
    """
    xp_gain = max(0, int(amount or 0))
    if xp_gain > 0:
        locked_user.xp += xp_gain
        locked_user.save(update_fields=["xp"])

    season = _get_active_starpass_season()
    season_xp = 0
    season_name = None
    newly_unlocked: list[int] = []
    current_level = 0

    if season:
        season_name = season.name
        usp, _ = UserStarPass.objects.select_for_update().get_or_create(
            season=season, user=locked_user
        )
        old_xp = usp.xp
        if xp_gain > 0:
            usp.xp = old_xp + xp_gain
            usp.save(update_fields=["xp"])
        season_xp = usp.xp

        tiers = list(StarPassTier.objects.filter(season=season).order_by("level"))
        for t in tiers:
            if t.required_xp <= season_xp:
                current_level = t.level
                if old_xp < t.required_xp:
                    newly_unlocked.append(t.level)

    return {
        "total_xp": locked_user.xp,
        "season_xp": season_xp,
        "season_name": season_name,
        "level": current_level,
        "newly_unlocked_levels": newly_unlocked,
    }


@sync_to_async
def award_user_xp(discord_id: int, amount: int) -> dict:
    """Public async entry point for granting XP (used by AdminCog & tasks)."""
    with transaction.atomic():
        locked_user = DiscordUser.objects.select_for_update().get(discord_id=discord_id)
        return _sync_award_user_xp(locked_user, amount)


# ════════════════════════════════════════════════════════════════
#  DAILY STREAK MILESTONES (DAY 3, 7, 15 — REPEATING 15-DAY CYCLE)
# ════════════════════════════════════════════════════════════════

def _sync_check_daily_streak_completion(locked_user: DiscordUser, day_date) -> dict | None:
    """
    Checks if locked_user has claimed ALL daily objectives for `day_date` (UTC).
    If so and `last_streak_date != day_date`, increments/resets their continuous streak,
    advances the 15-day repeating cycle when crossing Day 16/31/... or on a streak break,
    and automatically awards any matching StreakRewardMilestone (Day 3, 7, 15).
    """
    today_objs = list(UserDailyObjective.objects.filter(user=locked_user, date=day_date))
    if not today_objs:
        return None
    if not all(o.is_claimed for o in today_objs):
        return None
    if locked_user.last_streak_date == day_date:
        return None

    yesterday = day_date - timedelta(days=1)
    if locked_user.last_streak_date == yesterday:
        locked_user.daily_streak += 1
        # Entering Day 16, 31, 46... starts a fresh repeating 15-day reward cycle
        if locked_user.daily_streak > 1 and ((locked_user.daily_streak - 1) % 15) == 0:
            locked_user.streak_cycle_id += 1
    else:
        if locked_user.last_streak_date is not None:
            locked_user.streak_cycle_id += 1
        locked_user.daily_streak = 1

    if locked_user.daily_streak > locked_user.longest_daily_streak:
        locked_user.longest_daily_streak = locked_user.daily_streak
    locked_user.last_streak_date = day_date
    locked_user.save(
        update_fields=[
            "daily_streak",
            "longest_daily_streak",
            "last_streak_date",
            "streak_cycle_id",
        ]
    )

    cycle_day = ((locked_user.daily_streak - 1) % 15) + 1
    result = {
        "streak_day": locked_user.daily_streak,
        "cycle_day": cycle_day,
        "milestone_name": None,
        "milestone_reward_text": None,
        "milestone_xp": 0,
        "milestone_pass_levels": [],
    }

    milestone = (
        StreakRewardMilestone.objects.filter(day_number=cycle_day)
        .select_related("pack", "card", "logo", "manager")
        .first()
    )
    if milestone:
        already = UserStreakClaim.objects.filter(
            user=locked_user,
            milestone=milestone,
            cycle_id=locked_user.streak_cycle_id,
        ).exists()
        if not already:
            try:
                with transaction.atomic():
                    UserStreakClaim.objects.create(
                        user=locked_user,
                        milestone=milestone,
                        cycle_id=locked_user.streak_cycle_id,
                    )
                    r_txt = grant_reward(
                        locked_user,
                        milestone.reward_type,
                        amount=milestone.amount,
                        pack=milestone.pack,
                        card=milestone.card,
                        logo=milestone.logo,
                        manager=milestone.manager,
                    )
                    xp_res = _sync_award_user_xp(locked_user, milestone.xp_bonus)
                result["milestone_name"] = milestone.name
                result["milestone_reward_text"] = r_txt
                result["milestone_xp"] = milestone.xp_bonus
                result["milestone_pass_levels"] = xp_res["newly_unlocked_levels"]
                result["milestone_season_xp"] = xp_res["season_xp"]
            except IntegrityError:
                pass

    return result


# ════════════════════════════════════════════════════════════════
#  DAILY & WEEKLY OBJECTIVE ASSIGNMENT & PROGRESS
# ════════════════════════════════════════════════════════════════

def _sync_get_or_assign_daily_objectives(user):
    today = timezone.now().date()
    objectives = list(
        UserDailyObjective.objects.filter(user=user, date=today).select_related("template")
    )

    if len(objectives) < 3:
        existing_templates = [obj.template_id for obj in objectives]
        yesterday = today - timedelta(days=1)
        yesterday_templates = set(
            UserDailyObjective.objects.filter(user=user, date=yesterday).values_list(
                "template_id", flat=True
            )
        )
        available_templates = list(
            DailyObjectiveTemplate.objects.exclude(id__in=existing_templates)
        )
        if not available_templates:
            return objectives

        fresh_templates = [t for t in available_templates if t.id not in yesterday_templates]
        needed = 3 - len(objectives)

        if len(fresh_templates) >= needed:
            selected_templates = random.sample(fresh_templates, needed)
        else:
            selected_templates = list(fresh_templates)
            remaining_needed = needed - len(fresh_templates)
            fallback_templates = [t for t in available_templates if t.id in yesterday_templates]
            if fallback_templates:
                selected_templates.extend(
                    random.sample(fallback_templates, min(remaining_needed, len(fallback_templates)))
                )

        for template in selected_templates:
            new_obj, _ = UserDailyObjective.objects.get_or_create(
                user=user, template=template, date=today
            )
            objectives.append(new_obj)

    return objectives


@sync_to_async
def get_or_assign_daily_objectives(user):
    return _sync_get_or_assign_daily_objectives(user)


def _sync_get_or_assign_weekly_objectives(user):
    today = timezone.now().date()
    week_start = today - timedelta(days=today.weekday())

    objectives = list(
        UserWeeklyObjective.objects.filter(user=user, week_start=week_start).select_related(
            "template"
        )
    )

    if len(objectives) < 3:
        existing_templates = [obj.template_id for obj in objectives]
        prev_week = week_start - timedelta(days=7)
        prev_templates = set(
            UserWeeklyObjective.objects.filter(user=user, week_start=prev_week).values_list(
                "template_id", flat=True
            )
        )
        available_templates = list(
            WeeklyObjectiveTemplate.objects.exclude(id__in=existing_templates)
        )
        if not available_templates:
            return objectives

        fresh_templates = [t for t in available_templates if t.id not in prev_templates]
        needed = 3 - len(objectives)

        if len(fresh_templates) >= needed:
            selected_templates = random.sample(fresh_templates, needed)
        else:
            selected_templates = list(fresh_templates)
            remaining_needed = needed - len(fresh_templates)
            fallback_templates = [t for t in available_templates if t.id in prev_templates]
            if fallback_templates:
                selected_templates.extend(
                    random.sample(fallback_templates, min(remaining_needed, len(fallback_templates)))
                )

        for template in selected_templates:
            new_obj, _ = UserWeeklyObjective.objects.get_or_create(
                user=user, template=template, week_start=week_start
            )
            objectives.append(new_obj)

    return objectives


@sync_to_async
def get_or_assign_weekly_objectives(user):
    return _sync_get_or_assign_weekly_objectives(user)


def _sync_update_objective_progress(user, objective_type, amount=1):
    """
    Batched progress updater supporting a single objective_type str OR an iterable of types
    (e.g. ["open_pack", "claim_card"]), updating both daily and weekly objectives cleanly.
    """
    _sync_get_or_assign_daily_objectives(user)
    _sync_get_or_assign_weekly_objectives(user)

    types = (
        [objective_type]
        if isinstance(objective_type, str)
        else list(objective_type)
    )
    if not types:
        return

    today = timezone.now().date()
    week_start = today - timedelta(days=today.weekday())

    daily_objs = list(
        UserDailyObjective.objects.filter(
            user=user,
            date=today,
            template__objective_type__in=types,
            is_claimed=False,
        ).select_related("template")
    )
    daily_changed = []
    for obj in daily_objs:
        if obj.progress < obj.template.target_amount:
            obj.progress = min(obj.progress + amount, obj.template.target_amount)
            daily_changed.append(obj)
    if daily_changed:
        UserDailyObjective.objects.bulk_update(daily_changed, ["progress"])

    weekly_objs = list(
        UserWeeklyObjective.objects.filter(
            user=user,
            week_start=week_start,
            template__objective_type__in=types,
            is_claimed=False,
        ).select_related("template")
    )
    weekly_changed = []
    for obj in weekly_objs:
        if obj.progress < obj.template.target_amount:
            obj.progress = min(obj.progress + amount, obj.template.target_amount)
            weekly_changed.append(obj)
    if weekly_changed:
        UserWeeklyObjective.objects.bulk_update(weekly_changed, ["progress"])


@sync_to_async
def update_objective_progress(user, objective_type, amount=1):
    return _sync_update_objective_progress(user, objective_type, amount)


# ════════════════════════════════════════════════════════════════
#  ATOMIC OBJECTIVE CLAIMING (WITH XP + STREAK + STAR PASS)
# ════════════════════════════════════════════════════════════════

@sync_to_async
def claim_objective_reward(user, objective_id):
    """
    Atomically claims a completed daily objective reward + XP + checks 3/3 daily streak.
    Returns structured dict or None if invalid/already claimed.
    """
    with transaction.atomic():
        locked_user = DiscordUser.objects.select_for_update().get(discord_id=user.discord_id)
        obj = (
            UserDailyObjective.objects.select_for_update(of=("self",))
            .select_related("template")
            .filter(id=objective_id, user=locked_user)
            .first()
        )
        if not obj or obj.is_claimed or obj.progress < obj.template.target_amount:
            return None

        raw_pool = list(
            ObjectiveRewardPoolItem.objects.select_related("pack", "card", "logo", "manager").all()
        )
        pool_items = _filter_safe_pool_items(raw_pool)
        if pool_items:
            weights = [max(0.01, item.weight) for item in pool_items]
            reward = random.choices(pool_items, weights=weights, k=1)[0]
            reward_text = grant_reward(
                locked_user,
                reward.reward_type,
                amount=reward.amount,
                pack=reward.pack,
                card=reward.card,
                logo=reward.logo,
                manager=reward.manager,
            )
        else:
            reward_text = grant_reward(locked_user, "POINTS", amount=250)

        obj.is_claimed = True
        obj.save(update_fields=["is_claimed"])

        xp_gain = int(getattr(obj.template, "xp_reward", 100) or 100)
        xp_res = _sync_award_user_xp(locked_user, xp_gain)
        streak_info = _sync_check_daily_streak_completion(locked_user, obj.date)

        unlocked_levels = list(xp_res["newly_unlocked_levels"])
        final_season_xp = xp_res["season_xp"]
        if streak_info:
            if streak_info.get("milestone_pass_levels"):
                for lv in streak_info["milestone_pass_levels"]:
                    if lv not in unlocked_levels:
                        unlocked_levels.append(lv)
            if streak_info.get("milestone_season_xp"):
                final_season_xp = streak_info["milestone_season_xp"]

        return {
            "reward_text": reward_text,
            "xp_awarded": xp_gain,
            "total_xp": locked_user.xp,
            "season_xp": final_season_xp,
            "season_name": xp_res["season_name"],
            "newly_unlocked_levels": sorted(unlocked_levels),
            "streak_info": streak_info,
        }


@sync_to_async
def claim_weekly_objective_reward(user, objective_id):
    """
    Atomically claims a completed weekly objective reward + Weekly XP.
    Returns structured dict or None if invalid/already claimed.
    """
    with transaction.atomic():
        locked_user = DiscordUser.objects.select_for_update().get(discord_id=user.discord_id)
        obj = (
            UserWeeklyObjective.objects.select_for_update(of=("self",))
            .select_related(
                "template",
                "template__reward_pack",
                "template__reward_card",
                "template__reward_logo",
                "template__reward_manager",
            )
            .filter(id=objective_id, user=locked_user)
            .first()
        )
        if not obj or obj.is_claimed or obj.progress < obj.template.target_amount:
            return None

        template = obj.template
        if template.reward_type in ("POINTS", "PACK", "CARD", "LOGO", "MANAGER"):
            reward_text = grant_reward(
                locked_user,
                template.reward_type,
                amount=template.reward_amount,
                pack=template.reward_pack,
                card=template.reward_card,
                logo=template.reward_logo,
                manager=template.reward_manager,
            )
        else:
            weekly_pool = _filter_safe_pool_items(
                list(
                    WeeklyObjectiveRewardPoolItem.objects.select_related(
                        "pack", "card", "logo", "manager"
                    ).all()
                )
            )
            if weekly_pool:
                weights = [max(0.01, item.weight) for item in weekly_pool]
                reward = random.choices(weekly_pool, weights=weights, k=1)[0]
                reward_text = grant_reward(
                    locked_user,
                    reward.reward_type,
                    amount=reward.amount,
                    pack=reward.pack,
                    card=reward.card,
                    logo=reward.logo,
                    manager=reward.manager,
                )
            else:
                daily_pool = _filter_safe_pool_items(
                    list(
                        ObjectiveRewardPoolItem.objects.select_related(
                            "pack", "card", "logo", "manager"
                        ).all()
                    )
                )
                if daily_pool:
                    weights = [max(0.01, item.weight) for item in daily_pool]
                    reward = random.choices(daily_pool, weights=weights, k=1)[0]
                    boosted_amt = (
                        reward.amount * 2 if reward.reward_type == "POINTS" else max(reward.amount, 2)
                    )
                    reward_text = grant_reward(
                        locked_user,
                        reward.reward_type,
                        amount=boosted_amt,
                        pack=reward.pack,
                        card=reward.card,
                        logo=reward.logo,
                        manager=reward.manager,
                    )
                else:
                    reward_text = grant_reward(locked_user, "POINTS", amount=500)

        obj.is_claimed = True
        obj.save(update_fields=["is_claimed"])

        xp_gain = int(getattr(template, "xp_reward", 300) or 300)
        xp_res = _sync_award_user_xp(locked_user, xp_gain)

        return {
            "reward_text": reward_text,
            "xp_awarded": xp_gain,
            "total_xp": locked_user.xp,
            "season_xp": xp_res["season_xp"],
            "season_name": xp_res["season_name"],
            "newly_unlocked_levels": xp_res["newly_unlocked_levels"],
            "streak_info": None,
        }


# ════════════════════════════════════════════════════════════════
#  STAR PASS CLAIMING (ATOMIC, DOUBLE-CLAIM PROOF)
# ════════════════════════════════════════════════════════════════

@sync_to_async
def claim_starpass_rewards(
    discord_id: int,
    claim_all: bool = True,
    has_premium_role: bool = False,
) -> tuple[str, list[str]]:
    """
    Atomically claims either the next claimable tier reward (claim_all=False)
    or all unlocked unclaimed tier rewards (claim_all=True) in the active Star Pass season.
    Returns (status_code, list_of_claimed_descriptions).
    """
    with transaction.atomic():
        season = _get_active_starpass_season()
        if not season:
            return "NO_SEASON", []

        locked_user = DiscordUser.objects.select_for_update().get(discord_id=discord_id)
        usp, _ = UserStarPass.objects.select_for_update().get_or_create(
            season=season, user=locked_user
        )
        can_claim_premium = bool(
            usp.has_premium_pass or locked_user.is_premium or has_premium_role
        )

        tiers = list(
            StarPassTier.objects.filter(season=season, required_xp__lte=usp.xp)
            .select_related(
                "free_pack", "free_card", "free_logo", "free_manager",
                "premium_pack", "premium_card", "premium_logo", "premium_manager",
            )
            .order_by("level")
        )
        if not tiers:
            return "NONE_UNLOCKED", []

        existing_claims = set(
            UserStarPassClaim.objects.filter(user_pass=usp).values_list("tier_id", "track")
        )

        claimed_lines: list[str] = []
        for tier in tiers:
            # Free track
            if tier.free_reward_type != "NONE" and (tier.id, "FREE") not in existing_claims:
                try:
                    with transaction.atomic():
                        UserStarPassClaim.objects.create(
                            user_pass=usp, tier=tier, track="FREE"
                        )
                        r_txt = grant_reward(
                            locked_user,
                            tier.free_reward_type,
                            amount=tier.free_amount,
                            pack=tier.free_pack,
                            card=tier.free_card,
                            logo=tier.free_logo,
                            manager=tier.free_manager,
                        )
                    claimed_lines.append(f"Lv.{tier.level} (Free): {r_txt}")
                    existing_claims.add((tier.id, "FREE"))
                    if not claim_all:
                        break
                except IntegrityError:
                    pass

            # Premium track
            if (
                can_claim_premium
                and tier.premium_reward_type != "NONE"
                and (tier.id, "PREMIUM") not in existing_claims
            ):
                try:
                    with transaction.atomic():
                        UserStarPassClaim.objects.create(
                            user_pass=usp, tier=tier, track="PREMIUM"
                        )
                        r_txt = grant_reward(
                            locked_user,
                            tier.premium_reward_type,
                            amount=tier.premium_amount,
                            pack=tier.premium_pack,
                            card=tier.premium_card,
                            logo=tier.premium_logo,
                            manager=tier.premium_manager,
                        )
                    claimed_lines.append(f"Lv.{tier.level} (⭐ Premium): {r_txt}")
                    existing_claims.add((tier.id, "PREMIUM"))
                    if not claim_all:
                        break
                except IntegrityError:
                    pass

        if not claimed_lines:
            return "NOTHING_TO_CLAIM", []
        return "OK", claimed_lines
