"""MQTT chat prototype v0.1 (B+C): server=mqtt client1 (auth+distribution),
clients=mqtt client2/3/4... direct E2EE group chat on private broker real.
Auth module is deliberately replaceable (Sit may change identity model later).
Crypto primitives mirror relay-sdk-core common.py (Ed25519/X25519/seal/sign);
relay-specific envelope phases/KV/match logic are NOT reused.
"""
import base64, hashlib, json, os, secrets, signal, sqlite3, subprocess, threading, time, uuid

import paho.mqtt.client as mqtt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

NS = ""  # topic namespace prefix, set for public-broker POC
def b64e(b): return base64.b64encode(b).decode()
def b64d(s): return base64.b64decode(s)
def canon(obj): return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
def now(): return int(time.time())

class Identity:
    def __init__(self, ed_priv=None, x_priv=None):
        self.ed = ed_priv or Ed25519PrivateKey.generate()
        self.x = x_priv or X25519PrivateKey.generate()
    @property
    def ed_pub(self): return self.ed.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    @property
    def x_pub(self): return self.x.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    @property
    def fp(self): return hashlib.sha256(self.ed_pub).hexdigest()[:16]
    def sign(self, obj): return b64e(self.ed.sign(canon(obj)))
    def export(self):
        f = lambda k: b64e(k.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()))
        return f(self.ed), f(self.x)
    @classmethod
    def import_(cls, ed_b64, x_b64):
        return cls(Ed25519PrivateKey.from_private_bytes(b64d(ed_b64)),
                   X25519PrivateKey.from_private_bytes(b64d(x_b64)))

def verify_sig(ed_pub_b64, obj, sig_b64):
    try:
        Ed25519PublicKey.from_public_bytes(b64d(ed_pub_b64)).verify(b64d(sig_b64), canon(obj)); return True
    except Exception:
        return False

def _derive(shared, info):
    return HKDF(hashes.SHA256(), 32, None, info).derive(shared)

def seal_to(recipient_x_pub_b64, plaintext: bytes) -> dict:
    eph = X25519PrivateKey.generate()
    shared = eph.exchange(X25519PublicKey.from_public_bytes(b64d(recipient_x_pub_b64)))
    key = _derive(shared, b"mqtt-chat-seal-v1"); nonce = os.urandom(12)
    return {"eph": b64e(eph.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)),
            "nonce": b64e(nonce), "ct": b64e(AESGCM(key).encrypt(nonce, plaintext, None))}

def open_sealed(identity: Identity, sealed: dict) -> bytes:
    shared = identity.x.exchange(X25519PublicKey.from_public_bytes(b64d(sealed["eph"])))
    key = _derive(shared, b"mqtt-chat-seal-v1")
    return AESGCM(key).decrypt(b64d(sealed["nonce"]), b64d(sealed["ct"]), None)

def mqtt_client(cid, username=None, password=None, tls=False):
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid, clean_session=True)
    if username: c.username_pw_set(username, password)
    if tls: c.tls_set()
    return c

# ---------------------------------------------------------------- server
class Server:
    """mqtt client1: identity registry, invite binding, signed announcement,
    per-user short-lived broker credentials + ACL. Never sees chat plaintext."""
    def __init__(self, db_path, init_addr, real_addr, server_user, server_pass,
                 passwd_file=None, acl_file=None, broker_pid_file=None, mosquitto_passwd=None,
                 init_tls=False, real_tls=False, external_real=None):
        # external_real: (username, password) shared client creds on a broker we
        # do not administer (e.g. relay EMQX Cloud); distributed sealed after auth.
        self.init_tls, self.real_tls, self.external_real = init_tls, real_tls, external_real
        self.db = sqlite3.connect(db_path, check_same_thread=False); self.lock = threading.Lock()
        self.init_addr, self.real_addr = init_addr, real_addr
        self.passwd_file, self.acl_file, self.broker_pid_file = passwd_file, acl_file, broker_pid_file
        self.mosquitto_passwd = mosquitto_passwd
        self.epoch = 1; self.challenges = {}; self.instance_id = secrets.token_hex(8)
        row = None
        try:
            self.db.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
            row = self.db.execute("SELECT v FROM meta WHERE k='identity'").fetchone()
        except Exception: pass
        if row:
            ed_priv, x_priv = row[0].split(':')
            self.identity = Identity(Ed25519PrivateKey.from_private_bytes(b64d(ed_priv)), X25519PrivateKey.from_private_bytes(b64d(x_priv)))
        else:
            self.identity = Identity()
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('identity',?)",
                            (':'.join(self.identity.export()),))
            self.db.commit()
        with self.lock:
            self.db.executescript("""
            CREATE TABLE IF NOT EXISTS users(user_id TEXT PRIMARY KEY, nickname TEXT);
            CREATE TABLE IF NOT EXISTS devices(fp TEXT PRIMARY KEY, user_id TEXT, ed_pub TEXT, x_pub TEXT, revoked INT DEFAULT 0);
            CREATE TABLE IF NOT EXISTS invites(code_hash TEXT PRIMARY KEY, expires INT, used INT DEFAULT 0);
            CREATE TABLE IF NOT EXISTS rooms(room_id TEXT PRIMARY KEY, name TEXT, creator TEXT, kind TEXT DEFAULT 'group');
            CREATE TABLE IF NOT EXISTS members(room_id TEXT, user_id TEXT, PRIMARY KEY(room_id,user_id));
            """)
            cols = [r[1] for r in self.db.execute("PRAGMA table_info(rooms)")]
            if "kind" not in cols:
                self.db.execute("ALTER TABLE rooms ADD COLUMN kind TEXT DEFAULT 'group'")
            self.db.commit()
        self.init = mqtt_client(f"chat-server-init-{self.instance_id}", tls=init_tls)
        self.init.on_message = lambda c, u, m: self._on_msg(m, via="init")
        self.real = mqtt_client(f"chat-server-real-{self.instance_id}", server_user, server_pass, tls=real_tls)
        self.real.on_message = lambda c, u, m: self._on_msg(m, via="real")

    def start(self):
        self.init.connect(*self.init_addr); self.init.subscribe(f"{NS}chat/v1/server/inbox", 1); self.init.loop_start()
        self.real.connect(*self.real_addr); self.real.subscribe(f"{NS}chat/v1/server/inbox", 1); self.real.loop_start()
        self.publish_announcement()
        self.publish_heartbeat()

    def publish_heartbeat(self):
        # Mirror of KMP ServerSession.publishHeartbeat (keep in sync).
        hb = {"type": "server_heartbeat", "epoch": self.epoch,
              "server_fp": self.identity.fp, "instance": self.instance_id, "ts": now()}
        hb["sig"] = self.identity.sign(hb)
        self.init.publish(f"{NS}chat/v1/server/heartbeat", json.dumps(hb), qos=1)

    def start_standby(self, stale_seconds=15):
        # Mirror of KMP ServerSession.startStandby: watch heartbeat, take
        # over with epoch+1 when primary goes silent.
        self.role = "standby"
        self._last_hb = now(); self._last_epoch = 0
        watch = mqtt_client(f"chat-server-standby-{self.instance_id}", tls=self.init_tls)
        def on_msg(c, u, m):
            try:
                obj = json.loads(m.payload)
                if obj.get("instance") != self.instance_id:
                    self._last_hb = now(); self._last_epoch = obj.get("epoch", 0)
            except Exception: pass
        watch.on_message = on_msg
        watch.connect(*self.init_addr)
        watch.subscribe(f"{NS}chat/v1/server/heartbeat", 1)
        watch.loop_start()
        def monitor():
            while getattr(self, "role", "") == "standby":
                time.sleep(3)
                if now() - self._last_hb > stale_seconds:
                    self.epoch = self._last_epoch + 1
                    self.role = "primary"
                    print(f"[standby] primary silent, taking over epoch={self.epoch}", flush=True)
                    self.start()
        threading.Thread(target=monitor, daemon=True).start()
        print("[standby] watching primary heartbeat", flush=True)

    def start_invite_api(self, port, admin_token):
        # Mirror of KMP invite HTTP API: POST /invite + X-Admin-Token.
        from http.server import BaseHTTPRequestHandler, HTTPServer
        server = self
        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path != "/invite":
                    return self._send(404, {"error": "not found"})
                if self.headers.get("X-Admin-Token") != admin_token:
                    return self._send(401, {"error": "unauthorized"})
                self._send(200, {"invite": server.create_invite(),
                                 "expires": now() + 86400})
            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers(); self.wfile.write(body)
            def log_message(self, *a): pass
        threading.Thread(target=HTTPServer(("0.0.0.0", port), H).serve_forever,
                         daemon=True).start()
        print(f"[invite-api] POST :{port}/invite", flush=True)

    def publish_announcement(self):
        ann = {"epoch": self.epoch, "broker_real": {"host": self.real_addr[0], "port": self.real_addr[1]},
               "server_fp": self.identity.fp, "ts": now(), "exp": now() + 86400}
        ann["sig"] = self.identity.sign(ann)
        self.init.publish(f"{NS}chat/v1/announce", json.dumps(ann), qos=1, retain=not self.external_real)

    def create_invite(self, ttl=86400):
        code = secrets.token_urlsafe(18)
        with self.lock:
            self.db.execute("INSERT INTO invites VALUES (?,?,0)",
                            (hashlib.sha256(code.encode()).hexdigest(), now() + ttl)); self.db.commit()
        return code

    def _reply(self, via, user_or_fp, obj):
        client = self.init if via == "init" else self.real
        client.publish(f"{NS}chat/v1/ctl/{user_or_fp}/in", json.dumps(obj), qos=1)

    def _device(self, fp):
        with self.lock:
            return self.db.execute("SELECT user_id,ed_pub,x_pub,revoked FROM devices WHERE fp=?", (fp,)).fetchone()

    def _on_msg(self, msg, via):
        try: req = json.loads(msg.payload)
        except Exception: return
        try: self._dispatch_req(req, via)
        except Exception as e: print(f"server handler error: {e}", flush=True)

    def _dispatch_req(self, req, via):
        t = req.get("type")
        if t == "register": self._register(req, via)
        elif t == "login_req": self._login_req(req, via)
        elif t == "login_resp": self._login_resp(req, via)
        elif t == "create_room": self._create_room(req, via)
        elif t == "add_member": self._add_member(req, via)
        elif t == "list_members": self._list_members(req, via)
        elif t == "search_users": self._search_users(req, via)
        elif t == "open_dm": self._open_dm(req, via)

    def _register(self, req, via):
        core = {k: req[k] for k in ("type", "invite", "nickname", "ed_pub", "x_pub")}
        fp = hashlib.sha256(b64d(req["ed_pub"])).hexdigest()[:16]
        if not verify_sig(req["ed_pub"], core, req.get("sig", "")):
            return self._reply(via, fp, {"type": "error", "error": "bad signature"})
        existing = self._device(fp)
        if existing:  # same device re-registering: return its user_id, invite untouched
            return self._reply(via, fp, {"type": "registered", "user_id": existing[0]})
        code_hash = hashlib.sha256(req["invite"].encode()).hexdigest()
        with self.lock:
            row = self.db.execute("SELECT expires,used FROM invites WHERE code_hash=?", (code_hash,)).fetchone()
            if not row or row[1] or row[0] < now():
                return self._reply(via, fp, {"type": "error", "error": "invite invalid/used/expired"})
            user_id = "u-" + uuid.uuid4().hex[:10]
            self.db.execute("UPDATE invites SET used=1 WHERE code_hash=?", (code_hash,))
            self.db.execute("INSERT INTO users VALUES (?,?)", (user_id, req["nickname"]))
            self.db.execute("INSERT INTO devices VALUES (?,?,?,?,0)", (fp, user_id, req["ed_pub"], req["x_pub"]))
            self.db.commit()
        self._reply(via, fp, {"type": "registered", "user_id": user_id})

    def _login_req(self, req, via):
        dev = self._device(req["fp"])
        core = {k: req[k] for k in ("type", "user_id", "fp")}
        if not dev or dev[0] != req["user_id"] or dev[3] or not verify_sig(dev[1], core, req.get("sig", "")):
            return self._reply(via, req["fp"], {"type": "error", "error": "unknown/revoked device"})
        nonce = secrets.token_hex(16); self.challenges[req["fp"]] = (nonce, now() + 120)
        self._reply(via, req["fp"], {"type": "challenge", "nonce": nonce})

    def _login_resp(self, req, via):
        dev = self._device(req["fp"]); ch = self.challenges.pop(req["fp"], None)
        core = {k: req[k] for k in ("type", "user_id", "fp", "nonce")}
        if not dev or not ch or ch[0] != req["nonce"] or ch[1] < now() or not verify_sig(dev[1], core, req.get("sig", "")):
            return self._reply(via, req["fp"], {"type": "error", "error": "challenge failed"})
        if self.external_real:
            creds = {"host": self.real_addr[0], "port": self.real_addr[1], "tls": self.real_tls,
                     "username": self.external_real[0], "password": self.external_real[1],
                     "expires": now() + 3600}
            return self._reply(via, req["fp"], {"type": "broker_creds_sealed",
                                                "sealed": seal_to(dev[2], json.dumps(creds).encode())})
        password = secrets.token_urlsafe(24)
        subprocess.run([self.mosquitto_passwd, "-b", self.passwd_file, req["user_id"], password], check=True)
        os.chmod(self.passwd_file, 0o644)
        self._regen_acl()
        self._reply(via, req["fp"], {"type": "broker_creds", "host": self.real_addr[0], "port": self.real_addr[1],
                                     "username": req["user_id"], "password": password, "expires": now() + 3600})

    def _authed(self, req):
        dev = self._device(req["fp"])
        core = {k: v for k, v in req.items() if k != "sig"}
        return dev and dev[0] == req["user_id"] and not dev[3] and verify_sig(dev[1], core, req.get("sig", ""))

    def _members(self, room_id):
        with self.lock:
            return self.db.execute(
                "SELECT m.user_id,u.nickname,d.ed_pub,d.x_pub FROM members m "
                "JOIN users u ON u.user_id=m.user_id JOIN devices d ON d.user_id=m.user_id AND d.revoked=0 "
                "WHERE m.room_id=?", (room_id,)).fetchall()

    def _create_room(self, req, via):
        if not self._authed(req): return self._reply(via, req["user_id"], {"type": "error", "error": "auth"})
        room_id = "r-" + uuid.uuid4().hex[:10]
        with self.lock:
            self.db.execute("INSERT INTO rooms VALUES (?,?,?)", (room_id, req["name"], req["user_id"]))
            self.db.execute("INSERT INTO members VALUES (?,?)", (room_id, req["user_id"])); self.db.commit()
        self._regen_acl()
        self._reply(via, req["user_id"], {"type": "room_created", "room_id": room_id, "name": req["name"]})

    def _add_member(self, req, via):
        if not self._authed(req): return self._reply(via, req["user_id"], {"type": "error", "error": "auth"})
        with self.lock:
            is_member = self.db.execute("SELECT 1 FROM members WHERE room_id=? AND user_id=?",
                                        (req["room_id"], req["user_id"])).fetchone()
            target = self.db.execute("SELECT 1 FROM users WHERE user_id=?", (req["target_user_id"],)).fetchone()
            if not is_member or not target:
                return self._reply(via, req["user_id"], {"type": "error", "error": "not member / no such user"})
            self.db.execute("INSERT OR IGNORE INTO members VALUES (?,?)", (req["room_id"], req["target_user_id"]))
            self.db.commit()
        self._regen_acl()
        members = [{"user_id": r[0], "nickname": r[1], "ed_pub": r[2], "x_pub": r[3]} for r in self._members(req["room_id"])]
        self._reply(via, req["user_id"], {"type": "member_added", "room_id": req["room_id"], "members": members})

    def _list_members(self, req, via):
        if not self._authed(req): return self._reply(via, req["user_id"], {"type": "error", "error": "auth"})
        members = [{"user_id": r[0], "nickname": r[1], "ed_pub": r[2], "x_pub": r[3]} for r in self._members(req["room_id"])]
        self._reply(via, req["user_id"], {"type": "members", "room_id": req["room_id"], "members": members})

    def _search_users(self, req, via):
        if not self._authed(req): return self._reply(via, req["user_id"], {"type": "error", "error": "auth"})
        q = "%" + req.get("query", "") + "%"
        with self.lock:
            rows = self.db.execute(
                "SELECT user_id,nickname FROM users WHERE (user_id LIKE ? OR nickname LIKE ?) AND user_id<>? LIMIT 20",
                (q, q, req["user_id"])).fetchall()
        self._reply(via, req["user_id"], {"type": "search_results",
                    "users": [{"user_id": r[0], "nickname": r[1]} for r in rows]})

    def _open_dm(self, req, via):
        """1-1 chat = background two-person room (kind=dm), reused if exists."""
        if not self._authed(req): return self._reply(via, req["user_id"], {"type": "error", "error": "auth"})
        target = req["target_user_id"]
        with self.lock:
            if not self.db.execute("SELECT 1 FROM users WHERE user_id=?", (target,)).fetchone():
                return self._reply(via, req["user_id"], {"type": "error", "error": "no such user"})
            row = self.db.execute(
                "SELECT r.room_id FROM rooms r WHERE r.kind='dm' "
                "AND EXISTS (SELECT 1 FROM members WHERE room_id=r.room_id AND user_id=?) "
                "AND EXISTS (SELECT 1 FROM members WHERE room_id=r.room_id AND user_id=?)",
                (req["user_id"], target)).fetchone()
            created = row is None
            room_id = row[0] if row else "r-" + uuid.uuid4().hex[:10]
            if created:
                self.db.execute("INSERT INTO rooms VALUES (?,?,?,'dm')", (room_id, "", req["user_id"]))
                self.db.execute("INSERT INTO members VALUES (?,?)", (room_id, req["user_id"]))
                self.db.execute("INSERT INTO members VALUES (?,?)", (room_id, target))
                self.db.commit()
        self._regen_acl()
        members = [{"user_id": r[0], "nickname": r[1], "ed_pub": r[2], "x_pub": r[3]}
                   for r in self._members(room_id)]
        self._reply(via, req["user_id"], {"type": "dm_opened", "room_id": room_id,
                    "created": created, "members": members})

    def _regen_acl(self):
        if self.external_real: return  # broker not administered by us
        with self.lock:
            users = [r[0] for r in self.db.execute("SELECT user_id FROM users")]
            lines = ["user chat-server", "topic readwrite #", ""]
            for uid in users:
                lines += [f"user {uid}", "topic write chat/v1/server/inbox",
                          "topic write chat/v1/ctl/+/in",
                          f"topic read chat/v1/ctl/{uid}/in", f"topic readwrite chat/v1/presence/{uid}",
                          "topic read chat/v1/presence/+"]
                for (room_id,) in self.db.execute("SELECT room_id FROM members WHERE user_id=?", (uid,)):
                    lines.append(f"topic readwrite chat/v1/room/{room_id}")
                lines.append("")
        with open(self.acl_file, "w") as f: f.write("\n".join(lines))
        try:
            with open(self.broker_pid_file) as f: os.kill(int(f.read().strip()), signal.SIGHUP)
        except Exception: pass

# ---------------------------------------------------------------- client
class Client:
    """mqtt client2/3/4...: local SQLite history, E2EE group chat."""
    def __init__(self, db_path, init_addr, server_ed_pub_b64, init_tls=False):
        self.init_tls = init_tls
        self.db = sqlite3.connect(db_path, check_same_thread=False); self.lock = threading.Lock()
        self.init_addr = init_addr; self.server_ed_pub = server_ed_pub_b64
        self.inbox = []; self.cond = threading.Condition(); self.pending = {}
        with self.lock:
            self.db.executescript("""
            CREATE TABLE IF NOT EXISTS me(user_id TEXT, nickname TEXT, ed_priv TEXT, x_priv TEXT);
            CREATE TABLE IF NOT EXISTS rooms(room_id TEXT PRIMARY KEY, name TEXT, room_key TEXT);
            CREATE TABLE IF NOT EXISTS peers(user_id TEXT PRIMARY KEY, nickname TEXT, ed_pub TEXT, x_pub TEXT);
            CREATE TABLE IF NOT EXISTS messages(msg_id TEXT PRIMARY KEY, room_id TEXT, sender TEXT, ts INT, text TEXT);
            """)
            cols = [r[1] for r in self.db.execute("PRAGMA table_info(rooms)")]
            if "kind" not in cols:
                self.db.execute("ALTER TABLE rooms ADD COLUMN kind TEXT DEFAULT 'group'")
            self.db.commit()
            row = self.db.execute("SELECT user_id,nickname,ed_priv,x_priv FROM me").fetchone()
        if row:
            self.user_id, self.nickname = row[0], row[1]
            self.identity = Identity.import_(row[2], row[3])
        else:
            self.user_id = self.nickname = None; self.identity = Identity()
        self.init = mqtt_client(f"chat-init-{self.identity.fp}", tls=init_tls)
        self.init.on_message = self._on_init_msg
        self.real = None

    # -- init / announcement (B)
    def connect_init(self):
        self.init.connect(*self.init_addr)
        self.init.subscribe(f"{NS}chat/v1/announce", 1)
        self.init.subscribe(f"{NS}chat/v1/ctl/{self.identity.fp}/in", 1)
        self.init.loop_start()
        ann = self._wait(lambda m: m.get("type") == "announce")
        core = {k: v for k, v in ann.items() if k not in ("sig", "type")}
        assert verify_sig(self.server_ed_pub, core, ann["sig"]), "announcement signature invalid"
        assert ann["exp"] > now(), "announcement expired"
        self.announcement = ann; return ann

    def _on_init_msg(self, c, u, m):
        obj = json.loads(m.payload)
        if m.topic == f"{NS}chat/v1/announce": obj["type"] = "announce"
        with self.cond: self.inbox.append(obj); self.cond.notify_all()

    def _wait(self, pred, timeout=10):
        deadline = time.time() + timeout
        with self.cond:
            while True:
                for i, m in enumerate(self.inbox):
                    if pred(m): return self.inbox.pop(i)
                left = deadline - time.time()
                if left <= 0: raise TimeoutError("waiting for message")
                self.cond.wait(left)

    def _send_init(self, req):
        req["sig"] = self.identity.sign(req)
        self.init.publish(f"{NS}chat/v1/server/inbox", json.dumps(req), qos=1)

    # -- register (C) + login
    def register(self, invite, nickname):
        self.nickname = nickname
        self._send_init({"type": "register", "invite": invite, "nickname": nickname,
                         "ed_pub": b64e(self.identity.ed_pub), "x_pub": b64e(self.identity.x_pub)})
        resp = self._wait(lambda m: m.get("type") in ("registered", "error"))
        if resp["type"] == "error": raise RuntimeError(resp["error"])
        self.user_id = resp["user_id"]
        ed, x = self.identity.export()
        with self.lock:
            self.db.execute("DELETE FROM me"); self.db.execute("INSERT INTO me VALUES (?,?,?,?)",
                            (self.user_id, nickname, ed, x)); self.db.commit()
        return self.user_id

    def login(self):
        self._send_init({"type": "login_req", "user_id": self.user_id, "fp": self.identity.fp})
        ch = self._wait(lambda m: m.get("type") in ("challenge", "error"))
        if ch["type"] == "error": raise RuntimeError(ch["error"])
        self._send_init({"type": "login_resp", "user_id": self.user_id, "fp": self.identity.fp, "nonce": ch["nonce"]})
        creds = self._wait(lambda m: m.get("type") in ("broker_creds", "broker_creds_sealed", "error"))
        if creds["type"] == "error": raise RuntimeError(creds["error"])
        if creds["type"] == "broker_creds_sealed":
            creds = json.loads(open_sealed(self.identity, creds["sealed"]))
        self.real = mqtt_client(f"chat-{self.user_id}-{self.identity.fp}", creds["username"], creds["password"],
                                tls=creds.get("tls", False))
        self.real.on_message = self._on_real_msg
        connected = threading.Event()
        self.real.on_connect = lambda c, u, f, rc, p=None: connected.set()
        self.real.connect(creds["host"], creds["port"]); self.real.loop_start()
        assert connected.wait(10), "broker real connect failed"
        self.real.subscribe(f"{NS}chat/v1/ctl/{self.user_id}/in", 1)
        with self.lock:
            rooms = [r[0] for r in self.db.execute("SELECT room_id FROM rooms")]
        for room_id in rooms: self.real.subscribe(f"{NS}chat/v1/room/{room_id}", 1)
        return creds

    def _send_real(self, req):
        req["sig"] = self.identity.sign(req)
        self.real.publish(f"{NS}chat/v1/server/inbox", json.dumps(req), qos=1)

    # -- rooms (one-to-many)
    def create_room(self, name):
        self._send_real({"type": "create_room", "user_id": self.user_id, "fp": self.identity.fp, "name": name})
        resp = self._wait(lambda m: m.get("type") in ("room_created", "error"))
        if resp["type"] == "error": raise RuntimeError(resp["error"])
        room_key = AESGCM.generate_key(256)
        with self.lock:
            self.db.execute("INSERT INTO rooms VALUES (?,?,?)", (resp["room_id"], name, b64e(room_key))); self.db.commit()
        self.real.subscribe(f"{NS}chat/v1/room/{resp['room_id']}", 1)
        return resp["room_id"]

    def add_member(self, room_id, target_user_id):
        self._send_real({"type": "add_member", "user_id": self.user_id, "fp": self.identity.fp,
                         "room_id": room_id, "target_user_id": target_user_id})
        resp = self._wait(lambda m: m.get("type") in ("member_added", "error"))
        if resp["type"] == "error": raise RuntimeError(resp["error"])
        with self.lock:
            room_key = b64d(self.db.execute("SELECT room_key FROM rooms WHERE room_id=?", (room_id,)).fetchone()[0])
            room_name = self.db.execute("SELECT name FROM rooms WHERE room_id=?", (room_id,)).fetchone()[0]
            for mem in resp["members"]:
                self.db.execute("INSERT OR REPLACE INTO peers VALUES (?,?,?,?)",
                                (mem["user_id"], mem["nickname"], mem["ed_pub"], mem["x_pub"]))
            self.db.commit()
        for mem in resp["members"]:
            if mem["user_id"] == self.user_id: continue
            pkg = {"type": "room_key", "room_id": room_id, "room_name": room_name,
                   "from": self.user_id, "sealed_key": seal_to(mem["x_pub"], room_key),
                   "members": resp["members"]}
            pkg["sig"] = self.identity.sign({k: v for k, v in pkg.items() if k != "sig"})
            self.real.publish(f"{NS}chat/v1/ctl/{mem['user_id']}/in", json.dumps(pkg), qos=1)

    def send_text(self, room_id, text):
        with self.lock:
            room_key = b64d(self.db.execute("SELECT room_key FROM rooms WHERE room_id=?", (room_id,)).fetchone()[0])
        nonce = os.urandom(12)
        env = {"type": "chat", "msg_id": uuid.uuid4().hex, "room_id": room_id, "sender": self.user_id,
               "ts": now(), "nonce": b64e(nonce),
               "ct": b64e(AESGCM(room_key).encrypt(nonce, text.encode(), room_id.encode()))}
        env["sig"] = self.identity.sign({k: v for k, v in env.items() if k != "sig"})
        self.real.publish(f"{NS}chat/v1/room/{room_id}", json.dumps(env), qos=1)
        self._store(env["msg_id"], room_id, self.user_id, env["ts"], text)
        # app-layer ack/retry (broker QoS1 delivery observed lossy on EMQX Serverless WSS)
        with self.lock:
            peers = [r[0] for r in self.db.execute("SELECT user_id FROM peers WHERE user_id!=?", (self.user_id,))]
        self.pending[env["msg_id"]] = {"env": env, "awaiting": set(peers), "tries": 0}
        threading.Thread(target=self._retry_loop, args=(env["msg_id"],), daemon=True).start()
        return env["msg_id"]

    def _retry_loop(self, msg_id):
        for _ in range(5):
            time.sleep(3)
            p = self.pending.get(msg_id)
            if not p or not p["awaiting"]: return
            p["tries"] += 1
            self.real.publish(f"{NS}chat/v1/room/{p['env']['room_id']}", json.dumps(p["env"]), qos=1)

    def acked(self, msg_id):
        p = self.pending.get(msg_id)
        return bool(p) and not p["awaiting"]

    def _store(self, msg_id, room_id, sender, ts, text):
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?)", (msg_id, room_id, sender, ts, text))
            self.db.commit()

    def history(self, room_id):
        with self.lock:
            return self.db.execute("SELECT sender,text FROM messages WHERE room_id=? ORDER BY ts,rowid",
                                   (room_id,)).fetchall()

    def _on_real_msg(self, c, u, m):
        obj = json.loads(m.payload)
        if obj.get("type") == "room_key":
            room_key = open_sealed(self.identity, obj["sealed_key"])
            with self.lock:
                self.db.execute("INSERT OR REPLACE INTO rooms VALUES (?,?,?)",
                                (obj["room_id"], obj["room_name"], b64e(room_key)))
                for mem in obj["members"]:
                    self.db.execute("INSERT OR REPLACE INTO peers VALUES (?,?,?,?)",
                                    (mem["user_id"], mem["nickname"], mem["ed_pub"], mem["x_pub"]))
                self.db.commit()
            self.real.subscribe(f"{NS}chat/v1/room/{obj['room_id']}", 1)
            with self.cond: self.inbox.append(obj); self.cond.notify_all()
        elif obj.get("type") == "ack":
            p = self.pending.get(obj.get("msg_id"))
            if p: p["awaiting"].discard(obj.get("from"))
            with self.cond: self.inbox.append(obj); self.cond.notify_all()
        elif obj.get("type") == "chat":
            if obj["sender"] == self.user_id: return
            ack = {"type": "ack", "msg_id": obj["msg_id"], "room_id": obj["room_id"], "from": self.user_id}
            ack["sig"] = self.identity.sign(ack)
            self.real.publish(f"{NS}chat/v1/ctl/{obj['sender']}/in", json.dumps(ack), qos=1)
            with self.lock:
                seen = self.db.execute("SELECT 1 FROM messages WHERE msg_id=?", (obj["msg_id"],)).fetchone()
            if seen: return
            with self.lock:
                peer = self.db.execute("SELECT ed_pub FROM peers WHERE user_id=?", (obj["sender"],)).fetchone()
                room = self.db.execute("SELECT room_key FROM rooms WHERE room_id=?", (obj["room_id"],)).fetchone()
            if not peer or not room: return
            core = {k: v for k, v in obj.items() if k != "sig"}
            if not verify_sig(peer[0], core, obj["sig"]): return
            text = AESGCM(b64d(room[0])).decrypt(b64d(obj["nonce"]), b64d(obj["ct"]), obj["room_id"].encode()).decode()
            self._store(obj["msg_id"], obj["room_id"], obj["sender"], obj["ts"], text)
            with self.cond: self.inbox.append({**obj, "text": text}); self.cond.notify_all()
        else:
            with self.cond: self.inbox.append(obj); self.cond.notify_all()
