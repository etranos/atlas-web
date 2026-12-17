#!/usr/bin/env python3
"""LOCAL FICTIONAL DEMO of the complete annotation workflow. Never deploy.

1. starts PGlite (PostgreSQL 17.5, in memory) unless --db-url is given,
2. applies the Supabase emulation and the annotation migration,
3. starts the Supabase emulator (Auth + RPC) and a static server for docs/,
4. runs the real admin pipeline on FICTIONAL data: synthetic embeddings ->
   prepare_samples -> build_candidates -> make_assignments ->
   provision_annotators (local-password) -> upload_samples --freeze,
5. prints the page URL and the fictional logins.

  npm ci --prefix annotation_backend/devtools        # once: PGlite
  python annotation_backend/devtools/local_demo.py
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
REPO = BACKEND.parent
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(HERE))

from atlas_annotation.fileio import private_data_dir  # noqa: E402
from fake_supabase import DEMO_SECRET_KEY, Servers  # noqa: E402
from localdb import reset_and_migrate  # noqa: E402

DEMO_PASSWORD = "atlas-demo-password"  # fictional, local only
EXAMPLES = BACKEND / "examples"


def wait_for_port(port: int, timeout: float = 30.0) -> None:
    end = time.time() + timeout
    while time.time() < end:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise SystemExit(f"nothing is listening on 127.0.0.1:{port}")


def run_demo_pipeline(db_url: str, api_base: str, out_dir: Path, *, python: str = sys.executable,
                      quiet: bool = False) -> None:
    """Run the admin scripts exactly as an operator would, on fictional data."""
    env = dict(os.environ, ATLAS_ANNOTATION_DB_URL=db_url, SUPABASE_URL=api_base,
               SUPABASE_SECRET_KEY=DEMO_SECRET_KEY, ATLAS_DEMO_PASSWORD=DEMO_PASSWORD,
               ATLAS_ANNOTATION_ENV_FILE=str(out_dir / "no-such.env"))
    cfg = str(EXAMPLES / "study_demo.toml")
    o = str(out_dir)
    steps = [
        [str(EXAMPLES / "make_demo_embeddings.py"), "--out-dir", o],
        [str(BACKEND / "prepare_samples.py"), "--config", cfg, "--frame", str(EXAMPLES / "frame_demo.csv"),
         "--out-dir", o, "--force"],
        [str(BACKEND / "build_candidates.py"), "--config", cfg, "--input", f"{o}/sample.csv",
         "--taxonomy", str(EXAMPLES / "taxonomy_demo.csv"), "--label-embeddings", f"{o}/labels_demo.npz",
         "--summary-embeddings", f"{o}/summaries_demo.npz", "--output", f"{o}/sample_with_candidates.csv",
         "--provenance-out", f"{o}/candidates_provenance.json", "--force"],
        [str(BACKEND / "make_assignments.py"), "--config", cfg, "--sample", f"{o}/sample_with_candidates.csv",
         "--out-dir", o, "--force"],
        [str(BACKEND / "provision_annotators.py"), "--roster", str(EXAMPLES / "roster_demo.csv"),
         "--mode", "local-password"],
        [str(BACKEND / "upload_samples.py"), "--config", cfg, "--sample", f"{o}/sample_with_candidates.csv",
         "--assignments", f"{o}/assignments.csv", "--sampling-report", f"{o}/sampling_report.json",
         "--candidates-provenance", f"{o}/candidates_provenance.json",
         "--assignment-report", f"{o}/assignment_report.json", "--freeze", "--yes"],
    ]
    for step in steps:
        if not quiet:
            print(f"\n$ python {Path(step[0]).relative_to(REPO)} ...")
        res = subprocess.run([python, *step], env=env, cwd=REPO, capture_output=quiet, text=True)
        if res.returncode != 0:
            raise SystemExit(f"step failed: {step[0]}\n{res.stdout if quiet else ''}{res.stderr if quiet else ''}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db-url", help="use an already running LOCAL database instead of starting PGlite")
    ap.add_argument("--pglite-port", type=int, default=54342)
    ap.add_argument("--api-port", type=int, default=54341)
    ap.add_argument("--site-port", type=int, default=4321)
    ap.add_argument("--site-root", help="default: docs/ if it contains annotation.html, else web/")
    ap.add_argument("--out-dir", help="fictional pipeline files (default: <private data dir>/demo, see "
                                      "ATLAS_ANNOTATION_DATA_DIR)")
    ap.add_argument("--no-setup", action="store_true",
                    help="with --db-url: keep the existing database contents and skip the pipeline")
    args = ap.parse_args()
    if args.no_setup and not args.db_url:
        ap.error("--no-setup needs --db-url (without it a new, empty in-memory database is started)")

    node_proc = None
    db_url = args.db_url
    if not db_url:
        if not shutil.which("node"):
            raise SystemExit("Node.js is required for PGlite (or pass --db-url).")
        if not (HERE / "node_modules" / "@electric-sql" / "pglite").is_dir():
            raise SystemExit("Run once: npm ci --prefix annotation_backend/devtools")
        node_proc = subprocess.Popen(["node", str(HERE / "pglite_server.mjs"), "--port", str(args.pglite_port)])
        wait_for_port(args.pglite_port)
        db_url = f"postgresql://postgres@127.0.0.1:{args.pglite_port}/postgres?sslmode=disable"

    site_root = Path(args.site_root) if args.site_root else (
        REPO / "docs" if (REPO / "docs" / "annotation.html").is_file() else REPO / "web")
    servers = None
    try:
        if not args.no_setup:
            reset_and_migrate(db_url)
        servers = Servers(db_url, api_port=args.api_port, site_port=args.site_port, site_root=site_root).start()
        if not args.no_setup:
            out = Path(args.out_dir) if args.out_dir else private_data_dir() / "demo"
            out.mkdir(parents=True, exist_ok=True)
            run_demo_pipeline(db_url, servers.api_base, out)
        print("\n" + "=" * 72)
        print(" FICTIONAL LOCAL DEMO - no real data, no real Supabase project")
        print(f" Open: {servers.site_origin}/annotation.html   (serving {site_root.relative_to(REPO)}/)")
        print(f" Logins: annotator.one@example.org / annotator.two@example.org /")
        print(f"         annotator.three@example.org   password: {DEMO_PASSWORD}")
        print(f" Admin DB URL: {db_url}")
        print(" Export: ATLAS_ANNOTATION_DB_URL=<above> python annotation_backend/export_results.py --study-id atlas-demo")
        print(" Ctrl-C to stop (the in-memory database is discarded).")
        print("=" * 72)
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        if servers:
            servers.stop()
        if node_proc:
            node_proc.terminate()


if __name__ == "__main__":
    main()
