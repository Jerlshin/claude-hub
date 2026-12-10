## Summary

<!-- Describe what this PR changes and why. -->

## Verification Checklist

- [ ] Zero third-party Python runtime dependencies added (stdlib only)
- [ ] `ruff check src tests` passes with zero warnings
- [ ] `pytest -v` passes with isolated `CLAUDE_HUB_HOME` (never touches real `~/.claude*` profiles)
- [ ] `sh -n src/claude_hub/assets/claude-profile.sh` passes
- [ ] No raw tokens, personal paths, or personal email addresses committed
- [ ] Docs (`README.md`, `docs/`, `CHANGELOG.md`) updated if CLI behavior changed
