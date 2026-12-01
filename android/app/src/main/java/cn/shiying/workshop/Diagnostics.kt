package cn.shiying.workshop

import java.net.URI

private val diagnosticUrl = Regex("""(?i)(?:https?|socks5h?)://[^\s<>"']+""")
private val diagnosticHeader = Regex("""(?im)\b(?:set-cookie|cookie|(?:proxy-)?authorization)['"]?\s*[:=][^\r\n]*""")
private val diagnosticCredential = Regex("""(?i)\b[\w.-]*(?:token|secret|password|passwd|session(?:id)?|csrf|api[-_]?key|signature|auth|pwd|credential)[\w.-]*['"]?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;&}\]]+)""")
private val diagnosticAuthorization = Regex("""(?i)\b(?:bearer|basic)\s+[a-z0-9._~+/=-]+""")
private val diagnosticQuery = Regex("""\?[^\s<>"']+""")

internal fun redactDiagnostic(value: String, secrets: Set<String> = emptySet()): String {
    var text = value
    for (secret in secrets.filter { it.isNotBlank() }.sortedByDescending { it.length }) {
        text = text.replace(secret, "[已隐藏]")
    }
    text = diagnosticUrl.replace(text) { match ->
        runCatching { URI(match.value).host }.getOrNull() ?: "[已隐藏链接]"
    }
    text = diagnosticHeader.replace(text, "[已隐藏凭据]")
    text = diagnosticAuthorization.replace(text, "[已隐藏凭据]")
    text = diagnosticCredential.replace(text, "[已隐藏凭据]")
    text = diagnosticQuery.replace(text, "?[已隐藏参数]")
    return text.trim()
}

internal fun utf8Tail(text: String, maxBytes: Int): String {
    val bytes = text.toByteArray(Charsets.UTF_8)
    var start = (bytes.size - maxBytes).coerceAtLeast(0)
    while (start < bytes.size && (bytes[start].toInt() and 0xc0) == 0x80) start++
    return bytes.decodeToString(start, bytes.size)
}
