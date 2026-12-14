# OmniTrack

## Spec Kit workflow (required)

Run the Spec Kit flow before writing code. The `Spec Kit Gate` check fails when the records are missing, and
it blocks the merge once branch protection is on.

- Feature (`feat`): `/speckit-specify`, then `/speckit-clarify`, `/speckit-plan`, `/speckit-tasks`,
  `/speckit-analyze`, `/speckit-implement`, `/speckit-converge`. Commit `specs/NNN-name/` with `spec.md`,
  `plan.md` and `tasks.md`.
- Bug fix (`fix`): `/speckit-bug-assess`, then `/speckit-bug-fix`, then `/speckit-bug-test`. Commit
  `.specify/bugs/<slug>/` with `assessment.md`, `fix.md` and `test.md`, all three before merge.
- Any other change to code (`refactor`, `perf`, `test`, `style`, `chore`, `ci`, `build`, or `docs` that
  touches code): link a spec directory or a bug directory. Use the feature flow for a behavior change and the
  bug flow for a correction. Dockerfiles, compose files and build config count as code.
- Follow-up pull request for work that already has records: put `Spec: specs/NNN-name` or
  `Bug: .specify/bugs/<slug>` on its own line in the pull request description.
- Exempt without records:
  - a revert that GitHub can verify: a `Revert "..."` pull request from the GitHub revert button, or commits
    that each say `This reverts commit <sha>`;
  - pull requests that change only test files;
  - dependency bumps (Dependabot, Renovate, `chore(deps)`, `build(deps)`, lockfile-only) only when they change
    manifests and lockfiles alone;
  - pull requests that change only docs or repo-tooling config, which includes everything under `.github/`.
- Naming follows Conventional Commits 1.0.0: pull request title `<type>(<scope>): <summary>`, branch
  `<type>/<short-kebab-name>`. The branch prefix uses the same types. The title type decides the rule and the
  branch prefix is only the fallback, so the branch and the title must agree.
- Never retitle a change or move files to get past the gate.
- Read `.specify/memory/constitution.md` before planning.
- Never hand-edit `.claude/skills/speckit-*` or the CLI-managed files under `.specify/`. Project-owned:
  `.specify/memory/` and `.specify/bugs/`.
- Never apply the `spec-kit-override` label. Only the repository owner does, and the gate ignores it from
  anyone else. The owner removes it after use; it counts only when applied after the latest push, so a new
  push needs it applied again.
