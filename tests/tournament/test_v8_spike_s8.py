"""No-tool review transport contracts (the live S8 gate also checks actual inference)."""
from crypto_trade.tournament.v8 import critic, streams
from crypto_trade.tournament.v8.policy import POLICY


def test_s8_requires_model_max_and_an_empty_capability_inventory():
    info = streams.InitInfo.from_event({"type":"system", "subtype":"init",
        "model":POLICY.agents.model, "effort":"max", "codex_version":"responses-api",
        "cwd":"/work/lane", "permissionMode":"never", "tools":[], "agents":[],
        "skills":[], "plugins":[], "mcp_servers":[]})
    assert critic.review_init_problems(info) == []
    import dataclasses
    for field,value in (("model","other"),("effort","low"),("tools",("exec_command",)),
                        ("skills",("host-skill",)),("agents",("engineer",))):
        assert critic.review_init_problems(dataclasses.replace(info,**{field:value}))
