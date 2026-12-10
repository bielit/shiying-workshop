import groovy.json.JsonSlurper
import java.util.Properties

plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.android)
    alias(libs.plugins.kotlin.compose)
}

val versionFile = rootProject.file("../version.json")
val productVersion = JsonSlurper().parseText(providers.fileContents(layout.file(provider { versionFile })).asText.get())
val versionFields = productVersion as? Map<*, *> ?: error("version.json must contain an object")
val productVersionName = (versionFields["version"] as? String)
    ?.takeIf { it.matches(Regex("[0-9]+\\.[0-9]+\\.[0-9]+")) }
    ?: error("version.json: version must be a three-part version string")
val productVersionCode = (versionFields["versionCode"] as? Int)?.takeIf { it > 0 }
    ?: error("version.json: versionCode must be a positive integer")

val localSigning = Properties()
val signingFile = rootProject.file(".local/keys/release-signing.properties")
if (signingFile.isFile) signingFile.inputStream().use { localSigning.load(it) }
fun signingValue(name: String, env: String): String? =
    providers.gradleProperty("shiying.$name").orNull
        ?: providers.environmentVariable(env).orNull
        ?: localSigning.getProperty(name)

val releaseStore = signingValue("storeFile", "SHIYING_STORE_FILE")
val releaseStorePassword = signingValue("storePassword", "SHIYING_STORE_PASSWORD")
val releaseAlias = signingValue("keyAlias", "SHIYING_KEY_ALIAS")
val releaseKeyPassword = signingValue("keyPassword", "SHIYING_KEY_PASSWORD")
val releaseSigningReady = listOf(releaseStore, releaseStorePassword, releaseAlias, releaseKeyPassword)
    .all { !it.isNullOrBlank() }

val abiMode = providers.gradleProperty("shiying.abiMode").orElse("arm64").get()
val selectedAbis = when (abiMode) {
    "arm64" -> listOf("arm64-v8a")
    "universal" -> listOf("arm64-v8a", "armeabi-v7a", "x86_64", "x86")
    else -> error("shiying.abiMode 必须是 arm64 或 universal")
}

val sharedAssets = layout.buildDirectory.dir("generated/assets/shiyingShared")
val sharedRoot = rootProject.file("../shared")
val wheel = rootProject.file(".local/vendor/yt_dlp.whl")
val syncShiyingShared by tasks.registering(Sync::class) {
    into(sharedAssets)
    into("shiying_shared") {
        into("contracts") { from(sharedRoot.resolve("contracts")) }
        into("engine") { from(sharedRoot.resolve("engine")); exclude("**/__pycache__/**", "**/*.pyc") }
        into("wheels") { from(wheel) }
    }
}

// The pinned FFmpeg AAR omits the C++ runtime needed by librubberband.
val cxxRuntime by configurations.creating {
    isCanBeConsumed = false
    isTransitive = false
}
val cxxJni = layout.buildDirectory.dir("generated/jni/shiyingCxx")
val syncCxxRuntime by tasks.registering(Sync::class) {
    from({ zipTree(cxxRuntime.singleFile) }) {
        include("jni/**/libc++_shared.so")
        eachFile { path = path.removePrefix("jni/") }
        includeEmptyDirs = false
    }
    into(cxxJni)
}

android {
    namespace = "cn.shiying.workshop"
    compileSdk = 36
    buildToolsVersion = "36.1.0"
    defaultConfig {
        applicationId = "cn.shiying.workshop"
        minSdk = 29
        targetSdk = 36
        versionCode = productVersionCode
        versionName = productVersionName
        ndk { abiFilters += selectedAbis }
    }
    splits { abi { isEnable = false } }
    buildFeatures {
        compose = true
        buildConfig = true
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    packaging {
        jniLibs {
            useLegacyPackaging = true
            keepDebugSymbols += "**/*.so"
        }
    }
    sourceSets["main"].assets.srcDir(sharedAssets)
    sourceSets["main"].jniLibs.srcDir(cxxJni)
    signingConfigs {
        getByName("debug") {
            storeFile = rootProject.file(".local/keys/debug.keystore").also { it.parentFile.mkdirs() }
        }
        if (releaseSigningReady) create("localRelease") {
            storeFile = rootProject.file(checkNotNull(releaseStore))
            storePassword = releaseStorePassword
            keyAlias = releaseAlias
            keyPassword = releaseKeyPassword
        }
    }
    buildTypes {
        debug { applicationIdSuffix = ".debug" }
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            if (releaseSigningReady) signingConfig = signingConfigs.getByName("localRelease")
        }
    }
}
androidComponents {
    beforeVariants(selector().withBuildType("release")) { it.enable = abiMode == "arm64" }
}
tasks.named("preBuild") { dependsOn(syncShiyingShared, syncCxxRuntime) }
kotlin { jvmToolchain(17) }

dependencies {
    add(cxxRuntime.name, "com.facebook.fbjni:fbjni:${libs.versions.cxx.get()}@aar")
    implementation(platform(libs.compose.bom))
    implementation(libs.compose.ui)
    implementation(libs.compose.foundation)
    implementation(libs.material3)
    implementation(libs.activity.compose)
    implementation(libs.core.ktx)
    implementation(libs.okhttp)
    implementation(libs.zxing)
    implementation(libs.python.runtime)
    implementation(libs.ffmpeg.runtime)
    implementation(libs.coroutines.android)
    implementation(libs.libtorrent4j)
    implementation(libs.libtorrent4j.android.arm64)
    testImplementation(libs.junit)
    testImplementation(libs.json)
}
