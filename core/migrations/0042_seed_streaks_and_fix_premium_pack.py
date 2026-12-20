# Generated data migration for MatchDex Major Update

from django.db import migrations


def seed_defaults(apps, schema_editor):
    Pack = apps.get_model("core", "Pack")
    StreakRewardMilestone = apps.get_model("core", "StreakRewardMilestone")

    # Ensure seeded 'premium' pack uses ICON_EVENT instead of ANY (fixes wallet/open divergence)
    Pack.objects.filter(code="premium", card_type_filter="ANY").update(card_type_filter="ICON_EVENT")

    # Seed default Day 3, Day 7, and Day 15 guaranteed streak rewards
    weekly_pack = Pack.objects.filter(code="weekly").first()
    premium_pack = Pack.objects.filter(code="premium").first()

    StreakRewardMilestone.objects.get_or_create(
        day_number=3,
        defaults={
            "name": "3-Day Streak Bonus",
            "reward_type": "POINTS",
            "amount": 1500,
            "xp_bonus": 200,
        },
    )
    StreakRewardMilestone.objects.get_or_create(
        day_number=7,
        defaults={
            "name": "7-Day Weekly Dedication Pack",
            "reward_type": "PACK" if weekly_pack else "POINTS",
            "amount": 1 if weekly_pack else 3500,
            "pack": weekly_pack,
            "xp_bonus": 450,
        },
    )
    StreakRewardMilestone.objects.get_or_create(
        day_number=15,
        defaults={
            "name": "15-Day Elite Streak Mega Reward",
            "reward_type": "PACK" if premium_pack else "POINTS",
            "amount": 2 if premium_pack else 7500,
            "pack": premium_pack,
            "xp_bonus": 1000,
        },
    )


def reverse_noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0041_gameevent_pendingplayerpick_simmatchrecord_and_more"),
    ]

    operations = [
        migrations.RunPython(seed_defaults, reverse_noop),
    ]
