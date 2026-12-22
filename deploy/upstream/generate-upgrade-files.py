"""Generate unapproved drafts in the private Git directory."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from sub2api_upgrade import main

if __name__ == "__main__":
    main(["generate", *sys.argv[1:]])
