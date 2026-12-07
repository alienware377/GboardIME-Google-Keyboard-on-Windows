# Keep names readable so logcat stack traces and the debugging recipes still match
# the source. Shrinking and inlining are all this app needs.
-dontobfuscate
-keepattributes SourceFile,LineNumberTable

# Created by name from the manifest and the layout. The generated aapt rules cover
# these already; listed here so the intent is obvious.
-keep class com.gboardrelay.RelayAdminReceiver { *; }
-keep class com.gboardrelay.MainActivity { *; }
-keep class com.gboardrelay.RelayEditText { *; }
