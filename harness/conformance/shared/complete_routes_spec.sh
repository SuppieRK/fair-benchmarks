Describe 'Given a running benchmark application'
    BeforeAll 'nonce=$(openssl rand -hex 16)'

    Context 'When a client exercises the required routes on its listening port'
        Parameters
            health 'GET /health returns the ok line with the health headers'
            events 'POST /events returns the totals for the generated batch'
            uploads 'POST /uploads acknowledges the digest and saves the exact uploaded bytes'
            files 'GET /files/doc-001.bin serves the startup fixture, or returns 404 when a scenario omits it'
            catalog 'GET /catalog returns the first book and the full category total'
            webhooks 'POST /webhooks acknowledges the event signed with the application launch key'
            ws 'a WebSocket client can upgrade and subscribe to a room'
        End

        Example "Then $2"
            When run bash ./complete_routes.sh "$1" "$nonce"
            The status should be success
        End
    End
End
