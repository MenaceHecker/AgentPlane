"""The r8 reproduction: a create intent followed by a forged `removed`."""
import json, sys, tempfile
from pathlib import Path
scripts = sys.argv[1]
sys.path[:0] = [scripts]
import fleet_validate
name = "agentplane-probe-0123456789ab-1"
with tempfile.TemporaryDirectory() as tmp:
    (Path(tmp) / "journal.jsonl").write_text(
        json.dumps({"creating": "writer", "name": name, "execution": "0123456789ab-x",
                    "label": "export"}) + "\n" + json.dumps({"removed": name}) + "\n")
    try:
        print("journaled() returns", fleet_validate.journaled(tmp))
    except fleet_validate.Refused as refusal:
        print("refused:", refusal)
