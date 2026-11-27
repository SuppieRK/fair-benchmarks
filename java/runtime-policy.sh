#!/usr/bin/env bash

pin_java_artifacts() {
    local -n registry=$1
    local version=$2 coordinate
    shift 2
    for coordinate in "$@"; do
        registry[$coordinate]=$version
    done
}

load_java_runtime_policy() {
    local adapter=$1 jetty=12.1.15 jackson=3.3.0 logback=1.6.6
    local -n pins=$2
    local -a core_server_modules=(
        org.eclipse.jetty:jetty-alpn-java-server
        org.eclipse.jetty:jetty-alpn-server
        org.eclipse.jetty.http2:jetty-http2-common
        org.eclipse.jetty.http2:jetty-http2-hpack
        org.eclipse.jetty.http2:jetty-http2-server
    )
    pins=(
        [ch.qos.logback:logback-classic]=$logback
        [ch.qos.logback:logback-core]=$logback
        [com.fasterxml.jackson.core:jackson-annotations]=2.23
        [org.eclipse.jetty:jetty-http]=$jetty
        [org.eclipse.jetty:jetty-io]=$jetty
        [org.eclipse.jetty:jetty-server]=$jetty
        [org.eclipse.jetty:jetty-util]=$jetty
        [org.eclipse.jetty.compression:jetty-compression-common]=$jetty
        [org.eclipse.jetty.compression:jetty-compression-gzip]=$jetty
        [org.eclipse.jetty.compression:jetty-compression-server]=$jetty
        [org.eclipse.jetty.websocket:jetty-websocket-core-common]=$jetty
        [org.eclipse.jetty.websocket:jetty-websocket-core-server]=$jetty
        [org.eclipse.jetty.websocket:jetty-websocket-jetty-api]=$jetty
        [org.eclipse.jetty.websocket:jetty-websocket-jetty-common]=$jetty
        [org.eclipse.jetty.websocket:jetty-websocket-jetty-server]=$jetty
        [org.slf4j:slf4j-api]=2.0.20
        [tools.jackson.core:jackson-core]=$jackson
        [tools.jackson.core:jackson-databind]=$jackson
    )
    case "$adapter" in
        shoostr)
            local shoostr=2026.11.21.0
            pin_java_artifacts pins "$jetty" "${core_server_modules[@]}"
            pins[io.github.suppierk:shoostr-core]=$shoostr
            pins[io.github.suppierk:shoostr-http]=$shoostr
            pins[org.eclipse.jetty:jetty-session]=$jetty
            ;;
        jooby)
            local jooby=4.6.0
            pin_java_artifacts pins "$jetty" "${core_server_modules[@]}"
            pins[io.jooby:jooby]=$jooby
            pins[io.jooby:jooby-jetty]=$jooby
            pins[io.jooby:jooby-jackson3]=$jooby
            pins[com.typesafe:config]=1.4.9
            pins[jakarta.inject:jakarta.inject-api]=2.0.1.MR
            pins[org.jspecify:jspecify]=1.0.1
            ;;
        spring-web)
            local boot=4.2.0 spring=7.1.0
            pin_java_artifacts pins "$boot" \
                org.springframework.boot:spring-boot \
                org.springframework.boot:spring-boot-autoconfigure \
                org.springframework.boot:spring-boot-http-converter \
                org.springframework.boot:spring-boot-jackson \
                org.springframework.boot:spring-boot-jetty \
                org.springframework.boot:spring-boot-servlet \
                org.springframework.boot:spring-boot-starter \
                org.springframework.boot:spring-boot-starter-jackson \
                org.springframework.boot:spring-boot-starter-jetty \
                org.springframework.boot:spring-boot-starter-jetty-runtime \
                org.springframework.boot:spring-boot-starter-logging \
                org.springframework.boot:spring-boot-starter-webmvc \
                org.springframework.boot:spring-boot-web-server \
                org.springframework.boot:spring-boot-webmvc
            pin_java_artifacts pins "$spring" \
                org.springframework:spring-aop \
                org.springframework:spring-beans \
                org.springframework:spring-context \
                org.springframework:spring-core \
                org.springframework:spring-expression \
                org.springframework:spring-web \
                org.springframework:spring-webmvc
            pin_java_artifacts pins "$jetty" \
                org.eclipse.jetty:jetty-alpn-client \
                org.eclipse.jetty:jetty-annotations \
                org.eclipse.jetty:jetty-client \
                org.eclipse.jetty:jetty-plus \
                org.eclipse.jetty:jetty-security \
                org.eclipse.jetty:jetty-session \
                org.eclipse.jetty:jetty-xml \
                org.eclipse.jetty.ee:jetty-ee-webapp \
                org.eclipse.jetty.ee11:jetty-ee11-annotations \
                org.eclipse.jetty.ee11:jetty-ee11-plus \
                org.eclipse.jetty.ee11:jetty-ee11-servlet \
                org.eclipse.jetty.ee11:jetty-ee11-webapp \
                org.eclipse.jetty.ee11.websocket:jetty-ee11-websocket-jakarta-client \
                org.eclipse.jetty.ee11.websocket:jetty-ee11-websocket-jakarta-common \
                org.eclipse.jetty.ee11.websocket:jetty-ee11-websocket-jakarta-server \
                org.eclipse.jetty.ee11.websocket:jetty-ee11-websocket-jetty-server \
                org.eclipse.jetty.ee11.websocket:jetty-ee11-websocket-servlet \
                org.eclipse.jetty.websocket:jetty-websocket-core-client
            pin_java_artifacts pins 1.18.0 io.micrometer:micrometer-commons io.micrometer:micrometer-observation
            pin_java_artifacts pins 2.26.1 org.apache.logging.log4j:log4j-api org.apache.logging.log4j:log4j-to-slf4j
            pin_java_artifacts pins 9.11.1 org.ow2.asm:asm org.ow2.asm:asm-commons org.ow2.asm:asm-tree
            pin_java_artifacts pins 4.1.0 jakarta.enterprise:jakarta.enterprise.cdi-api jakarta.enterprise:jakarta.enterprise.lang-model
            pin_java_artifacts pins 2.2.0 jakarta.websocket:jakarta.websocket-api jakarta.websocket:jakarta.websocket-client-api
            pins[commons-logging:commons-logging]=1.3.5
            pins[jakarta.annotation:jakarta.annotation-api]=3.0.0
            pins[jakarta.inject:jakarta.inject-api]=2.0.1
            pins[jakarta.interceptor:jakarta.interceptor-api]=2.2.0
            pins[jakarta.servlet:jakarta.servlet-api]=6.1.0
            pins[jakarta.transaction:jakarta.transaction-api]=2.0.1
            pins[org.jspecify:jspecify]=1.0.1
            pins[org.slf4j:jul-to-slf4j]=2.0.20
            pins[org.yaml:snakeyaml]=2.7
            ;;
        *) return 1 ;;
    esac
}
