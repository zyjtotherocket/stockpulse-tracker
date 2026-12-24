"""End-to-end automated verification gate for StockPulse.

Run after every code change or restart to catch silent regressions BEFORE delivery:
  1. Unit tests (pytest)
  2. Live self-check & auto-heal endpoint (/api/health/self-check)
  3. Live Dashboard & Brokerage Overview HTTP 200 + quote freshness + sparklines + FX + cloud sync
  4. Recent tracker.log scan for Tracebacks / ValueErrors / 403 quote blocks since last boot
"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

BASE_DIR = Path(__file__).resolve().parent.parent
LOG_FILE = BASE_DIR / "data" / "tracker.log"
SERVER_URL = "http://127.0.0.1:8765"


def _age_sec(iso_str: str | None) -> float | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
    except Exception:
        return None


def main() -> int:
    failures: list[str] = []

    # 1. Unit tests
    print("[1/4] Running unit tests...")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_tracker.py", "-q"],
        cwd=str(BASE_DIR),
        capture_output=True,
        text=True,
    )
    print(proc.stdout.strip())
    if proc.returncode != 0:
        print(proc.stderr.strip())
        failures.append(f"pytest failed (exit {proc.returncode})")

    # 2. Live HTTP endpoints + self-check/auto-heal
    print("[2/4] Triggering live self-check & auto-heal...")
    try:
        with httpx.Client(trust_env=False, timeout=25.0) as client:
            r_idx = client.get(f"{SERVER_URL}/")
            if r_idx.status_code != 200 or "StockPulse" not in r_idx.text:
                failures.append(f"Dashboard HTML broken (HTTP {r_idx.status_code})")

            r_hc = client.post(f"{SERVER_URL}/api/health/self-check?auto_heal=true")
            if r_hc.status_code != 200:
                failures.append(f"Health self-check HTTP {r_hc.status_code}")
            else:
                hc = r_hc.json()
                tg_chk = (hc.get("checks") or {}).get("telegram") or {}
                print(f"  health status={hc.get('status')} | telegram={tg_chk.get('detail')} | summary={hc.get('summary')}")
                if hc.get("status") == "degraded":
                    failures.append(f"Health degraded: {hc.get('unresolved')}")
                if tg_chk.get("configured") and not tg_chk.get("ok"):
                    failures.append(f"Telegram unreachable: {tg_chk.get('detail')}")

            # 3. Verify fresh quotes, sparklines, FX, cloud sync, and portfolio overview
            print("[3/4] Verifying live quotes, sparklines, FX & cloud sync...")
            dash = client.get(f"{SERVER_URL}/api/dashboard").json()
            s = dash["summary"]
            fx = float(s.get("usdjpy_rate") or 0)
            if not (80.0 <= fx <= 250.0):
                failures.append(f"Invalid USD/JPY FX rate: {fx}")

            cs = s.get("cloud_sync") or {}
            if cs.get("configured") and cs.get("status") != "ok":
                failures.append(f"Cloud sync not ok: {cs.get('detail')}")

            for w in dash.get("watchlist") or []:
                if not w.get("enabled", 1):
                    continue
                sym = w["symbol"]
                px = w.get("price")
                age = _age_sec(w.get("quote_updated_at"))
                sp_len = len(w.get("sparkline_5d") or [])
                if px is None or float(px) <= 0:
                    failures.append(f"{sym}: invalid price ({px})")
                elif age is None or age > 300.0:
                    failures.append(f"{sym}: stale quote ({age}s old)")
                if sp_len < 10:
                    failures.append(f"{sym}: missing/short 5D sparkline ({sp_len} pts)")
                print(f"  {sym:8s} px={px} ({w.get('change_pct')}%) src={w.get('quote_source')} age={int(age or 0)}s sp={sp_len}")

            r_ov = client.get(f"{SERVER_URL}/api/portfolio/overview")
            if r_ov.status_code != 200:
                failures.append(f"Portfolio overview HTTP {r_ov.status_code}")
    except Exception as exc:
        failures.append(f"Live server check error: {exc}")

    # 4. Scan tracker.log since most recent startup for silent errors
    print("[4/4] Scanning tracker.log since latest boot for silent errors...")
    if LOG_FILE.exists():
        lines = LOG_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
        start_idx = 0
        for i in range(len(lines) - 1, -1, -1):
            if "Starting StockPulse on" in lines[i]:
                start_idx = i
                break
        boot_lines = lines[start_idx:]
        hard_errors = [
            ln
            for ln in boot_lines
            if any(tok in ln for tok in ("Traceback (most recent call last)", "ValueError:", "[ERROR]"))
        ]
        f403_lines = [ln for ln in boot_lines if "403 Forbidden" in ln]
        if hard_errors:
            failures.append(f"Found {len(hard_errors)} hard error(s) in tracker.log since boot: {hard_errors[0][:140]}")
        elif len(f403_lines) > 2:
            failures.append(f"Found {len(f403_lines)} repeated 403 Forbidden lines (circuit-breaker not working): {f403_lines[0][:140]}")
        else:
            print(f"  Clean boot log ({len(boot_lines)} lines, 0 hard errors, {len(f403_lines)} single-probe 403).")

    print("\n=== VERIFICATION VERDICT ===")
    if failures:
        for f in failures:
            print(f"  [FAIL] {f}")
        return 1
    print("  [PASS] All automated checks passed!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
