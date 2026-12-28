package chat.shared

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

/**
 * Server (mqtt client1) session: transport wiring mirroring the verified
 * Python prototype. UI is only display/settings; all logic lives here so
 * Desktop can verify and Android runs the same code.
 * External broker mode: shared client creds distributed sealed after auth.
 */
class ServerSession(
    private var crypto: ClientCrypto,
    val store: Store,
    private val scope: CoroutineScope,
    private val namespace: String = "",
    private val onStatus: (String) -> Unit = {},
) {
    var epoch: Long = 1
    private var init: ClientTransport? = null
    private var real: ClientTransport? = null
    private val challenges = mutableMapOf<String, Pair<String, Long>>()
    private var realHost = ""; private var realPort = 8883
    private var clientUser = ""; private var clientPass = ""; private var wsPort = 8084
    var running = false; private set

    val serverPubB64 get() = crypto.edPubB64
    /** Fixed identity: when true, regenerate is refused and identity persists. */
    var identityFixed: Boolean
        get() = store.meta("identity_fixed") == "1"
        set(v) = store.putMeta("identity_fixed", if (v) "1" else "0")

    /** Generate a fresh server identity. Refused while fixed or running. */
    fun regenerateIdentity(): Boolean {
        if (identityFixed || running) return false
        crypto = platformClientCrypto()
        val (ed, x) = crypto.exportPrivateKeys()
        store.putMeta("server_identity", "$ed:$x")
        onStatus("已產生新 server 身分金鑰")
        return true
    }
    var role: String = "primary"; private set
    // Standby shares server identity (copied DB), so heartbeat filtering
    // must be by instance, not by identity fingerprint.
    private val instanceId = crypto.sha256Hex(crypto.randomBytes(8)).take(16)
    private var lastHeartbeatAt: Long = 0
    private var lastEpochSeen: Long = 0

    companion object {
        /** Identity persisted in store meta: restart keeps the same server pubkey. */
        fun create(store: Store, scope: CoroutineScope, namespace: String = "",
                   onStatus: (String) -> Unit = {}): ServerSession {
            val saved = store.meta("server_identity")
            val crypto = if (saved != null) {
                val (ed, x) = saved.split(":")
                platformClientCrypto(ed, x)
            } else {
                platformClientCrypto().also {
                    val (ed, x) = it.exportPrivateKeys()
                    store.putMeta("server_identity", "$ed:$x")
                }
            }
            return ServerSession(crypto, store, scope, namespace, onStatus)
        }
    }
    fun users() = store.users()
    fun rooms() = store.rooms()

    private fun t(s: String) = namespace + s
    private fun sign(fields: Map<String, Any?>) =
        fields + ("sig" to crypto.sign(Canon.of(fields).encodeToByteArray()))
    private fun verify(edPub: String, req: Map<String, Any?>) =
        crypto.verify(edPub, Canon.of(req - "sig").encodeToByteArray(), req["sig"] as? String ?: "")

    /** Start invite HTTP API (call after start). */
    fun startInviteApi(port: Int, adminToken: String) {
        startInviteHttp(port, adminToken) {
            val code = createInvite()
            Json.encode(mapOf("invite" to code, "expires" to nowSeconds() + 86400))
        }
        onStatus("邀請碼 API 已啟動：POST :$port/invite")
    }

    fun createInvite(ttlSeconds: Long = 86400): String {
        val code = b64(crypto.randomBytes(18)).replace("=", "")
            .replace("+", "-").replace("/", "_")
        store.putInvite(crypto.sha256Hex(code.encodeToByteArray()), nowSeconds() + ttlSeconds)
        return code
    }

    suspend fun start(initHost: String, initPort: Int, realHost: String, realPort: Int,
                      serverUser: String, serverPass: String,
                      clientUser: String, clientPass: String,
                      wsPort: Int = 8084) {
        this.wsPort = wsPort
        this.realHost = realHost; this.realPort = realPort
        this.clientUser = clientUser; this.clientPass = clientPass
        val initT = platformClientTransport(); init = initT
        initT.onMessage { _, payload -> handle(Json.decodeObject(payload), viaReal = false) }
        initT.connect(initHost, initPort, "chat-server-init-${crypto.fp}", null, null)
        initT.subscribe(t(Topics.SERVER_INBOX))
        val realT = platformClientTransport(); real = realT
        realT.onMessage { _, payload -> handle(Json.decodeObject(payload), viaReal = true) }
        realT.connect(realHost, realPort, "chat-server-real-${crypto.fp}", serverUser, serverPass)
        realT.subscribe(t(Topics.SERVER_INBOX))
        running = true
        publishAnnouncement()
        scope.launch { while (running) { delay(3_000); publishAnnouncement(); publishHeartbeat() } }
        onStatus("運行中：公告已發布，broker real=$realHost")
    }

    fun stop() { running = false; init?.disconnect(); real?.disconnect(); onStatus("已停止") }

    private fun publishHeartbeat() {
        val hb = sign(mapOf<String, Any?>("type" to "server_heartbeat",
            "epoch" to epoch, "server_fp" to crypto.fp, "instance" to instanceId, "ts" to nowSeconds()))
        init?.publish(t("chat/v1/server/heartbeat"), Json.encode(hb))
    }

    /**
     * Standby (phase 2 prep): watch primary heartbeat on init broker;
     * if stale > staleSeconds, take over with epoch+1 (fencing: clients
     * trust only the highest-epoch announcement). Same DB/settings assumed
     * replicated by operator for now.
     */
    suspend fun startStandby(initHost: String, initPort: Int, realHost: String, realPort: Int,
                             serverUser: String, serverPass: String,
                             clientUser: String, clientPass: String,
                             staleSeconds: Long = 15) {
        role = "standby"
        val watch = platformClientTransport(); init = watch
        watch.onMessage { topic, payload ->
            if (topic.endsWith("chat/v1/server/heartbeat")) {
                val obj = Json.decodeObject(payload)
                if (obj["instance"] != instanceId) {
                    lastHeartbeatAt = nowSeconds()
                    lastEpochSeen = (obj["epoch"] as Number).toLong()
                }
            }
        }
        watch.connect(initHost, initPort, "chat-server-standby-${crypto.fp}", null, null)
        watch.subscribe(t("chat/v1/server/heartbeat"))
        lastHeartbeatAt = nowSeconds()
        onStatus("待命中：監看主 server heartbeat（${staleSeconds}s 無訊號接管）")
        scope.launch {
            while (role == "standby") {
                delay(3_000)
                if (nowSeconds() - lastHeartbeatAt > staleSeconds) {
                    epoch = lastEpochSeen + 1
                    role = "primary"
                    onStatus("主 server heartbeat 中斷，接管 epoch=$epoch")
                    runCatching {
                        start(initHost, initPort, realHost, realPort,
                            serverUser, serverPass, clientUser, clientPass)
                    }.onFailure { onStatus("接管失敗：${it.message}") }
                }
            }
        }
    }

    private fun publishAnnouncement() {
        val ts = nowSeconds()
        val ann = sign(mapOf<String, Any?>(
            "epoch" to epoch,
            "broker_real" to mapOf("host" to realHost, "port" to realPort),
            "server_fp" to crypto.fp, "ts" to ts, "exp" to ts + 86400))
        init?.publish(t(Topics.ANNOUNCE), Json.encode(ann))
    }

    private fun reply(viaReal: Boolean, target: String, obj: Map<String, Any?>) {
        (if (viaReal) real else init)?.publish(t(Topics.ctl(target)), Json.encode(obj))
    }
    private fun error(viaReal: Boolean, target: String, msg: String) =
        reply(viaReal, target, mapOf("type" to "error", "error" to msg))

    private fun authed(req: Map<String, Any?>): Boolean {
        val dev = store.device(req["fp"] as? String ?: "") ?: return false
        return dev.userId == req["user_id"] && !dev.revoked && verify(dev.edPubB64, req)
    }
    private fun members(roomId: String): List<Map<String, Any?>> =
        store.memberIds(roomId).mapNotNull { uid ->
            val u = store.user(uid) ?: return@mapNotNull null
            val d = store.deviceByUser(uid) ?: return@mapNotNull null
            mapOf("user_id" to uid, "nickname" to u.nickname,
                "ed_pub" to d.edPubB64, "x_pub" to d.xPubB64)
        }

    private fun handle(req: Map<String, Any?>, viaReal: Boolean) {
        try {
            when (req["type"]) {
                "register" -> {
                    val edPub = req["ed_pub"] as String
                    val fp = crypto.sha256Hex(unb64(edPub)).take(16)
                    if (!verify(edPub, req)) return error(viaReal, fp, "bad signature")
                    store.device(fp)?.let {
                        return reply(viaReal, fp, mapOf("type" to "registered", "user_id" to it.userId))
                    }
                    val hash = crypto.sha256Hex((req["invite"] as String).encodeToByteArray())
                    val inv = store.invite(hash)
                    if (inv == null || inv.second || inv.first < nowSeconds())
                        return error(viaReal, fp, "invite invalid/used/expired")
                    val userId = "u-" + crypto.sha256Hex(crypto.randomBytes(16)).take(10)
                    store.markInviteUsed(hash)
                    store.putUser(User(userId, req["nickname"] as String))
                    store.putDevice(Device(fp, userId, edPub, req["x_pub"] as String))
                    reply(viaReal, fp, mapOf("type" to "registered", "user_id" to userId))
                    onStatus("新使用者註冊：${req["nickname"]} ($userId)")
                }
                "login_req" -> {
                    val fp = req["fp"] as String
                    val dev = store.device(fp)
                    if (dev == null || dev.userId != req["user_id"] || dev.revoked || !verify(dev.edPubB64, req))
                        return error(viaReal, fp, "unknown/revoked device")
                    val nonce = crypto.sha256Hex(crypto.randomBytes(16)).take(32)
                    challenges[fp] = nonce to nowSeconds() + 120
                    reply(viaReal, fp, mapOf("type" to "challenge", "nonce" to nonce))
                }
                "login_resp" -> {
                    val fp = req["fp"] as String
                    val dev = store.device(fp); val ch = challenges.remove(fp)
                    if (dev == null || ch == null || ch.first != req["nonce"] ||
                        ch.second < nowSeconds() || !verify(dev.edPubB64, req))
                        return error(viaReal, fp, "challenge failed")
                    val creds = Json.encode(mapOf<String, Any?>(
                        "host" to realHost, "port" to realPort, "tls" to (realPort == 8883), "ws_port" to wsPort,
                        "username" to clientUser, "password" to clientPass,
                        "expires" to nowSeconds() + 3600))
                    reply(viaReal, fp, mapOf("type" to "broker_creds_sealed",
                        "sealed" to crypto.sealTo(dev.xPubB64, creds.encodeToByteArray())))
                }
                "create_room" -> {
                    val uid = req["user_id"] as String
                    if (!authed(req)) return error(viaReal, uid, "auth")
                    val roomId = "r-" + crypto.sha256Hex(crypto.randomBytes(16)).take(10)
                    store.putRoom(Room(roomId, req["name"] as String, uid))
                    store.addMember(roomId, uid)
                    reply(viaReal, uid, mapOf("type" to "room_created",
                        "room_id" to roomId, "name" to req["name"]))
                }
                "add_member" -> {
                    val uid = req["user_id"] as String
                    if (!authed(req)) return error(viaReal, uid, "auth")
                    val roomId = req["room_id"] as String
                    val target = req["target_user_id"] as String
                    if (!store.isMember(roomId, uid) || store.user(target) == null)
                        return error(viaReal, uid, "not member / no such user")
                    store.addMember(roomId, target)
                    reply(viaReal, uid, mapOf("type" to "member_added",
                        "room_id" to roomId, "members" to members(roomId)))
                }
                "list_members" -> {
                    val uid = req["user_id"] as String
                    if (!authed(req)) return error(viaReal, uid, "auth")
                    reply(viaReal, uid, mapOf("type" to "members",
                        "room_id" to req["room_id"], "members" to members(req["room_id"] as String)))
                }
                "search_users" -> {
                    val uid = req["user_id"] as String
                    if (!authed(req)) return error(viaReal, uid, "auth")
                    val q = (req["query"] as? String ?: "").lowercase()
                    val found = store.users().filter {
                        it.userId != uid && (q.isEmpty() || it.userId.lowercase().contains(q) ||
                            it.nickname.lowercase().contains(q))
                    }.take(20).map { mapOf("user_id" to it.userId, "nickname" to it.nickname) }
                    reply(viaReal, uid, mapOf("type" to "search_results", "users" to found))
                }
                "open_dm" -> {
                    val uid = req["user_id"] as String
                    if (!authed(req)) return error(viaReal, uid, "auth")
                    val target = req["target_user_id"] as String
                    if (store.user(target) == null) return error(viaReal, uid, "no such user")
                    val existing = store.rooms().firstOrNull { r ->
                        r.kind == "dm" && store.isMember(r.roomId, uid) && store.isMember(r.roomId, target)
                    }
                    val roomId = existing?.roomId
                        ?: ("r-" + crypto.sha256Hex(crypto.randomBytes(16)).take(10))
                    if (existing == null) {
                        store.putRoom(Room(roomId, "", uid, "dm"))
                        store.addMember(roomId, uid); store.addMember(roomId, target)
                    }
                    reply(viaReal, uid, mapOf("type" to "dm_opened", "room_id" to roomId,
                        "created" to (existing == null), "members" to members(roomId)))
                }
            }
        } catch (e: Exception) { onStatus("handler error: ${e.message}") }
    }
}

/** Invite-code HTTP API: POST /invite with header X-Admin-Token.
 *  Returns {"invite":"...","expires":...}. Admin token is operator-set,
 *  never shipped in public clients. */
expect fun startInviteHttp(port: Int, adminToken: String, handler: () -> String)
