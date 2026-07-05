<!-- FUNCTIONAL_SUMMARY -->
This section documents the loan endpoints.

<!-- CONTRACTUAL_CONTENT -->
## Endpoints

### Create Loan — `abc123def456789a`

| Field | Value |
|-------|-------|
| Method | POST |
| Path | /api/v1/loans |
| Auth | Bearer JWT |
| Request | LoanRequest |
| Response | LoanResponse |
| Status codes | 201, 400, 401, 422 |

The endpoint accepts a request and returns a response.

### Approve Loan — `bcd234ef5678901b`

| Field | Value |
|-------|-------|
| Method | POST |
| Path | /api/v1/loans/{loanId}/approve |
| Auth | Bearer JWT |
| Response | LoanResponse |
| Status codes | 200, 401, 404, 409 |

The endpoint accepts a request and returns a response.

<!-- COVERAGE_GAPS -->
No coverage gaps.

<!-- MARS_COMPLETE -->
