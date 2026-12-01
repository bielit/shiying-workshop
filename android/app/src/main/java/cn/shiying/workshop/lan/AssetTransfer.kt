package cn.shiying.workshop.lan

import cn.shiying.workshop.WorkshopException
import cn.shiying.workshop.data.MediaPublisher
import cn.shiying.workshop.isUuid
import okhttp3.Call
import java.io.File
import java.io.RandomAccessFile

class AssetTransfer(private val client: PairingClient, private val root: File) {
    fun discardPartial(deviceId: String, asset: RemoteAsset) {
        if (!isUuid(deviceId) || !isUuid(asset.id) || !asset.sha256.matches(Regex("[a-f0-9]{64}"))) return
        val privateRoot = File(root.parentFile?.canonicalFile, root.name)
        if (root.canonicalFile != privateRoot) return
        val folder = File(privateRoot, deviceId)
        if (folder.canonicalFile != folder) return
        File(folder, "${asset.id}-${asset.sha256}.part").delete()
    }

    fun download(session: PairSession, asset: RemoteAsset, check: () -> Unit = {},
        inFlight: (Call?) -> Unit = {}, progress: (Long, Long) -> Unit = { _, _ -> }): File {
        val folder = File(root, session.deviceId).apply { mkdirs() }
        val name = asset.id + "-" + asset.sha256
        val output = File(folder, "$name.part")
        val etag = "\"" + asset.sha256 + "\""
        val head = client.content(session, asset.id, head = true)
        check()
        inFlight(head)
        try {
            head.execute().use { response ->
                client.requireCode(response, 200)
                if (response.header("ETag") != etag || response.header("Content-Length")?.toLongOrNull() != asset.size) {
                    throw WorkshopException("电脑上的成品已经变化，请刷新列表再保存。", "FORMAT_CHANGED")
                }
            }
        } finally { inFlight(null) }

        var offset = output.length()
        if (offset > asset.size) {
            RandomAccessFile(output, "rw").use { it.setLength(0) }
            offset = 0
        }
        if (asset.size - offset > folder.usableSpace) throw WorkshopException("手机空间不够，暂时不能保存这件成品。")
        if (offset < asset.size) {
            val call = client.content(session, asset.id, false, offset.takeIf { it > 0 }, etag)
            check()
            inFlight(call)
            try {
                call.execute().use { response ->
                    if (offset > 0 && response.code == 200) offset = 0
                    client.requireCode(response, if (offset == 0L) 200 else 206)
                    val expectedLength = asset.size - offset
                    if (response.header("ETag") != etag ||
                        response.header("Content-Length")?.toLongOrNull() != expectedLength ||
                        (offset > 0 && response.header("Content-Range") != "bytes $offset-" + (asset.size - 1) + "/" + asset.size)) {
                        throw WorkshopException("电脑传回的文件范围不对，请刷新列表重试。")
                    }
                    val input = response.body?.byteStream() ?: throw WorkshopException("电脑没有传回文件。")
                    input.use { stream ->
                        RandomAccessFile(output, "rw").use { file ->
                            file.setLength(offset)
                            file.seek(offset)
                            val buffer = ByteArray(256 * 1024)
                            progress(offset, asset.size)
                            while (offset < asset.size) {
                                check()
                                val count = stream.read(buffer, 0, minOf(buffer.size.toLong(), asset.size - offset).toInt())
                                if (count < 0) throw WorkshopException("传输提前断开了，可以继续拉取。", "NETWORK")
                                file.write(buffer, 0, count)
                                offset += count
                                progress(offset, asset.size)
                            }
                            file.fd.sync()
                        }
                    }
                }
            } finally { inFlight(null) }
        }
        check()
        val actual = output.inputStream().use { MediaPublisher.checksum(it, check) }
        if (actual != (asset.size to asset.sha256)) {
            RandomAccessFile(output, "rw").use { it.setLength(0) }
            throw WorkshopException("文件校验没通过，请重新拉取。")
        }
        return output
    }
}
