package com.example;

import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestMapping;

@RequestMapping("/v1/internal/jobs")
public class InternalController {
    @GetMapping("")
    public JobResponse listJobs() {
        return new JobResponse();
    }
}

