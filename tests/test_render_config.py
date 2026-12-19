"""Render deployment compatibility checks."""

from __future__ import annotations

from pathlib import Path

from config import load_config, normalize_database_url

ROOT = Path(__file__).resolve().parent.parent


def test_required_render_files_exist():
    for rel in [
        "app.py",
        "config.py",
        "database.py",
        "requirements.txt",
        "Procfile",
        "runtime.txt",
        "render.yaml",
        ".env.example",
        ".gitignore",
        "README.md",
        "templates/index.html",
        "static/css/style.css",
        "static/js/app.js",
    ]:
        assert (ROOT / rel).is_file(), f"Missing required file: {rel}"


def test_procfile_and_render_yaml():
    procfile = (ROOT / "Procfile").read_text(encoding="utf-8")
    assert "gunicorn app:app" in procfile
    assert "0.0.0.0:$PORT" in procfile
    assert "--workers 1" in procfile
    render_yaml = (ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "sinister-fast-panel" in render_yaml
    assert "healthCheckPath: /health" in render_yaml


def test_no_hardcoded_windows_paths():
    for pattern in ["*.py", "templates/*.html", "static/css/*.css", "static/js/*.js"]:
        for path in ROOT.rglob(pattern):
            if "tests" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            assert "C:\\Users\\" not in text
            assert "c:\\Users\\" not in text


def test_port_and_db_url_normalization(monkeypatch):
    monkeypatch.setenv("PORT", "9090")
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@host:5432/sfp")
    cfg = load_config()
    assert cfg.HOST == "0.0.0.0"
    assert cfg.PORT == 9090
    assert cfg.DATABASE_URL == "postgresql://user:pass@host:5432/sfp"
    assert normalize_database_url("postgres://a/b") == "postgresql://a/b"
