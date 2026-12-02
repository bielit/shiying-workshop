package cn.shiying.workshop

import cn.shiying.workshop.lan.PairAddress
import cn.shiying.workshop.lan.PairOffer
import cn.shiying.workshop.lan.PairingClient
import cn.shiying.workshop.lan.SubmissionEnvelope
import cn.shiying.workshop.lan.SubmitRequest
import cn.shiying.workshop.lan.isPrivateIp
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class LanContractTest {
    @Test fun qrAndManualPairingKeepLeadingZero() {
        val qr = PairOffer.qr("shiying://pair?code=012345&port=8765&host=192.168.1.20&v=1")
        assertEquals(PairAddress("192.168.1.20", 8765), qr.address)
        assertEquals("012345", qr.code)
        assertEquals(qr, PairOffer.manual("192.168.1.20", "012345"))
    }

    @Test fun acceptsOnlyRfc1918Ipv4Literals() {
        listOf("10.0.0.1", "172.16.0.1", "172.31.255.254", "192.168.0.1").forEach {
            assertTrue(it, isPrivateIp(it))
        }
        listOf("172.15.0.1", "172.32.0.1", "127.0.0.1", "169.254.2.1", "100.64.0.1",
            "8.8.8.8", "192.168.01.1", "192.168.0.256", "192.168.1.1.example.org", "::1").forEach {
            assertFalse(it, isPrivateIp(it))
        }
    }

    @Test fun rejectsInvalidPairOffers() {
        val prefix = "shiying://pair?"
        listOf(
            "v=2&host=192.168.1.20&port=8765&code=012345",
            "v=1&host=192.168.1.20&host=10.0.0.1&port=8765&code=012345",
            "v=1&host=example.org&port=8765&code=012345",
            "v=1&host=8.8.8.8&port=8765&code=012345",
            "v=1&host=192.168.1.20&port=65536&code=012345",
            "v=1&host=192.168.1.20&port=8765&code=12345",
            "v=1&host=192.168.1.20&port=8765&code=012345#ignored"
        ).forEach { assertThrows(WorkshopException::class.java) { PairOffer.qr(prefix + it) } }
    }

    @Test fun requestHasProtocolFieldsAndRetryReplaysSameIdentity() {
        val request = SubmitRequest(listOf("https://x.com/i/web/status/123"), "mp4_hd",
            advanced = linkedMapOf("fps" to 24L, "maxHeight" to 720L))
        val first = SubmissionEnvelope.create(request)
        val body = JSONObject(first.body)
        assertEquals(setOf("urls", "presetId", "quality", "audio", "cover", "advanced"), body.keys().asSequence().toSet())
        assertEquals("https://x.com/i/web/status/123", body.getJSONArray("urls").getString(0))
        assertEquals(720L, body.getJSONObject("advanced").getLong("maxHeight"))
        assertTrue(isUuid(first.key))
        assertEquals(first, SubmissionEnvelope(first.key, first.body))
        assertEquals(first.fingerprint, SubmissionEnvelope(first.key, first.body).fingerprint)
        assertNotEquals(first.fingerprint, SubmissionEnvelope.create(request.copy(quality = "720p")).fingerprint)
    }

    @Test fun lanErrorUsesChineseMessageAndNormalizesUnauthorizedCode() {
        val json = """{"code":"TOKEN_REVOKED","message":"手机连接已失效，请重新配对。","retryable":false}"""
        val response = Response.Builder()
            .request(Request.Builder().url("http://192.168.1.20:8765/api/v1/jobs").build())
            .protocol(Protocol.HTTP_1_1).code(401).message("Unauthorized")
            .body(json.toResponseBody("application/json".toMediaType())).build()
        response.use {
            val problem = assertThrows(WorkshopException::class.java) { PairingClient().requireCode(it, 200) }
            assertEquals("UNAUTHORIZED", problem.code)
            assertEquals("手机连接已失效，请重新配对。", problem.message)
        }
    }
}
