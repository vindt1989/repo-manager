package com.mars.docagent.semantic;

import java.nio.file.Path;
import java.util.HashMap;
import java.util.Map;

public final class Main {
    private Main() {
    }

    public static void main(String[] args) {
        try {
            Map<String, String> options = parseArgs(args);
            Path repo = requiredPath(options, "--repo");
            Path output = requiredPath(options, "--output-jsonl");
            Path rootsFile = options.containsKey("--source-roots-file")
                    ? Path.of(options.get("--source-roots-file"))
                    : null;
            int maxFiles = Integer.parseInt(options.getOrDefault("--max-files", "0"));
            ProjectScanner scanner = new ProjectScanner(repo, output, rootsFile, maxFiles);
            ProjectScanner.ScanSummary summary = scanner.scan();
            System.out.printf(
                    "semantic scan complete: files=%d parsed=%d failed=%d symbols=%d calls=%d%n",
                    summary.files(), summary.parsed(), summary.failed(), summary.symbols(), summary.calls()
            );
        } catch (Exception error) {
            System.err.println("repo-manager-java-semantic failed: " + error.getMessage());
            error.printStackTrace(System.err);
            System.exit(2);
        }
    }

    private static Map<String, String> parseArgs(String[] args) {
        Map<String, String> options = new HashMap<>();
        for (int index = 0; index < args.length; index++) {
            String key = args[index];
            if (!key.startsWith("--") || index + 1 >= args.length) {
                throw new IllegalArgumentException("Expected --option value, received: " + key);
            }
            options.put(key, args[++index]);
        }
        return options;
    }

    private static Path requiredPath(Map<String, String> options, String key) {
        String value = options.get(key);
        if (value == null || value.isBlank()) {
            throw new IllegalArgumentException("Missing required option " + key);
        }
        return Path.of(value).toAbsolutePath().normalize();
    }
}
