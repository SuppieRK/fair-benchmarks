import bench.workload.Workloads;
import java.io.ByteArrayInputStream;
import java.io.InputStream;
import java.nio.file.Path;

/** Crash a real storage writer just after its first buffer reaches disk. */
class InterruptUpload {
    public static void main(String[] args) throws Exception {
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
}
