"""Keep the Redis rate-limit client in Render's production dependency manifest."""

from importlib.metadata import PackageNotFoundError, metadata, version
from pathlib import Path
import re

from packaging.requirements import Requirement
from packaging.version import Version
import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]


def _requirements(path: Path) -> dict[str, Requirement]:
    result = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if line:
            requirement = Requirement(line)
            result[requirement.name.lower()] = requirement
    return result


def test_render_build_installs_the_root_requirements_file():
    render_yaml = (REPO_ROOT / "render.yaml").read_text(encoding="utf-8")

    assert re.search(
        r"(?m)^\s*buildCommand:\s*pip install -r requirements\.txt\s*$",
        render_yaml,
    )
    assert (REPO_ROOT / "requirements.txt").is_file()


def test_redis_dependency_is_declared_and_compatible_with_limits():
    requirements = _requirements(REPO_ROOT / "requirements.txt")
    assert str(requirements["flask-limiter"].specifier) == "==3.8.0"

    redis_requirement = requirements["redis"]
    assert redis_requirement == Requirement("redis>=5,<7")

    limiter_metadata = metadata("Flask-Limiter")
    limits_requirement = next(
        Requirement(item)
        for item in limiter_metadata.get_all("Requires-Dist") or []
        if Requirement(item).name.lower() == "limits"
        and not Requirement(item).marker
    )
    assert Version(version("limits")) in limits_requirement.specifier

    # Check that the selected redis-py range overlaps Limits' Redis extra.
    limits_metadata = metadata("limits")
    redis_backend_requirements = [
        Requirement(item)
        for item in limits_metadata.get_all("Requires-Dist") or []
        if Requirement(item).name.lower() == "redis"
        and Requirement(item).marker
        and Requirement(item).marker.evaluate({"extra": "redis"})
    ]
    assert redis_backend_requirements
    compatible_versions = (Version("5.0.0"), Version("6.0.0"))
    assert any(
        candidate in redis_requirement.specifier
        and all(candidate in backend_requirement.specifier for backend_requirement in redis_backend_requirements)
        for candidate in compatible_versions
    )

    # Check the installed package too when this interpreter has the optional
    # client. The manifest contract above is always tested independently.
    try:
        installed_redis = Version(version("redis"))
    except PackageNotFoundError:
        pytest.skip("redis-py is not installed in this local interpreter")
    assert installed_redis in redis_requirement.specifier

def test_render_blueprint_provisions_shared_redis_and_wires_it():
    """Le Blueprint doit provisionner le Redis partage et filer RATELIMIT_STORAGE_URI,
    sinon validate_rate_limit_storage_uri fait echouer le demarrage en production
    (fail-closed) et Render n'ouvre aucun port HTTP."""
    render_yaml = (REPO_ROOT / "render.yaml").read_text(encoding="utf-8")

    assert re.search(r"(?m)^\s*-\s*type:\s*keyvalue\s*$", render_yaml)
    assert re.search(r"(?m)^\s*name:\s*agent-btp-ratelimit-cache\s*$", render_yaml)
    assert re.search(r"(?m)^\s*-\s*key:\s*RATELIMIT_STORAGE_URI\s*$", render_yaml)
    assert re.search(
        r"(?s)key:\s*RATELIMIT_STORAGE_URI.*?fromService:",
        render_yaml,
    )
