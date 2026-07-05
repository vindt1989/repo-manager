package com.example;

import jakarta.annotation.security.RolesAllowed;
import jakarta.ws.rs.GET;
import jakarta.ws.rs.Path;
import jakarta.ws.rs.QueryParam;

@Path("/api/reports")
@RolesAllowed("partner")
public class ReportResource {
    @GET
    @Path("/daily")
    public ReportResponse dailyReport(@QueryParam("date") String date) {
        return new ReportResponse();
    }
}

