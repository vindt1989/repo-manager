<!-- FUNCTIONAL_SUMMARY -->
The Loan Lifecycle unit covers the complete loan workflow for integrators: from
creating a loan application through approval, disbursement, and repayment. Use
these endpoints when you need to originate, fund, or track the status of loans
on behalf of your end users.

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

Creates a new loan application. Requires `amount`, `currency`, and `term_months`
in the request body. Returns the newly created loan with a generated `loan_id`.

**Errors:**
- `400` — Missing required fields or invalid currency
- `401` — Invalid or expired Bearer token
- `422` — Business validation failed (e.g. amount exceeds limit)

### Approve Loan — `bcd234ef5678901b`

| Field | Value |
|-------|-------|
| Method | POST |
| Path | /api/v1/loans/{loanId}/approve |
| Auth | Bearer JWT |
| Response | LoanResponse |
| Status codes | 200, 401, 404, 409 |

Transitions a loan from `PENDING` to `APPROVED`. Must be called before
disbursement. Returns the updated loan object with `status: APPROVED`.

**Errors:**
- `404` — Loan not found
- `409` — Loan is not in PENDING state

<!-- COVERAGE_GAPS -->
The following endpoints in this domain have incomplete evidence and are not yet documented:

- `cde345fg6789012c` POST /api/v1/loans/{loanId}/close — missing: `response_schema`, `status_codes`

<!-- MARS_COMPLETE -->
