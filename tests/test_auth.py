import unittest

from tanker_watch.auth import hash_access_code, normalize_access_code, verify_access_code


class AccessCodeTests(unittest.TestCase):
    def test_code_verification_is_normalized(self) -> None:
        encoded = hash_access_code("ABCD-EFGH-JKLM", salt=b"0123456789abcdef", iterations=100_000)
        self.assertTrue(verify_access_code("abcd efgh jklm", encoded))
        self.assertFalse(verify_access_code("ABCD-EFGH-JKLN", encoded))

    def test_normalization_removes_separators(self) -> None:
        self.assertEqual(normalize_access_code(" abcd-efgh \n"), "ABCDEFGH")


if __name__ == "__main__":
    unittest.main()
