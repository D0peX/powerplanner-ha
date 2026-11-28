"""HA tests: need pytest-homeassistant-custom-component (Python version of the HA release).

Run with the HA venv: `.venv-ha/bin/python -m pytest tests/ha`. Skipped in the core venv.
The integration depends on the recorder, which must be set up before `hass`.
"""

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    yield
