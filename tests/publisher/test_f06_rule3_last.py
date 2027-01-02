"""F06 rule 3, last survivor: _commit must succeed when the receipt's folder already exists."""
import importlib
import subprocess

publish_mod = importlib.import_module("tanishi.publisher.publish")


def test_commit_into_an_existing_receipt_folder(tmp_path, monkeypatch):
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org"}.items():
        monkeypatch.setenv(k, v)
    def run(*a):
        return subprocess.run(["git", "-C", str(tmp_path), *a], capture_output=True, text=True, check=True).stdout.strip()
    run("init", "-q", "-b", "main")
    (tmp_path / "receipts" / "FX1").mkdir(parents=True)
    (tmp_path / "a.txt").write_text("a")
    run("add", "a.txt")
    run("commit", "-q", "--no-verify", "-m", "base")
    head = run("rev-parse", "HEAD")
    path = publish_mod._commit(tmp_path, "FX1", 1, head, {"decision": "promote"})
    assert path.is_file() and path.parent == tmp_path / "receipts" / "FX1"
    assert run("rev-parse", "HEAD^") == head
