"""docker_available() must not take a Docker that cannot run containers for a working one.

Found by the F04 fixer on 2026-12-26: with Docker Desktop stuck ("Docker Desktop is unable to start"),
`docker info --format '{{.ServerVersion}}'` exits 0, prints an empty line on stdout and the error on stderr. The
sandbox then picked Docker, every Arena attempt failed to start and scored 0 as infra, and the gate rejected a
helpful candidate. No real Docker is used here: `docker` is faked.
"""
from __future__ import annotations

import subprocess

import pytest

from tanishi.sandbox import backends


@pytest.fixture
def fake_docker(monkeypatch):
    def install(returncode: int, stdout: bytes, stderr: bytes = b""):
        monkeypatch.setattr(backends.shutil, "which", lambda name: "/fake/bin/docker" if name == "docker" else None)
        monkeypatch.setattr(backends, "_DOCKER_OK", {})

        def run(argv, **kw):
            return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

        monkeypatch.setattr(backends.subprocess, "run", run)

    return install


def test_a_daemon_that_answers_with_an_error_and_exit_0_is_not_available(fake_docker):
    fake_docker(0, b"\n", b"Error response from daemon: Docker Desktop is unable to start\n")
    assert backends.docker_available() is False


def test_a_daemon_that_reports_its_version_is_available(fake_docker):
    fake_docker(0, b"29.0.1\n")
    assert backends.docker_available() is True


def test_a_failing_docker_info_is_not_available(fake_docker):
    fake_docker(1, b"", b"Cannot connect to the Docker daemon\n")
    assert backends.docker_available() is False
