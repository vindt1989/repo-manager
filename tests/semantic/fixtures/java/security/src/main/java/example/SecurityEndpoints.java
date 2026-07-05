package example;

@Configuration
class SecurityConfig {

    @Bean
    SecurityFilterChain filterChain(HttpSecurity http) {
        http.httpBasic();
        http.authorizeHttpRequests(
            registry -> registry
                .requestMatchers("/api/public/**")
                .permitAll()
                .requestMatchers("/api/admin/**")
                .hasRole("ADMIN")
                .anyRequest()
                .authenticated());
        return http.build();
    }
}

@RestController
@RequestMapping("/api")
class AccountController {

    @GetMapping("/public/info")
    public Info info() {
        return new Info();
    }

    @GetMapping("/accounts/{id}")
    public Account get(long id, @RequestHeader("X-Tenant-Id") String tenant) {
        return new Account();
    }

    @PostMapping("/accounts")
    @PreAuthorize("hasAuthority('CREATE_ACCOUNT')")
    public Account create(@RequestBody Account body) {
        return body;
    }

    @DeleteMapping("/admin/accounts/{id}")
    public void remove(long id) {
    }
}

@Path("/reports")
@RolesAllowed("REPORT_VIEWER")
class ReportResource {

    @GET
    @Path("/all")
    public Report all() {
        return new Report();
    }

    @GET
    @Path("/ping")
    @PermitAll
    public String ping() {
        return "ok";
    }
}

class Info {
}

class Account {
    String id;
}

class Report {
}

class HttpSecurity {
    HttpSecurity httpBasic() {
        return this;
    }

    HttpSecurity authorizeHttpRequests(Object customizer) {
        return this;
    }

    Object build() {
        return new Object();
    }
}

class AuthorizationRegistry {
    AuthorizationRegistry requestMatchers(String pattern) {
        return this;
    }

    AuthorizationRegistry anyRequest() {
        return this;
    }

    AuthorizationRegistry permitAll() {
        return this;
    }

    AuthorizationRegistry authenticated() {
        return this;
    }

    AuthorizationRegistry hasRole(String role) {
        return this;
    }

    AuthorizationRegistry hasAuthority(String authority) {
        return this;
    }
}

class SecurityFilterChain {
}

@interface Configuration {
}

@interface Bean {
}

@interface RestController {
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

@interface DeleteMapping {
    String[] value() default {};
}

@interface RequestBody {
}

@interface RequestHeader {
    String value();
}

@interface PreAuthorize {
    String value();
}

@interface RolesAllowed {
    String[] value();
}

@interface PermitAll {
}

@interface Path {
    String value();
}

@interface GET {
}
