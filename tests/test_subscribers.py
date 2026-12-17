from pathlib import Path
import tempfile
import unittest

from tanker_watch.subscribers import SubscriberStore


class SubscriberStoreTests(unittest.TestCase):
    def test_register_deactivate_and_reactivate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SubscriberStore(Path(directory) / "subscribers.sqlite3")
            store.register(123, "user", "User")
            self.assertTrue(store.is_active(123))
            self.assertEqual(store.active_chat_ids(), [123])

            store.deactivate(123)
            self.assertFalse(store.is_active(123))

            store.register(123, "new_user", "New")
            self.assertTrue(store.is_active(123))
            self.assertEqual(store.active_count(), 1)


if __name__ == "__main__":
    unittest.main()
