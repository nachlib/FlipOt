import contextlib
import copy
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts import store_publish as store


MANIFEST = """<?xml version="1.0"?>
<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10">
  <Identity Name="{identity}" Publisher="{publisher}" Version="{version}" ProcessorArchitecture="{arch}" />
  <Properties><DisplayName>FlipOt</DisplayName></Properties>
  <Applications><Application Id="LangOver" Executable="flipot.exe" /></Applications>
</Package>"""


def make_package(directory, arch, version="1.2.3.0", identity=store.IDENTITY):
    with zipfile.ZipFile(Path(directory) / store.PACKAGES[arch], "w") as archive:
        archive.writestr("AppxManifest.xml", MANIFEST.format(
            identity=identity, publisher=store.PUBLISHER, version=version, arch=arch
        ))
        archive.writestr("flipot.exe", b"executable")


def previous_submission():
    return {
        "pricing": {"priceId": "Free"},
        "applicationPackages": [
            {"fileName": "langover-x64.msix", "architecture": "x64", "version": "1.2.1.0", "fileStatus": "Uploaded"},
            {"fileName": "langover-x86.msix", "architecture": "x86", "version": "1.2.1.0", "fileStatus": "Uploaded"},
            {"fileName": "other.appx", "version": "1.0.0.0", "fileStatus": "Uploaded"},
        ],
    }


class PackageValidationTests(unittest.TestCase):
    def test_valid_release_and_future_version(self):
        with tempfile.TemporaryDirectory() as directory:
            for arch in store.PACKAGES:
                make_package(directory, arch, version="1.2.4.0")
            self.assertEqual(len(store.validate_packages(directory, "v1.2.4")), 2)

    def test_missing_package_and_identity_mismatch_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            make_package(directory, "x64")
            with self.assertRaisesRegex(store.SubmissionError, "missing"):
                store.validate_packages(directory, "v1.2.3")
            make_package(directory, "x86", identity="wrong")
            with self.assertRaisesRegex(store.SubmissionError, "unexpected identity"):
                store.validate_packages(directory, "v1.2.3")

    def test_incorrect_architecture_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            make_package(directory, "x64")
            make_package(directory, "x86")
            x64 = Path(directory) / store.PACKAGES["x64"]
            x86 = Path(directory) / store.PACKAGES["x86"]
            x86.write_bytes(x64.read_bytes())
            with self.assertRaisesRegex(store.SubmissionError, "architecture"):
                store.validate_packages(directory, "v1.2.3")

    def test_wrong_version_and_invalid_tag_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            for arch in store.PACKAGES:
                make_package(directory, arch)
            with self.assertRaisesRegex(store.SubmissionError, "unexpected identity"):
                store.validate_packages(directory, "v1.2.4")
            with self.assertRaisesRegex(store.SubmissionError, "Release tag"):
                store.validate_packages(directory, "v1.2.3;bad")


class SubmissionTests(unittest.TestCase):
    def test_missing_secret_fails_without_exposing_values(self):
        env = {
            "STORE_APP_ID": "9NBLGHHP9JLQ",
            "AZURE_TENANT_ID": "00000000-0000-0000-0000-000000000001",
            "AZURE_CLIENT_ID": "00000000-0000-0000-0000-000000000002",
            "AZURE_CLIENT_SECRET": "not-a-real-secret",
        }
        with patch.dict("os.environ", env, clear=True):
            with self.assertRaisesRegex(store.SubmissionError, "PARTNER_CENTER_SELLER_ID") as error:
                store.required_environment()
            self.assertNotIn(env["AZURE_CLIENT_SECRET"], str(error.exception))

    def test_prepares_both_packages_without_removing_other_types(self):
        previous = previous_submission()
        previous["applicationPackages"].append(
            {"fileName": "arm64.msix", "architecture": "arm64", "version": "1.2.1.0", "fileStatus": "Uploaded"}
        )
        submission = store.prepare_submission(previous, "1.2.3.0")
        packages = submission["applicationPackages"]
        self.assertEqual([p["fileStatus"] for p in packages], [
            "PendingDelete", "PendingDelete", "Uploaded", "Uploaded", "PendingUpload", "PendingUpload"
        ])
        self.assertEqual([p["fileName"] for p in packages[-2:]], list(store.PACKAGES.values()))

    def test_rejects_newer_package_unknown_architecture_and_unsafe_pricing(self):
        submission = previous_submission()
        submission["applicationPackages"][0]["version"] = "1.2.3.0"
        with self.assertRaisesRegex(store.SubmissionError, "not lower"):
            store.prepare_submission(submission, "1.2.3.0")
        submission = previous_submission()
        submission["applicationPackages"][0].update(fileName="unknown.msix", architecture=None)
        with self.assertRaisesRegex(store.SubmissionError, "architecture"):
            store.prepare_submission(submission, "1.2.3.0")
        submission = previous_submission()
        submission["pricing"]["priceId"] = ""
        with self.assertRaisesRegex(store.SubmissionError, "pricing"):
            store.prepare_submission(submission, "1.2.3.0")

    def test_submit_uploads_both_before_commit(self):
        env = {
            "STORE_APP_ID": "9NBLGHHP9JLQ",
            "AZURE_TENANT_ID": "00000000-0000-0000-0000-000000000001",
            "AZURE_CLIENT_ID": "00000000-0000-0000-0000-000000000002",
            "AZURE_CLIENT_SECRET": "not-a-real-secret",
            "PARTNER_CENTER_SELLER_ID": "123",
        }
        app = {"packageIdentityName": store.IDENTITY, "lastPublishedApplicationSubmission": {"id": "12"}}
        calls = []

        def fake_json(url, method="GET", data=None, headers=None, label="Request"):
            calls.append(label)
            if label == "Get Store product":
                return app
            if label in ("Get published submission", "Get new submission"):
                return previous_submission()
            if label == "Create submission":
                return {"id": "13"}
            if label == "Update submission":
                self.assertEqual([p["fileStatus"] for p in data["applicationPackages"][-2:]],
                                 ["PendingUpload", "PendingUpload"])
                return {"fileUploadUrl": "https://example.blob.core.windows.net/container/blob?sig=private"}
            if label == "Commit submission":
                return {"status": "CommitStarted"}
            self.fail(label)

        def fake_request(url, method="GET", data=None, headers=None, label="Request"):
            calls.append(label)
            if label == "Entra authentication":
                return b'{"access_token":"not-a-real-token"}'
            if label == "Upload packages":
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    self.assertEqual(set(archive.namelist()), set(store.PACKAGES.values()))
                return b""
            self.fail(label)

        with tempfile.TemporaryDirectory() as directory:
            for arch in store.PACKAGES:
                make_package(directory, arch)
            paths = [Path(directory) / name for name in store.PACKAGES.values()]
            with patch.object(store, "json_request", side_effect=fake_json), \
                 patch.object(store, "request", side_effect=fake_request), \
                 contextlib.redirect_stdout(io.StringIO()):
                store.submit(paths, "v1.2.3", env)
        self.assertLess(calls.index("Upload packages"), calls.index("Commit submission"))

    def test_existing_draft_is_not_modified(self):
        env = {"STORE_APP_ID": "9NBLGHHP9JLQ", "AZURE_TENANT_ID": "tenant",
               "AZURE_CLIENT_ID": "client", "AZURE_CLIENT_SECRET": "secret"}
        app = {"packageIdentityName": store.IDENTITY, "pendingApplicationSubmission": {"id": "12"}}
        with patch.object(store, "request", return_value=b'{"access_token":"token"}'), \
             patch.object(store, "json_request", return_value=copy.deepcopy(app)) as api:
            with self.assertRaisesRegex(store.SubmissionError, "pending"):
                store.submit([], "v1.2.3", env)
            self.assertEqual(api.call_count, 1)

    def test_upload_failure_does_not_commit(self):
        env = {"STORE_APP_ID": "9NBLGHHP9JLQ", "AZURE_TENANT_ID": "tenant",
               "AZURE_CLIENT_ID": "client", "AZURE_CLIENT_SECRET": "secret"}
        responses = [
            {"packageIdentityName": store.IDENTITY, "lastPublishedApplicationSubmission": {"id": "12"}},
            previous_submission(),
            {"id": "13"},
            previous_submission(),
            {"fileUploadUrl": "https://example.blob.core.windows.net/container/blob?sig=private"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            for arch in store.PACKAGES:
                make_package(directory, arch)
            paths = [Path(directory) / name for name in store.PACKAGES.values()]
            with patch.object(store, "json_request", side_effect=responses) as api, \
                 patch.object(store, "request", side_effect=[
                     b'{"access_token":"token"}', store.SubmissionError("Upload failed.")
                 ]), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(store.SubmissionError, "Upload failed"):
                    store.submit(paths, "v1.2.3", env)
                self.assertEqual(api.call_count, 5)


if __name__ == "__main__":
    unittest.main()
