plugins {
    id("com.android.application")
    kotlin("android")
}

repositories {
    google()
    mavenCentral()
}

// The panel is a Vite build artifact; copy the built bundle into the APK's
// assets so the shell serves only signed local files.
val panelSource = rootProject.projectDir.parentFile.parentFile.resolve("src/aether/web")
val syncPanel =
    tasks.register<Copy>("syncPanel") {
        from(panelSource)
        into(layout.buildDirectory.dir("generated/panel"))
    }

android {
    namespace = "dev.aether.panel"
    compileSdk = 35

    defaultConfig {
        applicationId = "dev.aether.panel"
        minSdk = 26
        targetSdk = 35
        versionCode = 1
        versionName = "0.1.0"
    }

    buildTypes {
        release {
            isMinifyEnabled = false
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

    packaging {
        resources.excludes += setOf("META-INF/versions/9/OSGI-INF/MANIFEST.MF")
    }
}

tasks.named("preBuild") { dependsOn(syncPanel) }

val vectorsDir = rootProject.projectDir.parentFile.parentFile.resolve("tests/vault/vectors")
tasks.withType<org.gradle.api.tasks.testing.Test>().configureEach {
    systemProperty("aether.vectors.dir", vectorsDir.absolutePath)
}

dependencies {
    implementation("androidx.webkit:webkit:1.12.1")
    implementation("org.bouncycastle:bcprov-jdk18on:1.80")
    implementation("org.json:json:20240303")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
