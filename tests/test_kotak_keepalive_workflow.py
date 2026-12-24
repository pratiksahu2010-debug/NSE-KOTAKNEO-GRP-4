from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def test_kotak_keepalive_targets_the_render_kotak_service():
    workflow = (WORKFLOWS / "render-kotakneo-keepalive.yml").read_text()
    assert "BOT_URL: https://nse-kotakneo-grp-4.onrender.com" in workflow
    assert "${BOT_URL}/ping" in workflow
    assert "${BOT_URL}/health" in workflow
    assert 'time(9, 0) <= now.time() <= time(15, 30)' in workflow


def test_keepalive_parses_the_actual_public_health_schema():
    workflow = (WORKFLOWS / "render-kotakneo-keepalive.yml").read_text()
    assert 'market = report.get("market") or {}' in workflow
    assert 'scanner = report.get("scanner") or {}' in workflow
    assert 'checks = report.get("checks") or {}' in workflow
    assert 'session = checks.get("kotak_session") or {}' in workflow
    assert 'session.get("ok") is True' in workflow
    assert 'scanner.get("thread_alive") is True' in workflow
    assert 'scanner.get("ready") is True' in workflow
    assert 'market_state == "nse_holiday"' in workflow


def test_repository_has_no_keepalive_workflows_for_other_bots():
    assert not (WORKFLOWS / "render-keepalive.yml").exists()
    assert not (WORKFLOWS / "render-market-hours-keepalive.yml").exists()



def test_live_session_diagnostic_requires_fully_running_scanner():
    workflow = (WORKFLOWS / "diagnose-kotak-live-session.yml").read_text()
    assert 'values["healthy"] is True' in workflow
    assert 'values["status"] == "healthy_market_open"' in workflow
    assert 'values["scanner_state"] == "scanning"' in workflow
    assert 'values["startup_stage"] == "strategy_running"' in workflow
    assert 'values["scanner_ready"] is True' in workflow
    assert '"queue_size": ws.get("queue_size")' in workflow
    assert '"oldest_queue_age_seconds": ws.get("oldest_queue_age_seconds")' in workflow
    assert '"dropped_ticks": ws.get("dropped_ticks")' in workflow
    assert 'values["backfill_state"] == "complete"' in workflow

