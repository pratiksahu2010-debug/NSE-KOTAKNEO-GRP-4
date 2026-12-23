from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def test_kotak_keepalive_targets_the_render_kotak_service():
    workflow = (WORKFLOWS / "render-kotakneo-keepalive.yml").read_text()
    assert "BOT_URL: https://nse-kotakneo-grp-4.onrender.com" in workflow
    assert "${BOT_URL}/ping" in workflow
    assert "${BOT_URL}/health" in workflow
    assert 'time(9, 0) <= now.time() <= time(15, 30)' in workflow


def test_repository_has_no_keepalive_workflows_for_other_bots():
    assert not (WORKFLOWS / "render-keepalive.yml").exists()
    assert not (WORKFLOWS / "render-market-hours-keepalive.yml").exists()
