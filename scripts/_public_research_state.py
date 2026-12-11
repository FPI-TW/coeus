"""外資公開研報下載的本機狀態：下載紀錄、來源健康度、排程設定。

全部放在本機狀態目錄（預設 `data/public_research/`），**不放進 NAS 落地目錄**：NAS 那邊只該有 PDF，
同步殼 rsync 過去的每個檔都會被當成研報候選。

- `state.json`：`downloads`（以候選網址為鍵的下載紀錄）與 `health`（各來源最近幾輪的結果）。
  每下載完一篇就原子寫入一次，中斷後重跑不會重下已落地的檔。
- `schedule.json`：排程增量收錄的設定與最近一輪結果。
- `runs.log`：排程與手動執行的進度紀錄（超過上限只留尾段）。
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

STATE_FILE = "state.json"
SCHEDULE_FILE = "schedule.json"
RUN_LOG_FILE = "runs.log"
# 舊版（WIP）把狀態檔放在落地目錄裡，第一次啟動時讀進來接續。
LEGACY_STATE_NAME = ".download_state.json"
RUN_LOG_MAX_BYTES = 2 * 1024 * 1024
# 連續失敗幾輪算「失效」（adapter 多半是網站改版壞了，要人去看）。
BROKEN_AFTER = 3
# 增量收錄回看的重疊天數：網站常晚幾天才把文章掛上列表。
INCREMENTAL_OVERLAP_DAYS = 3


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


# ----- 下載紀錄與健康度 -----

@dataclass
class SourceHealth:
    last_attempt_at: str | None = None
    last_success_at: str | None = None
    consecutive_failures: int = 0
    last_error: str | None = None
    last_found: int | None = None
    last_landed: int | None = None
    last_failed: int | None = None
    total_landed: int = 0

    @property
    def status(self) -> str:
        """`never`／`ok`／`warn`／`broken`。"""
        if self.last_attempt_at is None:
            return "never"
        if self.consecutive_failures == 0:
            return "ok"
        if self.consecutive_failures >= BROKEN_AFTER:
            return "broken"
        return "warn"

    def to_public(self) -> dict[str, Any]:
        out = asdict(self)
        out["status"] = self.status
        return out


class StateStore:
    """`state.json` 的讀寫。同一時間只有一個下載工作在跑，寫入以鎖保護即可。"""

    def __init__(self, state_dir: Path, *, legacy_out_dir: Path | None = None) -> None:
        self.dir = state_dir
        self.path = state_dir / STATE_FILE
        self._lock = threading.Lock()
        raw = _read_json(self.path)
        if not isinstance(raw, dict) and legacy_out_dir is not None:
            legacy = _read_json(legacy_out_dir / LEGACY_STATE_NAME)
            raw = {"downloads": legacy} if isinstance(legacy, dict) else None
        raw = raw if isinstance(raw, dict) else {}
        downloads = raw.get("downloads")
        self.downloads: dict[str, dict[str, Any]] = downloads if isinstance(downloads, dict) else {}
        self.health: dict[str, SourceHealth] = {}
        for sid, h in (raw.get("health") or {}).items():
            if isinstance(h, dict):
                known = {k: v for k, v in h.items() if k in SourceHealth.__dataclass_fields__}
                self.health[sid] = SourceHealth(**known)
        self._by_sha: dict[str, str] = {
            str(v["sha256"]): str(v.get("path") or "")
            for v in self.downloads.values()
            if isinstance(v, dict) and v.get("status") == "ok" and v.get("sha256")
        }

    # 下載紀錄

    def is_done(self, key: str) -> bool:
        entry = self.downloads.get(key)
        return isinstance(entry, dict) and entry.get("status") == "ok"

    def entry(self, key: str) -> dict[str, Any] | None:
        entry = self.downloads.get(key)
        return entry if isinstance(entry, dict) else None

    def path_for_sha(self, sha256: str) -> str | None:
        return self._by_sha.get(sha256)

    def record(self, key: str, entry: dict[str, Any]) -> None:
        with self._lock:
            entry = {**entry, "at": _now_iso()}
            self.downloads[key] = entry
            if entry.get("status") == "ok" and entry.get("sha256"):
                self._by_sha.setdefault(str(entry["sha256"]), str(entry.get("path") or ""))
            self._flush()

    # 健康度

    def health_of(self, sid: str) -> SourceHealth:
        return self.health.get(sid) or SourceHealth()

    def record_source_run(
        self,
        sid: str,
        *,
        ok: bool,
        error: str | None = None,
        found: int | None = None,
        landed: int | None = None,
        failed: int | None = None,
    ) -> None:
        with self._lock:
            h = self.health.get(sid) or SourceHealth()
            now = _now_iso()
            h.last_attempt_at = now
            if found is not None:
                h.last_found = found
            if landed is not None:
                h.last_landed = landed
                h.total_landed += landed
            if failed is not None:
                h.last_failed = failed
            if ok:
                h.last_success_at = now
                h.consecutive_failures = 0
                h.last_error = error  # 部分失敗：仍算成功，但留下錯誤給人看
            else:
                h.consecutive_failures += 1
                h.last_error = error
            self.health[sid] = h
            self._flush()

    def _flush(self) -> None:
        health = {sid: asdict(h) for sid, h in self.health.items()}
        _atomic_write_json(self.path, {"downloads": self.downloads, "health": health})


def incremental_since(health: SourceHealth, *, today: date, lookback_days: int) -> str:
    """增量收錄的起始日：上次成功日往前留幾天重疊；從沒成功過就回看 lookback_days。"""
    if health.last_success_at:
        try:
            last = datetime.fromisoformat(health.last_success_at).date()
            return (last - timedelta(days=INCREMENTAL_OVERLAP_DAYS)).isoformat()
        except ValueError:
            pass
    return (today - timedelta(days=lookback_days)).isoformat()


# ----- 排程 -----

@dataclass
class ScheduleSettings:
    enabled: bool = False
    time: str = "07:30"  # 本機時間 HH:MM，每天一次
    sources: list[str] = field(default_factory=list)
    lookback_days: int = 14
    limit_per_source: int = 30
    last_run_at: str | None = None  # 本機時間 ISO，排程實際跑過才寫
    # 本機時間 ISO：設定生效的時刻。早於它的排程時刻不補跑（剛設定或改時間時不會立刻跑）。
    active_since: str | None = None
    last_result: dict[str, Any] | None = None

    def run_time(self) -> time:
        hh, mm = self.time.split(":")
        return time(int(hh), int(mm))

    def due_slot(self, now: datetime) -> datetime | None:
        """現在該補跑的那個排程時刻（今天或昨天的 HH:MM），已跑過或未啟用則 None。

        啟動晚於排程時刻（例如早上才開工具）時補跑一次，不會把錯過的每一天都補。
        """
        if not self.enabled or not self.sources:
            return None
        slot = datetime.combine(now.date(), self.run_time())
        if now < slot:
            slot -= timedelta(days=1)
        for mark in (self.last_run_at, self.active_since):
            if not mark:
                continue
            try:
                if datetime.fromisoformat(mark) >= slot:
                    return None
            except ValueError:
                pass
        return slot

    def next_run(self, now: datetime) -> datetime | None:
        if not self.enabled or not self.sources:
            return None
        if self.due_slot(now) is not None:
            return now
        slot = datetime.combine(now.date(), self.run_time())
        return slot if slot > now else slot + timedelta(days=1)


def validate_schedule_time(raw: str) -> str:
    try:
        hh, mm = raw.strip().split(":")
        t = time(int(hh), int(mm))
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"排程時間必須是 HH:MM：{raw!r}") from exc
    return f"{t.hour:02d}:{t.minute:02d}"


class ScheduleStore:
    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / SCHEDULE_FILE
        self._lock = threading.Lock()

    def load(self) -> ScheduleSettings:
        raw = _read_json(self.path)
        if not isinstance(raw, dict):
            return ScheduleSettings()
        known = {k: v for k, v in raw.items() if k in ScheduleSettings.__dataclass_fields__}
        try:
            s = ScheduleSettings(**known)
            validate_schedule_time(s.time)
            return s
        except (TypeError, ValueError):
            return ScheduleSettings()

    def save(self, settings: ScheduleSettings) -> None:
        with self._lock:
            _atomic_write_json(self.path, asdict(settings))


class RunLog:
    """追加寫入 runs.log；超過上限時只留後半。"""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / RUN_LOG_FILE
        self._lock = threading.Lock()

    def write(self, line: str) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {line}\n")
            try:
                if self.path.stat().st_size > RUN_LOG_MAX_BYTES:
                    data = self.path.read_bytes()[-RUN_LOG_MAX_BYTES // 2:]
                    cut = data.find(b"\n")
                    self.path.write_bytes(data[cut + 1:] if cut >= 0 else data)
            except OSError:
                pass
