"""DeepSeek Harness 0.3 offers its models as grouped session options whose values are JSON pairs (its dsh-acp package)."""

from ma_worker.adapters.acp_adapter import AcpAdapter

OPTIONS = [
    {"id": "model", "name": "Model", "category": "model", "type": "select",
     "currentValue": '["deepseek-official","deepseek-v4-pro"]',
     "options": [{"group": "deepseek-official", "name": "DeepSeek", "options": [
         {"value": '["deepseek-official","deepseek-v4-pro"]', "name": "DeepSeek V4 Pro"},
         {"value": '["deepseek-official","deepseek-flash"]', "name": "DeepSeek Flash"},
     ]}]},
    {"id": "reasoning_effort", "name": "Reasoning effort", "category": "thought_level", "type": "select",
     "currentValue": "default", "options": [{"value": "default", "name": "Provider default"}, {"value": "high", "name": "High"}]},
]


def test_its_models_and_efforts_are_read():
    option, offered, current = AcpAdapter._model_option(OPTIONS)
    assert option == "model" and current == offered[0] == '["deepseek-official","deepseek-v4-pro"]'
    assert offered[1] == '["deepseek-official","deepseek-flash"]'
    assert AcpAdapter._levels(OPTIONS) == ["high"]
