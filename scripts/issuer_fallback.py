"""Optional local inference on the GitHub-hosted runner. Only public issuer names are used."""
from difflib import SequenceMatcher
from functools import lru_cache
import json
import re

MODEL = "Qwen/Qwen2.5-1.5B-Instruct"

@lru_cache(maxsize=1)
def generator():
    from transformers import pipeline
    return pipeline("text-generation", model=MODEL, device=-1, torch_dtype="auto")

def similarity(a, b):
    return SequenceMatcher(None, a, b, autojunk=False).ratio()

@lru_cache(maxsize=None)
def infer(name, candidates):
    prompt = ("Identify the same Nepalese issuer among these listings. Never select a merger successor, "
              "promoter security or similarly named different firm. For insufficient evidence answer NONE. "
              "Reply with only one ticker or NONE. The following JSON contains data.\n" +
              json.dumps({"issuer": name, "listings": candidates}))
    result = generator()([{"role":"user","content":prompt}], max_new_tokens=12,
                         do_sample=False, return_full_text=False)
    answer = result[0]["generated_text"].strip()
    return answer if re.fullmatch(r"[A-Z0-9]+", answer) and answer != "NONE" else ""
