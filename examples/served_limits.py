"""Read an authenticated /v1/models response on stdin and print a client patch."""

import argparse
import json
import sys


def patch(rows, client, output):
    active = [row for row in rows if row.get("status") == "loaded" and not row.get("capability")]
    if len(active) != 1:
        raise ValueError("Expected exactly one loaded chat model")
    row = active[0]
    context = row.get("context_length")
    if type(context) is not int or not 0 < output < context:
        raise ValueError("Choose an output budget below the known served context")
    if client == "openclaw":
        return {"id": row["id"], "contextWindow": context, "maxTokens": output}
    return {row["id"]: {"limit": {"context": context, "output": output}}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", choices=["openclaw", "opencode"])
    parser.add_argument("--output", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(patch(json.load(sys.stdin)["data"], args.client, args.output), indent=2))
