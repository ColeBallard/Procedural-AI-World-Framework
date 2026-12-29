"""Build and release the checked-out commit on Heroku without using git push."""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

APP = os.environ.get("HEROKU_APP", "procedural-game-narrative-gen")
BASE = f"https://api.heroku.com/apps/{APP}"


def request(method, url, token, data=None, extra=None):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.heroku+json; version=3"
        if "api.heroku.com" in url else "application/vnd.github+json",
        "User-Agent": "procedural-ai-world-framework-deploy",
    }
    if extra:
        headers.update(extra)
    body = None
    if data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode()
    attempts = 4 if method == "GET" else 1
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if attempt + 1 < attempts and (e.code == 429 or e.code >= 500):
                time.sleep(5 * (attempt + 1))
                continue
            message = ""
            try:
                message = json.loads(e.read().decode()).get("message", "")
            except Exception:
                pass
            raise RuntimeError(f"{method} {url} failed with HTTP {e.code}: {message}") from None
        except (urllib.error.URLError, TimeoutError):
            if attempt + 1 < attempts:
                time.sleep(5 * (attempt + 1))
                continue
            raise RuntimeError(f"{method} {url} failed: network error") from None


def print_stream_output(url, label):
    if not url:
        return
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            text = resp.read().decode(errors="replace").replace("\x00", "")
        print(f"Last lines of Heroku {label} output:")
        print("\n".join(text.splitlines()[-80:]))
    except Exception:
        print(f"Could not retrieve Heroku {label} output.")


def upload_archive(put_url, archive, token):
    parsed = urlparse(put_url)
    config = ['url = "' + put_url.replace("\\", "\\\\").replace('"', '\\"') + '"']
    # Pre-signed blob URLs reject extra auth headers; Heroku API URLs need the token.
    if parsed.hostname == "api.heroku.com":
        config.append('header = "Authorization: Bearer ' + token.replace("\\", "\\\\").replace('"', '\\"') + '"')
        config.append('header = "Accept: application/vnd.heroku+json; version=3"')
    upload = subprocess.run(
        [
            "curl", "--silent", "--show-error", "--fail",
            "--max-time", "120", "-X", "PUT",
            "-H", "Content-Type:", "--data-binary", f"@{archive}",
            "--config", "-",
        ],
        input="\n".join(config) + "\n",
        text=True,
        capture_output=True,
    )
    if upload.returncode:
        sys.exit(f"Uploading source archive to Heroku failed (curl exit {upload.returncode}).")


def main():
    token = os.environ.get("HEROKU_API_KEY")
    sha = os.environ.get("DEPLOY_SHA", "")
    if not token:
        sys.exit("HEROKU_API_KEY secret is not set.")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if not sha or head != sha:
        sys.exit("Checked-out commit does not match the requested deployment commit.")

    repo = os.environ["GITHUB_REPOSITORY"]
    current = request(
        "GET", f"https://api.github.com/repos/{repo}/git/ref/heads/main",
        os.environ["GITHUB_TOKEN"],
    )["object"]["sha"]
    if current != sha:
        print(f"Skipping {sha}: main has moved to {current}, which will be deployed after its own CI.")
        return

    def heroku(method, path, data=None, extra=None):
        return request(method, BASE + path, token, data, extra)

    with tempfile.TemporaryDirectory() as tmp:
        archive = os.path.join(tmp, "source.tar.gz")
        subprocess.run(
            ["git", "archive", "--format=tar.gz", f"--output={archive}", sha],
            check=True,
        )
        source = request("POST", "https://api.heroku.com/sources", token, {})["source_blob"]
        upload_archive(source["put_url"], archive, token)

    build = heroku("POST", "/builds", {"source_blob": {"url": source["get_url"], "version": sha}})
    build_id = build["id"]
    print(f"Started Heroku build {build_id} for {sha}.", flush=True)

    deadline = time.monotonic() + 30 * 60
    while build.get("status") == "pending":
        if time.monotonic() > deadline:
            sys.exit(f"Timed out waiting for Heroku build {build_id}.")
        time.sleep(10)
        build = heroku("GET", f"/builds/{build_id}")

    if build.get("status") not in ("succeeded", "successful"):
        print_stream_output(build.get("output_stream_url"), "build")
        sys.exit(f"Heroku build {build_id} ended with status {build.get('status')}.")
    print(f"Heroku build {build_id} succeeded. Waiting for release.", flush=True)

    slug_id = (build.get("slug") or {}).get("id")
    deadline = time.monotonic() + 15 * 60
    while True:
        release_id = (build.get("release") or {}).get("id")
        release = None
        if release_id:
            release = heroku("GET", f"/releases/{release_id}")
        else:
            build = heroku("GET", f"/builds/{build_id}")
            slug_id = (build.get("slug") or {}).get("id") or slug_id
            if slug_id:
                releases = heroku("GET", "/releases", extra={"Range": "version ..; order=desc,max=100"})
                release = next(
                    (r for r in releases if (r.get("slug") or {}).get("id") == slug_id),
                    None,
                )
        if release:
            status = release.get("status")
            if status == "succeeded":
                break
            if status not in ("pending", None):
                print_stream_output(release.get("output_stream_url"), "release")
                sys.exit(f"Heroku release v{release.get('version')} ended with status {status}.")
        if time.monotonic() > deadline:
            sys.exit("Timed out waiting for the Heroku release.")
        time.sleep(10)

    actual_slug = (release.get("slug") or {}).get("id")
    if not actual_slug:
        sys.exit("Heroku release has no slug.")
    slug = heroku("GET", f"/slugs/{actual_slug}")
    if slug.get("commit") != sha:
        sys.exit(f"Heroku release slug commit {slug.get('commit')} does not match {sha}.")

    message = f"Deployed {sha} to {APP}: Heroku release v{release['version']}."
    print(message)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(message + "\n")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        sys.exit(str(e))
