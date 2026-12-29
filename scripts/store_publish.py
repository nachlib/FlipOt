#!/usr/bin/env python3
"""Validate release MSIX files and submit them through the Store submission API."""

import argparse
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

IDENTITY = "13821NACH.LIB.LangOver"
PUBLISHER = "CN=E0FE7F43-A463-4752-AD2C-1D5202A42ED5"
NAMESPACE = {"appx": "http://schemas.microsoft.com/appx/manifest/foundation/windows10"}
API_ROOT = "https://manage.devcenter.microsoft.com/v1.0/my/applications"
PACKAGES = {"x64": "flipot-x64.msix", "x86": "flipot-x86.msix"}


class SubmissionError(Exception):
    pass


def version_from_tag(tag):
    match = re.fullmatch(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", tag)
    if not match or any(int(part) > 65535 for part in match.groups()) or match.group(1) == "0":
        raise SubmissionError("Release tag must be vMAJOR.MINOR.PATCH with a valid MSIX version.")
    return ".".join((*match.groups(), "0"))


def validate_packages(package_dir, tag):
    version = version_from_tag(tag)
    paths = []
    for architecture, filename in PACKAGES.items():
        path = Path(package_dir) / filename
        if not path.is_file():
            raise SubmissionError(f"Required package is missing: {filename}.")
        try:
            with zipfile.ZipFile(path) as package:
                if package.testzip() is not None:
                    raise SubmissionError(f"{filename} contains a corrupt ZIP entry.")
                manifest = ET.fromstring(package.read("AppxManifest.xml"))
                identity = manifest.find("appx:Identity", NAMESPACE)
                expected = {
                    "Name": IDENTITY,
                    "Publisher": PUBLISHER,
                    "Version": version,
                    "ProcessorArchitecture": architecture,
                }
                if identity is None or any(identity.get(key) != value for key, value in expected.items()):
                    raise SubmissionError(f"{filename} has an unexpected identity, publisher, version, or architecture.")
                display = manifest.find("appx:Properties/appx:DisplayName", NAMESPACE)
                app = manifest.find("appx:Applications/appx:Application", NAMESPACE)
                if display is None or display.text != "FlipOt" or app is None or app.get("Executable") != "flipot.exe":
                    raise SubmissionError(f"{filename} has an unexpected display name or executable.")
                package.getinfo("flipot.exe")
        except (OSError, zipfile.BadZipFile, KeyError, ET.ParseError) as exc:
            raise SubmissionError(f"Cannot read a valid manifest and executable from {filename}.") from exc
        paths.append(path)
    print(f"Validated x64 and x86 packages for version {version}.")
    return paths


def required_environment():
    names = ("STORE_APP_ID", "AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET", "PARTNER_CENTER_SELLER_ID")
    values = {}
    for name in names:
        value = os.environ.get(name, "").strip()
        if not value:
            raise SubmissionError(f"Required input or secret {name} is missing.")
        values[name] = value
    if not re.fullmatch(r"[A-Za-z0-9]{12}", values["STORE_APP_ID"]):
        raise SubmissionError("The Store Product ID must be 12 alphanumeric characters.")
    for name in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID"):
        try:
            uuid.UUID(values[name])
        except ValueError as exc:
            raise SubmissionError(f"{name} must be a GUID.") from exc
    if not re.fullmatch(r"\d+", values["PARTNER_CENTER_SELLER_ID"]):
        raise SubmissionError("PARTNER_CENTER_SELLER_ID must contain only digits.")
    return values


def request(url, method="GET", data=None, headers=None, label="Request"):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        raise SubmissionError(f"{label} failed with HTTP {exc.code}.") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise SubmissionError(f"{label} failed due to a network error.") from exc


def json_request(url, method="GET", data=None, headers=None, label="Request"):
    if data is not None:
        data = json.dumps(data).encode("utf-8")
        headers = {**(headers or {}), "Content-Type": "application/json"}
    raw = request(url, method, data, headers, label)
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise SubmissionError(f"{label} returned invalid JSON.") from exc
    if not isinstance(result, dict):
        raise SubmissionError(f"{label} returned an unexpected response.")
    return result


def prepare_submission(submission, version):
    pricing = submission.get("pricing")
    price = pricing.get("priceId") if isinstance(pricing, dict) else None
    if not isinstance(price, str) or not re.fullmatch(r"Free|NotAvailable|Tier\d+", price, re.IGNORECASE):
        raise SubmissionError("Existing pricing cannot be safely preserved; inspect the submission in Partner Center.")
    packages = submission.get("applicationPackages")
    if not isinstance(packages, list):
        raise SubmissionError("Store submission has no application package list.")
    expected_version = tuple(map(int, version.split(".")))
    for package in packages:
        if not isinstance(package, dict):
            raise SubmissionError("Store returned an invalid application package.")
        filename = package.get("fileName", "")
        if not isinstance(filename, str):
            raise SubmissionError("Store returned a package with an invalid filename.")
        if not filename.lower().endswith(".msix"):
            continue
        architecture = str(package.get("architecture") or "").lower()
        if architecture in ("arm", "arm64", "neutral"):
            continue
        if architecture not in PACKAGES:
            matches = [arch for arch in PACKAGES if filename.lower().endswith(f"-{arch}.msix")]
            if len(matches) != 1:
                raise SubmissionError("Cannot safely identify an existing MSIX package architecture.")
            architecture = matches[0]
        old_version = package.get("version")
        if not isinstance(old_version, str) or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", old_version):
            raise SubmissionError(f"Existing {architecture} package has no valid version.")
        if tuple(map(int, old_version.split("."))) >= expected_version:
            raise SubmissionError(f"Existing {architecture} package version is not lower than {version}.")
        package["fileStatus"] = "PendingDelete"
    for filename in PACKAGES.values():
        packages.append({
            "fileName": filename,
            "fileStatus": "PendingUpload",
            "minimumDirectXVersion": "None",
            "minimumSystemRam": "None",
        })
    return submission


def submit(paths, tag, env):
    form = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": env["AZURE_CLIENT_ID"],
        "client_secret": env["AZURE_CLIENT_SECRET"],
        "resource": "https://manage.devcenter.microsoft.com",
    }).encode("utf-8")
    auth = request(
        f"https://login.microsoftonline.com/{env['AZURE_TENANT_ID']}/oauth2/token",
        "POST", form, {"Content-Type": "application/x-www-form-urlencoded"}, "Entra authentication",
    )
    try:
        token = json.loads(auth)["access_token"]
    except (ValueError, KeyError, TypeError) as exc:
        raise SubmissionError("Entra authentication did not return an access token.") from exc
    if not isinstance(token, str) or not token:
        raise SubmissionError("Entra authentication did not return an access token.")
    headers = {"Authorization": f"Bearer {token}"}
    app_url = f"{API_ROOT}/{env['STORE_APP_ID']}"
    app = json_request(app_url, headers=headers, label="Get Store product")
    if app.get("packageIdentityName") != IDENTITY:
        raise SubmissionError("Store product package identity does not match the release.")
    if app.get("pendingApplicationSubmission"):
        raise SubmissionError("An existing submission is pending; it will not be modified or deleted.")
    last = app.get("lastPublishedApplicationSubmission")
    if not isinstance(last, dict) or not re.fullmatch(r"\d+", str(last.get("id", ""))):
        raise SubmissionError("No previous published submission was found.")
    published_url = f"{app_url}/submissions/{last['id']}"
    prepare_submission(json_request(published_url, headers=headers, label="Get published submission"), version_from_tag(tag))
    created = json_request(f"{app_url}/submissions", "POST", headers=headers, label="Create submission")
    submission_id = str(created.get("id", ""))
    if not re.fullmatch(r"\d+", submission_id):
        raise SubmissionError("Store did not return a valid submission ID; check Partner Center for a draft.")
    print(f"Created Store submission {submission_id}. A failure may leave this draft in Partner Center.")
    submission_url = f"{app_url}/submissions/{submission_id}"
    submission = json_request(submission_url, headers=headers, label="Get new submission")
    submission = prepare_submission(submission, version_from_tag(tag))
    updated = json_request(submission_url, "PUT", submission, headers, "Update submission")
    upload_url = updated.get("fileUploadUrl")
    if not isinstance(upload_url, str):
        raise SubmissionError("Store did not return an upload URL.")
    parsed = urllib.parse.urlsplit(upload_url)
    if parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith(".blob.core.windows.net"):
        raise SubmissionError("Store returned an unexpected upload host.")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path in paths:
            bundle.write(path, path.name)
    request(upload_url.replace("+", "%2B"), "PUT", archive.getvalue(), {
        "x-ms-blob-type": "BlockBlob",
        "x-ms-version": "2020-10-02",
        "Content-Type": "application/zip",
    }, "Upload packages")
    result = json_request(f"{submission_url}/commit", "POST", headers=headers, label="Commit submission")
    if result.get("status") not in ("CommitStarted", "PendingPublication", "Publishing", "Published"):
        raise SubmissionError("Store did not confirm the submission commit; check Partner Center.")
    print(f"Submission {submission_id} committed with status {result['status']}; certification is not yet verified.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("validate", "submit"))
    parser.add_argument("--release-tag", required=True)
    parser.add_argument("--package-dir", required=True)
    args = parser.parse_args()
    try:
        paths = validate_packages(args.package_dir, args.release_tag)
        if args.action == "submit":
            submit(paths, args.release_tag, required_environment())
    except SubmissionError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
