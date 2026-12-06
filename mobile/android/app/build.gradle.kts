import groovy.json.JsonSlurper

plugins {
    id("com.android.application")
    kotlin("android")
}

repositories {
    google()
    mavenCentral()
}

// The panel is a Vite build artifact; copy the built bundle into the APK's
// assets so the shell serves only signed local files. Sync, not Copy: the
// bundle's file names change every build, and a Copy would leave every
// earlier release's bundle inside the APK.
val panelSource = rootProject.projectDir.parentFile.parentFile.resolve("src/aether/web")
val syncPanel =
    tasks.register<Sync>("syncPanel") {
        from(panelSource)
        into(layout.buildDirectory.dir("generated/panel"))
    }

val vaultSource = rootProject.projectDir.parentFile.parentFile.resolve("src/aether/vault")

val syncVaultPolicy =
    tasks.register<Sync>("syncVaultPolicy") {
        from(vaultSource) { include("policy.v1.json", "use_cases.v1.json") }
        into(layout.buildDirectory.dir("generated/vault-policy"))
    }

android {
    namespace = "dev.aether.panel"
    compileSdk = 35

    defaultConfig {
        applicationId = "dev.aether.panel"
        minSdk = 26
        targetSdk = 35
        versionCode = 14
        versionName = "0.2.0"
        val firebaseResources = mapOf(
            "google_app_id" to "aetherFirebaseAppId",
            "google_api_key" to "aetherFirebaseApiKey",
            "gcm_defaultSenderId" to "aetherFirebaseSenderId",
            "project_id" to "aetherFirebaseProjectId",
        )
        val firebaseValues = firebaseResources.mapValues { providers.gradleProperty(it.value).orNull }
        if (firebaseValues.values.any { it != null }) {
            require(firebaseValues.values.all { !it.isNullOrBlank() }) {
                "Provide all four Aether Firebase build properties."
            }
            firebaseValues.forEach { (resource, value) -> resValue("string", resource, value!!) }
        } else {
            val config = layout.projectDirectory.file("google-services.json")
            providers.fileContents(config).asText.orNull?.let { contents ->
                val document = JsonSlurper().parseText(contents) as Map<*, *>
                val project = document["project_info"] as? Map<*, *>
                val client = (document["client"] as? List<*>).orEmpty()
                    .filterIsInstance<Map<*, *>>()
                    .firstOrNull { entry ->
                        val info = entry["client_info"] as? Map<*, *>
                        val android = info?.get("android_client_info") as? Map<*, *>
                        android?.get("package_name") == applicationId
                    }
                require(client != null) { "google-services.json has no Android app for $applicationId." }
                val info = client["client_info"] as? Map<*, *>
                val apiKey = (client["api_key"] as? List<*>)?.firstOrNull() as? Map<*, *>
                val resources = mapOf(
                    "google_app_id" to info?.get("mobilesdk_app_id"),
                    "google_api_key" to apiKey?.get("current_key"),
                    "gcm_defaultSenderId" to project?.get("project_number"),
                    "project_id" to project?.get("project_id"),
                )
                resources.forEach { (name, value) ->
                    require(value is String && value.isNotBlank()) { "Missing $name in google-services.json." }
                    resValue("string", name, value)
                }
            }
        }
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }

    buildTypes {
        release {
            isMinifyEnabled = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            isDebuggable = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }

    sourceSets["main"].assets.srcDir(layout.buildDirectory.dir("generated/panel"))
    sourceSets["main"].assets.srcDir(layout.buildDirectory.dir("generated/vault-policy"))

    packaging {
        resources.excludes += setOf("META-INF/versions/9/OSGI-INF/MANIFEST.MF")
    }
}

tasks.named("preBuild") { dependsOn(syncPanel, syncVaultPolicy) }

val vectorsDir = rootProject.projectDir.parentFile.parentFile.resolve("tests/vault/vectors")
tasks.withType<org.gradle.api.tasks.testing.Test>().configureEach {
    inputs.dir(vectorsDir)
    inputs.dir(vaultSource)
    systemProperty("aether.vault.dir", vaultSource.absolutePath)
    systemProperty("aether.vectors.dir", vectorsDir.absolutePath)
}

dependencies {
    implementation("androidx.work:work-runtime:2.10.1")
    implementation("com.google.firebase:firebase-messaging:24.1.1")
    implementation("androidx.webkit:webkit:1.12.1")
    implementation("org.bouncycastle:bcprov-jdk18on:1.80")
    implementation("org.bitcoinj:bitcoinj-core:0.17.1") {
        exclude(group = "org.bouncycastle", module = "bcprov-jdk15to18")
    }
    implementation("com.nimbusds:nimbus-jose-jwt:9.40")
    implementation("org.json:json:20240303")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
    androidTestImplementation("androidx.test.ext:junit:1.2.1")
    androidTestImplementation("androidx.test:runner:1.6.2")
}
