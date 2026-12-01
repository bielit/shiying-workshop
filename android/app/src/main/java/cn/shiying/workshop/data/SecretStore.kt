package cn.shiying.workshop.data

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.AtomicFile
import java.io.File
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

class SecretStore(context: Context) {
    private val root = File(context.noBackupFilesDir, "secrets").apply { mkdirs() }
    private val alias = "shiying.secrets.v1"

    private fun key(): SecretKey {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (store.getKey(alias, null) as? SecretKey)?.let { return it }
        return KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore").run {
            init(KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build())
            generateKey()
        }
    }

    private fun file(name: String): AtomicFile {
        require(name.matches(Regex("[a-zA-Z0-9_-]{1,90}")))
        return AtomicFile(File(root, "$name.bin"))
    }

    @Synchronized
    fun put(name: String, value: String) {
        val box = file(name)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding").apply {
            init(Cipher.ENCRYPT_MODE, key())
            updateAAD(name.toByteArray(Charsets.UTF_8))
        }
        val encrypted = cipher.doFinal(value.toByteArray(Charsets.UTF_8))
        val stream = box.startWrite()
        try {
            stream.write(cipher.iv.size)
            stream.write(cipher.iv)
            stream.write(encrypted)
            box.finishWrite(stream)
        } catch (e: Exception) {
            box.failWrite(stream)
            throw e
        }
    }

    @Synchronized
    fun get(name: String): String? {
        val box = file(name)
        val bytes = try { box.readFully() } catch (e: java.io.FileNotFoundException) { return null }
        val length = bytes.firstOrNull()?.toInt() ?: 0
        check(length == 12 && bytes.size > length + 16)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding").apply {
            init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(128, bytes.copyOfRange(1, 1 + length)))
            updateAAD(name.toByteArray(Charsets.UTF_8))
        }
        return cipher.doFinal(bytes, 1 + length, bytes.size - 1 - length).toString(Charsets.UTF_8)
    }

    @Synchronized
    fun clear(name: String) = file(name).delete()
}
