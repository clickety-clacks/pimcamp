"""End-to-end offline tests for pimcamp.v2 search_account across adapters.

Uses deterministic private-port models and command adapters without network
access, live accounts, or fabricated lower-tool captures.
"""

import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tests import test_mail_v2 as fixtures
from pimcamp.config import load
from pimcamp.dovecot import DovecotIdentity, NAMESPACE, _imap_search_query
from pimcamp.errors import PimcampError
from pimcamp.himalaya import (
    HimalayaOperationsAdapter,
    _gmail_native_folder,
    _gmail_search_query,
    _himalaya_search_query,
)
from pimcamp.mail_service import AccountMailService
from pimcamp.state import State


def _fixture_message(
    adapter_id: str,
    *,
    key: str,
    folder: str,
    subject: str,
    received_at: str,
    sender: str = "billing@example.test",
    recipient: str = "owner@example.test",
    body: str = "Body text",
    unread: bool = True,
) -> dict[str, object]:
    item = fixtures.message(adapter_id, key=key)
    item["from"] = [{"name": "Sender", "address": sender}]
    item["to"] = [{"name": None, "address": recipient}]
    item["subject"] = subject
    item["received_at"] = received_at
    item["sent_at"] = received_at
    item["unread"] = unread
    item["body_parts"] = [{"media_type": "text/plain", "content_utf8": body}]
    item["identity_evidence"] = {
        "namespace": "fixture/account-message",
        "key": key,
        "continuity": "native",
        "backend": "fixture",
        "folder": folder,
        "generation": None,
    }
    return item


class SearchAccountCLIEndToEndCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.MailV2Case("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.account_ids = ["account-a", "account-b"]
        self.fixture.write_config(
            capability="native",
            additional_grants=("search_account", "list_folders", "read_account", "move_account"),
        )
        self.folders = [
            {"folder": "INBOX", "name": "INBOX"},
            {"folder": "Receipts", "name": "Receipts"},
            {"folder": "Archive/2026", "name": "Archive/2026"},
        ]
        self.messages = [
            _fixture_message(
                "m-1",
                key="guid-1",
                folder="INBOX",
                subject="Quarterly invoice #101",
                received_at="2026-03-15T10:00:00Z",
                sender="finance@vendor.test",
                body="Please review invoice 101 for Q1.",
                unread=True,
            ),
            _fixture_message(
                "m-2",
                key="guid-2",
                folder="Receipts",
                subject="Annual invoice #202",
                received_at="2026-06-20T14:30:00Z",
                sender="billing@vendor.test",
                body="Paid receipt for invoice 202.",
                unread=False,
            ),
            _fixture_message(
                "m-3",
                key="guid-3",
                folder="Archive/2026",
                subject="Old invoice #050",
                received_at="2026-01-05T08:00:00Z",
                sender="finance@vendor.test",
                body="Archived invoice 050.",
                unread=True,
            ),
            _fixture_message(
                "m-4",
                key="guid-4",
                folder="INBOX",
                subject="Team lunch plans",
                received_at="2026-07-01T12:00:00Z",
                sender="colleague@example.test",
                body="Meet at noon.",
                unread=True,
            ),
        ]
        self.fixture.adapter_state.write_text(
            json.dumps({"folders": self.folders, "messages": self.messages})
        )

    def test_all_folder_and_single_folder_search_with_pagination_and_sorting(self) -> None:
        # All-folder search (folder omitted) sorted newest-first, paginated 2 per page.
        page1 = self.fixture.invoke(
            "search_account",
            {"account_id": "account-a", "query": "invoice", "limit": 2},
        )
        self.assertEqual("pimcamp.v2", page1["contract_version"])
        res1 = page1["result"]
        self.assertEqual("account-a", res1["account_id"])
        self.assertEqual(
            [("Receipts", "Annual invoice #202"), ("INBOX", "Quarterly invoice #101")],
            [(m["folder"], m["subject"]) for m in res1["messages"]],
        )
        self.assertIsNotNone(res1["next_cursor"])

        page2 = self.fixture.invoke(
            "search_account",
            {
                "account_id": "account-a",
                "query": "invoice",
                "limit": 2,
                "cursor": res1["next_cursor"],
            },
        )
        res2 = page2["result"]
        self.assertEqual(
            [("Archive/2026", "Old invoice #050")],
            [(m["folder"], m["subject"]) for m in res2["messages"]],
        )
        self.assertIsNone(res2["next_cursor"])

        # Same search sorted oldest-first (date_asc).
        asc = self.fixture.invoke(
            "search_account",
            {"account_id": "account-a", "query": "invoice", "sort": "date_asc", "limit": 10},
        )["result"]
        self.assertEqual(
            ["Old invoice #050", "Quarterly invoice #101", "Annual invoice #202"],
            [m["subject"] for m in asc["messages"]],
        )

        # Single-folder search restricts strictly to the selected folder.
        inbox_only = self.fixture.invoke(
            "search_account",
            {"account_id": "account-a", "folder": "INBOX", "query": "invoice", "limit": 10},
        )["result"]
        self.assertEqual(
            [("INBOX", "Quarterly invoice #101")],
            [(m["folder"], m["subject"]) for m in inbox_only["messages"]],
        )

    def test_structured_filters_and_cursor_scoping(self) -> None:
        filtered = self.fixture.invoke(
            "search_account",
            {
                "account_id": "account-a",
                "from": "finance@vendor.test",
                "after": "2026-02-01",
                "before": "2026-06-01",
                "unread": True,
                "limit": 10,
            },
        )["result"]
        self.assertEqual(["Quarterly invoice #101"], [m["subject"] for m in filtered["messages"]])

        # Cursor from one search cannot be reused with changed filter, folder, or sort.
        page1 = self.fixture.invoke(
            "search_account",
            {"account_id": "account-a", "query": "invoice", "limit": 1},
        )["result"]
        cursor = page1["next_cursor"]
        self.assertIsNotNone(cursor)
        for mutated in (
            {"account_id": "account-a", "query": "lunch", "limit": 1, "cursor": cursor},
            {"account_id": "account-a", "query": "invoice", "folder": "INBOX", "limit": 1, "cursor": cursor},
            {"account_id": "account-a", "query": "invoice", "sort": "date_asc", "limit": 1, "cursor": cursor},
            {"account_id": "account-b", "query": "invoice", "limit": 1, "cursor": cursor},
        ):
            response = self.fixture.invoke("search_account", mutated)
            self.assertEqual("invalid_request", response["code"], mutated)

    def test_search_to_read_link_move_and_seen_state_preservation(self) -> None:
        found = self.fixture.invoke(
            "search_account",
            {"account_id": "account-a", "subject": "Quarterly invoice", "limit": 10},
        )["result"]
        self.assertEqual(1, len(found["messages"]))
        hit = found["messages"][0]
        self.assertEqual("INBOX", hit["folder"])
        self.assertTrue(hit["unread"])
        source_ref = hit["source_ref"]

        # Read via returned source_ref.
        read = self.fixture.invoke(
            "read_account",
            {"account_id": "account-a", "source_ref": source_ref},
        )["result"]
        self.assertEqual("account-a", read["account_id"])
        self.assertEqual("Quarterly invoice #101", read["message"]["subject"])

        # Seen state remains unchanged after search and read.
        recheck = self.fixture.invoke(
            "search_account",
            {"account_id": "account-a", "subject": "Quarterly invoice", "limit": 10},
        )["result"]
        self.assertTrue(recheck["messages"][0]["unread"])

        # Issue private viewer link from search source_ref.
        linked = self.fixture.invoke(
            "issue_link",
            {"account_id": "account-a", "source_ref": source_ref},
        )["result"]
        self.assertEqual("linked", linked["status"])
        self.assertEqual("account-a", linked["account_id"])
        locator = linked["locator"]

        # Move message using source_ref and returned folder selector.
        moved = self.fixture.invoke(
            "move_account",
            {
                "account_id": "account-a",
                "source_ref": source_ref,
                "source_folder": hit["folder"],
                "destination_folder": "Archive/2026",
            },
        )["result"]
        self.assertEqual({"account_id": "account-a", "status": "moved"}, moved)

        # Same source_ref and locator still resolve after move!
        read_after_move = self.fixture.invoke(
            "read_account",
            {"account_id": "account-a", "source_ref": source_ref},
        )["result"]
        self.assertEqual("Quarterly invoice #101", read_after_move["message"]["subject"])

        app = self.fixture.app()
        cookie, _ = self.fixture.establish_session(app)
        viewer = app.handle(
            "GET",
            f"/mail/api/v2/messages/{locator}",
            self.fixture.authenticated_headers(cookie),
        )
        self.assertEqual(200, viewer.status)
        self.assertEqual("Quarterly invoice #101", json.loads(viewer.body)["source"]["subject"])

        # Searching the destination folder now finds the moved message.
        in_archive = self.fixture.invoke(
            "search_account",
            {"account_id": "account-a", "folder": "Archive/2026", "subject": "Quarterly invoice", "limit": 10},
            # The search after a move can exceed the default test budget on slow shared guests.
            timeout=30,
        )["result"]
        self.assertEqual(1, len(in_archive["messages"]))
        self.assertEqual("Archive/2026", in_archive["messages"][0]["folder"])

    def test_authorization_validation_and_private_error_containment(self) -> None:
        # Validation errors.
        for bad_input in (
            {"account_id": "account-a", "limit": 0},
            {"account_id": "account-a", "limit": 101},
            {"account_id": "account-a", "limit": True},
            {"account_id": "account-a", "limit": 10, "after": "2026/01/01"},
            {"account_id": "account-a", "limit": 10, "after": "2026-W01-1"},
            {"account_id": "account-a", "limit": 10, "before": "not-a-date"},
            {"account_id": "account-a", "limit": 10, "sort": "subject_asc"},
            {"account_id": "account-a", "limit": 10, "unread": "yes"},
            {"account_id": "account-a", "limit": 10, "query": "bad\nline"},
            {"account_id": "account-a", "limit": 10, "unknown_field": "x"},
        ):
            response = self.fixture.invoke("search_account", bad_input)
            self.assertEqual("invalid_request", response["code"], bad_input)

        # Missing grant denies before adapter I/O.
        self.fixture.write_config(capability="native")
        self.fixture.calls.write_text("")
        denied = self.fixture.invoke("search_account", {"account_id": "account-a", "limit": 10})
        self.assertEqual("permission_denied", denied["code"])
        self.assertEqual([], self.fixture.calls_for("search"))

        # Private adapter violation must not leak sentinel.
        self.fixture.write_config(capability="native", additional_grants=("search_account",))
        sentinel = "PRIVATE-ADAPTER-SECRET-SENTINEL"
        self.fixture.adapter_state.write_text(
            json.dumps({
                "folders": self.folders,
                "messages": self.messages,
                "behavior": {"search": "private_violation"},
                "private_operations_sentinel": sentinel,
            })
        )
        failed = self.fixture.invoke("search_account", {"account_id": "account-a", "limit": 10})
        self.assertIn("code", failed)
        self.assertNotIn(sentinel, json.dumps(failed))


class GmailSearchAdapterCase(unittest.TestCase):
    def test_gmail_query_and_folder_selection(self) -> None:
        query = _gmail_search_query({
            "query": "quarterly report",
            "from": "Alice Smith",
            "to": "team@example.test",
            "subject": "Q1 Summary",
            "body": "exact phrase",
            "after": "2026-01-01",
            "before": "2026-04-01",
            "unread": True,
        })
        self.assertEqual(
            'quarterly report from:"Alice Smith" to:team@example.test '
            'subject:"Q1 Summary" "exact phrase" after:2026/01/01 before:2026/04/01 is:unread',
            query,
        )
        # Single-token body filters are always quoted so operators/hyphens stay literal.
        self.assertEqual('"-foo"', _gmail_search_query({"body": "-foo"}))
        self.assertEqual('"from:alice"', _gmail_search_query({"body": "from:alice"}))
        self.assertEqual("INBOX", _gmail_native_folder(["UNREAD", "INBOX", "Label_1"], None))
        self.assertEqual("Label_1", _gmail_native_folder(["UNREAD", "STARRED", "Label_1"], None))
        self.assertEqual("Label_7", _gmail_native_folder(["UNREAD", "INBOX"], "Label_7"))
        self.assertEqual("ALL", _gmail_native_folder(["UNREAD", "STARRED"], None))
        self.assertEqual("ALL", _gmail_native_folder([], None))

    def test_gmail_native_search_single_all_folder_and_date_asc_pagination(self) -> None:
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend="gmail", inbox="INBOX"))
        # Verify CLI arguments for single-folder SPAM search and leading-hyphen query.
        adapter._run_json = Mock(side_effect=PimcampError("backend_unavailable", "stop at boundary"))
        with self.assertRaises(PimcampError):
            adapter._gmail_native_search_ids("SPAM", "-newsletter from:test@example.test", 10, "tok-1", 10)
        adapter._run_json.assert_called_once_with(
            [
                "gmail", "messages", "list", "--max-results=10",
                "--query=-newsletter from:test@example.test",
                "--label=SPAM", "--include-spam-trash", "--page-token=tok-1",
            ],
            None,
            10,
        )
        adapter._run_json.reset_mock()
        with self.assertRaises(PimcampError):
            adapter._gmail_native_search_ids(None, "invoice", 20, None, 10)
        adapter._run_json.assert_called_once_with(
            ["gmail", "messages", "list", "--max-results=20", "--query=invoice"],
            None,
            10,
        )

        # All-folder date_desc with native pagination and identity evidence.
        adapter._gmail_native_search_ids = Mock(return_value=(["gm-2", "gm-1"], "next-tok"))
        summaries = {
            "gm-2": {
                "adapter_id": "gm-2",
                "folder": "Label_Receipts",
                "from": [{"name": None, "address": "a@example.test"}],
                "subject": "Newer",
                "received_at": "2026-06-01T00:00:00Z",
                "unread": True,
            },
            "gm-1": {
                "adapter_id": "gm-1",
                "folder": "INBOX",
                "from": [{"name": None, "address": "b@example.test"}],
                "subject": "Older",
                "received_at": "2026-01-01T00:00:00Z",
                "unread": False,
            },
        }
        adapter._gmail_native_summary = Mock(
            side_effect=lambda mid, deadline, include_folder=False, requested_folder=None: summaries[mid]
        )
        res = adapter.call(
            "search",
            {"query": "invoice", "limit": 2, "sort": "date_desc", "include_identity_evidence": True},
            10,
        )
        self.assertEqual("next-tok", res["next_cursor"])
        self.assertEqual(["gm-2", "gm-1"], [m["adapter_id"] for m in res["messages"]])
        self.assertEqual("gmail-message-v1", res["messages"][0]["identity_evidence"]["namespace"])
        self.assertEqual("Label_Receipts", res["messages"][0]["identity_evidence"]["folder"])

        # date_asc reverses all matching IDs across pages and paginates with page:<n>.
        adapter._gmail_native_search_ids = Mock(
            side_effect=[(["gm-2"], "tok-p2"), (["gm-1"], None)]
        )
        asc_p1 = adapter.call(
            "search",
            {"query": "invoice", "limit": 1, "sort": "date_asc", "include_identity_evidence": True},
            10,
        )
        self.assertEqual(["gm-1"], [m["adapter_id"] for m in asc_p1["messages"]])
        self.assertEqual("page:2", asc_p1["next_cursor"])


class DovecotSearchEndToEndCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.MailV2Case("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.account_ids = ["dovecot-a"]
        self.fixture.write_config(
            capability="native",
            additional_grants=("search_account", "list_folders", "read_account", "move_account"),
        )
        self.config = json.loads(self.fixture.config_path.read_text())
        account = self.config["mail_accounts"]["dovecot-a"]
        account["operations_adapter"] = {
            "kind": "himalaya",
            "executable": "/not-installed/himalaya",
            "backend": "dovecot",
            "account": "dovecot-a",
            "config_paths": ["/fixture/config.toml"],
            "inbox": "INBOX",
            "junk_mailbox": None,
            "from": {"name": None, "address": account["address"]},
        }
        self.fixture.config_path.write_text(json.dumps(self.config))

        def _raw(guid: str, subject: str, date_hdr: str, body: str, unread: bool = True):
            headers = (
                f"From: Billing <billing@example.test>\r\n"
                f"To: owner@example.test\r\n"
                f"Subject: {subject}\r\n"
                f"Date: {date_hdr}\r\n"
                f"Message-ID: <{guid}@example.test>\r\n\r\n"
            ).encode("utf-8")
            return {"guid": guid, "headers": headers, "body": headers + body.encode("utf-8"), "unread": unread}

        self.mailboxes = {
            "INBOX": {
                "10": _raw("g-inbox-1", "Invoice March", "Tue, 10 Mar 2026 12:00:00 +0000", "March invoice body", unread=True),
                "11": _raw("g-inbox-2", "Hello", "Wed, 11 Mar 2026 12:00:00 +0000", "Unrelated note", unread=True),
            },
            "Archive": {
                # Higher UID has OLDER date (e.g. moved/appended later) and omits weekday comma.
                "50": _raw("g-arch-1", "Invoice January", "15 Jan 2026 09:00:00 +0000", "January invoice body", unread=False),
                "8": _raw("g-arch-2", "Invoice May", "Fri, 01 May 2026 15:00:00 +0000", "May invoice body", unread=True),
            },
        }
        self.queries_seen: list[tuple[list[str], str | None]] = []

        def folders(port, deadline):
            return list(self.mailboxes)

        def search_many(port, target_folders, guid, deadline, *, query=None):
            self.queries_seen.append((list(target_folders), query))
            result = {}
            for box in target_folders:
                hits = []
                for uid, item in self.mailboxes[box].items():
                    if guid is not None:
                        if item["guid"] == guid:
                            hits.append(uid)
                        continue
                    q = query or "ALL"
                    raw_text = item["body"].decode("utf-8").lower()
                    if 'TEXT "invoice"' in q and "invoice" not in raw_text:
                        continue
                    if "UNSEEN" in q and not item["unread"]:
                        continue
                    if "SEEN" in q and "UNSEEN" not in q and item["unread"]:
                        continue
                    hits.append(uid)
                result[box] = hits
            return result

        def fetch_many(port, requests, body, deadline):
            result = {}
            for box, uids in requests.items():
                msgs = {}
                for uid in uids:
                    item = self.mailboxes[box].get(uid)
                    if item is not None:
                        msgs[uid] = {
                            "guid": item["guid"],
                            "body": item["body"] if body == "body" else None,
                        }
                result[box] = {"generation": "777", "messages": msgs}
            return result

        def fetch(port, folder, uid, body, deadline):
            return fetch_many(port, {folder: [uid]}, body, deadline)[folder]["messages"].get(uid)

        def envelopes(port, folder, uids, deadline):
            out = {}
            for uid in uids:
                item = self.mailboxes[folder].get(uid)
                if item is not None:
                    parsed = HimalayaOperationsAdapter._parse_message(item["headers"])
                    out[uid] = {
                        "from": parsed["from"],
                        "subject": parsed["subject"],
                        "received_at": parsed["sent_at"],
                        "unread": item["unread"],
                    }
            return out

        for name, fn in (
            ("folders", folders),
            ("search_many", search_many),
            ("fetch_many", fetch_many),
            ("fetch", fetch),
            ("envelopes", envelopes),
        ):
            patcher = patch.object(DovecotIdentity, name, fn)
            patcher.start()
            self.addCleanup(patcher.stop)

        guard = patch("pimcamp.himalaya.subprocess.Popen", side_effect=AssertionError("No lower process permitted"))
        guard.start()
        self.addCleanup(guard.stop)

        self.state = State(self.fixture.state_path)
        self.addCleanup(self.state.close)

    def service(self) -> AccountMailService:
        return AccountMailService(
            load(self.fixture.config_path), self.state, "fixture-agent", self.fixture.account_ids
        )

    def test_imap_query_builder(self) -> None:
        self.assertEqual("ALL", _imap_search_query({}))
        self.assertEqual(
            'TEXT "invoice" FROM "a@b.test" SENTSINCE 01-Jan-2026 SENTBEFORE 01-Apr-2026 UNSEEN',
            _imap_search_query({
                "query": "invoice",
                "from": "a@b.test",
                "after": "2026-01-01",
                "before": "2026-04-01",
                "unread": True,
            }),
        )
        utf8_query = _imap_search_query({"subject": "日本語"})
        self.assertTrue(utf8_query.startswith("CHARSET UTF-8 SUBJECT {9+}\r\n日本語"))

    def test_dovecot_all_folder_search_pagination_read_link_move_and_seen_preservation(self) -> None:
        svc = self.service()
        # Cross-folder search sorted newest first, paginated 2 per page.
        p1 = svc.search_account({"account_id": "dovecot-a", "query": "invoice", "limit": 2})
        self.assertEqual(
            [("Archive", "Invoice May"), ("INBOX", "Invoice March")],
            [(m["folder"], m["subject"]) for m in p1["messages"]],
        )
        self.assertIsNotNone(p1["next_cursor"])

        p2 = svc.search_account({
            "account_id": "dovecot-a",
            "query": "invoice",
            "limit": 2,
            "cursor": p1["next_cursor"],
        })
        self.assertEqual(
            [("Archive", "Invoice January")],
            [(m["folder"], m["subject"]) for m in p2["messages"]],
        )
        self.assertIsNone(p2["next_cursor"])

        # Seen state is preserved on unread messages.
        self.assertTrue(self.mailboxes["INBOX"]["10"]["unread"])
        self.assertTrue(self.mailboxes["Archive"]["8"]["unread"])

        # Read and issue_link from search_account source_ref, then move message and re-read!
        march_ref = p1["messages"][1]["source_ref"]
        read = svc.read_account("dovecot-a", march_ref)
        self.assertEqual("Invoice March", read["message"]["subject"])
        link = svc.issue_link("dovecot-a", march_ref)
        self.assertEqual("linked", link["status"])

        # Simulate move from INBOX UID 10 -> Archive UID 99; same source_ref and locator still resolve!
        self.mailboxes["Archive"]["99"] = self.mailboxes["INBOX"].pop("10")
        read_after_move = svc.read_account("dovecot-a", march_ref)
        self.assertEqual("Invoice March", read_after_move["message"]["subject"])
        viewer_msg = svc.get_message(link["locator"])
        self.assertEqual("Invoice March", viewer_msg["source"]["subject"])
        # Seen state still untouched!
        self.assertTrue(self.mailboxes["Archive"]["99"]["unread"])

    def test_dovecot_single_folder_sorts_by_date_not_uid(self) -> None:
        svc = self.service()
        # In Archive, UID 50 is January (older) and UID 8 is May (newer).
        desc = svc.search_account({
            "account_id": "dovecot-a",
            "folder": "Archive",
            "query": "invoice",
            "sort": "date_desc",
            "limit": 10,
        })
        self.assertEqual(["Invoice May", "Invoice January"], [m["subject"] for m in desc["messages"]])
        asc = svc.search_account({
            "account_id": "dovecot-a",
            "folder": "Archive",
            "query": "invoice",
            "sort": "date_asc",
            "limit": 10,
        })
        self.assertEqual(["Invoice January", "Invoice May"], [m["subject"] for m in asc["messages"]])


class GenericHimalayaSearchCase(unittest.TestCase):
    def test_himalaya_query_builder_and_single_folder_dispatch(self) -> None:
        expr = _himalaya_search_query({
            "query": "invoice",
            "from": "Alice Smith",
            "subject": '(Q1) "Report" \\path',
            "after": "2026-01-01",
            "before": "2026-06-01",
            "unread": True,
            "sort": "date_asc",
        })
        self.assertEqual(
            '(from invoice or to invoice or subject invoice or body invoice) '
            'and from Alice\\ Smith '
            'and subject \\(Q1\\)\\ "Report"\\ \\\\path '
            'and (date 2026-01-01 or after 2026-01-01) '
            'and (not date 2026-06-01 and not after 2026-06-01) '
            'and not flag seen order by date asc',
            expr,
        )
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend=None, inbox="INBOX"))
        adapter._run_json = Mock(side_effect=PimcampError("backend_unavailable", "stop at boundary"))
        with self.assertRaises(PimcampError):
            adapter.call(
                "search",
                {"folder": "INBOX", "subject": "receipt", "limit": 5, "sort": "date_desc"},
                time.monotonic() + 5,
            )
        adapter._run_json.assert_called_once_with(
            [
                "envelope", "search", "--mailbox=INBOX",
                "--page", "1", "--page-size", "5", "--",
                "subject receipt order by date desc",
            ],
            None,
            unittest.mock.ANY,
        )

    def test_generic_all_folder_uses_mailbox_id_selector(self) -> None:
        adapter = HimalayaOperationsAdapter(SimpleNamespace(backend=None, inbox="INBOX"))
        calls: list[list[str]] = []

        def fake_run(args, input_bytes, deadline, **kwargs):
            calls.append(args)
            if args == ["mailbox", "list"]:
                return {
                    "mailboxes": [
                        {"id": "INBOX", "name": "INBOX"},
                        {"id": "Archive/2026", "name": "2026"},
                    ]
                }
            return {"envelopes": []}

        adapter._run_json = fake_run
        result = adapter.call("search", {"query": "invoice", "limit": 10}, time.monotonic() + 5)
        self.assertEqual({"messages": [], "next_cursor": None}, result)
        self.assertEqual("--mailbox=Archive/2026", calls[2][2])


if __name__ == "__main__":
    unittest.main()
