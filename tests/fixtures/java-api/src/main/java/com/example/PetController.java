package com.example;

import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;

@RequestMapping("/v1/pets")
public class PetController {
    @GetMapping("/{id}")
    public PetResponse getPet(@PathVariable("id") Long id) {
        return new PetResponse();
    }

    @PostMapping("")
    public PetResponse createPet(@RequestBody PetRequest request) {
        return new PetResponse();
    }

    private PetResponse privateHelper() {
        return new PetResponse();
    }
}
