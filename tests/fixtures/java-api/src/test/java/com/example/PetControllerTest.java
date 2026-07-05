package com.example;

class PetControllerTest {
    void getPet() {
        mockMvc.perform(get("/v1/pets/123"));
    }
}

