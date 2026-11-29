"""Synthetic normalized private-port metadata; no lower/provider captures."""

from contextlib import redirect_stderr
from io import StringIO
import json
import unittest

from tests import test_mail_v2 as fixtures


class InboundMetadataCase(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.MailV2Case("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def populate(self, variant):
        messages = [fixtures.message(f"lower-{i}", f"stable-{i}") for i in range(7)]
        for i, message in enumerate(messages):
            message["subject"] = f"Synthetic message {i}"
        messages[5]["from"] = [variant]
        messages[5]["reply_to"] = []
        self.fixture.write_adapter_state(messages)
        return messages

    def test_large_page_keeps_malformed_sixth_summary(self):
        for sender in ({"name": "Private synthetic sender", "address": "local-only"},
                       {"name": "Private\r\n synthetic sender", "address": "sender@example.test"}):
            with self.subTest(sender=sender):
                messages = self.populate(sender)
                listed = self.fixture.invoke("list_account", {"account_id": "account-a", "limit": 10})
                self.assertIn("result", listed, listed)
                rows = listed["result"]["messages"]
                self.assertEqual([m["subject"] for m in messages], [r["subject"] for r in rows])
                self.assertFalse(rows[5]["from"][0]["sendable"])
                self.assertNotIn("\r", rows[5]["from"][0]["name"])
                self.assertNotIn("\n", rows[5]["from"][0]["name"])
                self.assertIsNone(listed["result"]["next_cursor"])

    def test_cursor_passes_sixth_summary_with_no_skip_or_duplicate(self):
        for sender in ({"name": None, "address": "local-only"},
                       {"name": "Folded\r\n sender", "address": "sender@example.test"}):
            with self.subTest(sender=sender):
                messages = self.populate(sender)
                cursor = None
                rows = []
                while True:
                    request = {"account_id": "account-a", "limit": 1}
                    if cursor is not None:
                        request["cursor"] = cursor
                    listed = self.fixture.invoke("list_account", request)
                    self.assertIn("result", listed, listed)
                    rows.extend(listed["result"]["messages"])
                    cursor = listed["result"]["next_cursor"]
                    if cursor is None:
                        break
                    self.assertLess(len(rows), 8)
                self.assertEqual([m["subject"] for m in messages], [r["subject"] for r in rows])
                self.assertEqual(7, len({r["source_ref"] for r in rows}))

    def test_bad_sender_is_linkable_readable_but_cannot_be_a_reply_recipient(self):
        for sender in ({"name": "Private synthetic sender", "address": "local-only"},
                       {"name": "Private\r\n synthetic sender", "address": "sender@example.test"}):
            with self.subTest(sender=sender):
                self.populate(sender)
                listed = self.fixture.invoke("list_account", {"account_id": "account-a", "limit": 10})
                self.assertIn("result", listed, listed)
                source_ref = listed["result"]["messages"][5]["source_ref"]
                linked = self.fixture.invoke("issue_link", {"account_id": "account-a", "source_ref": source_ref})
                self.assertEqual("linked", linked["result"]["status"])
                locator = linked["result"]["locator"]
                app = self.fixture.app()
                cookie, csrf = self.fixture.establish_session(app)
                headers = {**self.fixture.authenticated_headers(cookie, csrf), "origin": fixtures.ORIGIN}
                log = StringIO()
                with redirect_stderr(log):
                    read = app.handle("GET", f"/mail/api/v2/messages/{locator}", headers)
                    prepared = app.handle("POST", "/mail/api/v2/replies/prepare", headers,
                                          json.dumps({"locator": locator, "body_text": "Synthetic reply"}))
                self.assertEqual(200, read.status, read.body)
                message = json.loads(read.body)
                self.assertEqual("Synthetic message 5", message["source"]["subject"])
                self.assertFalse(message["source"]["from"][0]["sendable"])
                self.assertEqual(400, prepared.status, prepared.body)
                self.assertEqual("invalid_request", json.loads(prepared.body)["code"])
                self.assertIn("not sendable", json.loads(prepared.body)["message"])
                self.assertNotIn("Private", prepared.body.decode())
                self.assertNotIn("local-only", prepared.body.decode())
                self.assertEqual("", log.getvalue())
                self.assertEqual([], self.fixture.calls_for("send"))

    def test_valid_reply_to_remains_usable_but_outgoing_values_stay_strict(self):
        messages = self.populate({"name": "Private\r\n sender", "address": "local-only"})
        messages[5]["reply_to"] = [{"name": "Reply", "address": "reply@example.test"}]
        self.fixture.write_adapter_state(messages)
        listed = self.fixture.invoke("list_account", {"account_id": "account-a", "limit": 10})
        linked = self.fixture.invoke("issue_link", {
            "account_id": "account-a", "source_ref": listed["result"]["messages"][5]["source_ref"],
        })["result"]
        app = self.fixture.app()
        cookie, csrf = self.fixture.establish_session(app)
        headers = {**self.fixture.authenticated_headers(cookie, csrf), "origin": fixtures.ORIGIN}
        prepared = app.handle("POST", "/mail/api/v2/replies/prepare", headers,
                              json.dumps({"locator": linked["locator"], "body_text": "Synthetic reply"}))
        self.assertEqual(200, prepared.status, prepared.body)
        draft = json.loads(prepared.body)
        reply = draft["reply"]
        self.assertEqual(messages[5]["reply_to"], reply["to"])
        submit = {"account_id": "account-a", "locator": linked["locator"],
                  "from": {"name": "Owner", "address": "owner@example.test"},
                  **{k: reply[k] for k in ("to", "cc", "bcc", "subject", "body_text")}}
        route = f'/mail/api/v2/replies/{draft["operation_id"]}/submit'
        for sender in ({"name": None, "address": "local-only"},
                       {"name": "Private\r\n sender", "address": "sender@example.test"},
                       {"name": "Safe display", "address": "sender@example.test", "sendable": False}):
            for field in ("from", "to"):
                with self.subTest(sender=sender, field=field):
                    response = app.handle("POST", route, headers, json.dumps({
                        **submit, field: sender if field == "from" else [sender],
                    }))
                    self.assertEqual(400, response.status, response.body)
                    self.assertNotIn("Private", response.body.decode())
                    self.assertNotIn("local-only", response.body.decode())
        self.assertEqual([], self.fixture.calls_for("send"))

    def test_display_cleanup_never_promotes_an_address_to_sendable(self):
        from pimcamp.incoming import display_address, reply_addresses
        from pimcamp.errors import PimcampError

        original = {"name": "Name\twith\x00controls", "address": "sender@exam\nple.test"}
        display = display_address(original)
        self.assertFalse(display["sendable"])
        self.assertFalse(any(ord(char) < 32 for char in display["name"] + display["address"]))
        with self.assertRaises(PimcampError):
            reply_addresses([display])
        self.assertIn("\n", original["address"])  # The original address was not repaired.
