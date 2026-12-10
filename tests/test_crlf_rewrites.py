"""Manifest rewriters keep CRLF line endings on a bump."""

from pathlib import Path

from repo_ops_nuget.nuget import _rewrite_sdk
from repo_ops_py_pip_tools.pip_tools import _rewrite_requirements_in
from repo_ops_rust.rust import _replace_cargo_requirement


def test_rust_rewrite_keeps_crlf(tmp_path: Path):
    manifest = tmp_path / "Cargo.toml"
    manifest.write_bytes(b'[dependencies]\r\nserde = "1.0.0"\r\n')
    assert _replace_cargo_requirement(manifest, "serde", "1.0.0", "1.1.0", tmp_path)
    assert manifest.read_bytes() == b'[dependencies]\r\nserde = "1.1.0"\r\n'


def test_pip_in_rewrite_keeps_crlf(tmp_path: Path):
    req = tmp_path / "requirements.in"
    req.write_bytes(b"requests>=2.0\r\nflask\r\n")
    assert _rewrite_requirements_in(req, "requests", "2.5", tmp_path)
    assert b"\n" not in req.read_bytes().replace(b"\r\n", b"")


def test_nuget_global_json_rewrite_keeps_crlf(tmp_path: Path):
    path = tmp_path / "global.json"
    path.write_bytes(b'{\r\n  "sdk": {"version": "8.0.100"}\r\n}\r\n')
    assert _rewrite_sdk(path, "8.0.100", "8.0.200", tmp_path)
    assert b"\n" not in path.read_bytes().replace(b"\r\n", b"")
