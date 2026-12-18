#!/usr/bin/env python3
"""End-to-end test of gdsyncd over a real FUSE mount, against a fake Drive server.

Covers the overwrite/truncate/delete races of the "truncado y reversión" bug:
  A  shorter overwrite while the first upload is still running   -> must truncate
  B  shorter overwrite after the upload finished (cp)             -> no stale reads
  C  same as B with open('w')                                     -> no stale reads
  D  rm + recreate while the first upload is running              -> no resurrection
  E  many quick rewrites of different sizes                       -> last one wins
  F  truncate(1) and shell '>' on an uploaded file
  G  editor-style save (temp file renamed over the original) during an upload
Each case checks the local view right away, after the queue settles and after a
remote poll, and checks that Drive (the fake server) holds exactly the same bytes.

Usage: python3 -I tests/integration/run.py [--binary target/debug/gdsyncd] [--keep]
Needs FUSE (fusermount3). Builds nothing: run `cargo build -p gdsyncd` first.
"""
import argparse
import hashlib
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
UPLOAD_DELAY = 3.0  # seconds every fake upload takes: wide race windows

failures = []


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def payload(n, seed):
    """Deterministic printable data of exactly n bytes, different per seed."""
    out = bytearray()
    block = 0
    while len(out) < n:
        out += hashlib.sha256(f"{seed}:{block}".encode()).hexdigest().encode() + b"\n"
        block += 1
    return bytes(out[:n])


def md5(b):
    return hashlib.md5(b).hexdigest()


class Env:
    def __init__(self, binary, keep):
        self.keep = keep
        self.tmp = tempfile.mkdtemp(prefix="gdsync-it-")
        self.mnt = os.path.join(self.tmp, "mnt")
        self.port = free_port()
        self.api = f"http://127.0.0.1:{self.port}"
        env = dict(os.environ)
        for k in ("config", "data", "cache"):
            os.makedirs(os.path.join(self.tmp, k, "gdsync"), exist_ok=True)
        env.update(
            XDG_CONFIG_HOME=os.path.join(self.tmp, "config"),
            XDG_DATA_HOME=os.path.join(self.tmp, "data"),
            XDG_CACHE_HOME=os.path.join(self.tmp, "cache"),
            XDG_RUNTIME_DIR=self.tmp,
            GDSYNC_API_BASE=self.api,
            RUST_LOG=os.environ.get("RUST_LOG", "info,gdsync_core=debug"),
        )
        cfg_dir = os.path.join(self.tmp, "config", "gdsync")
        with open(os.path.join(cfg_dir, "config.json"), "w") as f:
            json.dump({"client_id": "test", "client_secret": "test", "mount_point": self.mnt,
                       "poll_interval_secs": 5, "notifications_enabled": False, "auto_retry_secs": 0}, f)
        with open(os.path.join(cfg_dir, "token.json"), "w") as f:
            json.dump({"access_token": "test", "refresh_token": "test", "expires_at": 4102444800}, f)
        os.chmod(os.path.join(cfg_dir, "token.json"), 0o600)
        self.db_path = os.path.join(self.tmp, "data", "gdsync", "state.db")

        self.fake_log = open(os.path.join(self.tmp, "fake_drive.log"), "w")
        self.fake = subprocess.Popen(
            [sys.executable, "-I", os.path.join(HERE, "fake_drive.py"), str(self.port), str(UPLOAD_DELAY)],
            stdout=self.fake_log, stderr=subprocess.STDOUT)
        self.wait_for(lambda: self.state() is not None, 10, "fake Drive no arrancó")

        self.daemon_log = open(os.path.join(self.tmp, "gdsyncd.log"), "w")
        self.daemon = subprocess.Popen([binary, "--mount", self.mnt], env=env,
                                       stdout=self.daemon_log, stderr=subprocess.STDOUT)
        try:
            self.wait_for(lambda: subprocess.run(["mountpoint", "-q", self.mnt]).returncode == 0, 20,
                          "gdsyncd no montó")
        except RuntimeError:
            failures.append("arranque")
            self.close()
            raise

    def wait_for(self, cond, timeout, msg):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if cond():
                    return
            except Exception:
                pass
            time.sleep(0.1)
        raise RuntimeError(msg)

    def state(self):
        try:
            with urllib.request.urlopen(self.api + "/_state", timeout=2) as r:
                return json.load(r)
        except OSError:
            return None

    def queue_len(self):
        con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=5)
        try:
            return con.execute("SELECT COUNT(*) FROM upload_queue").fetchone()[0]
        finally:
            con.close()

    def settle(self, timeout=60):
        """Waits for an empty upload queue, then forces and waits for a remote poll."""
        end = time.time() + timeout
        empty_since = None
        while time.time() < end:
            if self.queue_len() == 0:
                empty_since = empty_since or time.time()
                if time.time() - empty_since > 1.0:
                    break
            else:
                empty_since = None
            time.sleep(0.2)
        else:
            raise RuntimeError(f"la cola de subida no se vació (quedan {self.queue_len()})")
        # Poll remote changes twice (SIGUSR1 = check now) so they're applied locally.
        for _ in range(2):
            self.daemon.send_signal(signal.SIGUSR1)
            time.sleep(1.5)

    def close(self):
        if getattr(self, "closed", False):
            return
        self.closed = True
        subprocess.run(["fusermount3", "-u", self.mnt], stderr=subprocess.DEVNULL)
        for p in (self.daemon, self.fake):
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        subprocess.run(["fusermount3", "-uz", self.mnt], stderr=subprocess.DEVNULL)
        if self.keep or failures:
            print(f"\nlogs y estado en {self.tmp}")
        else:
            shutil.rmtree(self.tmp, ignore_errors=True)


def check(case, what, ok, detail=""):
    if ok:
        print(f"  ok    {what}")
    else:
        print(f"  FALLA {what} {detail}")
        failures.append(f"{case}: {what} {detail}")


def read(path):
    with open(path, "rb") as f:
        return f.read()


def check_local(case, path, expected, when):
    try:
        data = read(path)
        size = os.stat(path).st_size
    except OSError as e:
        return check(case, f"{when}: se puede leer", False, str(e))
    check(case, f"{when}: tamaño {size} == {len(expected)}", size == len(expected))
    check(case, f"{when}: contenido local correcto", data == expected,
          f"(leído {len(data)} B, md5 {md5(data)} != {md5(expected)})")


def check_remote(case, env, folder_id, name, expected):
    st = env.state()
    alive = [f for f in st.values() if f["name"] == name and folder_id in f["parents"] and not f["trashed"]]
    check(case, f"Drive: un solo '{name}' vivo (hay {len(alive)})", len(alive) == 1,
          json.dumps([(f["id"], f.get("size")) for f in alive]))
    if alive:
        check(case, "Drive: contenido correcto", alive[0].get("md5Checksum") == md5(expected),
              f"(size {alive[0].get('size')} != {len(expected)})")


def put(path, data):
    """Like `cp src dst`: open(O_WRONLY|O_CREAT|O_TRUNC), write, close."""
    with open(path, "wb") as f:
        f.write(data)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--binary", default=os.path.join(ROOT, "target", "debug", "gdsyncd"))
    ap.add_argument("--keep", action="store_true", help="no borrar el directorio temporal")
    args = ap.parse_args()

    env = Env(args.binary, args.keep)
    try:
        run_cases(env)
    finally:
        env.close()
    print()
    if failures:
        print(f"{len(failures)} comprobaciones fallaron:")
        for f in failures:
            print("  - " + f)
        sys.exit(1)
    print("todas las comprobaciones pasaron")


def run_cases(env):
    # A folder for the tests, created through the mount (exercises mkdir).
    work = os.path.join(env.mnt, "bugtest")
    os.mkdir(work)
    env.settle()
    folder = [f for f in env.state().values() if f["name"] == "bugtest" and not f["trashed"]]
    assert len(folder) == 1, folder
    fid = folder[0]["id"]
    big, small = payload(5664, "big"), payload(5021, "small")

    print("A) sobreescritura más corta mientras la primera subida sigue en curso")
    p = os.path.join(work, "a.txt")
    put(p, big)
    time.sleep(1)
    put(p, small)
    check_local("A", p, small, "inmediato")
    time.sleep(2)
    check_local("A", p, small, "a los 2 s")
    env.settle()
    check_local("A", p, small, "tras sincronizar")
    check_remote("A", env, fid, "a.txt", small)

    print("B) sobreescritura más corta con la subida ya terminada (cp)")
    p = os.path.join(work, "b.txt")
    put(p, big)
    env.settle()
    put(p, small)
    check_local("B", p, small, "inmediato")
    time.sleep(2)
    check_local("B", p, small, "a los 2 s")
    env.settle()
    check_local("B", p, small, "tras sincronizar")
    check_remote("B", env, fid, "b.txt", small)

    print("C) como B, con open('w') en modo texto")
    p = os.path.join(work, "c.yaml")
    with open(p, "w") as f:
        f.write(big.decode())
    env.settle()
    with open(p, "w") as f:
        f.write(small.decode())
    check_local("C", p, small, "inmediato")
    env.settle()
    check_local("C", p, small, "tras sincronizar")
    check_remote("C", env, fid, "c.yaml", small)

    print("D) borrar y recrear mientras la primera subida sigue en curso")
    p = os.path.join(work, "d.txt")
    put(p, big)
    time.sleep(1)
    os.unlink(p)
    put(p, small)
    check_local("D", p, small, "inmediato")
    time.sleep(2)
    check_local("D", p, small, "a los 2 s")
    env.settle()
    time.sleep(6)  # one more regular poll cycle
    check_local("D", p, small, "tras sincronizar")
    check("D", "un solo d.txt en la carpeta local",
          sorted(n for n in os.listdir(work) if n.startswith("d")) == ["d.txt"], str(os.listdir(work)))
    check_remote("D", env, fid, "d.txt", small)

    print("E) muchas reescrituras seguidas de distinto tamaño")
    p = os.path.join(work, "e.txt")
    sizes = [8000, 100, 6000, 3000, 7000, 10, 4500]
    for i, n in enumerate(sizes):
        put(p, payload(n, f"e{i}"))
        time.sleep(0.4)
    last = payload(sizes[-1], f"e{len(sizes) - 1}")
    check_local("E", p, last, "inmediato")
    env.settle()
    check_local("E", p, last, "tras sincronizar")
    check_remote("E", env, fid, "e.txt", last)

    print("F) truncate y '>' sobre un archivo ya subido")
    p = os.path.join(work, "f.txt")
    put(p, big)
    env.settle()
    os.truncate(p, 1000)
    check_local("F", p, big[:1000], "truncate a 1000")
    subprocess.run(["sh", "-c", 'printf abc > "$1"', "sh", p], check=True)
    check_local("F", p, b"abc", "> con 3 bytes")
    env.settle()
    check_local("F", p, b"abc", "tras sincronizar")
    check_remote("F", env, fid, "f.txt", b"abc")

    print("G) guardado de editor (temporal renombrado encima) durante una subida")
    p = os.path.join(work, "g.txt")
    put(p, big)
    env.settle()
    put(p, payload(9000, "g-mid"))  # starts an update upload
    time.sleep(1)
    tmp = os.path.join(work, ".goutputstream-XYZ")
    put(tmp, small)
    os.rename(tmp, p)
    check_local("G", p, small, "inmediato")
    env.settle()
    check_local("G", p, small, "tras sincronizar")
    check_remote("G", env, fid, "g.txt", small)

    print("H) reinicio de la vista: nada quedó pendiente ni duplicado")
    st = env.state()
    alive = sorted(f["name"] for f in st.values() if fid in f["parents"] and not f["trashed"])
    check("H", "archivos vivos en Drive", alive == sorted(["a.txt", "b.txt", "c.yaml", "d.txt", "e.txt", "f.txt", "g.txt"]),
          str(alive))
    check("H", "cola de subida vacía", env.queue_len() == 0)


if __name__ == "__main__":
    main()
