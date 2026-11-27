#!/usr/bin/env bash

approved_java_version() {
    local adapter=$1 dependency=$2
    case "$adapter:$dependency" in
        shoostr:io.github.suppierk:shoostr-core|shoostr:io.github.suppierk:shoostr-http)
            printf '%s\n' 2026.11.21.0; return ;;
        shoostr:org.eclipse.jetty:jetty-session)
            printf '%s\n' 12.1.15; return ;;
        jooby:io.jooby:jooby|jooby:io.jooby:jooby-jetty|jooby:io.jooby:jooby-jackson3)
            printf '%s\n' 4.6.0; return ;;
        jooby:com.typesafe:config)
            printf '%s\n' 1.4.9; return ;;
        jooby:jakarta.inject:jakarta.inject-api)
            printf '%s\n' 2.0.1.MR; return ;;
        jooby:org.jspecify:jspecify)
            printf '%s\n' 1.0.1; return ;;
    esac
    case "$dependency" in
        ch.qos.logback:logback-classic|ch.qos.logback:logback-core)
            printf '%s\n' 1.6.6 ;;
        org.slf4j:slf4j-api)
            printf '%s\n' 2.0.20 ;;
        com.fasterxml.jackson.core:jackson-annotations)
            printf '%s\n' 2.23 ;;
        tools.jackson.core:jackson-core|tools.jackson.core:jackson-databind)
            printf '%s\n' 3.3.0 ;;
        org.eclipse.jetty:jetty-alpn-java-server|org.eclipse.jetty:jetty-alpn-server|\
        org.eclipse.jetty:jetty-http|org.eclipse.jetty:jetty-io|org.eclipse.jetty:jetty-server|\
        org.eclipse.jetty:jetty-util|\
        org.eclipse.jetty.compression:jetty-compression-common|\
        org.eclipse.jetty.compression:jetty-compression-gzip|\
        org.eclipse.jetty.compression:jetty-compression-server|\
        org.eclipse.jetty.http2:jetty-http2-common|org.eclipse.jetty.http2:jetty-http2-hpack|\
        org.eclipse.jetty.http2:jetty-http2-server|\
        org.eclipse.jetty.websocket:jetty-websocket-core-common|\
        org.eclipse.jetty.websocket:jetty-websocket-core-server|\
        org.eclipse.jetty.websocket:jetty-websocket-jetty-api|\
        org.eclipse.jetty.websocket:jetty-websocket-jetty-common|\
        org.eclipse.jetty.websocket:jetty-websocket-jetty-server)
            printf '%s\n' 12.1.15 ;;
        *) return 1 ;;
    esac
}
