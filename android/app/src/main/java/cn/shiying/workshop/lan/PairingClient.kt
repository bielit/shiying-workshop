package cn.shiying.workshop.lan

import cn.shiying.workshop.WorkshopException
import cn.shiying.workshop.isUuid
import cn.shiying.workshop.items
import cn.shiying.workshop.text
import kotlinx.coroutines.channels.awaitClose
import kotlinx.coroutines.flow.callbackFlow
import okhttp3.Call
import okhttp3.Callback
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import org.json.JSONObject
import java.io.IOException
import java.net.Proxy
import java.util.concurrent.TimeUnit

class PairingClient {
    private val http = OkHttpClient.Builder().proxy(Proxy.NO_PROXY).followRedirects(false)
        .followSslRedirects(false).retryOnConnectionFailure(false)
        .connectTimeout(5, TimeUnit.SECONDS).readTimeout(25, TimeUnit.SECONDS).build()
    private val jsonType = "application/json; charset=utf-8".toMediaType()

    fun pair(offer: PairOffer): PairSession {
        val data = JSONObject().put("code", offer.code).put("deviceName", "我的安卓手机")
        val request = request(offer.address, "/pair").post(data.toString().toRequestBody(jsonType)).build()
        val answer = json(request, 201)
        val device = answer.getString("deviceId")
        val token = answer.getString("token")
        if (!isUuid(device) || !token.matches(Regex("[A-Za-z0-9_-]{43}")) || answer.optString("apiVersion") != "v1") {
            throw WorkshopException("电脑返回的配对结果不对，请检查电脑端版本。")
        }
        return PairSession(offer.address, device, token, answer.getString("expiresAt"))
    }

    fun submit(session: PairSession, envelope: SubmissionEnvelope): String {
        val request = request(session, "/jobs").header("Idempotency-Key", envelope.key)
            .post(envelope.body.toRequestBody(jsonType)).build()
        return checkedId(json(request, 202).getString("batchId"))
    }

    fun jobs(session: PairSession, batch: String): List<RemoteJob> =
        json(request(session, "/jobs?batchId=" + checkedId(batch)).build(), 200).items("items").map(RemoteJob::read)

    fun action(session: PairSession, job: String, action: String): String {
        require(action in setOf("pause", "resume", "retry", "cancel"))
        val body = JSONObject().put("action", action).toString().toRequestBody(jsonType)
        return json(request(session, "/jobs/" + checkedId(job) + "/actions").post(body).build(), 202).getString("state")
    }

    data class AssetPage(val items: List<RemoteAsset>, val next: String?)
    fun assets(session: PairSession, cursor: String?): AssetPage {
        val query = cursor?.let { "&cursor=" + checkedId(it) }.orEmpty()
        val data = json(request(session, "/assets?limit=30$query").build(), 200)
        return AssetPage(data.items("items").map(RemoteAsset::read), data.text("nextCursor"))
    }

    data class Event(val id: Long?, val reset: Boolean, val data: JSONObject?)

    fun events(session: PairSession, since: Long) = callbackFlow {
        val call = http.newCall(request(session, "/events").header("Accept", "text/event-stream")
            .header("Last-Event-ID", since.toString()).build())
        call.enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) {
                close(WorkshopException("暂时连不上电脑，请确认两台设备在同一个无线网。", "NETWORK"))
            }

            override fun onResponse(call: Call, response: Response) {
                try {
                    response.use { r ->
                        requireCode(r, 200)
                        val source = r.body?.source() ?: throw WorkshopException("电脑暂时没有返回任务进度。")
                        var id: Long? = null
                        var kind = ""
                        var data = ""
                        while (!call.isCanceled()) {
                            val line = source.readUtf8LineStrict(128L * 1024)
                            when {
                                line.isEmpty() -> {
                                    val event = when (kind) {
                                        "reset" -> Event(null, true, null)
                                        "job" -> Event(id, false, JSONObject(data))
                                        else -> null
                                    }
                                    if (event != null && trySend(event).isFailure) {
                                        throw WorkshopException("任务进度需要重新同步。")
                                    }
                                    id = null
                                    kind = ""
                                    data = ""
                                }
                                line.startsWith("id:") -> id = line.substringAfter(':').trim().toLongOrNull()
                                line.startsWith("event:") -> kind = line.substringAfter(':').trim()
                                line.startsWith("data:") -> data = line.substringAfter(':').trim()
                            }
                        }
                    }
                    close()
                } catch (e: Exception) {
                    close(e)
                }
            }
        })
        awaitClose { call.cancel() }
    }

    internal fun content(session: PairSession, id: String, head: Boolean, range: Long? = null, etag: String? = null): Call {
        val builder = request(session, "/assets/" + checkedId(id) + "/content")
        builder.header("Accept-Encoding", "identity")
        if (head) builder.head()
        if (range != null && etag != null) builder.header("Range", "bytes=$range-").header("If-Range", etag)
        return http.newCall(builder.build())
    }

    internal fun requireCode(response: Response, code: Int) {
        if (response.code == code) return
        val body = runCatching { JSONObject(response.peekBody(8192).string()) }.getOrNull()
        val safe = body?.text("message")?.take(180)?.takeIf { it.any { ch -> ch in '\u4e00'..'\u9fff' } }
        throw WorkshopException(safe ?: "电脑没能完成这项请求，请确认电脑端仍开着。",
            if (response.code == 401) "UNAUTHORIZED" else body?.optString("code") ?: "NETWORK")
    }

    private fun json(request: Request, code: Int): JSONObject = try {
        http.newCall(request).execute().use { response ->
            requireCode(response, code)
            val body = response.body?.source() ?: throw WorkshopException("电脑没有返回请求结果。")
            if (body.request(2L * 1024 * 1024 + 1)) throw WorkshopException("电脑返回的内容太大了。")
            JSONObject(body.readUtf8())
        }
    } catch (_: IOException) {
        throw WorkshopException("暂时连不上电脑，请确认电脑地址和无线网。", "NETWORK")
    }

    private fun request(address: PairAddress, path: String): Request.Builder =
        Request.Builder().url("http://" + address.authority + "/api/v1" + path)
    private fun request(session: PairSession, path: String): Request.Builder = request(session.address, path)
        .header("Authorization", "Bearer " + session.token)
    private fun checkedId(id: String): String {
        if (!isUuid(id)) throw WorkshopException("电脑给出的任务或成品编号无效。")
        return id
    }
}
