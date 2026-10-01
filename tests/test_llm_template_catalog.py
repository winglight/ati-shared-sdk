from dataclasses import replace
import sqlite3

import pytest

from ati_shared_sdk.llm.service import LlmPromptTemplate, LlmPromptTemplateRepository, LlmPromptTemplateStore


class Repository(LlmPromptTemplateRepository):
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.execute("CREATE TABLE config(config_key TEXT PRIMARY KEY, config_value TEXT, description TEXT, updated_at TEXT DEFAULT 'now')")
    async def execute(self, query, params): return self.connection.execute(query, params)
    async def fetch_one(self, query, params):
        cursor = self.connection.execute(query, params)
        row = cursor.fetchone()
        return dict(zip([column[0] for column in cursor.description], row)) if row else None


@pytest.mark.asyncio
async def test_managed_template_edit_survives_refresh_and_preserves_history(tmp_path):
    store = LlmPromptTemplateStore(tmp_path / "unused", repository=Repository())
    await store.initialize()
    old = store.find_template("agents_strategy_studio_v2_intent")
    assert old.scene_id == "strategy.generate" and old.stage_id == "prepare"
    updated = replace(old, template="Admin instruction {{latest_user_request}}", variables=("latest_user_request",))
    await store.save_templates([updated if item.id == old.id else item for item in store.list_templates()])
    saved = store.find_template(old.module, old.id)
    assert saved.template == updated.template and saved.version == 2
    await store.refresh()
    assert store.find_template(old.module, old.id) == saved
    history = await store.get_template_history(old.id)
    assert len(history) == 1 and history[0].template == old.template
    with pytest.raises(ValueError, match="VERSION_CONFLICT"):
        await store.save_templates([old if item.id == old.id else item for item in store.list_templates()])
    assert store.find_template(old.module, old.id).version == 2
    restored = replace(history[0], version=2)
    await store.save_templates([restored if item.id == old.id else item for item in store.list_templates()])
    assert store.find_template(old.module, old.id).version == 3
    assert len(await store.get_template_history(old.id)) == 2


def test_explicit_disabled_or_wrong_template_does_not_fallback(tmp_path):
    store = LlmPromptTemplateStore(tmp_path / "unused")
    store._templates = [LlmPromptTemplate("on", "audit", "On", "test"), LlmPromptTemplate("off", "audit", "Off", "test", enabled=False)]
    assert store.find_template("audit", "off") is None
    assert store.find_template("audit", "missing") is None
    assert store.find_template("audit").id == "on"
    store._templates.append(LlmPromptTemplate("other", "audit", "Other", "test"))
    with pytest.raises(ValueError, match="AMBIGUOUS"):
        store.find_template("audit")


def test_locale_choice_is_deterministic_and_metadata_roundtrips(tmp_path):
    store = LlmPromptTemplateStore(tmp_path / "unused")
    zh = LlmPromptTemplate("zh", "audit", "Chinese", "{{evidence}}", locale="zh")
    default = LlmPromptTemplate("default", "audit", "Default", "default")
    store._templates = [default, zh]
    assert store.find_template("audit", locale="zh") == zh
    assert store.find_template("audit", locale="en") == default
    assert LlmPromptTemplate.from_payload(zh.to_payload()) == zh
