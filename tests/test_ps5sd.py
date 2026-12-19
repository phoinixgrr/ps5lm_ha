"""PS5SD library and model switching through the Home Assistant selectors."""

from __future__ import annotations

import io
import json
import urllib.error
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.ps5_launcher import ActiveApp, PS5Coordinator
from custom_components.ps5_launcher.binary_sensor import PS5ActiveModelReady, PS5AppReady
from custom_components.ps5_launcher.const import PS5SD_TITLE_ID
from custom_components.ps5_launcher.ps5client import PS5Error
from custom_components.ps5_launcher.ps5sd import MODELS_PATH, PS5SDClient, PS5SDLibrary
from custom_components.ps5_launcher.select import PS5AppSelect

from .test_select import make_select, refresh


def test_library_sends_key_and_excludes_incomplete_models(monkeypatch):
    client = PS5SDClient("192.0.2.10", "1234-5678")
    payload = {
        "loaded": "flux",
        "models": [
            {"id": "flux", "name": "FLUX", "kind": "preset"},
            {"id": "moss", "name": "MOSS", "kind": "preset"},
            {"id": "incomplete", "missing": ["vae.gguf"]},
            {"id": "encoder", "part": "text encoder"},
            {"id": "unloadable", "format": {"loads": False}},
        ],
    }

    def urlopen(request, timeout):
        assert request.full_url == f"http://192.0.2.10:7860{MODELS_PATH}"
        assert request.get_header("Authorization") == "Bearer 12345678"
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    library = client.library()
    assert library.models == {"FLUX": "flux", "MOSS": "moss"}
    assert library.loaded_label == "FLUX"


def test_locked_api_still_identifies_ps5sd(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    monkeypatch.setattr(
        client, "_request", MagicMock(side_effect=urllib.error.HTTPError("", 401, "", {}, None))
    )
    library = client.library()
    assert not library.models
    assert "API key" in library.error


def test_model_switch_waits_for_loaded_id(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    request = MagicMock(side_effect=[
        {},
        {"active": "moss", "loaded": "", "switching": True, "models": []},
        {"loaded": "moss", "models": []},
    ])
    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr("custom_components.ps5_launcher.ps5sd.time.sleep", lambda _: None)
    client.switch_model("moss")
    assert request.call_args_list[0].args == (f"{MODELS_PATH}/active", {"id": "moss"})
    assert request.call_count == 3


def test_model_switch_reports_load_failure(monkeypatch):
    client = PS5SDClient("192.0.2.10")
    monkeypatch.setattr(client, "_request", MagicMock(side_effect=[
        {}, {"models": [], "load_error": {"id": "moss", "message": "Out of memory"}}
    ]))
    with pytest.raises(PS5Error, match="Out of memory"):
        client.switch_model("moss")


async def test_app_selector_uses_the_existing_launcher_for_both_titles():
    model = make_select([])
    coordinator = model.coordinator
    coordinator.async_app_on = AsyncMock()
    coordinator.ps5sd = PS5SDClient("192.0.2.10")
    app = PS5AppSelect(coordinator)
    await app.async_select_option("PS5SD")
    coordinator.async_app_on.assert_awaited_once_with(PS5SD_TITLE_ID, coordinator.ps5sd.ready_url)
    coordinator.async_app_on.reset_mock()
    await app.async_select_option("PS5LM")
    coordinator.async_app_on.assert_awaited_once_with()


async def test_dropdown_follows_external_app_changes_and_routes_model_switch():
    model = make_select([["Ornith"], ["Qwen"]])
    coordinator = model.coordinator
    app = PS5AppSelect(coordinator)
    coordinator.app_is_on.return_value = True
    coordinator.data = {"active_app": ActiveApp("PS5LM", "PPSA99575", "Ornith")}
    await refresh(model)
    assert app.current_option == "PS5LM"
    assert model.options == ["Ornith"]
    assert model.current_option == "Ornith"

    coordinator.data["ps5sd"] = PS5SDLibrary({"FLUX": "flux", "MOSS": "moss"}, "flux")
    coordinator.data["active_app"] = ActiveApp("PS5SD", PS5SD_TITLE_ID, "FLUX")
    await refresh(model)
    assert app.current_option == "PS5SD"
    assert model.options == ["FLUX", "MOSS"]
    assert model.current_option == "FLUX"
    assert coordinator.client.list_models.call_count == 1

    async def run_operation(name, first_step, work):
        await work()

    coordinator._operation = run_operation
    await model.async_select_option("MOSS")
    coordinator.ps5sd.switch_model.assert_called_once_with("moss")
    coordinator.client.upload_file.assert_not_called()

    coordinator.data = {"active_app": ActiveApp("PS5LM", "PPSA99575", "Qwen")}
    await refresh(model)
    assert app.current_option == "PS5LM"
    assert model.options == ["Qwen"]
    assert model.current_option == "Qwen"


async def test_coordinator_prefers_ps5sd_to_a_stale_ps5lm_sandbox():
    async def execute(func, *args):
        return func(*args)

    image = PS5SDLibrary({"FLUX": "flux"}, "flux")
    client = MagicMock()
    client.state.return_value = "ready"
    client.fetch_metrics.return_value = {}
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=execute), client=client,
        _app_state=AsyncMock(return_value=(True, False)), ps5sd=SimpleNamespace(library=lambda: image, job_counts=lambda: (0, 0), console_metrics=lambda: {}),
        data=None, _console_at=None, console_interval=120, _model_last={}, pending=None, switching_to=None,
    )
    result = await PS5Coordinator._async_update_data(coordinator)
    assert result["ps5sd"] == image
    assert result["app_running"] is False
    assert result["app_ready"] is None
    client.fleet_worker.assert_not_called()


def test_ps5sd_launch_does_not_wait_for_a_configured_ps5lm_fleet_worker(monkeypatch):
    from custom_components.ps5_launcher.ps5client import PS5Client

    client = PS5Client("192.0.2.10", "aabb", "00" * 16, "PPSA99575")
    monkeypatch.setattr(client, "app_started", MagicMock(return_value=True))
    monkeypatch.setattr(client, "fleet_worker", MagicMock(side_effect=AssertionError("unexpected PS5LM check")))
    ready = PS5SDClient("192.0.2.10").ready_url
    monkeypatch.setattr(client, "_http", MagicMock(return_value=200))
    client.start(PS5SD_TITLE_ID, ready)
    client.app_started.assert_called_once_with(PS5SD_TITLE_ID)
    client._http.assert_called_once_with(ready)


async def test_off_option_is_selected_when_no_ai_title_runs():
    coordinator = make_select([]).coordinator
    coordinator.app_is_on.return_value = False
    coordinator.async_stop_active_app = AsyncMock()
    app = PS5AppSelect(coordinator)
    assert app.options == ["Off", "PS5LM", "PS5SD"]
    assert app.current_option == "Off"
    await app.async_select_option("Off")
    coordinator.async_stop_active_app.assert_awaited_once_with()


@pytest.mark.parametrize("title", ["PS5LM", "PS5SD", "game", "standby"])
def test_stop_active_app_closes_only_a_running_ai_title(client, monkeypatch, title):
    ps5sd_url = PS5SDClient(client.host).ready_url
    monkeypatch.setattr(client, "state", lambda: "standby" if title == "standby" else "ready")
    monkeypatch.setattr(client, "is_ready", lambda: title == "PS5LM")
    monkeypatch.setattr(client, "app_process_alive", MagicMock(return_value=None))
    monkeypatch.setattr(client, "websrv_up", lambda: True)
    request = MagicMock(return_value=200 if title == "PS5SD" else None)
    close = MagicMock()
    monkeypatch.setattr(client, "_http", request)
    monkeypatch.setattr(client, "_close_title", close)
    client.stop_active_app(ps5sd_url)
    if title in ("PS5LM", "PS5SD"):
        assert close.call_args.args[0] == title
    else:
        close.assert_not_called()


def test_stop_active_app_can_close_ps5sd_while_its_api_is_loading(client, monkeypatch):
    ps5sd_url = PS5SDClient(client.host).ready_url
    monkeypatch.setattr(client, "state", lambda: "ready")
    monkeypatch.setattr(client, "_http", lambda url: None)
    monkeypatch.setattr(client, "websrv_up", lambda: True)
    mounted = MagicMock(return_value=True)
    close = MagicMock()
    monkeypatch.setattr(client, "app_process_alive", mounted)
    monkeypatch.setattr(client, "_close_title", close)
    client.stop_active_app(ps5sd_url)
    mounted.assert_called_once_with(PS5SD_TITLE_ID, title_only=True)
    assert close.call_args.args[0] == "PS5SD"


def test_job_counts_include_only_queued_and_generating_jobs(monkeypatch):
    ps5sd = PS5SDClient("192.0.2.10")
    request = MagicMock(return_value={"jobs": [
        {"status": "queued", "prompt": "not picked up by telemetry"},
        {"status": "generating"}, {"status": "queued"}, {"status": "completed"},
    ]})
    monkeypatch.setattr(ps5sd, "_request", request)
    assert ps5sd.job_counts() == (2, 1)
    request.assert_called_once_with("/ps5sd/v1/jobs")
    request.return_value = {"jobs": []}
    assert ps5sd.job_counts() == (0, 0)
    request.return_value = {}
    assert ps5sd.job_counts() is None
    request.side_effect = urllib.error.HTTPError("", 401, "", {}, None)
    assert ps5sd.job_counts() is None


def test_console_metrics_convert_fan_duty_and_preserve_missing_values(monkeypatch):
    ps5sd = PS5SDClient("192.0.2.10")
    request = MagicMock(return_value={
        "now": {"cpu_c": None, "soc_c": 51.2, "fan": 0.235, "watts": 62.7, "job": 1},
        "fan_control": {"mode": "balanced"},
    })
    monkeypatch.setattr(ps5sd, "_request", request)
    assert ps5sd.console_metrics() == {
        "soc_temp_max": 51.2, "fan_pct": 23.5, "fan_mode": "balanced",
    }
    request.assert_called_once_with("/ps5sd/v1/app/console")


async def test_shared_sensors_follow_text_image_off_and_back_without_stale_readings():
    async def execute(func, *args):
        return func(*args)

    client = MagicMock()
    client.state.return_value = "ready"
    client.title_id = "PPSA99575"
    client.fleet_worker.return_value = None
    client.console_metrics = True
    client.fetch_metrics.return_value = {
        "model": "Ornith", "requests_queued": 3.0, "tokens_generated": 50.0,
        "app_memory": 1000, "cpu_temp": 48.0, "uptime_s": 100,
    }
    image = PS5SDLibrary({"FLUX": "flux", "MOSS": "moss"}, "flux", active="flux", family="FLUX.3 Klein")
    image_client = MagicMock()
    image_client.library.return_value = image
    image_client.job_counts.return_value = (2, 1)
    image_client.console_metrics.return_value = {"cpu_temp": 42.0, "soc_temp_max": 50.0, "fan_mode": "quiet"}
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(async_add_executor_job=execute), client=client, ps5sd=image_client,
        _app_state=AsyncMock(return_value=(True, True)), data=None, _console_last={}, _console_at=None,
        console_interval=120, _model_last={}, pending=None, switching_to=None, failure=None, launching_ps5sd=False,
    )

    async def poll():
        coordinator.data = await PS5Coordinator._async_update_data(coordinator)
        return coordinator.data

    data = await poll()
    assert data["active_app"].name == "PS5LM"
    assert data["metrics"]["model"] == "Ornith"
    assert data["metrics"]["job_queue_count"] == 3
    assert PS5AppReady.is_on.fget(SimpleNamespace(coordinator=coordinator))

    coordinator._app_state.return_value = True, False  # stale PS5LM sandbox during app switch
    coordinator._console_at = None
    coordinator.pending = "app_on"
    coordinator.launching_ps5sd = True
    client.fetch_metrics.return_value = {"cpu_temp": 49.0, "uptime_s": 110, "soc_power_w": 55.0}
    data = await poll()
    assert data["active_app"].name == "PS5SD"
    assert data["active_app"].model_family == "FLUX.3 Klein"
    assert data["metrics"]["model"] == "FLUX"
    assert data["metrics"]["job_queue_count"] == 2  # excludes the generating job
    assert data["metrics"]["cpu_temp"] == 49.0
    assert data["metrics"]["soc_power_w"] == 55.0
    assert "tokens_generated" not in data["metrics"]
    assert "requests_queued" not in data["metrics"]
    assert "app_memory" not in data["metrics"]
    assert coordinator._model_last == {}
    assert PS5ActiveModelReady.is_on.fget(SimpleNamespace(coordinator=coordinator))
    assert not PS5AppReady.is_on.fget(SimpleNamespace(coordinator=coordinator))

    coordinator.pending = None
    image_client.library.return_value = replace(image, loaded=None, active="moss", switching=True)
    coordinator._app_state.reset_mock()
    data = await poll()
    coordinator._app_state.assert_not_awaited()
    assert "model" not in data["metrics"]
    assert not data["active_app"].model_ready
    assert data["active_app"].loading_model == "MOSS"
    assert PS5Coordinator.status.fget(coordinator) == "PS5SD loading MOSS"

    image_client.library.return_value = replace(image, active="moss", error="Out of memory")
    image_client.job_counts.return_value = None
    data = await poll()
    assert data["active_app"].model == "FLUX"
    assert data["active_app"].model_ready  # PS5SD returned to the previous model
    assert "job_queue_count" not in data["metrics"]
    assert PS5Coordinator.status.fget(coordinator) == "PS5SD: Out of memory"

    image_client.library.return_value = None
    coordinator._app_state.return_value = False, None
    data = await poll()
    assert data["active_app"] is None
    assert "model" not in data["metrics"] and "job_queue_count" not in data["metrics"]
    assert data["metrics"]["soc_power_w"] == 55.0 and "fan_mode" not in data["metrics"]
    assert data["metrics"]["cpu_temp"] == 49.0

    coordinator._app_state.return_value = True, True
    client.fetch_metrics.return_value = {"model": "Qwen", "requests_queued": 0.0}
    data = await poll()
    assert data["active_app"].name == "PS5LM"
    assert data["metrics"]["model"] == "Qwen"
    assert data["metrics"]["job_queue_count"] == 0
