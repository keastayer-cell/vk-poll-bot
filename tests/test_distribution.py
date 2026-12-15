import asyncio
from copy import deepcopy

import pytest
from fakes import FakeApi, make_settings

from vk_poll_bot.api import SentMessage, VkApiError
from vk_poll_bot.models import new_poll_state
from vk_poll_bot.service import PollService
from vk_poll_bot.storage import JsonStateRepository
from vk_poll_bot.team_selection import partition


def make_bot(tmp_path, total=11, api=None, keepers=2):
    bot = PollService(api or FakeApi(), make_settings(tmp_path),
                      JsonStateRepository(tmp_path / "state.json"))
    bot.state["players"] = {
        str(i): {"name": f"Игрок {i}", "rating": 6 if i > keepers else None,
                 "position": "field" if i > keepers else "goalkeeper"}
        for i in range(1, total + 1)
    }
    poll = new_poll_state(bot.now().strftime("%Y-%m-%d"), "Идете?", bot.settings.peer_id)
    poll["voters"] = {key: {"name": p["name"], "choice": "yes"}
                      for key, p in bot.state["players"].items()}
    bot.state["current_poll"] = poll
    bot.save()
    return bot


async def message(bot, text, user=10, private=False):
    await bot.handle_message_event({"object": {"message": {
        "peer_id": user if private else bot.settings.peer_id, "from_id": user, "text": text,
    }}})


async def vote(bot, user, choice):
    bot.api.names[user] = f"Игрок {user}"
    await bot.handle_vote_event({"object": {
        "peer_id": bot.settings.peer_id, "user_id": user,
        "payload": {"command": "vote", "poll_date": bot.poll["poll_date"], "choice": choice},
    }})


def team_messages(api):
    return [text for _, text, _ in api.sent if text.startswith("⚽ КОМАНДА")]


@pytest.mark.parametrize("keepers", [0, 1, 2])
def test_repeat_and_restart_do_not_duplicate_teams(tmp_path, keepers):
    async def scenario():
        bot = make_bot(tmp_path, keepers=keepers)
        await message(bot, "/teams")
        original = bot.state["team_distribution"]
        restored = PollService(bot.api, bot.settings, bot.repository)
        await restored.restore_active_poll()
        await asyncio.gather(message(restored, "/teams"), message(restored, "/teams"))
        assert len(team_messages(bot.api)) == 1
        assert restored.state["team_distribution"] == original
        assert not bot.api.deleted
        assert bot.api.sent[-1][1] == "Команды уже распределены. Составы актуальны."
    asyncio.run(scenario())


def test_admin_can_explicitly_rebuild_teams(tmp_path):
    async def scenario():
        bot = make_bot(tmp_path)
        await message(bot, "/teams")
        original = bot.state["team_distribution"]["message_id"]
        await message(bot, "/teams rebuild", user=99)
        assert not bot.api.deleted
        await message(bot, "/teams rebuild")
        assert bot.api.deleted == [(bot.settings.peer_id, original, 0)]
        assert len(team_messages(bot.api)) == 2
        assert any("запросил пересборку" in text for _, text, _ in bot.api.sent)
    asyncio.run(scenario())


@pytest.mark.parametrize("private", [False, True])
def test_rating_changes_only_for_participants_rebuild_teams(tmp_path, private):
    async def scenario():
        bot = make_bot(tmp_path)
        await message(bot, "/teams")
        original = bot.state["team_distribution"]["message_id"]
        await message(bot, "/rating Игрок 3 6", private=private)
        await message(bot, "/rating Другой Игрок 7", private=private)
        assert not bot.api.deleted
        await message(bot, "/rating Игрок 3 7,5", private=private)
        assert bot.api.deleted == [(bot.settings.peer_id, original, 0)]
        assert len(team_messages(bot.api)) == 2
        assert "Игрок 3" in bot.state["team_distribution"]["text"]
        assert any("Владелец рейтингов изменил рейтинг игрока Игрок 3" in text
                   for _, text, _ in bot.api.sent)
    asyncio.run(scenario())


def test_real_yes_cancellation_under_ten_and_return(tmp_path):
    async def scenario():
        bot = make_bot(tmp_path, total=10)
        await message(bot, "/teams")
        await vote(bot, 3, "cancel")
        assert len(bot.api.deleted) == 1
        assert bot.state["team_distribution"] is None
        assert len(team_messages(bot.api)) == 1
        assert any("Игрок 3 отменил «ДА»" in text for _, text, _ in bot.api.sent)
        assert any("минимум 10" in text for _, text, _ in bot.api.sent)
        await message(bot, "/teams")
        assert len(team_messages(bot.api)) == 1
        await vote(bot, 3, "yes")
        assert len(team_messages(bot.api)) == 2
        assert bot.state["team_distribution"] is not None
    asyncio.run(scenario())


@pytest.mark.parametrize("private", [False, True])
def test_player_changes_after_close_leave_published_teams_unchanged(tmp_path, private):
    async def scenario():
        bot = make_bot(tmp_path)
        await message(bot, "/teams")
        await bot.close_poll()
        assert bot.poll is None
        restored = PollService(bot.api, bot.settings, bot.repository)
        original = deepcopy(restored.state["team_distribution"])
        sent_before = len(bot.api.sent)
        edited_before = list(bot.api.edited)

        await message(restored, "/rating Игрок 3 7", private=private)
        await message(restored, "/position Игрок 1 полевой", private=private)
        await message(restored, "/rating Игрок 1 6", private=private)

        assert restored.state["players"]["3"]["rating"] == 7
        assert restored.state["players"]["1"]["position"] == "field"
        assert restored.state["players"]["1"]["rating"] == 6
        assert restored.state["team_distribution"] == original
        assert not bot.api.deleted
        assert bot.api.edited == edited_before
        assert len(team_messages(bot.api)) == 1
        assert len(bot.api.sent[sent_before:]) == 3
        assert all(text.startswith("Сохранено:")
                   for _, text, _ in bot.api.sent[sent_before:])

        await restored.create_poll(force=True)
        assert len(bot.api.deleted) == 1
        assert restored.state["team_distribution"] is None
    asyncio.run(scenario())


def test_no_votes_and_roster_button_do_not_invalidate_teams(tmp_path):
    async def scenario():
        bot = make_bot(tmp_path)
        await message(bot, "/teams")
        await vote(bot, 99, "no")
        await vote(bot, 99, "cancel")
        await bot.handle_vote_event({"object": {
            "peer_id": bot.settings.peer_id, "user_id": 99,
            "payload": {"command": "toggle_roster", "poll_date": bot.poll["poll_date"]},
        }})
        assert not bot.api.deleted
        assert len(team_messages(bot.api)) == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("remove_command", [
    "/minus1 Новый Гость", "-1 Новый Гость", "-1   новый\tгость", "/minus1", "-1",
])
def test_guest_without_rating_clears_teams_and_setting_rating_rebuilds(tmp_path, remove_command):
    async def scenario():
        bot = make_bot(tmp_path, total=10)
        await message(bot, "/teams")
        await message(bot, "+1 Новый Гость")
        assert len(bot.api.deleted) == 1
        assert bot.state["team_distribution"] is None
        await message(bot, "/rating Новый Гость 6,5", private=True)
        assert len(team_messages(bot.api)) == 2
        await message(bot, remove_command, user=99)
        assert len(bot.api.deleted) == 1
        assert len(bot.poll["manual_yes_voters"]) == 1
        await message(bot, remove_command)
        assert not bot.poll["manual_yes_voters"]
        assert len(bot.api.deleted) == 2
        assert len(team_messages(bot.api)) == 3
        assert "Новый Гость" not in bot.state["team_distribution"]["text"]
    asyncio.run(scenario())


def test_role_change_invalidates_and_new_poll_removes_previous_teams(tmp_path):
    async def scenario():
        bot = make_bot(tmp_path, total=10)
        await message(bot, "/teams")
        await message(bot, "/position Игрок 3 вратарь")
        assert len(bot.api.deleted) == 1
        assert bot.state["team_distribution"] is None
        await message(bot, "/position Игрок 3 полевой")
        await message(bot, "/rating Игрок 3 6")
        assert len(team_messages(bot.api)) == 2
        await bot.create_poll(force=True)
        assert len(bot.api.deleted) == 2
        assert bot.state["team_distribution"] is None
        assert not bot.poll.get("teams_requested")
    asyncio.run(scenario())


@pytest.mark.parametrize("edit_fails", [False, True])
def test_delete_failure_marks_stale_or_blocks_new_publication(tmp_path, edit_fails):
    class DeniedApi(FakeApi):
        async def delete_message(self, *args, **kwargs):
            raise VkApiError("messages.delete", {"error_code": 924})

        async def edit_message(self, *args, **kwargs):
            if edit_fails:
                raise VkApiError("messages.edit", {"error_code": 15})
            await super().edit_message(*args, **kwargs)

    async def scenario():
        bot = make_bot(tmp_path, api=DeniedApi())
        await message(bot, "/teams")
        await message(bot, "/rating Игрок 3 7")
        if edit_fails:
            assert len(team_messages(bot.api)) == 1
            assert bot.state["team_distribution"]["invalidated"]
            assert any("VK не разрешил" in text for _, text, _ in bot.api.sent)
            bot.api.delete_message = FakeApi.delete_message.__get__(bot.api)
            await message(bot, "/teams")
        else:
            assert "РАСПРЕДЕЛЕНИЕ НЕАКТУАЛЬНО" in bot.api.edited[-1][3]
        assert len(team_messages(bot.api)) == 2
        assert not bot.state["team_distribution"].get("invalidated")
    asyncio.run(scenario())


def test_late_outgoing_ids_finish_invalidated_message_cleanup(tmp_path):
    class LateIdsApi(FakeApi):
        async def send_message(self, peer_id, text, keyboard=None):
            sent = await super().send_message(peer_id, text, keyboard)
            if text.startswith("⚽ КОМАНДА"):
                return SentMessage(message_id=0, random_id=12345)
            return sent

    async def scenario():
        bot = make_bot(tmp_path, api=LateIdsApi())
        await message(bot, "/teams")
        text = bot.state["team_distribution"]["text"]
        await message(bot, "/rating Игрок 3 7")
        assert bot.state["team_distribution"]["invalidated"]
        assert len(team_messages(bot.api)) == 1
        await bot.handle_outgoing_message({"object": {"message": {
            "peer_id": bot.settings.peer_id, "id": 0, "conversation_message_id": 42,
            "random_id": 12345, "text": text,
        }}})
        assert bot.api.deleted == [(bot.settings.peer_id, 0, 42)]
        assert len(team_messages(bot.api)) == 2
    asyncio.run(scenario())


def test_lower_rating_scale_survives_restart_and_updates_starters(tmp_path):
    async def scenario():
        bot = make_bot(tmp_path)
        bot.state['rating_order'] = 'lower'
        for player in bot.state['players'].values():
            if player['position'] == 'field':
                player['rating'] = 2
        bot.save()
        restored = PollService(bot.api, bot.settings, bot.repository)
        assert restored.state['rating_order'] == 'lower'
        await message(restored, '/teams')
        assert restored.state['team_distribution']['snapshot']['rating_order'] == 'lower'
        await message(restored, '/rating Игрок 3 5')
        assert restored.state['players']['3']['rating'] == 2
        await message(restored, '/rating Игрок 3 1')
        assert restored.state['players']['3']['rating'] == 1
        text = restored.state['team_distribution']['text']
        section = next(part for part in text.split('⚽ КОМАНДА') if 'Игрок 3' in part)
        assert 'Игрок 3' in section.split('Замены\n')[0]
    asyncio.run(scenario())


def test_sixteen_player_saved_teams_refresh_once_for_full_squads(tmp_path):
    async def scenario():
        bot = make_bot(tmp_path, total=16, keepers=1)
        await message(bot, "/teams")
        saved = bot.state["team_distribution"]
        saved["snapshot"].pop("lineup_format")
        original_id = saved["message_id"]
        bot.save()

        restored = PollService(bot.api, bot.settings, bot.repository)
        await restored.restore_active_poll()
        assert bot.api.deleted == [(bot.settings.peer_id, original_id, 0)]
        assert len(team_messages(bot.api)) == 2
        text = restored.state["team_distribution"]["text"]
        assert "КОМАНДА 1 · 8 полевых" in text
        assert "КОМАНДА 2 · 7 полевых" in text
        assert "Замены" not in text and "Основной состав" not in text
        await restored.restore_active_poll()
        await message(restored, "/teams")
        assert len(team_messages(bot.api)) == 2
    asyncio.run(scenario())


def test_twelve_fields_and_three_keepers_rebuild_old_squads_once(tmp_path):
    async def scenario():
        bot = make_bot(tmp_path, total=15, keepers=3)
        await message(bot, "/teams")
        distribution = bot.state["team_distribution"]
        original = distribution["message_id"]
        # Persist the previous format's snapshot and message as before an update.
        distribution["snapshot"].pop("lineup_format")
        distribution["text"] = "⚽ КОМАНДА 1 · 6 полевых\n⚽ КОМАНДА 2 · 6 полевых"
        bot.save()
        restored = PollService(bot.api, bot.settings, bot.repository)
        await restored.restore_active_poll()
        assert bot.api.deleted == [(bot.settings.peer_id, original, 0)]
        text = restored.state["team_distribution"]["text"]
        assert text.count("⚽ КОМАНДА") == 3
        assert text.count("4 полевых\n") == 3
        assert text.count("На поле: 4 · Замены: 0") == 3
        assert "6 полевых" not in text
        assert text.count("🧤 │") == 3
        published = len(team_messages(bot.api))
        await restored.restore_active_poll()
        assert len(team_messages(bot.api)) == published
    asyncio.run(scenario())


@pytest.mark.parametrize("total,keepers", [(11, 2), (15, 3), (16, 1)])
def test_saved_squads_gain_permanent_kit_colors_once(tmp_path, total, keepers):
    async def scenario():
        bot = make_bot(tmp_path, total=total, keepers=keepers)
        await message(bot, "/teams")
        saved = bot.state["team_distribution"]
        original_id = saved["message_id"]
        saved["snapshot"].pop("kit_colors")
        colors = ("⬛ Форма: чёрная", "⬜ Форма: белая", "🟥 Форма: красная")
        saved["text"] = "\n".join(line for line in saved["text"].splitlines()
                                   if line not in colors)
        bot.save()
        restored = PollService(bot.api, bot.settings, bot.repository)
        await restored.restore_active_poll()
        assert bot.api.deleted == [(bot.settings.peer_id, original_id, 0)]
        text = restored.state["team_distribution"]["text"]
        sections = text.split("⚽ КОМАНДА")[1:]
        assert len(sections) == (3 if total == 15 else 2)
        for number, section in enumerate(sections, 1):
            assert section.startswith(f" {number} ·")
            assert section.splitlines()[1] == colors[number - 1]
            assert sum(color in section for color in colors) == 1
        await restored.restore_active_poll()
        await message(restored, "/teams")
        assert len(team_messages(bot.api)) == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("is_open", [False, True])
def test_unsupported_saved_squads_are_removed_and_requests_return_error(tmp_path, is_open):
    async def scenario():
        bot = make_bot(tmp_path, total=14, keepers=3)
        await bot.publish_teams(bot.poll, "⚽ КОМАНДА 1 · 6 полевых\n⚽ КОМАНДА 2 · 5 полевых")
        saved = bot.state["team_distribution"]
        saved["snapshot"].pop("lineup_format")
        original_id = saved["message_id"]
        bot.poll["is_open"] = is_open
        bot.save()
        restored = PollService(bot.api, bot.settings, bot.repository)
        await restored.restore_active_poll()
        assert bot.api.deleted == [(bot.settings.peer_id, original_id, 0)]
        assert restored.state["team_distribution"] is None
        assert len(team_messages(bot.api)) == 1  # Only the old message, never a new lineup.
        for private in (False, True):
            await message(restored, "/teams", private=private)
            assert bot.api.sent[-1][1].startswith("⚠️ Распределение невозможно:")
            assert "не хватает одного полевого игрока" in bot.api.sent[-1][1]
        await restored.restore_active_poll()
        assert len(bot.api.deleted) == 1
        assert restored.state["team_distribution"] is None
        assert len(team_messages(bot.api)) == 1
    asyncio.run(scenario())


def test_redraw_changes_memberships_but_restart_and_plain_teams_preserve_them(tmp_path):
    from vk_poll_bot.team_selection import partition

    async def scenario():
        bot = make_bot(tmp_path, total=15, keepers=3)
        await message(bot, "/teams")
        for _ in range(3):
            old = deepcopy(bot.state["team_distribution"])
            await message(bot, "/teams rebuild")
            current = bot.state["team_distribution"]
            assert partition(current["teams"]) != partition(old["teams"])
            assert sorted(map(len, current["teams"])) == [4, 4, 4]
            assert bot.state["team_history"] == []
        saved = deepcopy(bot.state["team_distribution"])
        count = len(team_messages(bot.api))
        restored = PollService(bot.api, bot.settings, bot.repository)
        await restored.restore_active_poll()
        await message(restored, "/teams")
        assert restored.state["team_distribution"] == saved
        assert len(team_messages(bot.api)) == count
    asyncio.run(scenario())


def test_only_final_lineup_is_recorded_once_on_close_and_survives_restart(tmp_path):
    async def scenario():
        bot = make_bot(tmp_path, total=15, keepers=3)
        await message(bot, "/teams")
        await message(bot, "/teams rebuild")
        final = deepcopy(bot.state["team_distribution"]["teams"])
        poll_id = bot.poll["poll_id"]
        assert not bot.state["team_history"]
        await bot.close_poll()
        await bot.close_poll()
        restored = PollService(bot.api, bot.settings, bot.repository)
        assert restored.state["team_history"] == [
            {"poll_id": poll_id, "poll_date": bot.state["team_history"][0]["poll_date"],
             "teams": final}]
        before = deepcopy(restored.state["team_distribution"])
        await message(restored, "/teams rebuild")
        assert "Пересборка недоступна" in bot.api.sent[-1][1]
        assert restored.state["team_distribution"] == before
    asyncio.run(scenario())


@pytest.mark.parametrize("legacy", [False, True])
def test_rebuild_never_cycles_to_a_shown_variant_even_after_restart(tmp_path, monkeypatch, legacy):
    from vk_poll_bot import service
    from vk_poll_bot.team_selection import TeamSelection, partition

    monkeypatch.setattr(service, "TeamSelection", lambda **kwargs: TeamSelection(
        **kwargs, chooser=lambda options: options[0],
    ))

    async def scenario():
        bot = make_bot(tmp_path, total=10, keepers=2)
        bot.state["team_history"] = [{
            "poll_id": "previous-game", "poll_date": "2026-11-01",
            "teams": [["3", "4", "5", "6"], ["7", "8", "9", "10"]],
        }]
        await message(bot, "/teams")
        if legacy:
            bot.poll.pop("team_variants", None)
            bot.state["team_distribution"]["poll"].pop("team_variants", None)
            bot.save()
        seen = {partition(bot.state["team_distribution"]["teams"])}
        for _ in range(6):
            bot = PollService(bot.api, bot.settings, bot.repository)
            await bot.restore_active_poll()
            await message(bot, "/teams rebuild")
            current = partition(bot.state["team_distribution"]["teams"])
            assert current not in seen
            seen.add(current)
        assert len(bot.state["team_history"]) == 1

    asyncio.run(scenario())


def test_exhausted_variants_preserve_message_and_new_snapshot_resets_choices(tmp_path, monkeypatch):
    from vk_poll_bot import service
    from vk_poll_bot.team_selection import TeamSelection, partition

    monkeypatch.setattr(service, "TeamSelection", lambda **kwargs: TeamSelection(
        **kwargs, chooser=lambda options: options[0],
    ))

    async def scenario():
        bot = make_bot(tmp_path, total=10, keepers=2)
        await message(bot, "/teams")
        seen = {partition(bot.state["team_distribution"]["teams"])}
        # Eight equally rated fields have exactly C(7, 3) = 35 distinct partitions.
        for _ in range(34):
            await message(bot, "/teams rebuild")
            current = partition(bot.state["team_distribution"]["teams"])
            assert current not in seen
            seen.add(current)
        saved = deepcopy(bot.state)
        deleted = list(bot.api.deleted)
        await message(bot, "/teams rebuild")
        assert bot.state == saved
        assert bot.api.deleted == deleted
        assert "уже показаны" in bot.api.sent[-1][1]
        await message(bot, "/rating Игрок 3 7")
        assert len(bot.poll["team_variants"]["teams"]) == 1
        assert len(team_messages(bot.api)) == 36

    asyncio.run(scenario())


def test_failed_publication_keeps_unseen_choice_available_after_restart(tmp_path, monkeypatch):
    from vk_poll_bot import service
    from vk_poll_bot.team_selection import TeamSelection, partition

    monkeypatch.setattr(service, "TeamSelection", lambda **kwargs: TeamSelection(
        **kwargs, chooser=lambda options: options[0],
    ))

    async def scenario():
        bot = make_bot(tmp_path, total=10, keepers=2)
        await message(bot, "/teams")
        original = partition(bot.state["team_distribution"]["teams"])
        send = bot.api.send_message
        failed = []

        async def fail_new_lineup(peer_id, text, keyboard=None):
            if text.startswith("⚽ КОМАНДА"):
                failed.append(text)
                raise VkApiError("messages.send", {"error_code": 6})
            return await send(peer_id, text, keyboard)

        monkeypatch.setattr(bot.api, "send_message", fail_new_lineup)
        with pytest.raises(VkApiError):
            await message(bot, "/teams rebuild")
        assert bot.state["team_distribution"] is None
        assert len(bot.poll["team_variants"]["teams"]) == 1
        monkeypatch.setattr(bot.api, "send_message", send)
        restored = PollService(bot.api, bot.settings, bot.repository)
        await restored.restore_active_poll()
        current = restored.state["team_distribution"]
        assert partition(current["teams"]) != original
        assert current["text"] == failed[0]
        assert len(restored.poll["team_variants"]["teams"]) == 2

    asyncio.run(scenario())


def test_no_alternative_keeps_old_message_and_state(tmp_path, monkeypatch):
    from vk_poll_bot.team_selection import NoAlternative

    async def scenario():
        bot = make_bot(tmp_path)
        await message(bot, "/teams")
        original = deepcopy(bot.state["team_distribution"])

        def impossible(poll, previous=None):
            assert previous == original["teams"]
            raise NoAlternative("⚠️ Другого распределения нет. Прежние составы сохранены.")

        monkeypatch.setattr(bot, "prepare_teams", impossible)
        await message(bot, "/teams rebuild")
        assert not bot.api.deleted
        assert bot.state["team_distribution"] == original
        assert "Прежние составы сохранены" in bot.api.sent[-1][1]
        assert len(team_messages(bot.api)) == 1
    asyncio.run(scenario())


def test_new_poll_reduces_repeat_pairs_and_history_has_last_five_games(tmp_path):
    from vk_poll_bot.team_selection import partition

    async def scenario():
        bot = make_bot(tmp_path, total=10, keepers=2)
        voters = deepcopy(bot.poll["voters"])
        for day in range(1, 8):
            if day > 1:
                await bot.create_poll(f"2026-11-{day:02d}", force=True)
                bot.poll["voters"] = deepcopy(voters)
            await message(bot, "/teams")
            if day == 2:
                assert partition(bot.state["team_distribution"]["teams"]) != partition(
                    bot.state["team_history"][-1]["teams"])
            await bot.close_poll()
        history = bot.state["team_history"]
        assert len(history) == 5
        assert [h["poll_date"] for h in history[-4:]] == [f"2026-11-{d:02d}" for d in range(4, 8)]
        restored = PollService(bot.api, bot.settings, bot.repository)
        assert restored.state["team_history"] == history
    asyncio.run(scenario())


def test_replacing_open_poll_records_final_lineup_before_new_poll(tmp_path):
    async def scenario():
        bot = make_bot(tmp_path, total=10, keepers=2)
        await message(bot, "/teams")
        final = deepcopy(bot.state["team_distribution"]["teams"])
        await bot.create_poll("2026-12-01", force=True)
        assert "team_variants" not in bot.poll
        assert len(bot.state["team_history"]) == 1
        assert bot.state["team_history"][0]["teams"] == final
        assert bot.state["team_distribution"] is None
    asyncio.run(scenario())


def test_legacy_saved_lineup_is_not_shuffled_on_update_and_can_be_redrawn(tmp_path):
    from vk_poll_bot.team_selection import partition

    async def scenario():
        bot = make_bot(tmp_path, total=15, keepers=3)
        await message(bot, "/teams")
        original = deepcopy(bot.state["team_distribution"])
        bot.state["team_distribution"].pop("teams")
        bot.save()
        restored = PollService(bot.api, bot.settings, bot.repository)
        await restored.restore_active_poll()
        assert len(team_messages(bot.api)) == 1
        assert restored.state["team_distribution"]["text"] == original["text"]
        await message(restored, "/teams rebuild")
        assert partition(restored.state["team_distribution"]["teams"]) != partition(
            original["teams"])
    asyncio.run(scenario())



def test_twelve_fields_two_keepers_replace_saved_sixes_with_three_fours(tmp_path):
    async def scenario():
        bot = make_bot(tmp_path, total=14, keepers=2)
        fields = [key for key, p in bot.state["players"].items() if p["position"] == "field"]
        old_teams = [fields[:6], fields[6:]]
        await bot.publish_teams(bot.poll, "⚽ КОМАНДА 1 · 6 полевых\n⚽ КОМАНДА 2 · 6 полевых",
                                old_teams)
        saved = bot.state["team_distribution"]
        saved["snapshot"].pop("lineup_format")
        original_id = saved["message_id"]
        bot.save()
        restored = PollService(bot.api, bot.settings, bot.repository)
        await restored.restore_active_poll()
        assert bot.api.deleted == [(bot.settings.peer_id, original_id, 0)]
        current = restored.state["team_distribution"]
        assert list(map(len, current["teams"])) == [4, 4, 4]
        assert sorted(key for team in current["teams"] for key in team) == sorted(fields)
        assert current["text"].count("⚽ КОМАНДА") == 3
        assert current["text"].count("На поле: 4 · Замены: 0") == 3
        assert current["text"].count("🧤 │") == 2
        assert "6 полевых" not in current["text"]
        await restored.restore_active_poll()
        await message(restored, "/teams")
        assert len(team_messages(bot.api)) == 2
        assert not restored.state["team_history"]
    asyncio.run(scenario())


def test_rated_keeper_and_separate_pair_apply_to_every_rebuild(tmp_path):
    async def scenario():
        bot = make_bot(tmp_path, total=12, keepers=1)
        bot.settings.team_separate_pair = ("2", "3")
        bot.state["rating_order"] = "lower"
        for key, rating in zip(range(2, 13), [2] * 5 + [3] * 5 + [4]):
            bot.state["players"][str(key)]["rating"] = rating
        await message(bot, "/rating Игрок 1 1", private=True)

        shown = set()
        for command in ("/teams", "/teams rebuild", "/teams rebuild"):
            await message(bot, command)
            distribution = bot.state["team_distribution"]
            teams = distribution["teams"]
            assert [len(team) for team in teams] == [6, 5]
            assert partition(teams) not in shown
            shown.add(partition(teams))
            assert all(not {"2", "3"} <= set(team) for team in teams)
            black, white = distribution["text"].split("⚽ КОМАНДА 2")
            assert "🧤 Вратарь:" not in black
            assert "🧤 Вратарь: Игрок 1 · рейтинг 1" in white
            assert distribution["text"].count("Средний всего состава 2,50") == 2

    asyncio.run(scenario())


def test_second_rated_keeper_keeps_manual_assignment(tmp_path):
    async def scenario():
        bot = make_bot(tmp_path, total=12, keepers=2)
        await message(bot, "/rating Игрок 1 9", private=True)
        await message(bot, "/rating Игрок 2 8", private=True)
        await message(bot, "/teams")
        assert "🧤 Вратари (распределите сами):" in team_messages(bot.api)[-1]
        assert "🧤 Вратарь:" not in team_messages(bot.api)[-1]

    asyncio.run(scenario())
