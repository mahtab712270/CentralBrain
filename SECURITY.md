# Security policy

## Reporting a vulnerability

Please do **not** open a public issue for security problems. Report them privately to the maintainers (use the repository's private security advisory feature, or the contact address listed on the repository page) with steps to reproduce and the affected version. We will acknowledge the report and work on a fix before public disclosure.

## Deployment notes

- Set strong, unique values for `POSTGRES_PASSWORD`, `REDIS_PASSWORD` and `PGADMIN_DEFAULT_PASSWORD`; Compose refuses to start without them.
- Postgres and Redis are not published on the host. The app and pgAdmin bind to `127.0.0.1` only. Put a TLS-terminating proxy or tunnel in front if you expose the app, and set `CENTRALBRAIN_COOKIE_SECURE=1`.
- Keep `data/` (it holds the admin token and connector secrets) and database dumps out of version control and backups you do not control.
- Run with `CENTRALBRAIN_RBAC_MODE=enforce` (the default in Compose).
- Embeddings are computed locally; memory text is not sent to cloud embedding APIs.
