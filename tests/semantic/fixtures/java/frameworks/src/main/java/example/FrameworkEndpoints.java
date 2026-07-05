package example;

import java.util.List;

class ApiPaths {
    static final String ROOT = "/v2";
    static final String PETS = "/pets";
}

@RequestMapping(ApiPaths.ROOT)
interface PetApi {
    @GetMapping(path = {"/pets/{id}", "/animals/{id}"})
    Pet find(long id);
}

@RequestMapping(ApiPaths.ROOT)
class PetController implements PetApi {
    Serializer<Pet> serializer;

    @Override
    public Pet find(long id) {
        return new Pet();
    }

    @JsonPost(ApiPaths.PETS)
    public Pet create(Pet request) {
        return request;
    }

    @PostMapping("/dynamic")
    @RequestBody(schema = @Schema(implementation = DynamicRequest.class))
    public String dynamic(String json) {
        return json;
    }

    @PostMapping("/records")
    public RecordRequest createRecord(RecordRequest request) {
        return request;
    }

    @PostMapping("/commands")
    public String command(String json) {
        new CommandBuilder().createOfficeTransaction().withJson(json).build();
        return json;
    }

    @PostMapping("/upload")
    public String upload(@RequestPart("file") InputStream file, @RequestPart("name") String name) {
        return name;
    }

    @GetMapping("/list")
    public List<Pet> list() {
        return List.of();
    }

    @GetMapping("/serialized")
    public String serialized() {
        return serializer.serialize(new Pet());
    }

    @GetMapping("/empty")
    public void empty() {
    }

    @GetMapping("/binary")
    public InputStream binary() {
        return new InputStream();
    }

    @RequestMapping(path = "/pets/{id}", method = {RequestMethod.PUT, RequestMethod.PATCH})
    public Pet update(long id, Pet request) {
        return request;
    }
}

@PostMapping
@interface JsonPost {
    String value();
}

@Path("/reports")
class ReportResource {
    @GET
    @Path("/daily")
    @Operation(operationId = "dailyReport")
    Report daily() {
        return new Report();
    }
}

class Pet {
    @NotBlank
    @Size(min = 2, max = 80)
    String name;
    PetStatus status;
}

class Report {
}

class InputStream {
}

class Serializer<T> {
    String serialize(T value) {
        return "";
    }
}

class DynamicRequest {
    @NotNull
    Long ownerId;
}

record RecordRequest(@NotBlank String code) {
}

enum PetStatus {
    ACTIVE,
    INACTIVE
}

class CommandBuilder {
    CommandBuilder createOfficeTransaction() {
        return this;
    }

    CommandBuilder withJson(String json) {
        return this;
    }

    Object build() {
        return new Object();
    }
}

class OfficeTransactionCommandFromApiJsonDeserializer {
    static final String FROM_OFFICE_ID = "fromOfficeId";
    static final String DESCRIPTION = "description";
    Helper helper;
    Validator validator;

    void validate(String json) {
        Object element = helper.parse(json);
        Long fromOfficeId = helper.extractLongNamed(FROM_OFFICE_ID, element);
        validator.reset().parameter(FROM_OFFICE_ID).value(fromOfficeId).notNull().integerGreaterThanZero();
        String description = helper.extractStringNamed(DESCRIPTION, element);
        validator.reset().parameter(DESCRIPTION).value(description).notExceedingLengthOf(100);
    }
}

class Helper {
    Object parse(String json) {
        return json;
    }

    Long extractLongNamed(String name, Object element) {
        return 1L;
    }

    String extractStringNamed(String name, Object element) {
        return "";
    }
}

class Validator {
    Validator reset() { return this; }
    Validator parameter(String name) { return this; }
    Validator value(Object value) { return this; }
    Validator notNull() { return this; }
    Validator integerGreaterThanZero() { return this; }
    Validator notExceedingLengthOf(int length) { return this; }
}

interface RetrofitClient {
    @retrofit2.http.GET("/client/{id}")
    Pet get(@retrofit2.http.Path("id") long id);
}

@interface RequestMapping {
    String[] value() default {};
    String[] path() default {};
    RequestMethod[] method() default {};
}

@interface GetMapping {
    String[] value() default {};
    String[] path() default {};
}

@interface PostMapping {
    String[] value() default {};
    String[] path() default {};
}

@interface RequestBody {
    Schema schema();
}

@interface RequestPart {
    String value();
}

@interface Schema {
    Class<?> implementation();
}

@interface NotBlank {
}

@interface NotNull {
}

@interface Size {
    int min();
    int max();
}

@interface Path {
    String value();
}

@interface GET {
}

@interface Override {
}

@interface Operation {
    String operationId();
}

enum RequestMethod {
    GET,
    POST,
    PUT,
    PATCH
}
