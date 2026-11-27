plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "dev.audiobridge"
    compileSdk = 35

    defaultConfig {
        applicationId = "dev.audiobridge"
        minSdk = 29          // Android 10: нужен для захвата звука других приложений
        targetSdk = 35
        versionCode = 1
        versionName = "0.1"
    }

    buildTypes {
        release {
            isMinifyEnabled = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            // Подписываем отладочным ключом, чтобы release-сборку можно было сразу поставить.
            signingConfig = signingConfigs.getByName("debug")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
}

// Зависимостей нет: Opus (Concentus, чистая Java) лежит в исходниках, интерфейс на обычных View.
