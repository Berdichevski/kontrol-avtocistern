import logging
import unittest

from tanker_watch.app import SecretRedactingFormatter


class LoggingTests(unittest.TestCase):
    def test_telegram_token_is_redacted_from_rendered_log(self) -> None:
        fake_token = "1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcd"
        record = logging.LogRecord(
            name="urllib3.connectionpool",
            level=logging.DEBUG,
            pathname=__file__,
            lineno=1,
            msg="POST /bot%s/getMe",
            args=(fake_token,),
            exc_info=None,
        )
        rendered = SecretRedactingFormatter("%(message)s").format(record)
        self.assertNotIn(fake_token, rendered)
        self.assertIn("<telegram-token-redacted>", rendered)


if __name__ == "__main__":
    unittest.main()
