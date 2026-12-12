# Security policy

Sarathi runs a coding agent and the commands in a goal contract, so three
promises matter most:

1. It never stores, logs or passes on model credentials, and checks run with
   them stripped from the environment.
2. The worker cannot edit outside the repo or protected paths, push, or merge.
3. Sarathi itself never merges; at most it opens a draft pull request.

A way around any of these is a security bug. Remember that Sarathi is meant to
run inside a disposable container; see the README.

## Reporting a vulnerability

Please don't open a public issue. Use GitHub's private vulnerability reporting on
this repository, and include the Sarathi version (`sarathi --version`), what you
ran, and what happened that shouldn't have. You should hear back within a week.

## Supported versions

Fixes go into the latest release.
