"""One-request probe: does a Responses API gateway return verifiable web citations?

Run from the repository root with your gateway key (never commit it):

    set HAIMAKER_KEY=hm-...        (Windows cmd)
    python probe_gateway_responses.py
    python probe_gateway_responses.py openai/gpt-5.4-pro

Exit code 0 means the Home brief will accept this gateway; 1 means the gateway
serves responses without native search citations (briefs stay withheld); 2 means
the request itself failed. Prints only response metadata, never your key.
"""
import json
import os
import sys
import time

import requests

GATEWAY = "https://api.haimaker.ai/v1"
MODEL = sys.argv[1] if len(sys.argv) > 1 else "openai/gpt-5.5-pro"


def main():
    key = (os.environ.get("HAIMAKER_KEY") or "").strip()
    if not key:
        print("Set the HAIMAKER_KEY environment variable first.")
        return 2
    payload = {"model": MODEL, "store": False, "max_output_tokens": 1000,
               "input": "In one sentence: what happened in crypto markets in the last 24 hours?",
               "tools": [{"type": "web_search", "search_context_size": "medium"}],
               "tool_choice": "required"}
    started = time.time()
    try:
        with requests.Session() as client:
            client.trust_env = False
            response = client.post(GATEWAY+"/responses", headers={"Authorization": "Bearer "+key},
                                   json=payload, timeout=(4, 90))
    except Exception as exc:
        print("Request failed:", type(exc).__name__)
        return 2
    print(f"HTTP {response.status_code} in {time.time()-started:.1f}s")
    if response.status_code != 200:
        print(response.text[:500])
        return 2
    body = response.json()
    searches = [item for item in body.get("output", []) if item.get("type") == "web_search_call"]
    annotations = [a for item in body.get("output", []) if item.get("type") == "message"
                   for part in item.get("content", []) if part.get("type") == "output_text"
                   for a in part.get("annotations", []) if a.get("type") == "url_citation"]
    print(f"web_search_call items: {len(searches)} "
          f"(completed: {sum(1 for s in searches if s.get('status') == 'completed')})")
    print(f"url_citation annotations: {len(annotations)}")
    for a in annotations[:5]:
        print("  -", a.get("url"))
    if not annotations:
        print("\nNo native citations: this gateway cannot serve verified Home briefs.")
        print("pyPTA will keep withholding the summary (fail closed).")
        return 1
    print("\nNative citations present: the gateway can serve verified Home briefs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
