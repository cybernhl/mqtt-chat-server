/* Two web clients vs headless JVM ServerSession: register (Chinese nick),
 * search, DM, bidirectional E2EE chat. Run from mqtt-chat-web checkout. */
const mqtt = require(process.cwd() + "/node_modules/mqtt");
const sodium = require(process.cwd() + "/node_modules/libsodium-wrappers");
const { ChatCore } = require(process.cwd() + "/core.js");
async function mk(invite, nick) {
  const c = await ChatCore.create({ mqtt, sodium, namespace: "e2e-test/" });
  c.newIdentity();
  await c.connectInit("ws://127.0.0.1:18883", process.env.PUB);
  const uid = await c.register(invite, nick);
  await c.login(18084);
  console.log("PASS", nick, uid);
  return c;
}
(async () => {
  const a = await mk(process.env.I1, "Neo驗證");
  const b = await mk(process.env.I2, "冠冠驗證");
  const users = await a.searchUsers("冠冠驗證");
  const target = users.find((u) => u.user_id === b.userId);
  if (!target) throw new Error("search missed target");
  console.log("PASS search", target.nickname);
  const room = await a.openDm(target.user_id);
  await b._wait((m) => m.type === "room_key", 20000);
  console.log("PASS dm", room);
  await new Promise((r) => setTimeout(r, 1500));
  await a.sendText(room, "Neo 對冠冠說話");
  const got = await b._wait((m) => m.type === "chat", 20000);
  if (got.text !== "Neo 對冠冠說話") throw new Error("bad text " + got.text);
  console.log("PASS b received, nickname:", b.peers[got.sender].nickname);
  await b.sendText(room, "冠冠回覆");
  const got2 = await a._wait((m) => m.type === "chat", 20000);
  if (got2.text !== "冠冠回覆") throw new Error("bad reply");
  console.log("ALL PASS (ServerSession JVM + web clients)");
  process.exit(0);
})().catch((e) => { console.error("FAIL", e.message); process.exit(1); });
