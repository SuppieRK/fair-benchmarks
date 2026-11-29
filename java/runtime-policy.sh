#!/usr/bin/env bash

# The caller reads the associative array populated through this nameref.
# shellcheck disable=SC2034
pin_java_artifacts() {
    local -n registry=$1
    local version=$2 coordinate
    shift 2
    for coordinate in "$@"; do
        registry["$coordinate"]=$version
    done
}

# The dependency gate consumes these pins through its array reference.
# shellcheck disable=SC2034
load_java_runtime_policy() {
    local adapter=$1 jetty=12.1.15 jackson=3.3.0 logback=1.6.8 asm=9.11.1
    local -n pins=$2
    local -a compression_modules=(
        org.eclipse.jetty.compression:jetty-compression-common
        org.eclipse.jetty.compression:jetty-compression-gzip
        org.eclipse.jetty.compression:jetty-compression-server
    )
    local -a core_server_modules=(
        org.eclipse.jetty:jetty-alpn-java-server
        org.eclipse.jetty:jetty-alpn-server
        org.eclipse.jetty.http2:jetty-http2-common
        org.eclipse.jetty.http2:jetty-http2-hpack
        org.eclipse.jetty.http2:jetty-http2-server
        "${compression_modules[@]}"
    )
    local -a servlet_server_modules=(
        org.eclipse.jetty:jetty-annotations
        org.eclipse.jetty:jetty-plus
        org.eclipse.jetty:jetty-security
        org.eclipse.jetty:jetty-session
        org.eclipse.jetty:jetty-xml
        org.eclipse.jetty.ee:jetty-ee-webapp
    )
    pins=(
        [ch.qos.logback:logback-classic]=$logback
        [ch.qos.logback:logback-core]=$logback
        [com.fasterxml.jackson.core:jackson-annotations]=2.23
        [org.eclipse.jetty:jetty-http]=$jetty
        [org.eclipse.jetty:jetty-io]=$jetty
        [org.eclipse.jetty:jetty-server]=$jetty
        [org.eclipse.jetty:jetty-util]=$jetty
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
            pin_java_artifacts pins "$jetty" "${core_server_modules[@]}"
            pins['io.github.suppierk:shoostr-core']=2026.11.29.0
            pins['io.github.suppierk:shoostr-http']=2026.11.27.0
            pins['org.eclipse.jetty:jetty-session']=$jetty
            ;;
        jooby)
            local jooby=4.6.0
            pin_java_artifacts pins "$jetty" "${core_server_modules[@]}"
            pins['io.jooby:jooby']=$jooby
            pins['io.jooby:jooby-jetty']=$jooby
            pins['io.jooby:jooby-jackson3']=$jooby
            pins['com.typesafe:config']=1.4.9
            pins['jakarta.inject:jakarta.inject-api']=2.0.1.MR
            pins['org.jspecify:jspecify']=1.0.1
            ;;
        spring-web|spring-webflux)
            local boot=4.2.0 spring=7.1.0
            pin_java_artifacts pins "$boot" \
                org.springframework.boot:spring-boot \
                org.springframework.boot:spring-boot-autoconfigure \
                org.springframework.boot:spring-boot-jackson \
                org.springframework.boot:spring-boot-jetty \
                org.springframework.boot:spring-boot-starter \
                org.springframework.boot:spring-boot-starter-jackson \
                org.springframework.boot:spring-boot-starter-jetty \
                org.springframework.boot:spring-boot-starter-jetty-runtime \
                org.springframework.boot:spring-boot-starter-logging \
                org.springframework.boot:spring-boot-web-server
            pin_java_artifacts pins "$spring" \
                org.springframework:spring-aop \
                org.springframework:spring-beans \
                org.springframework:spring-context \
                org.springframework:spring-core \
                org.springframework:spring-expression \
                org.springframework:spring-web
            pin_java_artifacts pins "$jetty" \
                "${servlet_server_modules[@]}" \
                "${compression_modules[@]}" \
                org.eclipse.jetty:jetty-alpn-client \
                org.eclipse.jetty:jetty-client \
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
            pin_java_artifacts pins "$asm" org.ow2.asm:asm org.ow2.asm:asm-commons org.ow2.asm:asm-tree
            pin_java_artifacts pins 4.1.0 jakarta.enterprise:jakarta.enterprise.cdi-api jakarta.enterprise:jakarta.enterprise.lang-model
            pin_java_artifacts pins 2.2.0 jakarta.websocket:jakarta.websocket-api jakarta.websocket:jakarta.websocket-client-api
            pins['commons-logging:commons-logging']=1.3.5
            pins['jakarta.annotation:jakarta.annotation-api']=3.0.0
            pins['jakarta.inject:jakarta.inject-api']=2.0.1
            pins['jakarta.interceptor:jakarta.interceptor-api']=2.2.0
            pins['jakarta.servlet:jakarta.servlet-api']=6.1.0
            pins['jakarta.transaction:jakarta.transaction-api']=2.0.1
            pins['org.jspecify:jspecify']=1.0.1
            pins['org.slf4j:jul-to-slf4j']=2.0.20
            pins['org.yaml:snakeyaml']=2.7
            if [[ $adapter == spring-web ]]; then
                pin_java_artifacts pins "$boot" \
                    org.springframework.boot:spring-boot-http-converter \
                    org.springframework.boot:spring-boot-servlet \
                    org.springframework.boot:spring-boot-starter-webmvc \
                    org.springframework.boot:spring-boot-webmvc
                pins['org.springframework:spring-webmvc']=$spring
                pins['org.springframework:spring-websocket']=$spring
            else
                pin_java_artifacts pins "$boot" \
                    org.springframework.boot:spring-boot-http-codec \
                    org.springframework.boot:spring-boot-reactor \
                    org.springframework.boot:spring-boot-starter-webflux \
                    org.springframework.boot:spring-boot-webflux
                pins['org.springframework:spring-webflux']=$spring
                pins['io.projectreactor:reactor-core']=3.9.0
                pins['org.reactivestreams:reactive-streams']=1.0.4
            fi
            ;;
        javalin)
            pins['io.javalin:javalin']=7.3.0
            pin_java_artifacts pins "$jetty" \
                "${servlet_server_modules[@]}" \
                org.eclipse.jetty:jetty-jndi \
                org.eclipse.jetty.ee10:jetty-ee10-annotations \
                org.eclipse.jetty.ee10:jetty-ee10-plus \
                org.eclipse.jetty.ee10:jetty-ee10-servlet \
                org.eclipse.jetty.ee10:jetty-ee10-webapp \
                org.eclipse.jetty.ee10.websocket:jetty-ee10-websocket-jetty-server \
                org.eclipse.jetty.ee10.websocket:jetty-ee10-websocket-servlet
            pin_java_artifacts pins "$asm" org.ow2.asm:asm org.ow2.asm:asm-commons org.ow2.asm:asm-tree
            pin_java_artifacts pins 4.0.1 jakarta.enterprise:jakarta.enterprise.cdi-api jakarta.enterprise:jakarta.enterprise.lang-model
            pins['jakarta.annotation:jakarta.annotation-api']=2.1.1
            pins['jakarta.inject:jakarta.inject-api']=2.0.1
            pins['jakarta.interceptor:jakarta.interceptor-api']=2.1.0
            pins['jakarta.servlet:jakarta.servlet-api']=6.0.0
            pins['jakarta.transaction:jakarta.transaction-api']=2.0.1
            pins['org.jetbrains.kotlin:kotlin-stdlib']=2.2.20
            pins['org.jetbrains:annotations']=13.0
            ;;
        *) return 1 ;;
    esac
}
