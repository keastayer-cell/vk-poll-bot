from __future__ import annotations

import json


def poll_keyboard(
    poll_date: str, *, poll_id: str | None = None, disabled: bool = False,
    show_roster: bool = False, include_roster: bool = True,
) -> str:
    if disabled:
        return json.dumps({"inline": True, "buttons": []}, ensure_ascii=False)
    target = {"poll_date": poll_date}
    if poll_id:
        target["poll_id"] = poll_id
    vote_buttons = []
    for label, choice, color in (
        ("✅ ИДУ", "yes", "positive"),
        ("❌ НЕ ИДУ", "no", "negative"),
    ):
        payload = json.dumps(
            {"command": "vote", "choice": choice, **target},
            ensure_ascii=False,
        )
        vote_buttons.append(
            {
                "action": {"type": "callback", "label": label, "payload": payload},
                "color": color,
            }
        )
    cancel_payload = json.dumps(
        {"command": "vote", "choice": "cancel", **target},
        ensure_ascii=False,
    )
    cancel_button = {
        "action": {
            "type": "callback",
            "label": "↩ ОТМЕНИТЬ ГОЛОС",
            "payload": cancel_payload,
        },
        "color": "secondary",
    }
    roster_payload = json.dumps(
        {"command": "toggle_roster", **target},
        ensure_ascii=False,
    )
    roster_button = {
        "action": {
            "type": "callback",
            "label": "🙈 СКРЫТЬ СОСТАВ" if show_roster else "👥 ПОКАЗАТЬ СОСТАВ",
            "payload": roster_payload,
        },
        "color": "secondary",
    }
    rows = [vote_buttons, [cancel_button]]
    if include_roster:
        rows.append([roster_button])
    return json.dumps(
        {"inline": True, "buttons": rows},
        ensure_ascii=False,
    )


def decode_payload(payload) -> dict:
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, str):
        try:
            decoded = json.loads(payload)
        except json.JSONDecodeError:
            return {}
        return decoded if isinstance(decoded, dict) else {}
    return {}
