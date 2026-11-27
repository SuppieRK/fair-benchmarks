Describe 'Healthcheck routing over HTTP/1.1'
    check_health() {
        local result=0
        bash "$BENCH_DRIVER" step start-health &&
            bash "$BENCH_DRIVER" step verify-health || result=$?
        bash "$BENCH_DRIVER" step stop || return
        return "$result"
    }

    It 'serves three exact GET responses on one connection and rejects unregistered paths and unsupported methods'
        When call check_health
        The status should be success
    End
End
