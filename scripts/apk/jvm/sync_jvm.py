"""APK -> thrift.ts sync via Dalvik partial execution (no apktool/jadx).

Alternative to scripts/apk/sync_from_apk.ts. Instead of decompiling to
smali and pattern-matching, this interprets the generated Thrift code
directly in a small Dalvik VM (vm.py):

  1. fetch APK (optional, reuses scripts/fetch_line_apk.py)
  2. extract_all: execute <clinit> / toString / StandardScheme read+write
     against a mock TProtocol for every struct/union/enum
  3. extract_rpc: args/result pairing + send/recv call-site cross-check
  4. match_names: resolve names against the existing thrift.ts by member
     comparison, field-reference propagation and args/result tracing
  5. apply_thrift: prune types no thrift field references, discard
     name-unresolved types, merge into packages/types/thrift.ts
     (same non-destructive scope as scripts/apk/)
  6. regenerate line_types.ts + struct.ts (same generators as scripts/apk/)

Usage:
  python3 scripts/apk/jvm/sync_jvm.py --fetch
  python3 scripts/apk/jvm/sync_jvm.py --apk apks/.../base.apk [--dry-run]
                                      [--show-unresolved]
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def run(label, cmd, env):
    """Run one pipeline step, echoing the command; raise on failure."""
    print(f"\n=== {label} ===\n$ {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, check=True, cwd=ROOT, env=env)


def main():
    """Orchestrate fetch -> extract -> resolve -> apply -> regenerate."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--apk", help="base.apk path")
    ap.add_argument("--fetch", action="store_true",
                    help="fetch latest APK via scripts/fetch_line_apk.py")
    ap.add_argument("--work-dir", help="intermediate JSON directory")
    ap.add_argument("--dry-run", action="store_true",
                    help="extract + report, do not modify packages/types/")
    ap.add_argument("--show-unresolved", action="store_true",
                    help="print discarded name-unresolved types")
    args = ap.parse_args()

    if args.fetch:
        run("fetch APK", [sys.executable, "scripts/fetch_line_apk.py"],
            os.environ.copy())
        candidates = sorted(ROOT.glob("apks/**/base.apk"),
                            key=lambda p: p.stat().st_mtime)
        if not candidates:
            raise SystemExit("fetch produced no base.apk under apks/")
        args.apk = str(candidates[-1])
    if not args.apk:
        ap.error("--apk or --fetch is required")
    apk = Path(args.apk).resolve()
    work = Path(args.work_dir).resolve() if args.work_dir else \
        ROOT / "apks" / "jvm" / apk.parent.name
    work.mkdir(parents=True, exist_ok=True)
    print(f"apk: {apk}\nwork dir: {work}")

    env = os.environ.copy()
    env["JVM_APK"] = str(apk)
    env["JVM_WORKDIR"] = str(work)
    env["PYTHONPATH"] = str(HERE)

    run("extract structs/enums (partial execution)",
        [sys.executable, str(HERE / "extract_all.py")], env)
    run("extract RPC catalog",
        [sys.executable, str(HERE / "extract_rpc.py")], env)
    run("resolve names against existing thrift.ts",
        [sys.executable, str(HERE / "match_names.py")], env)
    apply_cmd = [sys.executable, str(HERE / "apply_thrift.py")]
    if args.dry_run:
        apply_cmd.append("--dry-run")
    if args.show_unresolved:
        apply_cmd.append("--show-unresolved")
    run("prune + discard unresolved + apply to thrift.ts", apply_cmd, env)

    if args.dry_run:
        print("\n(dry-run: packages/types/ left untouched)")
        return
    run("regenerate line_types.ts",
        ["node", "scripts/thrift/gen_typedef.ts"], env)
    run("regenerate struct.ts (Thrift wire writers)",
        ["node", "scripts/thrift/gen_struct.ts"], env)
    # same finishing steps as scripts/apk/sync_from_apk.ts, when pnpm
    # is available; vp fmt rejects paths containing ".."
    import shutil
    pnpm = shutil.which("pnpm")
    if pnpm:
        package_root = ROOT / "packages/linejs"
        fmt_files = [str((ROOT / "packages/types/thrift.ts").resolve()),
                     str((ROOT / "packages/types/line_types.ts").resolve()),
                     str((package_root /
                          "base/thrift/readwrite/struct.ts").resolve())]
        run("vp fmt (generated files)",
            [pnpm, "exec", "vp", "fmt", *fmt_files, "--write"], env)
        # fmt/typecheck/test run from packages/linejs like sync_from_apk
        for label, cmd in (("type check (entry point)",
                            [pnpm, "exec", "tsc", "--noEmit"]),
                           ("package tests", [pnpm, "exec", "vp", "test"])):
            print(f"\n=== {label} ===\n$ {' '.join(cmd)}", flush=True)
            subprocess.run(cmd, check=True, cwd=package_root, env=env)
    else:
        print("\npnpm not found: skipping fmt/type-check/test "
              "(see scripts/apk/README.md)")
    print("\n=== sync complete ===")
    print(f"Report: {work}/apply_report.json")


if __name__ == "__main__":
    main()
