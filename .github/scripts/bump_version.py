#!/usr/bin/env python3
import os
import re
import sys
from pathlib import Path


def parse_version(tag: str):
    tag = tag.strip().lstrip("v")
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:-([a-zA-Z]+)(?:\.(\d+))?)?$", tag)
    if not m:
        return 0, 1, 0, None, 0
    maj, min_, pat, pre_name, pre_num = m.groups()
    return int(maj), int(min_), int(pat), pre_name, int(pre_num or 1) if pre_name else 0


def bump_version(last_tag: str, bump_req: str, commits: str) -> str:
    maj, min_, pat, pre_name, pre_num = parse_version(last_tag)
    bump = bump_req or "auto"

    if bump == "auto":
        if pre_name:
            bump = pre_name
        elif re.search(r"BREAKING CHANGE|^[a-z]+(\([^)]+\))?!:", commits, re.M):
            bump = "major"
        elif re.search(r"^feat(\([^)]+\))?:", commits, re.M):
            bump = "minor"
        else:
            bump = "patch"

    if bump == "major":
        maj += 1
        pre_name = None
        pre_num = 0
    elif bump == "minor":
        min_ += 1
        pre_name = None
        pre_num = 0
    elif bump == "patch":
        pat += 1
        pre_name = None
        pre_num = 0
    elif bump in ("alpha", "beta", "rc"):
        if pre_name == bump:
            pre_num += 1
        else:
            if not pre_name:
                pat += 1
            pre_name = bump
            pre_num = 1
    elif bump == "release":
        if not pre_name:
            pat += 1
        pre_name = None
        pre_num = 0
    else:
        pat += 1

    if pre_name:
        return f"v{maj}.{min_}.{pat}-{pre_name}.{pre_num}"
    return f"v{maj}.{min_}.{pat}"


def update_project_files(new_ver: str):
    ver = new_ver.lstrip("v")
    targets = [
        ("pyproject.toml", r'(?m)^version\s*=\s*"[^"]+"', f'version = "{ver}"'),
        ("vazir/__init__.py", r'(?m)^__version__\s*=\s*"[^"]+"', f'__version__ = "{ver}"'),
    ]
    for rel_path, pattern, replacement in targets:
        p = Path(rel_path)
        if p.is_file():
            content = p.read_text(encoding="utf-8")
            updated, count = re.subn(pattern, replacement, content, count=1)
            if count:
                p.write_text(updated, encoding="utf-8")


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "compute"
    if mode == "compute":
        last_tag = os.environ.get("LAST_TAG", "")
        bump_req = os.environ.get("REQ_BUMP", "auto")
        commits = os.environ.get("COMMITS", "")
        next_tag = bump_version(last_tag, bump_req, commits)
        print(next_tag)
    elif mode == "apply":
        new_tag = os.environ.get("NEW_TAG", "")
        if not new_tag:
            sys.exit("NEW_TAG environment variable is required")
        update_project_files(new_tag)
    else:
        sys.exit(f"Unknown mode: {mode}")


if __name__ == "__main__":
    main()
