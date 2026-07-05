package example;

import java.util.List;

@RestController
@RequestMapping("/pets")
public class PetController implements PetApi {
    private final PetService service;

    public PetController(PetService service) {
        this.service = service;
    }

    @GetMapping("/{id}")
    public Pet find(long id) {
        return service.find(id);
    }

    @PostMapping
    public Pet create(Pet request) {
        return service.save(request);
    }

    public List<Pet> list() {
        return service.list();
    }
}

interface PetApi {
}

record Pet(long id, String name) {
}

class PetService {
    Pet find(long id) {
        return new Pet(id, "Milo");
    }

    Pet save(Pet pet) {
        return pet;
    }

    List<Pet> list() {
        return List.of();
    }
}

@interface RestController {
}

@interface RequestMapping {
    String value();
}

@interface GetMapping {
    String value();
}

@interface PostMapping {
}
