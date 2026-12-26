"""Serve a CLI-issued message link on temporary loopback HTTPS for Chromium."""

from contextlib import contextmanager
import json
import ssl
import subprocess
from threading import Thread

from test_mail_v2 import MailV2Case
from pimcamp.config import load
from pimcamp.mail_server import create_application, create_server


@contextmanager
def mail_browser_fixture():
    fixture = MailV2Case()
    fixture.setUp()
    try:
        # Stand in for the private identity proxy and use the production WSGI app.
        def ingress(environ, start_response):
            environ["HTTP_TAILSCALE_USER_LOGIN"] = "reader@example.test"
            return app(environ, start_response)

        with create_server(ingress, 0) as server:
            origin = f"https://localhost:{server.server_port}"
            fixture.write_config(mail_origin=origin)
            config = json.loads(fixture.config_path.read_text())
            config["mail_principals"] = {"reader@example.test": fixture.account_ids}
            fixture.config_path.write_text(json.dumps(config))
            state = json.loads(fixture.adapter_state.read_text())
            state["capture_send"] = True
            fixture.adapter_state.write_text(json.dumps(state))
            app = create_application(load(fixture.config_path))
            _, url = fixture.linked_locator()

            key, cert = fixture.root / "key.pem", fixture.root / "cert.pem"
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                "-keyout", str(key), "-out", str(cert),
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            server.socket = tls.wrap_socket(server.socket, server_side=True)
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                yield url
                sends = fixture.calls_for("send")
                fixture.assertEqual(1, len(sends), "Expected one explicit reply submission")
                fixture.assertTrue(sends[0]["threading_present"])
                fixture.assertEqual("Reviewed browser reply", sends[0]["composition"]["body_text"])
            finally:
                server.shutdown()
                thread.join()
    finally:
        fixture.doCleanups()
