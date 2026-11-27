package bench.pilot;

import io.cucumber.java.en.Given;
import io.cucumber.java.en.Then;
import io.cucumber.java.en.When;

import java.io.IOException;
import java.util.concurrent.TimeUnit;

public final class UploadSteps {
    @Given("a ready benchmark adapter and a fresh upload directory")
    public void start() throws Exception {
        step("start");
    }

    @When("I upload the canonical binary fixture")
    public void upload() throws Exception {
        step("upload");
    }

    @Then("the response is 201 with the fixture ID, size, and SHA-256")
    public void verifyResponse() throws Exception {
        step("verify-response");
    }

    @When("I restart the adapter on the same upload directory")
    public void restart() throws Exception {
        step("restart");
    }

    @Then("the stored file has the exact fixture bytes")
    public void verifyFile() throws Exception {
        step("verify-file");
    }

    private static void step(String action) throws IOException, InterruptedException {
        var process = new ProcessBuilder("bash", System.getenv("BENCH_DRIVER"), "step", action)
                .inheritIO().start();
        if (!process.waitFor(40, TimeUnit.SECONDS)) {
            process.destroyForcibly();
            throw new AssertionError("Timed out in upload step " + action);
        }
        if (process.exitValue() != 0) {
            throw new AssertionError("Upload step " + action + " exited " + process.exitValue());
        }
    }
}
