import logging
import unittest

from tanker_watch.error_alerts import TelegramErrorHandler


class TelegramErrorHandlerTests(unittest.TestCase):
    def make_handler(self, messages, *, enabled=lambda: True, cooldown=60.0):
        handler = TelegramErrorHandler(
            lambda message: messages.append(message) or 1,
            enabled=enabled,
            camera_name="Тестовая камера",
            cooldown_seconds=cooldown,
        )
        return handler

    def record(self, message="Камера отключена", *, name="tanker_watch.video"):
        return logging.LogRecord(name, logging.WARNING, __file__, 1, message, (), None)

    def test_warning_is_sent_with_context(self) -> None:
        messages = []
        handler = self.make_handler(messages)
        handler.handle(self.record())
        handler.close()

        self.assertEqual(len(messages), 1)
        lines = messages[0].splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "⚠️ Камера отключена")
        self.assertTrue(lines[1].startswith("Тестовая камера · "))
        self.assertNotIn("tanker_watch.video", messages[0])
        self.assertNotIn("WARNING", messages[0])

    def test_long_multiline_detail_is_flattened_and_shortened(self) -> None:
        messages = []
        handler = self.make_handler(messages)
        handler.handle(self.record("Ошибка обработки\n" + "x" * 500))
        handler.close()

        first_line = messages[0].splitlines()[0]
        self.assertEqual(len(messages[0].splitlines()), 2)
        self.assertLessEqual(len(first_line), 303)
        self.assertIn("Ошибка обработки ", first_line)
        self.assertTrue(first_line.endswith("…"))

    def test_token_is_redacted_in_short_message(self) -> None:
        messages = []
        handler = self.make_handler(messages)
        token = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_123456789"
        handler.handle(self.record(f"Сбой для {token}"))
        handler.close()

        self.assertNotIn(token, messages[0])
        self.assertIn("<telegram-token-redacted>", messages[0])

    def test_duplicate_warning_is_suppressed_during_cooldown(self) -> None:
        messages = []
        handler = self.make_handler(messages)
        handler.handle(self.record())
        handler.handle(self.record())
        handler.close()

        self.assertEqual(len(messages), 1)

    def test_disabled_notifications_skip_warning(self) -> None:
        messages = []
        handler = self.make_handler(messages, enabled=lambda: False)
        handler.handle(self.record())
        handler.close()

        self.assertEqual(messages, [])

    def test_telegram_errors_do_not_recurse(self) -> None:
        messages = []
        handler = self.make_handler(messages)
        handler.handle(self.record(name="tanker_watch.telegram"))
        handler.close()

        self.assertEqual(messages, [])

    def test_recovery_notice_is_sent_once_when_requested(self) -> None:
        messages = []
        handler = self.make_handler(messages)

        self.assertTrue(handler.send_notice("✅ Подключение восстановлено"))
        handler.close()

        self.assertEqual(messages, ["✅ Подключение восстановлено"])


if __name__ == "__main__":
    unittest.main()
