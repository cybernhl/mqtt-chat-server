package chat.shared

actual fun startInviteHttp(port: Int, adminToken: String, handler: () -> String) {
    Thread {
        val server = java.net.ServerSocket(port)
        while (true) {
            val socket = server.accept()
            Thread {
                socket.use { s ->
                    val reader = s.getInputStream().bufferedReader()
                    val requestLine = reader.readLine() ?: return@Thread
                    var tokenOk = false
                    while (true) {
                        val line = reader.readLine() ?: break
                        if (line.isEmpty()) break
                        if (line.lowercase().startsWith("x-admin-token:") &&
                            line.substringAfter(":").trim() == adminToken) tokenOk = true
                    }
                    val (code, body) = when {
                        !requestLine.startsWith("POST /invite") ->
                            404 to """{"error":"not found"}"""
                        !tokenOk -> 401 to """{"error":"unauthorized"}"""
                        else -> 200 to handler()
                    }
                    val out = s.getOutputStream()
                    out.write(("HTTP/1.1 $code OK\r\nContent-Type: application/json\r\n" +
                        "Access-Control-Allow-Origin: *\r\n" +
                        "Content-Length: ${body.encodeToByteArray().size}\r\n\r\n$body")
                        .encodeToByteArray())
                    out.flush()
                }
            }.start()
        }
    }.apply { isDaemon = true }.start()
}
