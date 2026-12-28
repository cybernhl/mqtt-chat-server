package chat.shared

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.runBlocking
import java.io.File

/** Headless server for CI e2e: args initHost initPort realHost realPort ns dbPath
 *  Prints SERVER_PUBKEY / INVITE_1 / INVITE_2 / READY, then serves forever. */
fun main(args: Array<String>) = runBlocking {
    val initHost = args[0]; val initPort = args[1]; val realHost = args[2]
    val realPort = args[3]; val ns = args[4]; val dbPath = args[5]
    val store = platformStore(dbPath)
    val session = ServerSession.create(store, CoroutineScope(Dispatchers.Default),
        namespace = ns, onStatus = { println("STATUS $it") })
    session.start(initHost, initPort.toInt(), realHost, realPort.toInt(),
        "chat-server", "server-secret", "chat-client", "client-secret", wsPort = 18084)
    println("SERVER_PUBKEY=${session.serverPubB64}")
    println("INVITE_1=${session.createInvite()}")
    println("INVITE_2=${session.createInvite()}")
    println("READY")
    System.out.flush()
    while (true) Thread.sleep(60_000)
}
