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
             "--remove-label", "Label_source"], None, 10, mutation=True, folder_move=True)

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
        adapter._gmail_native_ids = Mock(return_value=(["a"], "provider-next"))
        adapter._gmail_native_summary = Mock(return_value={"adapter_id": "a"})
        result = adapter.call("list", {"folder": "Label_7", "limit": 2, "cursor": "provider-current"}, 10)
        self.assertEqual(result, {"messages": [{"adapter_id": "a"}], "next_cursor": "provider-next"})
        adapter._gmail_native_ids.assert_called_once_with("Label_7", 2, "provider-current", 10)
        # Full final page must not synthesize continuation.
        adapter._gmail_native_ids = Mock(return_value=(["a", "b"], None))
        adapter._gmail_native_summary = Mock(side_effect=lambda identifier, deadline: {"adapter_id": identifier})
        self.assertIsNone(adapter.call("list", {"folder": "Label_7", "limit": 2}, 10)["next_cursor"])
        adapter._gmail_native_ids.assert_called_once_with("Label_7", 2, None, 10)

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
        def applied_response_lost(args, data, deadline, *, mutation=False, folder_move=False):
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


    def test_large_page_with_synthetic_process_overhead_shares_deadline(self):
        import threading
        import time
        from types import SimpleNamespace
        from pimcamp.himalaya import HimalayaOperationsAdapter, _remaining
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="work"))
        identifiers = [str(i) for i in range(100)]
        adapter._gmail_native_ids = Mock(return_value=(identifiers, None))
        lock = threading.Lock()
        active = peak = 0
        deadline = time.monotonic() + 10
        started = time.monotonic()
        def normalized_metadata(identifier, observed_deadline):
            nonlocal active, peak
            self.assertEqual(observed_deadline, deadline)
            _remaining(observed_deadline)
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.25)  # normalized process/credential/TLS overhead model
                _remaining(observed_deadline)
                return {"adapter_id": identifier}
            finally:
                with lock:
                    active -= 1
        adapter._gmail_native_summary = normalized_metadata
        result = adapter.call("list", {"folder": "Label_7", "limit": 100}, deadline)
        self.assertEqual([item["adapter_id"] for item in result["messages"]], identifiers)
        self.assertIsNone(result["next_cursor"])
        self.assertGreater(peak, 1)
        self.assertLessEqual(peak, 4)
        self.assertLess(time.monotonic() - started, 10)

    def test_expired_folder_move_deadline_is_known_not_submitted_with_zero_launches(self):
        import time
        from types import SimpleNamespace
        from unittest.mock import patch
        from pimcamp.errors import NotSubmittedError
        from pimcamp.himalaya import HimalayaOperationsAdapter
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="work"))
        adapter._base_command = Mock(return_value=["not-executed"])
        adapter._native_message_labels = Mock(return_value={"A"})
        with patch("pimcamp.himalaya.subprocess.Popen") as spawn:
            with self.assertRaises(NotSubmittedError):
                adapter.call("move", {"adapter_id": "stable-id", "source_folder": "A",
                                     "destination_folder": "B"}, time.monotonic() - 1, mutation=True)
            spawn.assert_not_called()
            # Dovecot raw MOVE uses the same pre-launch classification.
            with self.assertRaises(NotSubmittedError):
                adapter._run_json(["imap", "raw"], b"commands", time.monotonic() - 1,
                                  mutation=True, folder_move=True)
            spawn.assert_not_called()
            # Other mutation preflight behavior is unchanged.
            with self.assertRaises(PimcampError) as caught:
                adapter._run_json(["smtp", "send"], None, time.monotonic() - 1, mutation=True)
            self.assertNotIsInstance(caught.exception, NotSubmittedError)
            self.assertEqual(caught.exception.code, "outcome_unknown")

    def test_native_token_round_trips_through_folder_scoped_public_cursor(self):
        import json
        from unittest.mock import patch
        from pimcamp.config import load
        from pimcamp.himalaya import HimalayaOperationsAdapter
        from pimcamp.mail_service import AccountMailService
        from pimcamp.state import State
        fixture = test_mail_v2.MailV2Case("runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.write_config(capability="native")
        raw = json.loads(fixture.config_path.read_text())
        account = raw["mail_accounts"]["account-a"]
        account["operations_adapter"] = {
            "kind": "himalaya", "executable": "/not-installed/himalaya", "backend": "gmail",
            "account": "fixture-account", "config_paths": [], "inbox": "work", "junk_mailbox": None,
            "from": {"name": None, "address": account["address"]}}
        fixture.config_path.write_text(json.dumps(raw))
        state = State(fixture.state_path)
        self.addCleanup(state.close)
        service = AccountMailService(load(fixture.config_path), state, "fixture-agent", {"account-a"})
        summary = {"adapter_id": "native", "from": [], "subject": "Subject",
                   "received_at": None, "unread": True}
        with patch.object(HimalayaOperationsAdapter, "_gmail_native_ids",
                          side_effect=[(["native"], "opaque-provider-token"), (["native"], None)]) as ids, \
                patch.object(HimalayaOperationsAdapter, "_gmail_native_summary", return_value=summary), \
                patch("pimcamp.himalaya.subprocess.Popen", side_effect=AssertionError("No real tool")):
            first = service.list_account({"account_id": "account-a", "folder": "Label_7", "limit": 2})
            self.assertIsNotNone(first["next_cursor"])
            self.assertNotEqual(first["next_cursor"], "opaque-provider-token")
            with self.assertRaises(PimcampError):
                service.list_account({"account_id": "account-a", "folder": "Label_8", "limit": 2,
                                      "cursor": first["next_cursor"]})
            self.assertEqual(ids.call_count, 1)
            second = service.list_account({"account_id": "account-a", "folder": "Label_7", "limit": 2,
                                           "cursor": first["next_cursor"]})
            self.assertIsNone(second["next_cursor"])
            self.assertEqual(ids.call_args.args[:3], ("Label_7", 2, "opaque-provider-token"))

    def test_launched_folder_move_timeout_remains_unknown(self):
        import subprocess
        import time
        from types import SimpleNamespace
        from unittest.mock import patch
        from pimcamp.errors import NotSubmittedError
        from pimcamp.himalaya import HimalayaOperationsAdapter
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="work"))
        adapter._base_command = Mock(return_value=["not-executed"])
        process = Mock()
        process.communicate.side_effect = subprocess.TimeoutExpired("model", 1)
        with patch("pimcamp.himalaya.subprocess.Popen", return_value=process) as spawn, \
                patch("pimcamp.himalaya._kill"):
            with self.assertRaises(PimcampError) as caught:
                adapter._run_json(["gmail", "messages", "modify", "id"], None, time.monotonic() + 1,
                                  mutation=True, folder_move=True)
            self.assertEqual(caught.exception.code, "outcome_unknown")
            self.assertNotIsInstance(caught.exception, NotSubmittedError)
            spawn.assert_called_once()
