# Security Policy

## Reporting a vulnerability

Do not open a public Issue containing a vulnerability, API key, console token,
private path, prompt, log, or target-repository content.

Use GitHub's **Report a vulnerability** flow on the Security tab. Include the
smallest reproducible example, affected revision, impact, and suggested
mitigation. Replace every real credential and private path with a placeholder.

If a credential may have been exposed, revoke or rotate it immediately; do not
wait for a code fix or report response.

## Supported version

Only the current `main` revision of this experimental public snapshot receives
security review. There are no stable release or backport commitments yet.

## Scope reminder

GSD executes commands and tests from a user-selected local repository. Its
command filters, reduced child-process environment, worktrees, and mutation
contracts are guardrails, not an operating-system sandbox. Test only code you
trust under an account whose accessible files match the intended risk boundary.
