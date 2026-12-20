from django.db import migrations


def seed_wave2_defaults(apps, schema_editor):
    ReferralMilestone = apps.get_model("core", "ReferralMilestone")
    SimTrophyMilestone = apps.get_model("core", "SimTrophyMilestone")
    Pack = apps.get_model("core", "Pack")

    # Seed editable Referral Milestones (shown on /md invite & awarded/DMed on completion)
    default_referrals = [
        (1, "Rare Card"),
        (3, "Guaranteed Special Card"),
        (5, "Event Pack"),
        (10, "Exclusive Card"),
        (25, "Limited Icon"),
    ]
    for req_invites, label in default_referrals:
        ReferralMilestone.objects.get_or_create(
            required_invites=req_invites,
            defaults={
                "reward_label": label,
                "reward_type": "INFO_ONLY",
                "amount": 1,
                "is_active": True,
            },
        )

    # Seed default ELO / Trophy Grind Milestones (1100, 1200, 1350, 1500 cups)
    weekly_pack = Pack.objects.filter(code="weekly").first()
    premium_pack = Pack.objects.filter(code="premium").first()
    default_sim_milestones = [
        (1100, "1,100 Cups — Rising Contender", "POINTS", 1500, None),
        (1200, "1,200 Cups — Pro Division", "PACK" if weekly_pack else "POINTS", 1 if weekly_pack else 3000, weekly_pack),
        (1350, "1,350 Cups — Elite Division", "PACK" if premium_pack else "POINTS", 1 if premium_pack else 5000, premium_pack),
        (1500, "1,500 Cups — Champions Division", "PACK" if premium_pack else "POINTS", 2 if premium_pack else 10000, premium_pack),
    ]
    for cups, name, rtype, amt, pack_obj in default_sim_milestones:
        if not SimTrophyMilestone.objects.filter(season__isnull=True, required_trophies=cups).exists():
            SimTrophyMilestone.objects.create(
                season=None,
                required_trophies=cups,
                name=name,
                reward_type=rtype,
                amount=amt,
                pack=pack_obj,
                is_active=True,
            )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0043_objectiverewardpoolitem_logo_and_more"),
    ]

    operations = [
        migrations.RunPython(seed_wave2_defaults, noop_reverse),
    ]
