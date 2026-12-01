"""The files used to build and deploy the container: they cannot be run here, but the obvious mistakes can be caught."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def patterns(path):
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]


def test_gcloudignore_and_dockerignore_exclude_the_same_things():
    """Both decide what goes into a build: the upload to Cloud Build, and the context of the docker build inside it."""
    assert patterns(ROOT / ".gcloudignore") == patterns(ROOT / ".dockerignore")
    assert {"data", "tests", ".git", ".venv"} <= set(patterns(ROOT / ".dockerignore"))  # the big and the useless stay out


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not available")
def test_deploy_script_is_valid_bash_and_rejects_unknown_arguments():
    script = ROOT / "scripts" / "deploy-cloud.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    result = subprocess.run(["bash", str(script), "nonsense"], capture_output=True, text=True)
    assert result.returncode == 2 and "Usage" in result.stderr


def test_dockerfile_installs_dependencies_before_copying_the_code():
    lines = (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
    first_install = next(i for i, line in enumerate(lines) if "pip install" in line and "--no-deps" not in line)
    copy_code = next(i for i, line in enumerate(lines) if line.startswith("COPY src"))
    assert first_install < copy_code  # otherwise every code change reinstalls all the dependencies
    assert any("--no-deps" in line for line in lines[copy_code:])  # the real package goes in afterwards, without them


def test_cloud_build_config_reuses_the_previous_image_and_publishes_both_tags():
    text = (ROOT / "cloudbuild.yaml").read_text(encoding="utf-8")
    assert "--cache-from" in text and "${_IMAGE}:latest" in text and "${_IMAGE}:${_TAG}" in text


def test_the_public_mcp_service_is_separate_read_only_and_limited():
    text = (ROOT / "scripts" / "deploy-cloud.sh").read_text(encoding="utf-8")
    mcp_block = text[text.index('if [ "$WHAT" = mcp ]; then') :]
    before = text[: text.index('if [ "$WHAT" = mcp ]; then')]
    assert "--allow-unauthenticated" in mcp_block and text.count("--allow-unauthenticated") == 1  # nothing else is public
    assert "--no-allow-unauthenticated" in before  # the web page stays behind IAP
    assert 'if [ "$WHAT" = all ] || [ "$WHAT" = job ]' in before and "= mcp" not in before.split("phase \"Image repository\"")[1]  # "all" does not deploy the public service
    assert "roles/storage.objectViewer" in mcp_block and "objectAdmin" not in text and "storage.admin" not in text  # the account can only read
    assert "readonly=true" in mcp_block  # the filings are mounted read-only
    assert "--max-instances" in mcp_block and "--concurrency" in mcp_block and "--timeout 300" in mcp_block
    assert "SEC_USER_AGENT" not in mcp_block and "VALUATION_UPDATE_JOB" not in mcp_block  # no secret, no right to start the update job


def test_the_image_contains_the_mcp_library():
    assert "'.[cloud,mcp]'" in (ROOT / "Dockerfile").read_text(encoding="utf-8")


def test_the_deployment_fails_when_a_stock_cannot_be_loaded():
    text = (ROOT / "scripts" / "deploy-cloud.sh").read_text(encoding="utf-8")
    block = text[text.index('phase "Check the deployed service'):]
    assert '"name":"list_stocks"' in block and '"error" in s' in block and "sys.exit" in block and "exit 1" in block
    assert "for ATTEMPT in 1 2 3" in block and '[ "$CODE" = 200 ]' in block  # a slow cold start is asked again, not reported as broken


def test_the_adobe_cid_tables_ship_with_the_package_and_their_license():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"valuation_monitor" = ["cmaps/*", "supplied/*/*"]' in pyproject  # package data: installed by `pip install .` in the image too
    folder = ROOT / "src" / "valuation_monitor" / "cmaps"
    assert {p.name for p in folder.iterdir()} == {"Adobe-GB1-UCS2", "Adobe-CNS1-UCS2", "NOTICE"}
    assert "Redistribution and use in source and binary forms" in (folder / "NOTICE").read_text(encoding="utf-8")


def test_the_supplied_originals_ship_with_the_package():
    """Baidu's fourth-quarter 2020 statements and TCS's statements and press releases supplied by the maintainer (see
    baidu_release.SUPPLIED_STATEMENTS and providers/nse.SUPPLIED) are package data, so the image, the scheduled workflow and the MCP
    server read them without fetching anything."""
    from valuation_monitor.baidu_release import SUPPLIED_DIR, SUPPLIED_STATEMENTS
    from valuation_monitor.providers import nse

    folder = ROOT / "src" / "valuation_monitor" / SUPPLIED_DIR
    expected = set(SUPPLIED_STATEMENTS.values()) | {c.file for copies in nse.SUPPLIED.values() for c in copies}
    assert nse.SUPPLIED_DIR == SUPPLIED_DIR
    assert {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()} == expected
