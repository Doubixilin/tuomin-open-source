"""Seed the isolated screenshot instance with synthetic demo data only."""
import json, os, re, sys, urllib.request
from pathlib import Path
sys.path.insert(0, "src")
N = Path(sys.argv[1]); data = N / "manual-data"
base = (data / "instance.url").read_text().strip().removesuffix("/ui/")
token = (data / "admin-token").read_text().strip()

def call(method, path, body=None, raw=None):
    payload = raw if raw is not None else (json.dumps(body, ensure_ascii=False).encode() if body is not None else None)
    req = urllib.request.Request(base + path, data=payload, method=method, headers={"x-tuomin-admin-token": token, "Content-Type": "application/octet-stream" if raw is not None else "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r: return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b"{}")

entries = json.load(open("demo/synthetic-dictionary.json")) + [
    {"canonical_value": "虚构星橙工程有限公司", "label": "ORG", "aliases": ["星橙工程", "星橙公司"]},
    {"canonical_value": "滨江示范园区改造项目", "label": "PROJECT", "aliases": ["滨江项目"]},
    {"canonical_value": "虚构海岳建材有限公司", "label": "SUPPLIER", "aliases": ["海岳建材"]},
]
print("import", call("POST", "/admin/apps/workbench/dictionary/import", {"format": "json", "content": json.dumps(entries, ensure_ascii=False), "dry_run": False})[1].get("counts"))
(data / "dictionaries" / "review.json").write_text("[]", encoding="utf-8")
print("app", call("PUT", "/admin/apps/contract_review", {"name": "合同评审助手", "profile": "contract_review", "dictionary": str(data / "dictionaries" / "review.json")})[0])
from tuomin_gateway.file_redact import http_post, redact_file
post = http_post(base, token)
out = N / "manual-out"; out.mkdir(exist_ok=True)
tasks = {}
memo = N / "manual-in" / "采购备忘.txt"; memo.parent.mkdir(exist_ok=True)
memo.write_text("采购备忘：本周与虚构北辰物流有限公司确认运输方案，对接人周若川，送货地址为市滨湖区青石路 88 号。\n", encoding="utf-8")
for src in (Path("demo/samples/synthetic-register.xlsx"), Path("demo/samples/synthetic-contract.docx"), memo):
    r = redact_file(src, post=post, app_id="workbench", out_dir=out)
    print("redact", src.name, r["status"], r["message"], r["label_counts"]); tasks[src.name] = r["task_id"]
from tuomin_gateway.agent_setup import load_agent_tokens
from tuomin_gateway.mcp_stdio import AgentGateway
t = load_agent_tokens(data)
g = AgentGateway(base, t["redact"], t["namespace"], session=True)
a = g.redact_text("agent", "请审阅：虚构星橙工程有限公司与虚构云帆技术有限公司签订的合同 DEMO-2026-001，联系人许星舟，电话 13800138000。")
b = g.redact_text("agent", "补充：星橙工程的付款节点延后 30 天，由林月禾确认。")
print("agent", a["status"], a["masked_text"]); print("agent2", b["masked_text"])
print("workbuddy app", call("POST", "/admin/integrations/workbuddy/app", {"app_id": "wb_project"})[0])
print("codex install", call("POST", "/admin/agents/codex/install", {"with_skill": True})[0])
st, m = call("POST", f"/api/v1/documents/{tasks['synthetic-contract.docx']}/mapping", {})
mapping = {e["placeholder"]: (e["label"], e["original_value"]) for e in m.get("entries", [])}
print("contract placeholders", list(mapping.items())[:12])
# "AI 新做的文件": a PPT the AI made from the redacted register (xlsx task). <CONTRACT_ID_002> only exists in
# that task, so it is the one recommended candidate; one placeholder uses full-width brackets (a variant to confirm).
import io, zipfile
from xml.sax.saxutils import escape
P = "http://schemas.openxmlformats.org/presentationml/2006/main"; A = "http://schemas.openxmlformats.org/drawingml/2006/main"
R = "http://schemas.openxmlformats.org/package/2006/relationships"
lines = ["合同台账要点（AI 整理）", "<ORG_001> 与 <ORG_002>：合同 <CONTRACT_ID_001>、<CONTRACT_ID_002> 均在履行中",
         "项目负责人：<PERSON_001>；商务对接：＜PERSON_002＞", "建议：<CONTRACT_ID_002> 下月到期，请提前安排续签"]
body = "".join(f"<a:p><a:r><a:t>{escape(t)}</a:t></a:r></a:p>" for t in lines)
derived = N / "manual-in" / "合同台账汇报（AI 生成）.pptx"
with zipfile.ZipFile(derived, "w", zipfile.ZIP_DEFLATED) as z:
    z.writestr("[Content_Types].xml", '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
    z.writestr("_rels/.rels", f'<Relationships xmlns="{R}"/>')
    z.writestr("ppt/presentation.xml", f'<p:presentation xmlns:p="{P}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>')
    z.writestr("ppt/_rels/presentation.xml.rels", f'<Relationships xmlns="{R}"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/></Relationships>')
    z.writestr("ppt/slides/slide1.xml", f'<p:sld xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/><a:lstStyle/>{body}</p:txBody></p:sp></p:spTree></p:cSld></p:sld>')
json.dump({"derived_file": str(derived), "tasks": tasks, "agent_masked": [a["masked_text"], b["masked_text"]], "session": a["session_id"], "mapping": mapping}, open(N / "manual-seed.json", "w"), ensure_ascii=False, indent=1)
