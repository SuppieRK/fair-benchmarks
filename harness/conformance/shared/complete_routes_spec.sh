Describe 'Given a running benchmark application'
    # ShellSpec evaluates the hook at runtime and provides nonce to each example.
    # shellcheck disable=SC2016
    BeforeAll 'nonce=$(openssl rand -hex 16)'

    Context 'When a client exercises the required routes on its listening port'
        Parameters
            catalog 'GET /catalog returns the first book and the full category total'
            health 'GET /health returns the ok line with the health headers'
            events 'POST /events returns the totals for the generated batch'
            uploads 'POST /uploads acknowledges the digest and saves the exact uploaded bytes'
            files 'GET /files/doc-001.bin serves the startup fixture, or returns 404 when a scenario omits it'
            webhooks 'POST /webhooks acknowledges the event signed with the application launch key'
            ws 'a WebSocket client can upgrade and subscribe to a room'
        End

        Example "Then $2"
            # shellcheck disable=SC2154
            When run bash ./complete_routes.sh "$1" "$nonce"
            The status should be success
        End
    End
End
