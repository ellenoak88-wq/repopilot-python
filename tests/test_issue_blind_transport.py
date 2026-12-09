"""Exercise the actual Agent tool loop over an anonymised enumeration fixture."""
import json

import httpx

from repopilot.issue_checks import score_catalog


async def test_blind_list_reads_each_catalog_in_the_same_conversation():
    skills=[f"item-{i:02}" for i in range(85)]
    commands=[f"/cmd-{i:02}" for i in range(16)]
    files=[{"path":"catalog.md","content":"、".join(skills)},
           {"path":"commands.md","content":"、".join(commands)}]
    original="请列出示例的全部技能与命令。"
    seq=[("read_file",{"path":"catalog.md","start":1,"end":1}),
         ("read_file",{"path":"commands.md","start":1,"end":1})]
    calls=[]
    def provider(request):
        payload=json.loads(request.content)
        if not calls:
            assert original in str(payload)
            assert "SECRET_ORIGINAL_ANSWER" not in str(payload)
            assert "item-00" not in str(payload)
        calls.append(payload)
        if not seq:
            material = str(payload["messages"])
            assert original in material and all(name in material for name in skills + commands)
            text = "、".join(skills) + " [S1]\n\n" + "、".join(commands) + " [S2]"
            return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})
        name,args=seq.pop(0)
        message={"role":"assistant","tool_calls":[{"type":"function","id":str(len(calls)),"function":{
                "name":name,"arguments":json.dumps(args,ensure_ascii=False)}}]}
        return httpx.Response(200,json={"choices":[{"finish_reason":"stop","message":message}]})
    # Capture the product output independently, outside the agent and the provider.
    from repopilot.agent import ask_agent
    config={"model":"fixture","key":"fixture","base":"https://fixture.invalid","effort":"default"}
    repo={"id":"fixture/public-catalog","sha":"1234","demo":True}
    result=await ask_agent(repo=repo,files=files,question=original,
                           config=config,transport=httpx.MockTransport(provider))
    measured=score_catalog({"技能":set(skills),"命令":set(commands)},result["answer"])
    assert [(s["found"],len(s["extra"]),len(s["duplicates"])) for s in measured.values()] == [(85,0,0),(16,0,0)]
    assert len(calls)==3
