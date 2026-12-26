plugins {
    alias(libs.plugins.kotlin.multiplatform)
    alias(libs.plugins.android.kmp.library)
    alias(libs.plugins.compose.multiplatform)
    alias(libs.plugins.kotlin.compose)
}

kotlin {
    android {
        namespace = "chat.server.ui"
        compileSdk = 36
        minSdk = 26
    }
    jvm("desktop")
    iosX64(); iosArm64(); iosSimulatorArm64()
    sourceSets {
        commonMain.dependencies {
            implementation(project(":shared"))
            implementation(compose.runtime)
            implementation(compose.foundation)
            implementation(compose.material3)
            implementation(compose.ui)
        }
        getByName("androidMain").dependencies { implementation(libs.androidx.activity.compose) }
        getByName("desktopMain").dependencies { implementation(compose.desktop.currentOs) }
    }
}


compose.desktop {
    application {
        mainClass = "chat.server.MainKt"
        nativeDistributions { packageName = "mqtt-chat-server"; packageVersion = "0.1.0" }
    }
}
