"""Create (if needed) and upload the Hugging Face Space from deploy/space/.

Usage: python deploy/upload_space.py <user>/<space-name> [--public] [--static]
  --static uploads deploy/static/ as a free static Space (no server); default is the Docker app in deploy/space/.
Needs `hf auth login` done beforehand. The Space starts private unless --public is given.
"""
import sys
from pathlib import Path
from huggingface_hub import HfApi

repo_id = sys.argv[1]
private = "--public" not in sys.argv
static = "--static" in sys.argv
folder = Path(__file__).parent / ("static" if static else "space")

api = HfApi()
api.create_repo(repo_id, repo_type="space", space_sdk="static" if static else "docker", private=private, exist_ok=True)
# Files on the Space that no longer exist locally get deleted, so the Space mirrors the folder.
local = {str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file()}
try:
    remote = set(api.list_repo_files(repo_id, repo_type="space"))
except Exception:
    remote = set()
stale = sorted(remote - local - {".gitattributes"})
if stale:
    print(f"removing {len(stale)} old file(s):", ", ".join(stale[:8]), "..." if len(stale) > 8 else "")
info = api.upload_folder(
    repo_id=repo_id, repo_type="space", folder_path=str(folder),
    delete_patterns=stale or None,
    ignore_patterns=["*.pkl", "**/__pycache__/**", ".DS_Store"],
    commit_message="Deploy Delhi Bus Crowding Planner",
)
print("uploaded:", info.commit_url if hasattr(info, "commit_url") else info)
print("space:", f"https://huggingface.co/spaces/{repo_id}")
