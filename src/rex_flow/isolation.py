"""Read-only verifier preflight. Never boot a simulator or run a project script.

The trusted wrapper owns the cross-project UDID lock until its verifier exits.
A lease is scoped to {"udid": ..., "attempt_id": ...}. Unit tests may inject
a subprocess.run-compatible simctl_runner through that in-process mapping.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from .gates import normalize_path
from .git_ops import git

TEST_HOST = "com.yourcompany.AIFinanceApp.TestHost"


def _paths(repo, paths, *, managed=False):
    if not isinstance(paths, list):
        raise ValueError("依赖或受管工程路径必须为列表")
    for name in paths:
        path = repo / normalize_path(repo, name)
        if not managed:
            if not (path.is_file() or path.is_dir()):
                raise ValueError(f"工作树缺少依赖 {name}")
            continue
        if path != repo / name or not path.is_file():
            raise ValueError(f"受管工程文件缺失或重定向 {name}")
        # A staged rewrite, assume-unchanged or skip-worktree must not hide drift.
        entry = git(repo, "--literal-pathspecs", "ls-files", "-v", "-z", "--", name)
        if (entry != f"H {name}\0"
                or git(repo, "--literal-pathspecs", "status", "--porcelain", "-z", "--", name)
                or git(repo, "hash-object", "--no-filters", "--", name)
                != git(repo, "rev-parse", "--verify", "--end-of-options", f"HEAD:{name}")):
            raise ValueError(f"受管工程与候选 HEAD 不一致 {name}")


def _bundle(ios):
    if ios.get("required_bundle_id") != TEST_HOST:
        raise ValueError(f"TEST_APP_BUNDLE_ID 必须锁定为 {TEST_HOST}")
    for flag in ("forbid_booted_fallback", "forbid_global_tmp_cleanup", "require_explicit_udid"):
        if ios.get(flag, True) is not True:
            raise ValueError(f"不允许关闭隔离规则 {flag}")


def _device(ios, lease, runner):
    udid = ios.get("simulator_udid")
    if not isinstance(udid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,95}", udid):
        raise ValueError("须显式配置专用 SIMULATOR_UDID")
    if lease is not None:
        if not isinstance(lease, dict) or lease.get("udid") != udid or not lease.get("attempt_id"):
            raise ValueError("模拟器租约与指定设备或尝试不匹配")
        if runner is None:
            runner = lease.get("simctl_runner")
    if runner is None:
        runner = subprocess.run
    result = runner(
        ["/usr/bin/xcrun", "simctl", "list", "devices", "--json"],
        capture_output=True, text=True, timeout=15, check=False,
        env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())},
    )
    if result.returncode:
        raise ValueError("simctl 无法列出设备")
    try:
        devices = json.loads(result.stdout)["devices"]
        matches = [device for runtime, group in devices.items()
                   if "ios" in runtime.casefold() for device in group if device.get("udid") == udid]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError("simctl 返回的设备列表无效") from exc
    if len(matches) != 1 or matches[0].get("isAvailable") is not True:
        raise ValueError("专用 iOS 模拟器不存在、不可用或有重名记录")
    if matches[0].get("state") != "Shutdown":
        raise ValueError("专用模拟器非 Shutdown 状态，禁止借用已启动设备")


def _script(repo, config, ios):
    if config.get("verify_cmd") not in (["./scripts/test.sh"], ["scripts/test.sh"]):
        raise ValueError("iOS 验证必须直接运行已审核的 scripts/test.sh")
    script = repo / "scripts/test.sh"
    if script.resolve() != script or not script.is_file() or not os.access(script, os.X_OK):
        raise ValueError("scripts/test.sh 缺失、不可执行或已重定向")
    raw = script.read_bytes()
    text = raw.decode("utf-8")
    # Known hazards veto even an accidentally pinned legacy script. String
    # matching is never sufficient to authorize execution: the pin comes from
    # the human-managed external policy and is part of the candidate key.
    if re.search(r"/tmp/aifinance-test-[^\n]*\*.*\.xcresult", text):
        raise ValueError("脚本存在全局 /tmp/aifinance-test-*.xcresult 清扫风险")
    if re.search(r"(?i)\bbooted\b|resolve-simulator-udid|SIMULATOR_UDID\s*:-\s*[^}\s]", text):
        raise ValueError("脚本可能在 UDID 为空时回退选机")
    if re.search(r"(?m)^\s*(?:export\s+)?(?:SIMULATOR_UDID|TEST_APP_BUNDLE_ID|"
                 r"DERIVED_DATA_PATH|RESULT_BUNDLE_PATH)\s*=", text):
        raise ValueError("脚本不得重新指定模拟器、Bundle ID 或验证输出路径")
    if not raw or hashlib.sha256(raw).hexdigest() != ios.get("test_script_sha256"):
        raise ValueError("须在外部配置锁定已审核隔离脚本的 test_script_sha256")


def checks(repo, config, *, simctl_runner=None, simulator_lease=None) -> list[dict]:
    """Collect independent failures so doctor can report them in one pass."""
    repo = Path(repo).resolve()
    results = []

    def probe(name, fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except (OSError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError) as exc:
            results.append({"name": name, "ok": False, "reason": str(exc) or name})
        else:
            results.append({"name": name, "ok": True, "reason": ""})

    if "required_paths" in config:
        probe("dependencies", _paths, repo, config["required_paths"])
    if "managed_project_paths" in config:
        probe("managed_project", _paths, repo, config["managed_project_paths"], managed=True)
    if "ios_isolation" in config:
        ios = config["ios_isolation"]
        if not isinstance(ios, dict):
            results.append({"name": "ios_isolation", "ok": False, "reason": "iOS 隔离配置无效"})
            return results
        probe("ios_bundle_id", _bundle, ios)
        probe("ios_script", _script, repo, config, ios)
        # Doctor reports independent checks. A leased run stops before
        # querying the device service when the local preflight already failed.
        if simulator_lease is None or all(row["ok"] for row in results):
            probe("ios_simulator", _device, ios, simulator_lease, simctl_runner)
    return results


def verification_env(repo, config, run_dir, simulator_lease=None) -> dict[str, str]:
    """Return only trusted overrides. Invalid leases fail before any simctl query."""
    if "ios_isolation" in config:
        try:
            run = Path(run_dir)
            if not isinstance(simulator_lease, dict) or simulator_lease.get("attempt_id") != run.name:
                raise ValueError("缺少本次尝试的专用模拟器租约")
            if (not run.is_absolute() or run.parent.name != "runs" or run.resolve() != run
                    or not run.is_dir() or run.is_relative_to(Path(repo).resolve())
                    or run.stat().st_uid != os.getuid() or run.stat().st_mode & 0o022):
                raise ValueError("必须使用工作树外本次尝试独占的绝对运行目录")
            derived, results = run / "derived", run / "results.xcresult"
            if (derived.is_symlink() or results.is_symlink() or results.exists()
                    or (derived.exists() and (not derived.is_dir() or any(derived.iterdir())))):
                raise ValueError("构建目录或结果包已占用或被重定向")
        except (TypeError, OSError) as exc:
            raise ValueError("无法核对验证目录") from exc
    reports = checks(repo, config, simulator_lease=simulator_lease)
    failures = [row["reason"] for row in reports if not row["ok"]]
    if failures:
        raise ValueError("。".join(failures))
    if "ios_isolation" not in config:
        return {}
    return {
        "SIMULATOR_UDID": config["ios_isolation"]["simulator_udid"],
        "TEST_APP_BUNDLE_ID": TEST_HOST,
        "DERIVED_DATA_PATH": str(derived),
        "RESULT_BUNDLE_PATH": str(results),
        "REX_FLOW_SAFE_MODE": "1",
    }
