# Security

## What forge does on your machine

forge runs code that a language model writes. It runs shell commands (`verify_cmd`, tests, `run_cmd`) inside the project folder with your user's permissions. Treat a forge run like letting a junior developer work unattended on your machine:

- Run it in a dedicated folder or repo, on a branch. `--here` creates a `forge/<name>` branch for this reason.
- Use a local model or an endpoint you trust. The prompts include your idea and the project's code.
- Read the generated code before you deploy it anywhere.

forge never sends data anywhere other than the LLM endpoint you configure.

## Reporting a vulnerability

Please report it privately through a [GitHub security advisory](https://github.com/MBerguer/forge/security/advisories/new). Include what you ran and what happened. I will answer within a week.
