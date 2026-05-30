#!/usr/bin/env python3
"""Kalshi self-healer: check all cron jobs hourly, fix errors autonomously."""
import json, subprocess, sys, time
from datetime import datetime, timezone
from pathlib import Path

NOW = datetime.now(timezone.utc)
WORKDIR = Path(r"C:\Users\digim\kalshi-autopilot")
SCRIPTS = Path(r"C:\Users\digim\AppData\Local\hermes\scripts")
LOG = WORKDIR / "data" / "self_healer.log"

def log(msg: str):
    ts = NOW.strftime("%Y-%m-%d %H:%M:%S UTC")
    line = f"[{ts}] {msg}"
    print(line)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        LOG.write_text(LOG.read_text()[-50000:] + line + "\n" if LOG.exists() else line + "\n")
    except Exception:
        pass

def run(cmd: list[str], timeout: int = 30) -> dict:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return {"ok": True, "stdout": r.stdout, "stderr": r.stderr, "code": r.returncode}
    except subprocess.TimeoutExpired as e:
        return {"ok": False, "stdout": e.stdout or "", "stderr": e.stderr or "", "error": "timeout"}
    except FileNotFoundError as e:
        return {"ok": False, "error": str(e)}

def check_cron() -> list[dict]:
    """Use hermes CLI to list cron jobs"""
    r = run([sys.executable, "-m", "hermes", "cron", "list", "--json"], timeout=15)
    if not r["ok"]:
        # Try direct hermes binary
        r = run(["hermes", "cron", "list", "--json"], timeout=15)
    if not r["ok"]:
        log(f"ERROR: cannot list cron jobs: {r.get('stderr','')} {r.get('error','')}")
        return []
    try:
        return json.loads(r["stdout"])
    except json.JSONDecodeError:
        log(f"ERROR: cron list output not JSON: {r['stdout'][:500]}")
        return []

def fix_job(job: dict) -> bool:
    """Try to fix a failed job. Returns True if fix was applied."""
    jid = job.get("job_id", "?")
    name = job.get("name", jid)
    script = job.get("script", "")
    workdir = job.get("workdir", "")
    
    log(f"HEALING {name} ({jid}) — script={script}")
    
    # Try 1: If paused, resume
    if job.get("state") == "paused":
        log(f"  -> job is PAUSED, resuming")
        run(["hermes", "cron", "resume", jid], timeout=10)
        time.sleep(2)
        return True
    
    # Try 2: If error status, force-run to test
    if job.get("last_status") == "error":
        log(f"  -> last_status=error, force-running now")
        r = run(["hermes", "cron", "run", jid], timeout=60)
        if r["ok"] and r["code"] == 0:
            log(f"  -> force-run succeeded after error")
            return True
    
    # Try 3: Check script exists and is valid
    if script:
        script_path = SCRIPTS / script
        if not script_path.exists() and script.startswith("kalshi_") and not script_path.exists():
            log(f"  -> script {script} not found in {SCRIPTS}")
            return False
    
    return False

def run_tick_and_check():
    """Run the trader tick to verify it works, check output for errors."""
    log("Running trader tick to verify pipeline...")
    r = run(["python", "build_and_run_btc_entries.py", "--execute"],
            cwd=str(WORKDIR), timeout=90)
    
    if not r["ok"] or r["code"] != 0:
        stderr = r.get("stderr", "")
        log(f"TRADER TICK FAILED: exit={r.get('code')} stderr={stderr[:500]}")
        
        # Try to auto-fix common issues
        if "No module named" in stderr:
            log("  -> Python module missing, fix not attempted (manual)")
        elif "Permission denied" in stderr:
            log("  -> Permission issue, skipping")
        elif "KeyError" in stderr and "XRP" in stderr:
            log("  -> XRP config key error — engine may need update")
        elif "ConnectionError" in stderr or "Timeout" in stderr:
            log("  -> Network/timing issue — transient, will retry next cycle")
        return False
    
    try:
        data = json.loads(r["stdout"])
    except json.JSONDecodeError:
        log("TRADER TICK: output not JSON, but exit=0 — may be format issue")
        return True
    
    # Check for structural issues
    warnings = []
    status = data.get("status", "?")
    if status == "ERROR":
        for ar in data.get("asset_results", {}).values():
            if ar.get("error"):
                warnings.append(f"Asset {ar.get('asset','?')}: {ar['error']}")
    
    if warnings:
        log(f"WARNINGS: {'; '.join(warnings[:3])}")
    else:
        log(f"Trader tick OK — status={status}, assets={list(data.get('asset_results',{}).keys())}")
    return True

def main():
    log("=== SELF-HEALER TICK ===")
    
    jobs = check_cron()
    if not jobs:
        log("WARNING: no cron jobs found — pipeline may be down")
        return
    
    heal_count = 0
    error_count = 0
    
    for j in jobs:
        jid = j.get("job_id", "")
        name = j.get("name", jid)
        enabled = j.get("enabled", False)
        state = j.get("state", "")
        last_status = j.get("last_status", "")
        
        # Only care about kalshi jobs
        if not (name.lower().startswith("kalshi") or 
                (j.get("script","") or "").startswith("kalshi_") or
                jid in ("c2402aa1d7ae", "48c66c5eefd9", "9d23de0fb29b", "9dcb7cfc1a99",
                        "48684468c5a9", "a636ffe55773", "742bddfbd77d")):
            continue
        
        # Check: enabled=false but should be running
        kalshi_core_jobs = {"c2402aa1d7ae", "48c66c5eefd9", "9d23de0fb29b", "9dcb7cfc1a99"}
        
        if jid in kalshi_core_jobs and (not enabled or state == "paused"):
            log(f"CRITICAL: {name} ({jid}) is {state}/enabled={enabled} — should be active!")
            if state == "paused":
                r = run(["hermes", "cron", "resume", jid], timeout=10)
                log(f"  -> resumed: ok={r['ok']}")
                heal_count += 1
            elif not enabled:
                r = run(["hermes", "cron", "update", "--enabled", "true", jid], timeout=10)
                if not r["ok"]:
                    r = run(["hermes", "cron", "resume", jid], timeout=10)
                log(f"  -> enabled/resumed: ok={r['ok']}")
                heal_count += 1
        
        # Check: error status
        if last_status == "error":
            log(f"{name} ({jid}) has last_status=error")
            # For the crypto trader job, force-run it
            if jid == "c2402aa1d7ae":
                log("  -> force-running BTC trader tick")
                r = run(["hermes", "cron", "run", jid], timeout=90)
                log(f"  -> result: ok={r['ok']}, exit={r.get('code','?')}")
                time.sleep(3)
                # Check if it cleared
                r2 = run(["hermes", "cron", "list", "--json"], timeout=10)
                if r2["ok"]:
                    try:
                        for j2 in json.loads(r2["stdout"]):
                            if j2.get("job_id") == jid and j2.get("last_status") == "error":
                                log("  -> still error after force-run — needs deeper fix")
                                error_count += 1
                            elif j2.get("job_id") == jid:
                                log(f"  -> error cleared after force-run. status={j2.get('last_status')}")
                                heal_count += 1
                    except Exception:
                        pass
    
    # Always check the trader tick runs cleanly
    run_tick_and_check()
    
    log(f"=== SELF-HEALER DONE: healed={heal_count}, persistent_errors={error_count} ===")

if __name__ == "__main__":
    main()
