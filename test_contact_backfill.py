import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from contact_backfill import repair_contacts


class BackfillTests(unittest.TestCase):
    def test_only_add_missing_and_verify(self):
        with tempfile.TemporaryDirectory() as path:
            marker = str(Path(path) / "done.json")
            active = {"existing@example.com", "missing@example.com"}
            remote = {"existing@example.com", "unrelated@example.com"}
            api = Mock()
            api.list_emails.side_effect = lambda: remote.copy()
            api.exists.side_effect = lambda email: email in remote
            api.create.side_effect = remote.add
            result = repair_contacts(api, lambda: active.copy(), marker, lambda x: None)
            self.assertEqual(result["created"], 1)
            self.assertEqual(result["remaining"], 0)
            api.create.assert_called_once_with("missing@example.com")
            self.assertTrue(Path(marker).exists())
            self.assertIsNone(repair_contacts(api, lambda: active.copy(), marker))
            api.create.assert_called_once()

    def test_no_success_marker_when_missing_remains(self):
        with tempfile.TemporaryDirectory() as path:
            marker = str(Path(path) / "done.json")
            api = Mock()
            api.list_emails.return_value = set()
            api.exists.return_value = False
            result = repair_contacts(api, lambda: {"not-created@example.com"}, marker, lambda x: None)
            self.assertEqual(result["remaining"], 1)
            self.assertEqual(result["created"], 0)
            self.assertFalse(Path(marker).exists())

    def test_existing_contact_is_not_changed_even_if_created_after_list(self):
        with tempfile.TemporaryDirectory() as path:
            marker = str(Path(path) / "done.json")
            api = Mock()
            api.list_emails.side_effect = [set(), {"raced@example.com"}]
            api.exists.return_value = True
            result = repair_contacts(api, lambda: {"raced@example.com"}, marker, lambda x: None)
            api.create.assert_not_called()
            self.assertEqual(result["remaining"], 0)


if __name__ == "__main__":
    unittest.main()
