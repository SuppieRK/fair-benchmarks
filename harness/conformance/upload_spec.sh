Describe 'Uploaded files survive an application restart'
    acknowledged_upload() {
        result=0
        bash "$BENCH_DRIVER" step start &&
        bash "$BENCH_DRIVER" step upload &&
        bash "$BENCH_DRIVER" step verify-response &&
        bash "$BENCH_DRIVER" step restart &&
        bash "$BENCH_DRIVER" step verify-file || result=$?
        bash "$BENCH_DRIVER" step stop || return
        return "$result"
    }

    It 'keeps the exact bytes of an acknowledged binary upload'
        When call acknowledged_upload
        The status should be success
    End
End
