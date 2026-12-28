pluginManagement { repositories { google(); mavenCentral(); gradlePluginPortal() } }
dependencyResolutionManagement { repositories { google(); mavenCentral() } }
rootProject.name = "mqtt-chat-server"
include(":shared")
project(":shared").projectDir = file("core/shared")
include( ":composeApp", ":androidApp")
