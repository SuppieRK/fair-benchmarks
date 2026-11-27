Describe 'Healthcheck routing over HTTP/1.1'
    check_health() {
        local result=0
        bash "$BENCH_DRIVER" step start &&
            bash "$BENCH_DRIVER" step verify-health || result=$?
        bash "$BENCH_DRIVER" step stop || return
        return "$result"
    }

    It 'serves repeated health requests on one connection and rejects an unregistered health-like path'
        When call check_health
        The status should be success
    End
End
