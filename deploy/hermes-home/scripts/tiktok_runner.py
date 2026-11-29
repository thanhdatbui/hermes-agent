"""Simplified Hermes cron wrapper for TikTok feed sessions.

Determines the current hour in HCM timezone, maps it to a Row number
based on even/odd calendar day, deduplicates via a simple state file,
and spawns run-feed-session.ps1 directly against taikhoan_run_safe.xlsx.

No picker / cohort / manifest dependency.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

HCMC = ZoneInfo("Asia/Ho_Chi_Minh")

TARGET_PYTHON_DEFAULT = "/d/Taadaa/python-envs/automation/Scripts/python.exe"
TARGET_PYTHON_ENV = "HERMES_CRON_TARGET_PYTHON"
NOW_ENV = "HERMES_CRON_NOW"

ACTIVATION_ENV = "HERMES_CRON_RUNNER_ENABLED"
PERMIT_ENV = "HERMES_CRON_PERMIT_FILE"

# -- Dual-Cluster Workbooks & Roots (Kibe + Admin) ---------------------------
KIBE_WORKBOOK_ROOT = Path("D:/OneDrive/TaadaaData/kibe")
ADMIN_WORKBOOK_ROOT = Path("D:/OneDrive/TaadaaData/admin")

KIBE_RUNTIME_ROOT = Path("D:/Taadaa/runtime/kibe")
ADMIN_RUNTIME_ROOT = Path("D:/Taadaa/runtime/admin")

CLUSTERS: list[dict[str, Any]] = [
    {
        "name": "kibe",
        "workbook_root": KIBE_WORKBOOK_ROOT,
        "runtime_root": KIBE_RUNTIME_ROOT,
        "account_workbook": str(KIBE_WORKBOOK_ROOT / "taikhoan_run_safe.xlsx"),
        "state_file": KIBE_RUNTIME_ROOT / "cron-state" / "runner_simple_state.json",
        "artifact_base": KIBE_RUNTIME_ROOT / "live",
        "host_config": r"D:\Taadaa\machine-config\kibe.yaml",
        "adb_server_socket": None,
    },
    {
        "name": "admin",
        "workbook_root": ADMIN_WORKBOOK_ROOT,
        "runtime_root": ADMIN_RUNTIME_ROOT,
        "account_workbook": str(ADMIN_WORKBOOK_ROOT / "taikhoan_run_safe.xlsx"),
        "state_file": ADMIN_RUNTIME_ROOT / "cron-state" / "runner_simple_state.json",
        "artifact_base": ADMIN_RUNTIME_ROOT / "live",
        "host_config": r"D:\Taadaa\machine-config\admin.yaml",
        "adb_server_socket": None,
        "use_ssh": True,
        "admin_ssh_host": "admin-farm",
    },
]

# Legacy backward-compatibility aliases
ACCOUNT_WORKBOOK = str(KIBE_WORKBOOK_ROOT / "taikhoan_run_safe.xlsx")
STATE_DIR = KIBE_RUNTIME_ROOT / "cron-state"
STATE_FILE = STATE_DIR / "runner_simple_state.json"
ARTIFACT_BASE = KIBE_RUNTIME_ROOT / "live"


# ---------------------------------------------------------------------------
# Schedule: 3 Ca x 2 Phiên / ngày (Chu kỳ cố định 4 ngày = 96h, bỏ ca 0h đêm)
#   Ca 1 (Sáng): Phiên 1 lúc 06:00, Phiên 2 lúc 08:00 (+ Upload/Follow)
#   Ca 2 (Trưa): Phiên 1 lúc 12:00, Phiên 2 lúc 14:00 (+ Upload/Follow)
#   Ca 3 (Tối):  Phiên 1 lúc 18:00, Phiên 2 lúc 20:00 (+ Upload/Follow)
#
#   Chu kỳ 3 ngày:
#     - Ngày 1: Ca 1 (Row 1) - Ca 2 (Row 3) - Ca 3 (Row 5)
#     - Ngày 2: Ca 1 (Row 2) - Ca 2 (Row 4) - Ca 3 (Row 6)
#     - Ngày 3: Ca 1 (Row 7) - Ca 2 (Row 8) - Ca 3 (Dưỡng sinh Row 3/4 pure feed)
# ---------------------------------------------------------------------------

BASE_ORDINAL = 739900  # date(2026, 10, 11).toordinal() -> Ngày 1 bắt đầu từ 11/10/2026


def _is_cycle_odd_first(cycle_idx: int) -> bool:
    """Luôn True: mọi chu kỳ 4 ngày chạy Day 0 = rows lẻ, Day 1 = rows chẵn.

    Parity cố định -> mỗi row quay lại đúng sau 96h (4 ngày x 24h, cùng slot giờ);
    parity ngẫu nhiên từng làm khoảng cách giữa 2 lần nuôi một row lên tới 120h.
    """
    return True


_SCHEDULE: dict[tuple[int, int], dict[int, int | None]] = {
    # slot_key -> {cycle_day (0, 1, 2, 3) -> row} (None = ca dưỡng sinh acc yếu/ăn nhả)
    (6, 0):   {0: 1, 1: 2, 2: 7, 3: None},      # Ca 1 Phiên 1 (Sáng)
    (8, 0):   {0: 1, 1: 2, 2: 7, 3: None},      # Ca 1 Phiên 2 (Sáng + Hook)
    (12, 0):  {0: 3, 1: 4, 2: 8, 3: None},      # Ca 2 Phiên 1 (Trưa)
    (14, 0):  {0: 3, 1: 4, 2: 8, 3: None},      # Ca 2 Phiên 2 (Trưa + Hook)
    (18, 0):  {0: 5, 1: 6, 2: None, 3: None},   # Ca 3 Phiên 1 (Tối)
    (20, 0):  {0: 5, 1: 6, 2: None, 3: None},   # Ca 3 Phiên 2 (Tối)
}


def _load_determine_healing_row() -> tuple[Any, Path]:
    """Load determine_healing_row from tools/healing_selector.py without touching sys.path."""
    env_tools = os.environ.get("HERMES_CRON_TOOLS_DIR")
    if not env_tools:
        env_tools = repo_env_overrides().get("HERMES_CRON_TOOLS_DIR")
    candidates = [Path(env_tools)] if env_tools else []
    candidates += [p / "tools" for p in Path(__file__).resolve().parents]
    if not env_tools:
        for root in ("D:/Taadaa/tiktok-luot nuoi acc", "D:/Taadaa", "D:/Taadaa/tiktok-follow", "D:/Taadaa/automation-core"):
            candidates.append(Path(root) / "tools")
    tools_dir = next((p for p in candidates if (p / "healing_selector.py").is_file()), None)
    if tools_dir is None:
        raise ImportError("healing_selector.py not found (set HERMES_CRON_TOOLS_DIR)")
    spec = importlib.util.spec_from_file_location("healing_selector", tools_dir / "healing_selector.py")
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load healing_selector from {tools_dir}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.determine_healing_row, tools_dir


def _determine_row(now: datetime) -> tuple[int, int, str, bool] | None:
    """Return (row, session_index, window_key, is_rest_day) or None if dead-zone / unmapped time window.

    Session 1: 06:00, 12:00, 18:00 (Feed only)
    Session 2: 08:00, 14:00, 20:00 (Feed + Upload/Follow hook)
    """
    hour = now.hour
    minute = now.minute

    # Dead zone: 21:30 -> 05:59 (Đêm nghỉ hoàn toàn, bỏ ca 0h đêm)
    if hour < 6 or (hour == 21 and minute >= 30) or hour >= 22:
        return None

    # Match exact or nearest window slot
    slot_key: tuple[int, int] | None = None
    window_suffix: str = ""

    if hour == 6:
        slot_key = (6, 0)
        window_suffix = "06"
    elif hour == 8:
        slot_key = (8, 0)
        window_suffix = "08"
    elif hour == 12:
        slot_key = (12, 0)
        window_suffix = "12"
    elif hour == 14:
        slot_key = (14, 0)
        window_suffix = "14"
    elif hour == 18:
        slot_key = (18, 0)
        window_suffix = "18"
    elif hour == 20:
        slot_key = (20, 0)
        window_suffix = "20"
    else:
        return None

    slots = _SCHEDULE.get(slot_key)
    if slots is None:
        return None

    session_index = 2 if slot_key in ((8, 0), (14, 0), (20, 0)) else 1

    cycle_day = (now.date().toordinal() - BASE_ORDINAL) % 4
    cycle_idx = (now.date().toordinal() - BASE_ORDINAL) // 4
    if cycle_day in (0, 1) and not _is_cycle_odd_first(cycle_idx):
        effective_day = 1 - cycle_day
    else:
        effective_day = cycle_day

    target_row = slots[effective_day]
    is_rest_day = False
    if target_row is None:
        window_label = f"{slot_key[0]:02d}:{slot_key[1]:02d}"
        try:
            determine_healing_row, tools_dir = _load_determine_healing_row()
            row = determine_healing_row(now, slot_key, cycle_day, cycle_idx)
            sys.stdout.write(json.dumps({
                "event": "healing_row_selected",
                "row": row,
                "window": window_label,
                "cycle_day": cycle_day,
                "cycle_idx": cycle_idx,
                "tools_dir": str(tools_dir),
            }, sort_keys=True) + "\n")
        except Exception as exc:
            if cycle_day == 2:
                row = 3 if (cycle_idx % 2 == 0) else 4
            elif slot_key in ((6, 0), (8, 0)):
                row = 3
            elif slot_key in ((12, 0), (14, 0)):
                row = 4
            else:
                row = 5 if (cycle_idx % 2 == 0) else 6
            sys.stderr.write(json.dumps({
                "event": "healing_row_fallback",
                "row": row,
                "window": window_label,
                "cycle_day": cycle_day,
                "cycle_idx": cycle_idx,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }, sort_keys=True) + "\n")
        is_rest_day = True
    else:
        row = target_row

    window_key = f"{now.date().isoformat()}T{window_suffix}"
    return row, session_index, window_key, is_rest_day


# ---------------------------------------------------------------------------
# Helpers kept from original wrapper
# ---------------------------------------------------------------------------

def repo_root() -> Path:
    """Resolve the repository root (pinned env wins, then walk up to .git)."""
    pinned = os.environ.get("HERMES_CRON_REPO")
    if pinned:
        candidate = Path(pinned)
        if (candidate / ".git").is_dir() or (candidate / ".git").is_file():
            return candidate
    for root in ("D:/Taadaa/tiktok-luot nuoi acc",):
        candidate = Path(root)
        if (candidate / ".git").is_dir() or (candidate / ".git").is_file():
            return candidate
    try:
        cwd = Path(os.getcwd()).resolve()
        if (cwd / ".git").is_dir() or (cwd / ".git").is_file():
            return cwd
    except OSError:
        pass
    here = Path(__file__).resolve()
    for ancestor in (here, *here.parents):
        marker = ancestor / ".git"
        if marker.is_dir() or marker.is_file():
            return ancestor
    return here.parents[1]


def target_python() -> str:
    """Resolve the target Python as a Windows path (CreateProcess-safe)."""
    value = os.environ.get(TARGET_PYTHON_ENV) or TARGET_PYTHON_DEFAULT
    if value.startswith("/") and len(value) > 2 and value[2] == "/":
        drive = f"{value[1].upper()}:"
        rest = value[3:].replace("/", "\\")
        return drive + "\\" + rest
    return value


def now_hcmc() -> datetime:
    override = os.environ.get(NOW_ENV)
    if override:
        dt = datetime.fromisoformat(override)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=HCMC)
        return dt
    return datetime.now(HCMC)


def is_activated(env: Mapping[str, str]) -> bool:
    if env.get(ACTIVATION_ENV) == "1":
        return True
    permit = env.get(PERMIT_ENV) or _default_permit_file()
    if permit:
        p = Path(permit)
        try:
            return p.is_file() and not p.is_symlink()
        except OSError:
            return False
    return False


def _default_permit_file() -> Path:
    return repo_root() / "runtime" / "hermes-cron" / "permits" / f"{Path(__file__).stem}.permit"


def repo_env_overrides() -> dict[str, str]:
    """Repo-anchored env fallback for a cron run (kept for backwards compat)."""
    path = repo_root() / "runtime" / "hermes-cron" / "env.json"
    try:
        if not path.is_file() or path.is_symlink():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, (str, int))}


def merged_env(env: Mapping[str, str]) -> dict[str, str]:
    merged = dict(env)
    for key, value in repo_env_overrides().items():
        merged.setdefault(key, value)
    return merged


# ---------------------------------------------------------------------------
# State de-dup
# ---------------------------------------------------------------------------

def _load_state(state_file: Path | str = STATE_FILE) -> dict:
    try:
        p = Path(state_file)
        if p.is_file() and not p.is_symlink():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return {}


def _save_state(row: int, window_key: str, now: datetime, state_file: Path | str = STATE_FILE) -> None:
    p = Path(state_file)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "last_row": row,
        "last_window": window_key,
        "last_run_at": now.isoformat(),
    }
    tmp = p.parent / f".runner_simple_state.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(p))


def _already_ran(window_key: str, state_file: Path = STATE_FILE) -> bool:
    state = _load_state(state_file)
    return state.get("last_window") == window_key


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------

def _preflight_ensure_accounts(row: int, window_key: str, cluster: dict[str, Any] | None = None) -> None:
    """Check và tự động reg bù tài khoản nếu Row bị trống (hỗ trợ cả Kibe và Admin).
    Dùng marker file .preflight_<cluster>_<window_key> để chỉ chạy đúng 1 lần duy nhất mỗi window, chống spam loop 15 phút.
    """
    cluster = cluster or CLUSTERS[0]
    cluster_name = cluster.get("name", "kibe")
    state_file = cluster.get("state_file")
    cluster_state_dir = Path(state_file).parent if state_file else STATE_DIR
    cluster_state_dir.mkdir(parents=True, exist_ok=True)

    marker = cluster_state_dir / f".preflight_{cluster_name}_{window_key}"
    if marker.exists():
        sys.stdout.write(f"tiktok_runner [{cluster_name}]: preflight already executed for window {window_key}, skipping.\n")
        return

    ensure_script = Path(r"D:\Taadaa\tools\ensure_row_accounts.py")
    if not ensure_script.is_file():
        return

    try:
        marker_payload = {
            "timestamp": datetime.now().isoformat(),
            "cluster": cluster_name,
            "row": row,
            "status": "running",
        }
        marker.write_text(json.dumps(marker_payload), encoding="utf-8")
        sys.stdout.write(f"tiktok_runner [{cluster_name}]: preflight checking accounts for Row {row} (window {window_key})...\n")
        sys.stdout.flush()

        child_env = dict(os.environ)
        child_env.pop("ADB_SERVER_SOCKET", None)
        if cluster.get("host_config"):
            child_env["TAADAA_HOST_CONFIG"] = cluster["host_config"]

        if cluster.get("use_ssh") and cluster_name == "admin":
            ssh_host = str(cluster.get("admin_ssh_host") or "admin-farm")
            host_cfg = cluster.get("host_config") or r"D:\Taadaa\machine-config\admin.yaml"
            ps_script = (
                "$env:PYTHONIOENCODING = 'utf-8'\n"
                "$env:PYTHONUTF8 = '1'\n"
                f"$env:TAADAA_HOST_CONFIG = '{host_cfg}'\n"
                f"& 'D:/Taadaa/python-envs/automation/Scripts/python.exe' 'D:/Taadaa/tools/ensure_row_accounts.py' {int(row)}"
            )
            b64 = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
            remote_ps = (
                "powershell -NoProfile -NonInteractive -WindowStyle Hidden "
                f"-ExecutionPolicy Bypass -EncodedCommand {b64}"
            )
            preflight_cmd = ["ssh", "-o", "ConnectTimeout=10", ssh_host, remote_ps]
        else:
            if cluster.get("adb_server_socket"):
                child_env["ADB_SERVER_SOCKET"] = cluster["adb_server_socket"]
            preflight_cmd = [target_python(), str(ensure_script), str(row)]

        res = subprocess.run(
            preflight_cmd,
            check=False,
            timeout=5400,
            env=child_env,
            creationflags=0x08000000 if sys.platform == "win32" else 0,
        )
        if res and res.returncode == 0:
            marker_payload["status"] = "success"
            marker_payload["completed_at"] = datetime.now().isoformat()
            marker.write_text(json.dumps(marker_payload), encoding="utf-8")
        else:
            rc = getattr(res, "returncode", -1)
            sys.stderr.write(f"tiktok_runner [{cluster_name}]: preflight ensure_row_accounts failed (code {rc}), releasing marker\n")
            marker.unlink(missing_ok=True)
    except Exception as exc:
        sys.stderr.write(f"tiktok_runner [{cluster_name}]: preflight ensure_row_accounts error: {exc}\n")
        marker.unlink(missing_ok=True)


def _ssot_db_path() -> str:
    return os.environ.get("TAADAA_FARM_MASTER_DB") or r"D:/Taadaa/data/farm_master.db"


def _get_machines_for_row(
    row: int,
    workbook_path: str = ACCOUNT_WORKBOOK,
    cluster_name: str | None = None,
) -> list[int]:
    """Đọc workbook và trả về danh sách machine_id có account hợp lệ ở slot tương ứng."""
    # Step 1: Đọc danh sách machine_id từ SQLite SSOT (farm_master.db)
    ssot_db = _ssot_db_path()
    if not os.path.exists(ssot_db):
        sys.stderr.write(f"tiktok_runner: SQLite SSOT khong ton tai: {ssot_db}\n")
        return []
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{ssot_db}?mode=ro", uri=True)
        try:
            cur = conn.cursor()
            if row == 0:
                cur.execute(
                    "SELECT DISTINCT machine_id FROM tiktok_accounts "
                    "WHERE username IS NOT NULL AND TRIM(username) != '' AND LOWER(TRIM(username)) != 'none' "
                    "ORDER BY machine_id"
                )
            else:
                cur.execute(
                    "SELECT DISTINCT machine_id FROM tiktok_accounts "
                    "WHERE ((video_slot - 1) % 8) + 1 = ? "
                    "AND username IS NOT NULL AND TRIM(username) != '' AND LOWER(TRIM(username)) != 'none' "
                    "ORDER BY machine_id",
                    (row,),
                )
            machines = sorted(int(r[0]) for r in cur.fetchall() if str(r[0]).strip().isdigit())
            if cluster_name == "kibe":
                machines = [m for m in machines if m < 200]
            elif cluster_name == "admin":
                machines = [m for m in machines if m >= 200]
            return machines
        finally:
            conn.close()
    except Exception as exc:
        sys.stderr.write(f"tiktok_runner: loi doc SQLite SSOT: {exc}\n")
        return []


def _count_valid_accounts_for_row(row: int, workbook_path: str = ACCOUNT_WORKBOOK) -> int:
    """Đếm số account hợp lệ cho row trong workbook chỉ định."""
    return len(_get_machines_for_row(row, workbook_path=workbook_path))


def _load_filter_healthy_machines():
    """Load filter_healthy_machines from tools/pre_session_device_gate.py without touching sys.path."""
    try:
        from pre_session_device_gate import filter_healthy_machines as _fn
        return _fn
    except ImportError:
        pass

    env_tools = os.environ.get("HERMES_CRON_TOOLS_DIR")
    if not env_tools:
        env_tools = repo_env_overrides().get("HERMES_CRON_TOOLS_DIR")
    candidates = [Path(env_tools)] if env_tools else []
    candidates += [p / "tools" for p in Path(__file__).resolve().parents]
    if not env_tools:
        for root in ("D:/Taadaa/tiktok-luot nuoi acc", "D:/Taadaa", "D:/Taadaa/tiktok-follow", "D:/Taadaa/automation-core"):
            candidates.append(Path(root) / "tools")
    gate_path = next((p / "pre_session_device_gate.py" for p in candidates if (p / "pre_session_device_gate.py").is_file()), None)
    if gate_path is None:
        fixed_path = Path(r"D:\Taadaa\tools\pre_session_device_gate.py")
        if fixed_path.is_file():
            gate_path = fixed_path
    if gate_path is None:
        raise ImportError("pre_session_device_gate.py not found")
    spec = importlib.util.spec_from_file_location("pre_session_device_gate", gate_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load pre_session_device_gate from {gate_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, "filter_healthy_machines")


def filter_healthy_machines(machine_ids: list[int]) -> list[int]:
    """Pre-session device readiness gate helper calling pre_session_device_gate.py."""
    fn = _load_filter_healthy_machines()
    return fn(machine_ids)


def _scrape_pre_session_following(
    row: int,
    session_index: int,
    account_workbook: str,
    machines: list[int] | None = None,
    shift_ca: int | None = None,
) -> list[str]:
    # Bước 1: Đọc workbook lấy danh sách tài khoản theo từng máy
    uids: set[str] = set()
    try:
        from automation_core import farm_db

        machine_slots: dict[int, list[str]] = {}
        for acc in farm_db.load_accounts():
            if acc.machine is None:
                continue
            u = acc.username.strip().lstrip("@")
            machine_slots.setdefault(acc.machine, []).append("" if u.lower() == "none" else u)

        # Bước 2: Xác định row cho từng máy theo dynamic pool hoặc cấu hình
        active_machines = machines if machines else list(machine_slots.keys())
        row_by_machine: dict[int, int] = {}
        today_iso = now_hcmc().date().isoformat()
        if row == 0 and shift_ca is not None:
            st_path = Path("D:/Taadaa/runtime/kibe/cron-state/shift_pool_cycle_state.json")
            if st_path.exists():
                try:
                    with open(st_path, "r", encoding="utf-8") as f:
                        st_data = json.load(f)
                    # Chỉ lấy session cache nếu thuộc đúng ngày hôm nay; nếu của ngày cũ, để rỗng để fallback cào cả shift pool
                    if st_data.get("date") == today_iso:
                        ca_sessions = st_data.get("today_shift_sessions", {}).get(str(shift_ca), {})
                        for m_str, r_idx in ca_sessions.items():
                            if str(m_str).isdigit() and isinstance(r_idx, int) and r_idx > 0:
                                row_by_machine[int(m_str)] = r_idx
                except Exception:
                    pass

        # Bước 3: Lọc danh sách username cần cào
        shift_pools = {1: (1, 2, 7), 2: (3, 4, 8), 3: (5, 6)}
        fallback_rows = shift_pools.get(shift_ca, (1, 2, 3, 4, 5, 6, 7, 8)) if row == 0 else (row,)

        for m in active_machines:
            slots = machine_slots.get(m, [])
            if not slots:
                continue
            target_r = row_by_machine.get(m)
            if target_r is not None and 1 <= target_r <= len(slots):
                u = slots[target_r - 1]
                if u:
                    uids.add(u)
            else:
                for r_cand in fallback_rows:
                    if 1 <= r_cand <= len(slots):
                        u = slots[r_cand - 1]
                        if u:
                            uids.add(u)

        # Bước 4: Gọi tracker cào baseline snapshot
        if uids:
            tracker_script = r"D:\Taadaa\tools\tiktok_account_tracker.py"
            cmd = [
                target_python(),
                tracker_script,
                "--usernames",
                *sorted(uids),
                "--workers",
                str(min(25, len(uids))),
            ]
            kwargs: dict[str, Any] = {"capture_output": True, "timeout": 180, "check": False}
            if sys.platform == "win32":
                kwargs["creationflags"] = 0x08000000
            subprocess.run(cmd, **kwargs)
    except Exception as exc:
        logger.warning("tiktok_runner: pre-session scrape failed: %s", exc)
    return sorted(uids)


# ---------------------------------------------------------------------------
# Spawn
# ---------------------------------------------------------------------------

def _spawn_feed_session(
    row: int,
    session_index: int,
    now: datetime,
    is_rest_day: bool = False,
    account_workbook: str = ACCOUNT_WORKBOOK,
    artifact_base: Path = ARTIFACT_BASE,
    host_config: str | None = None,
    adb_server_socket: str | None = None,
    machines: list[int] | None = None,
    shift_ca: int | None = None,
) -> int:
    """Spawn run-feed-session.ps1 for the given Row and SessionIndex."""
    # Pre-session scrape T0: lấy baseline followingCount cho Row hiện tại
    _scrape_pre_session_following(row, session_index, account_workbook, machines=machines, shift_ca=shift_ca)
    repo = repo_root()
    ps1_path = repo / "scripts" / "run-feed-session.ps1"
    if not ps1_path.is_file():
        sys.stderr.write(f"tiktok_runner: PS1 not found at {ps1_path}\n")
        return 3

    ps1_win = str(ps1_path).replace("/", "\\")

    date_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H%M%S")
    artifact_root = str(artifact_base / date_str / f"row-{row}-{time_str}").replace("/", "\\")

    argv = [
        "powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass",
        "-File", ps1_win,
        "-Python", target_python(),
        "-Row", str(row),
        "-SessionIndex", str(session_index),
        # Cơ chế cơ hội (Opportunistic Upload): Cho phép upload ở cả Phiên 1 & Phiên 2.
        # Hệ thống có sổ cái shift_upload_history.json tự động chặn nếu phiên trước đã đăng thành công.
        "-AllowUploadHook",
        "-Preset", "full",
        "-AccountWorkbook", account_workbook.replace("/", "\\"),
        "-ArtifactRoot", artifact_root,
        "-SkipAccountWorkbookSync",
        "-LocalRun",
        "-MachineStartStaggerMs", "2000,8000",
        "-RandomizeMachineOrder",
        "-Run",
    ]
    if shift_ca is not None:
        argv += ["-ShiftCa", str(shift_ca)]
    if machines is not None and len(machines) > 0:
        argv += ["-Machines", ",".join(str(m) for m in sorted(set(machines)))]

    child_env = dict(os.environ)
    if is_rest_day and row != 0:
        child_env["TAADAA_REST_DAY_NO_FOLLOW"] = "1"
    else:
        child_env.pop("TAADAA_REST_DAY_NO_FOLLOW", None)
    if host_config:
        child_env["TAADAA_HOST_CONFIG"] = host_config
    if adb_server_socket:
        child_env["ADB_SERVER_SOCKET"] = adb_server_socket
    else:
        child_env.pop("ADB_SERVER_SOCKET", None)
    child_env.setdefault("FARM_WIFI_PROFILES_FILE", r"D:\Taadaa\machine-config\farm_wifi_profiles.json")
    kwargs: dict = {
        "cwd": str(repo),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "env": child_env,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000200  # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(argv, **kwargs)
    sys.stdout.write(
        f"tiktok_runner: spawned Row{row} pid={proc.pid} [host={host_config} socket={adb_server_socket}]\n"
    )
    return 0


# Step 1: Launch Admin feed session locally via SSH with detached breakaway flag and fallback
CREATE_BREAKAWAY_FROM_JOB = 0x01000008


def _spawn_admin_feed_session_ssh(
    cluster: Mapping[str, Any],
    *,
    row: int,
    session_index: int,
    window_key: str,
    now: datetime,
    is_rest_day: bool = False,
    account_workbook: str | None = None,
    artifact_base: Path | None = None,
    host_config: str | None = None,
    adb_server_socket: str | None = None,
    machines: list[int] | None = None,
    shift_ca: int | None = None,
) -> int | None:
    ssh_host = str(cluster.get("admin_ssh_host") or "admin-farm")
    date_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%H%M%S")
    artifact_dir = f"D:/Taadaa/runtime/admin/live/{date_str}/row-{row}-{time_str}"
    python_exe = "D:/Taadaa/python-envs/automation/Scripts/python.exe"
    workbook_path = "D:/OneDrive/TaadaaData/admin/taikhoan_run_safe.xlsx"
    ps_script = "D:/Taadaa/tiktok-luot nuoi acc/scripts/run-feed-session.ps1"

    # Step 2: Match PowerShell parameter names to run-feed-session.ps1
    ps_tokens = [
        "&",
        f"'{ps_script}'",
        "-Python",
        f"'{python_exe}'",
        "-Row",
        str(row),
        "-SessionIndex",
        str(session_index),
        "-AllowUploadHook",
        "-Preset",
        "full",
        "-AccountWorkbook",
        f"'{workbook_path}'",
        "-ArtifactRoot",
        f"'{artifact_dir}'",
        "-SkipAccountWorkbookSync",
        "-LocalRun",
        "-MachineStartStaggerMs",
        "2000,8000",
        "-RandomizeMachineOrder",
        "-Run",
    ]
    if shift_ca is not None:
        ps_tokens += ["-ShiftCa", str(shift_ca)]
    if machines is not None and len(machines) > 0:
        machines_csv = ",".join(str(m) for m in sorted(set(machines)))
        ps_tokens += ["-Machines", f"'{machines_csv}'"]

    # Step 3: Build remote PowerShell command for Admin farm
    ps1_args = " ".join(ps_tokens[2:])
    ps_script_str = (
        "$env:PYTHONIOENCODING = 'utf-8'\n"
        "$env:PYTHONUTF8 = '1'\n"
        "Set-Location 'D:\\Taadaa\\tiktok-luot nuoi acc'\n"
        f"& powershell -NoProfile -ExecutionPolicy Bypass -File .\\scripts\\run-feed-session.ps1 -DisableSessionJitter {ps1_args}"
    )
    b64_str = base64.b64encode(ps_script_str.encode("utf-16le")).decode("ascii")
    remote_ps_cmd = f"powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand {b64_str}"
    ssh_cmd = ["ssh", "-o", "ConnectTimeout=10", ssh_host, remote_ps_cmd]

    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | CREATE_BREAKAWAY_FROM_JOB
    else:
        kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(ssh_cmd, **kwargs)
        sys.stdout.write(
            f"tiktok_runner: spawned Admin SSH Row{row} pid={proc.pid} host={ssh_host} artifact={artifact_dir}\n"
        )
        return 0
    except Exception as exc:
        logger.warning(
            "tiktok_runner [%s]: SSH spawn via %s failed (%s); falling back to _spawn_feed_session",
            cluster.get("name", "admin"),
            ssh_host,
            exc,
        )
        return None


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)


def _resolve_account_workbook(cluster: dict[str, Any]) -> str:
    """Nguồn dữ liệu là SQLite SSOT; trả về tag đường dẫn cấu hình cũ (không đọc file) nếu DB sẵn sàng."""
    ssot_db = Path(_ssot_db_path())
    wb_path = str(cluster.get("account_workbook", "") or "")
    if ssot_db.is_file() and ssot_db.stat().st_size > 0:
        return wb_path or "sqlite-ssot"
    logger.error("account_source_unavailable ssot=%s cluster=%s", ssot_db, cluster.get("name"))
    return ""


def main(argv: Sequence[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if args:
        sys.stderr.write("tiktok_runner: no arguments accepted (use activation env)\n")
        return 2

    env = merged_env(os.environ)
    if not is_activated(env):
        return 0

    now = now_hcmc()

    result = _determine_row(now)
    if result is None:
        return 0

    row, session_index, window_key, is_rest_day = result

    # Xác định ca nuôi (Shift Ca) dựa theo khung giờ
    hour = now.hour
    shift_ca = 1 if hour in (6, 8) else (2 if hour in (12, 14) else (3 if hour in (18, 20) else None))
    # Toàn bộ ca nuôi chạy cơ chế dynamic (row = 0) kết hợp shift-pool + 3 phễu dưỡng sinh
    use_dynamic = os.environ.get("USE_DYNAMIC_FEED", "1") == "1"
    effective_feed_row = 0 if (use_dynamic and shift_ca is not None) else row
    if effective_feed_row == 0:
        is_rest_day = False

    # Chạy tuần tự qua các cụm Farm (Kibe Local + Admin Remote)
    overall_rc = 0
    rest_tag = " [REST DAY - PURE FEED]" if is_rest_day else ""

    for cluster in CLUSTERS:
        cluster_name = cluster["name"]
        cluster_wb = _resolve_account_workbook(cluster)
        if not cluster_wb:
            logger.error("cluster_skipped_account_workbook_unavailable cluster=%s", cluster_name)
            continue
        cluster_state = cluster["state_file"]
        cluster_artifact = cluster["artifact_base"]

        if _already_ran(window_key, state_file=cluster_state):
            continue

        if effective_feed_row > 0:
            _preflight_ensure_accounts(effective_feed_row, window_key, cluster=cluster)

        row_machines = _get_machines_for_row(effective_feed_row, workbook_path=cluster_wb, cluster_name=cluster_name)
        valid_count = len(row_machines)
        if valid_count == 0:
            sys.stdout.write(
                f"tiktok_runner [{cluster_name}]: Row {effective_feed_row} co 0 account hop le trong {cluster_wb}, skipping current tick (will retry next tick).\n"
            )
            continue

        row_desc = f"Dynamic Pool Ca {shift_ca} (Row 0)" if effective_feed_row == 0 else f"Row {effective_feed_row}"
        sys.stdout.write(
            f"tiktok_runner [{cluster_name}]: {row_desc} co {valid_count} accounts hop le{rest_tag}.\n"
        )

        # Pre-Session Device Readiness Gate (Claude Sonnet 5.5 design)
        healthy_machines: list[int] | None = None
        try:
            healthy_machines = filter_healthy_machines(row_machines)
            logger.info(
                "tiktok_runner [%s]: pre-session device readiness gate passed: %d/%d healthy machines (%s)",
                cluster_name,
                len(healthy_machines),
                len(row_machines),
                healthy_machines,
            )
            sys.stdout.write(
                f"tiktok_runner [{cluster_name}]: Pre-session device readiness gate: {len(healthy_machines)}/{len(row_machines)} healthy machines.\n"
            )
            if row_machines and len(healthy_machines) == 0:
                logger.warning(
                    "tiktok_runner [%s]: no healthy machines for row %s (%d candidates); skipping this tick",
                    cluster_name,
                    row,
                    len(row_machines),
                )
                sys.stdout.write(
                    f"tiktok_runner [{cluster_name}]: Row {row} khong co machine healthy nao trong {len(row_machines)} candidate, skipping current tick.\n"
                )
                continue
        except Exception as exc:
            logger.warning(
                "tiktok_runner [%s]: pre-session device readiness gate check failed: %s; continuing to spawn session (fail-safe)",
                cluster_name,
                exc,
            )

        cluster_host_cfg = cluster.get("host_config")
        cluster_adb_socket = cluster.get("adb_server_socket")
        if cluster.get("use_ssh") and cluster_name == "admin":
            rc = _spawn_admin_feed_session_ssh(
                cluster,
                row=effective_feed_row,
                session_index=session_index,
                window_key=window_key,
                now=now,
                is_rest_day=is_rest_day,
                account_workbook=cluster_wb,
                artifact_base=cluster_artifact,
                host_config=cluster_host_cfg,
                adb_server_socket=cluster_adb_socket,
                machines=healthy_machines,
                shift_ca=shift_ca if effective_feed_row == 0 else None,
            )
            if rc is None:
                logger.error("tiktok_runner [%s]: SSH spawn failed; refusing 5037 fallback", cluster_name)
                rc = 1
        else:
            rc = _spawn_feed_session(
                effective_feed_row,
                session_index,
                now,
                is_rest_day=is_rest_day,
                account_workbook=cluster_wb,
                artifact_base=cluster_artifact,
                host_config=cluster_host_cfg,
                adb_server_socket=cluster_adb_socket,
                machines=healthy_machines,
                shift_ca=shift_ca if effective_feed_row == 0 else None,
            )
        if rc == 0:
            _save_state(row, window_key, now, state_file=cluster_state)
        else:
            overall_rc = rc

    return overall_rc


if __name__ == "__main__":
    raise SystemExit(main())
