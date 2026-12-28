package chat.server

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import chat.shared.ServerSession
import chat.shared.platformClientCrypto
import chat.shared.platformStore
import kotlinx.coroutines.launch

/**
 * Server (mqtt client1) admin UI — display/settings only.
 * All logic in shared ServerSession (same code Desktop + Android).
 * Shows: server pubkey, namespace, invite codes, users/rooms,
 * standby/backup status (phase 2 interface, display only for now).
 */
@Composable
fun App(dbPath: String = "chat-server.db") {
    var status by remember { mutableStateOf("未啟動") }
    var invite by remember { mutableStateOf("") }
    var initHost by remember { mutableStateOf("broker.emqx.io") }
    var namespace by remember { mutableStateOf("mqtt-chat-test/") }
    var realHost by remember { mutableStateOf("") }
    var serverUser by remember { mutableStateOf("") }
    var serverPass by remember { mutableStateOf("") }
    var clientUser by remember { mutableStateOf("") }
    var clientPass by remember { mutableStateOf("") }
    var refresh by remember { mutableStateOf(0) }
    var adminToken by remember { mutableStateOf("") }
    val scope = rememberCoroutineScope()
    val session = remember {
        runCatching {
            ServerSession.create(platformStore(dbPath), scope,
                namespace = namespace, onStatus = { status = it; refresh++ })
        }.getOrNull()
    }
    LaunchedEffect(Unit) {
        session?.store?.meta("settings")?.split("\n")?.let { v ->
            if (v.size >= 7) {
                initHost = v[0]; namespace = v[1]; realHost = v[2]
                serverUser = v[3]; serverPass = v[4]; clientUser = v[5]; clientPass = v[6]
            }
        }
    }
    fun saveSettings() {
        session?.store?.putMeta("settings",
            listOf(initHost, namespace, realHost, serverUser, serverPass, clientUser, clientPass)
                .joinToString("\n"))
    }
    MaterialTheme {
        Column(Modifier.fillMaxSize().padding(16.dp).verticalScroll(rememberScrollState()),
            verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text("MQTT 聊天 Server（client1）", style = MaterialTheme.typography.headlineSmall)
            Text("狀態：$status")
            Text("server 公鑰（公開，給 client pin）：")
            key(refresh) {
                Text(session?.serverPubB64 ?: "（crypto 未接上）", style = MaterialTheme.typography.bodySmall)
            }
            var fixed by remember { mutableStateOf(session?.identityFixed ?: false) }
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(onClick = {
                    if (session?.regenerateIdentity() == true) refresh++
                    else status = "固定中或運行中，不能產生新金鑰"
                }, enabled = !fixed) { Text("產生") }
                Row {
                    Checkbox(checked = fixed, onCheckedChange = {
                        fixed = it; session?.identityFixed = it
                    })
                    Text("固定", Modifier.padding(top = 12.dp))
                }
            }
            OutlinedTextField(initHost, { initHost = it }, label = { Text("init broker host") },
                modifier = Modifier.fillMaxWidth())
            OutlinedTextField(namespace, { namespace = it }, label = { Text("namespace") },
                modifier = Modifier.fillMaxWidth())
            OutlinedTextField(realHost, { realHost = it }, label = { Text("broker real host") },
                modifier = Modifier.fillMaxWidth())
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                OutlinedTextField(serverUser, { serverUser = it }, label = { Text("server 帳號") },
                    modifier = Modifier.weight(1f))
                OutlinedTextField(serverPass, { serverPass = it }, label = { Text("server 密碼") },
                    modifier = Modifier.weight(1f))
            }
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                OutlinedTextField(clientUser, { clientUser = it }, label = { Text("client 帳號（密封分發）") },
                    modifier = Modifier.weight(1f))
                OutlinedTextField(clientPass, { clientPass = it }, label = { Text("client 密碼") },
                    modifier = Modifier.weight(1f))
            }
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(onClick = {
                    scope.launch {
                        saveSettings()
                        runCatching {
                            session!!.start(initHost, 8883, realHost, 8883,
                                serverUser, serverPass, clientUser, clientPass)
                        }.onFailure { status = "啟動失敗：${it.message}" }
                    }
                }) { Text("啟動") }
                Button(onClick = { session?.stop() }) { Text("停止") }
                Button(onClick = { invite = session?.createInvite() ?: "" }) { Text("產生邀請碼") }
            }
            if (invite.isNotEmpty()) Text("邀請碼（一次性）：$invite")
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                OutlinedTextField(adminToken, { adminToken = it },
                    label = { Text("邀請碼 API admin token") }, modifier = Modifier.weight(1f))
                Button(onClick = {
                    if (adminToken.isNotBlank()) session?.startInviteApi(18080, adminToken)
                }) { Text("啟動邀請碼 API :18080") }
            }
            HorizontalDivider()
            Text("備援／待命", style = MaterialTheme.typography.titleMedium)
            Text("角色：${session?.role ?: "-"}（epoch ${session?.epoch ?: 1}）")
            Text("待命 server：heartbeat 監看＋epoch 接管（15s 無訊號自動接管）")
            Button(onClick = {
                scope.launch {
                    saveSettings()
                    runCatching {
                        session!!.startStandby(initHost, 8883, realHost, 8883,
                            serverUser, serverPass, clientUser, clientPass)
                    }.onFailure { status = "待命啟動失敗：${it.message}" }
                }
            }) { Text("以待命模式啟動") }
            HorizontalDivider()
            key(refresh) {
                Text("使用者：${session?.users()?.size ?: 0}　房間：${session?.rooms()?.size ?: 0}")
                session?.users()?.forEach { Text("・${it.nickname} (${it.userId})") }
                session?.rooms()?.forEach {
                    Text("房間：${if (it.kind == "dm") "一對一" else it.name} (${it.roomId})")
                }
            }
        }
    }
}
