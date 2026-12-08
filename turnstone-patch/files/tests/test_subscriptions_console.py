"""Tests for the Models > Subscriptions console helpers (subscription bridge sidecar)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from turnstone.console import server as console_server
from turnstone.core.settings_registry import SETTINGS

if TYPE_CHECKING:
    import pytest

    from turnstone.core.storage._sqlite import SQLiteBackend

KEY = "k" * 40


class _Config:
    def __init__(self, **values: Any) -> None:
        self.values = {
            "subscriptions.bridge_url": "http://subbridge:8080",
            "subscriptions.bridge_api_key": KEY,
            "subscriptions.auto_sync": False,
            "subscriptions.context_window": 200000,
            **values,
        }

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    def reload(self) -> None:
        pass


def _state(db: SQLiteBackend | None = None, **values: Any) -> SimpleNamespace:
    return SimpleNamespace(config_store=_Config(**values), auth_storage=db)


def test_settings_registered() -> None:
    assert SETTINGS["subscriptions.bridge_url"].default == ""
    assert SETTINGS["subscriptions.bridge_api_key"].is_secret is True
    assert SETTINGS["subscriptions.auto_sync"].default is False
    assert SETTINGS["subscriptions.context_window"].default == 200000


def test_settings_url_normalized() -> None:
    assert console_server._subscription_settings(
        _state(**{"subscriptions.bridge_url": "http://b:8080/v1/"})
    ) == (
        "http://b:8080",
        KEY,
    )


def test_alias_naming() -> None:
    assert console_server._subscription_alias("chatgpt", "gpt-6.2-sol") == "gpt-6.2-sol-chatgpt"
    assert console_server._subscription_alias("claude", "claude-opus") == "claude-opus-subscription"
    assert console_server._subscription_alias("claude", "a b/c") == "a-b-c-subscription"


def test_create_definitions(db: SQLiteBackend) -> None:
    state = _state(db)
    created, skipped = console_server._create_subscription_definitions(
        db, state, "chatgpt", ["gpt-6.2-sol", "gpt-6-luna"], "admin", "127.0.0.1"
    )
    assert created == ["gpt-6.2-sol-chatgpt", "gpt-6-luna-chatgpt"]
    assert skipped == []
    row = db.get_model_definition_by_alias("gpt-6.2-sol-chatgpt")
    assert row["provider"] == "openai-compatible"
    assert row["base_url"] == "http://subbridge:8080/v1"
    assert row["api_key"] == KEY
    assert row["context_window"] == 200000
    assert row["max_concurrency"] == 2
    assert json.loads(row["capabilities"])["server_compat"] == {"api_surface": "responses"}
    assert row["replay_reasoning_to_model"] is True

    created, skipped = console_server._create_subscription_definitions(
        db, state, "claude", ["claude-sonnet"], "admin", ""
    )
    row = db.get_model_definition_by_alias("claude-sonnet-subscription")
    assert "server_compat" not in json.loads(row["capabilities"])
    assert row["replay_reasoning_to_model"] is False


def test_create_skips_existing_and_dedupes_alias(db: SQLiteBackend) -> None:
    state = _state(db)
    console_server._create_subscription_definitions(
        db, state, "claude", ["claude-opus"], "admin", ""
    )
    created, skipped = console_server._create_subscription_definitions(
        db, state, "claude", ["claude-opus"], "admin", ""
    )
    assert created == []
    assert skipped[0]["reason"] == "already added as claude-opus-subscription"

    # An unrelated definition already owns the alias: the new one gets a suffix.
    db.create_model_definition(
        definition_id="x" * 32,
        alias="claude-haiku-subscription",
        model="something-else",
        provider="openai",
        base_url="https://elsewhere/v1",
        api_key="",
        context_window=0,
    )
    created, _ = console_server._create_subscription_definitions(
        db, state, "claude", ["claude-haiku"], "admin", ""
    )
    assert created == ["claude-haiku-subscription-2"]


def test_sync_off_makes_no_calls(db: SQLiteBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("bridge must not be called when auto-sync is off")

    monkeypatch.setattr(console_server, "_bridge_call", boom)
    app = SimpleNamespace(state=_state(db))
    assert asyncio.run(console_server._subscriptions_sync_once(app)) == []


def test_sync_adds_missing_models(db: SQLiteBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_bridge(state: Any, method: str, path: str, *a: Any, **k: Any) -> tuple[int, Any]:
        assert (method, path) == ("GET", "/admin/models")
        return 200, {"chatgpt": [{"id": "gpt-6.2-sol"}], "claude": [{"id": "claude-opus"}]}

    reloads: list[Any] = []

    async def fake_reload(app: Any) -> None:
        reloads.append(app)

    monkeypatch.setattr(console_server, "_bridge_call", fake_bridge)
    monkeypatch.setattr(console_server, "_reload_models_everywhere", fake_reload)
    app = SimpleNamespace(state=_state(db, **{"subscriptions.auto_sync": True}))
    console_server._create_subscription_definitions(
        db, app.state, "claude", ["claude-opus"], "admin", ""
    )
    added = asyncio.run(console_server._subscriptions_sync_once(app))
    assert added == ["gpt-6.2-sol-chatgpt"]
    assert len(reloads) == 1
    # Nothing new on the second pass: no reload.
    assert asyncio.run(console_server._subscriptions_sync_once(app)) == []
    assert len(reloads) == 1


def test_bridge_call_unconfigured() -> None:
    status, data = asyncio.run(
        console_server._bridge_call(
            _state(**{"subscriptions.bridge_url": ""}), "GET", "/admin/status"
        )
    )
    assert status == 0
    assert "subscriptions.bridge_url" in data["error"]


def test_bridge_error_text() -> None:
    assert console_server._bridge_error_text({"error": {"message": "nope"}}, 400) == "nope"
    assert console_server._bridge_error_text({"error": "flat"}, 400) == "flat"
    assert console_server._bridge_error_text(None, 502) == "bridge returned HTTP 502"


def test_capabilities_follow_bridge_metadata(db: SQLiteBackend) -> None:
    state = _state(db)
    meta = {
        "claude-haiku-4-5-20251001": {"id": "claude-haiku-4-5-20251001", "supports_effort": False},
        "claude-opus-5-5": {"id": "claude-opus-5-5", "supports_effort": True},
    }
    created, _ = console_server._create_subscription_definitions(
        db, state, "claude", list(meta), "admin", "", meta
    )
    assert created == ["claude-haiku-4-5-20251001-subscription", "claude-opus-5-5-subscription"]
    haiku = db.get_model_definition_by_alias("claude-haiku-4-5-20251001-subscription")
    opus = db.get_model_definition_by_alias("claude-opus-5-5-subscription")
    assert json.loads(haiku["capabilities"])["supports_effort"] is False
    assert json.loads(opus["capabilities"])["supports_effort"] is True
