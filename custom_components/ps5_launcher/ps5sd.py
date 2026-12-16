"""Blocking client for PS5SD's title-local model API."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field

from .ps5client import PS5Error

MODELS_PATH = "/ps5sd/v1/app/models"
SWITCH_TIMEOUT = 420


@dataclass
class PS5SDLibrary:
    """A snapshot of the installed, loadable models and current selection."""

    models: dict[str, str] = field(default_factory=dict)  # display label -> API id
    loaded: str | None = None
    switching: bool = False
    error: str | None = None

    @property
    def loaded_label(self) -> str | None:
        return next((label for label, model_id in self.models.items() if model_id == self.loaded), self.loaded)


class PS5SDClient:
    def __init__(self, host: str, api_key: str = "") -> None:
        authority = f"[{host}]" if ":" in host and not host.startswith("[") else host
        self.base_url = f"http://{authority}:7860"
        self.ready_url = f"{self.base_url}/ps5sd/v1/auth"
        self.api_key = api_key.replace(" ", "").replace("-", "")

    def _request(self, path: str, data: dict | None = None) -> dict:
        headers = {"Accept": "application/json"}
        body = None
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode()
        request = urllib.request.Request(self.base_url + path, data=body, headers=headers)
        with urllib.request.urlopen(request, timeout=3) as response:  # noqa: S310 (configured console)
            return json.load(response)

    def library(self) -> PS5SDLibrary | None:
        """Return None if PS5SD is unreachable. A locked app is still running."""
        try:
            data = self._request(MODELS_PATH)
        except urllib.error.HTTPError as err:
            if err.code in (401, 403):
                return PS5SDLibrary(error="Check the PS5SD API key in the integration options")
            return None
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            return None

        loaded = data.get("loaded") or None
        entries = [
            (model.get("name") or model["id"], model["id"])
            for model in data["models"]
            if isinstance(model, dict) and model.get("id")
            and (model["id"] == loaded or not model.get("missing"))
            and model.get("kind") != "part"
            and not model.get("part")
            and (model.get("format") or {}).get("loads") is not False
        ]
        names = Counter(name for name, _ in entries)
        models = {
            (name if names[name] == 1 else f"{name} ({model_id})"): model_id
            for name, model_id in sorted(entries, key=lambda entry: (entry[0].casefold(), entry[1]))
        }
        error = data.get("load_error")
        message = error.get("message") if isinstance(error, dict) else None
        return PS5SDLibrary(models, loaded, bool(data.get("switching")), message)

    def switch_model(self, model_id: str) -> None:
        """Change models in PS5SD and wait for confirmation that the requested model loaded."""
        try:
            self._request(f"{MODELS_PATH}/active", {"id": model_id})
        except urllib.error.HTTPError as err:
            raise PS5Error(f"PS5SD refused to switch models (HTTP {err.code})") from err
        except (OSError, ValueError) as err:
            raise PS5Error("PS5SD did not accept the model switch") from err

        deadline = time.monotonic() + SWITCH_TIMEOUT
        while time.monotonic() < deadline:
            library = self.library()
            if library and not library.switching:
                if library.error:
                    raise PS5Error(library.error)
                if library.loaded == model_id:
                    return
            time.sleep(2)
        raise PS5Error(f"PS5SD did not confirm that {model_id} loaded")
