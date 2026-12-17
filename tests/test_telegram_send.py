import json
import threading
import unittest

from tanker_watch.telegram import ACCESS_NOTICE, TelegramAPI, TelegramService, with_disclaimer


class _Store:
    def __init__(self):
        self.groups = []

    def active_chat_ids(self):
        return [101, 202]

    def save_bot_message_group(self, messages):
        self.groups.append(list(messages))


class _API:
    def __init__(self):
        self.calls = []
        self.next_message_id = 0

    def send_photo(self, chat_id, jpeg, caption, filename="tanker.jpg"):
        self.next_message_id += 1
        self.calls.append(("photo", chat_id, jpeg, caption, filename))
        return self.next_message_id

    def send_media_group(self, chat_id, photos, caption):
        self.calls.append(("group", chat_id, photos, caption))
        result = []
        for _ in photos:
            self.next_message_id += 1
            result.append(self.next_message_id)
        return result


class TelegramSendTests(unittest.TestCase):
    def test_standard_footer_contains_access_contact_once(self) -> None:
        rendered = with_disclaimer("Проверка")

        self.assertTrue(rendered.endswith(ACCESS_NOTICE))
        self.assertEqual(rendered.count(ACCESS_NOTICE), 1)
        self.assertEqual(with_disclaimer(rendered), rendered)

    def test_api_builds_four_photo_media_group(self) -> None:
        api = object.__new__(TelegramAPI)
        captured = {}

        def fake_post(method, **kwargs):
            captured.update(method=method, **kwargs)
            return {
                "ok": True,
                "result": [{"message_id": index} for index in range(1, 5)],
            }

        api._post = fake_post
        photos = [
            ("frame-1-annotated.jpg", b"a1"),
            ("frame-1-raw.jpg", b"r1"),
            ("frame-2-annotated.jpg", b"a2"),
            ("frame-2-raw.jpg", b"r2"),
        ]
        api.send_media_group(101, photos, "confirmed")

        media = json.loads(captured["data"]["media"])
        self.assertEqual(captured["method"], "sendMediaGroup")
        self.assertEqual(len(media), 4)
        self.assertTrue(media[0]["caption"].startswith("confirmed"))
        self.assertTrue(media[0]["caption"].endswith(ACCESS_NOTICE))
        self.assertTrue(all("caption" not in item for item in media[1:]))
        self.assertEqual(list(captured["files"]), ["photo0", "photo1", "photo2", "photo3"])

    def test_event_sends_annotated_and_raw_photo_to_each_recipient(self) -> None:
        api = _API()
        service = object.__new__(TelegramService)
        service.store = _Store()
        service._send_api = api
        service._send_lock = threading.Lock()

        recipients = service.send_photos(b"annotated", b"raw", "event caption")

        self.assertEqual(recipients, 2)
        self.assertEqual(len(api.calls), 2)
        expected_photos = [
            ("frame-1-annotated.jpg", b"annotated"),
            ("frame-1-raw.jpg", b"raw"),
        ]
        self.assertEqual(api.calls[0], ("group", 101, expected_photos, "event caption"))
        self.assertEqual(api.calls[1], ("group", 202, expected_photos, "event caption"))

    def test_two_confirming_frames_send_four_photos_in_one_album(self) -> None:
        api = _API()
        service = object.__new__(TelegramService)
        service.store = _Store()
        service._send_api = api
        service._send_lock = threading.Lock()

        recipients = service.send_frame_pairs(
            ((b"annotated-1", b"raw-1"), (b"annotated-2", b"raw-2")),
            "confirmed",
        )

        self.assertEqual(recipients, 2)
        first_album = api.calls[0]
        self.assertEqual(first_album[0:2], ("group", 101))
        self.assertEqual(
            first_album[2],
            [
                ("frame-1-annotated.jpg", b"annotated-1"),
                ("frame-1-raw.jpg", b"raw-1"),
                ("frame-2-annotated.jpg", b"annotated-2"),
                ("frame-2-raw.jpg", b"raw-2"),
            ],
        )
        self.assertEqual(first_album[3], "confirmed")

    def test_legacy_single_photo_method_still_sends_one_photo(self) -> None:
        api = _API()
        service = object.__new__(TelegramService)
        service.store = _Store()
        service._send_api = api
        service._send_lock = threading.Lock()

        self.assertEqual(service.send_photo(b"annotated", "event caption"), 2)
        self.assertEqual(len(api.calls), 2)
        self.assertTrue(all(call[0] == "photo" and call[4] == "tanker-annotated.jpg" for call in api.calls))


if __name__ == "__main__":
    unittest.main()
