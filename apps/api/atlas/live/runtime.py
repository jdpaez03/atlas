"""One agent run: an agent working one task of a live mission (docs/LIVE.md, step 3-6).

The agent only sees its role prompt, the ATLAS protocol, its node context, the mission objective,
its task and the reports of the tasks it depends on. It works in a tool-use loop of at most
`max_turns` turns and ends by calling `submit_report` (otherwise its final text is wrapped into a
low-confidence report).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any

from ..core.models import (
    AgentDefinition,
    AgentReport,
    AgentState,
    AgentStatus,
    ApprovalReason,
    ApprovalState,
    Attachment,
    Claim,
    ClaimKind,
    Confidence,
    MessageType,
    MissionPhase,
    Task,
    TaskStatus,
)
from ..core.store import StoreError, WorldStore
from . import browser as browser_mod
from . import designtools, flowtools, suitetools
from .agent_loader import ModelConfig, ResolvedAgent
from .context import NodeContext
from .evidence import apply_claim_check, record
from .files import FileSandbox, FileTools
from .lessons import lessons_block
from .llm import LLMError, Meter, block_to_param, response_text, tool_uses
from .prompts import (
    BROWSER_TOOLS,
    CONSULT_PROTOCOL,
    FILE_TOOLS,
    PROTOCOL,
    REQUEST_APPROVAL_TOOL,
    SUBMIT_REPORT_TOOL,
    consult_message,
    consult_tool,
    context_block,
    files_note,
    render_report,
    system_blocks,
    task_message,
    web_search_tool,
)

log = logging.getLogger("atlas.live")

BUDGET_WARNING_TURNS = 5
FALLBACK_MAX_CHARS = 12_000
GATHERED_MAX_CHARS = 200_000  # tool results kept for the rescue report (newest first when over)
DEFAULT_WEB_SEARCH_TOOL = "web_search_20260318"


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name, default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class LiveConfig:
    models: ModelConfig = field(default_factory=ModelConfig)
    max_concurrency: int = 4
    max_turns: int = 8
    max_consults: int = 2
    web_search: bool = False
    web_search_tool: str = DEFAULT_WEB_SEARCH_TOOL
    web_search_max_uses: int = 5
    max_tokens: int = 8000
    orchestrator_max_tokens: int = 12000
    orchestrator_cache_ttl: str = "1h"  # ATLAS's system prompt stays cached across the execution phase
    consult_max_tokens: int = 1500
    # Phase 5 (docs/AUDITOR.md): quality gate and error recovery
    audit: bool = True
    audit_revisions: int = 1  # FAIL → one revision round; 0 = audit only
    audit_max_tokens: int = 6000
    task_retries: int = 1  # automatic re-runs of a task after a transient error
    retry_delay: float = 10.0  # seconds before the first re-run (doubles each time)
    # Institutional documents (docs/PUBLISHING.md)
    publish: bool = True
    publish_formats: tuple[str, ...] = ("pdf", "pptx")
    publish_max_tokens: int = 16000

    @classmethod
    def from_env(cls, backend: str = "api") -> LiveConfig:
        """Defaults differ per backend: on `subscription` the models are Claude Code aliases, web search is
        on unless ATLAS_WEB_SEARCH=0 (it's included in the plan), and agents get 12 turns (a web search
        is a turn there)."""
        sub = backend == "subscription"
        raw_web = os.getenv("ATLAS_WEB_SEARCH", "").strip().lower()
        return cls(
            models=ModelConfig.from_env(backend),
            max_concurrency=_env_int("ATLAS_MAX_CONCURRENCY", 4),
            max_turns=_env_int("ATLAS_MAX_TURNS", 12 if sub else 8, minimum=2),
            max_consults=_env_int("ATLAS_MAX_CONSULTS", 2, minimum=0),
            orchestrator_cache_ttl=os.getenv("ATLAS_ORCHESTRATOR_CACHE_TTL", "1h").strip().lower() or "1h",
            web_search=raw_web in ("1", "true", "yes", "on") if raw_web else sub,
            web_search_tool=os.getenv("ATLAS_WEB_SEARCH_TOOL") or DEFAULT_WEB_SEARCH_TOOL,
            audit=os.getenv("ATLAS_AUDIT", "on").strip().lower() not in ("0", "off", "false", "no"),
            audit_revisions=_env_int("ATLAS_AUDIT_REVISIONS", 1, minimum=0),
            task_retries=_env_int("ATLAS_TASK_RETRIES", 1, minimum=0),
            retry_delay=_env_float("ATLAS_TASK_RETRY_DELAY", 10.0),
            publish=os.getenv("ATLAS_PUBLISH", "on").strip().lower() not in ("0", "off", "false", "no"),
            publish_formats=tuple(f for f in (x.strip().lower() for x in os.getenv(
                "ATLAS_PUBLISH_FORMATS", "pdf,pptx").split(",")) if f in ("pdf", "pptx")) or ("pdf", "pptx"),
            publish_max_tokens=_env_int("ATLAS_PUBLISH_MAX_TOKENS", 16000, minimum=2000),
        )


@dataclass
class MissionScope:
    """Everything an agent run may touch: one mission, one node."""

    store: WorldStore
    meter: Meter
    config: LiveConfig
    context: NodeContext
    mission_id: str
    objective: str
    node: str
    agents: dict[str, ResolvedAgent]  # planned roster (allowed in the node AND available)
    orchestrator: ResolvedAgent
    auditor: ResolvedAgent | None = None  # AUDITOR, when registered and available (never planned)
    publisher: ResolvedAgent | None = None  # SCRIBE: institutional documents from the final report
    memory: str = ""  # prior knowledge for this mission (docs/MEMORY.md): related earlier work + human notes
    touched: set[str] = field(default_factory=set)
    consulted: bool = False
    _ctx: dict[str, str] = field(default_factory=dict)

    def context_for(self, agent: AgentDefinition) -> str:
        if agent.id not in self._ctx:
            self._ctx[agent.id] = self.context.load(self.node, agent)
        return self._ctx[agent.id]

    def name(self, agent_id: str) -> str:
        r = self.agents.get(agent_id)
        if r:
            return r.agent.name
        if self.auditor is not None and agent_id == self.auditor.id:
            return self.auditor.agent.name
        if self.publisher is not None and agent_id == self.publisher.id:
            return self.publisher.agent.name
        return self.orchestrator.agent.name if agent_id == self.orchestrator.id else agent_id

    async def set_agent(self, agent_id: str, status: AgentStatus | str, *, activity: str | None = None,
                        task_id: str | None = None, with_: list[str] | None = None) -> AgentState:
        self.touched.add(agent_id)
        self.touched.update(with_ or [])
        return await self.store.set_agent_state(
            agent_id, status, mission_id=self.mission_id, activity=activity, task_id=task_id,
            collaborating_with=with_,
        )

    async def on_consult(self) -> None:
        if self.consulted:
            return
        self.consulted = True
        if self.store.mission(self.mission_id).phase == MissionPhase.EXECUTION.value:
            await self.store.set_phase(self.mission_id, MissionPhase.COLLABORATION)


def _short(text: str, n: int = 80) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [str(x) for x in value if str(x).strip()]
    return []


def _enum(value: Any, enum: type, default: Any) -> Any:
    try:
        return enum(str(value).strip().upper())
    except ValueError:
        return default


def to_claims(items: Any) -> list[Claim]:
    claims = []
    for raw in items if isinstance(items, list) else []:
        if isinstance(raw, str):
            raw = {"statement": raw}
        if not isinstance(raw, dict) or not str(raw.get("statement", "")).strip():
            continue
        claims.append(
            Claim(
                kind=_enum(raw.get("kind"), ClaimKind, ClaimKind.ASSUMPTION),  # untagged = unverified
                statement=str(raw["statement"]).strip(),
                sources=_str_list(raw.get("sources")),
                confidence=_enum(raw.get("confidence"), Confidence, Confidence.MEDIUM),
            )
        )
    return claims


def _tool_result(tool_use_id: str, content: str, *, error: bool = False,
                 images: list[tuple[str, bytes]] | None = None) -> dict[str, Any]:
    body: Any = content
    if images:
        import base64

        body = [{"type": "text", "text": content}] + [
            {"type": "image", "source": {"type": "base64", "media_type": mt, "data": base64.b64encode(b).decode()}}
            for mt, b in images]
    out: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_use_id, "content": body}
    if error:
        out["is_error"] = True
    return out


def _add_user(messages: list[dict[str, Any]], blocks: list[dict[str, Any]]) -> None:
    """Append user content, merging into the previous user turn if the assistant said nothing."""
    if messages and messages[-1]["role"] == "user":
        prev = messages[-1]["content"]
        if isinstance(prev, str):
            prev = [{"type": "text", "text": prev}]
        messages[-1]["content"] = [*prev, *blocks]
    else:
        messages.append({"role": "user", "content": blocks})


class AgentRun:
    def __init__(self, scope: MissionScope, task: Task, dep_reports: list[str]):
        self.scope = scope
        self.task = task
        self.dep_reports = dep_reports
        self.agent: ResolvedAgent = scope.agents[task.assigned_to or ""]
        self.consults = 0
        self.approval_requested = False
        self.deliverables: list[Attachment] = []
        self._files: FileTools | None = None
        self.notes: list[str] = []  # the agent's text along the way (for the fallback report)
        self.gathered: list[str] = []  # tool results as the agent got them (for the rescue report, sdk.py)
        self.turns = 0  # assistant turns so far (the turn-budget warning in tool results uses it)
        self.last_images: list[tuple[str, bytes]] = []  # images of the last browser result, for the model
        self.approved = False  # the human approved a request_approval of this run (unlocks confirm=true clicks)
        self._browser: browser_mod.BrowserSession | None = None
        cfg = self.agent.agent.browser
        self.browser_cfg = browser_mod.resolve(self.aid, cfg) if cfg is not None else None

    @property
    def aid(self) -> str:
        return self.agent.id

    @property
    def store(self) -> WorldStore:
        return self.scope.store

    def _consultable(self) -> list[str]:
        return [a for a in self.scope.agents if a != self.aid]

    @property
    def browser_problem(self) -> str | None:
        """Why a configured browser can't be used (None = usable or not configured)."""
        if self.browser_cfg is None:
            return None
        if not browser_mod.playwright_installed():
            return "Playwright is not installed on the ATLAS machine (run `uv sync` in apps/api)"
        return self.browser_cfg.problem

    @property
    def has_browser(self) -> bool:
        return self.browser_cfg is not None and self.browser_problem is None

    @property
    def max_turns(self) -> int:
        base = max(self.scope.config.max_turns, self.agent.agent.max_turns or 0)
        return max(base, self.browser_cfg.max_turns) if self.has_browser and self.browser_cfg else base

    def _tools(self) -> list[dict[str, Any]]:
        cfg = self.scope.config
        tools: list[dict[str, Any]] = []
        if self._consultable() and cfg.max_consults > 0:
            tools.append(consult_tool(self._consultable()))
        tools += [*FILE_TOOLS, *designtools.tools(self.agent.agent.capabilities), REQUEST_APPROVAL_TOOL,
                  SUBMIT_REPORT_TOOL]
        if self.has_browser:
            tools += BROWSER_TOOLS
        tools += suitetools.tools()
        tools += flowtools.tools()
        if cfg.web_search and "web_search" in self.agent.agent.tools:
            tools.append(web_search_tool(cfg.web_search_tool, cfg.web_search_max_uses))
        return tools

    async def _activity(self, text: str, status: AgentStatus = AgentStatus.WORKING) -> None:
        await self.scope.set_agent(self.aid, status, activity=text, task_id=self.task.id)

    async def _evidence(self, kind: str, ref: str, detail: str = "", ok: bool = True,
                        summary: str | None = None) -> None:
        await record(self.store, mission_id=self.scope.mission_id, task_id=self.task.id, agent_id=self.aid,
                     kind=kind, ref=ref, detail=detail, ok=ok, summary=summary)

    # -- files -----------------------------------------------------------------

    @property
    def files(self) -> FileTools:
        if self._files is None:
            self._files = FileTools(FileSandbox.for_mission(self.scope.node, self.scope.mission_id))
        return self._files

    def _files_note(self) -> str:
        sb = self.files.sb
        note = files_note(sb.readable_labels, str(sb.attachments), str(sb.outputs))
        if self.has_browser and self.browser_cfg is not None:
            note += "\n\n" + browser_mod.browser_note(self.browser_cfg)
        elif self.browser_cfg is not None:
            note += (f"\n\nYour browser is configured but unavailable: {self.browser_problem}. "
                     "Say so in limitations if the task needed it.")
        return note

    def _task_message(self) -> str:
        sc = self.scope
        suite = "\n\n".join(n for n in (suitetools.note(), flowtools.note()) if n)
        msg = task_message(
            sc.objective, sc.node, self.task, self.dep_reports,
            consultable=[f"{a} ({sc.name(a)})" for a in self._consultable()],
            approval_required=self.task.requires_approval,
            files_note=self._files_note() + ("\n\n" + suite if suite else ""),
        )
        return msg + ("\n\n" + sc.memory if sc.memory else "")

    async def _file_tool(self, name: str, data: dict[str, Any]) -> tuple[str, bool]:
        """Run a file tool in a worker thread; the activity line and the evidence come from this real call."""
        await self._activity(self.files.activity(name, data))
        try:
            res = await asyncio.to_thread(self.files.run, name, data)
        except Exception as exc:
            log.exception("file tool %s failed", name)
            await self._evidence("file_written" if name == "write_deliverable" else
                                 "file_read" if name == "read_file" else "file_listed",
                                 str(data.get("path") or data.get("filename") or ""), str(exc), ok=False)
            return f"Error: {type(exc).__name__}: {exc}", False
        await self._evidence(res.kind, res.ref, res.detail, res.ok)
        if res.attachment is not None:
            self.deliverables.append(res.attachment)
        self.last_images = res.images
        return res.text, res.ok

    # -- browser ---------------------------------------------------------------

    async def _browser_tool(self, name: str, data: dict[str, Any]) -> tuple[str, bool]:
        """Run a browser tool on this run's dedicated browser; evidence comes from what really happened."""
        if not self.has_browser or self.browser_cfg is None:
            return f"Error: no browser for this agent ({self.browser_problem or 'not configured'}).", False
        if self._browser is None:
            self._browser = browser_mod.BrowserSession(
                self.browser_cfg, outputs=self.files.sb.outputs, mission_id=self.scope.mission_id)
        await self._activity(browser_mod.activity(name, data))
        try:
            res = await self._browser.run(name, data, approved=self.approved)
        except Exception as exc:
            log.exception("browser tool %s failed", name)
            await self._evidence("browser_action", name, str(exc), ok=False)
            return f"Error: {type(exc).__name__}: {exc}", False
        for kind, ref, detail, ok in res.evidence:
            await self._evidence(kind, ref, detail, ok)
        self.deliverables += res.attachments
        self.last_images = res.images
        return res.text, res.ok

    def _budget_warning(self) -> str:
        """Without a warning the run ends mid-read and everything seen is lost."""
        left = self.max_turns - self.turns - 1
        if left > min(BUDGET_WARNING_TURNS, self.max_turns // 3):  # small budgets: warn later
            return ""
        return (f"\n\n⚠ Turn budget: about {max(left, 0)} turn(s) left. Stop reading or browsing now: make any write "
                "the task still needs, then call submit_report with everything you already have (each figure with "
                "value, unit, page or source, filters, period), the files you saved, and in `unresolved` what you "
                "could not read.")

    def _keep(self, name: str, data: dict[str, Any], text: str, ok: bool) -> str:
        """Remember a tool result for the rescue report; returns it with the turn-budget warning."""
        if ok:
            args = _short(json.dumps(data, ensure_ascii=False, default=str), 300)
            self.gathered.append(f"### {name} {args}\n{text}")
        return text + self._budget_warning()

    def gathered_block(self) -> str:
        """Everything the tools returned in this run, oldest first; when too long, the oldest are dropped."""
        kept: list[str] = []
        room = GATHERED_MAX_CHARS
        for item in reversed(self.gathered):
            if len(item) > room:
                if not kept:  # never empty: at least the start of the newest result
                    kept.append(item[:room] + "\n… [cut]")
                break
            kept.append(item)
            room -= len(item)
        dropped = len(self.gathered) - len(kept)
        head = ("# Your work so far\nYou already worked on this task and ran out of turns before reporting. These are "
                "your tool results. You can't call any other tool: do the task now with this material and deliver it "
                "in submit_report. Put what is missing in `unresolved`; claim no action that isn't here.")
        if dropped:
            head += f"\n({dropped} older result(s) left out for length: say so in limitations if it matters.)"
        if self.notes:
            head += "\n\n## Your notes\n" + "\n".join(self.notes)[-FALLBACK_MAX_CHARS:]
        return head + "\n\n" + "\n\n".join(reversed(kept))

    async def close(self) -> None:
        """Release what the run opened (the browser)."""
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                log.exception("closing the browser failed")
            self._browser = None
        if self._files is not None:
            self._files.close()

    # -- the loop ------------------------------------------------------------

    async def run(self) -> AgentReport:
        s, cfg, task = self.store, self.scope.config, self.task
        await s.update_task(task.id, status=TaskStatus.IN_PROGRESS, progress=0.05)
        await self._activity(f"Working on '{task.title}'")
        system = system_blocks(
            self.agent.role_prompt, PROTOCOL, context_block(self.scope.context_for(self.agent.agent)),
            lessons_block(self.store, self.aid, self.scope.node),
        )
        tools = self._tools()
        messages: list[dict[str, Any]] = [{"role": "user", "content": self._task_message()}]
        force = False
        nudged = False
        last_text = ""
        max_turns = self.max_turns
        for turn in range(max_turns):
            self.turns = turn
            final = turn == max_turns - 1
            if turn:  # the activity line only changes on real tool calls (never from model text)
                await s.update_task(task.id, progress=round(min(0.9, 0.05 + 0.85 * turn / max_turns), 2))
            kwargs: dict[str, Any] = {
                "model": self.agent.model,
                "max_tokens": cfg.max_tokens,
                "system": system,
                "tools": tools,
                "messages": messages,
            }
            if final or force:
                kwargs["tool_choice"] = {"type": "tool", "name": "submit_report"}
            resp = await self.scope.meter.create(**kwargs)
            content = [block_to_param(b) for b in resp.content]
            if content:
                messages.append({"role": "assistant", "content": content})
            last_text = response_text(resp) or last_text
            self._note(response_text(resp))
            await self._record_server_tools(resp)
            if resp.stop_reason == "pause_turn" and content:
                continue  # a server tool (web search) paused the turn: send it back to resume
            uses = tool_uses(resp)
            if not uses:
                if nudged or final:
                    break
                nudged = force = True
                _add_user(messages, [{"type": "text", "text": "Call submit_report now with your results."}])
                continue
            results: list[dict[str, Any]] = []
            for tu in uses:
                name, data = tu.name, (tu.input if isinstance(tu.input, dict) else {})
                if name == "submit_report":
                    if task.requires_approval and not self.approval_requested and not final:
                        results.append(_tool_result(
                            tu.id, "This task requires human approval: call request_approval first.", error=True
                        ))
                        continue
                    return await self._submit(data)
                if name == "consult":
                    results.append(await self._consult(tu.id, data))
                elif name == "request_approval":
                    results.append(await self._request_approval(tu.id, data))
                elif name in designtools.NAMES and not designtools.tools(self.agent.agent.capabilities):
                    results.append(_tool_result(tu.id, f"Error: {name} is not one of your tools.", error=True))
                elif name in FileTools.NAMES:
                    self.last_images = []
                    out, ok = await self._file_tool(name, data)
                    out = self._keep(name, data, out, ok)
                    results.append(_tool_result(tu.id, out, error=not ok, images=self.last_images))
                elif name in browser_mod.NAMES:
                    out, ok = await self._browser_tool(name, data)
                    out = self._keep(name, data, out, ok)
                    results.append(_tool_result(tu.id, out, error=not ok, images=self.last_images))
                elif name in suitetools.NAMES:
                    out, ok = await self._suite_tool(name, data)
                    out = self._keep(name, data, out, ok)
                    results.append(_tool_result(tu.id, out, error=not ok))
                elif name in flowtools.NAMES:
                    out, ok = await self._flow_tool(name, data)
                    out = self._keep(name, data, out, ok)
                    results.append(_tool_result(tu.id, out, error=not ok))
                else:
                    results.append(_tool_result(tu.id, f"Unknown tool '{name}'.", error=True))
            _add_user(messages, results)
        return await self._fallback(last_text)

    async def _record_server_tools(self, resp: Any) -> None:
        """Evidence for the API's server tools (web_search / web_fetch), from the server_tool_use blocks and
        their result blocks (an error result marks the evidence as failed)."""
        errors: dict[str, str] = {}
        for b in resp.content:
            btype = str(getattr(b, "type", "") or "")
            if btype.endswith("_tool_result"):
                content = getattr(b, "content", None)
                ctype = content.get("type") if isinstance(content, dict) else getattr(content, "type", None)
                if ctype and str(ctype).endswith("_error"):
                    code = content.get("error_code") if isinstance(content, dict) else getattr(
                        content, "error_code", None)
                    errors[str(getattr(b, "tool_use_id", ""))] = str(code or ctype)
        for b in resp.content:
            if getattr(b, "type", None) != "server_tool_use":
                continue
            name = getattr(b, "name", "")
            data = getattr(b, "input", None) or {}
            if name in ("web_search", "web_fetch"):
                err = errors.get(str(getattr(b, "id", "")))
                await self._web_evidence("WebSearch" if name == "web_search" else "WebFetch", data, err)

    async def _web_evidence(self, tool: str, data: dict[str, Any], error: str | None = None) -> None:
        """Activity + evidence for one web search or fetch (both backends)."""
        search = tool == "WebSearch"
        what = str(data.get("query") or data.get("url") or "")
        await self._activity((f"Searching the web · {_short(what, 60)}" if search else f"Fetching {_short(what, 70)}")
                             if what else ("Searching the web" if search else "Fetching a web page"))
        verb = "searched the web ·" if search else "fetched"
        summary = f"{self.agent.agent.name} {verb} {_short(what)}" + (f" · failed: {error}" if error else "")
        await self._evidence("web_search" if search else "web_fetch", what, error or "", ok=error is None,
                             summary=summary)

    # -- tools ---------------------------------------------------------------

    async def _consult(self, tool_id: str, data: dict[str, Any]) -> dict[str, Any]:
        sc, s, task = self.scope, self.store, self.task
        target_id = str(data.get("agent_id", "")).strip()
        question = str(data.get("question", "")).strip()
        if self.consults >= sc.config.max_consults:
            return _tool_result(tool_id, f"Consultation limit reached ({sc.config.max_consults}).", error=True)
        if target_id == self.aid or target_id not in sc.agents:
            return _tool_result(tool_id, f"'{target_id}' cannot be consulted in this mission.", error=True)
        if not question:
            return _tool_result(tool_id, "The question is empty.", error=True)
        self.consults += 1
        target = sc.agents[target_id]
        await sc.on_consult()
        request = await s.send_message(
            sc.mission_id, self.aid, target_id, MessageType.REQUEST, _short(question), question,
            task_id=task.id, requires_response=True,
        )
        prev = s.agent_state(target_id)
        await sc.set_agent(self.aid, AgentStatus.COLLABORATING, activity=f"Consulting {target.agent.name}",
                           task_id=task.id, with_=[target_id])
        own_task = prev.current_task_id if prev.current_task_id in {
            t.id for t in s.tasks_for(sc.mission_id)} else None
        mine = await sc.set_agent(target_id, AgentStatus.COLLABORATING,
                                  activity=f"Answering {self.agent.agent.name}", task_id=own_task,
                                  with_=[self.aid])
        ok = True
        try:
            answer = await self._ask(target, question) or "(no answer)"
        except LLMError as exc:
            ok = False
            answer = f"The consultation failed: {exc}"
        finally:
            await self._restore(target_id, prev, mine)
        if ok:
            await s.send_message(
                sc.mission_id, target_id, self.aid, MessageType.ANSWER, f"Re: {_short(question, 70)}", answer,
                task_id=task.id, in_reply_to=request.id,
            )
        await self._evidence("consult", target_id, _short(question, 200) if ok else answer, ok=ok)
        await self._activity(f"Working on '{task.title}'")
        return _tool_result(tool_id, answer, error=not ok)

    async def _ask(self, target: ResolvedAgent, question: str) -> str:
        """One LLM call answering a consultation with the target agent's role prompt (fast model, no tools)."""
        sc = self.scope
        resp = await sc.meter.create(
            model=sc.config.models.fast,
            max_tokens=sc.config.consult_max_tokens,
            system=system_blocks(target.role_prompt, CONSULT_PROTOCOL, context_block(sc.context_for(target.agent)),
                                 lessons_block(sc.store, target.id, sc.node)),
            messages=[{"role": "user", "content": consult_message(sc.objective, self.agent.agent.name, question)}],
        )
        return response_text(resp)

    async def _restore(self, agent_id: str, prev: AgentState, mine: AgentState) -> None:
        """Put the consulted agent back as it was, unless it changed state in the meantime."""
        now = self.store.agent_state(agent_id)
        if now.updated_at != mine.updated_at or now.status != mine.status:
            return
        try:
            await self.store.set_agent_state(
                agent_id, prev.status, activity=prev.activity, task_id=prev.current_task_id,
                collaborating_with=prev.collaborating_with,
                mission_id=None if prev.current_task_id else self.scope.mission_id,
            )
        except StoreError:
            await self.store.reset_agent(agent_id, mission_id=self.scope.mission_id)

    async def _request_approval(self, tool_id: str, data: dict[str, Any]) -> dict[str, Any]:
        task = self.task
        default = task.approval_reason or ApprovalReason.CONSEQUENTIAL_DECISION
        reason = _enum(data.get("reason"), ApprovalReason, default)
        title = _short(str(data.get("title") or task.title), 120)
        detail = str(data.get("detail") or "").strip() or title
        proposed = str(data.get("proposed_action") or "").strip() or None
        approved, state, note = await self._ask_human(reason, title, detail, proposed)
        payload = {"decision": state, "note": note}
        guidance = (
            "The human approved. You may proceed as proposed (you still only prepare/recommend)."
            if approved
            else "The human did NOT approve. Do not perform the action; adapt, and record it in your report."
        )
        return _tool_result(tool_id, json.dumps(payload, ensure_ascii=False) + "\n" + guidance)

    async def _ask_human(self, reason: ApprovalReason, title: str, detail: str,
                         proposed: str | None, *, unlocks: bool = True) -> tuple[bool, str, str]:
        """Raise an approval and wait for the decision → (approved, state, note). `unlocks`: an approval
        given through request_approval also unlocks the browser's confirm=true clicks; a Suite write's doesn't."""
        s, task = self.store, self.task
        approval = await s.request_approval(
            self.scope.mission_id, self.aid, reason, title, detail, proposed_action=proposed, task_id=task.id
        )
        self.approval_requested = True
        await s.update_task(task.id, status=TaskStatus.AWAITING_APPROVAL)
        await self._activity("Awaiting human approval", AgentStatus.WAITING)
        decided = await s.wait_for_decision(approval.id)
        approved = decided.state == ApprovalState.APPROVED.value
        if unlocks:
            self.approved = self.approved or approved
        await self._evidence(
            "approval", approval.id, f"{decided.state}: {title}" + (f" · {decided.decision_note}"
                                                                    if decided.decision_note else ""),
            ok=decided.state in (ApprovalState.APPROVED.value, ApprovalState.REJECTED.value),
        )
        if s.task(task.id).status == TaskStatus.AWAITING_APPROVAL.value:
            await s.update_task(task.id, status=TaskStatus.IN_PROGRESS)
        await self._activity(f"{'Approved' if approved else 'Rejected'} · {title}")
        return approved, decided.state, decided.decision_note or ""

    # -- Power Automate ----------------------------------------------------------

    async def _flow_tool(self, name: str, data: dict[str, Any]) -> tuple[str, bool]:
        """flow_read, or a Power Automate change that first asks the human (flowtools.py)."""
        if name not in {t["name"] for t in flowtools.tools()}:
            return ("Error: this Power Automate tool is not available here ("
                    + ("changes are off: ATLAS_FLOW_WRITE" if flowtools.enabled() else "Power Automate is not "
                       "configured: ATLAS_FLOW_ENABLED") + ").", False)
        if name == "flow_read":
            await self._activity(f"Reading Power Automate · {_short(str(data.get('what') or ''), 30)}")
            try:
                text, ref = await asyncio.to_thread(flowtools.read, data)
            except flowtools.FlowToolError as exc:
                await self._evidence("external_call", f"Power Automate {data.get('what') or ''}", str(exc), ok=False)
                return f"Error: {exc}", False
            await self._evidence("external_call", f"Power Automate GET {ref}", "read")
            return text, True
        try:
            plan = await asyncio.to_thread(flowtools.plan_write, name, data)
        except flowtools.FlowToolError as exc:
            return f"Error: {exc}", False
        approved, state, note = await self._ask_human(
            ApprovalReason.CONSEQUENTIAL_DECISION, _short(plan.title, 120), plan.detail, plan.proposed_action,
            unlocks=False)
        if not approved:
            return (json.dumps({"decision": state, "note": note}, ensure_ascii=False)
                    + "\nThe human did NOT approve: nothing was changed in Power Automate. Adapt and record it."), True
        await self._activity(_short(plan.title, 80))
        try:
            text = await asyncio.to_thread(flowtools.execute, plan)
        except flowtools.FlowToolError as exc:
            await self._evidence("external_call", f"Power Automate {plan.ref}", str(exc), ok=False)
            return f"Approved, but it failed: {exc}", False
        await self._evidence("external_call", f"Power Automate {plan.ref}", _short(text, 300))
        return text + (f"\nThe human's note: {note}" if note else ""), True

    # -- PAGA Suite --------------------------------------------------------------

    async def _suite_tool(self, name: str, data: dict[str, Any]) -> tuple[str, bool]:
        """suite_read, or a Suite write that first asks the human (suitetools.py). Evidence = the real call."""
        if name not in {t["name"] for t in suitetools.tools()}:
            return ("Error: this PAGA Suite tool is not available here ("
                    + ("writing is off: ATLAS_SUITE_WRITE" if suitetools.suite_configured() else
                       "the Suite is not configured") + ").", False)
        if name == "suite_read":
            await self._activity(f"Reading PAGA Suite · {_short(str(data.get('what') or ''), 30)}")
            try:
                text, ref = await suitetools.read(data)
            except suitetools.SuiteToolError as exc:
                await self._evidence("external_call", f"PAGA Suite {data.get('what') or ''}", str(exc), ok=False)
                return f"Error: {exc}", False
            await self._evidence("external_call", f"PAGA Suite GET {ref}", "read")
            return text, True
        try:
            plan = await suitetools.plan(name, data)
        except suitetools.SuiteToolError as exc:
            return f"Error: {exc}", False
        approved, state, note = await self._ask_human(
            ApprovalReason.CONSEQUENTIAL_DECISION, _short(plan.title, 120), plan.detail, plan.proposed_action,
            unlocks=False)
        if not approved:
            return (json.dumps({"decision": state, "note": note}, ensure_ascii=False)
                    + "\nThe human did NOT approve: nothing was written to PAGA Suite. Adapt (the note may say "
                      "what to change) and record it in your report."), True
        await self._activity(_short(plan.title, 80))
        try:
            text = await suitetools.execute(plan)
        except suitetools.SuiteToolError as exc:
            await self._evidence("external_call", f"PAGA Suite {plan.method} {plan.ref}", str(exc), ok=False)
            return f"Approved, but the write failed: {exc}", False
        await self._evidence("external_call", f"PAGA Suite {plan.method} {plan.ref}", _short(text, 300))
        return text + (f"\nThe human's note: {note}" if note else ""), True

    # -- reports -------------------------------------------------------------

    async def _submit(self, data: dict[str, Any]) -> AgentReport:
        s, task = self.store, self.task
        await self._activity("Drafting report")
        limitations = _str_list(data.get("limitations"))
        if task.requires_approval and not self.approval_requested:
            limitations.append("The task required human approval but the agent did not request it.")
        actions, inputs = _str_list(data.get("actions_taken")), _str_list(data.get("inputs_used"))
        evidence = s.evidence_for(self.scope.mission_id, task.id)
        # claim check: files the report mentions must have a system record
        limitations, confidence = apply_claim_check(
            actions, inputs, limitations, _enum(data.get("confidence"), Confidence, Confidence.MEDIUM),
            task_evidence=evidence, mission_evidence=s.evidence_for(self.scope.mission_id),
            provided=self.scope.context_for(self.agent.agent),
        )
        report = await s.submit_report(
            self.scope.mission_id, task.id, self.aid,
            str(data.get("asked_to") or task.title).strip(),
            actions_taken=actions,
            inputs_used=inputs,
            findings=to_claims(data.get("findings")),
            unresolved=_str_list(data.get("unresolved")),
            needs_agents=_str_list(data.get("needs_agents")),
            confidence=confidence,
            limitations=limitations,
            evidence=evidence,
            deliverables=list(self.deliverables),
        )
        await s.update_task(task.id, status=TaskStatus.COMPLETED)
        return report

    def _note(self, text: str | None) -> None:
        """Keep what the agent wrote along the way: if it runs out of turns, the fallback report has it."""
        text = (text or "").strip()
        if text and (not self.notes or self.notes[-1] != text):
            self.notes.append(text)

    async def _fallback(self, last_text: str) -> AgentReport:
        s, task = self.store, self.task
        await s.log(
            f"{self.agent.agent.name} ended without submit_report · wrapping its output",
            mission_id=self.scope.mission_id, agent_id=self.aid,
        )
        # Everything it wrote along the way (newest kept when long): figures noted mid-browse are not lost.
        written = "\n\n".join(self.notes or [last_text]).strip()
        if len(written) > FALLBACK_MAX_CHARS:
            written = "… " + written[-FALLBACK_MAX_CHARS:]
        statement = written or "The agent ended without producing a result."
        report = await s.submit_report(
            self.scope.mission_id, task.id, self.aid, task.title,
            actions_taken=["Worked on the task without submitting a structured report"],
            findings=[Claim(kind=ClaimKind.ASSUMPTION, statement=statement, confidence=Confidence.LOW)],
            unresolved=["The agent's output was not structured into tagged findings"],
            confidence=Confidence.LOW,
            limitations=["Auto-wrapped: the agent did not call submit_report"],
            evidence=s.evidence_for(self.scope.mission_id, task.id),
            deliverables=list(self.deliverables),
        )
        await s.update_task(task.id, status=TaskStatus.COMPLETED)
        return report


def dependency_inputs(scope: MissionScope, task: Task, refs: dict[str, str]) -> list[str]:
    """Rendered reports of the tasks `task` depends on (and nothing else)."""
    by_task = {r.task_id: r for r in scope.store.reports_for(scope.mission_id)}
    ref_of = {v: k for k, v in refs.items()}
    out = []
    for dep_id in task.depends_on:
        dep = scope.store.task(dep_id)
        report = by_task.get(dep_id)
        if report:
            out.append(render_report(report, title=dep.title, agent_name=scope.name(report.agent_id),
                                     ref=ref_of.get(dep_id)))
    return out
