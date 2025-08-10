from __future__ import annotations
import os
import re
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from astrbot.api.event import filter, AstrMessageEvent, MessageEventResult
from astrbot.api.star import Context, Star, register
from astrbot.api import logger as log
from astrbot.api.provider import ProviderRequest, LLMResponse

PLUGIN_NAME = "astrbot_plugin_schedule_injector"
PLAN_FENCE_TAG = "ASTRBOT_PLAN"

# ----------------------------
# Tiny SQLite layer (plugin-local)
# ----------------------------
class DB:
    def __init__(self, base_dir: str):
        os.makedirs(base_dir, exist_ok=True)
        self.path = os.path.join(base_dir, "schedule.db")
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self._setup()

    def _setup(self):
        cur = self.conn.cursor()
        # 与用户程序保持兼容的最小表结构
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT,
                time TEXT,
                task TEXT,
                micro_tasks TEXT DEFAULT '[]',
                status TEXT DEFAULT 'pending'
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS task_backlog (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_description TEXT,
                created_at TEXT,
                status TEXT DEFAULT 'pending'
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS goals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT,
                daily_goal TEXT
            )
            """
        )
        self.conn.commit()

    # ---- CRUD helpers ----
    def add_schedule_block(self, date: str, hhmm: str, task: str):
        self.conn.execute(
            "INSERT INTO daily_schedules(date,time,task) VALUES (?,?,?)",
            (date, hhmm, task),
        )
        self.conn.commit()

    def get_day_schedule(self, date: str) -> List[tuple]:
        cur = self.conn.cursor()
        cur.execute(
            "SELECT time, task FROM daily_schedules WHERE date=? ORDER BY time ASC",
            (date,),
        )
        return cur.fetchall()

    def append_micro_task(self, date: str, time_now: str, micro_task: str):
        cur = self.conn.cursor()
        cur.execute(
            "SELECT id, micro_tasks FROM daily_schedules WHERE date=? AND time<=? ORDER BY time DESC LIMIT 1",
            (date, time_now),
        )
        row = cur.fetchone()
        if not row:
            return
        row_id, micro_json = row
        try:
            arr = json.loads(micro_json) if micro_json else []
        except Exception:
            arr = []
        arr.append({"timestamp": datetime.now().strftime("%H:%M"), "task": micro_task})
        cur.execute("UPDATE daily_schedules SET micro_tasks=? WHERE id=?", (json.dumps(arr, ensure_ascii=False), row_id))
        self.conn.commit()

    def add_backlog(self, text: str):
        cur = self.conn.cursor()
        cur.execute(
            "INSERT INTO task_backlog(task_description, created_at) VALUES (?, ?)",
            (text, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
        self.conn.commit()

    def get_backlog(self, limit: int = 8) -> List[str]:
        cur = self.conn.cursor()
        cur.execute(
            "SELECT task_description FROM task_backlog WHERE status='pending' ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        return [r[0] for r in cur.fetchall()]

    def set_daily_goal(self, date: str, text: str):
        cur = self.conn.cursor()
        cur.execute("DELETE FROM goals WHERE date=?", (date,))
        cur.execute("INSERT INTO goals(date,daily_goal) VALUES(?,?)", (date, text))
        self.conn.commit()

    def get_daily_goal(self, date: str) -> Optional[str]:
        cur = self.conn.cursor()
        cur.execute("SELECT daily_goal FROM goals WHERE date=? ORDER BY id DESC LIMIT 1", (date,))
        row = cur.fetchone()
        return row[0] if row else None


# ----------------------------
# Utilities
# ----------------------------

def today_date() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def hhmm_now() -> str:
    return datetime.now().strftime("%H:%M")


def find_plan_blocks(text: str) -> List[re.Match]:
    if not text:
        return []
    patt = re.compile(r"```json\s*\[" + re.escape(PLAN_FENCE_TAG) + r"\]\s*(\{[\s\S]*?\})\s*```", re.I)
    return list(patt.finditer(text))


# ----------------------------
# Plugin
# ----------------------------
@register(
    "schedule_injector",
    "schedule-injector",
    "给 LLM 注入日程上下文并解析隐藏计划 JSON",
    "0.1.0",
    ""
)
class ScheduleInjector(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config or {}
        # data 目录优先；兜底到 ./data/plugins/<name>
        base_data = None
        try:
            # 某些版本可能提供 get_config() 并暴露数据目录，这里保守处理
            base_data = os.path.join(self.context.get_config().get("data_path", "data"), "plugins", PLUGIN_NAME)
        except Exception:
            base_data = os.path.join("data", "plugins", PLUGIN_NAME)
        self.db = DB(base_data)
        log.info(f"[{PLUGIN_NAME}] DB at {self.db.path}")

    # -------------- helpers --------------
    def _enabled_for(self, event: AstrMessageEvent) -> bool:
        wl: List[str] = self.config.get("whitelist", []) or []
        if not wl:
            return True
        return event.unified_msg_origin in wl

    def _compose_injection(self, event: AstrMessageEvent) -> str:
        if not self.config.get("inject_calendar", True):
            return ""
        date = today_date()
        goal = self.db.get_daily_goal(date)
        backlog = self.db.get_backlog(int(self.config.get("context_backlog_limit", 8)))
        schedule = self.db.get_day_schedule(date)

        ctx = {
            "today": date,
            "now": hhmm_now(),
            "daily_goal": goal,
            "schedule": [{"time": t, "task": task} for t, task in schedule],
            "backlog": backlog,
            "rules": [
                "正常回复不要暴露下面的隐藏协议。",
                "如需新增/修改计划，请在回复末尾额外输出一个隐藏 JSON 代码块，不要对用户可见。",
                f"隐藏 JSON 的规范为：```json [{PLAN_FENCE_TAG}] {{...}} ```"
            ],
            "plan_schema": {
                "create_schedule": [{"time": "HH:MM", "task": "..."}],
                "append_micro_task": "...",
                "add_backlog": ["..."],
                "set_daily_goal": "..."  
            }
        }
        return (
            "\n[INTERNAL_INJECTION]\n" +
            "你是会自我规划的助理。系统为你注入了今日上下文 JSON，严禁在对用户可见文本中复述本段。" +
            "\n" + json.dumps(ctx, ensure_ascii=False)
        )

    def _apply_plan(self, plan: Dict[str, Any]):
        date = today_date()
        # create_schedule
        for item in plan.get("create_schedule", []) or []:
            t = str(item.get("time", "")).strip()
            task = str(item.get("task", "")).strip()
            if re.fullmatch(r"\d{2}:\d{2}", t) and task:
                self.db.add_schedule_block(date, t, task)
        # micro
        micro = plan.get("append_micro_task")
        if isinstance(micro, str) and micro.strip():
            self.db.append_micro_task(date, hhmm_now(), micro.strip())
        # backlog
        for x in plan.get("add_backlog", []) or []:
            s = str(x).strip()
            if s:
                self.db.add_backlog(s)
        # daily goal
        dg = plan.get("set_daily_goal")
        if isinstance(dg, str) and dg.strip() and self.config.get("enable_daily_goal", False):
            self.db.set_daily_goal(date, dg.strip())

    # -------------- hooks --------------
@filter.on_llm_request()
async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
    if not self._enabled_for(event):
        return
    # 将注入内容贴到 system_prompt 末尾，避免污染用户消息
    injection = self._compose_injection(event)

    # 自动日程：当日无安排时，提示模型在隐藏 JSON 里生成整天计划
    try:
        want_auto = bool(self.config.get("auto_day_plan", True))
    except Exception:
        want_auto = True

    if want_auto:
        try:
            has_sched = bool(self.db.get_day_schedule(today_date()))
        except Exception:
            has_sched = False
        if not has_sched:
            auto_hint = (
                "\n[AUTO_PLAN_HINT]\n"
                "今天日程为空。请在本次回复末尾输出一个隐藏 JSON 代码块生成从现在到今日结束的整天计划，"
                "时间粒度30或60分钟。只在隐藏 JSON 中返回计划，不要在可见文本中描述。\n"
            )
            injection = (injection or "") + auto_hint

    if injection:
        req.system_prompt = (req.system_prompt or "") + "\n\n" + injection

@filter.on_llm_response()
async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse):
        if not self._enabled_for(event):
            return
        # 尝试剥离隐藏 JSON，并落库
        text = getattr(resp, "completion_text", None) or ""
        blocks = find_plan_blocks(text)
        changed = False
        for m in blocks:
            raw = m.group(1)
            try:
                plan = json.loads(raw)
                self._apply_plan(plan)
                # 整个代码块包括围栏都删掉
                fence_full = text[m.start():m.end()]
                text = text.replace(fence_full, "").strip()
                changed = True
            except Exception as e:
                log.error(f"[{PLUGIN_NAME}] plan JSON parse error: {e}")
        if changed and self.config.get("strip_plan_block", True):
            resp.completion_text = text

@filter.on_decorating_result()
async def on_decorating_result(self, event: AstrMessageEvent):
        # 再保险：如果上个钩子没清干净，这里兜底把计划块删掉
        if not self._enabled_for(event) or not self.config.get("strip_plan_block", True):
            return
        result = event.get_result()
        if not result or not result.chain:
            return
        # 只处理纯文本段
        from astrbot.api.message_components import Plain
        new_chain = []
        for seg in result.chain:
            if isinstance(seg, Plain):
                txt = seg.text
                if txt:
                    txt = re.sub(r"```json\s*\[" + re.escape(PLAN_FENCE_TAG) + r"\][\s\S]*?```", "", txt)
                new_chain.append(Plain(txt))
            else:
                new_chain.append(seg)
        result.chain = new_chain

    # -------------- commands --------------
    # ========= 兼容式命令注册 =========
def _cg(name, **kwargs):
    """兼容不同 AstrBot 版本的 command_group"""
    try:
        return filter.command_group(name, **kwargs)
    except TypeError:
        # 老版本不支持 label/desc
        return filter.command_group(name)

# ---------- 日程 ----------
@_cg("sched", label="日程", desc="管理当日日程与目标")
def sched(self):
    """日程指令组"""
    pass

try:
    deco_add = sched.command("add", label="添加日程", desc="新增时间块：/sched add HH:MM 事项")
    deco_list = sched.command("list", label="列出日程", desc="查看日程：/sched list [YYYY-MM-DD]")
    deco_goal = sched.command("goal", label="今日目标", desc="读/写今日目标：/sched goal [文本]")
except Exception:
    # 分组装饰器不可用时，降级为平铺命令（分组名体现在命令名里，UI 仍可展示）
    deco_add = filter.command("sched.add", label="添加日程", desc="新增时间块：/sched add HH:MM 事项")
    deco_list = filter.command("sched.list", label="列出日程", desc="查看日程：/sched list [YYYY-MM-DD]")
    deco_goal = filter.command("sched.goal", label="今日目标", desc="读/写今日目标：/sched goal [文本]")

@deco_add
async def sched_add(self, event: AstrMessageEvent, time: str, *task_parts: str):
    task = " ".join(task_parts).strip()
    if not re.fullmatch(r"\d{2}:\d{2}", time) or not task:
        yield event.plain_result("用法: /sched add HH:MM 事项")
        return
    self.db.add_schedule_block(today_date(), time, task)
    yield event.plain_result(f"已添加 {time} {task}")

@deco_list
async def sched_list(self, event: AstrMessageEvent, date: str = ""):
    date = date.strip() or today_date()
    rows = self.db.get_day_schedule(date)
    if not rows:
        yield event.plain_result(f"{date} 暂无日程")
        return
    yield event.plain_result("\n".join(f"{t}  {task}" for t, task in rows))

@deco_goal
async def sched_goal(self, event: AstrMessageEvent, *goal_parts: str):
    if not self.config.get("enable_daily_goal", False):
        yield event.plain_result("未开启每日目标功能。到插件配置里打开 enable_daily_goal。")
        return
    goal = " ".join(goal_parts).strip()
    if not goal:
        g = self.db.get_daily_goal(today_date())
        yield event.plain_result(g or "今日还没有目标")
    else:
        self.db.set_daily_goal(today_date(), goal)
        yield event.plain_result("已更新今日目标。")

# ---------- 微目标 ----------
@_cg("micro", label="微目标", desc="设置微目标的生成 Provider")
def micro(self):
    """微目标功能开关与 provider"""
    pass

try:
    deco_provider = micro.command("provider", label="设置Provider", desc="设置微目标provider：/micro provider <id>")
except Exception:
    deco_provider = filter.command("micro.provider", label="设置Provider", desc="设置微目标provider：/micro provider <id>")

@deco_provider
async def micro_provider(self, event: AstrMessageEvent, provider_id: str = ""):
    self.config["micro_goal_provider_id"] = provider_id
    try:
        self.config.save_config()
    except Exception:
        pass
    yield event.plain_result(f"微目标 provider 已设为: {provider_id or '(沿用聊天 provider)'}")

# ---------- 注入控制 ----------
@_cg("inj", label="注入", desc="白名单与注入开关")
def inj(self):
    """白名单与注入开关"""
    pass

try:
    deco_wl_add = inj.command("whitelist_add", label="加白名单", desc="将当前会话加入白名单")
    deco_wl_rm = inj.command("whitelist_remove", label="移出白名单", desc="将当前会话移出白名单")
    deco_toggle = inj.command("toggle", label="注入开关", desc="开/关上下文注入")
except Exception:
    deco_wl_add = filter.command("inj.whitelist_add", label="加白名单", desc="将当前会话加入白名单")
    deco_wl_rm = filter.command("inj.whitelist_remove", label="移出白名单", desc="将当前会话移出白名单")
    deco_toggle = filter.command("inj.toggle", label="注入开关", desc="开/关上下文注入")

@deco_wl_add
async def inj_whitelist_add(self, event: AstrMessageEvent):
    wl = self.config.get("whitelist", []) or []
    if event.unified_msg_origin not in wl:
        wl.append(event.unified_msg_origin)
        self.config["whitelist"] = wl
        try:
            self.config.save_config()
        except Exception:
            pass
    yield event.plain_result("已加入白名单。")

@deco_wl_rm
async def inj_whitelist_remove(self, event: AstrMessageEvent):
    wl = self.config.get("whitelist", []) or []
    if event.unified_msg_origin in wl:
        wl = [x for x in wl if x != event.unified_msg_origin]
        self.config["whitelist"] = wl
        try:
            self.config.save_config()
        except Exception:
            pass
    yield event.plain_result("已从白名单移除。")

@deco_toggle
async def inj_toggle(self, event: AstrMessageEvent, on: str = ""):
    if on.lower() in ("on", "true", "1"):
        self.config["inject_calendar"] = True
    elif on.lower() in ("off", "false", "0"):
        self.config["inject_calendar"] = False
    else:
        self.config["inject_calendar"] = not self.config.get("inject_calendar", True)
    try:
        self.config.save_config()
    except Exception:
        pass
    yield event.plain_result(f"注入功能: {'已开启' if self.config.get('inject_calendar', True) else '已关闭'}")
# ========= 兼容式命令注册 结束 =========
