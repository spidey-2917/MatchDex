import hmac
import json
import logging
import os

from django.db import transaction
from django.db.models import F
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from core.models import DiscordUser, Pack, TopGGVoteLog, UserPack

log = logging.getLogger("matchdex.webhooks")


@csrf_exempt
@require_POST
def topgg_webhook(request):
    """
    Production Top.gg vote webhook receiver.
    Configure on https://top.gg/bot/<BOT_ID>/webhooks:
      - Webhook URL: https://<your-domain>/webhooks/topgg/
      - Authorization Header: must match env var TOPGG_WEBHOOK_AUTH
    Rewards 1x Base/Daily Pack + 250 Points (doubled on Top.gg Weekends!).
    """
    expected_auth = os.environ.get("TOPGG_WEBHOOK_AUTH", "").strip()
    if not expected_auth:
        return JsonResponse(
            {"error": "TOPGG_WEBHOOK_AUTH is not configured on the server"}, status=503
        )

    provided_auth = request.headers.get("Authorization", "").strip()
    if not provided_auth or not hmac.compare_digest(provided_auth, expected_auth):
        return JsonResponse({"error": "Unauthorized"}, status=401)

    try:
        payload = json.loads(request.body.decode("utf-8"))
    except Exception:
        return JsonResponse({"error": "Invalid JSON body"}, status=400)

    event_type = str(payload.get("type", "")).lower()
    if event_type == "test":
        return JsonResponse({"ok": True, "test": True})

    if event_type != "upvote":
        return JsonResponse({"ok": True, "ignored": event_type})

    raw_user = payload.get("user")
    try:
        user_id = int(raw_user)
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid user ID"}, status=400)

    is_weekend = bool(payload.get("isWeekend", False))
    pack_count = 2 if is_weekend else 1
    points_bonus = 500 if is_weekend else 250

    with transaction.atomic():
        user, _ = DiscordUser.objects.select_for_update().get_or_create(
            discord_id=user_id, defaults={"username": f"User {user_id}"}
        )
        user.points = F("points") + points_bonus
        user.save(update_fields=["points"])

        base_pack = (
            Pack.objects.filter(code__iexact="daily").first()
            or Pack.objects.filter(is_event_pack=False, is_player_pick=False).first()
        )
        granted_packs = 0
        if base_pack:
            up, _ = UserPack.objects.select_for_update().get_or_create(
                user=user, pack=base_pack
            )
            up.stash_count = F("stash_count") + pack_count
            up.save(update_fields=["stash_count"])
            granted_packs = pack_count

        TopGGVoteLog.objects.create(
            user=user,
            is_weekend=is_weekend,
            packs_granted=granted_packs,
            points_granted=points_bonus,
        )

    log.info(
        f"Top.gg vote processed for {user_id} (weekend={is_weekend}, packs={granted_packs}, pts={points_bonus})"
    )
    return JsonResponse(
        {
            "ok": True,
            "user": user_id,
            "packs_granted": granted_packs,
            "points_granted": points_bonus,
        }
    )
