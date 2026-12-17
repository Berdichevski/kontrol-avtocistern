from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest

from tanker_watch.subscribers import SubscriberStore
from tanker_watch.telegram import RegistrationBot, TelegramAPI, TelegramAPIError, TelegramService


class FakeTelegramAPI:
    def __init__(self) -> None:
        self.next_message_id = 100
        self.sent: list[tuple[int, str]] = []
        self.deleted: list[tuple[int, int]] = []
        self.fail_deletes: set[tuple[int, int]] = set()

    def send_message(self, chat_id: int, text: str) -> int:
        self.next_message_id += 1
        self.sent.append((chat_id, text))
        return self.next_message_id

    def send_media_group(self, chat_id: int, photos: object, caption: str) -> list[int]:
        del caption
        result: list[int] = []
        for _ in photos:  # type: ignore[union-attr]
            self.next_message_id += 1
            result.append(self.next_message_id)
        return result

    def delete_message(self, chat_id: int, message_id: int) -> None:
        if (chat_id, message_id) in self.fail_deletes:
            raise TelegramAPIError("temporary failure")
        self.deleted.append((chat_id, message_id))


def command_update(chat_id: int, reply_to: int, command_message_id: int = 900) -> dict[str, object]:
    return {
        "message": {
            "message_id": command_message_id,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": chat_id, "is_bot": False},
            "text": "/delete",
            "reply_to_message": {"message_id": reply_to},
        }
    }


class HiddenDeleteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.store = SubscriberStore(Path(self.temporary.name) / "subscribers.sqlite3")
        self.store.register(1, "owner", "Owner")
        self.store.register(2, "user", "User")
        self.api = FakeTelegramAPI()
        self.bot = RegistrationBot(self.api, self.store)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_owner_reply_deletes_every_copy_and_album_item(self) -> None:
        messages = [(1, 101), (1, 102), (2, 201), (2, 202)]
        self.store.save_bot_message_group(messages)

        self.bot.handle_update(command_update(1, 102))

        self.assertEqual(set(self.api.deleted), set(messages) | {(1, 900)})
        self.assertEqual(self.store.bot_message_group(1, 101), [])
        self.assertEqual(self.api.sent, [(1, "✅ Уведомление удалено у 2 пользователей.")])

    def test_configured_owner_username_overrides_legacy_registration_order(self) -> None:
        self.assertTrue(self.store.set_owner_by_username("@user"))
        self.assertEqual(self.store.first_registered_chat_id(), 2)
        users = self.store.admin_users()
        self.assertFalse(users[0]["owner"])
        self.assertTrue(users[1]["owner"])

    def test_owner_is_told_when_album_mapping_is_missing(self) -> None:
        self.bot.handle_update(command_update(1, 999))

        self.assertEqual(self.api.deleted, [])
        self.assertEqual(len(self.api.sent), 1)
        self.assertIn("Не удалось найти копии", self.api.sent[0][1])

    def test_non_owner_command_is_silently_ignored(self) -> None:
        self.store.save_bot_message_group([(1, 101), (2, 201)])

        self.bot.handle_update(command_update(2, 201))

        self.assertEqual(self.api.deleted, [])
        self.assertEqual(self.api.sent, [])
        self.assertEqual(self.store.bot_message_group(1, 101), [(1, 101), (2, 201)])

    def test_temporary_failure_keeps_owner_copy_and_mapping_for_retry(self) -> None:
        self.store.save_bot_message_group([(1, 101), (2, 201)])
        self.api.fail_deletes.add((2, 201))

        self.bot.handle_update(command_update(1, 101))

        self.assertNotIn((1, 101), self.api.deleted)
        self.assertEqual(self.store.bot_message_group(1, 101), [(1, 101), (2, 201)])

        self.api.fail_deletes.clear()
        self.bot.handle_update(command_update(1, 101, command_message_id=901))
        self.assertEqual(set(self.api.deleted), {(1, 101), (2, 201), (1, 901)})

    def test_blocked_non_owner_still_gets_no_hint(self) -> None:
        self.store.set_blocked(2, True)

        self.bot.handle_update(command_update(2, 999))

        self.assertEqual(self.api.deleted, [])
        self.assertEqual(self.api.sent, [])

    def test_alert_album_is_saved_as_one_cross_user_group(self) -> None:
        service = TelegramService.__new__(TelegramService)
        service.store = self.store
        service._send_api = self.api
        service._send_lock = threading.Lock()

        sent = service.send_frame_pairs(((b"annotated", b"raw"),), "caption")

        self.assertEqual(sent, 2)
        owner_ids = [message_id for chat_id, message_id in self.api.deleted if chat_id == 1]
        self.assertEqual(owner_ids, [])
        group = self.store.bot_message_group(1, 101)
        self.assertEqual(group, [(1, 101), (1, 102), (2, 103), (2, 104)])

    def test_public_command_list_does_not_expose_delete(self) -> None:
        api = TelegramAPI.__new__(TelegramAPI)
        captured: dict[str, object] = {}

        def fake_post(method: str, **kwargs: object) -> dict[str, object]:
            captured["method"] = method
            captured.update(kwargs)
            return {"ok": True}

        api._post = fake_post  # type: ignore[method-assign]
        api.set_commands()
        commands = captured["json"]  # type: ignore[index]
        names = {item["command"] for item in commands["commands"]}  # type: ignore[index]
        self.assertNotIn("delete", names)


if __name__ == "__main__":
    unittest.main()
