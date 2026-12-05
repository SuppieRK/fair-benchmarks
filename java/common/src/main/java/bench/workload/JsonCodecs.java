package bench.workload;

import tools.jackson.core.StreamReadFeature;
import tools.jackson.core.TokenStreamFactory;
import tools.jackson.core.json.JsonFactory;
import tools.jackson.databind.DeserializationFeature;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.MapperFeature;
import tools.jackson.databind.cfg.CoercionAction;
import tools.jackson.databind.cfg.CoercionInputShape;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.type.LogicalType;

import java.io.InputStream;
import java.util.Map;

/**
 * Shared Jackson policy for the Java workload codecs.
 */
public final class JsonCodecs {
    private static final JsonMapper INTERNAL = strictMapper(JsonFactory.builder().build());

    private JsonCodecs() {
        throw new UnsupportedOperationException("Cannot create instance directly");
    }

    /**
     * Creates the strict UTF-8 mapper to install in a framework's HTTP JSON codec.
     *
     * @return a mapper that rejects duplicate keys, invalid typed fields, and trailing tokens
     */
    public static JsonMapper httpMapper() {
        return strictMapper(JsonFactory.builder()
                .disable(TokenStreamFactory.Feature.CHARSET_DETECTION)
                .build());
    }

    static Workloads.CatalogItem[] readCatalog(InputStream input) {
        return INTERNAL.readValue(input, Workloads.CatalogItem[].class);
    }

    static JsonNode readRoomMessage(String text) {
        return INTERNAL.readTree(text);
    }

    static String writeRoomMessage(Map<String, Object> message) {
        return INTERNAL.writeValueAsString(message);
    }

    private static JsonMapper strictMapper(JsonFactory factory) {
        return JsonMapper.builder(factory)
                .enable(StreamReadFeature.STRICT_DUPLICATE_DETECTION)
                .enable(DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES,
                        DeserializationFeature.FAIL_ON_MISSING_CREATOR_PROPERTIES,
                        DeserializationFeature.FAIL_ON_NULL_CREATOR_PROPERTIES,
                        DeserializationFeature.FAIL_ON_NULL_FOR_PRIMITIVES,
                        DeserializationFeature.FAIL_ON_TRAILING_TOKENS)
                .disable(MapperFeature.ALLOW_COERCION_OF_SCALARS)
                .disable(DeserializationFeature.ACCEPT_FLOAT_AS_INT)
                .withCoercionConfig(LogicalType.Enum,
                        config -> config.setCoercion(CoercionInputShape.Integer, CoercionAction.Fail))
                .withCoercionConfig(LogicalType.Textual,
                        config -> config.setCoercion(CoercionInputShape.Integer, CoercionAction.Fail)
                                .setCoercion(CoercionInputShape.Float, CoercionAction.Fail)
                                .setCoercion(CoercionInputShape.Boolean, CoercionAction.Fail))
                .build();
    }
}
