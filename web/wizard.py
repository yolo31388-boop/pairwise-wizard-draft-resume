"""多步表单向导与草稿恢复。

这里的“状态”是一个普通字典，负责把界面上的六类故障收敛到可测试的纯函数：

* ``wzd_step_persist``  进度按步骤落盘，而不是整页覆盖；
* ``wzd_attach_renew``  附件令牌按 TTL 续期，恢复草稿后不会留下失效链接；
* ``wzd_tab_version``   多标签页保存前比较版本，旧标签页不能覆盖新内容；
* ``wzd_leave_guard``   保存后又修改内容时，离开页面必须被拦截；
* ``wzd_draft_naming``  草稿按保存时间命名，并对同一时刻的命名去重；
* ``wzd_restore_merge`` 合并本地/服务端草稿，并按服务端回执确认提交。

其余函数（``load_*``/``build_*``/``render_*`` 等）是围绕同一状态的加载、构建、
渲染、校验、指标、审计、降级、确定性与回放入口。所有函数都是纯函数：不读写
全局可变状态，不访问网络，输入相同则输出相同。
"""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timezone

# --------------------------------------------------------------------------- #
# 向导模型
# --------------------------------------------------------------------------- #

STEPS = ("profile", "attachments", "review")
STEP_TITLES = {
    "profile": "基本信息",
    "attachments": "附件材料",
    "review": "确认提交",
}
STEP_INDEX = {name: index for index, name in enumerate(STEPS, start=1)}

ATTACHMENT_TTL = 3600
DRAFT_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
DEFAULT_TITLE = "草稿"


def _default_state(seed=0):
    """返回一份完整、可序列化的向导状态。"""
    return {
        "wizard_id": seed,
        "draft_id": f"wizard-{seed}",
        "title": "多步申请表",
        "step": 1,
        "furthest_step": 1,
        "completed_steps": [],
        "data": {},
        "attachments": [],
        "revision": 1,
        "saved_revision": 1,
        "server_revision": 1,
        "base_revision": 1,
        "dirty": False,
        "updated_at": 0,
        "saved_at": 0,
        "draft_name": None,
        "names": [],
        "events": [],
        "submit": {"status": "draft", "confirmed_revision": 0},
        "required": {},
    }


def _as_int(value, default=0):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, datetime):
        return int(value.timestamp())
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _state(value=None):
    """把任意入口参数收敛成一份独立的向导状态副本。

    支持三种输入：状态字典、JSON 字符串、以及题目契约里使用的整数种子。
    """
    if isinstance(value, dict):
        state = _default_state(_as_int(value.get("wizard_id", 0)))
        state.update(copy.deepcopy(value))
    elif isinstance(value, str):
        text = value.strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError("wizard state is not valid JSON") from exc
            if not isinstance(parsed, dict):
                raise ValueError("wizard state JSON must be an object")
            return _state(parsed)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
        state = _default_state(int(digest, 16) % 1_000_000)
        state["draft_id"] = text
    else:
        state = _default_state(_as_int(value, 0))

    # 集合类字段必须是可修改的独立列表；缺失时补默认值。
    for key in ("completed_steps", "attachments", "names", "events"):
        if not isinstance(state.get(key), list):
            state[key] = []
        else:
            state[key] = copy.deepcopy(state[key])
    if not isinstance(state.get("data"), dict):
        state["data"] = {}
    if not isinstance(state.get("submit"), dict):
        state["submit"] = {"status": "draft", "confirmed_revision": 0}
    if not isinstance(state.get("required"), dict):
        state["required"] = {}

    # 旧草稿只记录了 revision 时，用当前值兜底，避免误判为“未保存”。
    state["revision"] = max(1, _as_int(state.get("revision"), 1))
    state["saved_revision"] = _as_int(
        state.get("saved_revision", state["revision"]), state["revision"]
    )
    state["server_revision"] = max(
        1, _as_int(state.get("server_revision", state["saved_revision"]), 1)
    )
    state["base_revision"] = _as_int(
        state.get("base_revision", state["saved_revision"]), state["saved_revision"]
    )
    state["step"] = _step_number(state.get("step", 1))
    state["furthest_step"] = max(
        state["step"], _step_number(state.get("furthest_step", state["step"]))
    )
    state["completed_steps"] = sorted(
        {
            _step_number(item)
            for item in state["completed_steps"]
        }
    )
    state["updated_at"] = _as_int(state.get("updated_at"), 0)
    state["saved_at"] = _as_int(state.get("saved_at"), 0)
    if "dirty" not in state:
        state["dirty"] = state["revision"] > state["saved_revision"]
    return state


def _step_number(value):
    """把步骤名或 1 基序号规范化为 1..len(STEPS)。"""
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in STEP_INDEX:
            return STEP_INDEX[lowered]
        for index, key in enumerate(STEPS, start=1):
            if lowered == key:
                return index
        value = _as_int(value, 1)
    return max(1, min(len(STEPS), _as_int(value, 1)))


def _copy(state):
    return copy.deepcopy(state)


def _append_event(state, kind, **detail):
    seq = len(state["events"]) + 1
    state["events"].append({"seq": seq, "kind": kind, **detail})


def _canonical(obj):
    return json.dumps(
        obj,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


# --------------------------------------------------------------------------- #
# 六类故障的修复点
# --------------------------------------------------------------------------- #

def wzd_step_persist(*args):
    """把当前步骤及其之前的进度写入草稿。

    每次调用只增补步骤进度，不覆盖其他步骤已经落盘的数据。落盘会推进
    ``revision``，因此退出时应由 :func:`wzd_leave_guard` 拦截。
    """
    state = _state(args[0] if args else None)
    step_arg = args[1] if len(args) > 1 else None
    now_arg = args[2] if len(args) > 2 else None

    step = _step_number(state["step"] if step_arg is None else step_arg)
    # 能走到第 N 步，说明 1..N 都已通过；按步骤累计，而不是整页覆盖。
    completed = sorted(
        set(state["completed_steps"]) | set(range(1, step + 1))
    )
    state["completed_steps"] = completed
    state["step"] = step
    state["furthest_step"] = max(state["furthest_step"], step)
    state["updated_at"] = _as_int(
        now_arg, state["updated_at"] + 1
    )

    state["revision"] = max(state["revision"], state["saved_revision"]) + 1
    state["dirty"] = True
    _append_event(state, "step_persisted", step=step)

    state["persisted_step"] = step
    state["progress"] = {
        "step": step,
        "completed_steps": completed,
        "total_steps": len(STEPS),
        "percent": round(len(completed) / len(STEPS) * 100, 2),
    }
    return state


def _refresh_attachments(state, now=None):
    """内部版本：续期附件令牌，不追加事件、不改变草稿版本。"""
    now_value = state["updated_at"] if now is None else _as_int(now, state["updated_at"])
    refreshed = []
    renewed = 0
    for index, raw in enumerate(state["attachments"], start=1):
        attachment = copy.deepcopy(raw) if isinstance(raw, dict) else {"id": str(raw)}
        attachment.setdefault("id", f"attachment-{index}")
        status = str(attachment.get("status", "active")).lower()
        expires_at = _as_int(attachment.get("expires_at"), 0)
        token = attachment.get("token")
        stale = (
            not token
            or status in {"revoked", "expired", "invalid"}
            or expires_at <= now_value
            or not attachment.get("url")
        )

        if stale:
            token = hashlib.sha256(
                f"{state['draft_id']}:{attachment['id']}:{now_value}".encode("utf-8")
            ).hexdigest()[:16]
            attachment["token"] = token
            attachment["expires_at"] = now_value + ATTACHMENT_TTL
            attachment["status"] = "renewed"
            attachment["renewed_at"] = now_value
            renewed += 1
        else:
            attachment["status"] = "active"

        attachment["url"] = (
            f"/attachments/{attachment['id']}?token={attachment['token']}"
        )
        refreshed.append(attachment)

    state["attachments"] = refreshed
    return renewed


def wzd_attach_renew(*args):
    """按令牌续期附件，恢复草稿后仍能下载已上传的文件。"""
    state = _state(args[0] if args else None)
    now_arg = args[1] if len(args) > 1 else None
    renewed = _refresh_attachments(state, now_arg)
    _append_event(state, "attachments_renewed", count=renewed)
    state["attachment_tokens"] = [
        {"id": item["id"], "expires_at": item["expires_at"], "status": item["status"]}
        for item in state["attachments"]
    ]
    state["renewed_attachments"] = renewed
    return state


def wzd_tab_version(*args):
    """保存前比较标签页版本，决定写入、合并还是重新加载。"""
    state = _state(args[0] if args else None)
    incoming_arg = args[1] if len(args) > 1 else None

    base = state["base_revision"]
    server = state["server_revision"]
    local = state["revision"]
    incoming = server if incoming_arg is None else _as_int(incoming_arg, server)

    local_modified = local > base
    server_modified = server > base

    if incoming < server:
        status, resolution, winner = "stale", "reject", server
    elif server_modified and local_modified:
        status, resolution, winner = "conflict", "merge", max(server, local)
    elif incoming > server:
        status, resolution, winner = "ahead", "write", incoming
    elif server_modified:
        status, resolution, winner = "server_newer", "reload", server
    else:
        status, resolution, winner = "current", "write", max(server, local)

    check = {
        "status": status,
        "resolution": resolution,
        "winner_revision": winner,
        "base_revision": base,
        "local_revision": local,
        "server_revision": server,
        "incoming_revision": incoming,
        "local_modified": local_modified,
        "server_modified": server_modified,
        "conflict": status == "conflict",
        "can_write": resolution == "write",
    }
    state["version_check"] = check
    return state


def wzd_leave_guard(*args):
    """退出/关闭页面前的未保存拦截。"""
    state = _state(args[0] if args else None)
    revision = state["revision"]
    saved = state["saved_revision"]
    unsaved = revision > saved
    # 某些调用方会显式标记 dirty（例如只改内存中的输入框），也一并拦截。
    explicitly_dirty = bool(state.get("dirty")) and not unsaved
    dirty = unsaved or explicitly_dirty

    reasons = []
    if unsaved:
        reasons.append("save_draft_then_edit" if saved > 1 else "unsaved_changes")
    if explicitly_dirty:
        reasons.append("marked_dirty")
    decision = {
        "blocked": dirty,
        "dirty": dirty,
        "reason": reasons[0] if reasons else "",
        "reasons": reasons,
        "revision": revision,
        "saved_revision": saved,
        "prompt": "有尚未保存的修改，确定离开吗？" if dirty else "",
        "options": ["save_draft", "discard", "stay"] if dirty else [],
    }
    state["leave_guard"] = decision
    return state


def _format_draft_time(timestamp):
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime(
        DRAFT_TIME_FORMAT
    )


def _draft_name_for(state, now=None, existing=None):
    timestamp = _as_int(state.get("updated_at") if now is None else now, 0)
    title = str(state.get("title") or DEFAULT_TITLE).strip() or DEFAULT_TITLE
    base_name = f"{title} {_format_draft_time(timestamp)}"

    used = set(state.get("names") or [])
    if existing:
        used.update(str(item) for item in existing)
    if state.get("draft_name"):
        used.add(state["draft_name"])

    name = base_name
    counter = 2
    while name in used:
        name = f"{base_name} ({counter})"
        counter += 1
    return name


def wzd_draft_naming(*args):
    """按保存时间命名草稿，同名时追加序号，列表里能分辨最新版本。"""
    state = _state(args[0] if args else None)
    now_arg = args[1] if len(args) > 1 else None
    existing = args[2] if len(args) > 2 else None

    name = _draft_name_for(state, now_arg, existing)
    state["draft_name"] = name
    state["name"] = name
    if name not in state["names"]:
        state["names"].append(name)
    _append_event(state, "draft_named", name=name)
    state["draft_naming"] = {
        "name": name,
        "timestamp": _as_int(
            state["updated_at"] if now_arg is None else now_arg, 0
        ),
        "format": DRAFT_TIME_FORMAT,
        "existing_names": list(state["names"]),
    }
    return state


def _submit_confirmation(state):
    """提交必须拿到服务端对“所提交版本”的显式回执才算完成。

    服务端当前版本号更新并不等于确认了本次提交；只有
    ``confirmed_revision`` 覆盖提交时的修订号才算确认。
    """
    revision = state["revision"]
    submit = state["submit"]
    status = str(submit.get("status", "draft"))
    submitted = _as_int(submit.get("revision"), 0)
    if submitted == 0 and status == "submitted":
        submitted = revision
    acknowledged = _as_int(submit.get("confirmed_revision"), 0)
    confirmed = submitted > 0 and acknowledged >= submitted
    if status in {"submitted", "pending_confirmation"}:
        status = "submitted" if confirmed else "pending_confirmation"
    return {
        "status": status,
        "confirmed": confirmed,
        "submitted_revision": submitted,
        "revision": revision,
        "server_revision": state["server_revision"],
        "confirmed_revision": acknowledged,
    }


def _same_draft(left, right):
    return (
        left["draft_id"] == right["draft_id"]
        and left["revision"] == right["revision"]
        and left["updated_at"] == right["updated_at"]
        and left["data"] == right["data"]
        and left["attachments"] == right["attachments"]
    )


def wzd_restore_merge(*args):
    """恢复草稿：合并本地/服务端版本、续期附件，并按服务端回执确认提交。"""
    local = _state(args[0] if args else None)
    remote = _state(args[1]) if len(args) > 1 else _copy(local)
    now_arg = args[2] if len(args) > 2 else None

    if _same_draft(local, remote):
        merged = _copy(local)
        _refresh_attachments(merged, now_arg)
        merged["restore"] = {
            "mode": "restore",
            "merged": False,
            "source": "local",
            "attachments_renewed": sum(
                1 for item in merged["attachments"] if item["status"] == "renewed"
            ),
        }
        _append_event(merged, "draft_restored")
        merged["submit_confirmation"] = _submit_confirmation(merged)
        return merged

    # 更新时间晚的版本优先；时间相同则用修订号决胜，保持确定性。
    if (remote["updated_at"], remote["revision"]) > (
        local["updated_at"],
        local["revision"],
    ):
        winner, loser, source = remote, local, "remote"
    else:
        winner, loser, source = local, remote, "local"

    merged = _copy(winner)
    merged["completed_steps"] = sorted(
        set(winner["completed_steps"]) | set(loser["completed_steps"])
    )
    merged["furthest_step"] = max(
        winner["furthest_step"], loser["furthest_step"], merged["step"]
    )
    # 冲突字段以 winner 为准，非冲突字段从 loser 补齐。
    merged_data = copy.deepcopy(loser["data"])
    merged_data.update(winner["data"])
    merged["data"] = merged_data

    # 附件按 id 合并；同一附件以 winner 的元数据为准，再统一续期。
    attachments = {}
    for item in loser["attachments"] + winner["attachments"]:
        normalized = _attachment_key(item)
        attachments[normalized["id"]] = normalized
    merged["attachments"] = list(attachments.values())
    _refresh_attachments(merged, now_arg)

    previous_revision = max(winner["revision"], loser["revision"])
    merged["revision"] = previous_revision + 1
    merged["saved_revision"] = min(winner["saved_revision"], loser["saved_revision"])
    merged["base_revision"] = max(winner["base_revision"], loser["base_revision"])
    merged["server_revision"] = max(winner["server_revision"], loser["server_revision"])
    merged["updated_at"] = _as_int(
        now_arg, max(winner["updated_at"], loser["updated_at"]) + 1
    )
    merged["dirty"] = True
    # 合并后需要重新保存，但若任一侧已发起提交，则保持“等待服务端确认”。
    submitted = _as_int(winner["submit"].get("revision"), 0)
    if winner["submit"].get("status") == "submitted":
        submitted = max(submitted, winner["revision"])
    merged["submit"] = {
        "status": "pending_confirmation" if submitted else "draft",
        "revision": submitted,
        "confirmed_revision": _as_int(
            winner["submit"].get("confirmed_revision"), 0
        ),
    }
    merged["restore"] = {
        "mode": "merge",
        "merged": True,
        "source": source,
        "winner_revision": winner["revision"],
        "loser_revision": loser["revision"],
        "attachments_renewed": sum(
            1 for item in merged["attachments"] if item["status"] == "renewed"
        ),
    }
    _append_event(merged, "draft_merged", source=source)
    merged["submit_confirmation"] = _submit_confirmation(merged)
    return merged


def _attachment_key(item):
    if isinstance(item, dict):
        result = copy.deepcopy(item)
        result.setdefault("id", "attachment")
        return result
    return {"id": str(item)}


# --------------------------------------------------------------------------- #
# 加载 / 构建 / 渲染
# --------------------------------------------------------------------------- #

def load_wizard(*args):
    """从本地或服务端快照加载草稿，并立即续期附件链接。"""
    state = _state(args[0] if args else None)
    source = args[1] if len(args) > 1 else "draft"
    renewed = _refresh_attachments(state)
    state["loaded"] = True
    state["load"] = {
        "source": source,
        "step": state["step"],
        "completed_steps": list(state["completed_steps"]),
        "attachments_renewed": renewed,
        "dirty": state["revision"] > state["saved_revision"],
    }
    _append_event(state, "draft_loaded", source=source)
    return state


def _make_steps(state):
    completed = set(state["completed_steps"])
    return [
        {
            "key": key,
            "number": index,
            "title": STEP_TITLES[key],
            "completed": index in completed,
            "current": index == state["step"],
        }
        for index, key in enumerate(STEPS, start=1)
    ]


def build_wizard(*args):
    """把草稿状态构建成可渲染的向导结构。"""
    state = _state(args[0] if args else None)
    _refresh_attachments(state)
    if not state.get("draft_name"):
        state["draft_name"] = _draft_name_for(state)
        state["name"] = state["draft_name"]

    validation = validate_wizard(state)["validation"]
    state["steps"] = _make_steps(state)
    state["progress"] = {
        "current_step": state["step"],
        "furthest_step": state["furthest_step"],
        "completed": len(state["completed_steps"]),
        "total": len(STEPS),
        "percent": round(
            len(state["completed_steps"]) / len(STEPS) * 100, 2
        ),
    }
    state["valid"] = validation["valid"]
    state["errors"] = validation["errors"]
    state["built"] = True
    return state


def render_wizard(*args):
    """生成与界面无关的视图模型（不产生 HTML，便于测试）。"""
    state = build_wizard(args[0] if args else None)
    guard = wzd_leave_guard(state)["leave_guard"]
    state["view"] = {
        "title": state["title"],
        "draft_name": state["draft_name"],
        "current_step": state["step"],
        "steps": state["steps"],
        "progress": state["progress"],
        "fields": _fields_for(state),
        "attachments": [
            {
                "id": item["id"],
                "url": item["url"],
                "status": item["status"],
                "expires_at": item["expires_at"],
            }
            for item in state["attachments"]
        ],
        "leave_guard": guard,
        "submit_confirmation": _submit_confirmation(state),
    }
    return state


def _fields_for(state):
    data = state.get("data") or {}
    return {
        "values": copy.deepcopy(data),
        "required": copy.deepcopy(state.get("required") or {}),
    }


# --------------------------------------------------------------------------- #
# 校验 / 指标 / 审计 / 降级 / 确定性 / 回放
# --------------------------------------------------------------------------- #

def validate_wizard(*args):
    """校验步骤、附件、草稿命名与服务端提交回执。"""
    state = _state(args[0] if args else None)
    errors = []
    warnings = []

    if not 1 <= state["step"] <= len(STEPS):
        errors.append("step_out_of_range")
    for step in state["completed_steps"]:
        if not 1 <= step <= len(STEPS):
            errors.append(f"completed_step_out_of_range:{step}")

    now = state["updated_at"]
    for item in state["attachments"]:
        attachment = _attachment_key(item)
        if not attachment.get("token"):
            warnings.append(f"attachment_without_token:{attachment['id']}")
        elif _as_int(attachment.get("expires_at"), 0) <= now:
            warnings.append(f"attachment_token_expired:{attachment['id']}")

    duplicate_names = len(state["names"]) - len(set(state["names"]))
    if duplicate_names > 0:
        warnings.append(f"duplicate_draft_names:{duplicate_names}")

    required = state.get("required") or {}
    data = state.get("data") or {}
    for step_key, fields in required.items():
        index = STEP_INDEX.get(step_key, _step_number(step_key))
        if index > state["furthest_step"]:
            continue
        missing = [field for field in fields if not data.get(field)]
        for field in missing:
            errors.append(f"missing_required_field:{step_key}.{field}")

    confirmation = _submit_confirmation(state)
    if confirmation["status"] != "draft" and not confirmation["confirmed"]:
        errors.append("submit_unconfirmed_by_server")

    state["validation"] = {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "submit_confirmation": confirmation,
    }
    state["valid"] = not errors
    return state


def metrics_wizard(*args):
    """导出草稿进度、附件与版本指标。"""
    state = _state(args[0] if args else None)
    attachment_status = {}
    for item in state["attachments"]:
        status = str(_attachment_key(item).get("status", "unknown"))
        attachment_status[status] = attachment_status.get(status, 0) + 1

    completed = len(state["completed_steps"])
    state["metrics"] = {
        "steps_total": len(STEPS),
        "steps_completed": completed,
        "progress_percent": round(completed / len(STEPS) * 100, 2),
        "current_step": state["step"],
        "furthest_step": state["furthest_step"],
        "attachments": len(state["attachments"]),
        "attachment_status": attachment_status,
        "revision": state["revision"],
        "saved_revision": state["saved_revision"],
        "server_revision": state["server_revision"],
        "dirty": state["revision"] > state["saved_revision"],
        "updated_at": state["updated_at"],
        "events": len(state["events"]),
        "submit_confirmed": _submit_confirmation(state)["confirmed"],
    }
    return state


def audit_wizard(*args):
    """列出草稿恢复中最容易出问题的状态。"""
    state = _state(args[0] if args else None)
    issues = []

    if state["revision"] > state["saved_revision"]:
        issues.append("unsaved_changes")
    if state["server_revision"] > state["base_revision"]:
        issues.append("server_version_ahead")
    duplicates = len(state["names"]) - len(set(state["names"]))
    if duplicates:
        issues.append(f"duplicate_draft_names:{duplicates}")
    for item in state["attachments"]:
        attachment = _attachment_key(item)
        if (
            not attachment.get("token")
            or _as_int(attachment.get("expires_at"), 0) <= state["updated_at"]
        ):
            issues.append(f"attachment_token_stale:{attachment['id']}")
    confirmation = _submit_confirmation(state)
    if confirmation["status"] != "draft" and not confirmation["confirmed"]:
        issues.append("submit_unconfirmed_by_server")

    state["audit"] = {"ok": not issues, "issues": issues}
    return state


def fallback_wizard(*args):
    """服务端不可用时的本地降级：保留进度、续期附件、提交挂起。"""
    state = _state(args[0] if args else None)
    reason = args[1] if len(args) > 1 else "server_unavailable"
    renewed = _refresh_attachments(state)
    state["revision"] = max(state["revision"], state["saved_revision"]) + 1
    state["updated_at"] += 1
    state["dirty"] = True
    state["submit"]["status"] = "pending_confirmation"
    state["submit"]["revision"] = state["revision"]
    state["fallback"] = {
        "active": True,
        "reason": str(reason),
        "attachments_renewed": renewed,
        "local_revision": state["revision"],
        "server_revision": state["server_revision"],
    }
    _append_event(state, "fallback", reason=str(reason))
    state["submit_confirmation"] = _submit_confirmation(state)
    return state


def determinism_wizard(*args):
    """为状态生成稳定指纹，便于回放与比较。"""
    state = _state(args[0] if args else None)
    comparable = {
        key: value
        for key, value in state.items()
        if key not in {"determinism", "fingerprint"}
    }
    fingerprint = hashlib.sha256(_canonical(comparable).encode("utf-8")).hexdigest()
    state["determinism"] = {
        "fingerprint": fingerprint,
        "stable": True,
        "canonical_length": len(_canonical(comparable)),
    }
    state["fingerprint"] = fingerprint
    return state


def replay_wizard(*args):
    """按事件日志回放步骤进度，并返回最终步骤与一致性结果。"""
    state = _state(args[0] if args else None)
    events = state["events"]
    replayed_steps = []
    for event in events:
        if not isinstance(event, dict):
            continue
        if event.get("kind") == "step_persisted":
            step = _step_number(event.get("step", 1))
            if step not in replayed_steps:
                replayed_steps.append(step)

    final_step = max(replayed_steps) if replayed_steps else state["step"]
    ok = final_step <= state["furthest_step"] and all(
        step in state["completed_steps"] or step == state["step"]
        for step in replayed_steps
    )
    state["replay"] = {
        "ok": ok,
        "events_replayed": len(events),
        "replayed_steps": replayed_steps,
        "final_step": final_step,
        "state_step": state["step"],
    }
    return state
