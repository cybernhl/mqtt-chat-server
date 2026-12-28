package chat.shared

/**
 * Server (mqtt client1) core logic: identity verification + distribution.
 * Port of the verified Python prototype; transport/crypto/store injected so
 * the same core runs on Android / Desktop JVM / iOS.
 * Canonical signing bytes are supplied by the caller (JSON layer) to keep
 * this module free of a serialization dependency for now.
 */
class ServerCore(
    private val crypto: Crypto,
    private val store: Store,
    private val brokerRealHost: String,
    private val brokerRealPort: Int,
    /** Issue per-user broker password + refresh ACL on the private broker. */
    private val issueBrokerPassword: (userId: String) -> String,
    private val nowSeconds: () -> Long,
) {
    var epoch: Long = 1
        private set
    private val challenges = mutableMapOf<String, Pair<String, Long>>()

    fun announcement(): Announcement {
        val ts = nowSeconds()
        val core = "announce|$epoch|$brokerRealHost|$brokerRealPort|${crypto.serverFp}|$ts|${ts + 86400}"
        return Announcement(epoch, brokerRealHost, brokerRealPort, crypto.serverFp, ts, ts + 86400,
            crypto.sign(core.encodeToByteArray()))
    }

    fun createInvite(ttlSeconds: Long = 86400): String {
        val code = crypto.randomToken()
        store.putInvite(crypto.sha256Hex(code.encodeToByteArray()), nowSeconds() + ttlSeconds)
        return code
    }

    /** C: invite-code first binding of a device key. */
    fun register(invite: String, nickname: String, edPubB64: String, xPubB64: String,
                 canonical: ByteArray, sigB64: String): ServerResult {
        if (!crypto.verify(edPubB64, canonical, sigB64)) return ServerResult.Error("bad signature")
        val hash = crypto.sha256Hex(invite.encodeToByteArray())
        val inv = store.invite(hash) ?: return ServerResult.Error("invite invalid")
        if (inv.second || inv.first < nowSeconds()) return ServerResult.Error("invite used/expired")
        val userId = crypto.randomId("u-")
        val fp = crypto.sha256Hex(edPubB64.encodeToByteArray()).take(16)
        store.markInviteUsed(hash)
        store.putUser(User(userId, nickname))
        store.putDevice(Device(fp, userId, edPubB64, xPubB64))
        return ServerResult.Registered(userId)
    }

    fun loginRequest(userId: String, fp: String, canonical: ByteArray, sigB64: String): ServerResult {
        val dev = store.device(fp)
        if (dev == null || dev.userId != userId || dev.revoked ||
            !crypto.verify(dev.edPubB64, canonical, sigB64)) return ServerResult.Error("unknown/revoked device")
        val nonce = crypto.randomToken(16)
        challenges[fp] = nonce to nowSeconds() + 120
        return ServerResult.Challenge(nonce)
    }

    fun loginResponse(userId: String, fp: String, nonce: String,
                      canonical: ByteArray, sigB64: String): ServerResult {
        val dev = store.device(fp)
        val ch = challenges.remove(fp)
        if (dev == null || ch == null || ch.first != nonce || ch.second < nowSeconds() ||
            !crypto.verify(dev.edPubB64, canonical, sigB64)) return ServerResult.Error("challenge failed")
        val password = issueBrokerPassword(userId)
        return ServerResult.Creds(BrokerCreds(brokerRealHost, brokerRealPort, userId, password, nowSeconds() + 3600))
    }

    private fun authed(userId: String, fp: String, canonical: ByteArray, sigB64: String): Boolean {
        val dev = store.device(fp) ?: return false
        return dev.userId == userId && !dev.revoked && crypto.verify(dev.edPubB64, canonical, sigB64)
    }

    fun createRoom(userId: String, fp: String, name: String,
                   canonical: ByteArray, sigB64: String): ServerResult {
        if (!authed(userId, fp, canonical, sigB64)) return ServerResult.Error("auth")
        val roomId = crypto.randomId("r-")
        store.putRoom(Room(roomId, name, userId))
        store.addMember(roomId, userId)
        return ServerResult.RoomCreated(roomId, name)
    }

    fun addMember(userId: String, fp: String, roomId: String, targetUserId: String,
                  canonical: ByteArray, sigB64: String): ServerResult {
        if (!authed(userId, fp, canonical, sigB64)) return ServerResult.Error("auth")
        if (!store.isMember(roomId, userId) || store.user(targetUserId) == null)
            return ServerResult.Error("not member / no such user")
        store.addMember(roomId, targetUserId)
        return ServerResult.Members(roomId, members(roomId))
    }

    fun members(roomId: String): List<MemberInfo> = store.memberIds(roomId).mapNotNull { uid ->
        val u = store.user(uid) ?: return@mapNotNull null
        // device lookup by user is via store scan in SQLite actual; placeholder fields filled there
        MemberInfo(uid, u.nickname, "", "")
    }

    fun users(): List<User> = store.users()
    fun rooms(): List<Room> = store.rooms()
}
