#!/usr/bin/env python3
"""Spec Kit Gate: fail a pull request that changes code without its Spec Kit records.

Reads the pull request through the GitHub REST API only. It never checks out or
runs code from the pull request, so it is safe under pull_request_target.

Rules, first match wins:
   1. Override label applied by the repository owner
      after the push of the head commit (GitHub's
      repository activity time)                        -> pass
   2. Dependency bot author, and only manifests,
      lockfiles, Dockerfiles or .github/ changed       -> pass
   3. Promotion from a long-lived branch               -> pass
   4. Opened before the grandfather cutoff             -> pass
   5. Only docs or repo-tooling config changed         -> pass
   6. Only lockfiles changed, or a deps-titled PR
      that changes only manifests and lockfiles        -> pass
   7. Only test files changed (docs and config may
      come along)                                      -> pass
   8. Malformed or missing type                        -> fail
   9. Verifiable revert                                -> pass
  10. feat                                             -> needs a complete spec directory
  11. fix                                              -> needs a complete bug directory
  12. any other type                                   -> needs either one

A directory counts when the pull request touches it, or when the pull request
body names it on a "Spec:" or "Bug:" line (follow-up pull requests of one feature).

The decision itself is the pure function decide(); main() only gathers its inputs
from the API, so the rules can be unit tested without network access.
"""

import http.client
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

TYPES = {"feat", "fix", "docs", "style", "refactor", "perf", "test", "build", "ci", "chore", "revert"}
# A branch prefix alone cannot prove a revert, so it never yields that type.
BRANCH_TYPES = TYPES - {"revert"}
DEP_BOTS = {"dependabot[bot]", "renovate[bot]"}
SPEC_FILES = ("spec.md", "plan.md", "tasks.md")
BUG_FILES = ("assessment.md", "fix.md", "test.md")
DEFAULT_OVERRIDE_LABEL = "spec-kit-override"
MAX_PAGES = 30
FILE_LIMIT = 3000

SPEC_DIR = re.compile(r"^(specs/[0-9]{3}[A-Za-z0-9._-]*)/")
BUG_DIR = re.compile(r"^(\.specify/bugs/[A-Za-z0-9][A-Za-z0-9._-]*)/")
BODY_SPEC = re.compile(r"(?im)^[ \t>*-]*spec:[ \t]*[\[`]*(specs/[0-9]{3}[A-Za-z0-9._-]*)")
BODY_BUG = re.compile(r"(?im)^[ \t>*-]*bug:[ \t]*[\[`]*(\.specify/bugs/[A-Za-z0-9][A-Za-z0-9._-]*)")
HTML_COMMENT = re.compile(r"<!--.*?(-->|\Z)", re.S)
TITLE = re.compile(r"^([A-Za-z]+)(?:\(([^)]*)\))?!?: \S")
TITLE_LIKE = re.compile(r"^\s*([A-Za-z]+)\s*(?:\([^)]*\))?\s*!?\s*:")
GITHUB_REVERT_TITLE = re.compile(r'^Revert ".+"$', re.S)
REVERT_COMMIT = re.compile(r"This reverts commit [0-9a-f]{7,40}")
REVERT_BODY = re.compile(r"(?m)^\s*Reverts [A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+\b")
BRANCH = re.compile(r"^([a-z]+)/")

# Docs and repo-tooling config. Everything under .github/ counts as config,
# workflows included.
DOC_PREFIXES = ("docs/", "specs/", ".specify/", ".claude/", ".github/", ".vscode/")
DOC_SUFFIXES = (".md", ".mdx", ".rst", ".adoc")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico")
DOC_NAMES = {
    "README", "CHANGELOG", "CHANGES", "HISTORY", "LICENSE", "LICENCE", "COPYING", "NOTICE",
    "CONTRIBUTING", "AUTHORS", "CONTRIBUTORS", "CODE_OF_CONDUCT", "SECURITY", "SUPPORT",
}
CONFIG_NAMES = {
    "CODEOWNERS",
    ".gitignore", ".gitattributes", ".editorconfig",
    ".nvmrc", ".node-version", ".python-version",
    ".prettierignore", ".eslintignore", ".gitleaks.toml", ".gitleaksignore",
    ".oxlintrc.json", "biome.json", "biome.jsonc", "knip.json", "knip.jsonc",
    "renovate.json", ".pre-commit-config.yaml", "lefthook.yml",
    ".env.example", ".mcp.json.example",
}
CONFIG_PATTERNS = re.compile(r"^(\.prettierrc|\.eslintrc|eslint\.config|commitlint\.config|\.markdownlint)")

# Container and build files always count as code, even inside a docs or test directory.
DOCKERFILES = re.compile(r"^(Dockerfile|Containerfile)([._-].*)?$|.*\.(Dockerfile|Containerfile)$")
BUILD_FILES = re.compile(r"^\.dockerignore$|^(docker-)?compose([._-].*)?\.ya?ml$")

# Test files. Directory names count anywhere except under a deploy root, where a
# directory called tests or e2e can be a deployed function. File name patterns
# count only for source code extensions.
CODE_EXT = (
    r"(js|jsx|mjs|cjs|ts|tsx|mts|cts|py|go|rb|rs|java|kt|kts|scala|cs|fs|swift|php|dart"
    r"|ex|exs|c|cc|cpp|h|hpp|m|vue|svelte|sh)"
)
TEST_DIRS = {"test", "tests", "__tests__", "__mocks__", "testdata", "e2e", "cypress", "playwright"}
DEPLOY_ROOTS = ("supabase/functions/", "netlify/functions/", "functions/")
TEST_NAMES = re.compile(
    r"^test_[^/]+\.py$"
    r"|^conftest\.py$"
    r"|^[^/]+_test\." + CODE_EXT + r"$"
    r"|^[^/]+\.(test|spec|cy)\." + CODE_EXT + r"$"
    r"|^[^/]+_spec\.rb$"
    r"|^[A-Z][A-Za-z0-9]*Tests?\.(java|kt|cs|swift|php)$"
)

LOCKFILES = {
    "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock",
    "bun.lock", "bun.lockb", "deno.lock", "poetry.lock", "uv.lock", "Pipfile.lock",
    "Cargo.lock", "go.sum", "composer.lock", "Gemfile.lock",
}
MANIFESTS = {
    "package.json", "pnpm-workspace.yaml", "deno.json", "deno.jsonc", "pyproject.toml",
    "Pipfile", "Cargo.toml", "go.mod", "composer.json", "Gemfile",
}
MANIFEST_PATTERNS = re.compile(r"^requirements[A-Za-z0-9._-]*\.txt$")


def basename(path):
    return path.rsplit("/", 1)[-1]


def clean(text):
    """Make untrusted text safe to print in the summary and in workflow commands."""
    return str(text).replace("\r", " ").replace("\n", " ").replace("`", "'")


def is_dockerfile(path):
    name = basename(path)
    return not name.endswith(DOC_SUFFIXES) and bool(DOCKERFILES.match(name))


def is_build_file(path):
    name = basename(path)
    if name.endswith(DOC_SUFFIXES):
        return False
    return bool(DOCKERFILES.match(name) or BUILD_FILES.match(name))


def is_docs_or_config(path):
    if path.startswith(".github/"):
        return True
    if is_build_file(path):
        return False
    name = basename(path)
    return (
        path.startswith(DOC_PREFIXES)
        or name.endswith(DOC_SUFFIXES)
        or name.lower().endswith(IMAGE_SUFFIXES)
        or name in DOC_NAMES
        or name in CONFIG_NAMES
        or bool(CONFIG_PATTERNS.match(name))
    )


def is_test_file(path):
    if is_build_file(path):
        return False
    parts = path.split("/")
    name = parts[-1]
    if TEST_NAMES.match(name):
        return True
    if path.startswith(DEPLOY_ROOTS):
        return False
    dirs = parts[:-1]
    if any(part in TEST_DIRS for part in dirs):
        return True
    return "spec" in dirs and name.endswith(".rb")


def is_lockfile(path):
    return basename(path) in LOCKFILES


def is_manifest(path):
    name = basename(path)
    return name in MANIFESTS or bool(MANIFEST_PATTERNS.match(name))


def parse_type(title, branch):
    """Return (type, scope, source).

    The title wins. A title that looks typed but breaks the format returns
    source "malformed" instead of falling back to the branch prefix.
    """
    if GITHUB_REVERT_TITLE.match(title):
        return "revert", "", "github-revert-title"
    m = TITLE.match(title)
    if m and m.group(1).lower() in TYPES:
        return m.group(1).lower(), (m.group(2) or ""), "title"
    m = TITLE_LIKE.match(title)
    if m and m.group(1).lower() in TYPES:
        return None, "", "malformed"
    m = BRANCH.match(branch)
    if m and m.group(1) in BRANCH_TYPES:
        return m.group(1), "", "branch"
    return None, "", None


def body_refs(body):
    visible = HTML_COMMENT.sub("", body)
    specs = {ref.rstrip(".") for ref in BODY_SPEC.findall(visible)}
    bugs = {ref.rstrip(".") for ref in BODY_BUG.findall(visible)}
    return specs, bugs


def is_verified_revert(source, body, commit_messages):
    commits_revert = bool(commit_messages) and all(REVERT_COMMIT.search(m or "") for m in commit_messages)
    if source == "github-revert-title":
        return commits_revert or bool(REVERT_BODY.search(body))
    return commits_revert


def parse_time(value):
    return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))


# Activity types that set a branch to a new commit.
PUSH_ACTIVITY = {"push", "force_push", "branch_creation"}
# Failures of one API call: HTTP errors, network errors, timeouts, broken JSON.
API_ERRORS = (urllib.error.URLError, http.client.HTTPException, socket.timeout, TimeoutError, json.JSONDecodeError)


def last_labeled(events, label):
    """Return (login, created_at) of the latest application of the label, or None."""
    found = None
    for event in events:
        if event.get("event") == "labeled" and (event.get("label") or {}).get("name") == label:
            found = ((event.get("actor") or {}).get("login") or "", event.get("created_at") or "")
    return found


def push_time(activities, head_sha):
    """Return (timestamp, note) for the push that put head_sha on the head branch.

    activities: the repository activity API result for the head branch, newest first.
    Only the newest entry counts, and it must be a push that set the branch to
    head_sha. Its timestamp is recorded by GitHub, unlike commit dates, and a later
    push of an older commit is a new entry with a new time. Anything else returns
    an empty timestamp and a note, and the caller ignores the override.
    """
    if not activities:
        return "", "GitHub lists no push to the head branch."
    latest = activities[0]
    kind = latest.get("activity_type") or ""
    if kind not in PUSH_ACTIVITY:
        return "", f"The latest activity on the head branch is `{clean(kind)}`, not a push."
    if latest.get("after") != head_sha:
        return "", "The latest push to the head branch is not the pull request's head commit."
    if not latest.get("timestamp"):
        return "", "The latest push to the head branch has no timestamp."
    return latest["timestamp"], ""


def how_to_fix(override_label):
    return [
        "### How to fix",
        "",
        "- **Feature (`feat`)**: run `/speckit-specify`, `/speckit-clarify`, `/speckit-plan`, `/speckit-tasks`, "
        "and commit `specs/NNN-name/` with `spec.md`, `plan.md` and `tasks.md`.",
        "- **Bug fix (`fix`)**: run `/speckit-bug-assess`, `/speckit-bug-fix`, `/speckit-bug-test`, "
        "and commit `.specify/bugs/<slug>/` with " + ", ".join(f"`{n}`" for n in BUG_FILES) + ".",
        "- **Follow-up pull request of work that already has records**: add a line to the pull request "
        "description, `Spec: specs/NNN-name` or `Bug: .specify/bugs/<slug>`.",
        "- **Any other type that changes code** (`refactor`, `perf`, `test`, `style`, `chore`, `ci`, `build`, "
        "`docs`): link either a spec directory or a bug directory in one of the ways above.",
        "- **Wrong or malformed type**: fix the pull request title. It must follow Conventional Commits, "
        "for example `feat(scope): add thing`.",
        "",
        "Exempt without records: verifiable reverts (GitHub `Revert \"...\"` pull requests, or commits that say "
        "`This reverts commit <sha>`), dependency bumps that change only manifests and lockfiles, and pull "
        "requests that change only tests, docs or repo-tooling config.",
        f"Emergency: the repository owner can apply the `{override_label}` label. It must be applied again "
        "after every new push.",
    ]


def decide(
    pr,
    files,
    exists,
    owner,
    override=None,
    override_label=DEFAULT_OVERRIDE_LABEL,
    head_pushed_at="",
    push_note="",
    commit_messages=(),
    grandfather_before="",
    promotion_branches=(),
    repo="",
):
    """Return (ok, headline, detail_lines).

    pr: the pull request object from the REST API.
    files: the changed-file objects from the REST API (filename, status, previous_filename).
    exists: callable(path) -> bool, true when the file exists on the PR head or base.
    owner: login of the repository owner, the only account whose override counts.
    override: (login, labeled_at) of the latest application of the override label, or None.
    head_pushed_at: server-recorded time the head commit reached the pull request (see push_time),
        or "" when unknown. An override applied at or before it, or with no known time, does not count.
    push_note: why the push time is unknown, shown when the override is ignored for that reason.
    commit_messages: messages of the pull request's commits, used to verify a revert.
    """
    title = pr.get("title") or ""
    body = pr.get("body") or ""
    branch = pr["head"]["ref"]
    user = pr.get("user") or {}
    author = user.get("login") or ""
    warnings = []

    if override is not None:
        actor, labeled_at = override
        unconfirmed = (
            f"- Label `{override_label}` ignored: the time of the latest push cannot be confirmed. {push_note} "
            "The owner can apply it again."
        )
        if not actor and push_note:
            warnings.append(unconfirmed)
        elif not (owner and actor.lower() == owner.lower()):
            warnings.append(
                f"- Label `{override_label}` was applied by `{clean(actor)}`, who is not the repository owner. "
                "Ignored."
            )
        elif push_note and not head_pushed_at:
            warnings.append(unconfirmed)
        elif not head_pushed_at or not labeled_at:
            warnings.append(
                f"- Label `{override_label}` ignored: GitHub has no recorded time for the latest push to this "
                "pull request, so the label cannot be shown to be newer. The owner can apply it again."
                + (f" {push_note}" if push_note else "")
            )
        elif parse_time(labeled_at) <= parse_time(head_pushed_at):
            warnings.append(
                f"- Label `{override_label}` was applied at {clean(labeled_at)}, before the latest push "
                f"({clean(head_pushed_at)}). Ignored: the owner must apply it again after a push."
            )
        else:
            return True, f"Override: `{override_label}` was applied by the repository owner `{clean(actor)}`.", []

    # Each renamed file is classified under both names; the stricter class wins.
    paths = []
    for f in files:
        paths.append(f["filename"])
        if f.get("status") == "renamed" and f.get("previous_filename"):
            paths.append(f["previous_filename"])
    truncated = len(files) >= FILE_LIMIT

    if author in DEP_BOTS and user.get("type") == "Bot":
        if paths and not truncated and all(
            is_manifest(p) or is_lockfile(p) or is_dockerfile(p) or p.startswith(".github/") for p in paths
        ):
            return True, f"Exempt: dependency bot pull request (`{clean(author)}`).", warnings
        warnings.append(
            f"- Dependency bot pull request (`{clean(author)}`) changes more than manifests, lockfiles, "
            "Dockerfiles and `.github/`, so it is not exempt."
        )

    same_repo = ((pr["head"].get("repo") or {}).get("full_name") or "") == repo
    if same_repo and branch in set(promotion_branches):
        base = pr["base"]["ref"]
        return (
            True,
            f"Exempt: promotion of `{clean(branch)}` into `{clean(base)}`. Its commits were gated on the way in.",
            warnings,
        )

    created = pr.get("created_at") or ""
    if grandfather_before and created and parse_time(created) < parse_time(grandfather_before):
        return True, f"Exempt: opened {clean(created)}, before enforcement began ({grandfather_before}).", warnings

    kind, scope, source = parse_type(title, branch)

    if paths and not truncated:
        if all(is_docs_or_config(p) for p in paths):
            return True, f"Exempt: all {len(paths)} changed paths are docs or repo-tooling config.", warnings
        if all(is_lockfile(p) for p in paths):
            return True, "Exempt: only lockfiles changed.", warnings
        if (
            kind in ("chore", "build")
            and scope.startswith("deps")
            and all(is_lockfile(p) or is_manifest(p) for p in paths)
        ):
            return True, f"Exempt: dependency bump (`{kind}({clean(scope)})`, manifests and lockfiles only).", warnings
        if all(is_test_file(p) or is_docs_or_config(p) for p in paths):
            return True, "Exempt: only test files changed (plus docs or repo-tooling config).", warnings

    code = [p for p in paths if not is_docs_or_config(p)]
    if kind is None:
        if source == "malformed":
            headline = (
                "The title looks like a Conventional Commit but is malformed: use `<type>(<scope>): <summary>` "
                "with one space after the colon."
            )
        else:
            headline = (
                "Cannot tell the change type: the title is not a Conventional Commit and the branch has no type prefix."
            )
        return (
            False,
            headline,
            warnings + [f"- Title: `{clean(title)}`", f"- Branch: `{clean(branch)}`", ""] + how_to_fix(override_label),
        )

    if kind == "revert":
        if is_verified_revert(source, body, commit_messages):
            return True, "Exempt: verified revert.", warnings
        warnings.append(
            "- Revert not verified: every commit must say `This reverts commit <sha>`, or a GitHub "
            "`Revert \"...\"` pull request must say `Reverts owner/repo#N` in its description."
        )

    touched = [f["filename"] for f in files if f.get("status") != "removed"]
    body_specs, body_bugs = body_refs(body)
    spec_dirs = sorted({m.group(1) for m in map(SPEC_DIR.match, touched) if m} | body_specs)
    bug_dirs = sorted({m.group(1) for m in map(BUG_DIR.match, touched) if m} | body_bugs)
    want_spec = kind != "fix"
    want_bug = kind != "feat"
    shown_source = "title" if source == "github-revert-title" else source

    report = []
    candidates = ([(d, SPEC_FILES) for d in spec_dirs] if want_spec else []) + (
        [(d, BUG_FILES) for d in bug_dirs] if want_bug else []
    )
    for directory, required in candidates:
        missing = [name for name in required if not exists(f"{directory}/{name}")]
        if not missing:
            return (
                True,
                f"`{kind}` (from {shown_source}) is linked to `{directory}`, which has {', '.join(required)}.",
                warnings,
            )
        report.append(f"- `{directory}` is missing: {', '.join(missing)}")

    need = {
        "feat": "a spec directory `specs/NNN-name/` with spec.md, plan.md and tasks.md",
        "fix": "a bug directory `.specify/bugs/<slug>/` with " + ", ".join(BUG_FILES),
    }.get(kind, "a spec directory or a bug directory with its full set of files")
    detail = warnings + [
        f"- Type: `{kind}` (from {shown_source})",
        f"- Code files changed: {len(code)}" + (f", for example `{clean(code[0])}`" if code else ""),
        f"- Needs: {need}",
    ]
    detail += report or ["- No spec or bug directory is touched by this pull request or named in its description."]
    return (
        False,
        f"This `{kind}` pull request changes code without complete Spec Kit records.",
        detail + [""] + how_to_fix(override_label),
    )


class GitHub:
    def __init__(self, api_url, token, repo):
        self.api_url = api_url
        self.token = token
        self.repo = repo

    def get(self, path, allow_404=False):
        req = urllib.request.Request(
            path if path.startswith("http") else f"{self.api_url}{path}",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "spec-kit-gate",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            if allow_404 and err.code == 404:
                return None
            raise

    def paged(self, path):
        return self.paged_complete(path)[0]

    def paged_complete(self, path):
        """Return (items, complete). complete is false when the page cap cut the list short."""
        items = []
        for page in range(1, MAX_PAGES + 1):
            sep = "&" if "?" in path else "?"
            batch = self.get(f"{path}{sep}per_page=100&page={page}")
            items.extend(batch)
            if len(batch) < 100:
                return items, True
        return items, False

    def exists(self, path, refs):
        quoted = urllib.parse.quote(path)
        for ref in refs:
            found = self.get(
                f"/repos/{self.repo}/contents/{quoted}?ref={urllib.parse.quote(ref, safe='')}", allow_404=True
            )
            if isinstance(found, dict) and found.get("type") == "file":
                return True
        return False

    def last_labeler(self, number, label):
        """Return (login, created_at) of the latest application of the label, or None."""
        return last_labeled(self.paged(f"/repos/{self.repo}/issues/{number}/events"), label)

    def branch_activity(self, repo, branch):
        """Return the newest activity entry for a branch, as a list of at most one."""
        ref = urllib.parse.quote(f"refs/heads/{branch}", safe="")
        return self.get(f"/repos/{repo}/activity?ref={ref}&per_page=1") or []


def report(ok, headline, lines):
    body = [f"## Spec Kit Gate: {'passed' if ok else 'FAILED'}", "", headline, ""] + list(lines)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("\n".join(body) + "\n")
    print("\n".join(body))
    if not ok:
        print(f"::error title=Spec Kit Gate::{clean(headline)}")


def gather_and_decide(gh, repo, number, owner, label, event_head_sha=""):
    """Collect the inputs for decide() from the API.

    event_head_sha: the head SHA in the event that started the run. The override
    counts only when the API reports the same head, so a push that lands while the
    job runs cannot borrow a label meant for the commit before it.
    """
    pr = gh.get(f"/repos/{repo}/pulls/{number}")
    labels = {item["name"] for item in pr.get("labels", [])}
    override, head_pushed_at, push_note = None, "", ""
    if label in labels:
        events, complete = gh.paged_complete(f"/repos/{repo}/issues/{number}/events")
        override = last_labeled(events, label) or ("", "")
        head_repo = (pr["head"].get("repo") or {}).get("full_name") or ""
        if not complete:
            push_note = "The issue events list is longer than the gate reads, so the latest label is unknown."
        elif not event_head_sha or event_head_sha != pr["head"]["sha"]:
            push_note = (
                "The head commit changed after this run started (event head "
                f"`{clean(event_head_sha[:12]) or 'unknown'}`, current head `{clean(pr['head']['sha'][:12])}`)."
            )
        elif head_repo != repo:
            push_note = "The head branch is in another repository, whose pushes the gate does not read."
        else:
            try:
                head_pushed_at, push_note = push_time(gh.branch_activity(repo, pr["head"]["ref"]), pr["head"]["sha"])
            except API_ERRORS as err:
                reason = clean(getattr(err, "code", "") or getattr(err, "reason", "") or type(err).__name__)
                push_note = f"The repository activity API failed ({reason})."
    files = gh.paged(f"/repos/{repo}/pulls/{number}/files")
    commits = gh.paged(f"/repos/{repo}/pulls/{number}/commits")
    refs = [f"refs/pull/{number}/head", pr["base"]["ref"]]

    return decide(
        pr,
        files,
        exists=lambda path: gh.exists(path, refs),
        owner=owner,
        override=override,
        override_label=label,
        head_pushed_at=head_pushed_at,
        push_note=push_note,
        commit_messages=[(c.get("commit") or {}).get("message") or "" for c in commits],
        grandfather_before=os.environ.get("GRANDFATHER_BEFORE", "").strip(),
        promotion_branches={b.strip() for b in os.environ.get("PROMOTION_BRANCHES", "").split(",") if b.strip()},
        repo=repo,
    )


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    number = os.environ["PR_NUMBER"]
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip() or repo.split("/", 1)[0]
    label = os.environ.get("OVERRIDE_LABEL", DEFAULT_OVERRIDE_LABEL).strip() or DEFAULT_OVERRIDE_LABEL
    gh = GitHub(os.environ.get("GITHUB_API_URL", "https://api.github.com"), os.environ["GITHUB_TOKEN"], repo)

    try:
        ok, headline, lines = gather_and_decide(
            gh, repo, number, owner, label, event_head_sha=os.environ.get("EVENT_HEAD_SHA", "").strip()
        )
    except API_ERRORS as err:
        reason = clean(getattr(err, "code", "") or getattr(err, "reason", "") or type(err).__name__)
        ok, headline, lines = False, f"GitHub API error ({reason}). Re-run the job.", [
            "- The gate could not read the pull request, so it fails closed. This is not a verdict on the change."
        ]
    report(ok, headline, lines)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
