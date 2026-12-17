from pathlib import Path
import tempfile
import unittest

from tanker_watch.subscribers import SubscriberStore
from tanker_watch.telegram import RegistrationBot


class FakeAPI:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str]] = []
        self._message_id = 0

    def send_message(self, chat_id: int, text: str) -> int:
        self._message_id += 1
        self.messages.append((chat_id, text))
        return self._message_id


def private_message(text: str, chat_id: int = 123) -> dict[str, object]:
    return {
        "message": {
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": chat_id, "username": "tester", "first_name": "Test"},
            "text": text,
        }
    }


class RegistrationBotTests(unittest.TestCase):
    def test_start_code_status_and_stop_flow(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SubscriberStore(Path(directory) / "subscribers.sqlite3")
            invitation = store.create_invitation_code("test")
            api = FakeAPI()
            bot = RegistrationBot(api, store)  # type: ignore[arg-type]

            bot.handle_update(private_message("/start"))
            self.assertIn("одноразовый код", api.messages[-1][1])

            bot.handle_update(private_message("wrong-code"))
            self.assertIn("Неверный код", api.messages[-1][1])
            self.assertFalse(store.is_active(123))

            bot.handle_update(private_message(str(invitation["code"])))
            self.assertTrue(store.is_active(123))
            self.assertIn("Регистрация завершена", api.messages[-1][1])

            bot.handle_update(private_message("/status"))
            self.assertIn("Подписка активна", api.messages[-1][1])

            bot.handle_update(private_message("/stop"))
            self.assertFalse(store.is_active(123))
            self.assertIn("отключены", api.messages[-1][1])


if __name__ == "__main__":
    unittest.main()
