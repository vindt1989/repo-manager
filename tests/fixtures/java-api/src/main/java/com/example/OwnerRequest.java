package com.example;

import jakarta.validation.constraints.NotBlank;

public class OwnerRequest {
    @NotBlank
    private String firstName;
    private String lastName;
    private String email;
}

