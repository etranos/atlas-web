#!/usr/bin/env python3
"""Study administration: status, validate, freeze, close, (de)activate annotators, purge.

  python annotation_backend/study_admin.py status   --study-id atlas-demo
  python annotation_backend/study_admin.py validate --study-id atlas-demo
  python annotation_backend/study_admin.py freeze   --study-id atlas-demo
  python annotation_backend/study_admin.py close    --study-id atlas-demo
  python annotation_backend/study_admin.py deactivate --pseudonym R03
  python annotation_backend/study_admin.py purge --study-id atlas-demo --confirm atlas-demo [--remove-unused-annotators]

`purge` is for the end of the retention period (after export/archiving): it
permanently deletes a CLOSED (or never-frozen draft) study with all its
observations, candidates, assignments and responses, in one transaction. The
integrity triggers that normally forbid deletion are switched off only inside
that transaction (owner privileges required). Auth accounts are not touched:
delete them afterwards in the Supabase dashboard.
"""

from __future__ import annotations

import argparse
import sys

from atlas_annotation.cli import friendly_errors
from atlas_annotation.db import confirm_remote, connect, db_url, describe

# Deletion order for purge: children first.
GUARDED_TABLES = ("responses", "assignments", "candidates", "observations", "labels", "studies")


def study_counts(conn, study_id: str) -> dict[str, int]:
    one = lambda q: conn.execute(q, (study_id,)).fetchone()[0]  # noqa: E731
    return {
        "observations": one("select count(*) from annotation.observations where study_id = %s"),
        "assignments": one("select count(*) from annotation.assignments where study_id = %s"),
        "responses": one("select count(*) from annotation.responses r join annotation.assignments a"
                         " using (assignment_id) where a.study_id = %s"),
    }


def purge_study(conn, study_id: str, *, remove_unused_annotators: bool = False) -> dict:
    """Delete a closed or draft study and everything that belongs to it (caller commits)."""
    row = conn.execute("select status from annotation.studies where study_id = %s for update", (study_id,)).fetchone()
    if row is None:
        raise ValueError(f"study {study_id} not found")
    if row[0] == "frozen":
        raise ValueError(f"study {study_id} is still open (frozen): close it first with `study_admin.py close`")
    counts = study_counts(conn, study_id)
    for table in GUARDED_TABLES:
        conn.execute(f"alter table annotation.{table} disable trigger user")
    conn.execute("delete from annotation.responses r using annotation.assignments a"
                 " where a.assignment_id = r.assignment_id and a.study_id = %s", (study_id,))
    # Explicit child-first order: relying on ON DELETE CASCADE from studies would try to
    # remove labels while candidates still reference them.
    for table in GUARDED_TABLES[1:]:
        conn.execute(f"delete from annotation.{table} where study_id = %s", (study_id,))
    for table in GUARDED_TABLES:
        conn.execute(f"alter table annotation.{table} enable trigger user")
    removed = []
    if remove_unused_annotators:
        removed = [r[0] for r in conn.execute(
            "delete from annotation.annotators an where not exists"
            " (select 1 from annotation.assignments a where a.user_id = an.user_id) returning pseudonym")]
    return {**counts, "status_before": row[0], "removed_annotators": sorted(removed)}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["status", "validate", "freeze", "close", "deactivate", "activate", "purge"])
    ap.add_argument("--study-id")
    ap.add_argument("--pseudonym")
    ap.add_argument("--confirm", help="purge: repeat the study id")
    ap.add_argument("--remove-unused-annotators", action="store_true",
                    help="purge: also remove pseudonyms that no longer have any assignment")
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args(argv)

    with friendly_errors():
        url = db_url()
        if args.command in ("status", "validate", "freeze", "close", "purge") and not args.study_id:
            sys.exit("--study-id is required")
        if args.command == "purge" and args.confirm != args.study_id:
            sys.exit("purge permanently deletes the study and all responses: repeat the study id with --confirm")
        if args.command in ("deactivate", "activate") and not args.pseudonym:
            sys.exit("--pseudonym is required")
        if args.command in ("freeze", "close", "deactivate", "activate"):
            confirm_remote(url, f"{args.command} {args.study_id or args.pseudonym}", args.yes)

        with connect(url) as conn:
            if args.command == "status":
                row = conn.execute(
                    "select status, protocol_version, k, created_at, frozen_at, closed_at "
                    "from annotation.studies where study_id = %s", (args.study_id,)).fetchone()
                if not row:
                    sys.exit(f"study {args.study_id} not found on {describe(url)}")
                counts = conn.execute(
                    """select count(*), count(r.assignment_id), count(r.q2_submitted_at)
                         from annotation.assignments a
                         left join annotation.responses r on r.assignment_id = a.assignment_id
                        where a.study_id = %s""", (args.study_id,)).fetchone()
                n_obs = conn.execute("select count(*) from annotation.observations where study_id = %s",
                                     (args.study_id,)).fetchone()[0]
                print(f"study {args.study_id} on {describe(url)}")
                print(f"  status={row[0]} protocol={row[1]} k={row[2]}")
                print(f"  created={row[3]} frozen={row[4]} closed={row[5]}")
                print(f"  observations={n_obs} assignments={counts[0]} q1_saved={counts[1]} complete={counts[2]}")
            elif args.command == "validate":
                problems = [r[0] for r in conn.execute("select * from annotation.study_problems(%s)", (args.study_id,))]
                print("no problems found" if not problems else "\n".join(problems))
                if problems:
                    sys.exit(1)
            elif args.command == "freeze":
                at = conn.execute("select annotation.freeze_study(%s)", (args.study_id,)).fetchone()[0]
                print(f"frozen at {at}" if at else "nothing frozen (study not found or not a draft)")
            elif args.command == "close":
                at = conn.execute("select annotation.close_study(%s)", (args.study_id,)).fetchone()[0]
                print(f"closed at {at}" if at else "nothing closed (study not found or not frozen)")
            elif args.command == "purge":
                if conn.execute("select 1 from annotation.studies where study_id = %s", (args.study_id,)).fetchone():
                    print(f"about to delete PERMANENTLY from {describe(url)}: study {args.study_id}, "
                          + ", ".join(f"{n} {k}" for k, n in study_counts(conn, args.study_id).items()))
                    confirm_remote(url, f"PURGE study {args.study_id}", args.yes)
                result = purge_study(conn, args.study_id, remove_unused_annotators=args.remove_unused_annotators)
                print(f"purged study {args.study_id} ({result['status_before']}): {result['observations']} observations,"
                      f" {result['assignments']} assignments, {result['responses']} responses")
                if result["removed_annotators"]:
                    print("removed pseudonyms without assignments: " + ", ".join(result["removed_annotators"])
                          + " (delete their Auth accounts in the Supabase dashboard)")
            else:
                n = conn.execute("update annotation.annotators set active = %s where pseudonym = %s",
                                 (args.command == "activate", args.pseudonym)).rowcount
                print(f"{args.command}d {args.pseudonym}" if n else f"pseudonym {args.pseudonym} not found")
            conn.commit()


if __name__ == "__main__":
    main()
