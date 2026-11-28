"""
Relabel non-seed year bands in the two raw metadata files (plan item 1.2).

**Dry run by default**: shows what would change and writes nothing.

    python -m scripts.relabel_year_bands            # dry run
    python -m scripts.relabel_year_bands --apply    # write

Both files are handled together: papers_metadata.json and its copy inside
papers_enriched.json. The enricher never refreshes records it has already
found, so fixing only the first file would leave the second one wrong for good.

Before anything is written, every file must pass these checks:
- it exists, and no paper ID appears twice in it;
- re-saving it unchanged reproduces its exact bytes, so a rewrite changes only
  the label lines;
- the only label changes are the approved rename (year_bands.APPROVED_RENAMES);
- both files list the same papers and end up with the same labels;
- after relabelling, the year-band rule and the seed checks pass.

--apply then:
1. backs up each file once to data/raw/backups/<name>.before-1.2.json, refusing
   if a backup already exists with different contents (backups are never overwritten);
2. confirms every file still has the exact bytes it was planned from, so an edit
   made meanwhile (e.g. by an enricher) is never overwritten; if one changed,
   nothing is written and the script must be re-run for a fresh plan;
3. per file: writes the new version to a temporary file, checks the file is still
   unchanged, swaps it in, then re-reads it and checks only year_band values changed.

Running it again after --apply finds nothing to change and writes nothing.
"""
import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from src.config import ENRICHED_FILE, METADATA_FILE, RAW_BACKUP_DIR
from src.ingestion.fetch_seed_papers import check_seeds
from src.ingestion.ids import clean_id
from src.ingestion.year_bands import RelabelRefused, check_year_bands, is_seed, relabel_papers

BACKUP_SUFFIX = ".before-1.2.json"


class Refused(RuntimeError):
    """A safety check failed, so nothing is written."""


@dataclass
class FilePlan:
    path: Path
    raw: bytes
    newline: str
    papers: list
    new_papers: list = field(default_factory=list)
    changes: list = field(default_factory=list)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.raw).hexdigest()

    @property
    def new_bytes(self) -> bytes:
        return dump(self.new_papers, self.newline)


def dump(papers: list, newline: str) -> bytes:
    """Serialize the way the fetchers save these files (non-ASCII kept, indent 2)."""
    return json.dumps(papers, ensure_ascii=False, indent=2).replace("\n", newline).encode("utf-8")


def changed_lines(a: bytes, b: bytes) -> int:
    la, lb = a.splitlines(), b.splitlines()
    if len(la) != len(lb):
        return -1
    return sum(1 for x, y in zip(la, lb) if x != y)


def plan_file(path: Path) -> FilePlan:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise Refused(f"{path}: file not found") from None
    newline = "\r\n" if b"\r\n" in raw else "\n"
    papers = json.loads(raw.decode("utf-8"))
    dupes = sorted(pid for pid, n in Counter(clean_id(p["arxiv_id"]) for p in papers).items() if n > 1)
    if dupes:
        raise Refused(f"{path.name}: {len(dupes)} paper IDs appear more than once: {dupes[:5]}")
    if dump(papers, newline) != raw:
        raise Refused(f"{path.name}: re-saving it would reformat the file, not just change labels")
    plan = FilePlan(path=path, raw=raw, newline=newline, papers=papers)
    try:
        plan.new_papers, plan.changes = relabel_papers(papers)
    except RelabelRefused as e:
        raise Refused(f"{path.name}: {e}") from None
    return plan


def check_plans(plans: list[FilePlan]) -> None:
    """Cross-file consistency and the post-relabel checks. Raises Refused."""
    # Compare the labels each file would end up with, not the change lists: after an
    # interrupted --apply one file is already done, and a re-run must still finish the other.
    # Papers are matched by clean ID, the same identity the duplicate check uses.
    first = plans[0]
    final_a = {clean_id(p["arxiv_id"]): p.get("year_band") for p in first.new_papers}
    for other in plans[1:]:
        final_b = {clean_id(p["arxiv_id"]): p.get("year_band") for p in other.new_papers}
        # Full ID lists, not dict keys: a dict would hide a repeated row.
        if sorted(clean_id(p["arxiv_id"]) for p in first.papers) != \
                sorted(clean_id(p["arxiv_id"]) for p in other.papers):
            raise Refused(f"{first.path.name} and {other.path.name} list different papers")
        differ = [pid for pid in final_a if final_a[pid] != final_b[pid]]
        if differ:
            raise Refused(f"{first.path.name} and {other.path.name} would disagree on "
                          f"{len(differ)} labels, e.g. {differ[:3]}")
    for plan in plans:
        problems = check_year_bands(plan.new_papers) + check_seeds(plan.new_papers)
        if problems:
            raise Refused(f"{plan.path.name}: checks fail after relabelling:\n  " + "\n  ".join(problems))
        lines = changed_lines(plan.raw, plan.new_bytes)
        if lines != len(plan.changes):
            raise Refused(f"{plan.path.name}: {lines} lines would change for {len(plan.changes)} relabels")


def backup_path(plan: FilePlan, backup_dir: Path) -> Path:
    return backup_dir / (plan.path.stem + BACKUP_SUFFIX)


def fresh_backup_dir_hint(backup_dir: Path) -> str:
    return (f"To relabel the current contents, re-run with a fresh --backup-dir "
            f"(e.g. --backup-dir {backup_dir / 'retry-1'}); the existing backup is kept as it is")


def backup_once(plan: FilePlan, backup_dir: Path) -> Path:
    """Copy the current file to the backup folder. Never overwrites a backup."""
    backup = backup_path(plan, backup_dir)
    if backup.exists():
        if backup.read_bytes() != plan.raw:
            raise Refused(f"backup {backup} already exists with different contents than "
                          f"{plan.path.name} now has, and backups are never overwritten. "
                          + fresh_backup_dir_hint(backup_dir))
        return backup
    backup_dir.mkdir(parents=True, exist_ok=True)
    with open(backup, "xb") as f:  # "x": fail rather than overwrite
        f.write(plan.raw)
    if backup.read_bytes() != plan.raw:
        raise Refused(f"backup {backup} did not read back identically")
    return backup


def assert_unchanged(plan: FilePlan, backup_dir: Path) -> None:
    """The file must still hold the exact bytes the plan was made from."""
    current = plan.path.read_bytes()
    if current == plan.raw:
        return
    message = f"{plan.path.name} changed after it was read, so nothing was overwritten."
    backup = backup_path(plan, backup_dir)
    if backup.exists() and backup.read_bytes() != current:
        # This run already backed up the earlier contents; a plain re-run would refuse on it.
        message += f" The backup {backup} holds the earlier contents. " + fresh_backup_dir_hint(backup_dir)
    else:
        message += " Re-run to plan from its current contents."
    raise Refused(message)


def write_and_verify(plan: FilePlan, backup_dir: Path) -> None:
    new = plan.new_bytes
    tmp = plan.path.with_name(plan.path.name + ".relabel-tmp")
    try:
        tmp.write_bytes(new)
        assert_unchanged(plan, backup_dir)  # last check, immediately before the swap
        os.replace(tmp, plan.path)
    finally:
        if tmp.exists():
            tmp.unlink()
    written = plan.path.read_bytes()
    if written != new:
        raise Refused(f"{plan.path.name}: file did not read back as written")
    reread = json.loads(written.decode("utf-8"))
    if len(reread) != len(plan.papers):
        raise Refused(f"{plan.path.name}: record count changed")
    for before, after in zip(plan.papers, reread):
        a = {k: v for k, v in before.items() if k != "year_band"}
        b = {k: v for k, v in after.items() if k != "year_band"}
        if a != b:
            raise Refused(f"{plan.path.name}: {before.get('arxiv_id')} changed beyond year_band")
    problems = check_year_bands(reread) + check_seeds(reread)
    if problems:
        raise Refused(f"{plan.path.name}: checks fail after writing:\n  " + "\n  ".join(problems))


def report(plan: FilePlan) -> None:
    seeds = [p for p in plan.papers if is_seed(p)]
    print(f"\n{plan.path.name}")
    print(f"  records: {len(plan.papers)}   SHA-256: {plan.sha256}")
    print(f"  seeds:   {len(seeds)} (never relabelled; labels: {dict(Counter(p.get('year_band') for p in seeds))})")
    if not plan.changes:
        print("  changes: none")
        return
    print(f"  changes: {len(plan.changes)} papers, {changed_lines(plan.raw, plan.new_bytes)} lines")
    for (old, new), n in sorted(Counter((c["old"], c["new"]) for c in plan.changes).items()):
        print(f"    {old!r} -> {new!r}: {n}")
    print(f"  papers:  {', '.join(c['arxiv_id'] for c in plan.changes)}")
    print(f"  after:   {dict(sorted(Counter(p.get('year_band') for p in plan.new_papers).items()))}")


def run(files: list[Path], backup_dir: Path, apply: bool) -> int:
    try:
        plans = [plan_file(Path(f)) for f in files]
        check_plans(plans)
    except Refused as e:
        print(f"REFUSED (nothing written): {e}", file=sys.stderr)
        return 1

    for plan in plans:
        report(plan)
    print("\nChecks after relabelling: year-band rule OK; all 24 seeds match their expected titles, "
          "keep is_seed and 'foundational'")

    todo = [p for p in plans if p.changes]
    if not apply:
        print("\nDRY RUN: nothing written. Re-run with --apply to write." if todo else "\nNothing to change.")
        return 0
    if not todo:
        print("\nNothing to change; nothing written.")
        return 0

    try:
        for plan in todo:  # back up every file before writing any of them
            print(f"backup:  {backup_once(plan, backup_dir)}")
        for plan in plans:  # nothing is written if any file changed since it was read
            assert_unchanged(plan, backup_dir)
        for plan in todo:
            write_and_verify(plan, backup_dir)
            print(f"written: {plan.path}  new SHA-256: {hashlib.sha256(plan.new_bytes).hexdigest()}")
    except Refused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 1
    print("\nApplied and verified: only year_band values changed.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Relabel non-seed year bands (plan 1.2). Dry run by default.")
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    parser.add_argument("--files", type=Path, nargs="+", default=[METADATA_FILE, ENRICHED_FILE])
    parser.add_argument("--backup-dir", type=Path, default=RAW_BACKUP_DIR)
    args = parser.parse_args(argv)
    return run(args.files, args.backup_dir, args.apply)


if __name__ == "__main__":
    raise SystemExit(main())
