package chat.server

import androidx.compose.foundation.layout.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import chat.shared.InMemoryStore
import chat.shared.ServerCore
import chat.shared.platformCrypto

/** Server (mqtt client1) admin UI: status, invite codes, users/rooms.
 *  Transport/crypto wiring is next step; UI talks to ServerCore only. */
@Composable
fun App() {
    var running by remember { mutableStateOf(false) }
    var invite by remember { mutableStateOf("") }
    var status by remember { mutableStateOf("未啟動") }
    val core = remember {
        runCatching {
            ServerCore(platformCrypto(), InMemoryStore(), "127.0.0.1", 18884,
                issueBrokerPassword = { "TODO" }, nowSeconds = { 0L })
        }.getOrNull()
    }
    MaterialTheme {
        Column(Modifier.fillMaxSize().padding(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
            Text("MQTT 聊天 Server（client1）", style = MaterialTheme.typography.headlineSmall)
            Text("狀態：$status")
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(onClick = {
                    running = !running
                    status = if (running) "運行中（transport 待接）" else "已停止"
                }) { Text(if (running) "停止" else "啟動") }
                Button(onClick = {
                    invite = core?.createInvite() ?: "crypto actual 尚未接上"
                }) { Text("產生邀請碼") }
            }
            if (invite.isNotEmpty()) Text("邀請碼（一次性）：$invite")
            Text("使用者：${core?.users()?.size ?: 0}　房間：${core?.rooms()?.size ?: 0}")
            core?.users()?.forEach { Text("・${it.nickname} (${it.userId})") }
            core?.rooms()?.forEach { Text("房間：${it.name} (${it.roomId})") }
        }
    }
}
