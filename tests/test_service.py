import asyncio
import json

from fakes import FakeApi, make_settings

from vk_poll_bot.service import PollService
from vk_poll_bot.storage import JsonStateRepository


def make_service(tmp_path, **settings_overrides):
    api = FakeApi()
    settings = make_settings(tmp_path, **settings_overrides)
    repository = JsonStateRepository(tmp_path / "state.json")
    return PollService(api, settings, repository), api


def test_create_poll_and_prevent_duplicate(tmp_path) -> None:
    async def scenario():
        bot, api = make_service(tmp_path)
        assert await bot.create_poll("2026-09-24") is True
        assert await bot.create_poll("2026-09-24") is False
        assert bot.poll["poll_date"] == "2026-09-24"
        assert api.pinned == [(2_000_000_001, 101, 0)]
        assert api.unpinned == [2_000_000_001]
        keyboard = json.loads(api.sent[0][2])
        assert keyboard["buttons"][0][0]["action"]["label"] == "✅ ИДУ"
        assert "Антон" not in api.sent[0][1]
        assert "Гость: +1 ФИО" not in api.sent[0][1]
        chat_messages = [message for message in api.sent if message[0] == 2_000_000_001]
        assert len(chat_messages) == 2
        assert chat_messages[1][1].startswith("Я создал опрос — проголосуйте.")
        assert "+1 ФИО" in chat_messages[1][1]
        assert chat_messages[1][1].endswith("/status")

    asyncio.run(scenario())


def test_restore_active_poll_refreshes_and_replaces_pin(tmp_path) -> None:
    async def scenario():
        bot, api = make_service(tmp_path)
        await bot.create_poll("2026-09-24")
        api.edited.clear()
        api.pinned.clear()
        api.unpinned.clear()

        await bot.restore_active_poll()

        assert api.edited[-1][2] == 0
        assert api.unpinned == [2_000_000_001]
        assert api.pinned == [(2_000_000_001, 101, 0)]

    asyncio.run(scenario())


def test_restore_roster_shows_ratings_keepers_and_guest_aliases(tmp_path) -> None:
    async def scenario():
        bot, api = make_service(tmp_path)
        await bot.create_poll("2026-09-24")
        bot.poll["show_roster"] = True
        bot.poll["voters"] = {
            "20": {"name": "Игрок", "choice": "yes"},
            "21": {"name": "Вратарь", "choice": "yes"},
            "22": {"name": "Не идёт", "choice": "no"},
        }
        bot.poll["manual_yes_voters"] = {"manual:1": {"label": "Петров"}}
        bot.state["players"] = {
            "20": {"name": "Игрок", "position": "field", "rating": 6.4},
            "21": {"name": "Вратарь", "position": "goalkeeper", "rating": None},
            "guest:p": {"name": "Николай Петров", "aliases": ["Петров"],
                        "position": "field", "rating": 7.8},
        }
        await bot.restore_active_poll()
        text = api.edited[-1][3]
        assert "Игрок │ 6,4" in text
        assert "Вратарь │ 🧤" in text
        assert "Петров │ 7,8" in text
        assert "Не идёт │" not in text

    asyncio.run(scenario())


def test_vote_must_be_cancelled_before_voting_again(tmp_path) -> None:
    async def scenario():
        bot, api = make_service(tmp_path)
        api.names[20] = "Иван Иванов"
        await bot.create_poll("2026-09-24")

        async def vote(choice):
            await bot.handle_vote_event(
                {
                    "object": {
                        "event_id": f"event-{choice}",
                        "user_id": 20,
                        "peer_id": 2_000_000_001,
                        "payload": {
                            "command": "vote",
                            "choice": choice,
                            "poll_date": "2026-09-24",
                        },
                    }
                }
            )

        await vote("yes")
        await vote("no")
        assert bot.poll["voters"]["20"] == {"name": "Иван Иванов", "choice": "yes"}
        assert "сначала нажмите «Отменить голос»" in api.answers[-1][-1]

        await vote("cancel")
        assert "20" not in bot.poll["voters"]
        assert "Голос отменён" in api.answers[-1][-1]

        await vote("no")
        assert bot.poll["voters"]["20"] == {"name": "Иван Иванов", "choice": "no"}
        assert "Ваш голос: Нет" in api.answers[-1][-1]
        assert "Не идут: 1" in api.edited[-1][3]

    asyncio.run(scenario())


def test_roster_button_expands_and_collapses_current_poll(tmp_path) -> None:
    async def scenario():
        bot, api = make_service(tmp_path)
        await bot.create_poll("2026-09-24")
        bot.poll["voters"]["20"] = {"name": "Иван Иванов", "choice": "yes"}

        async def toggle():
            await bot.handle_vote_event(
                {
                    "object": {
                        "event_id": "toggle-event",
                        "user_id": 20,
                        "peer_id": 2_000_000_001,
                        "payload": {
                            "command": "toggle_roster",
                            "poll_date": "2026-09-24",
                        },
                    }
                }
            )

        await toggle()
        assert bot.poll["show_roster"] is True
        assert "1. Иван Иванов" in api.edited[-1][3]
        expanded_keyboard = json.loads(api.edited[-1][4])
        assert expanded_keyboard["buttons"][2][0]["action"]["label"] == "🙈 СКРЫТЬ СОСТАВ"

        await toggle()
        assert bot.poll["show_roster"] is False
        assert "Иван Иванов" not in api.edited[-1][3]

    asyncio.run(scenario())


def test_plus_one_from_regular_chat_member(tmp_path) -> None:
    async def scenario():
        bot, api = make_service(tmp_path)
        api.names[20] = "Иван Иванов"
        await bot.create_poll("2026-09-24")
        await bot.handle_message_event(
            {
                "object": {
                    "message": {
                        "peer_id": 2_000_000_001,
                        "from_id": 20,
                        "text": "+1 Петров",
                    }
                }
            }
        )
        manual_votes = list(bot.poll["manual_yes_voters"].values())
        assert manual_votes[0]["label"] == "Петров"
        assert "Добавлен: Петров" in api.sent[-1][1]

    asyncio.run(scenario())


def test_admin_can_start_and_close_poll(tmp_path) -> None:
    async def scenario():
        bot, api = make_service(tmp_path)
        await bot.handle_message_event(
            {"object": {"message": {"peer_id": 2_000_000_001, "from_id": 10, "text": "/poll"}}}
        )
        await bot.handle_message_event(
            {"object": {"message": {"peer_id": 2_000_000_001, "from_id": 10, "text": "/close"}}}
        )
        assert bot.poll is None
        assert api.unpinned == [2_000_000_001, 2_000_000_001]
        assert "Голосование закрыто" in api.sent[-1][1]

    asyncio.run(scenario())


def test_status_includes_ratings_and_unknown_guests(tmp_path) -> None:
    async def scenario():
        bot, api = make_service(tmp_path)
        api.names[20] = "Антон Гагиев"
        await bot.create_poll("2026-09-24")
        bot.poll["voters"]["20"] = {"name": "Антон Гагиев", "choice": "yes"}
        bot.state["players"]["20"] = {
            "name": "Антон Гагиев", "position": "field", "rating": 6.4,
        }
        bot.poll["manual_yes_voters"]["manual:1"] = {
            "label": "Клим",
            "added_by_user_id": 10,
            "added_by_name": "Админ",
            "added_at": "2026-09-24T12:00:00+03:00",
        }

        await bot.handle_message_event(
            {
                "object": {
                    "message": {
                        "peer_id": 2_000_000_001,
                        "from_id": 20,
                        "text": "/status",
                    }
                }
            }
        )

        assert api.sent[-1][1] == (
            "«ДА»: 1 + 1 вручную = 2 / 3\n"
            "«Нет»: 0\n\n"
            "Реальные «ДА»:\n1. Антон Гагиев │ 6,4\n\n"
            "Виртуальные +1:\n1. Клим │ —"
        )

    asyncio.run(scenario())


def test_where_works_before_peer_is_configured(tmp_path) -> None:
    async def scenario():
        bot, api = make_service(tmp_path, peer_id=0)
        await bot.handle_message_event(
            {"object": {"message": {"peer_id": 2_000_000_099, "from_id": 55, "text": "/where"}}}
        )
        assert api.sent[-1][1] == "peer_id=2000000099\nuser_id=55"

    asyncio.run(scenario())


def test_outgoing_event_recovers_chat_message_ids(tmp_path) -> None:
    async def scenario():
        bot, api = make_service(tmp_path)
        await bot.create_poll("2026-09-24")
        random_id = bot.poll["random_id"]
        await bot.handle_outgoing_message(
            {
                "object": {
                    "message": {
                        "id": 77,
                        "conversation_message_id": 12,
                        "random_id": random_id,
                    }
                }
            }
        )
        assert bot.poll["message_id"] == 77
        assert bot.poll["conversation_message_id"] == 12
        assert api.pinned[-1] == (2_000_000_001, 77, 0)

    asyncio.run(scenario())


def test_admin_can_enable_private_notifications(tmp_path) -> None:
    async def scenario():
        bot, api = make_service(tmp_path)
        await bot.handle_message_event(
            {"object": {"message": {"peer_id": 10, "from_id": 10, "text": "/start"}}}
        )
        assert api.sent[-1][0] == 10
        assert "уведомления администратора включены" in api.sent[-1][1]

    asyncio.run(scenario())


def test_shared_poll_votes_use_original_poll(tmp_path):
    async def scenario():
        bot, api = make_service(tmp_path)
        await bot.create_poll("2026-09-24")
        poll_id = bot.poll["poll_id"]
        await bot.restore_active_poll()
        for card in (api.sent[0][1], api.edited[-1][3]):
            assert "Голосование вне беседы" not in card
            assert "vk.me/" not in card
            assert "/vote" not in card
            assert poll_id not in card
        api.names[20] = "Приглашённый Игрок"

        async def vote(peer, choice, key=poll_id):
            await bot.handle_vote_event({"object": {
                "user_id": 20, "peer_id": peer, "event_id": "test",
                "conversation_message_id": 9999,
                "payload": {
                    "command": "vote", "choice": choice,
                    "poll_date": "2026-09-24", "poll_id": key,
                },
            }})

        await bot.handle_message_event({"object": {"message": {
            "peer_id": 20, "from_id": 20, "text": "Начать", "ref": f"vote_{poll_id}",
        }}})
        peer, text, keyboard = api.sent[-1]
        assert peer == 20 and "Ваш голос: Нет голоса" in text
        rows = json.loads(keyboard)["buttons"]
        assert len(rows) == 2
        assert json.loads(rows[0][0]["action"]["payload"])["poll_id"] == poll_id
        await vote(20, "yes")
        assert bot.poll["voters"]["20"]["choice"] == "yes"
        assert bot.state["players"]["20"]["name"] == api.names[20]
        assert bot.poll["conversation_message_id"] == 0
        assert api.edited[-1][0:2] == (bot.settings.peer_id, bot.poll["message_id"])
        await vote(2_000_000_099, "no")
        assert bot.poll["voters"]["20"]["choice"] == "yes"
        await vote(2_000_000_099, "cancel")
        assert "20" not in bot.poll["voters"]
        await vote(bot.settings.peer_id, "yes")
        assert bot.poll["voters"]["20"]["choice"] == "yes"
        await bot.create_poll("2026-09-24", force=True)
        assert bot.poll["poll_id"] != poll_id
        await vote(20, "no")
        assert not bot.poll["voters"]
        await bot.handle_message_event({"object": {"message": {
            "peer_id": 20, "from_id": 20, "text": f"/vote {poll_id}",
        }}})
        assert api.sent[-1][2] is None

    asyncio.run(scenario())
