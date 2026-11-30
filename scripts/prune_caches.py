# wgodot-changes::file
import json
import os
import subprocess


for prefix in (os.environ["DEPENDENCY_PREFIX"], os.environ["OBJECT_PREFIX"]):
    result = subprocess.run(
        ["gh", "cache", "list", "--key", prefix, "--ref", os.environ["GITHUB_REF"],
         "--limit", "100", "--json", "id,key,createdAt"],
        check=True, capture_output=True, text=True,
    )
    caches = sorted(json.loads(result.stdout), key=lambda item: item["createdAt"], reverse=True)
    for cache in caches[2:]:
        subprocess.run(["gh", "cache", "delete", str(cache["id"])], check=True)
