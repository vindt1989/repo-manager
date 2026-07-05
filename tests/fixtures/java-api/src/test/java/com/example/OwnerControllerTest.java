package com.example;

class OwnerControllerTest {
    void createOwner() {
        mockMvc.perform(post("/v1/owners")).andExpect(status().isCreated());
    }
}

