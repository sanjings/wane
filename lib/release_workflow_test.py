#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线自测：lib/release_workflow.py 与手动发布工作流结构。

不访问网络、不调用 GitHub API、不创建真实 Release 或标签。
"""

import copy
import hashlib
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import release_workflow as rw


MAIN_SHA = "0123456789abcdef0123456789abcdef01234567"
FEATURE_SHA = "fedcba9876543210fedcba9876543210fedcba98"
TAG = "v0.4.3"
ZIP_NAME = "Wane-0.4.3-macos.zip"
SHA_NAME = ZIP_NAME + ".sha256"
DIGEST = "a" * 64


def make_check_run(name, sha=MAIN_SHA, status="completed", conclusion="success",
                   run_id=1, started_at="2026-01-01T00:00:00Z",
                   app_slug="github-actions", **extra):
    run = {
        "name": name,
        "head_sha": sha,
        "status": status,
        "conclusion": conclusion,
        "id": run_id,
        "started_at": started_at,
        "app": {"slug": app_slug},
    }
    run.update(extra)
    return run


def checks_payload(*runs):
    return [{"total_count": len(runs), "check_runs": list(runs)}]


def good_checks(sha=MAIN_SHA):
    return checks_payload(
        make_check_run(rw.REQUIRED_CI_CHECKS[0], sha=sha, run_id=10),
        make_check_run(rw.REQUIRED_CI_CHECKS[1], sha=sha, run_id=11),
    )


def good_plist(version="0.4.3", bundle=None):
    return {
        "CFBundleShortVersionString": version,
        "CFBundleVersion": version if bundle is None else bundle,
    }


def make_release(tag=TAG, sha=MAIN_SHA, draft=True, prerelease=False,
                 release_id=123, zip_id=101, sha_id=102):
    return {
        "id": release_id,
        "tag_name": tag,
        "target_commitish": sha,
        "draft": draft,
        "prerelease": prerelease,
        "assets": [
            {"id": zip_id, "name": rw.tag_details(tag)["zip_name"],
             "state": "uploaded", "size": 256},
            {"id": sha_id, "name": rw.tag_details(tag)["sha_name"],
             "state": "uploaded", "size": 96},
        ],
    }


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", repo] + list(args),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )


def make_git_repo(root, version="0.4.3"):
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    git(root, "symbolic-ref", "HEAD", "refs/heads/main")
    git(root, "config", "user.name", "sanjings")
    git(root, "config", "user.email", "sanjings@qq.com")
    os.makedirs(os.path.join(root, "native"))
    plist_path = os.path.join(root, "native", "Info.plist")
    with open(plist_path, "wb") as handle:
        plistlib.dump(good_plist(version), handle)
    git(root, "add", "native/Info.plist")
    git(root, "commit", "-q", "-m", "main")
    main_sha = git(root, "rev-parse", "HEAD").stdout.strip()
    git(root, "checkout", "-q", "-b", "feature")
    with open(os.path.join(root, "feature.txt"), "w", encoding="utf-8") as handle:
        handle.write("feature\n")
    git(root, "add", "feature.txt")
    git(root, "commit", "-q", "-m", "feature")
    feature_sha = git(root, "rev-parse", "HEAD").stdout.strip()
    git(root, "checkout", "-q", "main")
    return main_sha, feature_sha, plist_path


def write_candidate_dir(directory, tag=TAG, zip_bytes=None,
                        sha_text=None, extra_file=None,
                        wrong_root=False):
    os.makedirs(directory, exist_ok=True)
    details = rw.tag_details(tag)
    zip_path = os.path.join(directory, details["zip_name"])
    if zip_bytes is None:
        import io
        buffer = io.BytesIO()
        root_name = "Wane-%s-macos" % ("9.9.9" if wrong_root else tag[1:])
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(root_name + "/Wane.app/Contents/MacOS/wane", b"binary")
            archive.writestr(root_name + "/quota.1m.sh", b"#!/bin/sh\n")
        zip_bytes = buffer.getvalue()
    with open(zip_path, "wb") as handle:
        handle.write(zip_bytes)
    digest = hashlib.sha256(zip_bytes).hexdigest()
    if sha_text is None:
        sha_text = "%s  %s\n" % (digest, details["zip_name"])
    with open(os.path.join(directory, details["sha_name"]), "w",
              encoding="utf-8") as handle:
        handle.write(sha_text)
    if extra_file:
        with open(os.path.join(directory, extra_file), "w",
                  encoding="utf-8") as handle:
            handle.write("extra\n")
    return digest


class BuildValidationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name
        self.main_sha, self.feature_sha, self.plist_path = make_git_repo(self.repo)

    def tearDown(self):
        self.tmp.cleanup()

    def validate(self, **overrides):
        params = {
            "tag": TAG,
            "commit_sha": self.main_sha,
            "plist": good_plist(),
            "checks_payload": good_checks(self.main_sha),
            "refs_payload": [],
            "releases_payload": [],
            "repo": self.repo,
            "main_ref": "HEAD",
            "dispatch_ref": "refs/heads/main",
        }
        params.update(overrides)
        return rw.validate_build_request(
            params["tag"], params["commit_sha"], params["plist"],
            params["checks_payload"], params["refs_payload"],
            params["releases_payload"], params["repo"], params["main_ref"],
            params["dispatch_ref"],
        )

    def assert_rejected(self, **overrides):
        with self.assertRaises(rw.ReleaseError):
            self.validate(**overrides)

    def test_valid_build_request(self):
        result = self.validate()
        self.assertEqual(result["tag"], TAG)
        self.assertEqual(result["commit_sha"], self.main_sha)
        self.assertEqual(result["version"], "0.4.3")
        self.assertFalse(result["prerelease"])
        self.assertEqual(result["zip_name"], ZIP_NAME)

    def test_valid_prerelease_build_request(self):
        result = self.validate(tag="v0.4.3-rc.1")
        self.assertTrue(result["prerelease"])
        self.assertEqual(result["zip_name"], "Wane-0.4.3-rc.1-macos.zip")

    def test_rejects_non_main_commit(self):
        self.assert_rejected(commit_sha=self.feature_sha)

    def test_rejects_unknown_commit(self):
        self.assert_rejected(commit_sha="f" * 40)

    def test_rejects_malformed_sha(self):
        for bad in (self.main_sha[:12], self.main_sha.upper(), "z" * 40,
                    " " + self.main_sha, self.main_sha[:39]):
            with self.subTest(bad=bad):
                self.assert_rejected(commit_sha=bad)

    def test_rejects_malformed_tag(self):
        for bad in ("0.4.3", "v1.2", "v01.2.3", "v1.2.3-", "v1.2.3/..",
                    "v1.2.3 ", "latest", "v1.2.3+build", ""):
            with self.subTest(bad=bad):
                self.assert_rejected(tag=bad)

    def test_rejects_non_main_dispatch_ref(self):
        for ref in ("refs/heads/feature", "refs/tags/v0.4.3",
                    "refs/pull/1/merge", ""):
            with self.subTest(ref=ref):
                self.assert_rejected(dispatch_ref=ref)

    def test_rejects_version_metadata_mismatch(self):
        self.assert_rejected(plist=good_plist("0.4.4"))
        self.assert_rejected(plist=good_plist("0.4.3", bundle="0.4.2"))
        self.assert_rejected(plist={})
        self.assert_rejected(plist={"CFBundleShortVersionString": 1,
                                    "CFBundleVersion": 1})

    def check(self, name, **kwargs):
        kwargs.setdefault("sha", self.main_sha)
        return make_check_run(name, **kwargs)

    def test_rejects_missing_or_failed_ci(self):
        only_one = checks_payload(
            self.check(rw.REQUIRED_CI_CHECKS[0], run_id=10),
        )
        self.assert_rejected(checks_payload=only_one)
        failed = checks_payload(
            self.check(rw.REQUIRED_CI_CHECKS[0], run_id=10),
            self.check(rw.REQUIRED_CI_CHECKS[1], run_id=11,
                       conclusion="failure"),
        )
        self.assert_rejected(checks_payload=failed)
        pending = checks_payload(
            self.check(rw.REQUIRED_CI_CHECKS[0], run_id=10),
            self.check(rw.REQUIRED_CI_CHECKS[1], run_id=11,
                       status="in_progress", conclusion=None),
        )
        self.assert_rejected(checks_payload=pending)
        wrong_sha = checks_payload(
            self.check(rw.REQUIRED_CI_CHECKS[0], run_id=10),
            self.check(rw.REQUIRED_CI_CHECKS[1], run_id=11,
                       sha=self.feature_sha),
        )
        self.assert_rejected(checks_payload=wrong_sha)
        foreign_app = checks_payload(
            self.check(rw.REQUIRED_CI_CHECKS[0], run_id=10),
            self.check(rw.REQUIRED_CI_CHECKS[1], run_id=11,
                       app_slug="other-check"),
        )
        self.assert_rejected(checks_payload=foreign_app)
        self.assert_rejected(checks_payload=[])

    def test_latest_ci_rerun_result_wins(self):
        success_then_fail = checks_payload(
            self.check(rw.REQUIRED_CI_CHECKS[0], run_id=10,
                       started_at="2026-01-01T00:00:00Z"),
            self.check(rw.REQUIRED_CI_CHECKS[0], run_id=12,
                       started_at="2026-01-01T01:00:00Z",
                       conclusion="cancelled"),
            self.check(rw.REQUIRED_CI_CHECKS[1], run_id=11),
        )
        self.assert_rejected(checks_payload=success_then_fail)
        fail_then_success = checks_payload(
            self.check(rw.REQUIRED_CI_CHECKS[0], run_id=10,
                       started_at="2026-01-01T00:00:00Z",
                       conclusion="failure"),
            self.check(rw.REQUIRED_CI_CHECKS[0], run_id=12,
                       started_at="2026-01-01T01:00:00Z"),
            self.check(rw.REQUIRED_CI_CHECKS[1], run_id=11),
        )
        self.assertTrue(self.validate(checks_payload=fail_then_success)["ok"])

    def test_rejects_existing_tag_and_release(self):
        tag_ref = [{"ref": "refs/tags/" + TAG,
                    "object": {"type": "commit", "sha": self.main_sha}}]
        self.assert_rejected(refs_payload=tag_ref)
        self.assert_rejected(releases_payload=[make_release()])
        self.assert_rejected(releases_payload=[make_release(draft=False)])

    def test_allows_unrelated_similar_tag_and_release(self):
        refs = [{"ref": "refs/tags/v0.4.30",
                 "object": {"type": "commit", "sha": self.main_sha}}]
        releases = [make_release(tag="v0.4.2")]
        self.assertTrue(
            self.validate(refs_payload=refs, releases_payload=releases)["ok"]
        )


class AssetsAndNotesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_valid_assets_and_notes(self):
        directory = os.path.join(self.root, "dist")
        digest = write_candidate_dir(directory)
        result = rw.verify_dist_assets(TAG, directory, digest)
        self.assertEqual(result["digest"], digest)
        notes = rw.build_notes(TAG, MAIN_SHA, digest)
        self.assertIn(MAIN_SHA, notes)
        self.assertIn(digest, notes)
        self.assertIn(ZIP_NAME, notes)

    def test_rejects_bad_assets(self):
        directory = os.path.join(self.root, "bad-sha")
        write_candidate_dir(directory, sha_text="%s  %s\n" % ("0" * 64, ZIP_NAME))
        with self.assertRaises(rw.ReleaseError):
            rw.verify_dist_assets(TAG, directory)

        directory = os.path.join(self.root, "wrong-sha-name")
        write_candidate_dir(directory,
                            sha_text="%s  other.zip\n" % ("0" * 64))
        with self.assertRaises(rw.ReleaseError):
            rw.verify_dist_assets(TAG, directory)

        directory = os.path.join(self.root, "missing")
        write_candidate_dir(directory)
        os.remove(os.path.join(directory, SHA_NAME))
        with self.assertRaises(rw.ReleaseError):
            rw.verify_dist_assets(TAG, directory)

        directory = os.path.join(self.root, "extra")
        write_candidate_dir(directory, extra_file="notes.txt")
        with self.assertRaises(rw.ReleaseError):
            rw.verify_dist_assets(TAG, directory)

        directory = os.path.join(self.root, "bad-zip")
        write_candidate_dir(directory, zip_bytes=b"not a zip")
        with self.assertRaises(rw.ReleaseError):
            rw.verify_dist_assets(TAG, directory)

        directory = os.path.join(self.root, "wrong-root")
        write_candidate_dir(directory, wrong_root=True)
        with self.assertRaises(rw.ReleaseError):
            rw.verify_dist_assets(TAG, directory)

        directory = os.path.join(self.root, "good")
        digest = write_candidate_dir(directory)
        with self.assertRaises(rw.ReleaseError):
            rw.verify_dist_assets(TAG, directory, "0" * 64)
        self.assertEqual(rw.verify_dist_assets(TAG, directory, digest)["digest"],
                         digest)

    def test_rejects_bad_inputs(self):
        for bad in (MAIN_SHA[:12], MAIN_SHA.upper(), "z" * 40):
            with self.subTest(bad=bad):
                with self.assertRaises(rw.ReleaseError):
                    rw.build_notes(TAG, bad, DIGEST)
        for bad in (DIGEST[:63], DIGEST.upper(), "x" * 64):
            with self.subTest(bad=bad):
                with self.assertRaises(rw.ReleaseError):
                    rw.build_notes(TAG, MAIN_SHA, bad)


class PublishValidationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name
        self.main_sha, self.feature_sha, _ = make_git_repo(self.repo)

    def tearDown(self):
        self.tmp.cleanup()

    def release(self, **overrides):
        overrides.setdefault("sha", self.main_sha)
        return make_release(**overrides)

    def validate(self, **overrides):
        params = {
            "tag": TAG,
            "commit_sha": self.main_sha,
            "approved_sha256": DIGEST,
            "releases_payload": [self.release()],
            "refs_payload": [],
            "repo": self.repo,
            "main_ref": "HEAD",
            "dispatch_ref": "refs/heads/main",
        }
        params.update(overrides)
        return rw.validate_publish_request(
            params["tag"], params["commit_sha"], params["approved_sha256"],
            params["releases_payload"], params["refs_payload"],
            params["repo"], params["main_ref"], params["dispatch_ref"],
        )

    def assert_rejected(self, **overrides):
        with self.assertRaises(rw.ReleaseError):
            self.validate(**overrides)

    def test_valid_publish_request(self):
        decision = self.validate()
        self.assertEqual(decision["action"], "promote")
        self.assertEqual(decision["tag"], TAG)
        self.assertEqual(decision["commit_sha"], self.main_sha)
        self.assertEqual(decision["approved_sha256"], DIGEST)
        self.assertEqual(decision["release_id"], 123)
        self.assertEqual(decision["assets"], {ZIP_NAME: 101, SHA_NAME: 102})

    def test_valid_with_tag_pointing_to_approved_commit(self):
        refs = [{"ref": "refs/tags/" + TAG,
                 "object": {"type": "commit", "sha": self.main_sha}}]
        self.assertEqual(self.validate(refs_payload=refs)["release_id"], 123)

    def test_rejects_missing_or_published_or_duplicate_release(self):
        self.assert_rejected(releases_payload=[])
        self.assert_rejected(releases_payload=[self.release(draft=False)])
        self.assert_rejected(releases_payload=[self.release(draft=True),
                                               self.release(draft=True, release_id=124)])
        self.assert_rejected(releases_payload=[self.release(tag="v0.4.4")])

    def test_rejects_commit_and_digest_mismatch(self):
        self.assert_rejected(commit_sha=self.feature_sha)
        self.assert_rejected(approved_sha256=DIGEST.upper())
        self.assert_rejected(approved_sha256=DIGEST[:63])
        self.assert_rejected(dispatch_ref="refs/heads/feature")
        release = self.release()
        release["target_commitish"] = "b" * 40
        self.assert_rejected(releases_payload=[release])
        release["target_commitish"] = "main"
        self.assert_rejected(releases_payload=[release])

    def test_rejects_prerelease_flag_mismatch(self):
        release = self.release(prerelease=True)
        self.assert_rejected(releases_payload=[release])
        rc_tag = "v0.4.3-rc.1"
        rc_release = self.release(tag=rc_tag, prerelease=False)
        self.assert_rejected(tag=rc_tag, releases_payload=[rc_release])
        good_rc = self.release(tag=rc_tag, prerelease=True)
        decision = self.validate(tag=rc_tag, releases_payload=[good_rc])
        self.assertTrue(decision["prerelease"])

    def test_rejects_asset_problems(self):
        release = self.release()
        release["assets"] = release["assets"][:1]
        self.assert_rejected(releases_payload=[release])

        release = self.release()
        release["assets"].append({"id": 103, "name": "extra.bin",
                                  "state": "uploaded", "size": 1})
        self.assert_rejected(releases_payload=[release])

        release = self.release()
        release["assets"][0]["state"] = "starter"
        self.assert_rejected(releases_payload=[release])

        release = self.release()
        release["assets"][0]["id"] = 0
        self.assert_rejected(releases_payload=[release])

        release = self.release()
        release["assets"][0]["size"] = 0
        self.assert_rejected(releases_payload=[release])

        release = self.release()
        release["assets"].append(copy.deepcopy(release["assets"][0]))
        self.assert_rejected(releases_payload=[release])

        release = self.release()
        release["assets"] = "nope"
        self.assert_rejected(releases_payload=[release])

        release = self.release()
        release["id"] = 0
        self.assert_rejected(releases_payload=[release])

    def test_rejects_wrong_tag_ownership(self):
        wrong = [{"ref": "refs/tags/" + TAG,
                  "object": {"type": "commit", "sha": "b" * 40}}]
        self.assert_rejected(refs_payload=wrong)
        annotated = [{"ref": "refs/tags/" + TAG,
                      "object": {"type": "tag", "sha": "c" * 40}}]
        self.assert_rejected(refs_payload=annotated)
        malformed = [{"ref": "refs/tags/" + TAG, "object": "nope"}]
        self.assert_rejected(refs_payload=malformed)

    def test_compare_and_verify_published(self):
        decision = self.validate()
        rw.compare_decisions(decision, copy.deepcopy(decision))
        for key, value in (
            ("release_id", 999),
            ("commit_sha", self.feature_sha),
            ("approved_sha256", "0" * 64),
            ("assets", {ZIP_NAME: 999, SHA_NAME: 102}),
        ):
            changed = copy.deepcopy(decision)
            changed[key] = value
            with self.subTest(key=key):
                with self.assertRaises(rw.ReleaseError):
                    rw.compare_decisions(decision, changed)

        response = {
            "id": decision["release_id"],
            "draft": False,
            "tag_name": decision["tag"],
            "target_commitish": decision["commit_sha"],
            "prerelease": decision["prerelease"],
            "assets": [
                {"id": 101, "name": ZIP_NAME},
                {"id": 102, "name": SHA_NAME},
            ],
        }
        rw.verify_published_response(decision, response)
        for key, value in (
            ("draft", True),
            ("id", 124),
            ("tag_name", "v0.4.4"),
            ("target_commitish", self.feature_sha),
            ("prerelease", True),
            ("assets", [{"id": 999, "name": ZIP_NAME}]),
        ):
            changed = copy.deepcopy(response)
            changed[key] = value
            with self.subTest(key=key):
                with self.assertRaises(rw.ReleaseError):
                    rw.verify_published_response(decision, changed)


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name
        self.main_sha, self.feature_sha, self.plist_path = make_git_repo(self.repo)
        self.script = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "release_workflow.py"
        )

    def tearDown(self):
        self.tmp.cleanup()

    def write_json(self, name, payload):
        path = os.path.join(self.repo, name)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        return path

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, self.script] + list(args),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )

    def read_text(self, path):
        with open(path, encoding="utf-8") as handle:
            return handle.read()

    def read_json(self, path):
        return json.loads(self.read_text(path))

    def test_build_inputs_cli(self):
        output = os.path.join(self.repo, "gh-output")
        result = self.run_cli(
            "build-inputs", "--tag", TAG, "--commit-sha", self.main_sha,
            "--github-output", output,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        content = self.read_text(output)
        self.assertIn("tag=%s\n" % TAG, content)
        self.assertIn("sha=%s\n" % self.main_sha, content)
        bad = self.run_cli("build-inputs", "--tag", "bad", "--commit-sha",
                           self.main_sha)
        self.assertEqual(bad.returncode, 1)

    def test_validate_build_cli(self):
        checks = self.write_json("checks.json", good_checks(self.main_sha))
        refs = self.write_json("refs.json", [])
        releases = self.write_json("releases.json", [])
        output = os.path.join(self.repo, "out.json")
        gh_output = os.path.join(self.repo, "gh-output")
        result = self.run_cli(
            "validate-build",
            "--tag", TAG,
            "--commit-sha", self.main_sha,
            "--plist", self.plist_path,
            "--checks-json", checks,
            "--refs-json", refs,
            "--releases-json", releases,
            "--repo", self.repo,
            "--main-ref", "HEAD",
            "--dispatch-ref", "refs/heads/main",
            "--output", output,
            "--github-output", gh_output,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        decision = self.read_json(output)
        self.assertTrue(decision["ok"])
        self.assertIn("prerelease=false\n", self.read_text(gh_output))
        bad = self.run_cli(
            "validate-build",
            "--tag", TAG,
            "--commit-sha", self.feature_sha,
            "--plist", self.plist_path,
            "--checks-json", checks,
            "--refs-json", refs,
            "--releases-json", releases,
            "--repo", self.repo,
            "--main-ref", "HEAD",
            "--dispatch-ref", "refs/heads/main",
        )
        self.assertEqual(bad.returncode, 1)
        self.assertIn("main", bad.stderr)

    def test_validate_publish_and_verify_assets_cli(self):
        releases = self.write_json(
            "releases.json", [make_release(sha=self.main_sha)]
        )
        refs = self.write_json("refs.json", [])
        output = os.path.join(self.repo, "decision.json")
        gh_output = os.path.join(self.repo, "gh-output")
        result = self.run_cli(
            "validate-publish",
            "--tag", TAG,
            "--commit-sha", self.main_sha,
            "--sha256", DIGEST,
            "--releases-json", releases,
            "--refs-json", refs,
            "--repo", self.repo,
            "--main-ref", "HEAD",
            "--dispatch-ref", "refs/heads/main",
            "--output", output,
            "--github-output", gh_output,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        decision = self.read_json(output)
        self.assertEqual(decision["release_id"], 123)
        gh_text = self.read_text(gh_output)
        self.assertIn("zip_asset_id=101\n", gh_text)
        self.assertIn("sha_asset_id=102\n", gh_text)

        directory = os.path.join(self.repo, "candidate")
        digest = write_candidate_dir(directory)
        verified = self.run_cli(
            "verify-assets", "--tag", TAG, "--dir", directory,
            "--approved-sha256", digest,
        )
        self.assertEqual(verified.returncode, 0, verified.stderr)
        mismatch = self.run_cli(
            "verify-assets", "--tag", TAG, "--dir", directory,
            "--approved-sha256", "0" * 64,
        )
        self.assertEqual(mismatch.returncode, 1)

        changed = copy.deepcopy(decision)
        changed["release_id"] = 999
        changed_path = self.write_json("changed.json", changed)
        compared = self.run_cli(
            "compare-decisions", "--expected", output, "--current", changed_path
        )
        self.assertEqual(compared.returncode, 1)


class WorkflowStructureTest(unittest.TestCase):
    def setUp(self):
        self.root = os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))
        )

    def read(self, relative):
        with open(os.path.join(self.root, relative), "r",
                  encoding="utf-8") as handle:
            return handle.read()

    def test_release_build_workflow_structure(self):
        text = self.read(".github/workflows/release.yml")
        self.assertIn("workflow_dispatch:", text)
        self.assertIsNone(re.search(r"^\s*push:\s*$", text, re.M))
        self.assertIsNone(re.search(r"^\s*tags:\s*$", text, re.M))
        self.assertIn("permissions: {}", text)
        self.assertIn("checks: read", text)
        self.assertIn("contents: write", text)
        self.assertIn("group: release-${{ inputs.tag }}", text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("validate-build", text)
        self.assertIn("check-build-collisions", text)
        self.assertIn("build-notes", text)
        self.assertIn("native/package.sh", text)
        self.assertIn("--draft", text)
        self.assertIn("--target", text)
        self.assertNotIn("--clobber", text)
        self.assertNotIn("release upload", text)
        self.assertIsNone(re.search(r"git\s+(push|tag)\b", text))

    def test_release_publish_workflow_structure(self):
        text = self.read(".github/workflows/release-publish.yml")
        self.assertIn("workflow_dispatch:", text)
        self.assertIsNone(re.search(r"^\s*push:\s*$", text, re.M))
        self.assertIn("permissions: {}", text)
        self.assertIn("environment: release", text)
        self.assertIn("contents: write", text)
        self.assertNotIn("checks: read", text)
        self.assertIn("group: release-${{ inputs.tag }}", text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("validate-publish", text)
        self.assertIn("verify-assets", text)
        self.assertIn("compare-decisions", text)
        self.assertIn("verify-published", text)
        self.assertIn("-X PATCH", text)
        self.assertIn("draft=false", text)
        self.assertNotIn("package.sh", text)
        self.assertNotIn("build.sh", text)
        self.assertNotIn("swiftc", text)
        self.assertNotIn("--clobber", text)
        self.assertNotIn("release upload", text)
        self.assertIsNone(re.search(r"git\s+(push|tag)\b", text))

    def test_ci_workflow_excludes_tag_push_and_runs_tests(self):
        text = self.read(".github/workflows/ci.yml")
        self.assertIn('  push:\n    branches:\n      - main', text)
        self.assertIn("lib/release_workflow_test.py", text)

    def test_workflows_parse_when_pyyaml_available(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML 不可用，已由文本结构断言覆盖")
        for name in ("ci.yml", "release.yml", "release-publish.yml"):
            with self.subTest(name=name):
                document = yaml.safe_load(self.read(".github/workflows/" + name))
                self.assertIsInstance(document, dict)


if __name__ == "__main__":
    unittest.main(verbosity=2)
