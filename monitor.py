#!/usr/bin/env python3
"""
김치프리미엄 모니터 — 테더 김프 & 금 김프
스마트 알림: 방향성 기반 — 악화 시에만 재알림
금 김프: 단계별 알림 (0%, -1%, -2%, -3%...) + 변동 원인 분석
상태 저장: 레포 내 state.json (최근 10건 이력 + 마지막 알림값)
데이터 개선: 네이버 실시간 환율 API + 비정상값 검증 적용
"""

import os
import sys

if __name__ == "__main__" and sys.argv[1:] == ["--notify-transition"]:
    # 설치 단계가 실패한 run 에서도 돌아야 하므로 다른 import 보다 먼저 분기한다(표준 라이브러리 전용).
    from notify_transition import main as _notify_transition_main
    sys.exit(_notify_transition_main())

import json
import re
import math
import argparse
import html
import base64
import subprocess
import tempfile
import time
from datetime import datetime, timezone, timedelta
from state_lock import StateLockError, state_execution_lock
from quote_evidence import Quote, capture_quote
from run_timing import start_run

# ─── 상수 ───────────────────────────────────────────────
KST = timezone(timedelta(hours=9))
TROY_OUNCE_TO_GRAM = 31.1035
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
MAX_HISTORY = 10

# 금값 합리적 범위 (USD/oz)
GOLD_PRICE_MIN_USD = 1_000
GOLD_PRICE_MAX_USD = 10_000

# ─── 금 김프 단계별 알림 설정 ───────────────────────────
# low 방향: 0% 이하 진입 시 최초 알림, 이후 -1%, -2%, -3%... 단위로 알림
# high 방향: 기존과 동일 (GOLD_KIMP_HIGH 초과 시 알림)
GOLD_KIMP_STEP = 1.0  # 단계 간격 (1%p 단위)

# ─── 금 김프 거래 가능 판정 (2026-12-07) ─────────────────
# KRX 금시장은 평일 09:00~15:30 만 열린다. 장 밖에서는 국내 금이 마지막 체결가에 멈추고
# 국제 금만 움직여 김프가 가짜로 출렁인다 — 12-04(금) 마감 뒤 국제 금 +4% 로 주말 내내
# −3~−4% 알림이 나갔고, 12-07(월) 09:00 개장 직후 국내 금 +4.3% 로 김프는 +0.1% 였다.
# 장 밖·국제 시세 정지 중에는 단계 알림을 보내지 않고 상태도 건드리지 않는다.
KRX_GOLD_OPEN = (9, 0)
KRX_GOLD_CLOSE = (15, 30)
INTL_GOLD_MAX_AGE_MIN = 30      # Swissquote 호가가 이보다 오래되면 국제 시세 정지(주말·휴장)로 본다
GOLD_KIMP_SUSPECT = -8.0        # 장중 실시간인데도 이보다 낮으면 가격 오류 의심 — 매수 신호로 쓰지 않는다
GOLD_HOLD_NOTICE_RUNS = 4       # 평일 장중에 보류가 이만큼(30분 간격 = 2시간) 이어지면 판정 이상으로 1회 통지
GOLD_HOLD_KEY = "gold_hold"      # 알림 목록에서 보류 통지를 표시하는 키(상태의 gold_hold.notified 를 전송 확인 뒤 갱신)

# ─── 환경변수 ───────────────────────────────────────────
# Importing this module does not read credentials or load network clients.
TELEGRAM_BOT_TOKEN = ""
TELEGRAM_CHAT_ID = ""
USDT_KIMP_LOW = GOLD_KIMP_LOW = 0.0
USDT_KIMP_HIGH = GOLD_KIMP_HIGH = 10.0
GOLD_KIMP_BUY = -2.0  # 장중·실시간 확인된 김프가 이 이하면 "즉시 진입 구간"으로 강조
SOURCE_FAILURE_ALERT_AFTER = 3


def valid_number(value, label: str, *, positive=False) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label}: boolean is not a price or threshold")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label}: numeric value required") from None
    if not math.isfinite(number) or (positive and number <= 0):
        raise ValueError(f"{label}: finite{' positive' if positive else ''} value required")
    return number


def configure(environ):
    values = {
        name: valid_number(environ.get(name) or default, name)
        for name, default in (
            ("USDT_KIMP_LOW", "0"), ("USDT_KIMP_HIGH", "10"),
            ("GOLD_KIMP_LOW", "0"), ("GOLD_KIMP_HIGH", "10"),
            ("GOLD_KIMP_BUY", "-2"),
        )
    }
    for asset in ("USDT", "GOLD"):
        if values[f"{asset}_KIMP_LOW"] >= values[f"{asset}_KIMP_HIGH"]:
            raise ValueError(f"{asset}: LOW must be less than HIGH")
    # 즉시 진입선은 알림 시작선(LOW)보다 높을 수 없다 — 운영 변수 LOW 를 더 낮게 잡아 둔 경우
    # 봇 전체를 멈추지 않도록 LOW 로 맞춘다. 오류 의심선 이하만 설정 오류로 거부한다.
    values["GOLD_KIMP_BUY"] = min(values["GOLD_KIMP_BUY"], values["GOLD_KIMP_LOW"])
    if values["GOLD_KIMP_BUY"] <= GOLD_KIMP_SUSPECT:
        raise ValueError("GOLD_KIMP_BUY must be above the suspect floor")
    globals().update(values)
    globals()["TELEGRAM_BOT_TOKEN"] = environ.get("TELEGRAM_BOT_TOKEN") or ""
    globals()["TELEGRAM_CHAT_ID"] = environ.get("TELEGRAM_CHAT_ID") or ""


def _public_log() -> bool:
    """GitHub Actions 실행 로그는 공개 저장소라 누구나 본다. 운영 변수로 넣은 알림 임계값은
    여기에 싣지 않는다(2026-W50 보안 점검 낮음). 로컬·--dry-run 출력은 그대로다."""
    return os.environ.get("GITHUB_ACTIONS", "").lower() == "true"


def _requests():
    import requests
    return requests


def _ticker(symbol):
    import yfinance
    return yfinance.Ticker(symbol)


# ═══════════════════════════════════════════════════════
#  상태 관리
# ═══════════════════════════════════════════════════════

class StateError(RuntimeError):
    """State could not be loaded, persisted, or published safely."""


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate state key")
        result[key] = value
    return result


def validate_state(state: dict):
    if not isinstance(state, dict):
        raise ValueError("state must be an object")
    if not isinstance(state.get("history"), list) or not isinstance(state.get("last_alert"), dict):
        raise ValueError("history/list and last_alert/object are required")
    json.dumps(state, allow_nan=False)
    for entry in [*state["history"], *state["last_alert"].values()]:
        if not isinstance(entry, dict) or not isinstance(entry.get("time"), str):
            raise ValueError("state entry requires a timestamp")
        datetime.fromisoformat(entry["time"])
        for name in ("value", "usdt_kimp", "gold_kimp", "usd_krw", "intl_gold_usd_oz", "krx_gold_krw_g"):
            value = entry.get(name)
            if value is not None:
                if not isinstance(value, (int, float)) or isinstance(value, bool):
                    raise ValueError("state measurements must be JSON numbers")
                valid_number(value, name, positive=name in ("usd_krw", "intl_gold_usd_oz", "krx_gold_krw_g"))
    for key, entry in state["last_alert"].items():
        if key not in ("usdt_low", "usdt_high", "gold_low", "gold_high") or entry.get("value") is None:
            raise ValueError("invalid alert entry")
        if "step_level" in entry and (type(entry["step_level"]) is not int or entry["step_level"] < 0):
            raise ValueError("invalid alert step level")
    if "gold_hold" in state:
        hold = state["gold_hold"]
        if (not isinstance(hold, dict) or set(hold) != {"count", "notified"}
                or type(hold["count"]) is not int or hold["count"] < 0
                or type(hold["notified"]) is not bool):
            raise ValueError("invalid gold hold counter")
    health = state.get("health", {})
    if not isinstance(health, dict):
        raise ValueError("health must be an object")
    for entry in health.values():
        if not isinstance(entry, dict) or entry.get("status") not in ("ok", "error"):
            raise ValueError("invalid source health")
        if type(entry.get("consecutive_failures")) is not int or entry["consecutive_failures"] < 0:
            raise ValueError("invalid failure counter")
        for name in ("last_success", "last_failure", "first_failure", "last_warning"):
            if name in entry:
                datetime.fromisoformat(entry[name])


def load_state(state_file=None, *, required=False) -> dict:
    path = state_file or STATE_FILE
    try:
        with open(path, "r", encoding="utf-8") as f:
            state = json.load(f, object_pairs_hook=_unique_object)
        validate_state(state)
    except FileNotFoundError:
        if required:
            raise StateError("saved state is missing; publication refused") from None
        print("  [State] 신규 생성")
        return {"history": [], "last_alert": {}}
    except (OSError, ValueError, TypeError, OverflowError) as e:
        raise StateError(f"load failed ({type(e).__name__}); existing file preserved") from None
    print(f"  [State] 로드 성공: 이력 {len(state['history'])}건")
    return state


def publish_state(state_file):
    directory = os.path.dirname(os.path.abspath(__file__))
    actual = os.path.normcase(os.path.realpath(state_file))
    expected_path = os.path.normcase(os.path.realpath(os.path.join(directory, "state.json")))
    if actual != expected_path:
        raise StateError("only the repository state.json can be published")
    credential_url = None

    def git(*args, allowed=(0,), output=False):
        operation = args[4] if args[0] == "-c" else args[0]
        options = {}
        token = os.environ.get("KIMCHI_PUBLISH_TOKEN")
        if token:
            repository = os.environ.get("GITHUB_REPOSITORY", "")
            if (os.environ.get("GITHUB_ACTIONS") != "true" or
                    os.environ.get("GITHUB_SERVER_URL") != "https://github.com" or
                    not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)):
                raise StateError("publication credential context invalid")
            child_env = dict(os.environ)
            child_env.pop("KIMCHI_PUBLISH_TOKEN", None)
            if operation == "push":
                if credential_url is None:
                    raise StateError("publication credential target unverified")
                basic = base64.b64encode(("x-access-token:" + token).encode("utf-8")).decode("ascii")
                child_env.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="credential.helper",
                                 GIT_CONFIG_VALUE_0="", GIT_CONFIG_KEY_1=(
                                     "http." + credential_url + ".extraheader"),
                                 GIT_CONFIG_VALUE_1="AUTHORIZATION: basic " + basic,
                                 GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
            options["env"] = child_env
        try:
            result = subprocess.run(
                ["git", *args], cwd=directory, capture_output=True, text=True, timeout=30,
                **options,
            )
        except (OSError, UnicodeError, subprocess.TimeoutExpired) as e:
            raise StateError(f"git {operation} failed ({type(e).__name__})") from None
        if result.returncode not in allowed:
            raise StateError(f"git {operation} failed (rc={result.returncode})")
        if output:
            if not isinstance(getattr(result, "stdout", None), str):
                raise StateError(f"git {operation} returned invalid output")
            return result.stdout
        return result.returncode

    def context():
        # A previous commit may have succeeded while both pushes failed. Query
        # only local refs; uncertainty is an error, never evidence of publication.
        branch = git("symbolic-ref", "--quiet", "HEAD", output=True).strip()
        if not branch.startswith("refs/heads/") or any(c.isspace() for c in branch):
            raise StateError("state publication requires an attached branch")
        fields = git(
            "for-each-ref",
            "--format=%(refname)%00%(upstream)%00%(upstream:remotename)%00%(upstream:remoteref)",
            branch, output=True,
        ).rstrip("\n").split("\0")
        if len(fields) != 4 or fields[0] != branch:
            raise StateError("state publication upstream does not match the branch")
        _, upstream, remote, remote_ref = fields
        if (not remote or remote == "." or remote.startswith("-")
                or any(c.isspace() for c in remote + upstream + remote_ref)
                or not upstream.startswith(f"refs/remotes/{remote}/")
                or not remote_ref.startswith("refs/heads/")
                or remote_ref == "refs/heads/"):
            raise StateError("state publication requires a remote branch upstream")

        def revision(ref):
            value = git("rev-parse", "--verify", ref, output=True).strip()
            if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value):
                raise StateError("state publication returned an invalid revision")
            return value

        head, base = revision("HEAD"), revision(upstream)
        counts = git("rev-list", "--left-right", "--count", f"{base}...{head}", output=True).strip()
        match = re.fullmatch(r"([0-9]+)\s+([0-9]+)", counts)
        if match is None:
            raise StateError("state publication returned invalid ahead/behind counts")
        behind, ahead = map(int, match.groups())
        if behind:
            raise StateError("state publication branch is behind or diverged from upstream")
        if not ahead:
            if head != base:
                raise StateError("state publication revision/count mismatch")
            return branch, upstream, remote, remote_ref, base, head, ahead

        commits = git("rev-list", "--reverse", f"{base}..{head}", output=True).splitlines()
        if len(commits) != ahead or not commits or commits[-1] != head:
            raise StateError("state publication pending history is inconsistent")
        previous = base
        for commit in commits:
            if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
                raise StateError("state publication pending revision is invalid")
            metadata = git("show", "-s", "--format=%P%x00%an%x00%ae%x00%cn%x00%ce%x00%B",
                           commit, output=True).rstrip("\n").split("\0")
            expected = [previous, "kimp-bot", "bot@kimp-monitor", "kimp-bot",
                        "bot@kimp-monitor", "update state [skip ci]"]
            if metadata != expected:
                raise StateError("pending history contains an untrusted or non-linear commit")
            names = git("diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z",
                        commit, "--", output=True)
            if names != "state.json\0":
                raise StateError("pending history is not exclusively state.json changes")
            previous = commit
        return branch, upstream, remote, remote_ref, base, head, ahead

    before = context()
    if os.environ.get("KIMCHI_PUBLISH_TOKEN"):
        expected_url = "https://github.com/" + os.environ["GITHUB_REPOSITORY"]
        remote_urls = git("remote", "get-url", "--push", "--all", before[2], output=True).splitlines()
        if len(remote_urls) != 1 or remote_urls[0] not in {expected_url, expected_url + ".git"}:
            raise StateError("publication credential target invalid")
        credential_url = remote_urls[0]
    # Never stage over user work. --only commits the selected worktree path and
    # leaves unrelated index entries in place; already staged state is ambiguous.
    if git("diff", "--cached", "--quiet", "--", "state.json", allowed=(0, 1)):
        raise StateError("state.json already has staged changes; index preserved")
    git("ls-files", "--error-unmatch", "--", "state.json")
    changed = git("diff", "--quiet", "HEAD", "--", "state.json", allowed=(0, 1))
    if changed:
        if context() != before:
            raise StateError("state publication context changed before commit")
        git("-c", "user.name=kimp-bot", "-c", "user.email=bot@kimp-monitor",
            "commit", "--only", "-m", "update state [skip ci]", "--", "state.json")
        after = context()
        if after[:5] != before[:5] or after[6] != before[6] + 1:
            raise StateError("state publication context changed during commit")
        if git("show", "-s", "--format=%P", after[5], output=True).strip() != before[5]:
            raise StateError("state publication commit parent changed")
        # context() validates the entire linear state-only chain including this
        # new commit. A concurrent unrelated commit prevents publication.
        head, ahead = after[5:]
    else:
        head, ahead = before[5:]
    if not ahead:
        print("  [State] 변경사항·미게시 커밋 없음 — push 생략")
        return
    # Freeze the verified tip and target for both changed and retry-only paths.
    # Ignore push.default, configured push refspecs and automatic tag following.
    remote, remote_ref = before[2:4]
    push_args = ("push", "--no-follow-tags", "--", remote, f"{head}:{remote_ref}")
    # Retry the same push once; never fetch/rebase/force over competing state.
    for attempt in range(2):
        try:
            git(*push_args)
            print("  [State] git push 완료")
            return
        except StateError:
            if attempt == 1:
                raise
            print("  [State] push 실패 — 동일 커밋 1회 재시도")


def save_state(state: dict, *, publish=False, state_file=None):
    path = os.path.abspath(state_file or STATE_FILE)
    temporary = None
    try:
        validate_state(state)
        payload = json.dumps(state, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=os.path.dirname(path),
                                         prefix=".state-", suffix=".tmp", delete=False) as f:
            temporary = f.name
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        with open(temporary, "rb") as candidate_file:
            candidate = candidate_file.read()
        if candidate != payload.encode("utf-8"):
            raise ValueError("state candidate bytes differ")
        validate_state(json.loads(candidate, object_pairs_hook=_unique_object))
        os.replace(temporary, path)
        temporary = None
        print("  [State] 파일 저장 완료")
    except (OSError, ValueError, TypeError, OverflowError) as e:
        raise StateError(f"save failed ({type(e).__name__}); previous file preserved") from None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    if publish:
        publish_state(path)


def add_history(state: dict, usdt_kimp, gold_kimp, now: datetime,
                usd_krw=None, intl_gold_usd_oz=None, krx_gold_krw_g=None):
    for label, value in (("usdt_kimp", usdt_kimp), ("gold_kimp", gold_kimp),
                         ("usd_krw", usd_krw), ("intl_gold_usd_oz", intl_gold_usd_oz),
                         ("krx_gold_krw_g", krx_gold_krw_g)):
        if value is not None:
            valid_number(value, label, positive=label not in ("usdt_kimp", "gold_kimp"))
    entry = {
        "time":            now.isoformat(),
        "usdt_kimp":       round(usdt_kimp, 4) if usdt_kimp is not None else None,
        "gold_kimp":       round(gold_kimp, 4) if gold_kimp is not None else None,
        "usd_krw":         usd_krw,
        "intl_gold_usd_oz": intl_gold_usd_oz,
        "krx_gold_krw_g":  krx_gold_krw_g,
    }
    state.setdefault("history", []).append(entry)
    if len(state["history"]) > MAX_HISTORY:
        state["history"] = state["history"][-MAX_HISTORY:]


# ── 테더 김프용: 기존 방향성 알림 (변경 없음) ──────────

def should_alert(state: dict, key: str, current_value: float, now: datetime) -> tuple:
    """
    테더 김프 전용 — 방향성 기반 알림 판단 (기존 로직 유지)
    """
    current_value = valid_number(current_value, "premium")
    last_alert = state.get("last_alert", {})
    prev = last_alert.get(key)

    if prev is None:
        return True, "판정: 첫 알림"

    prev_value = prev["value"]
    diff       = current_value - prev_value

    if key.endswith("_low"):
        if current_value < prev_value:
            return True, f"변화: {prev_value:+.2f}% → {current_value:+.2f}% ({diff:+.2f}%p)"
        else:
            print(f"  [Filter] {key}: 이전 {prev_value:+.2f}% → 현재 {current_value:+.2f}% (개선 방향) — 알림 생략")
            return False, ""

    if key.endswith("_high"):
        if current_value > prev_value:
            return True, f"변화: {prev_value:+.2f}% → {current_value:+.2f}% ({diff:+.2f}%p)"
        else:
            print(f"  [Filter] {key}: 이전 {prev_value:+.2f}% → 현재 {current_value:+.2f}% (개선 방향) — 알림 생략")
            return False, ""

    return True, "알림"


# ── 금 김프용: 단계별 알림 ──────────────────────────────

def _get_gold_step_level(kimp_value: float, direction: str) -> int:
    """
    김프 값이 어느 '단계'에 있는지 계산
    
    direction="low" (하락 알림):
      0% 이하 진입 = level 0
      -1% 이하     = level 1
      -2% 이하     = level 2  ...
    
    direction="high" (상승 알림):
      GOLD_KIMP_HIGH 이상 진입 = level 0
      +1% 추가     = level 1
      +2% 추가     = level 2  ...
    """
    kimp_value = valid_number(kimp_value, "gold premium")
    if direction == "low":
        # GOLD_KIMP_LOW(예: 0%) 기준으로 아래로 얼마나 벗어났는지
        if kimp_value > GOLD_KIMP_LOW:
            return -1  # 아직 기준 미달 (알림 대상 아님)
        distance = GOLD_KIMP_LOW - kimp_value  # 양수
        return int(distance / GOLD_KIMP_STEP)  # 0, 1, 2, 3...
    else:  # high
        if kimp_value < GOLD_KIMP_HIGH:
            return -1
        distance = kimp_value - GOLD_KIMP_HIGH
        return int(distance / GOLD_KIMP_STEP)


def should_alert_gold_step(state: dict, key: str, current_value: float,
                           direction: str, now: datetime) -> tuple:
    """
    금 김프 단계별 알림 판단
    
    알림 발생 조건:
    1) 첫 진입 (이전 상태 없음)
    2) 새로운 단계에 진입 (level이 이전보다 높아짐)
    
    알림 안 하는 경우:
    - 같은 단계 내에서 소폭 변동
    - 개선 방향 (level이 낮아짐)
    """
    current_level = _get_gold_step_level(current_value, direction)
    
    if current_level < 0:
        # 기준 미달 — 알림 대상 아님
        return False, "", current_level
    
    last_alert = state.get("last_alert", {})
    prev = last_alert.get(key)
    
    if prev is None:
        # 첫 진입
        threshold = GOLD_KIMP_LOW if direction == "low" else GOLD_KIMP_HIGH
        step_threshold = (threshold - current_level * GOLD_KIMP_STEP if direction == "low"
                          else threshold + current_level * GOLD_KIMP_STEP)
        reason = f"단계: {current_level} ({fmt_pct_line(step_threshold)} 선 돌파) · 첫 알림"
        return True, reason, current_level
    
    prev_level = prev.get("step_level", 0)
    
    if current_level > prev_level:
        # 새 단계 진입 (악화)
        if direction == "low":
            step_threshold = GOLD_KIMP_LOW - (current_level * GOLD_KIMP_STEP)
            reason = (
                f"단계: {prev_level}→{current_level} ({fmt_pct_line(step_threshold)} 선 돌파)\n"
                f"변화: {prev['value']:+.2f}% → {current_value:+.2f}%"
            )
        else:
            step_threshold = GOLD_KIMP_HIGH + (current_level * GOLD_KIMP_STEP)
            reason = (
                f"단계: {prev_level}→{current_level} ({fmt_pct_line(step_threshold)} 선 돌파)\n"
                f"변화: {prev['value']:+.2f}% → {current_value:+.2f}%"
            )
        return True, reason, current_level
    
    # 같은 단계이거나 개선 방향
    if current_level < prev_level:
        print(f"  [Filter] {key}: Level {prev_level}→{current_level} (개선 방향) — 알림 생략")
    else:
        print(f"  [Filter] {key}: Level {current_level} 유지 "
              f"({prev['value']:+.2f}%→{current_value:+.2f}%) — 알림 생략")
    return False, "", current_level


def update_alert_state(state: dict, key: str, value: float, now: datetime,
                       step_level: int = None, extra: dict = None):
    """
    알림 상태 업데이트 (step_level, extra 데이터 포함 가능)
    """
    value = valid_number(value, "alert premium")
    entry = {
        # Keep comparison precision: rounding can make an identical quote look worse.
        "value": value,
        "time":  now.isoformat(),
    }
    if step_level is not None:
        entry["step_level"] = step_level
    if extra:
        entry.update(extra)
    state.setdefault("last_alert", {})[key] = entry


# ═══════════════════════════════════════════════════════
#  금 김프 변동 원인 분석
# ═══════════════════════════════════════════════════════

def analyze_gold_kimp_driver(
    state: dict,
    current_usd_krw: float,
    current_intl_gold_oz: float,
    current_krx_gold_g: float,
    *, now=None,
) -> str:
    """
    금 김프 변동의 주요 원인을 분석합니다.
    
    이전 상태(state.history 또는 last_alert)와 비교하여
    환율 / 국제 금값 / 국내 금값 각각의 변동률을 계산하고
    어느 요인이 김프 변동을 주도했는지 판별합니다.
    
    Returns:
        원인 분석 평문 (첫 줄 "변동 원인 · …", 마지막 줄 "주요인: …")
    """
    # 이전 데이터 찾기: last_alert → history 순으로 탐색
    prev_fx = None
    prev_intl_gold = None
    prev_krx_gold = None
    prev_time = None
    
    # 1) last_alert에서 금 관련 이전 데이터 확인
    last_alert = state.get("last_alert", {})
    for key in ["gold_low", "gold_high"]:
        if key in last_alert and "usd_krw" in last_alert[key]:
            prev_fx = last_alert[key].get("usd_krw")
            prev_intl_gold = last_alert[key].get("intl_gold_usd_oz")
            prev_krx_gold = last_alert[key].get("krx_gold_krw_g")
            prev_time = last_alert[key].get("time", "")
            break
    
    # 2) last_alert에 없으면 history에서 마지막 유효 데이터
    if prev_fx is None:
        for entry in reversed(state.get("history", [])):
            if entry.get("usd_krw") is not None and entry.get("intl_gold_usd_oz") is not None:
                prev_fx = entry["usd_krw"]
                prev_intl_gold = entry.get("intl_gold_usd_oz")
                prev_krx_gold = entry.get("krx_gold_krw_g")
                prev_time = entry.get("time", "")
                break
    
    if prev_fx is None or prev_intl_gold is None:
        return "변동 원인\n비교할 이전 시세 없음"
    
    # 변동률 계산
    fx_change_pct = ((current_usd_krw - prev_fx) / prev_fx) * 100
    intl_gold_change_pct = ((current_intl_gold_oz - prev_intl_gold) / prev_intl_gold) * 100
    
    krx_change_pct = None
    if prev_krx_gold and prev_krx_gold > 0:
        krx_change_pct = ((current_krx_gold_g - prev_krx_gold) / prev_krx_gold) * 100
    
    # 기간 표시
    period_str = ""
    if prev_time:
        try:
            prev_dt = datetime.fromisoformat(prev_time)
            now_dt = now if now is not None else datetime.now(KST)
            delta = now_dt - prev_dt
            hours = delta.total_seconds() / 3600
            if hours < 1:
                period_str = f"{int(delta.total_seconds() / 60)}분 전 대비"
            elif hours < 24:
                period_str = f"{hours:.1f}시간 전 대비"
            else:
                period_str = f"{delta.days}일 전 대비"
        except Exception:
            pass
    
    # ── 주요인 판별 ──
    # 금 김프 = (국내금 - 국제금×환율) / (국제금×환율)
    # 김프 하락 요인:
    #   - 환율 상승 → 국제금(원화 환산) 상승 → 김프 하락
    #   - 국제 금값 상승 → 국제금(원화 환산) 상승 → 김프 하락
    #   - 국내 금값 하락 → 김프 하락
    
    # 국제금(원화환산) 변동 = 환율변동 + 금값변동 (근사)
    intl_krw_change_approx = fx_change_pct + intl_gold_change_pct
    
    factors = []
    
    # 각 요인의 영향도 (절대값 기준으로 정렬)
    factor_list = [
        ("환율", fx_change_pct, current_usd_krw, prev_fx, "원"),
        ("국제금", intl_gold_change_pct, current_intl_gold_oz, prev_intl_gold, "$/oz"),
    ]
    if krx_change_pct is not None:
        factor_list.append(
            ("국내금", krx_change_pct, current_krx_gold_g, prev_krx_gold, "원/g")
        )
    
    # 영향도 순 정렬
    factor_list.sort(key=lambda x: abs(x[1]), reverse=True)
    
    lines = []
    # 첫 줄은 섹션 제목(메시지에서 굵게), 나머지는 평문 — 로그에도 그대로 찍힌다.
    lines = [f"변동 원인 · {period_str}" if period_str else "변동 원인"]
    labels = {"환율": "원/달러", "국제금": "국제 금", "국내금": "국내 금"}

    for name, change_pct, current, prev, unit in factor_list:
        if abs(change_pct) < 0.01:
            move = "보합"
        elif change_pct > 0:
            move = f"↑ {change_pct:+.2f}%"
        else:
            move = f"↓ {change_pct:+.2f}%"

        if unit == "$/oz":
            span = f"${prev:,.0f} → ${current:,.0f}/oz"
        else:
            span = f"{prev:,.0f}{unit} → {current:,.0f}{unit}"
        lines.append(f"• {labels.get(name, name)} {move}")
        lines.append(f"  {span}")
    
    # 주요인 한 줄 요약
    top_name, top_change, _, _, _ = factor_list[0]
    if abs(top_change) >= 0.05:
        if top_name == "환율":
            if top_change > 0:
                summary = f"주요인: 환율 상승 → 국제 금(원화) 비싸짐 → 김프 하락"
            else:
                summary = f"주요인: 환율 하락 → 국제 금(원화) 싸짐 → 김프 상승"
        elif top_name == "국제금":
            if top_change > 0:
                summary = f"주요인: 국제 금값 상승 → 국제 금(원화) 비싸짐 → 김프 하락"
            else:
                summary = f"주요인: 국제 금값 하락 → 국제 금(원화) 싸짐 → 김프 상승"
        elif top_name == "국내금":
            if top_change > 0:
                summary = f"주요인: 국내 금값 상승 → 김프 상승"
            else:
                summary = f"주요인: 국내 금값 하락 → 김프 하락"
        else:
            summary = f"주요인: {top_name} ({top_change:+.2f}%)"
        lines.append(summary)
    else:
        lines.append("주요인: 모든 요인 소폭 변동 — 복합적 원인")
    
    return "\n".join(lines)


# ═══════════════════════════════════════════════════════
#  데이터 수집 (기존과 동일 — 변경 없음)
# ═══════════════════════════════════════════════════════

def _utc_now():
    return datetime.now(timezone.utc)


def _price_evidence(value, source, *, enabled, received_at, response=None, history_index=None):
    if not enabled:
        return value
    return capture_quote(value, source, fetched_at=received_at, response=response, history_index=history_index)


def get_upbit_usdt_price(*, with_evidence=False, clock=_utc_now):
    url     = "https://api.upbit.com/v1/ticker"
    params  = {"markets": "KRW-USDT"}
    headers = {"Accept": "application/json"}
    resp    = _requests().get(url, params=params, headers=headers, timeout=10)
    resp.raise_for_status()
    item = resp.json()[0]
    received_at = clock()
    price = valid_number(item["trade_price"], "Upbit KRW/USDT", positive=True)
    print(f"  [Upbit] USDT/KRW = {price:,.2f}")
    return _price_evidence(price, "upbit", enabled=with_evidence, received_at=received_at, response=item)


def get_usd_krw_rate(*, with_evidence=False, clock=_utc_now):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    }
    today_kst = clock().astimezone(KST).strftime("%Y-%m-%d")

    try:
        url  = (
            "https://m.stock.naver.com/front-api/marketIndex/prices"
            "?category=exchange&reutersCode=FX_USDKRW"
        )
        resp = _requests().get(url, headers=headers, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        received_at = clock()

        if data.get("isSuccess") and data.get("result"):
            item      = data["result"][0]
            traded_at = item.get("localTradedAt", "")
            rate      = valid_number(item["closePrice"].replace(",", ""), "Naver KRW/USD", positive=True)

            if traded_at == today_kst:
                print(f"  [Naver] USD/KRW = {rate:,.2f}  (당일 {traded_at})")
            else:
                print(
                    f"  [Naver] USD/KRW = {rate:,.2f}"
                    f"  (최근 거래일 {traded_at} — 오늘 {today_kst}, 주말/공휴일 허용)"
                )
            return _price_evidence(rate, "naver_fx", enabled=with_evidence, received_at=received_at, response=item)
    except Exception as e:
        print(f"  [Naver] 환율 API 실패: {type(e).__name__}")

    try:
        print("  [Yahoo] 폴백: KRW=X 시도...")
        ticker = _ticker("KRW=X")
        rate   = valid_number(ticker.fast_info.last_price, "Yahoo KRW/USD", positive=True)
        received_at = clock()
        print(f"  [Yahoo] USD/KRW = {rate:,.2f}")
        return _price_evidence(rate, "yahoo_fx_fast_info", enabled=with_evidence, received_at=received_at)
    except Exception as e:
        print(f"  [Yahoo] 환율 실패: {type(e).__name__}")

    try:
        print("  [er-api] 폴백: 일간 환율 시도...")
        resp = _requests().get("https://open.er-api.com/v6/latest/USD", timeout=10)
        resp.raise_for_status()
        data = resp.json()
        received_at = clock()
        rate = valid_number(data["rates"]["KRW"], "er-api KRW/USD", positive=True)
        print(f"  [er-api] USD/KRW = {rate:,.2f}  (주의: 일간 업데이트)")
        return _price_evidence(rate, "er_api", enabled=with_evidence, received_at=received_at, response=data)
    except Exception as e:
        print(f"  [er-api] 환율 실패: {type(e).__name__}")

    raise RuntimeError(
        "USD/KRW 환율을 가져올 수 있는 모든 소스(네이버·야후·er-api)가 응답하지 않습니다."
    )


def get_krx_gold_price_per_gram(*, with_evidence=False, clock=_utc_now, info=None):
    """info(dict) 를 주면 장 상태 근거(source·market_status·traded_at)를 채운다."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    }

    try:
        url  = "https://api.stock.naver.com/marketindex/metals/M04020000"
        resp = _requests().get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        data  = resp.json()
        received_at = clock()
        price = valid_number(data["closePrice"].replace(",", ""), "KRX KRW/g", positive=True)
        print(f"  [KRX Gold] 국내 금현물 = {price:,.0f} 원/g  (네이버 API)")
        if info is not None:
            info.update(source="naver_krx_api", market_status=data.get("marketStatus"),
                        traded_at=data.get("localTradedAt"))
        return _price_evidence(price, "naver_krx_api", enabled=with_evidence, received_at=received_at, response=data)
    except Exception as e:
        print(f"  [KRX Gold] 네이버 API 실패: {type(e).__name__}")

    try:
        url  = "https://finance.naver.com/marketindex/goldDetail.naver"
        resp = _requests().get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        text = resp.text
        received_at = clock()
        for pattern in [r"([\d,]+\.\d+)\s*원/g", r"([\d,]+)\s*원/g"]:
            match = re.search(pattern, text)
            if match:
                price = valid_number(match.group(1).replace(",", ""), "KRX KRW/g", positive=True)
                print(f"  [KRX Gold] 국내 금현물 = {price:,.0f} 원/g  (데스크톱 파싱)")
                if info is not None:
                    info.update(source="naver_krx_html", market_status=None, traded_at=None)
                return _price_evidence(price, "naver_krx_html", enabled=with_evidence, received_at=received_at)
    except Exception as e:
        print(f"  [KRX Gold] 데스크톱 파싱 실패: {type(e).__name__}")

    raise RuntimeError("KRX 금현물 가격을 파싱할 수 없습니다.")


def get_international_gold_usd_per_oz(*, with_evidence=False, clock=_utc_now, info=None):
    """info(dict) 를 주면 시세 시각 근거(source·quote_ts_ms)를 채운다."""
    try:
        url  = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD"
        resp = _requests().get(url, timeout=10)
        resp.raise_for_status()
        data   = resp.json()
        received_at = clock()
        prices = data[0]["spreadProfilePrices"][0]
        bid    = valid_number(prices["bid"], "gold bid USD/oz", positive=True)
        ask    = valid_number(prices["ask"], "gold ask USD/oz", positive=True)
        if bid > ask:
            raise ValueError("gold bid exceeds ask")
        spot   = (bid + ask) / 2

        if not (GOLD_PRICE_MIN_USD < spot < GOLD_PRICE_MAX_USD):
            raise ValueError(
                f"Swissquote 비정상값 감지: ${spot:,.2f}/oz"
                f"  (허용 범위 ${GOLD_PRICE_MIN_USD:,}~${GOLD_PRICE_MAX_USD:,})"
            )

        print(f"  [Swissquote] XAU/USD = ${spot:,.2f}/oz  (bid ${bid:,.2f} / ask ${ask:,.2f})")
        if info is not None:
            info.update(source="swissquote", quote_ts_ms=data[0].get("ts"))
        return _price_evidence(spot, "swissquote", enabled=with_evidence, received_at=received_at, response=data)
    except Exception as e:
        print(f"  [Swissquote] 실패: {type(e).__name__}")

    try:
        print("  [Yahoo] 폴백: GC=F 금 선물 시도...")
        ticker = _ticker("GC=F")
        source, history_index = "yahoo_gold_fast_info", None
        try:
            price = valid_gold_price(ticker.fast_info.last_price)
            received_at = clock()
        except Exception:
            hist = ticker.history(period="1d")
            received_at = clock()
            if hist.empty:
                raise RuntimeError("yfinance 히스토리 데이터 없음")
            price = valid_gold_price(hist["Close"].iloc[-1])
            source = "yahoo_gold_history"
            # Synthetic/legacy adapters may lack an index; retain unknown time.
            if with_evidence:
                try:
                    index = getattr(hist, "index", None)
                    history_index = index[-1] if index is not None else None
                except Exception:
                    history_index = None

        if not (GOLD_PRICE_MIN_USD < price < GOLD_PRICE_MAX_USD):
            raise ValueError(f"비정상 금값 감지: ${price:,.2f}/oz")

        print(f"  [Yahoo] 국제 금 선물 = ${price:,.2f}/oz")
        if info is not None:
            info.update(source=source, quote_ts_ms=None)
        return _price_evidence(price, source, enabled=with_evidence, received_at=received_at,
                               history_index=history_index)
    except Exception as e:
        print(f"  [Yahoo] 금 선물 실패: {type(e).__name__}")

    raise RuntimeError("국제 금 시세를 가져올 수 없습니다.")


# ═══════════════════════════════════════════════════════
#  김프 계산 (기존과 동일)
# ═══════════════════════════════════════════════════════

def calc_usdt_kimp(upbit_usdt: float, usd_krw: float) -> float:
    upbit_usdt = valid_number(upbit_usdt, "Upbit KRW/USDT", positive=True)
    usd_krw = valid_number(usd_krw, "KRW/USD", positive=True)
    return valid_number(((upbit_usdt - usd_krw) / usd_krw) * 100, "USDT premium")


def valid_gold_price(value):
    price = valid_number(value, "international gold USD/oz", positive=True)
    if not GOLD_PRICE_MIN_USD < price < GOLD_PRICE_MAX_USD:
        raise ValueError("international gold outside allowed USD/oz range")
    return price


def calc_gold_kimp(
    krx_gold_krw_g: float,
    intl_gold_usd_oz: float,
    usd_krw: float,
) -> tuple:
    krx_gold_krw_g = valid_number(krx_gold_krw_g, "KRX KRW/g", positive=True)
    intl_gold_usd_oz = valid_gold_price(intl_gold_usd_oz)
    usd_krw = valid_number(usd_krw, "KRW/USD", positive=True)
    intl_gold_krw_g = (intl_gold_usd_oz * usd_krw) / TROY_OUNCE_TO_GRAM
    intl_gold_krw_g = valid_number(intl_gold_krw_g, "international gold KRW/g", positive=True)
    kimp = ((krx_gold_krw_g - intl_gold_krw_g) / intl_gold_krw_g) * 100
    return valid_number(kimp, "gold premium"), intl_gold_krw_g


def _parse_iso(value):
    try:
        stamp = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else None


def gold_market_check(krx_info: dict, intl_info: dict, now: datetime) -> dict:
    """금 김프가 '지금 실제로 거래 가능한 값'인지 판정 (순수).

    반환:
      krx: 'open' | 'closed' | 'unknown'   — unknown 은 근거가 없을 때(옛 동작 유지)
      krx_confirmed: 네이버 marketStatus 로 장중이 확인됐는지
      krx_traded_at: 국내 금 마지막 체결 시각(datetime 또는 None)
      intl: 'fresh' | 'stale' | 'unknown', intl_age_min
      tradeable: 단계 알림을 보내도 되는지 (장 마감·국제 시세 정지면 False)
      buy_ready: '즉시 진입' 강조까지 허용되는지 (장중·실시간이 둘 다 확인됐을 때만)
    """
    krx_info, intl_info = krx_info or {}, intl_info or {}
    local = now.astimezone(KST)
    traded_at = _parse_iso(krx_info.get("traded_at"))
    status = str(krx_info.get("market_status") or "").upper()
    in_hours = (local.weekday() < 5 and KRX_GOLD_OPEN <= (local.hour, local.minute) < KRX_GOLD_CLOSE)
    traded_today = traded_at is not None and traded_at.astimezone(KST).date() == local.date()
    trade_age_min = (now - traded_at).total_seconds() / 60 if traded_at is not None else None
    trade_recent = traded_today and -5 <= trade_age_min <= INTL_GOLD_MAX_AGE_MIN
    if status == "OPEN":
        # 개장 직후 첫 체결 전에는 상태만 OPEN 이고 가격은 직전 거래일 것이다 — 그 가격은 마감 가격과 같다
        krx = "closed" if traded_at is not None and not traded_today else "open"
    elif status == "CLOSE":
        # 모순 가드: 장중 시각에 오늘 최근 체결이 있는데 CLOSE 면 상태 필드를 믿지 않는다(알림은 내되 진입 표시는 안 함)
        krx = "unknown" if in_hours and trade_recent else "closed"
    elif krx_info.get("source"):
        # 실제 조회했지만 장 상태가 없음(HTML 폴백): 장 밖은 확실히 마감, 장중 시각은 휴장일일 수 있어 미확인
        krx = "unknown" if in_hours else "closed"
    else:
        krx = "unknown"

    ts_ms = intl_info.get("quote_ts_ms")
    age_min = None
    # Swissquote ts 는 밀리초(13자리). 다른 단위·미래 시각이면 근거로 쓰지 않는다.
    if (isinstance(ts_ms, (int, float)) and not isinstance(ts_ms, bool)
            and math.isfinite(ts_ms) and 1e12 <= ts_ms < 1e13):
        age = (now.timestamp() * 1000 - ts_ms) / 60000
        age_min = age if age >= -5 else None
    if age_min is None:
        intl = "unknown"
    else:
        intl = "stale" if age_min > INTL_GOLD_MAX_AGE_MIN else "fresh"

    return {
        "krx": krx,
        "krx_confirmed": status == "OPEN",
        "krx_traded_at": traded_at,
        "in_hours": in_hours,
        "intl": intl,
        "intl_age_min": age_min,
        "tradeable": krx != "closed" and intl != "stale",
        # 즉시 진입은 장 상태 OPEN·장중 시각·오늘 30분 내 체결·국제 실시간이 모두 확인될 때만
        "buy_ready": (krx == "open" and status == "OPEN" and in_hours and trade_recent
                      and intl == "fresh"),
    }


def gold_signal(kimp: float, check: dict) -> str:
    """'buy'(즉시 진입) | 'suspect'(가격 오류 의심) | 'watch'(낮음·관찰) | '' (해당 없음)."""
    if kimp > GOLD_KIMP_LOW:
        return ""
    if not check.get("buy_ready"):
        return "watch"
    if kimp <= GOLD_KIMP_SUSPECT:
        return "suspect"
    return "buy" if kimp <= GOLD_KIMP_BUY else "watch"


def _gold_data_time_lines(check: dict, now: datetime) -> list:
    """메시지에 넣는 '언제 가격인지' 두 줄."""
    traded = check.get("krx_traded_at")
    krx_state = {"open": "장중", "closed": "장 마감", "unknown": "장 상태 확인 불가"}[check.get("krx", "unknown")]
    krx_line = f"국내 금 시각: {fmt_kst(traded, ref=now)} 체결 · {krx_state}" if traded else f"국내 금 시각: {krx_state}"
    age = check.get("intl_age_min")
    if age is None:
        intl_line = "국제 금 시각: 확인 불가"
    elif check.get("intl") == "stale":
        intl_line = f"국제 금 시각: {age / 60:.1f}시간 전 호가 · 시세 정지(휴장)"
    else:
        intl_line = f"국제 금 시각: {max(age, 0):.0f}분 전 호가 · 실시간"
    return [krx_line, intl_line]


# ═══════════════════════════════════════════════════════
#  알림
# ═══════════════════════════════════════════════════════

TELEGRAM_MAX_LEN = 4096
_WEEKDAYS = "월화수목금토일"
_SOURCE_NAMES = {"fx": "환율", "usdt": "테더", "gold": "금"}
_ERROR_NAMES = {
    "ConnectionError": "연결 실패",
    "ConnectTimeout": "응답 시간 초과",
    "ReadTimeout": "응답 시간 초과",
    "Timeout": "응답 시간 초과",
    "TimeoutError": "응답 시간 초과",
    "SSLError": "보안 연결 실패",
    "HTTPError": "서버 오류 응답",
    "JSONDecodeError": "응답 형식 오류",
    "KeyError": "응답 형식 오류",
    "IndexError": "응답 형식 오류",
    "TypeError": "응답 형식 오류",
    "ValueError": "비정상 값",
}


def esc(value) -> str:
    """텔레그램 HTML 본문에 넣는 가변 문자열 이스케이프."""
    return html.escape(str(value), quote=False)


def fmt_kst(dt: datetime, *, ref: datetime = None) -> str:
    """한국 시각 'MM/DD(요일) HH:MM'. ref 와 연도가 다르면 연도를 붙인다."""
    local = dt.astimezone(KST)
    ref_year = ref.astimezone(KST).year if ref is not None else local.year
    date = local.strftime("%m/%d") if local.year == ref_year else local.strftime("%Y/%m/%d")
    return f"{date}({_WEEKDAYS[local.weekday()]}) {local.strftime('%H:%M')}"


def fmt_pct_line(value: float) -> str:
    """임계값 표기: 0 → '0%', -2.0 → '-2%', 0.5 → '+0.5%'."""
    if value == 0:
        return "0%"
    return f"{value:+g}%"


def error_label(error_type: str) -> str:
    known = _ERROR_NAMES.get(error_type)
    if known:
        return known
    return f"기타 오류 <code>{esc(error_type)}</code>"


_TAG_RE = re.compile(r"</?(?:b|i|u|s|code|pre|blockquote|a)(?:\s[^>]*)?>")


def _html_to_plain(text: str) -> str:
    return html.unescape(_TAG_RE.sub("", text))


def _hard_cut(line: str, limit: int) -> list:
    pieces = []
    while len(line) > limit:
        cut = limit
        # 태그·엔티티 중간에서 자르지 않는다.
        lt = line.rfind("<", 0, cut)
        if lt > line.rfind(">", 0, cut):
            cut = lt
        amp = line.rfind("&", 0, cut)
        if amp > line.rfind(";", 0, cut):
            cut = amp
        if cut <= 0:
            cut = limit
        pieces.append(line[:cut])
        line = line[cut:]
    pieces.append(line)
    return pieces


def split_message(text: str, limit: int = TELEGRAM_MAX_LEN) -> list:
    """이스케이프된 본문을 빈 줄(섹션) → 줄 경계로 나눈다."""
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for section in text.split("\n\n"):
        candidate = f"{current}\n\n{section}" if current else section
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        if len(section) <= limit:
            current = section
            continue
        for line in section.split("\n"):
            for piece in _hard_cut(line, limit):
                candidate = f"{current}\n{piece}" if current else piece
                if len(candidate) <= limit:
                    current = candidate
                else:
                    chunks.append(current)
                    current = piece
    if current:
        chunks.append(current)
    return chunks


def _is_parse_error(resp) -> bool:
    if resp.status_code != 400:
        return False
    try:
        description = str(resp.json().get("description", ""))
    except Exception:
        return False
    return "parse entities" in description.lower()


def _api_ok(resp) -> bool:
    try:
        return bool(resp.ok) and resp.json().get("ok") is True
    except Exception:
        return False


def _post_telegram(url: str, text: str, *, as_html: bool):
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "link_preview_options": {"is_disabled": True},
    }
    if as_html:
        payload["parse_mode"] = "HTML"
    return _requests().post(url, json=payload, timeout=10)


def send_telegram(message: str) -> bool:
    """HTML 로 발송. 400 해석 실패면 평문 재전송, 4,096자 초과는 나눠 보낸다.
    로그에는 본문·응답 설명을 남기지 않는다(공개 저장소)."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("  [Telegram] 토큰/채팅ID 미설정 — 알림 건너뜀")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        for chunk in split_message(message):
            resp = _post_telegram(url, chunk, as_html=True)
            if not _api_ok(resp) and _is_parse_error(resp):
                print("  [Telegram] HTML 해석 실패 — 평문으로 재전송")
                resp = _post_telegram(url, _html_to_plain(chunk), as_html=False)
            if not _api_ok(resp):
                print(f"  [Telegram] 전송 실패: HTTP {resp.status_code}")
                return False
        print("  [Telegram] 알림 전송 성공")
        return True
    except Exception as e:
        # 예외 문자열에 요청 URL(봇 토큰 포함)이 실릴 수 있어 타입만 남긴다 (2026-08-27 보안점검)
        print(f"  [Telegram] 전송 오류: {type(e).__name__}")
    return False


# ── 메시지 양식 (작업공간 텔레그램 공통 양식, 출처 [김프]) ─────

def format_source_failure(source: str, failures: int, error_type: str, now: datetime) -> str:
    lines = [
        "🟡 <b>[김프] 시세 수집 실패</b>",
        f"{fmt_kst(now)} · {esc(_SOURCE_NAMES.get(source, source))}",
        "",
        f"연속 실패: {failures}회",
        f"원인: {error_label(error_type)}",
    ]
    if source == "fx":
        lines += ["", "ℹ️ 환율이 없어 이번 회차는 테더·금 김프를 계산하지 못했습니다."]
    return "\n".join(lines)


def _driver_block(driver_analysis: str) -> str:
    head, _, rest = driver_analysis.partition("\n")
    block = f"<b>{esc(head)}</b>"
    return f"{block}\n{esc(rest)}" if rest else block


def format_usdt_alert(direction: str, kimp: float, reason: str, upbit_usdt: float,
                      usd_krw: float, now: datetime) -> str:
    if direction == "low":
        head, basis = "🟢 <b>[김프] 테더 김프 낮음</b>", f"기준 {fmt_pct_line(USDT_KIMP_LOW)} 이하"
    else:
        head, basis = "🟡 <b>[김프] 테더 김프 높음</b>", f"기준 {fmt_pct_line(USDT_KIMP_HIGH)} 이상"
    return "\n".join([
        head,
        f"{fmt_kst(now)} · {basis}",
        "",
        f"김프: <b>{kimp:+.2f}%</b>",
        esc(reason),
        f"업비트 USDT: {upbit_usdt:,.0f}원",
        f"원/달러: {usd_krw:,.2f}원",
    ])


def format_gold_alert(direction: str, kimp: float, reason: str, krx_gold: float,
                      intl_gold_krw_g: float, intl_gold_oz: float, usd_krw: float,
                      driver_analysis: str, now: datetime, check: dict = None) -> str:
    check = check or {}
    signal = gold_signal(kimp, check) if direction == "low" else ""
    action = []
    if signal == "buy":
        head = "🚨 <b>[김프] 금 즉시 진입 구간</b>"
        basis = f"장중 실시간 · 기준 {fmt_pct_line(GOLD_KIMP_BUY)} 이하"
        action = [f"👉 <b>즉시 진입 검토</b> — 국내 금이 국제 금보다 {abs(kimp):.2f}% 싸게 거래 중 (장중 실시간 확인)"]
    elif signal == "suspect":
        head = "⚠️ <b>[김프] 금 김프 이상치 — 가격 오류 의심</b>"
        basis = f"{fmt_pct_line(GOLD_KIMP_SUSPECT)} 이하는 비정상"
        action = ["👉 매수 신호로 쓰지 마세요 — 증권사 앱에서 KRX 금 호가를 직접 확인하세요"]
    elif direction == "low":
        head, basis = "🟢 <b>[김프] 금 김프 낮음</b>", f"기준 {fmt_pct_line(GOLD_KIMP_LOW)} 이하"
        if kimp <= GOLD_KIMP_BUY and not check.get("buy_ready"):
            action = ["ℹ️ 장중 실시간 확인이 안 돼 진입 신호로 표시하지 않았습니다"]
        elif kimp > GOLD_KIMP_BUY:
            action = [f"관찰 구간 — 즉시 진입 기준은 {fmt_pct_line(GOLD_KIMP_BUY)} 이하"]
    else:
        head, basis = "🟡 <b>[김프] 금 김프 높음</b>", f"기준 {fmt_pct_line(GOLD_KIMP_HIGH)} 이상"
    return "\n".join([
        head,
        f"{fmt_kst(now)} · {basis}",
        "",
        f"김프: <b>{kimp:+.2f}%</b>",
        esc(reason),
        *action,
        "",
        f"국내 금: {krx_gold:,.0f}원/g",
        f"국제 금: {intl_gold_krw_g:,.0f}원/g · ${intl_gold_oz:,.2f}/oz",
        f"원/달러: {usd_krw:,.2f}원",
        *_gold_data_time_lines(check, now),
        "",
        _driver_block(driver_analysis),
    ])


def format_gold_hold_notice(check: dict, count: int, now: datetime) -> str:
    """평일 장중에 금 알림 보류가 길게 이어질 때 1회 — 장 상태 판정이 틀렸을 가능성."""
    why = "KRX 장 마감으로 판정" if check.get("krx") == "closed" else "국제 금 시세 정지로 판정"
    return "\n".join([
        "⚠️ <b>[김프] 금 알림 보류 중</b>",
        f"{fmt_kst(now)} · 장중 {count}회 연속",
        "",
        f"{why}되어 금 김프 알림을 보내지 않고 있습니다.",
        *_gold_data_time_lines(check, now),
        "",
        "👉 오늘이 KRX 휴장일이면 무시하세요. 아니면 장 상태 판정이 틀렸을 수 있으니 증권사 앱에서 금 시세를 직접 확인하세요.",
    ])


def format_manual_report(*, usdt_kimp, upbit_usdt, gold_kimp, krx_gold, intl_gold_krw_g,
                         intl_gold_oz, usd_krw, driver_analysis, now, gold_check=None) -> str:
    def pct(value):
        return f"<b>{value:+.2f}%</b>" if value is not None else "조회 실패"

    gold_note = ""
    if gold_kimp is not None and gold_check:
        if not gold_check.get("tradeable"):
            gold_note = "\n⚠️ 장 마감·시세 정지 가격 기준 — 실제로 살 수 있는 김프가 아닙니다(참고용)"
        elif gold_signal(gold_kimp, gold_check) == "buy":
            gold_note = "\n🚨 <b>즉시 진입 구간</b> — 장중 실시간 확인"
        elif gold_signal(gold_kimp, gold_check) == "suspect":
            gold_note = "\n⚠️ 가격 오류 의심 — KRX 금 호가 직접 확인"
        elif gold_kimp <= GOLD_KIMP_BUY:
            gold_note = "\nℹ️ 장중 실시간 확인이 안 돼 진입 신호로 표시하지 않았습니다"
    parts = [
        f"📊 <b>[김프] 현황 리포트</b>\n{fmt_kst(now)} · 수동 조회",
        f"테더 김프: {pct(usdt_kimp)}\n금 김프: {pct(gold_kimp)}{gold_note}",
    ]
    if usdt_kimp is not None and upbit_usdt is not None:
        parts.append("\n".join([
            "<b>테더</b>",
            f"업비트 USDT: {upbit_usdt:,.0f}원",
            f"원/달러: {usd_krw:,.2f}원",
            f"알림 기준: {fmt_pct_line(USDT_KIMP_LOW)} 이하 · {fmt_pct_line(USDT_KIMP_HIGH)} 이상",
        ]))
    if gold_kimp is not None and krx_gold is not None:
        parts.append("\n".join([
            "<b>금</b>",
            f"국내 금: {krx_gold:,.0f}원/g",
            f"국제 금: {intl_gold_krw_g:,.0f}원/g · ${intl_gold_oz:,.2f}/oz",
            f"원/달러: {usd_krw:,.2f}원",
            f"알림 기준: {fmt_pct_line(GOLD_KIMP_LOW)} 이하 · {fmt_pct_line(GOLD_KIMP_HIGH)} 이상",
            f"단계 간격: {GOLD_KIMP_STEP:g}%p · 즉시 진입 {fmt_pct_line(GOLD_KIMP_BUY)} 이하(장중 실시간)",
            *(_gold_data_time_lines(gold_check, now) if gold_check else []),
        ]))
        if driver_analysis:
            parts.append(_driver_block(driver_analysis))
    return "\n\n".join(parts)


# ═══════════════════════════════════════════════════════
#  메인
# ═══════════════════════════════════════════════════════


def record_source_result(state, source, now, error=None):
    health = state.setdefault("health", {}).setdefault(source, {})
    if error is None:
        health.update(status="ok", last_success=now.isoformat(), consecutive_failures=0)
        for key in ("first_failure", "last_warning", "error_type"):
            health.pop(key, None)
    else:
        health.update(status="error", last_failure=now.isoformat(), error_type=type(error).__name__)
        health["consecutive_failures"] = health.get("consecutive_failures", 0) + 1
        health.setdefault("first_failure", now.isoformat())


def finish_run(state, now, failed_sources, failed_alerts, *, send_alerts,
               persist_state, publish, state_file, timing=None, clock=_utc_now,
               monotonic_clock=time.monotonic, quotes=None):
    for source in failed_sources:
        health = state["health"][source]
        threshold = 1 if source == "fx" else SOURCE_FAILURE_ALERT_AFTER
        if health["consecutive_failures"] >= threshold and "last_warning" not in health:
            warning = format_source_failure(source, health["consecutive_failures"],
                                            health["error_type"], now)
            if send_alerts:
                if send_telegram(warning):
                    health["last_warning"] = clock().isoformat()
                else:
                    failed_alerts += 1
            else:
                print(f"  [Dry run] 수집 실패 알림 후보: {source}")
    status = "ok"
    if failed_sources or failed_alerts:
        status = "failed" if "fx" in failed_sources or len(failed_sources) == 2 else "partial_failure"
    state["run"] = {"time": now.isoformat(), "status": status,
                    "failed_sources": list(failed_sources), "failed_alerts": failed_alerts}
    if timing is not None:
        state["run"].update(timing_version=1, **timing.finish(
            finished_at=clock(), monotonic_finished=monotonic_clock()))
        state["run"]["price_evidence"] = quotes or {}
        baseline = timing.next_scheduled_start
        if baseline is not None:
            state["scheduled_start"] = baseline
        # This duration covers collection and delivery. State/Git persistence is
        # subsequent, so do not label it total process or successful publication.
        state["run"]["finished_scope"] = "collection_and_delivery"
    if persist_state:
        try:
            save_state(state, publish=publish, state_file=state_file)
        except StateError as error:
            print(f"  [State] {error}")
            return 1
    else:
        print("  [Dry run] 알림 전송·상태 저장·Git 게시 없음")
    print(f"  결과: {status}")
    return int(status != "ok")


def run_monitor(*, send_alerts=False, persist_state=False, publish=False,
                state_file=None, run_mode="", now=None, clock=None,
                monotonic_clock=time.monotonic, run_id=None, run_attempt=None):
    options = dict(send_alerts=send_alerts, persist_state=persist_state, publish=publish,
                   state_file=state_file, run_mode=run_mode, now=now, clock=clock,
                   monotonic_clock=monotonic_clock, run_id=run_id, run_attempt=run_attempt)
    if not (send_alerts or persist_state or publish):
        return _run_monitor(**options)
    try:
        # Hold one OS lock from the first state read through delivery and publication.
        with state_execution_lock(state_file or STATE_FILE) as canonical_state:
            options["state_file"] = canonical_state
            return _run_monitor(**options)
    except StateLockError as error:
        print(f"  [State] {error}")
        return 1


def _run_monitor(*, send_alerts=False, persist_state=False, publish=False,
                 state_file=None, run_mode="", now=None, clock=None,
                 monotonic_clock=time.monotonic, run_id=None, run_attempt=None):
    # A supplied legacy now remains a deterministic fake clock for callers/tests.
    clock = clock or ((lambda: now) if now is not None else _utc_now)
    started_at, monotonic_started = clock(), monotonic_clock()
    for stamp in (started_at, now if now is not None else started_at):
        if not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None:
            print("  [Clock] aware timestamp required")
            return 1
    now = (now or started_at).astimezone(KST)
    print(f"\n{'='*57}")
    print(f"  김치프리미엄 모니터  |  {now.strftime('%Y-%m-%d %H:%M:%S KST')}")
    print(f"  테더: 방향성 알림  |  금: 단계별 알림 ({GOLD_KIMP_STEP}%p 간격)")
    print(f"{'='*57}")

    # ── 0. 상태 로드 ────────────────────────────────────
    print("\n[0] 알림 상태 로드")
    try:
        state = load_state(state_file)
    except StateError as error:
        print(f"  [State] {error}")
        return 1
    alerts = []
    failed_sources = []
    quotes = {}
    timing = start_run(run_mode, started_at=started_at, monotonic_started=monotonic_started,
                       previous_scheduled_start=state.get("scheduled_start"),
                       run_id=run_id, run_attempt=run_attempt)

    def observed_price(reader, label, key):
        quote = reader(with_evidence=True, clock=clock)
        value = valid_number(quote, label, positive=True)
        if isinstance(quote, Quote):
            quotes[key] = quote.to_dict()
        return value

    def finish(failed, delivery_failures):
        return finish_run(state, now, failed, delivery_failures, send_alerts=send_alerts,
                          persist_state=persist_state, publish=publish, state_file=state_file,
                          timing=timing, clock=clock, monotonic_clock=monotonic_clock, quotes=quotes)

    # ── 1. USD/KRW 환율 ─────────────────────────────────
    print("\n[1] USD/KRW 환율 조회")
    try:
        usd_krw = observed_price(get_usd_krw_rate, "KRW/USD", "fx")
        record_source_result(state, "fx", clock())
    except Exception as e:
        print(f"❌ USD/KRW 환율 조회 실패: {type(e).__name__}")
        record_source_result(state, "fx", clock(), e)
        return finish(["fx"], 0)

    # ── 2. 테더 김프 (기존 로직 유지) ───────────────────
    print("\n[2] 테더 김프 계산")
    usdt_kimp  = None
    upbit_usdt = None
    try:
        upbit_usdt = observed_price(get_upbit_usdt_price, "KRW/USDT", "usdt")
        usdt_kimp  = calc_usdt_kimp(upbit_usdt, usd_krw)
        print(f"  ▶ 테더 김프 = {usdt_kimp:+.2f}%")

        if usdt_kimp <= USDT_KIMP_LOW:
            send_it, reason = should_alert(state, "usdt_low", usdt_kimp, now)
            if send_it:
                alert_msg = format_usdt_alert("low", usdt_kimp, reason, upbit_usdt, usd_krw, now)
                alerts.append((alert_msg, "usdt_low", usdt_kimp, None, None))
            state.get("last_alert", {}).pop("usdt_high", None)

        elif usdt_kimp >= USDT_KIMP_HIGH:
            send_it, reason = should_alert(state, "usdt_high", usdt_kimp, now)
            if send_it:
                alert_msg = format_usdt_alert("high", usdt_kimp, reason, upbit_usdt, usd_krw, now)
                alerts.append((alert_msg, "usdt_high", usdt_kimp, None, None))
            state.get("last_alert", {}).pop("usdt_low", None)

        else:
            la = state.get("last_alert", {})
            if "usdt_low" in la or "usdt_high" in la:
                la.pop("usdt_low",  None)
                la.pop("usdt_high", None)
                print("  [State] 테더 정상 복귀 → 상태 초기화")

        record_source_result(state, "usdt", clock())

    except Exception as e:
        usdt_kimp = upbit_usdt = None
        failed_sources.append("usdt")
        record_source_result(state, "usdt", clock(), e)
        print(f"  ⚠ 테더 김프 계산 실패: {type(e).__name__}")

    # ── 3. 금 김프 (★ 단계별 알림 + 원인 분석) ────────
    print("\n[3] 금 김프 계산")
    gold_kimp       = None
    krx_gold        = None
    intl_gold_oz    = None
    intl_gold_krw_g = None
    driver_analysis = None
    gold_check      = None
    try:
        krx_info, intl_info = {}, {}
        krx_gold = observed_price(
            lambda **kw: get_krx_gold_price_per_gram(info=krx_info, **kw), "KRX KRW/g", "krx_gold")
        intl_gold_oz = valid_gold_price(observed_price(
            lambda **kw: get_international_gold_usd_per_oz(info=intl_info, **kw),
            "gold USD/oz", "international_gold"))
        gold_check = gold_market_check(krx_info, intl_info, now)
        gold_kimp, intl_gold_krw_g = calc_gold_kimp(krx_gold, intl_gold_oz, usd_krw)

        print(f"  ▶ 금 김프 = {gold_kimp:+.2f}%")
        print(f"    국내: {krx_gold:,.0f}원/g  |  국제: {intl_gold_krw_g:,.0f}원/g")
        if not _public_log():
            print(f"    단계 기준: {GOLD_KIMP_LOW}% 이하 진입 시, {GOLD_KIMP_STEP}%p 간격 알림")

        # 원인 분석 (알림 여부와 무관하게 항상 수행)
        driver_analysis = analyze_gold_kimp_driver(
            state, usd_krw, intl_gold_oz, krx_gold, now=now
        )
        print(f"  {driver_analysis}")

        # ── 장 마감·국제 시세 정지: 실제 거래 가능한 김프가 아니므로 알림·상태 모두 보류 ──
        hold = state.get("gold_hold") if isinstance(state.get("gold_hold"), dict) else {}
        if not gold_check["tradeable"] and gold_check["in_hours"]:
            count = int(hold.get("count", 0)) + 1
            notified = bool(hold.get("notified"))
            if count >= GOLD_HOLD_NOTICE_RUNS and not notified:
                # notified 는 전송이 확인된 뒤에만 True 로 바꾼다(아래 알림 전송 단계).
                alerts.append((format_gold_hold_notice(gold_check, count, now), GOLD_HOLD_KEY, None, None, None))
            state["gold_hold"] = {"count": count, "notified": notified}
        else:
            state.pop("gold_hold", None)

        if not gold_check["tradeable"]:
            why = "KRX 장 마감" if gold_check["krx"] == "closed" else "국제 금 시세 정지"
            print(f"  [보류] {why} — 국내·국제 가격 시점이 달라 단계 알림을 보내지 않음(상태 유지)")

        # ── 하락 방향 알림 (단계별) ──
        elif gold_kimp <= GOLD_KIMP_LOW:
            send_it, reason, step_level = should_alert_gold_step(
                state, "gold_low", gold_kimp, "low", now
            )
            signal = gold_signal(gold_kimp, gold_check)
            session = now.astimezone(KST).date().isoformat()
            prev_low = state.get("last_alert", {}).get("gold_low") or {}
            if (not send_it and signal == "buy"
                    and (prev_low.get("signal") != "buy" or prev_low.get("session") != session)):
                # 단계가 그대로여도 '즉시 진입'으로 올라섰거나 새 거래일이면 한 번 더 알린다
                send_it = True
                reason = (f"단계: {step_level} 유지 · "
                          + ("새 거래일 재확인" if prev_low.get("signal") == "buy" else "즉시 진입 조건 확인"))
            if send_it:
                alert_msg = format_gold_alert(
                    "low", gold_kimp, reason, krx_gold, intl_gold_krw_g,
                    intl_gold_oz, usd_krw, driver_analysis, now, check=gold_check,
                )
                alerts.append((
                    alert_msg, "gold_low", gold_kimp, step_level,
                    {
                        "usd_krw": usd_krw,
                        "intl_gold_usd_oz": intl_gold_oz,
                        "krx_gold_krw_g": krx_gold,
                        "signal": signal,
                        "session": session,
                    }
                ))
            state.get("last_alert", {}).pop("gold_high", None)

        # ── 상승 방향 알림 (단계별) ──
        elif gold_kimp >= GOLD_KIMP_HIGH:
            send_it, reason, step_level = should_alert_gold_step(
                state, "gold_high", gold_kimp, "high", now
            )
            if send_it:
                alert_msg = format_gold_alert(
                    "high", gold_kimp, reason, krx_gold, intl_gold_krw_g,
                    intl_gold_oz, usd_krw, driver_analysis, now, check=gold_check,
                )
                alerts.append((
                    alert_msg, "gold_high", gold_kimp, step_level,
                    {
                        "usd_krw": usd_krw,
                        "intl_gold_usd_oz": intl_gold_oz,
                        "krx_gold_krw_g": krx_gold,
                    }
                ))
            state.get("last_alert", {}).pop("gold_low", None)

        # ── 정상 범위 복귀 ──
        else:
            la = state.get("last_alert", {})
            if "gold_low" in la or "gold_high" in la:
                la.pop("gold_low",  None)
                la.pop("gold_high", None)
                print("  [State] 금 김프 정상 복귀 → 상태 초기화")

        record_source_result(state, "gold", clock())

    except Exception as e:
        gold_kimp = krx_gold = intl_gold_oz = intl_gold_krw_g = None
        driver_analysis = gold_check = None
        failed_sources.append("gold")
        record_source_result(state, "gold", clock(), e)
        print(f"  ⚠ 금 김프 계산 실패: {type(e).__name__}")

    # ── 이력 기록 (환율/금값 포함) ───────────────────────
    add_history(state, usdt_kimp, gold_kimp, now,
                usd_krw=usd_krw,
                intl_gold_usd_oz=intl_gold_oz,
                krx_gold_krw_g=krx_gold)

    # ── 4. 결과 요약 출력 ───────────────────────────────
    print(f"\n{'─'*57}")
    usdt_str = f"{usdt_kimp:+.2f}%" if usdt_kimp is not None else "N/A"
    gold_str = f"{gold_kimp:+.2f}%" if gold_kimp is not None else "N/A"
    print(f"  요약  : 테더 김프 = {usdt_str}  |  금 김프 = {gold_str}")
    public_log = _public_log()
    if public_log:
        print("  조건  : 공개 로그에서는 생략(저장소 변수)")
    else:
        print(f"  조건  : 테더 ≤{USDT_KIMP_LOW}% 또는 ≥{USDT_KIMP_HIGH}%")
        print(f"          금   ≤{GOLD_KIMP_LOW}% 또는 ≥{GOLD_KIMP_HIGH}% (단계: {GOLD_KIMP_STEP}%p)")

    # 금 김프 현재 단계 표시 (보류 중이면 '다음 알림' 안내가 오해를 부르므로 생략).
    # '다음 알림' 값은 임계값에서 계산되므로 공개 로그에서는 생략한다.
    if not public_log and gold_kimp is not None and (gold_check or {}).get("tradeable", True):
        if gold_kimp <= GOLD_KIMP_LOW:
            cur_level = _get_gold_step_level(gold_kimp, "low")
            next_trigger = GOLD_KIMP_LOW - ((cur_level + 1) * GOLD_KIMP_STEP)
            print(f"          금 현재 Level {cur_level} — 다음 알림: {next_trigger:+.0f}% 이하")
        elif gold_kimp >= GOLD_KIMP_HIGH:
            cur_level = _get_gold_step_level(gold_kimp, "high")
            next_trigger = GOLD_KIMP_HIGH + ((cur_level + 1) * GOLD_KIMP_STEP)
            print(f"          금 현재 Level {cur_level} — 다음 알림: {next_trigger:+.0f}% 이상")

    is_manual = run_mode == "workflow_dispatch"
    print(f"  모드  : {'수동' if is_manual else '스케줄'}  (RUN_MODE={run_mode!r})")

    # ── 5. 수동 실행 시 현황 리포트 ────────────────────
    if is_manual and not alerts:
        report = format_manual_report(
            usdt_kimp=usdt_kimp, upbit_usdt=upbit_usdt, gold_kimp=gold_kimp,
            krx_gold=krx_gold, intl_gold_krw_g=intl_gold_krw_g, intl_gold_oz=intl_gold_oz,
            usd_krw=usd_krw, driver_analysis=driver_analysis, now=now, gold_check=gold_check,
        )
        alerts.append((report, None, None, None, None))

    # ── 6. 알림 전송 ────────────────────────────────────
    print(f"\n[4] 알림 전송 ({len(alerts)}건)")
    failed_alerts = 0
    if alerts:
        for msg, key, value, step_level, extra in alerts:
            if not send_alerts:
                print(f"  [Dry run] 알림 후보: {key or 'manual_report'}")
                continue
            if send_telegram(msg):
                if key == GOLD_HOLD_KEY:
                    state["gold_hold"]["notified"] = True
                elif key is not None:
                    update_alert_state(state, key, value, now, step_level=step_level, extra=extra)
            else:
                failed_alerts += 1
    else:
        print("  알림 없음 (조건 미충족 / 같은 단계 내 변동 / 개선 방향)")

    # ── 7. 상태 저장 ────────────────────────────────────
    print("\n[5] 상태 저장")
    result = finish(failed_sources, failed_alerts)

    print(f"\n{'='*57}")
    print(f"  완료  |  {clock().astimezone(KST).strftime('%H:%M:%S KST')}")
    print(f"{'='*57}\n")
    return result


def main(argv=None, *, environ=None):
    parser = argparse.ArgumentParser(description="USDT/금 김프 모니터. 옵션 없이는 외부 작업을 실행하지 않습니다.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="시세 조회, 알림 전송, 상태 저장")
    mode.add_argument("--dry-run", action="store_true", help="시세 조회만 실행; 알림/저장/Git 없음")
    mode.add_argument("--publish-only", action="store_true", help="검증한 기존 저장 상태만 Git 게시; 시세/발송 없음")
    parser.add_argument("--publish-state", action="store_true", help="--live 상태를 Git commit/push (명시적 선택)")
    parser.add_argument("--state-file", default=STATE_FILE, help="로컬 상태 파일 경로")
    args = parser.parse_args(argv)
    if args.publish_state and (not args.live or os.path.abspath(args.state_file) != STATE_FILE):
        parser.error("--publish-state requires --live and the repository state.json")
    if args.publish_only:
        if os.path.abspath(args.state_file) != STATE_FILE:
            parser.error("--publish-only requires the repository state.json")
        try:
            with state_execution_lock(STATE_FILE) as canonical_state:
                # Validate locally saved state before making a commit or push.
                load_state(canonical_state, required=True)
                publish_state(canonical_state)
            return 0
        except (StateError, StateLockError) as error:
            print(f"  [State] {error}")
            return 1
    if not args.live and not args.dry_run:
        parser.print_help()
        return 0
    environ = os.environ if environ is None else environ
    try:
        configure(environ)
    except ValueError as error:
        print(f"  [Config] {error}")
        return 1
    return run_monitor(send_alerts=args.live, persist_state=args.live, publish=args.publish_state,
                       state_file=args.state_file, run_mode=environ.get("RUN_MODE") or "",
                       run_id=environ.get("GITHUB_RUN_ID"), run_attempt=environ.get("GITHUB_RUN_ATTEMPT"))


if __name__ == "__main__":
    sys.exit(main())
