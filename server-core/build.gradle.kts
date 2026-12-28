import org.jetbrains.kotlin.gradle.ExperimentalKotlinGradlePluginApi
import org.jetbrains.kotlin.gradle.dsl.JvmTarget

plugins {
    alias(libs.plugins.kotlin.multiplatform)
    alias(libs.plugins.android.library)
}

configurations.all {
    resolutionStrategy.cacheChangingModulesFor(0, "seconds")
}

java {
    sourceCompatibility = JavaVersion.VERSION_11
    targetCompatibility = JavaVersion.VERSION_11
}

kotlin {

    jvm() {
        @OptIn(ExperimentalKotlinGradlePluginApi::class)
        compilations.all {
//            compilerOptions.configure {
//                jvmTarget.set(JvmTarget.JVM_11)
//            }
            compileTaskProvider.configure{
                compilerOptions {
                    jvmTarget.set(JvmTarget.JVM_11)
                }
            }
        }
    }

    androidTarget {
        publishLibraryVariants("release", "debug")
        compilations.all {
            compileTaskProvider.configure {
                compilerOptions {
                    jvmTarget.set(JvmTarget.JVM_11)
                }
            }
        }
//        @OptIn(ExperimentalKotlinGradlePluginApi::class)
//        compilerOptions {
//            jvmTarget.set(JvmTarget.JVM_1_8)
//        }
    }

    val xcfName = "core"
    listOf(
//        iosX64(),//Apple remove support
        iosArm64(),
        iosSimulatorArm64()
    ).forEach {
        it.binaries.framework {
            baseName = xcfName
            isStatic = true
        }
    }

    sourceSets {
        commonMain.dependencies { implementation(project(":core")); implementation(libs.kotlinx.coroutines.core) }
        androidMain.dependencies { implementation(project(":core"))
            implementation(libs.bouncycastle); implementation(libs.hivemq.mqtt)
        }
        jvmMain.dependencies { implementation(project(":core"))
            implementation(libs.bouncycastle); implementation(libs.hivemq.mqtt)
            implementation(libs.sqlite.jdbc)
        }
    }
}

android {
    namespace = "chat.server.core"
    compileSdk = 36

    lint {
        warningsAsErrors = true
        abortOnError = true
        disable.addAll(
            listOf(
                "MissingTranslation",
                "ExtraTranslation",
                "TypographyEllipsis",
                "UnspecifiedImmutableFlag",
                "UnusedResources",
                "TypographyDashes"
            )
        )

        // disable("MissingTranslation",
        //         "ExtraTranslation",
        //         "TypographyEllipsis",
        //         "UnspecifiedImmutableFlag",
        //         "UnusedResources",
        //         "TypographyDashes")
    }

    defaultConfig {
        minSdk = 24
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_11
        targetCompatibility = JavaVersion.VERSION_11
    }

//    packagingOptions
    packaging {
        resources {
            excludes += "META-INF/LICENSE"
            excludes += "META-INF/LICENSE.txt"
            excludes += "META-INF/NOTICE"
            excludes += "META-INF/io.netty.versions.properties"
            excludes += "META-INF/AL2.0"
            excludes += "META-INF/LGPL2.1"
        }
    }
}


tasks.register<JavaExec>("runServerHeadless") {
    group = "verification"
    classpath = files(kotlin.jvm().compilations["main"].output.allOutputs,
        configurations.getByName("jvmRuntimeClasspath"),
        project(":core").layout.buildDirectory.dir("classes/kotlin/jvm/main").get().asFile,
        project(":core").layout.buildDirectory.dir("resources/jvm/main").get().asFile)
    mainClass.set("chat.shared.ServerMainKt")
    dependsOn("compileKotlinJvm", ":core:compileKotlinJvm")
}
