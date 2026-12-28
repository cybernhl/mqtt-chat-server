"""Production entry: Python MQTT chat server (client1). Mirror of KMP ServerSession; keep in sync.

Env: INIT_HOST INIT_PORT INIT_TLS REAL_HOST REAL_PORT REAL_TLS
     SERVER_USER SERVER_PASS CLIENT_USER CLIENT_PASS(external broker shared creds)
     NAMESPACE DB_PATH INVITE_API_PORT ADMIN_TOKEN STANDBY
Identity persists in DB meta. Announcement/heartbeat republished every 3s
(public init brokers do not replay retained).
"""
import os, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import chat_proto
from chat_proto import Server, b64e

def env(k, d=""): return os.environ.get(k, d)

chat_proto.NS = env("NAMESPACE", "mqtt-chat-test/")
srv = Server(
    env("DB_PATH", "server.db"),
    (env("INIT_HOST", "broker.emqx.io"), int(env("INIT_PORT", "8883"))),
    (env("REAL_HOST"), int(env("REAL_PORT", "8883"))),
    env("SERVER_USER") or None, env("SERVER_PASS") or None,
    init_tls=env("INIT_TLS", "1") == "1", real_tls=env("REAL_TLS", "1") == "1",
    external_real=(env("CLIENT_USER"), env("CLIENT_PASS")) if env("CLIENT_USER") else None,
)
print("SERVER_PUBKEY=" + b64e(srv.identity.ed_pub), flush=True)
if env("STANDBY") == "1":
    srv.start_standby()
else:
    srv.start()
    def republish():
        while True:
            time.sleep(3); srv.publish_announcement(); srv.publish_heartbeat()
    threading.Thread(target=republish, daemon=True).start()
port = int(env("INVITE_API_PORT", "0"))
if port:
    srv.start_invite_api(port, env("ADMIN_TOKEN"))
print("READY", flush=True)
while True:
    time.sleep(3600)
