#!/usr/bin/env python3
"""Claude Code AI 토큰 사용량 카드.

pipeline: ~/.claude/projects/**/*.jsonl 파싱 -> 날짜별 토큰 집계
-> data.json 누적 -> 6줄 gist 카드 렌더 -> gh api로 gist push.
메시지 내용은 읽지 않고 timestamp/model/usage 토큰 수만 사용한다.
"""

import glob
import json
import os
import subprocess
import sys
from datetime import datetime, date, timedelta

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None

TZ_NAME = "Asia/Seoul"
COMPONENTS = ("input", "output", "cache_creation", "cache_read")

# $ per 1M tokens: (input_rate, output_rate, cache_read 배수). List price.
# prefix로 찾고, 여러 개가 맞으면 가장 긴 것을 쓴다(claude-opus-5보다 claude-opus-5-6이 우선).
# 출처: https://platform.claude.com/docs/en/about-claude/pricing (2026-12-29 확인)
PRICING = {
    "claude-fable-5-2": (8.0, 40.0, 0.025),
    "claude-fable-5-1": (10.0, 50.0, 0.025),
    "claude-fable-5": (10.0, 50.0, 0.10),
    "claude-opus-5-6": (4.0, 20.0, 0.05),
    "claude-opus-5-5": (4.0, 20.0, 0.05),
    "claude-opus-5": (5.0, 25.0, 0.10),
    "claude-opus-4-8": (5.0, 25.0, 0.10),
    "claude-opus-4-7": (5.0, 25.0, 0.10),
    "claude-opus-4-6": (5.0, 25.0, 0.10),
    "claude-opus-4-5": (5.0, 25.0, 0.10),
    "claude-sonnet-5-6": (2.0, 10.0, 0.05),
    "claude-sonnet-5-5": (2.0, 10.0, 0.05),
    "claude-sonnet-5": (2.0, 10.0, 0.10),
    "claude-sonnet-4-6": (3.0, 15.0, 0.10),
    "claude-sonnet-4-5": (3.0, 15.0, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.10),
    "claude-haiku-4-5": (1.0, 5.0, 0.10),
}
# 프롬프트(캐시 포함 입력 전체)가 기준을 넘으면 요청 전체에 다른 단가가 붙는 모델.
LONG_PROMPT_PRICING = {
    "claude-haiku-5-5": (100_000, (0.50, 2.50, 0.10)),
}

LOG_ROOT = os.path.expanduser("~/.claude/projects")
HERE = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(HERE, "data.json")
CARD_PATH = os.path.join(HERE, "card.txt")
LAST_PUSH = os.path.join(HERE, ".last_push")

GIST_ID = os.environ.get("AI_USAGE_GIST_ID", "").strip() or "PUT_YOUR_GIST_ID_HERE"
GIST_FILENAME = "claude-code-usage"


def _rates(model, prompt_tokens=0):
    if not model:
        return None
    key = max((k for k in PRICING if model.startswith(k)), key=len, default=None)
    if key is None:
        return None
    limit, long_rates = LONG_PROMPT_PRICING.get(key, (None, None))
    if limit is not None and prompt_tokens > limit:
        return long_rates
    return PRICING[key]


def record_cost(model, usage):
    inp = int(usage.get("input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    read = int(usage.get("cache_read_input_tokens") or 0)
    cc = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    cc5 = int(cc.get("ephemeral_5m_input_tokens") or 0)
    cc1 = int(cc.get("ephemeral_1h_input_tokens") or 0)
    if not (cc5 or cc1):
        cc5 = int(usage.get("cache_creation_input_tokens") or 0)
    r = _rates(model, inp + cc5 + cc1 + read)
    if not r:
        return 0.0
    in_rate, out_rate, read_mult = r
    return (inp * in_rate
            + out * out_rate
            + cc5 * in_rate * 1.25
            + cc1 * in_rate * 2.0
            + read * in_rate * read_mult) / 1_000_000.0


def _local_tz():
    if ZoneInfo is not None:
        try:
            return ZoneInfo(TZ_NAME)
        except Exception:
            pass
    return None


def parse_date(ts):
    if not isinstance(ts, str) or len(ts) < 10:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None
    dt = dt.astimezone(_local_tz())
    return dt.date().isoformat()


def empty_day():
    return {"input": 0, "output": 0, "cache_creation": 0,
            "cache_read": 0, "records": 0, "cost": 0.0}


def add_usage(days, ts, usage, model):
    d = parse_date(ts)
    if d is None:
        return
    rec = days.setdefault(d, empty_day())
    rec["input"] += int(usage.get("input_tokens") or 0)
    rec["output"] += int(usage.get("output_tokens") or 0)
    rec["cache_creation"] += int(usage.get("cache_creation_input_tokens") or 0)
    rec["cache_read"] += int(usage.get("cache_read_input_tokens") or 0)
    rec["cost"] += record_cost(model, usage)
    rec["records"] += 1


def human(n):
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if n >= div:
            return f"{n/div:.1f}{unit}"
    return str(int(n))


def day_total(rec):
    return sum(int(rec.get(c) or 0) for c in COMPONENTS)


def render_card(days, today, updated_str):
    if not days:
        return "(no usage data yet)\n"

    totals = {d: day_total(r) for d, r in days.items()}

    grand = sum(totals.values())
    total_cost = sum(float(r.get("cost") or 0) for r in days.values())
    active = sum(1 for t in totals.values() if t > 0)
    today_v = totals.get(today.isoformat(), 0)
    peak_d = max(totals, key=lambda d: totals[d])
    peak_v = totals[peak_d]
    avg = grand / active if active else 0
    cost_day = total_cost / active if active else 0
    peak_lbl = datetime.fromisoformat(peak_d).strftime("%b %d").replace(" 0", " ")

    def window_sum(start, end):
        return sum(totals.get((today - timedelta(days=i)).isoformat(), 0)
                   for i in range(start, end))

    last7 = window_sum(0, 7)
    prev7 = window_sum(7, 14)
    if prev7:
        pct = (last7 - prev7) / prev7 * 100
        arrow = "▲" if pct >= 0 else "▼"
        trend = f"📈 this week {human(last7)} {arrow}{abs(pct):.0f}% vs last"
    else:
        trend = f"📈 this week {human(last7)}"

    streak = 0
    d = today
    while totals.get(d.isoformat(), 0) > 0:
        streak += 1
        d -= timedelta(days=1)

    return "\n".join([
        f"📊 {human(grand)} tokens · ${total_cost:,.2f} · {active} days",
        f"🔥 today {human(today_v)} · peak {human(peak_v)} ({peak_lbl})",
        trend,
        f"📅 avg {human(avg)}/day · ${cost_day:.0f}/day",
        f"🏃 {streak}-day streak",
        f"🕐 updated {updated_str}",
    ]) + "\n"


def aggregate(root):
    days = {}
    seen = set()
    for f in glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True):
        try:
            with open(f, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        o = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(o, dict):
                        continue
                    msg = o.get("message")
                    if not isinstance(msg, dict):
                        continue
                    usage = msg.get("usage")
                    if not isinstance(usage, dict):
                        continue
                    mid = msg.get("id")
                    if mid is not None:
                        key = (mid, o.get("requestId"))
                        if key in seen:
                            continue
                        seen.add(key)
                    add_usage(days, o.get("timestamp"), usage, msg.get("model"))
        except Exception as e:
            print(f"read error {f}: {e}", file=sys.stderr)
    return days


def load_store(data_path):
    """누적 데이터를 읽는다. 깨져 있으면 옆에 옮겨 두고 빈 데이터로 시작한다.

    로그가 이미 지워진 날짜는 이 파일에만 있으므로, 읽지 못했다고 덮어쓰면 되살릴 수 없다.
    """
    if not os.path.exists(data_path):
        return {"days": {}, "tz": TZ_NAME}
    try:
        with open(data_path, encoding="utf-8") as fh:
            store = json.load(fh)
        if isinstance(store, dict) and isinstance(store.setdefault("days", {}), dict):
            return store
        reason = "unexpected shape"
    except ValueError as e:  # JSON과 UTF-8 오류. 읽기 권한 오류는 덮어쓰지 않도록 그대로 올린다.
        reason = str(e)
    backup = f"{data_path}.corrupt-{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
    os.replace(data_path, backup)
    print(f"data read error ({reason}): moved to {backup}", file=sys.stderr)
    return {"days": {}, "tz": TZ_NAME}


def upsert(fresh, data_path):
    store = load_store(data_path)
    days = store["days"]
    # 시간대를 바꾸면 날짜 경계가 달라져 큰 값을 남기면 토큰이 두 번 세진다. 이때는 새 값으로 바꾼다.
    same_tz = store.get("tz", TZ_NAME) == TZ_NAME
    for day, rec in fresh.items():
        # 오래된 로그가 지워지면 같은 날짜의 합계가 줄어든다. 줄어든 값으로는 바꾸지 않는다.
        if not same_tz or day_total(rec) >= day_total(days.get(day) or {}):
            days[day] = rec
    store["tz"] = TZ_NAME
    store["updated_at"] = datetime.now(_local_tz()).isoformat(timespec="seconds")
    # 여러 세션의 Stop 훅이 겹쳐도 쓰다 만 파일을 읽지 않도록 임시 파일에 쓴 뒤 바꾼다.
    tmp = f"{data_path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(store, fh, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, data_path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return store


def pushed_today(last_push_path, today_str):
    if not os.path.exists(last_push_path):
        return False
    try:
        return open(last_push_path, encoding="utf-8").read().strip() == today_str
    except Exception:
        return False


def skip_reason(gist_id, last_push_path, today_str):
    if not gist_id or "PUT_YOUR" in gist_id:
        return "skipped (AI_USAGE_GIST_ID not set)"
    if pushed_today(last_push_path, today_str):
        return "skipped (already pushed today)"
    return None


def push_gist(card, gist_id, last_push_path, today_str):
    skipped = skip_reason(gist_id, last_push_path, today_str)
    if skipped:
        return skipped
    payload = json.dumps({"files": {GIST_FILENAME: {"content": card}}})
    try:
        p = subprocess.run(
            ["gh", "api", "-X", "PATCH", f"/gists/{gist_id}", "--input", "-"],
            input=payload, text=True, capture_output=True, timeout=60)
    except Exception as e:
        return f"push error: {e}"
    if p.returncode != 0:
        return "push failed: " + (p.stderr or "").strip()[:200]
    with open(last_push_path, "w", encoding="utf-8") as fh:
        fh.write(today_str)
    return "pushed"


def main():
    argv = sys.argv
    tz = _local_tz()
    today = datetime.now(tz).date()
    today_str = today.isoformat()

    skipped = skip_reason(GIST_ID, LAST_PUSH, today_str) if "--push" in argv else None
    if skipped:  # fast path: 오늘 이미 push했으면 파싱도 건너뜀
        if "--quiet" not in argv:
            print(skipped, file=sys.stderr)
        return

    fresh = aggregate(LOG_ROOT)
    store = upsert(fresh, DATA_PATH)
    updated_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")
    card = render_card(store.get("days", {}), today, updated_str)

    with open(CARD_PATH, "w", encoding="utf-8") as fh:
        fh.write(card)

    if "--push" in argv:
        print(push_gist(card, GIST_ID, LAST_PUSH, today_str), file=sys.stderr)
    if "--quiet" not in argv:
        sys.stdout.write(card)


if __name__ == "__main__":
    main()
