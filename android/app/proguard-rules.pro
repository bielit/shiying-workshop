# Keep the embedded Python/FFmpeg library entry points and their reflected models.
-keep class com.yausername.** { *; }
-keep class io.github.junkfood02.** { *; }

# Keep the QR capture activity and codec implementations.
-keep class com.google.zxing.** { *; }
-keep class com.journeyapps.barcodescanner.** { *; }

# Preserve the application's manifest, service and data-model entry points.
-keep class cn.shiying.workshop.** { *; }

# OkHttp, Okio and coroutines supply consumer rules. Android supplies JSON and WebView.
# Preserve annotated WebView methods with the default Android optimization rules.
# Keep libtorrent4j SWIG/JNI bridge classes and native callbacks.
-keep class org.libtorrent4j.** { *; }
