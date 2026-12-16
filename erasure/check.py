"""Erases accounts on a real Synapse with synapse-s3-storage-provider and a fake S3.

The unit tests mock Synapse's store and media repository. This shows that the calls exist and do
what the module expects. Runs inside the Synapse image, see run.sh. The database is SQLite.
"""

import hmac
import http.server
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib

WORK = "/tmp/erasure"
URL = "http://127.0.0.1:8008"
CONFIG = """
server_name: x
report_stats: false
signing_key_path: /tmp/erasure/signing.key
media_store_path: /tmp/erasure/media
registration_shared_secret: secret
trusted_key_servers: []
listeners:
  - {port: 8008, type: http, bind_addresses: [127.0.0.1], resources: [{names: [client]}]}
database: {name: sqlite3, args: {database: /tmp/erasure/db}}
modules: [{module: synapse_user_policies.UserPolicies, config: {}}]
media_storage_providers:
  - module: s3_storage_provider.S3StorageProviderBackend
    store_local: true
    store_synchronous: true
    config:
      bucket: b
      prefix: p/
      region_name: r
      endpoint_url: http://127.0.0.1:9000
      access_key_id: a
      secret_access_key: s
"""
METADATA = "Metadata-Version: 2.1\nName: synapse-user-policies\nVersion: 0.1.0\n"

objects: set[str] = set()
s3_refuses_deletes = threading.Event()


class S3(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def answer(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.send_header("ETag", '"x"')
        self.end_headers()

    def do_PUT(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        objects.add(self.path)
        self.answer(200)

    def do_DELETE(self):
        if s3_refuses_deletes.is_set():
            return self.answer(403)
        # S3 also answers 204 for an object that does not exist.
        objects.discard(self.path)
        self.answer(204)

    def log_message(self, *args):
        pass


def request(method, path, body=None, token=None, content_type="application/json"):
    if not isinstance(body, bytes | None):
        body = json.dumps(body).encode()
    headers = {"Content-Type": content_type}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(URL + path, body, headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.loads(res.read())


def wait_until(what, condition):
    for _ in range(120):
        if condition():
            return
        time.sleep(0.5)
    raise AssertionError(f"timed out: {what}")


def healthy():
    try:
        urllib.request.urlopen(URL + "/health", timeout=5)
        return True
    except OSError:
        return False


def register(name, admin=False):
    path = "/_synapse/admin/v1/register"
    nonce = request("GET", path)["nonce"]
    role = "admin" if admin else "notadmin"
    mac = hmac.new(b"secret", f"{nonce}\0{name}\0pw\0{role}".encode(), "sha1")
    body = {"nonce": nonce, "username": name, "password": "pw", "admin": admin}
    res = request("POST", path, body | {"mac": mac.hexdigest()})
    return res["user_id"], res["access_token"]


def png(width, height):
    """Wider than high, so that a swapped width and height is noticed in the thumbnail keys."""

    def chunk(kind, data):
        crc = struct.pack(">I", zlib.crc32(kind + data))
        return struct.pack(">I", len(data)) + kind + data + crc

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    pixels = zlib.compress((b"\0" + os.urandom(3) * width) * height)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", pixels)
        + chunk(b"IEND", b"")
    )


def main():
    _, admin = register("admin", admin=True)

    def account(user):
        return request("GET", f"/_synapse/admin/v2/users/{user}", token=admin)

    def media(user):
        path = f"/_synapse/admin/v1/users/{user}/media"
        return request("GET", path, token=admin)["total"]

    def user_with_media(name):
        user, token = register(name)
        for _ in range(2):
            image = png(800, 500)
            request("POST", "/_matrix/media/v3/upload", image, token, "image/png")
        external_id = {"auth_provider": "oidc-x", "external_id": name}
        path = f"/_synapse/admin/v2/users/{user}"
        request("PUT", path, {"external_ids": [external_id]}, admin)
        assert media(user) == 2 and account(user)["external_ids"]
        return user, token

    def erase(user):
        path = f"/_synapse/admin/v1/deactivate/{user}"
        request("POST", path, {"erase": True}, admin)

    other, _ = user_with_media("other")
    kept = set(objects)
    assert any("local_thumbnails" in key for key in kept), kept
    assert account(other)["displayname"] is None, "the localpart is the display name"

    by_admin, _ = user_with_media("by-admin")
    erase(by_admin)
    wait_until("erased by an admin", lambda: media(by_admin) == 0)
    assert objects == kept, objects ^ kept
    assert account(by_admin)["external_ids"] == []

    by_user, token = user_with_media("by-user")
    identifier = {"type": "m.id.user", "user": by_user}
    auth = {"type": "m.login.password", "identifier": identifier, "password": "pw"}
    path = "/_matrix/client/v3/account/deactivate"
    request("POST", path, {"erase": True, "auth": auth}, token)
    wait_until("erased by the user", lambda: media(by_user) == 0)
    assert objects == kept, objects ^ kept
    assert account(by_user)["external_ids"] == []

    s3_refuses_deletes.set()
    failing, _ = user_with_media("failing")
    before = set(objects)
    erase(failing)
    # The external IDs go first.
    wait_until("clean-up started", lambda: account(failing)["external_ids"] == [])
    time.sleep(3)
    assert media(failing) == 2 and objects == before

    # The hourly run does the same as the one another deactivation starts.
    s3_refuses_deletes.clear()
    erase(register("next")[0])
    wait_until("cleaned up by the next run", lambda: media(failing) == 0)
    assert objects == kept, objects ^ kept
    assert media(other) == 2 and account(other)["external_ids"]


if __name__ == "__main__":
    # Famedly's Synapse looks up the version of every module's package.
    shutil.copytree("/src/synapse_user_policies", f"{WORK}/lib/synapse_user_policies")
    dist_info = f"{WORK}/lib/synapse_user_policies-0.1.0.dist-info"
    os.makedirs(dist_info)
    for name, text in (
        (f"{dist_info}/METADATA", METADATA),
        (f"{dist_info}/top_level.txt", "synapse_user_policies\n"),
        (f"{WORK}/homeserver.yaml", CONFIG),
    ):
        with open(name, "w") as f:
            f.write(text)

    s3 = http.server.ThreadingHTTPServer(("127.0.0.1", 9000), S3)
    threading.Thread(target=s3.serve_forever, daemon=True).start()
    synapse = [sys.executable, "-m", "synapse.app.homeserver"]
    synapse += ["-c", f"{WORK}/homeserver.yaml"]
    env = os.environ | {"PYTHONPATH": f"{WORK}/lib"}
    subprocess.run([*synapse, "--generate-keys"], env=env, check=True)
    with open(f"{WORK}/log", "w") as log:
        server = subprocess.Popen(synapse, env=env, stdout=log, stderr=log)
    try:
        wait_until("Synapse starts", healthy)
        main()
    except BaseException:
        with open(f"{WORK}/log") as log:
            print(*log.readlines()[-60:], sep="", file=sys.stderr)
        raise
    finally:
        server.terminate()
    print("ok")
