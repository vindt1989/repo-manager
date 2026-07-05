package example;

@RestController
@RequestMapping("/api/items")
class ItemController {

    ItemService service;

    @GetMapping("/{id}")
    public Item get(long id) {
        return service.find(id);
    }

    @PostMapping
    public Item create(@RequestBody Item body) {
        new ItemValidator().validate(body);
        if (service.exists(body)) {
            throw new DuplicateItemException(body);
        }
        return service.save(body);
    }
}

class ItemService {
    Item find(long id) {
        Item item = null;
        if (item == null) {
            throw new ItemNotFoundException(id);
        }
        return item;
    }

    boolean exists(Item body) {
        return false;
    }

    Item save(Item body) {
        return body;
    }
}

class ItemValidator {
    void validate(Item body) {
        if (body == null) {
            throw new ItemValidationException("body required");
        }
    }
}

@ResponseStatus(HttpStatus.NOT_FOUND)
class ItemNotFoundException extends RuntimeException {
    ItemNotFoundException(long id) {
        super("not found");
    }
}

class DuplicateItemException extends RuntimeException {
    DuplicateItemException(Item item) {
        super("duplicate");
    }
}

class ItemValidationException extends RuntimeException {
    ItemValidationException(String message) {
        super(message);
    }
}

class DuplicateItemExceptionMapper implements ExceptionMapper<DuplicateItemException> {
    @Override
    public Response toResponse(DuplicateItemException exception) {
        return Response.status(Status.CONFLICT).entity(new ApiError()).build();
    }
}

@RestControllerAdvice
class ValidationAdvice {
    @ExceptionHandler(ItemValidationException.class)
    @ResponseStatus(HttpStatus.BAD_REQUEST)
    public ApiError handleValidation(ItemValidationException exception) {
        return new ApiError();
    }
}

class Item {
    @NotNull
    Long id;
    String name;
}

class ApiError {
    String code;
    String message;
}

interface ExceptionMapper<E> {
    Response toResponse(E exception);
}

class Response {
    static ResponseBuilder status(Status status) {
        return new ResponseBuilder();
    }
}

class ResponseBuilder {
    ResponseBuilder entity(Object entity) {
        return this;
    }

    Response build() {
        return new Response();
    }
}

enum Status {
    CONFLICT,
    NOT_FOUND,
    BAD_REQUEST
}

enum HttpStatus {
    NOT_FOUND,
    BAD_REQUEST,
    CONFLICT,
    INTERNAL_SERVER_ERROR
}

@interface RestController {
}

@interface RestControllerAdvice {
}

@interface RequestMapping {
    String[] value() default {};
}

@interface GetMapping {
    String[] value() default {};
}

@interface PostMapping {
    String[] value() default {};
}

@interface RequestBody {
}

@interface ResponseStatus {
    HttpStatus value();
}

@interface ExceptionHandler {
    Class<?>[] value();
}

@interface Override {
}

@interface NotNull {
}
