"""
NRDC R2C — Matchmaking API service.
  embed (bge) -> pgvector top-k (Supabase) -> [optional] LLM re-rank/explain (agents).

Run:  pip install fastapi uvicorn sentence-transformers psycopg2-binary
      uvicorn service.main:app --host 0.0.0.0 --port 8004

Endpoints:
  GET  /health
  GET  /problems                     list registered problems
  GET  /companies                    list companies
  POST /match  {problem_ref|problem_statement, top_n=10, explain=false}
       -> ranked papers (and a short 'why it fits' if explain=true and an LLM key is set)
"""
import os
os.environ.setdefault("USE_TF", "0"); os.environ.setdefault("USE_FLAX", "0")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
import sys, json
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "supabase"))

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from typing import Optional
import psycopg2
from psycopg2.extras import RealDictCursor
from sentence_transformers import SentenceTransformer
from load import db_params   # reuse the .env parser

MODEL = "BAAI/bge-base-en-v1.5"
QPREFIX = "Represent this sentence for searching relevant passages: "

app = FastAPI(title="NRDC R2C Matchmaking API")
_model = None
def model():
    global _model
    if _model is None:
        _model = SentenceTransformer(MODEL)
    return _model
def db():
    return psycopg2.connect(**db_params(), cursor_factory=RealDictCursor)

class MatchReq(BaseModel):
    problem_ref: Optional[str] = None
    problem_statement: Optional[str] = None
    top_n: int = 10
    explain: bool = False

@app.get("/health")
def health():
    return {"status": "ok", "model": MODEL}

@app.get("/problems")
def problems():
    with db() as c, c.cursor() as cur:
        cur.execute("select problem_ref, company_id, problem_statement, sub_domain from problems order by problem_ref")
        return cur.fetchall()

@app.get("/companies")
def companies():
    with db() as c, c.cursor() as cur:
        cur.execute("select company_id_local, legal_name, company_tier, domains from companies order by company_id_local")
        return cur.fetchall()

def llm_explain(problem, papers):
    """Optional: uses an LLM if a key is set (the AI-team 'why it fits' agent). Else returns None."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=key)
        lst = "\n".join(f"- {p['seed_ref']}: {p['title']}" for p in papers)
        msg = client.messages.create(
            model="claude-opus-4-8", max_tokens=600,
            messages=[{"role": "user", "content":
                f"Company problem: {problem}\n\nCandidate papers:\n{lst}\n\n"
                "For each paper give ONE sentence on why it fits this problem. Return JSON "
                '{"explanations":[{"seed_ref":"..","why":".."}]}.'}])
        txt = msg.content[0].text
        return json.loads(txt[txt.find("{"):txt.rfind("}")+1]).get("explanations")
    except Exception as e:
        return [{"error": str(e)}]

@app.post("/match")
def match(req: MatchReq):
    if not req.problem_ref and not req.problem_statement:
        raise HTTPException(400, "provide problem_ref or problem_statement")
    with db() as c, c.cursor() as cur:
        if req.problem_ref:
            cur.execute("select * from match_papers_by_problem(%s, %s)", (req.problem_ref, req.top_n))
            problem_text = None
            cur2 = c.cursor()
            cur2.execute("select problem_statement from problems where problem_ref=%s", (req.problem_ref,))
            row = cur2.fetchone(); problem_text = row["problem_statement"] if row else req.problem_ref
        else:
            vec = model().encode([QPREFIX + req.problem_statement], normalize_embeddings=True)[0].tolist()
            cur.execute("select * from match_papers_by_vector(%s::vector, %s)", (vec, req.top_n))
            problem_text = req.problem_statement
        papers = cur.fetchall()
    result = {"problem": problem_text, "count": len(papers), "matches": papers}
    if req.explain:
        result["explanations"] = llm_explain(problem_text, papers)
    return result
