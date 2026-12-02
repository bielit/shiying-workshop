package cn.shiying.workshop.ui

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import cn.shiying.workshop.BuildConfig
import cn.shiying.workshop.WorkshopViewModel
import cn.shiying.workshop.OpenCategory
import cn.shiying.workshop.lan.PairOffer

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun SettingsScreen(model: WorkshopViewModel, settings: Map<String, String>,
    pickCookies: (String) -> Unit, scan: () -> Unit, pickFolder: () -> Unit,
    queryOpenApps: (String, String?) -> List<Pair<String, String>>, modifier: Modifier = Modifier) {
    val manualSetting = settings["proxyMode"] == "manual"
    var manual by rememberSaveable(manualSetting) { mutableStateOf(manualSetting) }
    var proxy by rememberSaveable(settings["proxyAddress"]) { mutableStateOf(settings["proxyAddress"].orEmpty()) }
    var username by rememberSaveable(settings["proxyUser"]) { mutableStateOf(settings["proxyUser"].orEmpty()) }
    var password by remember { mutableStateOf("") }
    var domains by rememberSaveable(settings["cookieSites"]) {
        mutableStateOf(settings["cookieSites"]?.ifBlank { "x.com, twitter.com" } ?: "x.com, twitter.com")
    }
    var showManual by rememberSaveable { mutableStateOf(false) }
    var address by rememberSaveable { mutableStateOf("") }
    var code by remember { mutableStateOf("") }
    val paired = settings["pairDevice"]?.isNotBlank() == true
    LaunchedEffect(paired) { if (paired) { code = ""; showManual = false } }
    LaunchedEffect(Unit) { if (model.parserVersion == null) model.loadVersion() }

    val categories = listOf("常规与外观", "下载与路径", "网络与登录", "联动与关于")
    var category by rememberSaveable { mutableIntStateOf(0) }
    Column(modifier) {
        Row(Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()).padding(horizontal = 16.dp),
            horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            categories.forEachIndexed { index, label ->
                FilterChip(category == index, { category = index }, label = { Text(label) })
            }
        }
        key(category) {
            Column(Modifier.fillMaxWidth().weight(1f).verticalScroll(rememberScrollState()).padding(16.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp)) {
                when (category) {
                    0 -> {
                        SectionCard {
                            Text("外观", style = MaterialTheme.typography.titleMedium)
                            ChoiceField("主题", listOf("system" to "跟随系统", "light" to "浅色", "dark" to "深色"),
                                settings["appearance"] ?: "system",
                                { it?.let { mode -> model.setAppearance(mode) } }, !model.busy)
                        }
                        OpenSettings(model, settings, queryOpenApps)
                    }
                    1 -> {
                        SectionCard {
                            Text("保存位置", style = MaterialTheme.typography.titleMedium)
                            ChoiceField("新成品", listOf("gallery" to "相册和音乐目录", "downloads" to "下载目录"),
                                settings["destination"] ?: "gallery", { model.destination(it == "downloads") }, !model.busy)
                            Secondary("文件会放进「拾影工坊」文件夹。")
                        }


                        FileDownloadSettings(model, settings, pickFolder)
                    }
                    2 -> {
                        SectionCard {
                            Text("网络代理", style = MaterialTheme.typography.titleMedium)
                            ChoiceField("联网方式", listOf("system" to "跟随系统", "manual" to "手动填写"),
                                if (manual) "manual" else "system", { manual = it == "manual" }, !model.busy)
                            if (manual) {
                                OutlinedTextField(proxy, { proxy = it }, Modifier.fillMaxWidth(), label = { Text("代理地址和端口") },
                                    placeholder = { Text("例如 127.0.0.1:7890") }, singleLine = true)
                                Secondary("支持 HTTP 和 SOCKS5。127.0.0.1 指这部手机。")
                                OutlinedTextField(username, { username = it }, Modifier.fillMaxWidth(), label = { Text("代理用户名（选填）") },
                                    singleLine = true)
                                OutlinedTextField(password, { password = it }, Modifier.fillMaxWidth(), label = { Text("代理密码（选填）") },
                                    visualTransformation = PasswordVisualTransformation(),
                                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password), singleLine = true)
                            }
                            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                Button(onClick = { model.setProxy(manual, proxy, username, password); password = "" },
                                    enabled = !model.busy) { Text("保存代理设置") }
                                OutlinedButton(onClick = model::testConnection, enabled = !model.busy) { Text("测试连接 X") }
                            }
                            model.testMessage?.let { Secondary(it) }
                        }

                        SectionCard {
                            Text("网站登录信息", style = MaterialTheme.typography.titleMedium)
                            val count = settings["cookieCount"]?.toIntOrNull() ?: 0
                            if (count > 0) Secondary("已保存 $count 条 · " + settings["cookieSites"].orEmpty())
                            else Secondary("遇到只对已登录用户开放的内容时，可以导入登录信息。")
                            OutlinedTextField(domains, { domains = it }, Modifier.fillMaxWidth(),
                                label = { Text("允许使用登录信息的网站") }, singleLine = true,
                                supportingText = { Text("多个域名用逗号隔开。") })
                            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                FilledTonalButton(onClick = { pickCookies(domains) }, enabled = !model.busy) { Text("导入登录文件") }
                                if (count > 0) TextButton(onClick = model::clearCookies, enabled = !model.busy) { Text("清除登录信息") }
                            }
                        }
                    }
                    3 -> {
                        SectionCard {
                            Text("连接电脑", style = MaterialTheme.typography.titleMedium)
                            Secondary("仅在可信的家庭无线网使用。配对码、连接凭证和文件会在局域网里明文传输。")
                            if (paired) {
                                Text("已配对 · " + settings["pairHost"].orEmpty() + ":" + settings["pairPort"].orEmpty())
                                FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                    FilledTonalButton(onClick = { model.page = cn.shiying.workshop.Page.Library }) { Text("打开成品页") }
                                    TextButton(onClick = model::disconnect, enabled = !model.busy) { Text("断开连接") }
                                }
                            } else {
                                Secondary("先在电脑上打开「允许手机连接」，然后显示配对码。")
                                FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                    Button(onClick = scan, enabled = !model.busy) { Text("扫一扫配对") }
                                    OutlinedButton(onClick = { showManual = !showManual }, enabled = !model.busy) {
                                        Text(if (showManual) "收起手动输入" else "手动填写")
                                    }
                                }
                                if (showManual) {
                                    OutlinedTextField(address, { address = it }, Modifier.fillMaxWidth(), label = { Text("电脑地址和端口") },
                                        placeholder = { Text("例如 192.168.1.20:8765") }, singleLine = true)
                                    OutlinedTextField(code, { code = it.filter { c -> c in '0'..'9' }.take(6) }, Modifier.fillMaxWidth(),
                                        label = { Text("六位配对码") }, keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                                        singleLine = true)
                                    Button(onClick = { val attempt = code; model.pair { PairOffer.manual(address, attempt) } },
                                        enabled = !model.busy && code.length == 6 && address.isNotBlank()) { Text("连接电脑") }
                                }
                            }
                        }

                        SectionCard {
                            Text("网页解析器", style = MaterialTheme.typography.titleMedium)
                            Secondary("当前版本 · " + (model.parserVersion ?: "正在读取…"))
                            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                FilledTonalButton(onClick = { model.updateParser(false) }, enabled = !model.busy) { Text("检查解析器更新") }
                                TextButton(onClick = { model.updateParser(true) }, enabled = !model.busy) { Text("恢复内置版") }
                            }
                        }
                        val recentDiagnostic by model.recentDiagnostic.collectAsState()
                        SectionCard {
                            Text("拾影工坊 · 应用版本 ${BuildConfig.VERSION_NAME}",
                                style = MaterialTheme.typography.titleMedium)
                            DiagnosticButton(recentDiagnostic, "查看最近排查日志")
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun OpenSettings(model: WorkshopViewModel, settings: Map<String, String>,
    queryOpenApps: (String, String?) -> List<Pair<String, String>>) {
    var category by rememberSaveable { mutableStateOf<OpenCategory?>(null) }
    SectionCard {
        Text("默认打开方式", style = MaterialTheme.typography.titleMedium)
        val modes = listOf("system" to "跟随系统默认", "chooser" to "每次询问打开方式", "custom" to "使用指定应用")
        val currentMode = settings["openMode"]?.takeIf { mode -> modes.any { it.first == mode } } ?: "system"
        ChoiceField("打开策略", modes, currentMode, { it?.let(model::setOpenMode) }, !model.busy)
        for (type in OpenCategory.entries) {
            val current = settings[type.settingsKey + "Label"]?.ifBlank { null }
                ?: settings[type.settingsKey]?.ifBlank { null } ?: "跟随系统默认"
            OutlinedButton(onClick = { category = type }, enabled = !model.busy, modifier = Modifier.fillMaxWidth()) {
                Text("${type.caption} · $current")
            }
        }
    }
    category?.let { type ->
        OpenAppDialog(type.caption, type.mime, null, queryOpenApps,
            onDismiss = { category = null },
            onApp = { app, _ -> model.setOpenApp(type, app); category = null },
            onReset = { model.setOpenApp(type, null); category = null },
            selectedPackage = settings[type.settingsKey])
    }
}
