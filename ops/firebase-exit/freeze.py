"""The rules of the day of the switch: the app's own firestore.rules, with the writes of moved accounts denied.

    python freeze.py RULES UID [UID ...] > frozen.rules

BEFORE the last export: deploy the output, then export. From then on Firestore cannot change for these users: an old build
still reads, and every write, a queued one of an offline phone too, is refused. Other users notice nothing.
Rules do not bind the backend: the nightly job of the image of that day wrote emojis and pictures there, so
BACKFILL_COLLECTIONS= stays empty from the export on. The uids are personal: the output goes to the project and never into a repository.
Taking it back is deploying the app's own rules again.
"""
import re
import sys
from pathlib import Path


def freeze(rules: str, uids: list) -> str:
    if not uids or not all(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", uid) for uid in uids):
        raise ValueError("uids")
    lines, writing = [], 0
    for line in rules.splitlines():
        # `read, write` is one rule for both: it becomes two.
        both = re.fullmatch(r"(\s*)allow read, write: if isOwner\(uid\);", line)
        if both:
            lines += [f"{both[1]}allow read: if isOwner(uid);", f"{both[1]}allow write: if isOwner(uid) && !hasMoved(uid);"]
            writing += 1
        elif re.match(r"\s*allow (create|update|delete|write): if isOwner\(uid\)", line):
            lines.append(line.replace("isOwner(uid)", "isOwner(uid) && !hasMoved(uid)", 1))
            writing += 1
        else:
            lines.append(line)
    text = "\n".join(lines) + "\n"
    # What this did not understand must not go out: each `allow` that is not a read names hasMoved, or allows nobody.
    allows = re.findall(r"allow ([a-z, ]+):\s*if ([^;]+);", text)
    if not writing or any(what.strip() != "read" and "!hasMoved(uid)" not in rule and rule.strip() != "false" for what, rule in allows):
        raise ValueError("a rule of another shape")
    names = ", ".join(f"'{uid}'" for uid in uids)
    helper = f"    function hasMoved(uid) {{\n      return uid in [{names}];\n    }}\n\n"
    head = "    function isOwner(uid) {"
    if text.count(head) != 1:
        raise ValueError("no isOwner")
    return text.replace(head, helper + head)


if __name__ == "__main__":
    print(freeze(Path(sys.argv[1]).read_text(), sys.argv[2:]), end="")
