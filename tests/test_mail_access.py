"""Opt-in Serve user access through production composition, synthetic mail only."""

import json
from urllib.parse import urlsplit
import unittest
from unittest.mock import patch

from tests import test_mail_v2 as fixtures
from pimcamp.config import load
from pimcamp.errors import PimcampError
from pimcamp.mail_server import create_application


class MailAccessCase(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.MailV2Case("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.account_ids = ["account-a", "account-b"]
        self.fixture.write_config(selectable_from=[{
            "from": {"name": "Owner", "address": "owner@example.test"},
            "provenance": "synthetic-fixture-authority", "validity": "valid",
        }])

    def configure(self, **values):
        raw = json.loads(self.fixture.config_path.read_text())
        raw.update(values)
        self.fixture.config_path.write_text(json.dumps(raw))
        return load(self.fixture.config_path)

    def app(self):
        return create_application(self.configure(
            mail_access_mode="tailnet_serve_user", mail_access_account_ids=["account-a"],
            # A mapping must not expand access in the opt-in mode.
            mail_principals={"other@example.test": ["account-b"]},
        ))

    def session(self, app, login="new-user@example.test"):
        headers = {"origin": fixtures.ORIGIN, "tailscale-user-login": login}
        response = app.handle("POST", "/mail/api/session", headers, "{}")
        self.assertEqual(200, response.status, response.body)
        session = json.loads(response.body)
        headers["cookie"] = dict(response.headers)["Set-Cookie"].split(";", 1)[0]
        headers["x-pimcamp-csrf"] = session["csrf_token"]
        self.assertEqual(["account-a"], [a["account_id"] for a in session["accounts"]])
        return headers

    def test_default_preserves_principal_map_even_with_account_list(self):
        config = self.configure(mail_principals={"mapped@example.test": ["account-a"]},
                                mail_access_account_ids=["account-b"])
        self.assertEqual("principal_map", config.mail_access_mode)
        app = create_application(config)
        for login, expected in [("new-user@example.test", 403), ("mapped@example.test", 200)]:
            response = app.handle("POST", "/mail/api/session", {
                "origin": fixtures.ORIGIN, "tailscale-user-login": login,
            }, "{}")
            self.assertEqual(expected, response.status)
            if expected == 200:
                self.assertEqual(["account-a"], [a["account_id"] for a in json.loads(response.body)["accounts"]])

    def test_missing_empty_and_tagged_node_without_user_are_refused(self):
        app = self.app()
        headers = self.session(app)
        locator, _ = self.fixture.linked_locator()
        for assertion in ({}, {"tailscale-user-login": ""},
                          {"tailscale-user-name": "tagged-node", "tailscale-user-profile-pic": ""},
                          {"x-test-principal": "synthetic-user"}):
            with self.subTest(assertion=assertion):
                self.assertEqual(403, app.handle("POST", "/mail/api/session", {
                    "origin": fixtures.ORIGIN, **assertion,
                }, "{}").status)
                self.assertEqual(403, app.handle("GET", f"/mail/api/v2/messages/{locator}", {
                    "cookie": headers["cookie"], **assertion,
                }).status)
        self.assertEqual([], self.fixture.calls_for("send"))

    def test_unknown_or_invalid_scope_is_config_error(self):
        for values in (
            {"mail_access_account_ids": ["unknown"]},
            {"mail_access_account_ids": "account-a"},
            {"mail_access_account_ids": ["account-a", "account-a"]},
            {"mail_access_account_ids": [None]},
            {"mail_access_account_ids": [""]},
            {"mail_access_mode": "unknown", "mail_access_account_ids": []},
        ):
            with self.subTest(values=values):
                options = {"mail_access_mode": "tailnet_serve_user", **values}
                with self.assertRaises(PimcampError) as error:
                    self.configure(**options)
                self.assertEqual("backend_unavailable", error.exception.code)

    def test_opt_in_requires_explicit_list_and_empty_list_grants_nothing(self):
        with self.assertRaises(PimcampError):
            self.configure(mail_access_mode="tailnet_serve_user")
        app = create_application(self.configure(mail_access_account_ids=[]))
        self.assertEqual(403, app.handle("POST", "/mail/api/session", {
            "origin": fixtures.ORIGIN, "tailscale-user-login": "new-user@example.test",
        }, "{}").status)

    def test_link_read_preview_then_explicit_mock_send(self):
        app = self.app()
        locator, url = self.fixture.linked_locator()  # Real CLI list_account + issue_link.
        self.assertEqual(f"{fixtures.ORIGIN}/mail/m/{locator}", url)
        headers = self.session(app)
        self.assertEqual(200, app.handle("GET", urlsplit(url).path, headers).status)
        source = app.handle("GET", f"/mail/api/v2/messages/{locator}", headers)
        self.assertEqual(200, source.status, source.body)
        self.assertEqual("account-a", json.loads(source.body)["account_id"])
        prepared = app.handle("POST", "/mail/api/v2/replies/prepare", headers,
                              json.dumps({"locator": locator, "body_text": "Human reviewed reply"}))
        self.assertEqual(200, prepared.status, prepared.body)
        draft = json.loads(prepared.body)
        reply = draft["reply"]
        self.assertEqual("account-a", draft["account_id"])
        self.assertEqual("owner@example.test", reply["selected_from"]["address"])
        self.assertEqual(["reply-one@example.test", "reply-two@example.test"],
                         [a["address"] for a in reply["to"]])
        self.assertEqual("Re: Quarterly review", reply["subject"])
        self.assertEqual([], self.fixture.calls_for("send"))
        route = f'/mail/api/v2/replies/{draft["operation_id"]}/submit'
        submit = {"account_id": "account-a", "locator": locator,
                  "from": {k: reply["selected_from"][k] for k in ("name", "address")},
                  **{k: reply[k] for k in ("to", "cc", "bcc", "subject", "body_text")}}
        self.assertEqual(404, app.handle("GET", route, headers).status)
        without_csrf = {k: v for k, v in headers.items() if k != "x-pimcamp-csrf"}
        self.assertEqual(403, app.handle("POST", route, without_csrf, json.dumps(submit)).status)
        self.assertEqual([], self.fixture.calls_for("send"))
        # A session and prepared draft do not retain withdrawn account access.
        authorizer = app.account_authorizer
        app.account_authorizer = lambda principal: ()
        self.assertEqual(403, app.handle("GET", urlsplit(url).path, headers).status)
        self.assertEqual(403, app.handle("POST", route, headers, json.dumps(submit)).status)
        self.assertEqual([], self.fixture.calls_for("send"))
        app.account_authorizer = authorizer
        # Inspect the private port's exact thread input; transport remains the fixture.
        from pimcamp.adapters import CommandOperationsAdapter
        original = CommandOperationsAdapter.call
        captured = []
        def capture(adapter, operation, payload, *args, **kwargs):
            if operation == "send":
                captured.append(payload)
            return original(adapter, operation, payload, *args, **kwargs)
        with patch.object(CommandOperationsAdapter, "call", capture):
            sent = app.handle("POST", route, headers, json.dumps(submit))
        self.assertEqual(200, sent.status, sent.body)
        self.assertEqual("sent", json.loads(sent.body)["status"])
        self.assertEqual(1, len(self.fixture.calls_for("send")))
        self.assertEqual("owner@example.test", self.fixture.calls_for("send")[0]["sender"]["address"])
        self.assertTrue(self.fixture.calls_for("send")[0]["threading_present"])
        self.assertEqual(1, len(captured))
        self.assertEqual({"message_id": "<source@example.test>", "references": []},
                         captured[0]["threading"])

    def test_unconfigured_account_denied_on_read_and_prepare(self):
        app = self.app()
        headers = self.session(app, "other@example.test")
        listed = self.fixture.invoke("list_account", {"account_id": "account-b", "limit": 20})
        linked = self.fixture.invoke("issue_link", {"account_id": "account-b", "source_ref": listed["result"]["messages"][0]["source_ref"]})
        locator = linked["result"]["locator"]
        for method, path, body in (
            ("GET", f"/mail/api/v2/messages/{locator}", None),
            ("POST", "/mail/api/v2/replies/prepare", json.dumps({"locator": locator, "body_text": "Denied"})),
        ):
            self.assertEqual(403, app.handle(method, path, headers, body).status)
        self.assertEqual([], self.fixture.calls_for("send"))
