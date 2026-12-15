"""Real loopback WSGI requests with isolated Pimcamp private-port fixtures."""

from contextlib import redirect_stderr
from http.client import HTTPConnection
from io import StringIO
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import unittest

from tests import test_mail_v2 as fixtures
from pimcamp.mail_server import create_application, create_server
from pimcamp.config import load


class MailServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.MailV2Case("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def request(self, server, method, path, headers=None, body=None):
        # Exercise the network-to-WSGI boundary, not app.handle directly.
        worker = threading.Thread(target=server.handle_request)
        worker.start()
        connection = HTTPConnection(*server.server_address, timeout=5)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())

    def test_link_session_read_and_activity_through_loopback_send_nothing(self):
        locator, _ = self.fixture.linked_locator()
        log = StringIO()
        with create_server(self.fixture.app(), 0) as server, redirect_stderr(log):
            self.assertEqual("127.0.0.1", server.server_address[0])
            status, _, _ = self.request(server, "GET", f"/mail/m/{locator}")
            self.assertEqual(403, status)
            status, _, _ = self.request(server, "GET", f"/mail/api/v2/messages/{locator}",
                                        {"X-Test-Principal": "human-operator"})
            self.assertEqual(401, status)
            headers = {"Origin": fixtures.ORIGIN, "X-Test-Principal": "human-operator"}
            status, response_headers, body = self.request(
                server, "POST", "/mail/api/session", headers, "{}"
            )
            self.assertEqual(200, status)
            session = json.loads(body)
            headers["Cookie"] = response_headers["Set-Cookie"].split(";", 1)[0]
            headers["X-Pimcamp-Csrf"] = session["csrf_token"]
            status, _, _ = self.request(server, "GET", f"/mail/m/{locator}", headers)
            self.assertEqual(200, status)
            status, _, _ = self.request(server, "POST", "/mail/api/session/activity", headers, "{}")
            self.assertEqual(200, status)
            status, _, body = self.request(server, "GET", f"/mail/api/v2/messages/{locator}", headers)
            self.assertEqual(200, status)
            self.assertEqual("account-a", json.loads(body)["account_id"])
        self.assertEqual([], self.fixture.calls_for("send"))
        self.assertEqual("", log.getvalue())

    def test_same_message_accepts_multiple_replies_and_forwards(self):
        locator, _ = self.fixture.linked_locator()
        fixture_state = json.loads(self.fixture.adapter_state.read_text())
        fixture_state["capture_send"] = True
        self.fixture.adapter_state.write_text(json.dumps(fixture_state))
        headers = {"Origin": fixtures.ORIGIN, "X-Test-Principal": "human-operator"}
        operation_ids = set()
        with create_server(self.fixture.app(), 0) as server:
            status, response_headers, body = self.request(
                server, "POST", "/mail/api/session", headers, "{}"
            )
            self.assertEqual(200, status)
            headers["Cookie"] = response_headers["Set-Cookie"].split(";", 1)[0]
            headers["X-Pimcamp-Csrf"] = json.loads(body)["csrf_token"]
            for index, route in enumerate(("replies", "forwards", "replies", "forwards")):
                forward = route == "forwards"
                text = f"Note {index}"
                if forward:
                    text += "\n\n---------- Forwarded message ----------\nHello"
                status, _, body = self.request(
                    server, "POST", f"/mail/api/v2/{route}/prepare", headers,
                    json.dumps({"locator": locator, "body_text": text}),
                )
                self.assertEqual(200, status, body)
                draft = json.loads(body)
                operation_id = draft["operation_id"]
                self.assertNotIn(operation_id, operation_ids)
                operation_ids.add(operation_id)
                reply = draft["reply"]
                self.assertEqual("account-a", draft["account_id"])
                self.assertEqual(text, reply["body_text"])
                payload = {key: reply[key] for key in ("to", "cc", "bcc", "body_text", "subject")}
                sender = reply["from_choices"][0]
                payload.update(
                    account_id=draft["account_id"], locator=locator,
                    **{"from": {key: sender[key] for key in ("name", "address")}},
                )
                if forward:
                    self.assertEqual([], reply["to"])
                    self.assertTrue(reply["subject"].startswith("Fwd:"))
                    for field in ("to", "cc", "bcc"):
                        payload[field] = [{"name": None, "address": f"{field}@example.test"}]
                    payload["subject"] = f"Forwarded update {index}"
                else:
                    self.assertEqual("reply-one@example.test", reply["to"][0]["address"])
                submit = f"/mail/api/v2/replies/{operation_id}/submit"
                status, _, body = self.request(server, "POST", submit, headers, json.dumps(payload))
                self.assertEqual(200, status, body)
                self.assertEqual("sent", json.loads(body)["status"])
                # Recover a discarded response through the same read-only receipt.
                receipt = f"/mail/api/v2/accounts/account-a/send-status/{operation_id}"
                status, _, body = self.request(server, "GET", receipt, headers)
                self.assertEqual(200, status, body)
                self.assertEqual("sent", json.loads(body)["status"])
                self.assertEqual(200, self.request(
                    server, "POST", submit, headers, json.dumps(payload)
                )[0])
                sends = self.fixture.calls_for("send")
                self.assertEqual(index + 1, len(sends))
                sent = sends[-1]
                self.assertEqual(payload["from"], sent["sender"])
                for field in ("subject", "body_text", "to", "cc", "bcc"):
                    self.assertEqual(payload[field], sent["composition"][field])
                if forward:
                    self.assertEqual("new", sent["composition"]["kind"])
                    self.assertIsNone(sent["threading"])
                else:
                    self.assertEqual("reply", sent["composition"]["kind"])
                    self.assertEqual("<source@example.test>", sent["threading"]["message_id"])

    def test_listener_does_not_supply_identity_or_account_grants(self):
        with create_server(self.fixture.app(authorized_accounts=[]), 0) as server:
            for headers in ({"Origin": fixtures.ORIGIN}, {
                "Origin": fixtures.ORIGIN, "X-Test-Principal": "human-operator"
            }):
                status, _, _ = self.request(server, "POST", "/mail/api/session", headers, "{}")
                self.assertEqual(403, status)
        self.assertEqual([], self.fixture.calls_for("send"))

    def production_app(self):
        config = json.loads(self.fixture.config_path.read_text())
        config["mail_principals"] = {"operator@example.test": self.fixture.account_ids}
        self.fixture.config_path.write_text(json.dumps(config))
        return create_application(load(self.fixture.config_path))

    def test_real_composition_uses_only_serve_assertion_and_configured_accounts(self):
        self.fixture.account_ids = ["account-a", "account-b", "account-c", "account-imap"]
        self.fixture.write_config()
        locator, _ = self.fixture.linked_locator()
        app = self.production_app()
        with create_server(app, 0) as server:
            for assertion in ({}, {"X-Test-Principal": "human-operator"},
                              {"Tailscale-User-Login": "unmapped@example.test"}):
                status, _, _ = self.request(server, "POST", "/mail/api/session",
                                            {"Origin": fixtures.ORIGIN, **assertion}, "{}")
                self.assertEqual(403, status)
            headers = {"Origin": fixtures.ORIGIN, "Tailscale-User-Login": "operator@example.test"}
            status, response_headers, body = self.request(server, "POST", "/mail/api/session", headers, "{}")
            self.assertEqual(200, status)
            session = json.loads(body)
            self.assertEqual(set(self.fixture.account_ids), {a["account_id"] for a in session["accounts"]})
            headers["Cookie"] = response_headers["Set-Cookie"].split(";", 1)[0]
            headers["X-Pimcamp-Csrf"] = session["csrf_token"]
            for path in (f"/mail/m/{locator}", "/mail/assets/mail-app.js", f"/mail/api/v2/messages/{locator}"):
                self.assertEqual(200, self.request(server, "GET", path, headers)[0])
            self.assertEqual(204, self.request(server, "POST", "/mail/api/session/logout", headers, "{}")[0])
            self.assertEqual(401, self.request(server, "GET", f"/mail/api/v2/messages/{locator}", headers)[0])
        config = json.loads(self.fixture.config_path.read_text())
        del config["mail_principals"]
        self.fixture.config_path.write_text(json.dumps(config))
        empty = create_application(load(self.fixture.config_path))
        self.assertEqual(403, empty.handle("POST", "/mail/api/session", headers, "{}").status)
        self.assertEqual([], self.fixture.calls_for("send"))

    def test_real_composition_keeps_accepted_timeout_unknown_without_resubmission(self):
        locator, _ = self.fixture.linked_locator()
        config = json.loads(self.fixture.config_path.read_text())
        config["adapter_wait_seconds"] = 0.5
        self.fixture.config_path.write_text(json.dumps(config))
        state = json.loads(self.fixture.adapter_state.read_text())
        state["behavior"] = {"send": "accepted_then_timeout"}
        self.fixture.adapter_state.write_text(json.dumps(state))
        app = self.production_app()
        headers = {"origin": fixtures.ORIGIN, "tailscale-user-login": "operator@example.test"}
        session = app.handle("POST", "/mail/api/session", headers, "{}")
        headers["cookie"] = dict(session.headers)["Set-Cookie"].split(";", 1)[0]
        headers["x-pimcamp-csrf"] = json.loads(session.body)["csrf_token"]
        prepared = app.handle("POST", "/mail/api/v2/replies/prepare", headers,
                              json.dumps({"locator": locator, "body_text": "Reviewed reply"}))
        draft = json.loads(prepared.body)
        reply = draft["reply"]
        submit = {"account_id": "account-a", "locator": locator,
                  "from": {k: reply["from_choices"][0][k] for k in ("name", "address")},
                  **{k: reply[k] for k in ("to", "cc", "bcc", "subject", "body_text")}}
        route = f'/mail/api/v2/replies/{draft["operation_id"]}/submit'
        self.assertEqual(409, app.handle("POST", route, headers, json.dumps(submit)).status)
        status_route = f'/mail/api/v2/accounts/account-a/send-status/{draft["operation_id"]}'
        status = json.loads(app.handle("GET", status_route, headers).body)
        self.assertEqual("unknown", status["status"])
        self.assertFalse(status["retry_eligible"])
        self.assertEqual(409, app.handle("POST", route, headers, json.dumps(submit)).status)
        self.assertEqual(1, json.loads(self.fixture.adapter_state.read_text())["accepted_submissions"])
        self.assertEqual(1, len(self.fixture.calls_for("send")))

    def test_executable_starts_only_scratch_loopback_composition(self):
        self.production_app()  # Writes only this fixture's approved mapping.
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        process = subprocess.Popen([
            sys.executable, str(Path(__file__).resolve().parents[1] / "scripts/pimcamp-mail"),
            "--config", str(self.fixture.config_path), "--port", str(port),
        ], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 5
            while True:
                connection = HTTPConnection("127.0.0.1", port, timeout=1)
                try:
                    connection.request("POST", "/mail/api/session", body="{}", headers={
                        "Origin": fixtures.ORIGIN, "Tailscale-User-Login": "operator@example.test",
                    })
                    response = connection.getresponse()
                    self.assertEqual(200, response.status)
                    self.assertEqual("operator@example.test", json.loads(response.read())["principal_id"])
                    break
                except ConnectionRefusedError:
                    self.assertIsNone(process.poll())
                    if time.monotonic() >= deadline:
                        self.fail("Isolated mail runner did not open its loopback listener.")
                    time.sleep(0.01)
                finally:
                    connection.close()
        finally:
            process.terminate()
            stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(0, process.returncode)
        self.assertEqual(b"", stdout)
        self.assertEqual(b"", stderr)
        self.assertEqual([], self.fixture.calls_for("send"))


class RawIdentityIngressCase(unittest.TestCase):
    """Real HTTP bytes through create_server, before WSGI name conversion."""

    def setUp(self):
        self.fixture = fixtures.MailV2Case("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def application(self, mode):
        raw = json.loads(self.fixture.config_path.read_text())
        raw["mail_access_mode"] = mode
        raw["mail_access_account_ids"] = ["account-a"]
        # Even an accidental mapping must not make a no-user marker a user.
        raw["mail_principals"] = {"tagged-devices": ["account-a"]}
        if mode == "principal_map":
            raw["mail_principals"] = {"operator@example.test": ["account-a"]}
        self.fixture.config_path.write_text(json.dumps(raw))
        return create_application(load(self.fixture.config_path))

    def request(self, server, fields):
        worker = threading.Thread(target=server.handle_request)
        worker.start()
        request = ("POST /mail/api/session HTTP/1.1\r\n"
                   "Host: localhost\r\n"
                   f"Origin: {fixtures.ORIGIN}\r\n"
                   "Content-Length: 2\r\n"
                   "Connection: close\r\n" + fields + "\r\n{}")
        try:
            with socket.create_connection(server.server_address, timeout=5) as connection:
                connection.sendall(request.encode("ascii"))
                response = bytearray()
                while chunk := connection.recv(65536):
                    response.extend(chunk)
            head, body = bytes(response).split(b"\r\n\r\n", 1)
            return int(head.split(b" ", 2)[1]), body
        finally:
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())

    def test_canonical_user_assertion_in_both_modes(self):
        for mode in ("principal_map", "tailnet_serve_user"):
            with self.subTest(mode=mode), create_server(self.application(mode), 0) as server:
                for name in ("Tailscale-User-Login", "tailscale-user-login", "TAILSCALE-USER-LOGIN"):
                    status, body = self.request(server, f"{name}: operator@example.test\r\n")
                    self.assertEqual(200, status, body)
                    self.assertEqual("operator@example.test", json.loads(body)["principal_id"])
                    self.assertEqual(["account-a"], [a["account_id"] for a in json.loads(body)["accounts"]])
        self.assertEqual([], self.fixture.calls_for("send"))

    def test_noncanonical_identity_names_never_reach_wsgi(self):
        from unittest.mock import Mock
        for mode in ("principal_map", "tailnet_serve_user"):
            app = Mock(wraps=self.application(mode))
            with self.subTest(mode=mode), create_server(app, 0) as server:
                for name in ("Tailscale_User_Login", "Tailscale-User_Login", "Tailscale_User-Login",
                             "TAILSCALE_USER_LOGIN", "Tailscale_User_Name", "Tailscale_User_Profile_Pic"):
                    for canonical in ("", "Tailscale-User-Login: operator@example.test\r\n"):
                        with self.subTest(name=name, canonical=bool(canonical)):
                            status, _ = self.request(server, canonical + f"{name}: operator@example.test\r\n")
                            self.assertEqual(400, status)
                app.assert_not_called()
        self.assertEqual([], self.fixture.calls_for("send"))

    def test_duplicate_conflicting_and_folded_fields_never_reach_wsgi(self):
        from unittest.mock import Mock
        for mode in ("principal_map", "tailnet_serve_user"):
            app = Mock(wraps=self.application(mode))
            with self.subTest(mode=mode), create_server(app, 0) as server:
                for fields in (
                    "Tailscale-User-Login: operator@example.test\r\nTailscale-User-Login: operator@example.test\r\n",
                    "Tailscale-User-Login: operator@example.test\r\ntailscale-user-login: other@example.test\r\n",
                    "Tailscale-User-Login: operator@example.test\r\nTailscale_User_Login: other@example.test\r\n",
                    "Tailscale_User_Login: operator@example.test\r\nTailscale-User-Login: other@example.test\r\n",
                    "Tailscale-User-Login: operator@example.test\r\nTailscale-User-Name: A\r\nTailscale-User-Name: B\r\n",
                    "Tailscale-User-Login: operator@example.test\r\n other@example.test\r\n",
                ):
                    with self.subTest(fields=fields):
                        self.assertEqual(400, self.request(server, fields)[0])
                app.assert_not_called()
        self.assertEqual([], self.fixture.calls_for("send"))

    def test_missing_blank_tagged_and_no_user_assertions_deny_session(self):
        for mode in ("principal_map", "tailnet_serve_user"):
            with self.subTest(mode=mode), create_server(self.application(mode), 0) as server:
                for fields in (
                    "", "Tailscale-User-Login:\r\n", "Tailscale-User-Login:   \r\n",
                    "Tailscale-User-Name: tagged-node\r\n",
                    "Tailscale-User-Login: tagged-devices\r\n",
                    "Tailscale-User-Login: tag:service\r\n",
                    "Tailscale-User-Login: operator@example.test,other@example.test\r\n",
                ):
                    with self.subTest(fields=fields):
                        self.assertEqual(403, self.request(server, fields)[0])
        self.assertEqual([], self.fixture.calls_for("send"))


if __name__ == "__main__":
    unittest.main()
