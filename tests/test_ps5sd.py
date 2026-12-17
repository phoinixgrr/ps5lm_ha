"""PS5SD library and model switching through the Home Assistant selectors."""

from __future__ import annotations

import io
import json
import urllib.error
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.ps5_launcher import PS5Coordinator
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
    coordinator.data = {"metrics": {"model": "Ornith"}}
    await refresh(model)
    assert app.current_option == "PS5LM"
    assert model.options == ["Ornith"]
    assert model.current_option == "Ornith"

    coordinator.data["ps5sd"] = PS5SDLibrary({"FLUX": "flux", "MOSS": "moss"}, "flux")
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

    coordinator.data = {"metrics": {"model": "Qwen"}}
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
        _app_state=AsyncMock(return_value=(True, False)), ps5sd=SimpleNamespace(library=lambda: image),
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
