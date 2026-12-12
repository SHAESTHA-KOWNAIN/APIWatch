# APIWatch engineering instructions

Read [the progress record](docs/IMPLEMENTATION_PROGRESS.md) at the start of each session. Consult the authoritative v1.2.1 (Errata 1) specifications before designing or changing behavior.

- [Product requirements](docs/1_PRD.md)
- [Functional and non-functional requirements](docs/2_requirements.md)
- [Architecture](docs/3_architecture.md)
- [PostgreSQL schema](docs/4_database_schema.md)
- [Development plan](docs/5_development_plan.md)

## Batch scope and approval

- Start each batch by stating the phase number and name, exact task numbers and names, each objective, relevant specification sections, expected deliverables, acceptance criteria, prerequisites and exclusions. Use the numbering in the progress record and development plan.
- Work autonomously on authorized tasks in development-plan order. Flag conflicting requirements by section and ask before a consequential architectural decision. Obtain explicit authorization before starting the next milestone.
- The user personally runs all Git staging, commit, and push commands. The agent may inspect status, history, and diffs and report the exact staging list. The agent must never stage, commit, or push changes.
- Record the current milestone status as **Not started**, **Implementation in progress**, **Automated verification passed**, **Awaiting human verification**, **Human verification passed**, **Approved, awaiting manual commit and push**, **Approved and committed**, or **Blocked**. Milestone completion requires human verification and approval. Fix reported defects and rerun affected checks before requesting final approval.

## Local development

- Use Ubuntu WSL2 at `/mnt/c/Users/minha/Projects/APIWatch/backend` with `~/.venvs/apiwatch` for Python, Django, pytest and backend dependency operations. Run Django checks, migration drift checks, `python -m pip check` and pytest against PostgreSQL.
- Use Windows PowerShell for Node/npm, Docker Compose and Git operations. Use the Compose PostgreSQL 16 service. Run frontend tests, lint and production builds on frontend changes.
- Prefer named, visible VS Code integrated terminals. Keep long-running services in separate named terminals with live logs. Show the exact commands, their purpose and actual results. Keep useful output visible and redact secrets, credentials, session cookies and CSRF token values. If integrated terminal control is unavailable, explain the limitation and give exact commands to run there. Keep existing tools and permissions for terminal visibility.
- Preserve existing configuration, dependencies, line-ending rules and user changes. Keep secrets and generated artifacts out of Git. Obtain authorization before deploying externally, resetting a database, removing migrations or volumes, or running destructive Git operations.

## Security and implementation

- Use Django database sessions, HttpOnly cookies, SameSite=Lax, Secure in production, and CSRF on unsafe methods. Use same-origin API calls via Vite in development and nginx in production. Keep CORS disabled and authentication credentials out of browser storage.
- Enforce authorization and ownership in the backend. Keep API communication, authentication state, routing, UI and styles separate. Use honest empty states and keep the frontend functionality-first.
- For monitoring, implement the documented address policy, DNS validation, validated-IP connection, TLS hostname checking, redirect validation, deadlines and resource limits. Run the prescribed technical spikes and tests before implementing the monitoring engine. Report missing reference scripts or services.
- Add focused tests for affected behavior, including negative, concurrency and failure cases where applicable.

## Verification and handoff

- **Stage A — Agent verification.** Implement, test and run integration checks, fix confirmed defects, review the full diff, and record observed results. Use headless browser automation for efficient regression checks.
- **Stage B — Human verification.** After Stage A passes for a user-facing milestone, start the required services, open normal visible Chrome on Windows, and use headed demonstration tools when available. Fall back to opening Chrome normally or giving the exact launch command. Leave services and the browser running until the user's manual verification is complete.
- Provide exact startup and independent test commands, application URLs, and a numbered checklist of meaningful manual tests with expected results and relevant logs, HTTP responses, database checks or browser observations. Include instructions for reporting failures. Use HTTP, database, CLI, worker or integration checks for backend-only milestones. Record human verification only after explicit user confirmation.
