"""Normalized private-port checks; no invented lower-adapter captures."""
import unittest
from unittest.mock import Mock

from tests import test_mail_v2  # establishes the repository source import path

from pimcamp.dovecot import DovecotIdentity, _handle
from pimcamp.errors import PimcampError


class SubfolderMoveCase(unittest.TestCase):
    def test_stale_uid_moves_by_guid_in_current_folder_and_retry_is_noop(self):
        port = DovecotIdentity(Mock(side_effect=AssertionError("No real mail")))
        current = _handle("Projects/Nested", "99", "guid")
        destination = _handle("Archive/Nested", "7", "guid")
        port.resolve = Mock(side_effect=[
            {"matches": [{"adapter_id": current}]},
            {"matches": [{"adapter_id": destination}]},
            {"matches": [{"adapter_id": destination}]},
        ])
        port._command_groups = Mock(return_value=[])
        old = _handle("INBOX", "1", "guid")
        self.assertEqual(port.move(old, "Archive/Nested", 10), {"status": "moved"})
        port._command_groups.assert_called_once_with([
            'SELECT "Projects/Nested"',
            'UID SEARCH RETURN (SAVE) X-GUID "guid"',
            'UID MOVE $ "Archive/Nested"',
        ], 10, mutation=True)
        self.assertEqual(port.move(old, "Archive/Nested", 10), {"status": "moved"})
        self.assertEqual(port._command_groups.call_count, 1)

    def test_copied_identity_does_not_mutate(self):
        port = DovecotIdentity(Mock(side_effect=AssertionError("No real mail")))
        port.resolve = Mock(return_value={"matches": [
            {"adapter_id": _handle("INBOX", "1", "guid")},
            {"adapter_id": _handle("Copy", "2", "guid")},
        ]})
        port._command_groups = Mock()
        with self.assertRaises(PimcampError):
            port.move(_handle("INBOX", "1", "guid"), "Archive", 10)
        port._command_groups.assert_not_called()

    def test_gmail_move_changes_only_source_and_destination_labels(self):
        from types import SimpleNamespace
        from pimcamp.himalaya import HimalayaOperationsAdapter
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="INBOX"))
        adapter._native_message_id = Mock(return_value="native-id")
        # Stop at the lower process boundary; this is not a made-up CLI response.
        adapter._run_json = Mock(side_effect=PimcampError("outcome_unknown", "not executed"))
        with self.assertRaises(PimcampError):
            adapter.call("move", {"adapter_id": "native-id", "source_folder": "Label_source",
                                 "destination_folder": "Label_nested"}, 10, mutation=True)
        adapter._run_json.assert_called_once_with(
            ["gmail", "messages", "modify", "native-id", "--add-label", "Label_nested",
             "--remove-label", "Label_source"], None, 10, mutation=True)

    def test_gmail_default_name_resolves_to_id_explicit_selector_is_preserved(self):
        from types import SimpleNamespace
        from pimcamp.himalaya import HimalayaOperationsAdapter
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="Projects/Nested"))
        adapter._list_folders = Mock(return_value={"folders": [
            {"folder": "Label_7", "name": "Projects/Nested"}]})
        self.assertEqual(adapter._folder({}, 10), "Label_7")
        self.assertEqual(adapter._folder({"folder": "Label_8"}, 10), "Label_8")
        adapter._list_folders.assert_called_once()

    def test_gmail_move_resolves_the_default_name_in_an_existing_source_reference(self):
        from types import SimpleNamespace
        from pimcamp.himalaya import HimalayaOperationsAdapter

        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="Projects/Current"))
        adapter._list_folders = Mock(return_value={"folders": [
            {"folder": "Label_7", "name": "Projects/Current"},
        ]})
        adapter._native_message_id = Mock(return_value="native-id")
        adapter._run_json = Mock(side_effect=PimcampError("outcome_unknown", "not executed"))
        with self.assertRaises(PimcampError):
            adapter.call("move", {
                "adapter_id": "native-id",
                "source_folder": "Projects/Current",
                "destination_folder": "Label_8",
            }, 10, mutation=True)
        adapter._run_json.assert_called_once_with(
            ["gmail", "messages", "modify", "native-id", "--add-label", "Label_8",
             "--remove-label", "Label_7"], None, 10, mutation=True,
        )
