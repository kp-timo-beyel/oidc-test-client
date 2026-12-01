#!/usr/bin/env python3
"""Static file server for the OIDC test client, plus the proxy its back-channel calls can take.

`/__proxy?url=<url>` forwards a request to `url` from this process instead of the
browser. The page uses it in two cases:

- Client authentication. `.env` next to this file holds `<client-id>=<secret>` lines. A form
  POST whose `client_id` has a secret there gets `client_secret` appended (`client_secret_post`),
  so the secret never reaches the page. `/__clients` lists the IDs that have one, not the secrets.
- `insecure=1`: the server's TLS certificate is NOT verified. For an issuer under test with a
  self-signed certificate, which a browser's `fetch` refuses and JavaScript cannot accept.

The proxy answers only requests carrying the `X-OIDC-Test-Client` header. A page on another
origin cannot send a custom header without a CORS preflight, which this server never answers,
so only this app's own JavaScript can reach it. The server binds to loopback and serves
nothing from this directory but `index.html`.
"""

import http.client
import json
import ssl
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = Path(__file__).resolve().parent
PROXY_HEADER = "X-OIDC-Test-Client"
# What the app sends on its back-channel calls; nothing else is forwarded.
FORWARDED_REQUEST_HEADERS = ("Content-Type", "Accept", "User-Agent", "Authorization")
FORWARDED_RESPONSE_HEADERS = ("Content-Type", "WWW-Authenticate")
FORM = "application/x-www-form-urlencoded"
UPSTREAM_TIMEOUT_SECS = 30
MAX_BODY_BYTES = 1024 * 1024


def client_secrets():
    """`<client-id>=<secret>` lines of `.env`, re-read per request so an edit needs no restart."""
    secrets = {}
    try:
        lines = (ROOT / ".env").read_text(encoding="utf-8").splitlines()
    except OSError:
        return secrets
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        client_id, secret = (part.strip() for part in line.split("=", 1))
        if len(secret) >= 2 and secret[0] == secret[-1] and secret[0] in "\"'":
            secret = secret[1:-1]
        if client_id and secret:
            secrets[client_id] = secret
    return secrets


def with_client_secret(body):
    """`body` with `client_secret` appended when its `client_id` has one and it carries none."""
    try:
        form = parse_qs(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True)
    except (UnicodeDecodeError, ValueError):
        return body
    secret = client_secrets().get(form.get("client_id", [""])[0])
    if not secret or "client_secret" in form:
        return body
    return body + b"&" + urlencode({"client_secret": secret}).encode()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/__proxy":
            self.proxy("GET")
        elif path == "/__clients":
            self.guarded(lambda: self.reply(
                200, "application/json", json.dumps(sorted(client_secrets())).encode()
            ))
        elif path in ("/", "/index.html"):
            self.reply(200, "text/html; charset=utf-8", (ROOT / "index.html").read_bytes())
        else:
            self.send_error(404)

    def do_POST(self):
        if urlsplit(self.path).path == "/__proxy":
            self.proxy("POST")
        else:
            self.send_error(405)

    def guarded(self, respond):
        if self.headers.get(PROXY_HEADER) != "1":
            return self.send_error(403, f"missing {PROXY_HEADER} header")
        respond()

    def reply(self, status, content_type, payload, extra_headers=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        for name, value in extra_headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def proxy(self, method):
        self.guarded(lambda: self.forward(method))

    def forward(self, method):
        query = parse_qs(urlsplit(self.path).query)
        target = urlsplit(query.get("url", [""])[0])
        loopback = target.hostname in ("localhost", "127.0.0.1", "::1")
        if not target.hostname or not (
            target.scheme == "https" or (target.scheme == "http" and loopback)
        ):
            return self.send_error(400, "url must be https://, or http:// on loopback")

        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            return self.send_error(413)
        body = self.rfile.read(length) if length else None
        headers = {
            name: self.headers[name]
            for name in FORWARDED_REQUEST_HEADERS
            if self.headers.get(name)
        }
        if body and headers.get("Content-Type", "").split(";")[0].strip().lower() == FORM:
            body = with_client_secret(body)
        path = target.path or "/"
        if target.query:
            path += "?" + target.query

        if target.scheme == "http":
            connection = http.client.HTTPConnection(
                target.hostname, target.port or 80, timeout=UPSTREAM_TIMEOUT_SECS
            )
        else:
            # `insecure=1` is the page's "Skip TLS verification": the certificate is not checked.
            if query.get("insecure") == ["1"]:
                context = ssl._create_unverified_context()
            else:
                context = ssl.create_default_context()
            connection = http.client.HTTPSConnection(
                target.hostname, target.port or 443, timeout=UPSTREAM_TIMEOUT_SECS, context=context
            )
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            payload = response.read()
        except OSError as error:
            return self.send_error(502, f"upstream request failed: {error}")
        finally:
            connection.close()

        self.reply(
            response.status,
            response.getheader("Content-Type") or "application/octet-stream",
            payload,
            [
                (name, response.getheader(name))
                for name in FORWARDED_RESPONSE_HEADERS[1:]
                if response.getheader(name)
            ],
        )


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"Serving on http://localhost:{port} (loopback only)")
        server.serve_forever()
