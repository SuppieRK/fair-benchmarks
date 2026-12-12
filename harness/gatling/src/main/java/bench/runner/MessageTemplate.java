package bench.runner;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.security.GeneralSecurityException;
import java.util.HexFormat;

import static java.nio.charset.StandardCharsets.UTF_8;

final class MessageTemplate {
    static final long WARMUP_SEQUENCE = 1L << 47;
    private static final HexFormat HEX = HexFormat.of();

    private MessageTemplate() {}

    static String id(String source, int lane, long sequence) {
        if (lane < 0 || lane > 65535 || sequence < 0 || sequence >= (1L << 48) || source.length() < 20) {
            throw new IllegalArgumentException("Invalid message template identity");
        }
        return source.substring(0, source.length() - 16) + HEX.toHexDigits((short) lane)
                + HEX.toHexDigits(sequence, 12);
    }

    static boolean isWarmup(String id) {
        return Character.digit(id.charAt(id.length() - 12), 16) >= 8;
    }

    static ThreadLocal<Mac> signer(String keyHex) {
        var key = new SecretKeySpec(HEX.parseHex(keyHex), "HmacSHA256");
        return ThreadLocal.withInitial(() -> {
            try {
                var mac = Mac.getInstance("HmacSHA256");
                mac.init(key);
                return mac;
            } catch (GeneralSecurityException error) {
                throw new IllegalStateException("Cannot sign the webhook workload", error);
            }
        });
    }

    static String signature(Mac mac, String body, boolean valid) {
        var digest = mac.doFinal(body.getBytes(UTF_8));
        if (!valid) digest[0] ^= 1;
        return "sha256=" + HEX.formatHex(digest);
    }
}
