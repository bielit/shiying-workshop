package cn.shiying.workshop

import cn.shiying.workshop.data.LocalJob
import cn.shiying.workshop.data.PublishChildren
import cn.shiying.workshop.data.PublishDocument
import cn.shiying.workshop.data.hasStablePublishId
import cn.shiying.workshop.data.isUnreferencedPrivateInput
import cn.shiying.workshop.data.referencedConversionInputs
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.util.UUID
import kotlin.random.Random

class PublishSafetyPropertiesTest {
    @get:Rule val temp = TemporaryFolder()

    @Test
    fun onlyThePersistedIdentityCanBeClaimedOrRolledBack() {
        val random = Random(240163)
        repeat(80) { sample ->
            val parent = "parent-$sample"
            val intended = if (sample % 2 == 0) ".pending-$sample" else "collection-$sample"
            val owned = PublishDocument("app-$sample", intended, sample % 2 != 0)
            val external = owned.copy(identity = "external-$sample")
            val journal = setOf(owned.ownershipKey(parent))
            val unrelated = List(12) {
                PublishDocument("other-$sample-$it", "file-$it.bin", random.nextBoolean())
            }
            val foreignOnly = PublishChildren((unrelated + external).shuffled(random))
            assertTrue(foreignOnly.containsName(intended.uppercase()))
            assertNull(foreignOnly.owned(owned.identity, intended, owned.directory))
            assertNull(foreignOnly.owned(null, intended, owned.directory))
            assertTrue(foreignOnly.journaled(parent, journal).isEmpty())
            val both = PublishChildren((unrelated + owned + external).shuffled(random))
            assertNull(both.uniqueNamed(intended, owned.directory))
            assertEquals(owned, both.owned(owned.identity, intended, owned.directory))
            assertNull(both.owned(owned.identity, intended, !owned.directory))
            assertNull(both.owned(owned.identity, "$intended.bak", owned.directory))
            assertEquals(listOf(owned), both.journaled(parent, journal))
            assertTrue(both.journaled("different-$parent", journal).isEmpty())
        }
    }

    @Test
    fun pathDerivedIdentityCannotProveOwnershipAfterRestart() {
        repeat(80) { sample ->
            val stage = ".pending-$sample"
            assertFalse(hasStablePublishId("com.android.externalstorage.documents", "primary:Download/$stage"))
            assertFalse(hasStablePublishId("com.android.providers.downloads.documents", "raw:/fixture/$stage"))
            assertFalse(hasStablePublishId("provider.example", "/fixture/$stage"))
            assertTrue(hasStablePublishId("provider.example", "opaque-$sample"))
        }
    }

    @Test
    fun indexedChildrenFindAllTenThousandDocumentsInOneSnapshot() {
        val entries = List(10_000) { PublishDocument("file-id-$it", "entry-$it.dat", false) }
        val children = PublishChildren(entries.shuffled(Random(63)))
        for (file in entries) {
            assertEquals(file, children.owned(file.identity, file.name, directory = false))
            assertTrue(children.containsName(file.name))
            assertNull(children.owned("foreign-${file.identity}", file.name, directory = false))
        }
    }

    @Test
    fun failedOrCancelledConversionCopiesSurviveRecoveryUntilSuccessOrRemoval() {
        val inputs = temp.newFolder().canonicalFile
        val random = Random(112)
        fun id(): String = UUID(random.nextLong(), random.nextLong()).toString()
        fun sweep(file: File, jobs: List<LocalJob>) {
            if (isUnreferencedPrivateInput(inputs, file, referencedConversionInputs(jobs))) {
                assertTrue(file.delete())
            }
        }
        repeat(80) { index ->
            val input = File(inputs, "${id()}.mp4").apply { writeText("sample-$index") }
            val job = LocalJob(id(), id(), "sample", "local", "queued", "", 1,
                JSONObject().put("input", input.path), JSONObject())
            val stopped = job.copy(state = if (index % 2 == 0) "failed" else "cancelled")
            sweep(input, listOf(stopped))
            assertEquals("sample-$index", input.readText())
            sweep(input, listOf(stopped.copy(state = "queued", attempt = 2)))
            assertTrue(input.isFile)
            val done = stopped.copy(state = "completed", attempt = 2)
            val next = if (index % 4 < 2) listOf(done) else emptyList()
            sweep(input, next)
            assertFalse(input.exists())
        }
    }
}
