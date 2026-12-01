"""Keep the Docker runtime dependency manifest aligned with the test environment."""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_legacy_runtime_requirements_match_root():
    root = (ROOT / "requirements.txt").read_text().splitlines()
    legacy = (ROOT / "vsem_fms/requirements.txt").read_text().splitlines()
    assert root == legacy
    assert any(line.startswith("prometheus-client==") for line in root)


def test_docker_build_installs_canonical_runtime_requirements():
    dockerfile = (ROOT / "vsem_fms/Dockerfile").read_text()
    assert "COPY requirements.txt ." in dockerfile.splitlines()
    assert "COPY vsem_fms/requirements.txt ." not in dockerfile.splitlines()
