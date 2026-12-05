package bench.workload;

/**
 * HTTP field names and values used by Java adapters that accept string headers.
 */
public final class HttpFields {
    /**
     * Header that controls response caching.
     */
    public static final String CACHE_CONTROL = "Cache-Control";
    /**
     * Required response cache directive.
     */
    public static final String NO_STORE = "no-store";
    /**
     * Header that identifies the request or response representation.
     */
    public static final String CONTENT_TYPE = "Content-Type";
    /**
     * JSON media type used by the workload contract.
     */
    public static final String JSON_MEDIA_TYPE = "application/json";

    private HttpFields() {
        throw new UnsupportedOperationException("Cannot create instance directly");
    }
}
