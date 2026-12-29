import base64
import contextlib
import copy
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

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

        def fake_request(url, method="GET", data=None, headers=None, label="Request", diagnostics=False, redactions=()):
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


class AuthenticationDiagnosticTests(unittest.TestCase):
    def test_diagnostic_environment_does_not_require_submission_seller_id(self):
        values = {
            "STORE_APP_ID": "9NBLGHHP9JLQ",
            "AZURE_TENANT_ID": "00000000-0000-0000-0000-000000000001",
            "AZURE_CLIENT_ID": "00000000-0000-0000-0000-000000000002",
            "AZURE_CLIENT_SECRET": "not-a-real-secret",
        }
        with patch.dict(os.environ, values, clear=True):
            self.assertEqual(store.required_environment(require_seller_id=False), values)

    def test_token_claims_are_compared_and_only_selected_claims_are_logged(self):
        env = {
            "AZURE_TENANT_ID": "00000000-0000-0000-0000-000000000001",
            "AZURE_CLIENT_ID": "00000000-0000-0000-0000-000000000002",
        }
        claims = {
            "aud": store.TOKEN_RESOURCE,
            "tid": env["AZURE_TENANT_ID"],
            "appid": env["AZURE_CLIENT_ID"],
            "secretClaim": "must-not-be-logged",
        }
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        token = f"header.{payload}.signature"
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertTrue(store.token_claim_diagnostics(token, env))
        self.assertIn("match: PASS", output.getvalue())
        self.assertNotIn("must-not-be-logged", output.getvalue())
        self.assertNotIn(token, output.getvalue())

        claims["tid"] = "wrong-tenant"
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(store.token_claim_diagnostics(f"header.{payload}.signature", env))

    def test_diagnostic_calls_store_api_only_with_get(self):
        env = {
            "STORE_APP_ID": "9NBLGHHP9JLQ",
            "AZURE_TENANT_ID": "00000000-0000-0000-0000-000000000001",
            "AZURE_CLIENT_ID": "00000000-0000-0000-0000-000000000002",
            "AZURE_CLIENT_SECRET": "not-a-real-secret",
            "PARTNER_CENTER_SELLER_ID": "123",
        }
        calls = []

        def fake_request(url, method="GET", data=None, headers=None, label="Request", diagnostics=False, redactions=()):
            calls.append((url, method))
            if url.startswith("https://login.microsoftonline.com/"):
                return b'{"access_token":"opaque-token"}'
            return json.dumps({"packageIdentityName": store.IDENTITY}).encode()

        token_payload = base64.urlsafe_b64encode(json.dumps({
            "aud": store.TOKEN_RESOURCE,
            "tid": env["AZURE_TENANT_ID"],
            "appid": env["AZURE_CLIENT_ID"],
        }).encode()).decode().rstrip("=")
        token = f"header.{token_payload}.signature"
        with patch.object(store, "request", side_effect=fake_request), \
             patch.object(store, "acquire_access_token", return_value=token) as acquire, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(store.diagnose_authentication(env))
        acquire.assert_called_once_with(env, diagnostics=True)
        self.assertEqual(calls, [(f"{store.API_ROOT}/{env['STORE_APP_ID']}", "GET")])

    def test_http_diagnostic_redacts_error_and_logs_correlation(self):
        body = json.dumps({
            "code": "Unauthorized",
            "message": "Rejected secret-should-hide Bearer eyJabc.eyJdef.eyJghi",
        }).encode()
        error = HTTPError(
            "https://example.invalid", 401, "Unauthorized",
            {"MS-CorrelationId": "corr-123"}, io.BytesIO(body),
        )
        output = io.StringIO()
        with patch.object(store.urllib.request, "urlopen", side_effect=error), \
             contextlib.redirect_stdout(output):
            with self.assertRaisesRegex(store.SubmissionError, "HTTP 401"):
                store.request("https://example.invalid", diagnostics=True, redactions=("secret-should-hide",))
        logged = output.getvalue()
        self.assertIn("HTTP status: 401", logged)
        self.assertIn("MS-CorrelationId: corr-123", logged)
        self.assertIn("Unauthorized", logged)
        self.assertNotIn("secret-should-hide", logged)
        self.assertNotIn("eyJabc", logged)


if __name__ == "__main__":
    unittest.main()
