# Copyright: (c) 2026, Marco Wester <marco.wester@sva.de>
# GNU General Public License v3.0+ (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)

import copy
import importlib.util
import io
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlparse

import pytest

from ansible.module_utils import basic


MODULE_PATH = Path(__file__).resolve().parents[4] / "plugins/modules/config_overrides.py"
SPEC = importlib.util.spec_from_file_location("config_overrides_under_test", MODULE_PATH)
config_overrides = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(config_overrides)
BASE_PATH = MODULE_PATH.parents[1] / "module_utils/sentinelone/sentinelone_base.py"
BASE_SPEC = importlib.util.spec_from_file_location("sentinelone_base_under_test", BASE_PATH)
sentinelone_base = importlib.util.module_from_spec(BASE_SPEC)
BASE_SPEC.loader.exec_module(sentinelone_base)

SITE_ID = "site-id"
GROUP_ID = "group-id"
OVERRIDE_ID = "override-id"


class ModuleResult(Exception):
    def __init__(self, result):
        self.result = result


class ModuleFailure(ModuleResult):
    pass


class OverrideAPI:
    def __init__(self):
        self.override = None
        self.writes = []
        self.fail_create = False

    def call(self, module, api_endpoint, http_method="get", **kwargs):
        path = urlparse(api_endpoint).path
        if path.endswith("/accounts"):
            return {"pagination": {"totalItems": 1}, "data": [{"id": "account-id"}]}
        if path.endswith("/sites"):
            return {"pagination": {"totalItems": 1}, "data": {"sites": [{"id": SITE_ID}]}}
        if path.endswith("/groups"):
            return {"pagination": {"totalItems": 1}, "data": [{"id": GROUP_ID}]}
        if http_method.lower() == "get":
            return {"data": [copy.deepcopy(self.override)] if self.override else []}

        body = copy.deepcopy(kwargs.get("body"))
        self.writes.append((http_method, body))
        if http_method == "DELETE":
            assert path.endswith("/" + OVERRIDE_ID)
            self.override = None
            return {"data": {"success": True}}

        assert http_method == "POST"
        data = body["data"]
        allowed = {"config", "description", "osType", "name", "versionOption", "agentVersion", "scope", "site", "group"}
        assert set(data) <= allowed
        scope_key = data["scope"]
        assert data[scope_key] == {"id": GROUP_ID if scope_key == "group" else SITE_ID}
        assert ("site" if scope_key == "group" else "group") not in data
        if self.fail_create:
            module.fail_json(msg=kwargs["error_msg"])
        self.override = copy.deepcopy(data)
        self.override.update(id=OVERRIDE_ID, createdAt="created", updatedAt="updated", responseOnly="metadata")
        self.override[scope_key]["name"] = "response metadata"
        if scope_key == "group":
            self.override["site"] = {"id": SITE_ID, "name": "parent site"}
        return {"data": copy.deepcopy(self.override)}


@pytest.fixture
def api(monkeypatch):
    api = OverrideAPI()
    monkeypatch.setattr(config_overrides.SentineloneConfigOverrides, "api_call", lambda self, *args, **kwargs: api.call(*args, **kwargs))
    return api


@pytest.fixture
def run_module(monkeypatch):
    def exit_json(self, **kwargs):
        raise ModuleResult(kwargs)

    def fail_json(self, **kwargs):
        raise ModuleFailure(kwargs)

    monkeypatch.setattr(basic.AnsibleModule, "exit_json", exit_json)
    monkeypatch.setattr(basic.AnsibleModule, "fail_json", fail_json)

    def run(**kwargs):
        params = dict(console_url="https://example.sentinelone.net", token="secret-token", site_name="Production",
                      name="Test override", os_type="windows")
        params.update(kwargs)
        monkeypatch.setattr(basic, "_load_params", lambda: copy.deepcopy(params))
        try:
            config_overrides.run_module()
        except ModuleFailure:
            raise
        except ModuleResult as result:
            return result.result
        pytest.fail("Module did not exit")

    return run


@pytest.mark.parametrize("scope", [{}, {"group": "Test group"}], ids=["site", "group"])
@pytest.mark.parametrize("state", ["present", "absent"])
def test_recreate_preserves_settings_without_response_metadata(api, run_module, scope, state):
    original_config = {"powershellProtection": False, "nested": {"keep": True, "remove": True, "createdAt": "config value"}}
    params = dict(scope, agent_version="23.1.2", config_override=original_config, description="original")
    assert run_module(**params)["changed"]
    initial_data = copy.deepcopy(api.writes[-1][1]["data"])
    assert initial_data["agentVersion"] == "23.1.2"

    if state == "present":
        params.update(config_override={"powershellProtection": True}, description="updated")
        expected_config = copy.deepcopy(original_config)
        expected_config["powershellProtection"] = True
        initial_data["description"] = "updated"
    else:
        params.update(state="absent", config_override={"nested": {"remove": True}})
        expected_config = copy.deepcopy(original_config)
        del expected_config["nested"]["remove"]

    assert run_module(**params)["changed"]
    assert [method for method, _ in api.writes] == ["POST", "DELETE", "POST"]
    initial_data["config"] = expected_config
    assert api.writes[-1][1] == {"data": initial_data}
    assert not run_module(**params)["changed"]
    assert len(api.writes) == 3


def test_check_mode_does_not_recreate(api, run_module):
    run_module(config_override={"powershellProtection": False})
    before = copy.deepcopy(api.override)
    assert run_module(config_override={"powershellProtection": True}, _ansible_check_mode=True)["changed"]
    assert api.override == before
    assert len(api.writes) == 1


def test_failed_recreation_reports_error_after_delete(api, run_module):
    run_module(config_override={"powershellProtection": False, "preserved": True})
    api.fail_create = True
    with pytest.raises(ModuleFailure) as failure:
        run_module(config_override={"powershellProtection": True})
    message = failure.value.result["msg"]
    assert "The previous config override was deleted" in message
    assert json.dumps(api.writes[-1][1]) in message
    assert api.writes[-1][1]["data"]["config"] == {"powershellProtection": True, "preserved": True}
    assert api.override is None
    assert [method for method, _ in api.writes] == ["POST", "DELETE", "POST"]


@pytest.mark.parametrize("failure_type", ["http", "invalid_json", "timeout", "empty_data"])
def test_creation_errors_include_attempted_body(monkeypatch, failure_type):
    create_body = {"data": {"config": {"nested": {"enabled": True}}, "site": {"id": SITE_ID}}}
    override = config_overrides.SentineloneConfigOverrides.__new__(config_overrides.SentineloneConfigOverrides)
    override.api_endpoint_config_overrides = "https://example.sentinelone.net/web/api/v2.1/config-override"
    override.token = "secret-token"
    monkeypatch.setattr(config_overrides.SentineloneConfigOverrides, "api_call", sentinelone_base.SentineloneBase.api_call)
    monkeypatch.setattr(sentinelone_base.time, "sleep", lambda _: None)

    def fetch_url(module, url, **kwargs):
        assert json.loads(kwargs["data"]) == create_body
        if failure_type == "http":
            error = HTTPError(url, 400, "Bad Request", None, None)
            return error, {"status": 400, "body": b'{"errors": ["invalid"]}'}
        if failure_type == "invalid_json":
            return io.BytesIO(b"invalid"), {"status": 200}
        if failure_type == "timeout":
            return None, {"status": -1, "msg": "connection failed"}
        return io.BytesIO(b'{"data": null}'), {"status": 200}

    class Module:
        def fail_json(self, **kwargs):
            raise ModuleFailure(kwargs)

    monkeypatch.setattr(sentinelone_base, "fetch_url", fetch_url)
    with pytest.raises(ModuleFailure) as failure:
        override.create_config_override(create_body, Module(), replacing=True)

    message = failure.value.result["msg"]
    assert json.dumps(create_body) in message
    assert "previous config override was deleted" in message
    assert "secret-token" not in message
    assert {
        "http": "400 Bad Request",
        "invalid_json": "API response is no valid JSON",
        "timeout": "connection failed",
        "empty_data": "API result was empty",
    }[failure_type] in message
