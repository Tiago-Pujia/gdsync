#!/usr/bin/env python3
"""Minimal fake of the Google Drive v3 API, enough for gdsyncd's integration tests.

Keeps everything in memory. Content uploads (create/update) wait UPLOAD_DELAY seconds
before answering, to open the same race windows a real, slow upload does.

Test-only endpoints:
  GET  /_state           every file (including trashed) with md5 and size of its content
  GET  /_content/<id>    raw content of a file
  POST /_delay?s=<secs>  change the upload delay
"""
import hashlib
import json
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

FOLDER = "application/vnd.google-apps.folder"

lock = threading.Lock()
files = {}  # id -> metadata dict (+ "content": bytes)
changes = []  # list of file ids, index + 1 == change token
counter = [0]
upload_delay = [float(sys.argv[2]) if len(sys.argv) > 2 else 0.0]


def now_rfc3339():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def new_id(prefix="F"):
    counter[0] += 1
    return f"{prefix}{counter[0]:06d}"


def touch(fid):
    """Records a change of `fid` (caller holds the lock)."""
    files[fid]["modifiedTime"] = now_rfc3339()
    changes.append(fid)


def public(f):
    out = {k: v for k, v in f.items() if k != "content"}
    if f["mimeType"] != FOLDER:
        out["size"] = str(len(f["content"]))
        out["md5Checksum"] = hashlib.md5(f["content"]).hexdigest()
    return out


files["ROOT"] = {
    "id": "ROOT",
    "name": "Mi unidad",
    "mimeType": FOLDER,
    "parents": [],
    "trashed": False,
    "modifiedTime": now_rfc3339(),
    "content": b"",
}


def parse_multipart(body, content_type):
    boundary = content_type.split("boundary=", 1)[1].strip().strip('"').encode()
    parts = body.split(b"--" + boundary)
    payload = [p for p in parts if p not in (b"", b"--", b"--\r\n", b"\r\n")]
    meta_part, data_part = payload[0], payload[1]
    meta = json.loads(meta_part.split(b"\r\n\r\n", 1)[1].strip())
    data = data_part.split(b"\r\n\r\n", 1)[1]
    if data.endswith(b"\r\n"):
        data = data[:-2]
    return meta, data


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("fake-drive: " + (fmt % args) + "\n")

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def send(self, code, obj=None, raw=None, ctype="application/json"):
        data = raw if raw is not None else (json.dumps(obj).encode() if obj is not None else b"")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def route(self, method):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = url.path
        body = self.body()

        if path == "/_state":
            with lock:
                return self.send(200, {fid: public(f) for fid, f in files.items()})
        if path.startswith("/_content/"):
            with lock:
                f = files.get(path.rsplit("/", 1)[1])
                return self.send(200, raw=f["content"], ctype="application/octet-stream") if f else self.send(404, {})
        if path == "/_delay":
            upload_delay[0] = float(q.get("s", "0"))
            return self.send(200, {"delay": upload_delay[0]})

        if path == "/drive/v3/about":
            return self.send(200, {"storageQuota": {"limit": str(15 << 30), "usage": "0"},
                                   "user": {"emailAddress": "test@example.invalid"}})
        if path == "/drive/v3/changes/startPageToken":
            with lock:
                return self.send(200, {"startPageToken": str(len(changes) + 1)})
        if path == "/drive/v3/changes":
            with lock:
                start = int(q.get("pageToken", "1"))
                ids = changes[start - 1:]
                out = [{"fileId": fid, "removed": False, "file": public(files[fid])} for fid in ids]
                return self.send(200, {"newStartPageToken": str(len(changes) + 1), "changes": out})
        if path == "/drive/v3/files" and method == "GET":
            with lock:
                listed = [public(f) for fid, f in files.items() if fid != "ROOT" and not f["trashed"]]
                return self.send(200, {"files": listed})
        if path == "/drive/v3/files" and method == "POST":
            meta = json.loads(body or b"{}")
            with lock:
                fid = new_id("D" if meta.get("mimeType") == FOLDER else "S")
                files[fid] = {"id": fid, "name": meta["name"], "mimeType": meta.get("mimeType", FOLDER),
                              "parents": meta.get("parents", ["ROOT"]), "trashed": False, "content": b""}
                touch(fid)
                return self.send(200, public(files[fid]))
        if path.startswith("/drive/v3/files/"):
            fid = path.split("/")[4]
            fid = "ROOT" if fid == "root" else fid
            with lock:
                f = files.get(fid)
                if f is None:
                    return self.send(404, {"error": {"code": 404}})
                if method == "GET":
                    if q.get("alt") == "media":
                        return self.send(200, raw=f["content"], ctype="application/octet-stream")
                    return self.send(200, public(f))
                if method == "PATCH" and fid != "ROOT":
                    meta = json.loads(body or b"{}")
                    if "trashed" in meta:
                        f["trashed"] = bool(meta["trashed"])
                    if "name" in meta:
                        f["name"] = meta["name"]
                    if "addParents" in q:
                        f["parents"] = [q["addParents"]]
                    touch(fid)
                    return self.send(200, public(f))
        if path == "/upload/drive/v3/files" and method == "POST":
            meta, data = parse_multipart(body, self.headers["Content-Type"])
            time.sleep(upload_delay[0])
            with lock:
                fid = new_id()
                files[fid] = {"id": fid, "name": meta["name"], "mimeType": "application/octet-stream",
                              "parents": meta.get("parents", ["ROOT"]), "trashed": False, "content": data}
                touch(fid)
                return self.send(200, public(files[fid]))
        if path.startswith("/upload/drive/v3/files/") and method == "PATCH":
            fid = path.split("/")[5]
            time.sleep(upload_delay[0])
            with lock:
                f = files.get(fid)
                if f is None:
                    return self.send(404, {"error": {"code": 404}})
                f["content"] = body
                touch(fid)
                return self.send(200, public(f))
        self.send(501, {"error": f"not implemented: {method} {path}"})

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PATCH(self):
        self.route("PATCH")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
