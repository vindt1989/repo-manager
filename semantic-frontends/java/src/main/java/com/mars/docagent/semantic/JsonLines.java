package com.mars.docagent.semantic;

import java.io.BufferedWriter;
import java.io.Closeable;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Iterator;
import java.util.Map;

final class JsonLines implements Closeable {
    private final BufferedWriter writer;

    JsonLines(Path output) throws IOException {
        Path parent = output.toAbsolutePath().normalize().getParent();
        if (parent != null) {
            Files.createDirectories(parent);
        }
        this.writer = Files.newBufferedWriter(output, StandardCharsets.UTF_8);
    }

    void write(Map<String, ?> record) throws IOException {
        writeValue(record);
        writer.newLine();
    }

    private void writeValue(Object value) throws IOException {
        if (value == null) {
            writer.write("null");
        } else if (value instanceof String string) {
            writeString(string);
        } else if (value instanceof Number || value instanceof Boolean) {
            writer.write(value.toString());
        } else if (value instanceof Map<?, ?> map) {
            writer.write('{');
            Iterator<? extends Map.Entry<?, ?>> iterator = map.entrySet().iterator();
            while (iterator.hasNext()) {
                Map.Entry<?, ?> entry = iterator.next();
                writeString(String.valueOf(entry.getKey()));
                writer.write(':');
                writeValue(entry.getValue());
                if (iterator.hasNext()) {
                    writer.write(',');
                }
            }
            writer.write('}');
        } else if (value instanceof Iterable<?> iterable) {
            writer.write('[');
            Iterator<?> iterator = iterable.iterator();
            while (iterator.hasNext()) {
                writeValue(iterator.next());
                if (iterator.hasNext()) {
                    writer.write(',');
                }
            }
            writer.write(']');
        } else {
            writeString(value.toString());
        }
    }

    private void writeString(String value) throws IOException {
        writer.write('"');
        for (int i = 0; i < value.length(); i++) {
            char current = value.charAt(i);
            switch (current) {
                case '"' -> writer.write("\\\"");
                case '\\' -> writer.write("\\\\");
                case '\b' -> writer.write("\\b");
                case '\f' -> writer.write("\\f");
                case '\n' -> writer.write("\\n");
                case '\r' -> writer.write("\\r");
                case '\t' -> writer.write("\\t");
                default -> {
                    if (current < 0x20) {
                        writer.write(String.format("\\u%04x", (int) current));
                    } else {
                        writer.write(current);
                    }
                }
            }
        }
        writer.write('"');
    }

    @Override
    public void close() throws IOException {
        writer.close();
    }
}
