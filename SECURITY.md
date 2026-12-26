# Security policy

Protoverta's gateway is meant for programs on the same computer. It listens on `127.0.0.1` only. Do not make it reachable from other computers or put it behind a public proxy.

- Every request needs the local token.
- Requests go to the one provider address you set, over HTTPS (HTTP only on the same computer). Redirects are refused, so a key cannot reach another host.
- Keys and conversations are not stored on disk. Logs and diagnostics contain no prompts, answers or keys; the retry log contains the provider's error messages.
- On same-API routes, a provider's own error is passed to the local client unchanged.

## Supported versions

Security fixes are released for the latest version only. Update with `python -m pip install --upgrade protoverta`, or through your launcher.

## Reporting a vulnerability

Report vulnerabilities privately through
[GitHub private vulnerability reporting](https://github.com/HaianCao/Protoverta/security/advisories/new).
Do not post credentials or exploit details in a public issue. Rotate any key
that may have been exposed. You will get an answer within a week; a fix is
released as soon as it is ready, and the advisory is published with it.
