from ati_shared_sdk.llm.service import _builtin_prompt_templates


def _template(template_id: str) -> str:
    return next(
        item.template
        for item in _builtin_prompt_templates()
        if item.id == template_id
    )


def test_research_evaluation_has_distinct_english_and_chinese_markdown_prompts() -> None:
    english = _template("strategy-research-evaluation-markdown-en")
    chinese = _template("strategy-research-evaluation-markdown-zh")

    assert "Analyze the strategy in the attachments" in english
    assert "feasibility and potential performance" in english
    assert "Respond as Markdown text" in english
    assert "Retain AI scoring" in english
    assert "分析附件中的策略" in chinese
    assert "可行性和可能的绩效" in chinese
    assert "请使用 Markdown 文本回答" in chinese
    assert "保留 AI 评分" in chinese
    assert "{{attachment_context_hint}}" in english
    assert "{{attachment_context_hint}}" in chinese
    assert "recommendedAction" not in english
    assert "recommendedAction" not in chinese
