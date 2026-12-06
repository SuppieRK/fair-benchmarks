import bench.workload.Workloads;
import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.file.DirectoryNotEmptyException;
import java.nio.file.Files;
import java.nio.file.Path;

/** Exercise failures while copying and closing a real staged upload. */
class VerifyUploadStorage {
    public static void main(String[] args) throws Exception {
        if ("failed-close".equals(args[2])) {
            verifyFailedClose(Path.of(args[0]), args[1]);
            return;
        }
        InputStream input = new ByteArrayInputStream(new byte[2 * Workloads.COPY_BUFFER_BYTES]) {
            @Override
            public int read(byte[] buffer, int offset, int length) {
                if (pos == Workloads.COPY_BUFFER_BYTES) {
                    Runtime.getRuntime().halt(42);
                }
                return super.read(buffer, offset, length);
            }
        };
        Workloads.store(Path.of(args[0]), args[1], input);
        throw new AssertionError("Upload completed before the second read");
    }

    private static void verifyFailedClose(Path uploads, String id) throws Exception {
        var spool = Path.of(System.getenv("BENCH_SPOOL_DIR"));
        var failure = new IOException("injected input close failure");
        var input = new ByteArrayInputStream(new byte[8]) {
            @Override
            public void close() throws IOException {
                Path stage;
                try (var files = Files.list(spool)) {
                    stage = files.findFirst().orElseThrow();
                }
                // A nonempty directory makes the final unlink fail on every supported filesystem.
                Files.delete(stage);
                Files.createDirectory(stage);
                Files.createFile(stage.resolve("retained"));
                throw failure;
            }
        };
        try {
            Workloads.store(uploads, id, input);
        } catch (IOException expected) {
            if (expected == failure && expected.getSuppressed().length == 1
                    && expected.getSuppressed()[0] instanceof DirectoryNotEmptyException) {
                return;
            }
            throw expected;
        }
        throw new AssertionError("Upload accepted after input close failed");
    }
}
