package com.mars.docagent.semantic;

import com.github.javaparser.JavaParser;
import com.github.javaparser.ParserConfiguration;
import com.github.javaparser.ParseResult;
import com.github.javaparser.Problem;
import com.github.javaparser.ast.CompilationUnit;
import com.github.javaparser.ast.Node;
import com.github.javaparser.ast.body.CallableDeclaration;
import com.github.javaparser.ast.body.AnnotationDeclaration;
import com.github.javaparser.ast.body.ClassOrInterfaceDeclaration;
import com.github.javaparser.ast.body.ConstructorDeclaration;
import com.github.javaparser.ast.body.EnumDeclaration;
import com.github.javaparser.ast.body.EnumConstantDeclaration;
import com.github.javaparser.ast.body.FieldDeclaration;
import com.github.javaparser.ast.body.MethodDeclaration;
import com.github.javaparser.ast.body.RecordDeclaration;
import com.github.javaparser.ast.body.TypeDeclaration;
import com.github.javaparser.ast.body.VariableDeclarator;
import com.github.javaparser.ast.expr.AnnotationExpr;
import com.github.javaparser.ast.expr.MethodCallExpr;
import com.github.javaparser.ast.expr.ObjectCreationExpr;
import com.github.javaparser.ast.stmt.ThrowStmt;
import com.github.javaparser.ast.body.Parameter;
import com.github.javaparser.ast.type.ClassOrInterfaceType;
import com.github.javaparser.resolution.SymbolResolver;
import com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration;
import com.github.javaparser.symbolsolver.JavaSymbolSolver;
import com.github.javaparser.symbolsolver.resolution.typesolvers.CombinedTypeSolver;
import com.github.javaparser.symbolsolver.resolution.typesolvers.JavaParserTypeSolver;
import com.github.javaparser.symbolsolver.resolution.typesolvers.JarTypeSolver;
import com.github.javaparser.symbolsolver.resolution.typesolvers.ReflectionTypeSolver;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.FileVisitResult;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.SimpleFileVisitor;
import java.nio.file.attribute.BasicFileAttributes;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.stream.Stream;

@SuppressWarnings({"rawtypes", "unchecked"})
final class ProjectScanner {
    private static final Set<String> EXCLUDED_DIRECTORIES = Set.of(
            ".git", ".gradle", ".idea", ".mvn", "build", "target", "out", "dist",
            "node_modules", ".venv", "venv", "__pycache__"
    );

    private final Path repo;
    private final Path output;
    private final Path rootsFile;
    private final int maxFiles;
    private final AtomicInteger symbolCount = new AtomicInteger();
    private final AtomicInteger callCount = new AtomicInteger();

    ProjectScanner(Path repo, Path output, Path rootsFile, int maxFiles) {
        this.repo = repo;
        this.output = output;
        this.rootsFile = rootsFile;
        this.maxFiles = maxFiles;
    }

    ScanSummary scan() throws IOException {
        if (!Files.isDirectory(repo)) {
            throw new IllegalArgumentException("Repository does not exist: " + repo);
        }
        List<Path> roots = discoverSourceRoots();
        CombinedTypeSolver typeSolver = buildTypeSolver(roots);
        SymbolResolver resolver = new JavaSymbolSolver(typeSolver);
        ParserConfiguration configuration = new ParserConfiguration()
                .setLanguageLevel(ParserConfiguration.LanguageLevel.BLEEDING_EDGE)
                .setSymbolResolver(resolver);
        JavaParser parser = new JavaParser(configuration);
        List<Path> files = discoverJavaFiles(roots);
        int parsed = 0;
        int failed = 0;

        try (JsonLines lines = new JsonLines(output)) {
            lines.write(summaryRecord("scan_started", roots, files.size()));
            for (Path file : files) {
                boolean succeeded = scanFile(parser, file, lines);
                parsed += succeeded ? 1 : 0;
                failed += succeeded ? 0 : 1;
            }
            Map<String, Object> completed = summaryRecord("scan_completed", roots, files.size());
            completed.put("parsed_files", parsed);
            completed.put("failed_files", failed);
            completed.put("symbols", symbolCount.get());
            completed.put("calls", callCount.get());
            lines.write(completed);
        }
        return new ScanSummary(files.size(), parsed, failed, symbolCount.get(), callCount.get());
    }

    private CombinedTypeSolver buildTypeSolver(List<Path> roots) {
        CombinedTypeSolver solver = new CombinedTypeSolver();
        solver.add(new ReflectionTypeSolver());
        for (Path root : roots) {
            solver.add(new JavaParserTypeSolver(root));
        }
        for (Path jar : discoverJars()) {
            try {
                solver.add(new JarTypeSolver(jar));
            } catch (IOException ignored) {
                // The file record still makes unresolved references auditable.
            }
        }
        return solver;
    }

    private boolean scanFile(JavaParser parser, Path file, JsonLines lines) throws IOException {
        String relative = relative(file);
        try {
            ParseResult<CompilationUnit> result = parser.parse(file);
            List<String> problems = result.getProblems().stream().map(Problem::getVerboseMessage).toList();
            if (result.getResult().isEmpty()) {
                lines.write(fileRecord(relative, "failed", problems));
                return false;
            }
            CompilationUnit unit = result.getResult().orElseThrow();
            lines.write(fileRecord(relative, result.isSuccessful() ? "parsed" : "partial", problems));
            emitTypes(unit, relative, lines);
            emitCallables(unit, relative, lines);
            emitFields(unit, relative, lines);
            emitRecordComponents(unit, relative, lines);
            emitEnumConstants(unit, relative, lines);
            emitAnnotations(unit, relative, lines);
            emitCalls(unit, relative, lines);
            emitExceptionSites(unit, relative, lines);
            return true;
        } catch (RuntimeException error) {
            lines.write(fileRecord(relative, "failed", List.of(error.getClass().getSimpleName() + ": " + error.getMessage())));
            return false;
        }
    }

    private void emitTypes(CompilationUnit unit, String file, JsonLines lines) throws IOException {
        for (TypeDeclaration<?> declaration : unit.findAll(TypeDeclaration.class)) {
            String qualifiedName = qualifiedTypeName(declaration);
            String resolution = "partial";
            try {
                if (declaration instanceof ClassOrInterfaceDeclaration classDeclaration) {
                    qualifiedName = classDeclaration.resolve().getQualifiedName();
                } else if (declaration instanceof EnumDeclaration enumDeclaration) {
                    qualifiedName = enumDeclaration.resolve().getQualifiedName();
                } else if (declaration instanceof RecordDeclaration recordDeclaration) {
                    qualifiedName = recordDeclaration.resolve().getQualifiedName();
                }
                resolution = "resolved";
            } catch (RuntimeException ignored) {
                // Syntactic identity remains useful when third-party types are unavailable.
            }
            Map<String, Object> record = baseRecord("symbol", declaration, file);
            record.put("symbol_id", typeId(qualifiedName));
            record.put("kind", typeKind(declaration));
            record.put("qualified_name", qualifiedName);
            record.put("simple_name", declaration.getNameAsString());
            record.put("resolution", resolution);
            record.put("modifiers", declaration.getModifiers().stream().map(modifier -> modifier.getKeyword().asString()).sorted().toList());
            lines.write(record);
            symbolCount.incrementAndGet();

            if (declaration instanceof ClassOrInterfaceDeclaration classDeclaration) {
                for (ClassOrInterfaceType extended : classDeclaration.getExtendedTypes()) {
                    emitTypeRelation(declaration, extended, classDeclaration.isInterface() ? "extends" : "inherits", file, lines);
                }
                for (ClassOrInterfaceType implemented : classDeclaration.getImplementedTypes()) {
                    emitTypeRelation(declaration, implemented, "implements", file, lines);
                }
            } else if (declaration instanceof RecordDeclaration recordDeclaration) {
                for (ClassOrInterfaceType implemented : recordDeclaration.getImplementedTypes()) {
                    emitTypeRelation(declaration, implemented, "implements", file, lines);
                }
            }
        }
    }

    private void emitCallables(CompilationUnit unit, String file, JsonLines lines) throws IOException {
        for (MethodDeclaration method : unit.findAll(MethodDeclaration.class)) {
            String owner = ownerName(method);
            String signature = method.getSignature().asString();
            String qualified = owner + "#" + signature;
            String resolution = "partial";
            try {
                ResolvedMethodDeclaration resolved = method.resolve();
                qualified = resolved.getQualifiedSignature();
                resolution = "resolved";
            } catch (RuntimeException ignored) {
            }
            Map<String, Object> record = baseRecord("symbol", method, file);
            record.put("symbol_id", "java:" + qualified);
            record.put("kind", "method");
            record.put("qualified_name", qualified);
            record.put("simple_name", method.getNameAsString());
            record.put("signature", signature);
            record.put("return_type", method.getTypeAsString());
            record.put("parameters", method.getParameters().stream().map(parameter -> Map.of(
                    "name", parameter.getNameAsString(),
                    "type", parameter.getTypeAsString()
            )).toList());
            record.put("resolution", resolution);
            record.put("modifiers", method.getModifiers().stream().map(modifier -> modifier.getKeyword().asString()).sorted().toList());
            lines.write(record);
            symbolCount.incrementAndGet();
        }
        for (ConstructorDeclaration constructor : unit.findAll(ConstructorDeclaration.class)) {
            String owner = ownerName(constructor);
            String signature = constructor.getSignature().asString();
            String qualified = owner + "#" + signature;
            String resolution = "partial";
            try {
                qualified = constructor.resolve().getQualifiedSignature();
                resolution = "resolved";
            } catch (RuntimeException ignored) {
            }
            Map<String, Object> record = baseRecord("symbol", constructor, file);
            record.put("symbol_id", "java:" + qualified);
            record.put("kind", "constructor");
            record.put("qualified_name", qualified);
            record.put("simple_name", constructor.getNameAsString());
            record.put("signature", signature);
            record.put("parameters", constructor.getParameters().stream().map(parameter -> Map.of(
                    "name", parameter.getNameAsString(),
                    "type", parameter.getTypeAsString()
            )).toList());
            record.put("resolution", resolution);
            record.put("modifiers", constructor.getModifiers().stream().map(modifier -> modifier.getKeyword().asString()).sorted().toList());
            lines.write(record);
            symbolCount.incrementAndGet();
        }
    }

    private void emitFields(CompilationUnit unit, String file, JsonLines lines) throws IOException {
        for (FieldDeclaration field : unit.findAll(FieldDeclaration.class)) {
            String owner = ownerName(field);
            for (VariableDeclarator variable : field.getVariables()) {
                String resolution = "partial";
                try {
                    variable.resolve();
                    resolution = "resolved";
                } catch (RuntimeException ignored) {
                }
                Map<String, Object> record = baseRecord("symbol", variable, file);
                record.put("symbol_id", "java:" + owner + "#" + variable.getNameAsString());
                record.put("kind", field.isFinal() && field.isStatic() ? "constant" : "field");
                record.put("qualified_name", owner + "#" + variable.getNameAsString());
                record.put("simple_name", variable.getNameAsString());
                record.put("declared_type", variable.getTypeAsString());
                record.put("initializer", variable.getInitializer().map(Node::toString).orElse(null));
                record.put("resolution", resolution);
                record.put("modifiers", field.getModifiers().stream().map(modifier -> modifier.getKeyword().asString()).sorted().toList());
                lines.write(record);
                symbolCount.incrementAndGet();
            }
        }
    }

    private void emitRecordComponents(CompilationUnit unit, String file, JsonLines lines) throws IOException {
        for (RecordDeclaration recordDeclaration : unit.findAll(RecordDeclaration.class)) {
            String owner = qualifiedTypeName(recordDeclaration);
            for (Parameter component : recordDeclaration.getParameters()) {
                Map<String, Object> record = baseRecord("symbol", component, file);
                record.put("symbol_id", "java:" + owner + "#" + component.getNameAsString());
                record.put("kind", "record_component");
                record.put("qualified_name", owner + "#" + component.getNameAsString());
                record.put("simple_name", component.getNameAsString());
                record.put("declared_type", component.getTypeAsString());
                record.put("resolution", "resolved");
                record.put("modifiers", component.getModifiers().stream().map(modifier -> modifier.getKeyword().asString()).sorted().toList());
                lines.write(record);
                symbolCount.incrementAndGet();
            }
        }
    }

    private void emitEnumConstants(CompilationUnit unit, String file, JsonLines lines) throws IOException {
        for (EnumDeclaration enumDeclaration : unit.findAll(EnumDeclaration.class)) {
            String owner = qualifiedTypeName(enumDeclaration);
            for (EnumConstantDeclaration entry : enumDeclaration.getEntries()) {
                Map<String, Object> record = baseRecord("symbol", entry, file);
                record.put("symbol_id", "java:" + owner + "#" + entry.getNameAsString());
                record.put("kind", "enum_constant");
                record.put("qualified_name", owner + "#" + entry.getNameAsString());
                record.put("simple_name", entry.getNameAsString());
                record.put("resolution", "resolved");
                lines.write(record);
                symbolCount.incrementAndGet();
            }
        }
    }

    private void emitAnnotations(CompilationUnit unit, String file, JsonLines lines) throws IOException {
        for (AnnotationExpr annotation : unit.findAll(AnnotationExpr.class)) {
            Optional<Node> parent = annotation.getParentNode();
            if (parent.isEmpty()) {
                continue;
            }
            String annotationName = annotation.getNameAsString();
            String resolution = "partial";
            try {
                annotationName = annotation.resolve().getQualifiedName();
                resolution = "resolved";
            } catch (RuntimeException ignored) {
                annotationName = importedAnnotationName(annotation).orElse(annotationName);
            }
            Map<String, Object> record = baseRecord("annotation", annotation, file);
            record.put("owner_symbol_id", symbolIdFor(parent.get()));
            record.put("annotation_name", annotationName);
            record.put("expression", annotation.toString());
            record.put("target_kind", annotationTargetKind(parent.get()));
            record.put("target_name", annotationTargetName(parent.get()));
            if (parent.get() instanceof Parameter parameter) {
                record.put("target_index", parameter.getParentNode()
                        .filter(CallableDeclaration.class::isInstance)
                        .map(CallableDeclaration.class::cast)
                        .map(callable -> callable.getParameters().indexOf(parameter))
                        .orElse(null));
            }
            record.put("resolution", resolution);
            lines.write(record);
        }
    }

    private void emitCalls(CompilationUnit unit, String file, JsonLines lines) throws IOException {
        for (MethodCallExpr call : unit.findAll(MethodCallExpr.class)) {
            String caller = call.findAncestor(CallableDeclaration.class)
                    .map(this::callableId)
                    .orElse("java:<file>:" + file);
            String callee = "java:unresolved:" + call.getNameAsString();
            String qualifiedSignature = null;
            String resolution = "unresolved";
            try {
                ResolvedMethodDeclaration resolved = call.resolve();
                qualifiedSignature = resolved.getQualifiedSignature();
                callee = "java:" + qualifiedSignature;
                resolution = "resolved";
            } catch (RuntimeException ignored) {
                if (call.getScope().isPresent()) {
                    resolution = "partial";
                }
            }
            Map<String, Object> record = baseRecord("call", call, file);
            record.put("caller_symbol_id", caller);
            record.put("callee_symbol_id", callee);
            record.put("callee_qualified_signature", qualifiedSignature);
            record.put("call_name", call.getNameAsString());
            record.put("scope", call.getScope().map(Node::toString).orElse(null));
            record.put("arguments", call.getArguments().stream().map(Node::toString).toList());
            record.put("resolution", resolution);
            record.put("evidence_kind", "ast_invocation");
            lines.write(record);
            callCount.incrementAndGet();
        }
    }

    private void emitExceptionSites(CompilationUnit unit, String file, JsonLines lines) throws IOException {
        for (ObjectCreationExpr creation : unit.findAll(ObjectCreationExpr.class)) {
            ClassOrInterfaceType type = creation.getType();
            String simple = type.getName().getIdentifier();
            if (!simple.endsWith("Exception") && !simple.endsWith("Error")) {
                continue;
            }
            String caller = creation.findAncestor(CallableDeclaration.class)
                    .map(this::callableId)
                    .orElse("java:<file>:" + file);
            String thrownType = type.asString();
            String resolution = "partial";
            try {
                thrownType = type.resolve().describe();
                resolution = "resolved";
            } catch (RuntimeException ignored) {
            }
            boolean thrown = creation.findAncestor(ThrowStmt.class).isPresent();
            Map<String, Object> record = baseRecord("call", creation, file);
            record.put("caller_symbol_id", caller);
            record.put("callee_symbol_id", typeId(thrownType));
            record.put("callee_qualified_signature", thrownType);
            record.put("call_name", "new");
            record.put("thrown_type", thrownType);
            record.put("thrown", thrown);
            record.put("scope", null);
            record.put("arguments", creation.getArguments().stream().map(Node::toString).toList());
            record.put("resolution", resolution);
            record.put("evidence_kind", "object_creation");
            lines.write(record);
            callCount.incrementAndGet();
        }
    }

    private void emitTypeRelation(
            TypeDeclaration<?> source,
            ClassOrInterfaceType target,
            String relation,
            String file,
            JsonLines lines
    ) throws IOException {
        String targetName = target.asString();
        String resolution = "partial";
        try {
            targetName = target.resolve().describe();
            resolution = "resolved";
        } catch (RuntimeException ignored) {
        }
        Map<String, Object> record = baseRecord("type_relation", target, file);
        record.put("source_symbol_id", typeId(qualifiedTypeName(source)));
        record.put("target_symbol_id", typeId(targetName));
        record.put("target_type", targetName);
        record.put("relation", relation);
        record.put("resolution", resolution);
        lines.write(record);
    }

    private List<Path> discoverSourceRoots() throws IOException {
        LinkedHashSet<Path> roots = new LinkedHashSet<>();
        if (rootsFile != null && Files.isRegularFile(rootsFile)) {
            for (String line : Files.readAllLines(rootsFile, StandardCharsets.UTF_8)) {
                String value = line.strip();
                if (value.isEmpty() || value.startsWith("#")) {
                    continue;
                }
                Path candidate = Path.of(value);
                if (!candidate.isAbsolute()) {
                    candidate = repo.resolve(candidate);
                }
                candidate = candidate.normalize();
                if (Files.isDirectory(candidate) && candidate.startsWith(repo)) {
                    roots.add(candidate);
                }
            }
        }
        Files.walkFileTree(repo, new SimpleFileVisitor<>() {
            @Override
            public FileVisitResult preVisitDirectory(Path dir, BasicFileAttributes attrs) {
                if (!dir.equals(repo) && EXCLUDED_DIRECTORIES.contains(dir.getFileName().toString())) {
                    return FileVisitResult.SKIP_SUBTREE;
                }
                String normalized = repo.relativize(dir).toString().replace('\\', '/');
                if (normalized.endsWith("src/main/java")
                        || normalized.endsWith("src/test/java")
                        || normalized.endsWith("src/generated/java")
                        || normalized.endsWith("generated-sources")) {
                    roots.add(dir);
                    return FileVisitResult.SKIP_SUBTREE;
                }
                return FileVisitResult.CONTINUE;
            }
        });
        if (roots.isEmpty()) {
            roots.add(repo);
        }
        return roots.stream().sorted(Comparator.comparing(this::relative)).toList();
    }

    private List<Path> discoverJavaFiles(List<Path> roots) throws IOException {
        LinkedHashSet<Path> files = new LinkedHashSet<>();
        for (Path root : roots) {
            try (Stream<Path> stream = Files.walk(root)) {
                stream.filter(Files::isRegularFile)
                        .filter(path -> path.getFileName().toString().endsWith(".java"))
                        .filter(path -> !isExcluded(path))
                        .forEach(files::add);
            }
        }
        Stream<Path> sorted = files.stream().sorted(Comparator.comparing(this::relative));
        if (maxFiles > 0) {
            sorted = sorted.limit(maxFiles);
        }
        return sorted.toList();
    }

    private List<Path> discoverJars() {
        LinkedHashSet<Path> jars = new LinkedHashSet<>();
        collectJars(repo, jars, 500);
        Path home = Path.of(System.getProperty("user.home", ""));
        collectJars(home.resolve(".m2/repository"), jars, 2_500);
        collectJars(home.resolve(".gradle/caches/modules-2/files-2.1"), jars, 2_500);
        return jars.stream().sorted(Comparator.comparing(Path::toString)).toList();
    }

    private void collectJars(Path root, Set<Path> jars, int limit) {
        if (!Files.isDirectory(root)) {
            return;
        }
        try (Stream<Path> stream = Files.walk(root)) {
            stream.filter(Files::isRegularFile)
                    .filter(path -> path.getFileName().toString().endsWith(".jar"))
                    .filter(path -> !root.equals(repo) || !isExcluded(path))
                    .sorted()
                    .limit(limit)
                    .forEach(path -> jars.add(path.toAbsolutePath().normalize()));
        } catch (IOException | RuntimeException ignored) {
            // Missing or unreadable caches must not fail repository analysis.
        }
    }

    private boolean isExcluded(Path path) {
        Path relative = repo.relativize(path);
        for (Path part : relative) {
            if (EXCLUDED_DIRECTORIES.contains(part.toString())) {
                return true;
            }
        }
        return false;
    }

    private Map<String, Object> fileRecord(String file, String status, List<String> problems) {
        Map<String, Object> record = new LinkedHashMap<>();
        record.put("record_type", "file");
        record.put("source_file", file);
        record.put("parse_status", status);
        record.put("problems", problems);
        return record;
    }

    private Map<String, Object> summaryRecord(String event, List<Path> roots, int files) {
        Map<String, Object> record = new LinkedHashMap<>();
        record.put("record_type", "summary");
        record.put("event", event);
        record.put("pipeline_version", "1.0");
        record.put("source_roots", roots.stream().map(this::relative).toList());
        record.put("files", files);
        return record;
    }

    private Map<String, Object> baseRecord(String recordType, Node node, String file) {
        Map<String, Object> record = new LinkedHashMap<>();
        record.put("record_type", recordType);
        record.put("source_file", file);
        record.put("start_line", node.getBegin().map(position -> position.line).orElse(null));
        record.put("start_column", node.getBegin().map(position -> position.column).orElse(null));
        record.put("end_line", node.getEnd().map(position -> position.line).orElse(null));
        record.put("end_column", node.getEnd().map(position -> position.column).orElse(null));
        return record;
    }

    private String callableId(CallableDeclaration<?> callable) {
        try {
            if (callable instanceof MethodDeclaration method) {
                return "java:" + method.resolve().getQualifiedSignature();
            }
            if (callable instanceof ConstructorDeclaration constructor) {
                return "java:" + constructor.resolve().getQualifiedSignature();
            }
        } catch (RuntimeException ignored) {
        }
        String owner = ownerName(callable);
        return "java:" + owner + "#" + callable.getSignature().asString();
    }

    private String symbolIdFor(Node node) {
        if (node instanceof Parameter parameter
                && parameter.getParentNode().orElse(null) instanceof RecordDeclaration recordDeclaration) {
            return "java:" + qualifiedTypeName(recordDeclaration) + "#" + parameter.getNameAsString();
        }
        if (node instanceof TypeDeclaration<?> type) {
            return typeId(qualifiedTypeName(type));
        }
        if (node instanceof CallableDeclaration<?> callable) {
            return callableId(callable);
        }
        if (node instanceof FieldDeclaration field && !field.getVariables().isEmpty()) {
            return "java:" + ownerName(field) + "#" + field.getVariable(0).getNameAsString();
        }
        return node.findAncestor(CallableDeclaration.class)
                .map(this::callableId)
                .orElseGet(() -> node.findAncestor(TypeDeclaration.class)
                        .map(type -> typeId(qualifiedTypeName(type)))
                        .orElse("java:<unknown>"));
    }

    private String ownerName(Node node) {
        return node.findAncestor(TypeDeclaration.class)
                .map(this::qualifiedTypeName)
                .orElse("<unknown>");
    }

    private String qualifiedTypeName(TypeDeclaration<?> declaration) {
        Optional<String> parserName = declaration.getFullyQualifiedName();
        if (parserName.isPresent()) {
            return parserName.get();
        }
        List<String> names = new ArrayList<>();
        Node current = declaration;
        while (current instanceof TypeDeclaration<?> type) {
            names.add(0, type.getNameAsString());
            current = type.getParentNode().orElse(null);
        }
        String packageName = declaration.findCompilationUnit()
                .flatMap(CompilationUnit::getPackageDeclaration)
                .map(packageDeclaration -> packageDeclaration.getNameAsString())
                .orElse("");
        return packageName.isEmpty() ? String.join(".", names) : packageName + "." + String.join(".", names);
    }

    private String typeKind(TypeDeclaration<?> declaration) {
        if (declaration instanceof ClassOrInterfaceDeclaration value) {
            return value.isInterface() ? "interface" : "class";
        }
        if (declaration instanceof EnumDeclaration) {
            return "enum";
        }
        if (declaration instanceof RecordDeclaration) {
            return "record";
        }
        return declaration.isAnnotationDeclaration() ? "annotation_type" : "type";
    }

    private String typeId(String qualifiedName) {
        return "java:" + qualifiedName;
    }

    private Optional<String> importedAnnotationName(AnnotationExpr annotation) {
        String simple = annotation.getNameAsString();
        if (simple.contains(".")) {
            return Optional.of(simple);
        }
        return annotation.findCompilationUnit().flatMap(unit -> unit.getImports().stream()
                .filter(importDeclaration -> !importDeclaration.isAsterisk())
                .map(importDeclaration -> importDeclaration.getNameAsString())
                .filter(name -> name.endsWith("." + simple))
                .findFirst());
    }

    private String annotationTargetKind(Node parent) {
        if (parent instanceof MethodDeclaration) {
            return "method";
        }
        if (parent instanceof ConstructorDeclaration) {
            return "constructor";
        }
        if (parent instanceof Parameter) {
            return "parameter";
        }
        if (parent instanceof FieldDeclaration || parent instanceof VariableDeclarator) {
            return "field";
        }
        if (parent instanceof AnnotationDeclaration) {
            return "annotation_type";
        }
        if (parent instanceof TypeDeclaration<?>) {
            return "type";
        }
        return parent.getClass().getSimpleName();
    }

    private String annotationTargetName(Node parent) {
        if (parent instanceof Parameter parameter) {
            return parameter.getNameAsString();
        }
        if (parent instanceof MethodDeclaration method) {
            return method.getNameAsString();
        }
        if (parent instanceof ConstructorDeclaration constructor) {
            return constructor.getNameAsString();
        }
        if (parent instanceof FieldDeclaration field && !field.getVariables().isEmpty()) {
            return field.getVariable(0).getNameAsString();
        }
        if (parent instanceof VariableDeclarator variable) {
            return variable.getNameAsString();
        }
        if (parent instanceof TypeDeclaration<?> type) {
            return type.getNameAsString();
        }
        return null;
    }

    private String relative(Path path) {
        Path normalized = path.toAbsolutePath().normalize();
        return normalized.startsWith(repo) ? repo.relativize(normalized).toString().replace('\\', '/') : normalized.toString();
    }

    record ScanSummary(int files, int parsed, int failed, int symbols, int calls) {
    }
}
