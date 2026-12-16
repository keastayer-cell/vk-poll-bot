"""Publish an immutable three-team snapshot for the local Mini App service."""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

from .team_selection import valid_teams

APP_ID = 54969294


def tournament_keyboard(poll_id: str) -> str:
    action = {
        "type": "open_app",
        "app_id": APP_ID,
        "owner_id": 0,
        "hash": f"cup={poll_id}",
        "label": "🏆 Открыть турнир",
    }
    return json.dumps({"inline": True, "buttons": [[{"action": action}]]}, ensure_ascii=False)


def create_tournament(
    directory: Path, poll: dict, distribution: dict, teams: list, archive: dict, settings
) -> str:
    key = poll["poll_id"]
    roster = distribution["snapshot"]["players"]
    fields = {p["id"] for p in roster if p["position"] == "field"}
    if (
        poll["is_open"] or not re.fullmatch("[0-9a-f]{32}", key)
        or distribution["snapshot"]["poll_id"] != key
        or archive["peer_id"] != settings.peer_id or poll["peer_id"] != settings.peer_id
        or len(teams) != 3 or not valid_teams(teams, fields)
    ):
        raise ValueError("Invalid closed poll or tournament teams")
    members = {int(uid) for group in ("real_yes", "real_no", "unanswered")
               for uid in archive[group]}
    eligible = set(map(int, archive["real_yes"])) | set(settings.admin_ids)
    names = {p["id"]: p["name"] for p in roster}
    keepers = [p for p in roster if p["position"] == "goalkeeper"]
    # Preserve the published assignment, including keepers left for manual allocation.
    sections = distribution["text"].split("⚽ КОМАНДА ")[1:]
    keeper_team = next((i for i, block in enumerate(sections[:3])
                        if "\n🧤 Вратарь: " in block), None) if len(keepers) == 1 else None
    snapshot = {
        "poll": key, "peer": settings.peer_id, "date": poll["poll_date"],
        "owner": settings.rating_owner_id,
        "members": sorted(members | set(settings.admin_ids) | {settings.rating_owner_id}),
        "eligible": sorted(eligible),
        "admins": sorted(set(settings.admin_ids)),
        "players": [[names[uid] for uid in team] for team in teams],
        "teams": teams,
        "keepers": [p["name"] for p in keepers],
        "keeper_team": keeper_team,
    }
    path = directory / f"{key}.json"
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(json.dumps(snapshot, ensure_ascii=False).encode())
            tmp.flush()
            os.fsync(tmp.fileno())
            os.fchmod(tmp.fileno(), 0o640)
            try:
                os.link(temp, path)
            except FileExistsError:
                if json.loads(path.read_text(encoding="utf-8")) != snapshot:
                    raise ValueError("Conflicting tournament snapshot") from None
        finally:
            temp.unlink(missing_ok=True)
    return key
