"""End-to-end demo: 2 local mosquitto (init anon / real private+ACL),
server (client1) + 3 clients (client2/3/4) group chat, SQLite both sides."""
import os, shutil, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from chat_proto import Server, Client, b64e, mqtt_client

BASE = os.path.dirname(os.path.abspath(__file__))
RUN = os.path.join(BASE, "run")
VENDOR = os.path.expanduser("~/workspace/api-relay-mqtt-ssh/poc/vendor/mosquitto")
MOSQUITTO = os.environ.get("MOSQUITTO", os.path.join(VENDOR, "sbin/mosquitto"))
MOSQ_PASSWD = os.environ.get("MOSQUITTO_PASSWD", os.path.join(VENDOR, "bin/mosquitto_passwd"))
ENV = {**os.environ, "LD_LIBRARY_PATH": os.path.join(VENDOR, "lib")}
INIT, REAL = ("127.0.0.1", 18883), ("127.0.0.1", 18884)

def main():
    shutil.rmtree(RUN, ignore_errors=True); os.makedirs(RUN)
    os.chmod(BASE, 0o755); os.chmod(RUN, 0o755)
    passwd, acl, pid_file = (os.path.join(RUN, n) for n in ("passwd", "acl", "real.pid"))
    subprocess.run([MOSQ_PASSWD, "-b", "-c", passwd, "chat-server", "server-secret"], check=True, env=ENV)
    os.chmod(passwd, 0o644)  # mosquitto drops to nobody; prototype only
    open(acl, "w").write("user chat-server\ntopic readwrite #\n")
    procs = []
    for name, port, extra in (("init", INIT[1], "allow_anonymous true"),
                              ("real", REAL[1], f"allow_anonymous false\npassword_file {passwd}\nacl_file {acl}")):
        conf = os.path.join(RUN, f"{name}.conf")
        open(conf, "w").write(f"listener {port} 127.0.0.1\n{extra}\n")
        procs.append(subprocess.Popen([MOSQUITTO, "-c", conf], env=ENV,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    open(pid_file, "w").write(str(procs[1].pid))
    time.sleep(1.0)
    try:
        server = Server(os.path.join(RUN, "server.db"), INIT, REAL, "chat-server", "server-secret",
                        passwd, acl, pid_file, MOSQ_PASSWD)
        server.start(); time.sleep(0.5)
        print("PASS server up, signed announcement on init broker")

        clients = {}
        for name in ("Alice", "Bob", "Carol"):
            c = Client(os.path.join(RUN, f"{name}.db"), INIT, b64e(server.identity.ed_pub))
            ann = c.connect_init()
            assert ann["broker_real"]["port"] == REAL[1]
            uid = c.register(server.create_invite(), name)
            c.login(); clients[name] = c
            print(f"PASS {name} invite-bound {uid}, challenge login, broker creds issued")

        # invite reuse must fail
        d = Client(os.path.join(RUN, "Dave.db"), INIT, b64e(server.identity.ed_pub)); d.connect_init()
        code = server.create_invite(); d.register(code, "Dave")
        e = Client(os.path.join(RUN, "Eve.db"), INIT, b64e(server.identity.ed_pub)); e.connect_init()
        try:
            e.register(code, "Eve"); raise AssertionError("invite reuse accepted!")
        except RuntimeError:
            print("PASS invite code is one-time (reuse rejected)")

        room = clients["Alice"].create_room("測試群組")
        clients["Alice"].add_member(room, clients["Bob"].user_id)
        clients["Alice"].add_member(room, clients["Carol"].user_id)
        for name in ("Bob", "Carol"):
            clients[name]._wait(lambda m: m.get("type") == "room_key")
        print(f"PASS group room {room} created, room key wrapped per member")

        clients["Alice"].send_text(room, "大家好，這是群組第一則")
        for name in ("Bob", "Carol"):
            got = clients[name]._wait(lambda m: m.get("type") == "chat")
            assert got["text"] == "大家好，這是群組第一則", got
        clients["Bob"].send_text(room, "Bob 收到，回覆一則")
        got = clients["Alice"]._wait(lambda m: m.get("type") == "chat")
        assert got["text"] == "Bob 收到，回覆一則"
        print("PASS one-to-many E2EE group messages decrypted by all members")

        for name, c in clients.items():
            hist = c.history(room)
            assert len(hist) >= 1, (name, hist)
            print(f"PASS {name} SQLite history: {hist}")

        # unauthenticated connect to private broker real must fail
        bad = mqtt_client("intruder", "nobody", "wrong")
        rc_holder = []
        bad.on_connect = lambda c, u, f, rc, p=None: rc_holder.append(rc)
        bad.connect(*REAL); bad.loop_start(); time.sleep(1.5); bad.loop_stop()
        assert rc_holder and str(rc_holder[0]) != "Success", rc_holder
        print(f"PASS unauthenticated client rejected by broker real ({rc_holder[0]})")

        # Dave is registered but not a room member: ACL must block room subscription
        d.login(); received = []
        d.real.on_message = lambda c, u, m: received.append(m.payload)
        d.real.subscribe(f"chat/v1/room/{room}", 1); time.sleep(0.5)
        clients["Alice"].send_text(room, "非成員不該看到")
        time.sleep(1.5)
        assert not received, received
        print("PASS non-member blocked by broker ACL (no room traffic)")
        print("\nALL PASS")
    finally:
        for p in procs: p.terminate()

if __name__ == "__main__":
    main()
