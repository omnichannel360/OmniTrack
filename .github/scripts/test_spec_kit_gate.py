"""Unit tests for the Spec Kit Gate decision logic. Standard library only, no network.

Run from the repository root:
    python3 -m unittest discover -s .github/scripts -p 'test_*.py' -v
"""

import json
import os
import socket
import sys
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import spec_kit_gate as gate  # noqa: E402

REPO = "acme/widgets"
OWNER = "acme"
CUTOFF = "2026-12-14T00:00:00Z"
HEAD_AT = "2026-12-15T12:00:00Z"
REVERT_MSG = 'Revert "feat: x"\n\nThis reverts commit 0123456789abcdef0123456789abcdef01234567.'


def make_pr(title, branch="feature/x", body="", author="dev", author_type="User",
            created="2026-12-15T10:00:00Z", head_repo=REPO, base="main"):
    return {
        "title": title,
        "body": body,
        "created_at": created,
        "user": {"login": author, "type": author_type},
        "head": {"ref": branch, "repo": {"full_name": head_repo}, "sha": "abc"},
        "base": {"ref": base},
        "labels": [],
    }


def files(*paths, status="modified"):
    return [{"filename": p, "status": status} for p in paths]


def renamed(old, new):
    return {"filename": new, "previous_filename": old, "status": "renamed"}


def existing(*paths):
    known = set(paths)
    return lambda path: path in known


def nothing_exists(path):
    return False


SPEC = "specs/001-retry-sweep"
SPEC_FILES = [f"{SPEC}/spec.md", f"{SPEC}/plan.md", f"{SPEC}/tasks.md"]
BUG = ".specify/bugs/lost-lease"
BUG_FILES = [f"{BUG}/assessment.md", f"{BUG}/fix.md", f"{BUG}/test.md"]


def run(pr, changed, exists=nothing_exists, override=None, promotion=(), commits=("feat: x",),
        pushed_at=HEAD_AT):
    return gate.decide(
        pr,
        changed,
        exists=exists,
        owner=OWNER,
        override=override,
        head_pushed_at=pushed_at,
        commit_messages=list(commits),
        grandfather_before=CUTOFF,
        promotion_branches=promotion,
        repo=REPO,
    )


class Base(unittest.TestCase):
    def assertPass(self, result):
        ok, headline, lines = result
        self.assertTrue(ok, f"expected pass, got: {headline} {lines}")

    def assertFail(self, result):
        ok, headline, lines = result
        self.assertFalse(ok, f"expected fail, got: {headline}")


class RecordTests(Base):
    def test_feat_without_spec_fails(self):
        result = run(make_pr("feat(worker): add retry sweep"), files("src/worker.ts"))
        self.assertFail(result)
        self.assertIn("feat", result[1])

    def test_feat_with_spec_dir_in_diff_passes(self):
        changed = files("src/worker.ts", *SPEC_FILES, status="added")
        self.assertPass(run(make_pr("feat(worker): add retry sweep"), changed, exists=existing(*SPEC_FILES)))

    def test_feat_with_incomplete_spec_dir_fails(self):
        changed = files("src/worker.ts", f"{SPEC}/spec.md", status="added")
        result = run(make_pr("feat: add retry sweep"), changed, exists=existing(f"{SPEC}/spec.md"))
        self.assertFail(result)
        self.assertTrue(any("plan.md" in line and "tasks.md" in line for line in result[2]))

    def test_feat_with_spec_body_reference_passes(self):
        pr = make_pr("feat(worker): second slice", body=f"Follow-up.\n\nSpec: {SPEC}\n")
        self.assertPass(run(pr, files("src/worker.ts"), exists=existing(*SPEC_FILES)))

    def test_feat_with_spec_body_reference_to_missing_dir_fails(self):
        pr = make_pr("feat(worker): second slice", body=f"Spec: {SPEC}")
        self.assertFail(run(pr, files("src/worker.ts")))

    def test_feat_does_not_accept_bug_record(self):
        changed = files("src/worker.ts", *BUG_FILES, status="added")
        self.assertFail(run(make_pr("feat: add thing"), changed, exists=existing(*BUG_FILES)))

    def test_removed_spec_files_do_not_link(self):
        changed = files("src/worker.ts") + files(*SPEC_FILES, status="removed")
        self.assertFail(run(make_pr("feat: add thing"), changed, exists=existing(*SPEC_FILES)))

    def test_fix_with_three_bug_files_passes(self):
        changed = files("src/worker.ts", *BUG_FILES, status="added")
        self.assertPass(run(make_pr("fix(worker): count resolved gaps"), changed, exists=existing(*BUG_FILES)))

    def test_fix_with_only_assessment_fails(self):
        changed = files("src/worker.ts", f"{BUG}/assessment.md", status="added")
        result = run(make_pr("fix(worker): count resolved gaps"), changed, exists=existing(f"{BUG}/assessment.md"))
        self.assertFail(result)
        self.assertTrue(any("fix.md" in line and "test.md" in line for line in result[2]))

    def test_fix_does_not_accept_spec_record(self):
        changed = files("src/worker.ts", *SPEC_FILES, status="added")
        self.assertFail(run(make_pr("fix: correct thing"), changed, exists=existing(*SPEC_FILES)))

    def test_other_type_with_spec_passes(self):
        pr = make_pr("refactor(worker): split pass", body=f"Spec: {SPEC}")
        self.assertPass(run(pr, files("src/worker.ts"), exists=existing(*SPEC_FILES)))

    def test_other_type_with_bug_passes(self):
        pr = make_pr("perf: faster claim", body=f"Bug: {BUG}")
        self.assertPass(run(pr, files("src/worker.ts"), exists=existing(*BUG_FILES)))


class BodyReferenceTests(Base):
    def check(self, body, expect_pass=True):
        pr = make_pr("feat: slice", body=body)
        result = run(pr, files("src/worker.ts"), exists=existing(*SPEC_FILES))
        (self.assertPass if expect_pass else self.assertFail)(result)

    def test_backticks(self):
        self.check(f"Spec: `{SPEC}`")

    def test_blockquote_and_bullet(self):
        self.check(f"> Spec: {SPEC}")
        self.check(f"- spec: {SPEC}")

    def test_trailing_period(self):
        self.check(f"Spec: {SPEC}.")

    def test_markdown_link(self):
        self.check(f"Spec: [{SPEC}](https://example.invalid/tree/main/{SPEC})")

    def test_html_comment_ignored(self):
        self.check(f"<!--\nSpec: {SPEC}\n-->\nNo record yet.", expect_pass=False)
        self.check(f"<!-- template --> \nSpec: {SPEC}")

    def test_bug_reference_variants(self):
        pr = make_pr("fix: lease", body=f"Bug: [`{BUG}`](link).")
        self.assertPass(run(pr, files("src/worker.ts"), exists=existing(*BUG_FILES)))


class ExemptionTests(Base):
    def test_docs_only_passes(self):
        self.assertPass(run(make_pr("docs: explain flags"), files("README.md", "docs/ops.md")))

    def test_extensionless_docs_and_images_pass(self):
        changed = files("README", "CHANGELOG", "LICENSE", "CONTRIBUTING", "docs/img/flow.png", "assets/logo.SVG")
        self.assertPass(run(make_pr("docs: assets"), changed))

    def test_npmrc_is_not_config(self):
        self.assertFail(run(make_pr("chore: registry"), files(".npmrc")))

    def test_docs_title_touching_code_needs_record(self):
        self.assertFail(run(make_pr("docs: explain flags"), files("README.md", "src/flags.ts")))

    def test_github_only_passes(self):
        changed = files(".github/workflows/ci.yml", ".github/scripts/check.py")
        self.assertPass(run(make_pr("ci: add lint job"), changed))

    def test_github_dockerfile_is_config_docs_dockerfile_is_code(self):
        self.assertPass(run(make_pr("ci: runner image"), files(".github/Dockerfile")))
        self.assertFail(run(make_pr("docs: sample image"), files("docs/Dockerfile")))

    def test_doc_suffix_is_never_a_build_file(self):
        self.assertFalse(gate.is_build_file("Dockerfile.md"))
        self.assertPass(run(make_pr("docs: image notes"), files("Dockerfile.md", "compose.notes.md")))

    def test_dockerfile_only_chore_needs_record(self):
        self.assertFail(run(make_pr("chore: bump base image"), files("Dockerfile")))

    def test_dockerfile_only_chore_with_record_passes(self):
        pr = make_pr("chore: bump base image", body=f"Bug: {BUG}")
        self.assertPass(run(pr, files("Dockerfile"), exists=existing(*BUG_FILES)))

    def test_compose_and_dockerignore_count_as_code(self):
        self.assertFail(run(make_pr("chore: tweak compose"), files("docker-compose.snippet.yml")))
        self.assertFail(run(make_pr("chore: tweak ignore"), files(".dockerignore")))
        self.assertFail(run(make_pr("test: e2e image"), files("tests/Dockerfile")))

    def test_build_config_counts_as_code(self):
        self.assertFail(run(make_pr("build: change bundler"), files("vite.config.ts", "tsconfig.json")))

    def test_deps_title_with_manifest_and_lockfile_passes(self):
        self.assertPass(run(make_pr("chore(deps): bump std"), files("deno.json", "deno.lock")))

    def test_deps_title_with_source_needs_record(self):
        self.assertFail(run(make_pr("chore(deps): bump std"), files("deno.json", "deno.lock", "src/main.ts")))

    def test_lockfile_plus_code_needs_record(self):
        self.assertFail(run(make_pr("chore: refresh"), files("deno.lock", "src/main.ts")))

    def test_lockfile_only_passes(self):
        self.assertPass(run(make_pr("chore: refresh lock"), files("deno.lock")))

    def test_empty_file_list_needs_record(self):
        self.assertFail(run(make_pr("feat: nothing yet"), []))

    def test_truncated_file_list_skips_content_exemptions(self):
        changed = files(*[f"docs/page{i}.md" for i in range(gate.FILE_LIMIT)])
        self.assertFail(run(make_pr("docs: big import"), changed))

    def test_rename_from_code_to_docs_is_code(self):
        self.assertFail(run(make_pr("docs: move"), [renamed("src/old.ts", "docs/old.ts")]))

    def test_rename_within_docs_passes(self):
        self.assertPass(run(make_pr("docs: move"), [renamed("docs/a.md", "docs/b.md")]))

    def test_rename_from_source_into_tests_is_not_test_only(self):
        self.assertFail(run(make_pr("test: move"), [renamed("src/helper.ts", "tests/helper.ts")]))

    def test_promotion_branch_passes(self):
        pr = make_pr("Release: sandbox to main", branch="sandbox")
        self.assertPass(run(pr, files("src/worker.ts"), promotion=("sandbox", "main")))

    def test_promotion_branch_from_fork_is_not_exempt(self):
        pr = make_pr("Release", branch="sandbox", head_repo="fork/widgets")
        self.assertFail(run(pr, files("src/worker.ts"), promotion=("sandbox",)))

    def test_grandfathered_passes(self):
        pr = make_pr("feat: old work", created="2026-12-13T23:59:59Z")
        self.assertPass(run(pr, files("src/worker.ts")))

    def test_created_at_cutoff_is_not_grandfathered(self):
        pr = make_pr("feat: new work", created=CUTOFF)
        self.assertFail(run(pr, files("src/worker.ts")))


class TestFileTests(Base):
    def test_test_only_passes(self):
        changed = files("src/worker.test.ts", "src/decide.test.ts")
        self.assertPass(run(make_pr("test(worker): cover lease expiry"), changed))

    def test_test_only_with_docs_passes(self):
        changed = files("tests/test_worker.py", "tests/fixtures/job.json", "README.md")
        self.assertPass(run(make_pr("test: cover lease expiry"), changed))

    def test_test_title_touching_source_needs_record(self):
        changed = files("src/worker.test.ts", "src/worker.ts")
        self.assertFail(run(make_pr("test(worker): cover lease expiry"), changed))

    def test_test_file_patterns(self):
        for path in (
            "src/a.test.ts", "web/b.spec.tsx", "pkg/c_test.go", "tests/test_d.py", "app/tests/util.py",
            "conftest.py", "src/__tests__/e.js", "src/__mocks__/f.ts", "e2e/login.ts",
            "src/test/java/com/acme/WidgetTest.java", "internal/testdata/input.json",
            "cypress/support/commands.js", "playwright/auth.setup.ts", "web/login.cy.ts",
            "spec/models/user_spec.rb", "spec/support/helpers.rb", "tests/Unit/UserTest.php",
            "tests/fixtures/payload.json", "supabase/functions/get-audit/index.test.ts",
        ):
            self.assertTrue(gate.is_test_file(path), path)
        for path in (
            "src/testing.ts", "src/contest.py", "src/latest/x.ts", "Dockerfile", "tests/Dockerfile",
            "data/report.test.json", "config/app.spec.yaml", "notes_test.txt",
            "supabase/functions/tests/index.ts", "supabase/functions/e2e/index.ts",
            "spec/openapi.yaml",
        ):
            self.assertFalse(gate.is_test_file(path), path)


class TypeTests(Base):
    def test_unknown_type_fails(self):
        result = run(make_pr("Add a thing", branch="misc-branch"), files("src/worker.ts"))
        self.assertFail(result)
        self.assertIn("Cannot tell the change type", result[1])

    def test_branch_prefix_is_fallback(self):
        self.assertEqual(gate.parse_type("Add a thing", "fix/lease"), ("fix", "", "branch"))
        self.assertEqual(gate.parse_type("feat(x): y", "fix/lease"), ("feat", "x", "title"))

    def test_breaking_and_capitalised_types(self):
        self.assertEqual(gate.parse_type("feat!: drop api", "x"), ("feat", "", "title"))
        self.assertEqual(gate.parse_type("Feat: add", "x"), ("feat", "", "title"))
        self.assertEqual(gate.parse_type("FIX(core): y", "x"), ("fix", "core", "title"))

    def test_malformed_titles_fail_without_branch_fallback(self):
        for title in ("feat:x", "feat : x", "feat(x):y"):
            self.assertEqual(gate.parse_type(title, "feat/x")[2], "malformed", title)
            result = run(make_pr(title, branch="feat/x"), files("src/worker.ts"), exists=existing(*SPEC_FILES))
            self.assertFail(result)
            self.assertIn("malformed", result[1])

    def test_untrusted_text_is_cleaned(self):
        result = run(make_pr("Add `x`\r\n::error::boom", branch="misc"), files("src/a`b\n.ts"))
        text = "\n".join([result[1]] + result[2])
        self.assertNotIn("\r", text)
        self.assertIn("Add 'x'  ::error::boom", text)
        self.assertEqual(gate.clean("a`b\r\nc"), "a'b  c")


class RevertTests(Base):
    def test_github_revert_with_commit_evidence_passes(self):
        pr = make_pr('Revert "feat(worker): add retry sweep"', branch="revert-12-feat")
        self.assertPass(run(pr, files("src/worker.ts"), commits=[REVERT_MSG]))

    def test_github_revert_with_body_evidence_passes(self):
        pr = make_pr('Revert "feat(worker): add retry sweep"', body="Reverts acme/widgets#12")
        self.assertPass(run(pr, files("src/worker.ts"), commits=["manual edit"]))

    def test_github_revert_without_evidence_needs_record(self):
        pr = make_pr('Revert "feat(worker): add retry sweep"')
        result = run(pr, files("src/worker.ts"), commits=["manual edit"])
        self.assertFail(result)
        self.assertTrue(any("Revert not verified" in line for line in result[2]))

    def test_conventional_revert_needs_commit_evidence(self):
        pr = make_pr("revert: undo retry sweep")
        self.assertPass(run(pr, files("src/worker.ts"), commits=[REVERT_MSG]))
        self.assertFail(run(pr, files("src/worker.ts"), commits=[REVERT_MSG, "tweak"]))
        self.assertFail(run(make_pr("revert: undo", body="Reverts acme/widgets#12"), files("src/worker.ts"),
                            commits=["tweak"]))

    def test_revert_branch_prefix_is_not_a_type(self):
        self.assertEqual(gate.parse_type("Undo it", "revert/sweep"), (None, "", None))
        self.assertFail(run(make_pr("Undo it", branch="revert/sweep"), files("src/worker.ts"), commits=[REVERT_MSG]))


class BotTests(Base):
    def dependabot(self, title="Bump std from 0.1 to 0.2"):
        return make_pr(title, branch="dependabot/x", author="dependabot[bot]", author_type="Bot")

    def test_dependabot_passes(self):
        self.assertPass(run(self.dependabot(), files("deno.json", "deno.lock")))
        self.assertPass(run(self.dependabot(), files("Dockerfile")))
        self.assertPass(run(self.dependabot(), files(".github/workflows/ci.yml")))

    def test_dependabot_touching_code_needs_record(self):
        result = run(self.dependabot(), files("deno.json", "src/main.ts"))
        self.assertFail(result)
        self.assertTrue(any("not exempt" in line for line in result[2]))

    def test_bot_name_without_bot_type_is_not_exempt(self):
        pr = make_pr("Bump std", branch="deps/x", author="dependabot[bot]", author_type="User")
        self.assertFail(run(pr, files("Dockerfile")))


class OverrideTests(Base):
    def test_override_by_owner_passes(self):
        result = run(make_pr("feat: urgent"), files("src/worker.ts"), override=("ACME", "2026-12-15T13:00:00Z"))
        self.assertPass(result)
        self.assertIn("ACME", result[1])

    def test_override_by_others_is_ignored(self):
        result = run(make_pr("feat: urgent"), files("src/worker.ts"),
                     override=("someone-else", "2026-12-15T13:00:00Z"))
        self.assertFail(result)
        self.assertTrue(any("someone-else" in line and "Ignored" in line for line in result[2]))

    def test_override_before_latest_push_is_ignored(self):
        result = run(make_pr("feat: urgent"), files("src/worker.ts"), override=("acme", "2026-12-15T11:00:00Z"))
        self.assertFail(result)
        self.assertTrue(any("before the latest push" in line for line in result[2]))

    def test_override_at_same_instant_as_push_is_ignored(self):
        self.assertFail(run(make_pr("feat: urgent"), files("src/worker.ts"), override=("acme", HEAD_AT)))


    def test_unknown_push_time_note_is_shown(self):
        noted = gate.decide(make_pr("feat: urgent"), files("src/worker.ts"), exists=nothing_exists, owner=OWNER,
                            override=("acme", "2026-12-14T02:12:20Z"), head_pushed_at="",
                            push_note="GitHub lists no push to the head branch.", repo=REPO)
        self.assertFalse(noted[0])
        self.assertTrue(any("cannot be confirmed" in line and "no push" in line for line in noted[2]))


HEAD_SHA = "abc"
X_SHA = "0123456789abcdef0123456789abcdef01234567"
B_SHA = "fedcba9876543210fedcba9876543210fedcba98"
LABEL = "spec-kit-override"


def activity(kind, after, at):
    return {"activity_type": kind, "after": after, "timestamp": at, "ref": "refs/heads/feature/x"}


def labeled(login, name, at):
    return {"event": "labeled", "label": {"name": name}, "actor": {"login": login}, "created_at": at}


class FakeGitHub:
    """Answers the calls gather_and_decide makes, from fixed data."""

    def __init__(self, head_sha=HEAD_SHA, events=(), activities=(), activity_error=None, events_complete=True,
                 head_repo=REPO):
        self.pr = make_pr("feat: urgent", head_repo=head_repo)
        self.pr["head"]["sha"] = head_sha
        self.pr["labels"] = [{"name": LABEL}]
        self.events = list(events)
        self.activities = list(activities)
        self.activity_error = activity_error
        self.events_complete = events_complete
        self.activity_calls = []

    def get(self, path, allow_404=False):
        if path.endswith("/pulls/9"):
            return self.pr
        raise AssertionError(path)

    def paged_complete(self, path):
        return self.events, self.events_complete

    def paged(self, path):
        if path.endswith("/files"):
            return files("src/worker.ts")
        return []

    def branch_activity(self, repo, branch):
        self.activity_calls.append((repo, branch))
        if self.activity_error is not None:
            raise self.activity_error
        return self.activities[:1]

    def exists(self, path, refs):
        return False


def gather(gh, event_head_sha=None):
    if event_head_sha is None:
        event_head_sha = gh.pr["head"]["sha"]
    return gate.gather_and_decide(gh, REPO, "9", OWNER, LABEL, event_head_sha=event_head_sha)


class OverridePushTimeTests(Base):
    def test_label_after_latest_push_of_head_is_honoured(self):
        gh = FakeGitHub(events=[labeled("acme", LABEL, "2026-12-14T03:00:01Z")],
                        activities=[activity("push", HEAD_SHA, "2026-12-14T03:00:00Z")])
        self.assertPass(gather(gh))
        self.assertEqual(gh.activity_calls, [(REPO, "feature/x")])

    def test_label_in_same_second_as_push_is_ignored(self):
        gh = FakeGitHub(events=[labeled("acme", LABEL, "2026-12-14T03:00:00Z")],
                        activities=[activity("push", HEAD_SHA, "2026-12-14T03:00:00Z")])
        self.assertFail(gather(gh))

    def test_backdated_commit_with_stale_label_is_ignored(self):
        # The commit date plays no part: only the activity time of the push counts.
        gh = FakeGitHub(events=[labeled("acme", LABEL, "2026-12-14T02:10:54Z")],
                        activities=[activity("push", HEAD_SHA, "2026-12-14T02:11:35Z")])
        ok, headline, lines = gather(gh)
        self.assertFalse(ok)
        self.assertTrue(any("before the latest push" in line for line in lines))

    def test_replay_after_force_push_is_ignored(self):
        # X pushed 01:00, force-push back to B 02:00, label 03:00, fast-forward to X again 04:00.
        gh = FakeGitHub(head_sha=X_SHA, events=[labeled("acme", LABEL, "2026-12-14T03:00:00Z")],
                        activities=[activity("push", X_SHA, "2026-12-14T04:00:00Z"),
                                    activity("force_push", B_SHA, "2026-12-14T02:00:00Z"),
                                    activity("push", X_SHA, "2026-12-14T01:00:00Z")])
        self.assertFail(gather(gh))

    def test_replay_of_commit_seen_on_earlier_branch_is_ignored(self):
        # X was pushed to a branch of the same name before this pull request, then pushed again after the label.
        gh = FakeGitHub(head_sha=X_SHA, events=[labeled("acme", LABEL, "2026-12-14T03:00:00Z")],
                        activities=[activity("push", X_SHA, "2026-12-14T04:00:00Z"),
                                    activity("branch_deletion", "0" * 40, "2026-12-14T01:30:00Z"),
                                    activity("branch_creation", X_SHA, "2026-12-14T01:00:00Z")])
        self.assertFail(gather(gh))

    def test_poc_scenario_from_review(self):
        # Runs for X at 01:00 and 04:00:05 made the earlier logic see a push at 02:00 and honour the label.
        gh = FakeGitHub(head_sha=X_SHA, events=[labeled("acme", LABEL, "2026-12-14T03:00:00Z")],
                        activities=[activity("push", X_SHA, "2026-12-14T04:00:00Z")])
        ok, headline, lines = gather(gh)
        self.assertFalse(ok)
        self.assertTrue(any("2026-12-14T04:00:00Z" in line for line in lines))

    def test_latest_push_not_head_is_ignored(self):
        gh = FakeGitHub(events=[labeled("acme", LABEL, "2026-12-14T05:00:00Z")],
                        activities=[activity("push", B_SHA, "2026-12-14T03:00:00Z")])
        ok, headline, lines = gather(gh)
        self.assertFalse(ok)
        self.assertTrue(any("not the pull request's head commit" in line for line in lines))

    def test_latest_activity_not_a_push_is_ignored(self):
        gh = FakeGitHub(events=[labeled("acme", LABEL, "2026-12-14T05:00:00Z")],
                        activities=[activity("pr_merge", HEAD_SHA, "2026-12-14T03:00:00Z")])
        self.assertFail(gather(gh))

    def test_empty_activity_is_ignored(self):
        gh = FakeGitHub(events=[labeled("acme", LABEL, "2026-12-14T05:00:00Z")], activities=[])
        ok, headline, lines = gather(gh)
        self.assertFalse(ok)
        self.assertTrue(any("no push" in line for line in lines))

    def test_activity_errors_are_ignored_and_the_gate_still_runs(self):
        for err in (
            urllib.error.HTTPError("u", 403, "Forbidden", {}, None),
            urllib.error.HTTPError("u", 404, "Not Found", {}, None),
            urllib.error.HTTPError("u", 500, "Server Error", {}, None),
            urllib.error.URLError("refused"),
            socket.timeout("timed out"),
            json.JSONDecodeError("bad", "x", 0),
        ):
            gh = FakeGitHub(events=[labeled("acme", LABEL, "2026-12-14T05:00:00Z")], activity_error=err)
            ok, headline, lines = gather(gh)
            self.assertFalse(ok, err)
            self.assertIn("changes code without complete Spec Kit records", headline)
            self.assertTrue(any("activity API failed" in line for line in lines), err)

    def test_fork_head_is_ignored_without_calling_activity(self):
        gh = FakeGitHub(events=[labeled("acme", LABEL, "2026-12-14T05:00:00Z")],
                        activities=[activity("push", HEAD_SHA, "2026-12-14T03:00:00Z")], head_repo="fork/widgets")
        ok, headline, lines = gather(gh)
        self.assertFalse(ok)
        self.assertEqual(gh.activity_calls, [])
        self.assertTrue(any("another repository" in line for line in lines))

    def test_events_cap_reached_is_ignored(self):
        gh = FakeGitHub(events=[labeled("acme", LABEL, "2026-12-14T05:00:00Z")],
                        activities=[activity("push", HEAD_SHA, "2026-12-14T03:00:00Z")], events_complete=False)
        ok, headline, lines = gather(gh)
        self.assertFalse(ok)
        self.assertTrue(any("events list is longer" in line for line in lines))

    def test_override_by_others_is_ignored_even_after_push(self):
        gh = FakeGitHub(events=[labeled("dev", LABEL, "2026-12-14T05:00:00Z")],
                        activities=[activity("push", HEAD_SHA, "2026-12-14T03:00:00Z")])
        self.assertFail(gather(gh))

    def test_non_owner_label_reports_not_owner_before_push_note(self):
        gh = FakeGitHub(events=[labeled("dev", LABEL, "2026-12-14T05:00:00Z")], activities=[])
        ok, headline, lines = gather(gh)
        self.assertFalse(ok)
        self.assertTrue(any("`dev`, who is not the repository owner" in line for line in lines))
        self.assertFalse(any("cannot be confirmed" in line for line in lines))

    def test_event_head_differs_from_api_head_is_ignored(self):
        gh = FakeGitHub(events=[labeled("acme", LABEL, "2026-12-14T05:00:00Z")],
                        activities=[activity("push", HEAD_SHA, "2026-12-14T03:00:00Z")])
        ok, headline, lines = gather(gh, event_head_sha="0" * 40)
        self.assertFalse(ok)
        self.assertTrue(any("head commit changed after this run started" in line for line in lines))
        self.assertEqual(gh.activity_calls, [])

    def test_missing_event_head_is_ignored(self):
        gh = FakeGitHub(events=[labeled("acme", LABEL, "2026-12-14T05:00:00Z")],
                        activities=[activity("push", HEAD_SHA, "2026-12-14T03:00:00Z")])
        ok, headline, lines = gather(gh, event_head_sha="")
        self.assertFalse(ok)
        self.assertTrue(any("event head `unknown`" in line for line in lines))

    def test_matching_event_head_is_honoured(self):
        gh = FakeGitHub(events=[labeled("acme", LABEL, "2026-12-14T05:00:00Z")],
                        activities=[activity("push", HEAD_SHA, "2026-12-14T03:00:00Z")])
        self.assertPass(gather(gh, event_head_sha=HEAD_SHA))

    def test_deleted_fork_head_repo_is_handled(self):
        gh = FakeGitHub(events=[labeled("acme", LABEL, "2026-12-14T05:00:00Z")],
                        activities=[activity("push", HEAD_SHA, "2026-12-14T03:00:00Z")])
        gh.pr["head"]["repo"] = None
        ok, headline, lines = gather(gh)
        self.assertFalse(ok)
        self.assertEqual(gh.activity_calls, [])
        self.assertTrue(any("another repository" in line for line in lines))
        self.assertFalse(run(dict(gh.pr, labels=[]), files("src/worker.ts"), promotion=("feature/x",))[0])


class WorkflowTests(unittest.TestCase):
    def test_script_is_fetched_from_the_default_branch(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "workflows", "spec-kit-gate.yml")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("DEFAULT_BRANCH: ${{ github.event.repository.default_branch }}", text)
        self.assertIn('-f ref="${DEFAULT_BRANCH}"', text)
        self.assertNotIn("base.ref", text)
        self.assertNotIn("BASE_REF", text)
        self.assertIn("EVENT_HEAD_SHA: ${{ github.event.pull_request.head.sha }}", text)
        self.assertNotIn("actions:", text)

class StubGitHub(gate.GitHub):
    def __init__(self, pages):
        super().__init__("https://api.invalid", "token", REPO)
        self.pages = pages
        self.calls = []

    def get(self, path, allow_404=False):
        self.calls.append(path)
        page = int(path.rsplit("page=", 1)[1])
        return self.pages[page - 1] if page <= len(self.pages) else []


class ApiHelperTests(unittest.TestCase):
    def test_last_labeler_returns_latest_application(self):
        events = [
            labeled("acme", "spec-kit-override", "2026-12-15T09:00:00Z"),
            {"event": "unlabeled", "label": {"name": "spec-kit-override"}, "actor": {"login": "acme"}},
            labeled("dev", "other", "2026-12-15T09:30:00Z"),
            labeled("dev", "spec-kit-override", "2026-12-15T10:00:00Z"),
        ]
        gh = StubGitHub([events])
        self.assertEqual(gh.last_labeler(7, "spec-kit-override"), ("dev", "2026-12-15T10:00:00Z"))
        self.assertIsNone(StubGitHub([[]]).last_labeler(7, "spec-kit-override"))

    def test_last_labeler_reads_every_page(self):
        filler = [{"event": "commented"}] * 100
        gh = StubGitHub([filler, [labeled("acme", "spec-kit-override", "2026-12-15T10:00:00Z")]])
        self.assertEqual(gh.last_labeler(7, "spec-kit-override")[0], "acme")


    def test_branch_activity_asks_for_the_newest_entry_of_the_branch(self):
        class ActivityStub(gate.GitHub):
            def __init__(self):
                super().__init__("https://api.invalid", "token", REPO)
                self.calls = []

            def get(self, path, allow_404=False):
                self.calls.append(path)
                return [activity("push", HEAD_SHA, "2026-12-14T03:00:00Z")]

        gh = ActivityStub()
        self.assertEqual(len(gh.branch_activity(REPO, "fix/a b")), 1)
        self.assertEqual(gh.calls[0], f"/repos/{REPO}/activity?ref=refs%2Fheads%2Ffix%2Fa%20b&per_page=1")

    def test_paged_complete_reports_the_cap(self):
        full = [{"event": "commented"}] * 100
        self.assertEqual(StubGitHub([full] * (gate.MAX_PAGES + 1)).paged_complete("/x")[1], False)
        self.assertEqual(StubGitHub([full, full, [{"event": "x"}]]).paged_complete("/x"), (full + full + [{"event": "x"}], True))

    def test_paging_stops_at_cap(self):
        full = [{"event": "commented"}] * 100
        gh = StubGitHub([full] * (gate.MAX_PAGES + 5))
        self.assertEqual(len(gh.paged("/x")), 100 * gate.MAX_PAGES)
        self.assertEqual(len(gh.calls), gate.MAX_PAGES)


if __name__ == "__main__":
    unittest.main()
