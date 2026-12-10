# Project Worker Rules (Example)

These rules are appended automatically to the built-in standing worker rules when configured via `extra_rules` in `.agents/subagent-skills.toml`.

- **Architecture invariants**: Keep domain logic inside `src/core/`; never import CLI or HTTP modules from `src/core/`.
- **Verification**: Run `pytest -q` before finishing any code edit and include the exact pass/fail summary in your final message.
- **Database & staging**: Treat staging and production databases as strictly read-only; run migrations only against local test fixtures.
- **Documentation**: Do not rewrite `CHANGELOG.md` or release notes unless explicitly asked in the brief.
