"""R2 distribution of the tester package: pack, scan, publish, share, install."""
import datetime as dt
import json
import os
import random
import string
import subprocess
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from nougen_shards import mesh, package_r2 as pr


@pytest.fixture(autouse=True)
def clean_env(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith(("NOUGEN_", "NGS_", "R2_", "CLOUDFLARE_")):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "user"))
    monkeypatch.setenv("NOUGEN_ROOT", str(tmp_path / "user" / ".nougen"))
    monkeypatch.setattr(pr, "_setting", lambda names: next((os.environ[n] for n in names if os.environ.get(n)), None))


def _fake_key(prefix: str, n: int) -> str:
    return prefix + "".join(random.choices(string.ascii_letters + string.digits, k=n))


def _git_repo(path: Path, files: dict) -> Path:
    path.mkdir(parents=True)
    for rel, text in files.items():
        f = path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    for argv in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(path), *argv], check=True, env=env)
    return path


def _package(tmp_path, relay_files, monkeypatch):
    repos = tmp_path / "repos"
    pkg = {"schema": "nougen-package/1", "name": "nougen-tester",
           "repos": {"relay": {"exclude": ["logs/**"]}}}
    _git_repo(repos / mesh.REPOS["shards"], {"nougen.package.json": json.dumps(pkg), "README.md": "shards\n"})
    _git_repo(repos / mesh.REPOS["relay"], relay_files)
    monkeypatch.setenv("NOUGEN_REPOS_DIR", str(repos))
    return repos


def test_presign_matches_the_published_sigv4_example():
    url = pr.presign("GET", "https://examplebucket.s3.amazonaws.com/test.txt", "AKIAIOSFODNN7EXAMPLE",
                     "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", expires=86400, region="us-east-1",
                     now=dt.datetime(2013, 5, 24, tzinfo=dt.timezone.utc))
    assert url.endswith("X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404")


def test_presign_refuses_more_than_seven_days():
    with pytest.raises(ValueError):
        pr.presign("GET", "https://h/b/k", "a", "s", expires=8 * 86400)


def test_scan_finds_keys_and_skips_placeholders():
    text = f'k = "{_fake_key("sk-ant-api03-", 40)}"\nrefresh = "1//0{_fake_key("", 40)}"\nTOKEN = "your-token-here-xxxxxxxxxxxx"\n'
    kinds = {k for k, _, _ in pr.scan_text(text)}
    assert {"anthropic_key", "google_oauth_refresh"} <= kinds
    assert all(line in (1, 2) for _, line, _ in pr.scan_text(text))


def test_scan_finds_google_aq_keys_and_bearer_tokens():
    aq, bearer = _fake_key("AQ.Ab8RN6", 40), _fake_key("", 40).lower()
    text = f'"X-Goog-Api-Key: {aq}"\n"Authorization": "Bearer {bearer}"\n"Authorization": "Bearer <REDACTED_HF_KEY>"\n'
    kinds = [k for k, _, _ in pr.scan_text(text)]
    assert "google_aq_key" in kinds and "bearer_token" in kinds
    assert all(line in (1, 2) for _, line, _ in pr.scan_text(text))


def test_pack_excludes_runtime_data_and_writes_a_manifest(tmp_path, monkeypatch):
    _package(tmp_path, {"src/app.py": "print('hi')\n",
                        "logs/old.json": json.dumps({"refresh_token": "1//0" + _fake_key("", 40)})}, monkeypatch)
    out = pr.pack(None, str(tmp_path / "dist"), only=["shards", "relay"])
    assert out["ok"] and set(out["repos"]) == {"shards", "relay"}
    manifest = json.loads((tmp_path / "dist" / "manifest.json").read_text())
    assert manifest["schema"] == pr.SCHEMA
    import tarfile
    with tarfile.open(tmp_path / "dist" / manifest["repos"]["relay"]["file"]) as tf:
        names = tf.getnames()
    assert any(n.endswith("src/app.py") for n in names) and not any("/logs/" in n for n in names)
    assert not any("/.git/" in n for n in names)


def test_pack_refuses_a_repo_with_a_leaked_key(tmp_path, monkeypatch):
    _package(tmp_path, {"src/conf.py": f'KEY = "{_fake_key("hf_", 34)}"\n'}, monkeypatch)
    out = pr.pack(None, str(tmp_path / "dist"), only=["shards", "relay"])
    assert not out["ok"] and "relay" in out["refused"] and "relay" not in out["repos"]
    finding = out["refused"]["relay"]["findings"][0]
    assert {k: finding[k] for k in ("file", "line", "kind")} == {
        "file": f"{mesh.REPOS['relay']}/src/conf.py", "line": 1, "kind": "huggingface_token"}
    assert "hf_" not in json.dumps(out)  # the value itself is never reported


def test_scan_allow_passes_a_known_fixture_and_still_blocks_new_values():
    fixture, fresh = _fake_key("ghp_", 36), _fake_key("ghp_", 36)
    allow = [pr.value_id(fixture)]
    assert pr.scan_text(f'a = "{fixture}"', allow) == []
    assert [h[0] for h in pr.scan_text(f'a = "{fixture}"\nb = "{fresh}"', allow)] == ["github_token"]
    assert pr.scan_text('ENV_KEY = "NOUGEN_CLIENT_SECRET_NAME_HERE"') == []  # an env var name, not a key


def test_missing_r2_settings_name_every_key():
    with pytest.raises(pr.R2ConfigError) as e:
        pr.r2_settings()
    msg = str(e.value)
    for name in ("NOUGEN_R2_ACCOUNT_ID", "NOUGEN_R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        assert name in msg


class _FakeR2(BaseHTTPRequestHandler):
    store: dict = {}

    def log_message(self, *a):
        pass

    def _key(self):
        return urllib.parse.urlsplit(self.path).path

    def do_PUT(self):
        assert self.headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AK/")
        self.store[self._key()] = self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.end_headers()

    def do_HEAD(self):
        self.send_response(200 if self._key() in self.store else 404)
        self.end_headers()

    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        assert "X-Amz-Signature" in q or self.headers.get("Authorization")
        body = self.store.get(self._key())
        self.send_response(200 if body is not None else 404)
        self.end_headers()
        self.wfile.write(body or b"")


def test_publish_share_install_round_trip(tmp_path, monkeypatch):
    _package(tmp_path, {"src/app.py": "print('hi')\n"}, monkeypatch)
    assert pr.pack(None, str(tmp_path / "dist"), only=["shards", "relay"])["ok"]
    _FakeR2.store = {}
    srv = HTTPServer(("127.0.0.1", 0), _FakeR2)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("NOUGEN_R2_ENDPOINT", f"http://127.0.0.1:{srv.server_port}")
        monkeypatch.setenv("NOUGEN_R2_BUCKET", "bkt")
        monkeypatch.setenv("NOUGEN_R2_ACCESS_KEY_ID", "AK")
        monkeypatch.setenv("NOUGEN_R2_SECRET_ACCESS_KEY", "SK")
        dry = pr.publish(str(tmp_path / "dist"), dry_run=True)
        assert dry["dry_run"] and not _FakeR2.store
        first = pr.publish(str(tmp_path / "dist"))
        assert "/bkt/" not in json.dumps(first["uploaded"]) and len(first["uploaded"]) == 4  # 2 tarballs, installer, manifest
        again = pr.publish(str(tmp_path / "dist"))
        assert len(again["present"]) == 2 and len(again["uploaded"]) == 2  # unchanged tarballs are skipped
        link = pr.share(days=1)
        assert "X-Amz-Expires=86400" in link["link"] and "nougen-install.py" in link["command"]
        got = pr.install_from(link["link"], str(tmp_path / "tester"))
        assert got["ok"] and {r["state"] for r in got["repos"].values()} == {"installed"}
        assert (tmp_path / "tester" / mesh.REPOS["relay"] / "src" / "app.py").read_text() == "print('hi')\n"
        stale = tmp_path / "tester" / mesh.REPOS["relay"] / "src" / "gone.py"
        stale.write_text("deleted upstream\n")
        forced = pr.install_from(link["link"], str(tmp_path / "tester"), force=True)
        assert {r["state"] for r in forced["repos"].values()} == {"installed"}
        assert not stale.exists()  # a forced reinstall replaces the tree, it does not overlay it
        assert (tmp_path / "tester" / mesh.REPOS["relay"] / ".nougen-dist.json").exists()
        assert not [p for p in (tmp_path / "tester").iterdir() if p.name.startswith(".nougen-stage-")]
    finally:
        srv.shutdown()


def test_publish_refuses_a_tampered_tarball(tmp_path, monkeypatch):
    _package(tmp_path, {"src/app.py": "x = 1\n"}, monkeypatch)
    pr.pack(None, str(tmp_path / "dist"), only=["shards", "relay"])
    manifest = json.loads((tmp_path / "dist" / "manifest.json").read_text())
    (tmp_path / "dist" / manifest["repos"]["relay"]["file"]).write_bytes(b"changed")
    with pytest.raises(pr.R2Error):
        pr.publish(str(tmp_path / "dist"), settings={"endpoint": "http://127.0.0.1:9", "bucket": "b", "prefix": "p",
                                                     "signer": pr._Signer("a", "s"), "region": "auto"})


def test_pack_cache_follows_the_exclude_globs(tmp_path, monkeypatch):
    repos = _package(tmp_path, {"src/app.py": "x = 1\n", "logs/run.txt": "runtime\n"}, monkeypatch)
    first = pr.pack(None, str(tmp_path / "dist"), only=["relay"])
    pkg_file = repos / mesh.REPOS["shards"] / "nougen.package.json"
    pkg = json.loads(pkg_file.read_text())
    pkg["repos"]["relay"]["exclude"] = []
    pkg_file.write_text(json.dumps(pkg))
    second = pr.pack(None, str(tmp_path / "dist"), only=["relay"])
    assert first["repos"]["relay"]["file"] != second["repos"]["relay"]["file"]
    import tarfile
    with tarfile.open(tmp_path / "dist" / second["repos"]["relay"]["file"]) as tf:
        assert any(n.endswith("logs/run.txt") for n in tf.getnames())


def test_sync_refuses_to_publish_when_a_repo_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "pack", lambda *a, **k: {"ok": False, "refused": {}, "missing": ["relay"], "repos": {}})
    monkeypatch.setattr(pr, "publish", lambda *a, **k: pytest.fail("publish must not run"))
    out = pr.sync(str(tmp_path / "repos"), pull=False)
    assert not out["ok"] and out["missing"] == ["relay"] and out["uploaded"] == []


@pytest.mark.parametrize(
    ("remote_status", "remote_body", "fail"),
    [(200, b"local", False), (200, b"wrong", True),
     (200, b"too long", True), (403, b"", True), (404, b"", False)],
)
def test_publish_validates_existing_archive_before_any_write(
    tmp_path, monkeypatch, remote_status, remote_body, fail
):
    local = b"local"
    (tmp_path / "test.tar.gz").write_bytes(local)
    (tmp_path / "manifest.json").write_text(json.dumps({
        "repos": {"test": {"file": "test.tar.gz", "sha256": pr._h(local), "bytes": len(local)}},
    }))
    monkeypatch.setattr(pr, "scan_tarball", lambda *_: [])
    calls = []

    def request(method, url, *_args, **kwargs):
        calls.append((method, url))
        if method in ("HEAD", "GET"):
            if method == "GET":
                assert kwargs["max_bytes"] == len(local)
            return remote_status, remote_body, {}
        return 200, b"", {}

    monkeypatch.setattr(pr, "_signed_request", request)
    settings = {"endpoint": "https://example.invalid", "bucket": "b", "prefix": "p"}
    if fail:
        with pytest.raises(pr.R2Error):
            pr.publish(str(tmp_path), settings=settings)
        assert [method for method, _ in calls] == ["GET"]
    else:
        result = pr.publish(str(tmp_path), settings=settings)
        assert [method for method, _ in calls] == (
            ["GET", "PUT", "PUT"] if remote_status == 200 else ["GET", "PUT", "PUT", "PUT"]
        )
        assert result["present"] == (["p/test.tar.gz"] if remote_status == 200 else [])


def test_safe_extract_rejects_hard_link_escaping_dest(tmp_path):
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("sub/x")
        info.type = tarfile.LNKTYPE
        info.linkname = "../outside"
        tf.addfile(info)
    buf.seek(0)
    with tarfile.open(fileobj=buf, mode="r:gz") as tf:
        with pytest.raises(pr.R2Error, match="unsafe link"):
            pr._safe_extract(tf, tmp_path / "dest")


@pytest.mark.parametrize("bad_folder", ["../other", "/tmp/evil", "a/b", "..", ""])
def test_install_from_rejects_unsafe_folder(tmp_path, monkeypatch, bad_folder):
    share_doc = {
        "schema": pr.SCHEMA,
        "repos": {
            "relay": {
                "folder": bad_folder,
                "url": "https://example.invalid/relay.tar.gz",
                "sha256": "0" * 64,
                "commit": "a" * 40,
                "committed": "2026-01-01T00:00:00Z",
            }
        },
    }
    calls = []

    def fake_fetch(url, timeout=600):
        calls.append(url)
        return json.dumps(share_doc).encode()

    monkeypatch.setattr(pr, "_fetch", fake_fetch)
    with pytest.raises(pr.R2Error, match="unsafe folder"):
        pr.install_from("https://example.invalid/share.json", str(tmp_path / "tester"))
    assert calls == ["https://example.invalid/share.json"]


@pytest.mark.parametrize("case", ["checksum_mismatch", "bad_archive"])
def test_install_from_and_cli_fail_on_checksum_mismatch_or_bad_archive(tmp_path, monkeypatch, capsys, case):
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("wrong-folder/README.md")
        payload = b"hello\n"
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    archive = buf.getvalue()
    share_doc = {
        "schema": pr.SCHEMA,
        "expires": "2026-12-31T00:00:00Z",
        "repos": {
            "relay": {
                "folder": "NouGenRelay",
                "url": "https://example.invalid/relay.tar.gz",
                "sha256": "0" * 64 if case == "checksum_mismatch" else pr._h(archive),
                "commit": "a" * 40,
                "committed": "2026-01-01T00:00:00Z",
            }
        },
    }

    def fake_fetch(url, timeout=600):
        return json.dumps(share_doc).encode() if url.endswith("share.json") else archive

    monkeypatch.setattr(pr, "_fetch", fake_fetch)
    dest = tmp_path / "tester"
    rc = pr.main(["install", "--from", "https://example.invalid/share.json", "--dir", str(dest)])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["repos"]["relay"]["state"] == case


