plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

val keystoreFile = file("${System.getProperty("user.home")}/.config/antispeak/release.keystore")

android {
    namespace = "com.antispeak.app"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.antispeak.app"
        minSdk = 26
        targetSdk = 35
        versionCode = 6
        versionName = "1.4.0"
    }

    signingConfigs {
        create("localRelease") {
            if (keystoreFile.exists()) {
                storeFile = keystoreFile
                storePassword = System.getenv("ANTISPEAK_STORE_PASS") ?: "antispeak-local"
                keyAlias = "antispeak"
                keyPassword = System.getenv("ANTISPEAK_KEY_PASS") ?: "antispeak-local"
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = if (keystoreFile.exists()) {
                signingConfigs.getByName("localRelease")
            } else {
                signingConfigs.getByName("debug")
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_21
        targetCompatibility = JavaVersion.VERSION_21
    }

    kotlinOptions {
        jvmTarget = "21"
    }

    buildFeatures {
        viewBinding = false
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.appcompat:appcompat:1.7.0")
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0")

    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
}
