package cn.shiying.workshop.lan

import cn.shiying.workshop.WorkshopException
import cn.shiying.workshop.isUuid
import cn.shiying.workshop.newId
import cn.shiying.workshop.number
import cn.shiying.workshop.text
import org.json.JSONArray
import org.json.JSONObject
import java.net.URI
import java.security.MessageDigest

data class PairAddress(val host: String, val port: Int) {
    init {
        if (!isPrivateIp(host) || port !in 1024..65535) {
            throw WorkshopException("请输入电脑的局域网地址和端口，例如 192.168.1.20:8765。", "PARAMETER")
        }
    }
    val authority get() = "$host:$port"
}

data class PairOffer(val address: PairAddress, val code: String) {
    init {
        if (!code.matches(Regex("[0-9]{6}"))) throw WorkshopException("配对码要填六位数字。", "PARAMETER")
    }

    companion object {
        fun qr(text: String): PairOffer {
            val uri = runCatching { URI(text.trim()) }.getOrNull()
            val invalid = "这个二维码不是拾影工坊的配对码，请重新扫描。"
            if (uri == null || uri.scheme != "shiying" || uri.rawAuthority != "pair" ||
                !uri.rawPath.isNullOrEmpty() || uri.rawFragment != null) throw WorkshopException(invalid, "PARAMETER")
            val entries = uri.rawQuery.orEmpty().split('&').map { it.split('=', limit = 2) }
            val fields = entries.filter { it.size == 2 }.associate { it[0] to it[1] }
            if (entries.size != 4 || fields.keys != setOf("v", "host", "port", "code") || fields["v"] != "1") {
                throw WorkshopException(invalid, "PARAMETER")
            }
            return PairOffer(PairAddress(fields.getValue("host"), fields.getValue("port").toIntOrNull() ?: 0),
                fields.getValue("code"))
        }

        fun manual(address: String, code: String): PairOffer {
            val parts = address.trim().split(':')
            if (parts.size !in 1..2) throw WorkshopException("请填写电脑显示的地址和端口。")
            val port = if (parts.size == 1) 8765 else parts[1].toIntOrNull() ?: 0
            return PairOffer(PairAddress(parts[0], port), code.trim())
        }
    }
}

fun isPrivateIp(host: String): Boolean {
    val digits = host.split('.')
    if (digits.size != 4 || digits.any { !it.matches(Regex("0|[1-9][0-9]{0,2}")) }) return false
    val numbers = digits.map { it.toInt() }
    if (numbers.any { it > 255 }) return false
    return numbers[0] == 10 || (numbers[0] == 172 && numbers[1] in 16..31) ||
        (numbers[0] == 192 && numbers[1] == 168)
}

data class PairSession(val address: PairAddress, val deviceId: String, val token: String, val expiresAt: String)
data class SubmitRequest(val urls: List<String>, val presetId: String, val quality: String = "best",
    val audio: String = "original", val cover: String = "preview", val advanced: Map<String, Long> = emptyMap()) {
    fun body(): JSONObject = JSONObject().put("urls", JSONArray(urls)).put("presetId", presetId)
        .put("quality", quality).put("audio", audio).put("cover", cover)
        .put("advanced", JSONObject().apply { advanced.toSortedMap().forEach { (key, value) -> put(key, value) } })
}

data class SubmissionEnvelope(val key: String, val body: String) {
    val fingerprint: String get() = MessageDigest.getInstance("SHA-256")
        .digest(body.toByteArray(Charsets.UTF_8)).joinToString("") { "%02x".format(it) }

    init { require(isUuid(key)) }

    companion object {
        fun create(request: SubmitRequest) = SubmissionEnvelope(newId(), request.body().toString())
    }
}

data class RemoteAsset(val id: String, val name: String, val mime: String, val size: Long,
    val sha256: String, val duration: Long?) {
    fun json(): JSONObject = JSONObject().put("id", id).put("name", name).put("mime", mime).put("sizeBytes", size)
        .put("sha256", sha256).put("durationMs", duration ?: JSONObject.NULL)

    companion object {
        fun read(data: JSONObject): RemoteAsset {
            val asset = RemoteAsset(data.getString("id"), data.getString("name"), data.getString("mime"),
                data.getLong("sizeBytes"), data.getString("sha256"), data.number("durationMs"))
            if (!isUuid(asset.id) || asset.size <= 0 || !asset.sha256.matches(Regex("[0-9a-f]{64}"))) {
                throw WorkshopException("电脑返回的成品资料不完整。")
            }
            return asset
        }
    }
}

data class RemoteJob(val id: String, val batch: String, val state: String, val title: String, val data: JSONObject) {
    companion object {
        fun read(data: JSONObject) = RemoteJob(data.getString("jobId"), data.optString("batchId"),
            data.getString("state"), data.text("title") ?: "电脑任务", data)
    }
}
