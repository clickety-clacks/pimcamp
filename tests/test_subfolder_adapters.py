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
        self.assertEqual(port.move(old, "Projects/Nested", "Archive/Nested", 10), {"status": "moved"})
        port._command_groups.assert_called_once_with([
            'SELECT "Projects/Nested"',
            'UID SEARCH RETURN (SAVE) UID 99 X-GUID "guid"',
            'UID MOVE $ "Archive/Nested"',
        ], 10, mutation=True)
        self.assertEqual(port.move(old, "Projects/Nested", "Archive/Nested", 10), {"status": "moved"})
        self.assertEqual(port._command_groups.call_count, 1)

    def test_copied_identity_does_not_mutate(self):
        port = DovecotIdentity(Mock(side_effect=AssertionError("No real mail")))
        port.resolve = Mock(return_value={"matches": [
            {"adapter_id": _handle("INBOX", "1", "guid")},
            {"adapter_id": _handle("Copy", "2", "guid")},
        ]})
        port._command_groups = Mock()
        with self.assertRaises(PimcampError):
            port.move(_handle("INBOX", "1", "guid"), "INBOX", "Archive", 10)
        port._command_groups.assert_not_called()

    def test_gmail_move_changes_only_source_and_destination_labels(self):
        from types import SimpleNamespace
        from pimcamp.himalaya import HimalayaOperationsAdapter
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="INBOX"))
        adapter._native_message_labels = Mock(return_value={"Label_source", "UNREAD", "Label_other"})
        # Stop at the lower process boundary; this is not a made-up CLI response.
        adapter._run_json = Mock(side_effect=PimcampError("outcome_unknown", "not executed"))
        with self.assertRaises(PimcampError):
            adapter.call("move", {"adapter_id": "native-id", "source_folder": "Label_source",
                                 "destination_folder": "Label_nested"}, 10, mutation=True)
        adapter._run_json.assert_called_once_with(
            ["gmail", "messages", "modify", "native-id", "--add-label", "Label_nested",
             "--remove-label", "Label_source"], None, 10, mutation=True)

    def test_gmail_default_name_is_forwarded_and_explicit_selector_is_preserved(self):
        from types import SimpleNamespace
        from pimcamp.himalaya import HimalayaOperationsAdapter
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="Projects/Nested"))
        adapter._list_folders = Mock(return_value={"folders": [
            {"folder": "Label_7", "name": "Projects/Nested"}]})
        self.assertEqual(adapter._folder({}, 10), "Projects/Nested")
        self.assertEqual(adapter._folder({"folder": "Label_8"}, 10), "Label_8")
        adapter._list_folders.assert_not_called()

    def test_dovecot_wrong_source_does_not_mutate(self):
        port = DovecotIdentity(Mock(side_effect=AssertionError("No real mail")))
        port.resolve = Mock(return_value={"matches": [
            {"adapter_id": _handle("Elsewhere", "99", "guid")}]})
        port._command_groups = Mock()
        with self.assertRaises(PimcampError) as caught:
            port.move(_handle("INBOX", "1", "guid"), "INBOX", "Archive", 10)
        self.assertEqual(caught.exception.code, "conflict")
        port._command_groups.assert_not_called()

    def test_gmail_retry_and_missing_source_never_modify(self):
        from types import SimpleNamespace
        from pimcamp.himalaya import HimalayaOperationsAdapter
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="INBOX"))
        adapter._native_message_labels = Mock(return_value={"Label_destination", "UNREAD"})
        adapter._run_json = Mock(side_effect=AssertionError("No lower mutation"))
        payload = {"adapter_id": "native-id", "source_folder": "Label_source",
                   "destination_folder": "Label_destination"}
        self.assertEqual(adapter.call("move", payload, 10, mutation=True), {"status": "moved"})
        adapter._native_message_labels.return_value = {"UNREAD", "Label_elsewhere"}
        with self.assertRaises(PimcampError) as caught:
            adapter.call("move", payload, 10, mutation=True)
        self.assertEqual(caught.exception.code, "conflict")
        adapter._run_json.assert_not_called()

    def test_explicit_gmail_source_is_not_reinterpreted_as_default_name(self):
        from types import SimpleNamespace
        from pimcamp.himalaya import HimalayaOperationsAdapter
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="Label_source"))
        adapter._native_message_labels = Mock(return_value={"Label_source"})
        adapter._list_folders = Mock(side_effect=AssertionError("Explicit selector must stay opaque"))
        adapter._run_json = Mock(side_effect=PimcampError("outcome_unknown", "not executed"))
        with self.assertRaises(PimcampError):
            adapter.call("move", {"adapter_id": "native-id", "source_folder": "Label_source",
                                 "destination_folder": "Label_destination"}, 10, mutation=True)
        self.assertEqual(adapter._run_json.call_args.args[0][-1], "Label_source")

    def test_duplicate_guid_arriving_after_lookup_is_excluded_by_uid_intersection(self):
        import re
        port = DovecotIdentity(Mock(side_effect=AssertionError("No real mail")))
        port.resolve = Mock(side_effect=[
            {"matches": [{"adapter_id": _handle("INBOX", "99", "guid")}]},
            # Postverification still reports ambiguity, but only UID 99 moved.
            {"matches": [{"adapter_id": _handle("Archive", "7", "guid")},
                         {"adapter_id": _handle("INBOX", "100", "guid")}]},
        ])
        mailboxes = {"INBOX": {"99": "guid"}, "Archive": {}}
        def normalized_command_model(commands, deadline, *, mutation=False):
            # A private protocol model, not a claimed server/CLI capture.
            mailboxes["INBOX"]["100"] = "guid"  # copy after preliminary lookup
            match = re.fullmatch(r'UID SEARCH RETURN \(SAVE\) UID ([0-9]+) X-GUID "guid"',
                                 commands[1])
            self.assertIsNotNone(match)
            saved = {uid for uid, guid in mailboxes["INBOX"].items()
                     if uid == match[1] and guid == "guid"}
            for uid in saved:
                mailboxes["Archive"][uid] = mailboxes["INBOX"].pop(uid)
            return []
        port._command_groups = normalized_command_model
        with self.assertRaises(PimcampError) as caught:
            port.move(_handle("INBOX", "1", "guid"), "INBOX", "Archive", 10)
        self.assertEqual(caught.exception.code, "outcome_unknown")
        self.assertEqual(mailboxes, {"INBOX": {"100": "guid"}, "Archive": {"99": "guid"}})

    def test_default_aliases_are_forwarded_verbatim_and_explicit_id_bypasses_shared_list(self):
        from types import SimpleNamespace
        from pimcamp.himalaya import HimalayaOperationsAdapter
        for alias in ("work", "WoRk", "Label_7"):
            adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox=alias))
            adapter._run_json = Mock(side_effect=PimcampError("backend_unavailable", "not executed"))
            with self.assertRaises(PimcampError):
                adapter.call("list", {"limit": 2}, 10)
            self.assertEqual(adapter._run_json.call_args.args[0],
                             ["envelope", "list", "--mailbox", alias, "--page", "1", "--page-size", "2"])
            adapter._run_json.reset_mock()
            adapter._gmail_native_ids = Mock(return_value=(["native-id"], None))
            summary = {"adapter_id": "native-id", "from": [], "subject": "Subject",
                       "received_at": None, "unread": True}
            adapter._gmail_native_summary = Mock(return_value=summary)
            result = adapter.call("list", {"limit": 2, "folder": "Label_7",
                                          "include_identity_evidence": True}, 10)
            adapter._gmail_native_ids.assert_called_once_with("Label_7", 2, None, 10)
            self.assertEqual(result["messages"][0]["subject"], "Subject")
            self.assertEqual(result["messages"][0]["identity_evidence"]["folder"], "Label_7")
            adapter._run_json.assert_not_called()

    def test_native_gmail_page_behavior_and_exhaustion(self):
        from types import SimpleNamespace
        from pimcamp.himalaya import HimalayaOperationsAdapter
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="work"))
        adapter._gmail_native_ids = Mock(side_effect=[(["a"], "opaque"), (["b"], "more")])
        adapter._gmail_native_summary = Mock(return_value={"adapter_id": "b"})
        result = adapter.call("list", {"folder": "Label_7", "limit": 1, "cursor": "page:2"}, 10)
        self.assertEqual(result, {"messages": [{"adapter_id": "b"}], "next_cursor": "page:3"})
        self.assertEqual(adapter._gmail_native_ids.call_args.args, ("Label_7", 1, "opaque", 10))
        adapter._gmail_native_ids = Mock(return_value=([], None))
        adapter._gmail_native_summary.reset_mock()
        self.assertEqual(adapter.call("list", {"folder": "Label_7", "limit": 1, "cursor": "page:2"}, 10),
                         {"messages": [], "next_cursor": None})
        adapter._gmail_native_summary.assert_not_called()

    def test_imap_display_encoding_keeps_wire_selectors(self):
        from pimcamp.dovecot import mailbox_display_name
        self.assertEqual(mailbox_display_name("R&-D"), "R&D")
        self.assertEqual(mailbox_display_name("Projects/&ZeVnLIqe-"), "Projects/日本語")
        self.assertEqual(mailbox_display_name("Projects/日本語"), "Projects/日本語")
        self.assertEqual(mailbox_display_name("R&-D", utf8=True), "R&-D")
        port = DovecotIdentity(Mock(side_effect=AssertionError("No real mail")))
        # Protocol grammar examples, not invented Himalaya JSON captures.
        port._commands = Mock(return_value=[
            [b"*", b"CAPABILITY", b"IMAP4rev1"],
            [b"*", b"LIST", [], b"/", b"Projects/&ZeVnLIqe-"],
            [b"*", b"LIST", [], b"/", b"R&-D"],
        ])
        self.assertEqual(port.folder_entries(10), [
            {"folder": "Projects/&ZeVnLIqe-", "name": "Projects/日本語"},
            {"folder": "R&-D", "name": "R&D"}])


    def test_explicit_native_id_is_sent_to_native_lower_list(self):
        from types import SimpleNamespace
        from pimcamp.himalaya import HimalayaOperationsAdapter
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="work"))
        adapter._run_json = Mock(side_effect=PimcampError("backend_unavailable", "not executed"))
        with self.assertRaises(PimcampError):
            adapter._gmail_native_ids("Label_7", 2, "opaque", 10)
        adapter._run_json.assert_called_once_with(
            ["gmail", "messages", "list", "--label", "Label_7", "--max-results", "2",
             "--page-token", "opaque"], None, 10)

    def test_gmail_round_trip_lost_response_retry_and_stale_third_folder(self):
        from types import SimpleNamespace
        from pimcamp.himalaya import HimalayaOperationsAdapter
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="work"))
        labels = {"A", "UNREAD", "Other"}
        adapter._native_message_labels = Mock(side_effect=lambda key, deadline: set(labels))
        def applied_response_lost(args, data, deadline, *, mutation=False):
            self.assertTrue(mutation)
            labels.add(args[args.index("--add-label") + 1])
            labels.discard(args[args.index("--remove-label") + 1])
            raise PimcampError("outcome_unknown", "Model applied change then lost response")
        adapter._run_json = Mock(side_effect=applied_response_lost)
        payload = {"adapter_id": "stable-native-id", "source_folder": "A", "destination_folder": "B"}
        with self.assertRaises(PimcampError):
            adapter.call("move", payload, 10, mutation=True)
        self.assertEqual(labels, {"B", "UNREAD", "Other"})
        self.assertEqual(adapter.call("move", payload, 10, mutation=True), {"status": "moved"})
        with self.assertRaises(PimcampError) as caught:
            adapter.call("move", {**payload, "destination_folder": "C"}, 10, mutation=True)
        self.assertEqual(caught.exception.code, "conflict")
        self.assertEqual(adapter._run_json.call_count, 1)
        with self.assertRaises(PimcampError):
            adapter.call("move", {**payload, "source_folder": "B", "destination_folder": "A"}, 10,
                         mutation=True)
        self.assertEqual(labels, {"A", "UNREAD", "Other"})
        self.assertEqual(adapter.call("move", {**payload, "source_folder": "B", "destination_folder": "A"},
                                      10, mutation=True), {"status": "moved"})
        self.assertEqual(adapter._run_json.call_count, 2)
