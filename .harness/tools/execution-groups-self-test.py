#!/usr/bin/env python3
"""Regressions for optional STEP execution-group DAG."""
from pathlib import Path
import os
import subprocess
import tempfile
from unittest.mock import patch

from execution_groups import ExecutionGroupError,dependency_layers,implementation_plan_step_count,mutation_path_contains,normalize_execution_groups,normalize_step_mutation_paths,topological_group_order,validate_group_mutation_subset
from review_contract import changed_paths_between_mutation_snapshots, worktree_mutation_snapshot

def group(gid,steps,*,depends=None,paths=None,parallel=False):
    return {"id":gid,"title":f"Purpose {gid}","steps":steps,"dependsOn":depends or [],"mutationPaths":paths or [f"src/{gid}"],"verificationResponsibilities":[f"Verify {gid}"],"parallel":parallel}
def err(value,count,needle):
    try: normalize_execution_groups(value,count)
    except ExecutionGroupError as exc: assert needle in str(exc),str(exc)
    else: raise AssertionError("expected ExecutionGroupError")
def snapshot_regressions():
    with tempfile.TemporaryDirectory(prefix="mutation-snapshot-") as tmp:
        root=Path(tmp)
        subprocess.run(["git","init","-q"],cwd=root,check=True)
        subprocess.run(["git","config","user.email","scope@example.invalid"],cwd=root,check=True)
        subprocess.run(["git","config","user.name","Scope Test"],cwd=root,check=True)
        (root/"src").mkdir(); (root/"src/a.txt").write_text("base",encoding="utf-8")
        (root/"dirty.txt").write_text("base",encoding="utf-8")
        (root/"delete.txt").write_text("base",encoding="utf-8")
        (root/"flagged-assume.txt").write_text("base",encoding="utf-8")
        (root/"flagged-skip.txt").write_text("base",encoding="utf-8")
        subprocess.run(["git","add","."],cwd=root,check=True)
        subprocess.run(["git","commit","-qm","base"],cwd=root,check=True)
        (root/"dirty.txt").write_text("pre-existing",encoding="utf-8")
        baseline=worktree_mutation_snapshot(root)
        assert changed_paths_between_mutation_snapshots(baseline,worktree_mutation_snapshot(root))==[]
        (root/"dirty.txt").write_text("new implementation edit",encoding="utf-8")
        assert changed_paths_between_mutation_snapshots(baseline,worktree_mutation_snapshot(root))==["dirty.txt"]
        (root/"untracked.txt").write_text("new",encoding="utf-8")
        assert "untracked.txt" in changed_paths_between_mutation_snapshots(baseline,worktree_mutation_snapshot(root))
        (root/"delete.txt").unlink()
        assert "delete.txt" in changed_paths_between_mutation_snapshots(baseline,worktree_mutation_snapshot(root))
        subprocess.run(["git","mv","src/a.txt","src/renamed.txt"],cwd=root,check=True)
        renamed=changed_paths_between_mutation_snapshots(baseline,worktree_mutation_snapshot(root))
        assert "src/a.txt" in renamed and "src/renamed.txt" in renamed,renamed
        subprocess.run(["git","update-index","--assume-unchanged","flagged-assume.txt"],cwd=root,check=True)
        subprocess.run(["git","update-index","--skip-worktree","flagged-skip.txt"],cwd=root,check=True)
        (root/"flagged-assume.txt").write_text("hidden assume edit",encoding="utf-8")
        (root/"flagged-skip.txt").write_text("hidden skip edit",encoding="utf-8")
        flagged=changed_paths_between_mutation_snapshots(baseline,worktree_mutation_snapshot(root))
        assert "flagged-assume.txt" in flagged and "flagged-skip.txt" in flagged,flagged
        if os.name!="nt":
            literal="src\\outside.txt"
            (root/literal).write_text("literal backslash",encoding="utf-8")
            snapshot=worktree_mutation_snapshot(root)
            assert literal in [record["path"] for record in snapshot["records"]]
            assert not mutation_path_contains(["src"],literal)

def main()->int:
    assert implementation_plan_step_count("### 1. Foundation\n\n### 2. UI\n") == 2
    assert implementation_plan_step_count("1. Legacy prose list\n") == 0
    assert normalize_execution_groups(None,4)==[]
    groups=normalize_execution_groups([
      group("foundation",[1]),
      group("api",[2],depends=["foundation"],paths=["src/api"],parallel=True),
      group("ui",[3],depends=["foundation"],paths=["src/ui"],parallel=True),
      group("integration",[4],depends=["api","ui"],paths=["tests/integration"]),
    ],4)
    assert topological_group_order(groups)==["foundation","api","ui","integration"]
    assert dependency_layers(groups)==[["foundation"],["api","ui"],["integration"]]
    err([group("a",[1],depends=["b"]),group("b",[2],depends=["a"])],2,"cycle")
    err([group("a",[1],depends=["missing"])],1,"unknown group")
    err([group("a",[1],depends=["a"])],1,"cannot depend on itself")
    err([group("a",[1]),group("b",[1])],2,"multiple execution groups")
    err([group("a",[2])],1,"invalid implementation step")
    err([group("a",[1])],2,"missing steps: 2")
    err([group("a",[1],paths=["src/shared"],parallel=True),group("b",[2],paths=["src/shared/model"],parallel=True)],2,"overlapping mutation surfaces")
    ordered=normalize_execution_groups([group("a",[1],paths=["src/shared"],parallel=True),group("b",[2],depends=["a"],paths=["src/shared/model"],parallel=True)],2)
    assert topological_group_order(ordered)==["a","b"]
    err([group("a",[1],paths=["src/**"])],1,"glob syntax is not supported")
    err([group("a",[1],paths=["src/./shared"])],1,"'.' or '..' segments")
    assert normalize_step_mutation_paths(["src/api","tests/auth"])==["src/api","tests/auth"]
    assert mutation_path_contains(["src/api"],"src/api/auth.py")
    with patch("execution_groups.os.name","nt"):
        assert mutation_path_contains(["Src/API"],"src/api/auth.py")
    if os.name!="nt":
        assert not mutation_path_contains(["Src/API"],"src/api/auth.py")
    assert not mutation_path_contains(["src/api"],"src/api-evil/auth.py")
    for invalid in ([],["."],["../outside"],["/absolute"],["src/**"],["src\x00evil"]):
        try: normalize_step_mutation_paths(invalid)
        except ExecutionGroupError: pass
        else: raise AssertionError(f"invalid STEP paths accepted: {invalid!r}")
    try: normalize_step_mutation_paths(["src/API","src/api"])
    except ExecutionGroupError as exc: assert "duplicate" in str(exc)
    else: raise AssertionError("case-insensitive duplicate accepted")
    validate_group_mutation_subset(normalize_execution_groups([group("a",[1],paths=["src/api/auth"])],1),["src/api"])
    try: validate_group_mutation_subset(normalize_execution_groups([group("a",[1],paths=["src/api-evil"])],1),["src/api"])
    except ExecutionGroupError as exc: assert "outside STEP mutation_paths" in str(exc)
    else: raise AssertionError("group escaped STEP mutation surface")
    snapshot_regressions()
    print("execution-groups self-test: PASS"); return 0
if __name__=="__main__": raise SystemExit(main())
