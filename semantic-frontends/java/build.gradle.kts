plugins {
    application
}

group = "com.repomanager"
version = "1.0.0"

repositories {
    mavenCentral()
}

dependencies {
    implementation("com.github.javaparser:javaparser-symbol-solver-core:3.28.2")
    testImplementation(platform("org.junit:junit-bom:5.13.1"))
    testImplementation("org.junit.jupiter:junit-jupiter")
}

java {
    toolchain {
        languageVersion = JavaLanguageVersion.of(21)
    }
}

application {
    mainClass = "com.mars.docagent.semantic.Main"
    applicationName = "repo-manager-java-semantic"
}

tasks.test {
    useJUnitPlatform()
}
