# Security Policy

## Supported versions

Security fixes go into the latest release. Older versions do not receive backports, so please upgrade to the latest version of `canonic` on PyPI.

## Reporting a vulnerability

Please do not open a public issue for a security problem.

Report it privately through GitHub: open the [Security tab](https://github.com/mischuh/canonic/security) of this repository and choose **Report a vulnerability**. Only the maintainers can see the report.

Please include, as far as you can:

- the canonic version and the connector or transport involved
- what an attacker can do, and what access they need for it
- steps or a small script to reproduce it, using a throwaway database and no real data or credentials

## What to expect

- We aim to acknowledge a report within 7 days.
- We tell you whether we can reproduce the problem and how we plan to fix it.
- Once a fix is released, we publish a security advisory. We credit you in it, unless you prefer to stay anonymous.

Please give us a reasonable amount of time to release a fix before you publish details.

## Scope

Examples of problems we treat as vulnerabilities:

- a way to write to a warehouse through canonic
- access to data, metrics or knowledge that a tenancy or role policy should block
- a bypass of authentication on the HTTP transport
- credentials that show up in logs, errors or responses
- one caller's query affecting the results of another query

Usually not a vulnerability in canonic:

- access that the configured database role allows and that the canonic docs describe as not covered
- a wrong metric definition in a project. Please open a normal issue for that.
- a vulnerability in a dependency that canonic does not expose. Please report it to that project.

## Hardening your setup

canonic checks every statement before it runs, but the database role is the boundary that matters most.

- Connect with a dedicated role that holds only the `SELECT` grants it needs. Do not use a superuser or the owner of the tables.
- On Postgres, functions can be called by every role by default. Revoke `EXECUTE` on functions that modify data, especially those marked `SECURITY DEFINER`.
- Set `run_sql: false` for every role that does not need raw SQL. See [tenancy and access control](https://docs.getcanonic.app/concepts/tenancy-and-access-control).
- Check how far the engine enforces read-only access for your connector. See [read-only enforcement](https://docs.getcanonic.app/concepts/connectors#read-only-enforcement).
