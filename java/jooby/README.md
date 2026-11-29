# Jooby submission

Jooby 4.6.0 exposes text and binary data through the same WebSocket message callback. This submission uses the native Jetty upgrade handler on the Jooby server to distinguish them and close binary requests with status code `1003`. The WebSocket result is unranked.

For a zero-byte download, the adapter resolves the current fixture and explicitly sends an empty response. Jooby's file sender would use chunked framing for that case. The nonempty files used during measurement go through Jooby's native file API.
