"""Index all snapshot function definitions with the official SweRankEmbed-Small weights.

Run with the benchmark Python using 'corpus', then with CPU PyTorch + Transformers
5.19 using 'rank'. Offline artifacts are keyed by document and query content.
"""
import argparse
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import time

import numpy as np

WORK = Path("work/retrieval-round")
MODEL = Path("data/models/swerank-small-745d2a0")
REV = "745d2a06103a66d3cfa600aa52fc0d3523010daa"
WEIGHT = "e40687da7f148e684648691facbaa2222503829afb9d21b9b3913034bef14f41"


def corpus():
    from eval.chunk_gold_audit import inputs
    from eval.run_loopforge import read_dataset, write_report
    from repopilot.completion import load_index

    snap, digest, _, _, files = inputs()
    _, cases, _ = read_dataset()
    funcs = load_index(Path("data"),snap["index_version"])
    rows = []
    for p, spans in sorted(funcs.items()):
        lines = files[p].split("\n")
        for a,b,name in sorted(set(spans)):
            rows.append([p,a,b,name,"\n".join(lines[a-1:b])])
    assert rows
    write_report(WORK/"swe-corpus.json", dict(rows=rows,snapshot=snap,dataset=digest,
        questions={c["id"]:c["question"] for c in cases if c["answerable"]}))


def translate():
    from concurrent.futures import ThreadPoolExecutor
    import httpx
    from dotenv import load_dotenv
    from eval.broad_followup import call
    from eval.run_loopforge import write_report
    from repopilot.models import select_model
    load_dotenv(".env")
    data = json.loads((WORK/"swe-corpus.json").read_bytes())
    cfg = select_model("gpt-5.4-mini","low")
    prompt = "Translate only the given repository question into one natural English code search query. Keep all identifiers, numbers, commands and quoted errors exactly. Do not answer, invent identifiers, or add likely answers. Return only the English query."
    def one(item):
        cid,q = item
        with httpx.Client(timeout=120) as client:
            row = call(client,cfg,prompt,q,"",750,cid+"-swe-translate")
        return cid,dict(text=row["text"],input=row["usage"]["input_tokens"],output=row["usage"]["output_tokens"])
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows=dict(pool.map(one,data["questions"].items()))
    write_report(WORK/"swe-english.json",dict(dataset=data["dataset"],revision=REV,rows=rows,model=cfg["model"]))


def rank(english=False):
    torch = import_module("torch")
    transformers = import_module("transformers")

    started = time.perf_counter()
    torch.set_num_threads(6)
    torch.set_num_interop_threads(1)
    native = WORK/"swe-native"
    native.mkdir(exist_ok=True)
    weights = next((p for p in [WORK/"swe-complete.safetensors", MODEL/"model.safetensors"]
                    if p.exists() and p.stat().st_size == 273474944 and hashlib.sha256(p.read_bytes()).hexdigest()==WEIGHT),None)
    if weights is None:
        raise ValueError("Pinned weights unavailable or incomplete")
    link = native/"model.safetensors"
    if not link.exists():
        os.link(weights,link)
    cfg = transformers.NomicBertConfig(hidden_size=768, num_hidden_layers=12, num_attention_heads=12,
                          intermediate_size=3072, max_position_embeddings=8192,
                          rope_parameters={"rope_type":"default","rope_theta":1000.0},layer_norm_eps=1e-12)
    cfg.save_pretrained(native)
    model,info = transformers.NomicBertModel.from_pretrained(native, config=cfg, add_pooling_layer=False,
                                dtype=torch.float32,local_files_only=True,output_loading_info=True)
    if any(info.get(k) for k in ("missing_keys","unexpected_keys","mismatched_keys","error_msgs")):
        raise ValueError(str(info)[:2000])
    model.eval()
    tokenizer = transformers.AutoTokenizer.from_pretrained(str(MODEL),local_files_only=True,trust_remote_code=False)
    quantize_dynamic = import_module("torch.ao.quantization").quantize_dynamic
    model = quantize_dynamic(model, {torch.nn.Linear},dtype=torch.qint8)
    raw = (WORK/"swe-corpus.json").read_bytes()
    data = json.loads(raw)
    rows = data["rows"]
    spec = f"{REV}:cls:128:int8:{torch.__version__}:{transformers.__version__}"
    key = hashlib.sha256(raw+spec.encode()).hexdigest()[:18]
    cache = WORK/f"swe-vectors-{key}"
    cache.mkdir(exist_ok=True)
    def encode(inputs):
        with torch.inference_mode():
            vec = model(**inputs).last_hidden_state[:,0]
            return torch.nn.functional.normalize(vec,dim=-1).numpy()
    # Preserve code text as the document, with path and symbol name as context.
    docs = [f"{p} {name}\n{body}" for p,a,b,name,body in rows]
    encoded = tokenizer(docs,truncation=True,max_length=128,padding=False,verbose=False)
    order = sorted(range(len(docs)),key=lambda i:len(encoded["input_ids"][i]))
    vecs = np.empty((len(rows),768),np.float32)
    for offset in range(0,len(order),96):
        indices = order[offset:offset+96]
        file = cache/f"{offset}.npy"
        if not file.exists():
            mini = [{k:v[i] for k,v in encoded.items()} for i in indices]
            vec = encode(tokenizer.pad(mini,padding=True,return_tensors="pt"))
            tmp = file.with_suffix(".tmp.npy")
            np.save(tmp,vec)
            os.replace(tmp,file)
        vecs[indices] = np.load(file)
        if offset%960==0:
            print(offset+len(indices),"/",len(order),round(time.perf_counter()-started,1),flush=True)
    questions = data["questions"]
    if english:
        translated = json.loads((WORK/"swe-english.json").read_bytes())
        assert translated["dataset"]==data["dataset"] and translated["rows"].keys()==questions.keys()
        questions = {cid:translated["rows"][cid]["text"] for cid in questions}
    query = ["Represent this query for searching relevant code: "+q for q in questions.values()]
    qvec = encode(tokenizer(query,truncation=True,max_length=512,padding=True,return_tensors="pt"))
    scores = qvec @ vecs.T
    ranks = {cid:[rows[i][:3] for i in np.argsort(-sc,kind="stable")[:50]] for cid,sc in zip(questions,scores)}
    out = dict(revision=REV,sha256=WEIGHT,snapshot=data["snapshot"],dataset=data["dataset"],
               indexed=len(rows),spec=spec,elapsedSeconds=time.perf_counter()-started,ranks=ranks)
    out_file = WORK/("swe-ranks-en.json" if english else "swe-ranks.json")
    tmp = out_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(out,ensure_ascii=False),encoding="utf8")
    os.replace(tmp,out_file)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("stage",choices=["corpus","rank","translate","rank-en"])
    stage=parser.parse_args().stage
    if stage=="corpus":
        corpus()
    elif stage=="translate":
        translate()
    else:
        rank(english=stage=="rank-en")
