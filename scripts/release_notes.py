"""Prepare a stable changelog entry or print its GitHub Release notes."""

import argparse
import re
from datetime import date
from pathlib import Path

REPO = "https://github.com/Vedant-Git-dev/Aether"
VERSION = r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}"
HEADING = re.compile(rf"## \[({VERSION})\] - (\d{{4}}-\d{{2}}-\d{{2}})")


def release_notes(changelog: str, tag: str, prepare: bool) -> tuple[str, str]:
    if not re.fullmatch(f"v{VERSION}", tag):
        raise ValueError("Expected a stable tag such as v0.2.0")
    version = tag[1:]
    intro, marker, entries = changelog.partition("## [Unreleased]\n")
    entries, footer, links = entries.partition("[Unreleased]: ")
    if not marker or not footer:
        raise ValueError("Missing Unreleased heading or comparison link")
    pending, *sections = re.split(r"(?=^## )", entries, flags=re.MULTILINE)
    if not sections:
        raise ValueError("Missing release history")

    if prepare:
        if not pending.strip():
            raise ValueError("No unreleased changes to publish")
        sections.insert(0, f"## [{version}] - {date.today().isoformat()}\n{pending}")
    elif pending.strip():
        raise ValueError("Move Unreleased changes into the dated release before tagging")

    heading, _, body = sections[0].partition("\n")
    current = HEADING.fullmatch(heading)
    if not current or current[1] != version or not body.strip():
        raise ValueError(f"Expected a nonempty entry for {tag} at the top of the changelog")
    date.fromisoformat(current[2])
    if len(sections) < 2 or not (previous := HEADING.fullmatch(sections[1].splitlines()[0])):
        raise ValueError("Missing previous release heading")
    prior = previous[1]
    if tuple(map(int, version.split("."))) <= tuple(map(int, prior.split("."))):
        raise ValueError(f"Version must be newer than {prior}")

    comparison = f"{REPO}/compare/v{prior}...{tag}"
    expected = f"{REPO}/compare/{tag}...HEAD\n[{version}]: {comparison}\n"
    if prepare:
        old = f"{REPO}/compare/v{prior}...HEAD\n"
        if not links.startswith(old):
            raise ValueError("Unreleased comparison does not match the previous release")
        links = expected + links.removeprefix(old)
        changelog = intro + marker + "\n" + "".join(sections) + footer + links
    elif not links.startswith(expected):
        raise ValueError(f"Update comparison links for {tag}")

    notes = re.sub(r"\]\((README\.md|docs/)", rf"]({REPO}/blob/{tag}/\1", body.strip())
    return changelog, f"{notes}\n\n**Full changelog** · [{prior}...{version}]({comparison})"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--prepare", action="store_true", help="Move Unreleased into a dated entry")
    args = parser.parse_args()
    path = Path("CHANGELOG.md")
    try:
        changelog, notes = release_notes(path.read_text(encoding="utf-8"), args.tag, args.prepare)
    except ValueError as exc:
        parser.error(str(exc))
    if args.prepare:
        path.write_text(changelog, encoding="utf-8")
    print(notes)


if __name__ == "__main__":
    main()
