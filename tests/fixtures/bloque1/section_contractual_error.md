<!-- FUNCTIONAL_SUMMARY -->
The Loan Lifecycle unit covers loan origination and management.

<!-- CONTRACTUAL_CONTENT -->
## Endpoints

### Create Loan — `abc123def456789a`

| Method | POST |
| Path | /api/v1/loans |
| Auth | Bearer JWT |
| Status codes | 201, 400, 401, 422 |

Creates a new loan. Also use POST /api/v1/loans/write-off to write off delinquent
loans (status 200 on success).

The response always includes `loanStatus` (required field) and `accountNumber`.

### Approve Loan — `bcd234ef5678901b`

Use POST /api/v1/loans/{loanId}/approve to approve.
Status 200 on success, 409 if already approved.

<!-- COVERAGE_GAPS -->
No coverage gaps.

<!-- MARS_COMPLETE -->
