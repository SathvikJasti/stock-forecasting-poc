"""Check 1: call MODEL_FLASH and MODEL_PRO once via the google-genai SDK on Vertex AI."""
import sys
from google import genai
from _common import CFG, credentials

loc = CFG["model_location"]
client = genai.Client(vertexai=True, project=CFG["project"], location=loc, credentials=credentials())
ok = True
for key, model in CFG["models"].items():
    try:
        r = client.models.generate_content(model=model, contents="Reply with exactly: OK")
        print(f"[PASS] {key} = {model} @ {loc}: {r.text.strip()!r}")
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"[FAIL] {key} = {model} @ {loc}: {e}")
sys.exit(0 if ok else 1)
