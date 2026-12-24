import asyncio
import os
import sys
from typing import Optional, List, Dict, Any
from config import ConfigManager
from ui import get_ui
from tools import (
    ToolRegistry,
    CalculatorTool,
    MemoryTool,
    NoteTool,
    AskUserTool,
    TodoTool,
    PermissionManager,
    WebSearchTool,
    WebFetchTool,
    ReadFileTool,
    WriteFileTool,
    EditFileTool,
    HashEditTool,
    GlobTool,
    GrepTool,
    ShellTool,
    DelegateTaskTool,
    GoalTool,
    AdvisorTool,
    ExploreTool,
    SynthesizeTool,
    ConsensusTool,
    SearchSymbolsTool,
    BackgroundShellTool,
    GitInitTool,
    GitStatusTool,
    GitDiffTool,
    GitCommitTool,
    GitPushTool,
    GitBranchTool,
    WaitForEventTool,
)
import tool_synthesis
import symbol_search
import project_rules
import repo_map
import reflexion
import modes
import jobs
import context_mentions
import distill
import repair
import hooks
from turn_queue import TurnQueue, EventRegistry
from session_logger import SessionLogger
from session_manager import SessionManager
from checkpoint import CheckpointManager
from guard import SafetyGuard
from terminal_ui import MeshPromptSession
from commands.registry import CommandRegistry
from commands import (
    register_model_commands,
    register_agent_commands,
    register_session_commands,
    register_system_commands,
)
from mcp.client import MCPManager
from skills import SkillRegistry, PythonCodingSkill
from tool_orchestrator import ToolOrchestrator
from inference_coordinator import InferenceCoordinator
from theme import console
from glyphs import LIGHTNING, SCROLL


class MeshEngine:
    """
    Central orchestration engine for Mesh: handles component lifecycle,
    REPL input loops, system prompt assembly, command routing, and delegates
    inference streaming and tool execution to InferenceCoordinator and ToolOrchestrator.
    """
    def __init__(self):
        self.config_mgr = ConfigManager()
        self.tool_registry = ToolRegistry()
        self.session_logger = SessionLogger(
            filepath=self.config_mgr.config.logging.filepath,
            enabled=self.config_mgr.config.logging.enabled
        )
        self.session_manager = SessionManager(self)
        self.subagent_distiller = distill.SubAgentDistiller(self.config_mgr)
        self.tool_registry.subagent_distiller = self.subagent_distiller
        self.repair_engine = repair.RepairEngine(self.config_mgr)
        self.tool_registry.repair_engine = self.repair_engine
        self.safety_guard = SafetyGuard(self.config_mgr, enabled=self.config_mgr.config.guard_enabled)
        self.tool_registry.safety_guard = self.safety_guard
        self.checkpoint_mgr = CheckpointManager()
        self.prompt_session = MeshPromptSession(self)
        
        self.permission_manager = PermissionManager()
        self.skill_registry = SkillRegistry(self.tool_registry)
        self.cmd_registry = CommandRegistry()
        self.mcp_manager = MCPManager(config_mgr=self.config_mgr)
        hooks.hook_manager._config_mgr = self.config_mgr
        self.tool_registry.hook_manager = hooks.hook_manager
        self.turn_queue = TurnQueue()
        self.event_registry = EventRegistry(self.turn_queue)
        self.tool_registry.event_registry = self.event_registry
        self._current_turn_task = None
        self._shutdown_done = False
        self.debug_mode: bool = False
        self.subagent_distiller.debug_mode = self.debug_mode
        self.tools_enabled: bool = True
        self.is_running: bool = False
        self.current_mode: str = modes.DEFAULT_MODE
        self._pre_yolo_guard_autonomy: Optional[str] = None
        self._pre_yolo_permission_auto_approve: Optional[bool] = None
        self.messages: List[Dict[str, Any]] = []

        # Session metrics tracking
        self.session_prompt_tokens: int = 0
        self.session_completion_tokens: int = 0
        self.session_cached_tokens: int = 0
        self.session_cost_usd: float = 0.0

        # Subsystems for tool orchestration and multi-turn inference
        self.tool_orchestrator = ToolOrchestrator(self)
        self.inference_coordinator = InferenceCoordinator(self, self.tool_orchestrator)

        self.setup_defaults()
        self.tool_registry.mode_blocked_tools = modes.blocked_tools_for_mode(self.current_mode, self.tool_registry)
        self.update_system_message(self.config_mgr.config.system_prompt)

    def reload_project_context(self):
        """Re-indexes codebase symbols in background, reloads project rules, and regenerates Repo Map for CWD."""
        symbol_search.symbol_indexer.start_background_indexing(".", force=True, on_complete=lambda count: self.update_system_message())
        tool_synthesis.load_all_custom_tools(self.tool_registry)
        self.update_system_message()

    def update_system_message(self, base_prompt: str = None):
        if not base_prompt:
            base_prompt = self.config_mgr.config.system_prompt or "You are a helpful text-based AI assistant."

        skill_instructions = self.skill_registry.get_combined_system_instructions()
        full_sys = base_prompt
        if skill_instructions:
            full_sys += f"\n\nActive Skills Instructions:\n{skill_instructions}"

        mcp_skills_section = self.mcp_manager.skills_prompt() if hasattr(self, "mcp_manager") else ""
        if mcp_skills_section:
            full_sys += f"\n\n{mcp_skills_section}"

        goal_section = self.goal_tool.as_system_prompt_section() if hasattr(self, "goal_tool") else ""
        if goal_section:
            full_sys += f"\n\n{goal_section}"

        if hasattr(self, "current_mode"):
            mode_def = modes.MODES.get(self.current_mode, modes.MODES[modes.DEFAULT_MODE])
            full_sys += f"\n\n## Current Mode: {mode_def.label}\n{mode_def.system_note}"

        reflexion_section = reflexion.get_reflexion_instructions()
        if reflexion_section:
            full_sys += f"\n\n{reflexion_section}"

        proj_rules_section = project_rules.get_project_rules_instructions()
        if proj_rules_section:
            full_sys += f"\n\n{proj_rules_section}"

        if self.config_mgr.config.project_map_enabled:
            repo_map_section = repo_map.get_repo_map_instructions(".", token_budget=self.config_mgr.config.budgets.repo_map)
            if repo_map_section:
                full_sys += f"\n\n{repo_map_section}"

        sys_idx = next((i for i, m in enumerate(self.messages) if m.get("role") == "system"), None)
        
        if sys_idx is not None:
            self.messages[sys_idx]["content"] = full_sys
        else:
            self.messages.insert(0, {"role": "system", "content": full_sys})

    def setup_defaults(self):
        # 1. Register Base Tools
        self.tool_registry.register(CalculatorTool())
        self.tool_registry.register(MemoryTool(self.config_mgr))
        self.tool_registry.register(NoteTool())
        self.tool_registry.register(AskUserTool())
        self.todo_tool = TodoTool()
        self.tool_registry.register(self.todo_tool)
        self.tool_registry.register(WebSearchTool(self.config_mgr))
        self.tool_registry.register(WebFetchTool(self.config_mgr))
        self.tool_registry.register(ReadFileTool(self.permission_manager))
        self.tool_registry.register(WriteFileTool(self.permission_manager))
        self.tool_registry.register(EditFileTool(self.permission_manager, self.config_mgr))
        self.tool_registry.register(HashEditTool(self.permission_manager))
        self.tool_registry.register(GlobTool(self.permission_manager))
        self.tool_registry.register(GrepTool(self.permission_manager))
        self.tool_registry.register(ShellTool(self.permission_manager, self.config_mgr))
        self.tool_registry.register(BackgroundShellTool())
        self.tool_registry.register(WaitForEventTool())
        jobs.job_manager.configure(self.permission_manager, self.config_mgr)
        self.tool_registry.register(GitInitTool())
        self.tool_registry.register(GitStatusTool())
        self.tool_registry.register(GitDiffTool())
        self.tool_registry.register(GitCommitTool())
        self.tool_registry.register(GitPushTool())
        self.tool_registry.register(GitBranchTool())
        self.tool_registry.register(DelegateTaskTool(self.tool_registry, self.config_mgr))
        self.goal_tool = GoalTool(
            on_change=lambda: self.update_system_message(),
            on_display=lambda changed: self.goal_tool.show(console, cleared=changed)
        )
        self.tool_registry.register(self.goal_tool)
        self.tool_registry.register(AdvisorTool(self.config_mgr))
        self.tool_registry.register(ExploreTool(self.tool_registry, self.config_mgr))
        self.tool_registry.register(SynthesizeTool(self.tool_registry))
        self.tool_registry.register(ConsensusTool(self.config_mgr))
        self.tool_registry.register(SearchSymbolsTool(self.config_mgr))
        
        tool_synthesis.load_all_custom_tools(self.tool_registry)
        symbol_search.symbol_indexer.load_cache(".")

        # 2. Register Skills
        self.skill_registry.register(PythonCodingSkill(self.config_mgr, self.permission_manager))
        self.skill_registry.load_from_file()

        # 3. Register Commands
        register_system_commands(self)
        register_model_commands(self)
        register_agent_commands(self)
        register_session_commands(self)

    async def run_script_file(self, filepath: str):
        if not os.path.exists(filepath):
            console.print(f"[error]Script file '{filepath}' not found.[/error]")
            return

        try:
            with open(filepath, "r", encoding="utf-8") as f:
                lines = []
                for raw_line in f:
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    if stripped.startswith("//") or stripped.startswith("# "):
                        continue
                    lines.append(stripped)
        except Exception as e:
            console.print(f"[error]Failed to read script file '{filepath}': {e}[/error]")
            return

        console.print(f"[brand]{SCROLL} Executing script file:[/brand] [label]{filepath}[/label] ({len(lines)} lines)\n")

        for idx, line in enumerate(lines, 1):
            console.print(f"[info]Script [{idx}/{len(lines)}]> [/info] {line}")
            if self.cmd_registry.is_command(line):
                handled = await self.cmd_registry.dispatch(line)
                if not handled:
                    console.print("[error]Unknown command in script. Type /help for options.[/error]")
            elif line.startswith("!"):
                cmd_text = line[1:].strip()
                await self.cmd_registry.dispatch(f"/shell {cmd_text}")
            elif line.startswith("#"):
                code_text = line[1:].strip()
                await self.cmd_registry.dispatch(f"/python {code_text}")
            else:
                formatted_input, _ = context_mentions.process_prompt_context_mentions(line, ".")
                prompt_hook_result = await hooks.hook_manager.run_event("user_prompt_submit", {"prompt": formatted_input})
                if prompt_hook_result["modified_prompt"] is not None:
                    formatted_input = prompt_hook_result["modified_prompt"]
                for hook_line in prompt_hook_result["feedback"]:
                    console.print(f"[dim]{hook_line}[/dim]")
                pre_prompt_count = len(self.messages)
                self.messages.append({"role": "user", "content": formatted_input})
                self.session_logger.log_user_prompt(formatted_input)
                await self.process_inference(pre_prompt_count)

    async def run(
        self,
        script_file: Optional[str] = None,
        non_interactive: bool = False,
        log_file: Optional[str] = None,
        session_name: Optional[str] = None,
        resume_latest: bool = False
    ):
        console.print(
            f"[brand]{LIGHTNING} Mesh: A Modern, Modular and Hackable AI Harness[/brand] "
            f"([dim]v{__import__('version').__version__}[/dim])\n"
            f"Developed by [accent]Farshid Mossaiby[/accent], GitHub: https://github.com/mossaiby/Mesh\n"
        )

        session_start_result = await hooks.hook_manager.run_event("session_start", {})
        for line in session_start_result["feedback"]:
            console.print(f"[dim]{line}[/dim]")

        try:
            if log_file is not None:
                self.session_logger.enable(filepath=log_file)
                console.print(f"[success]Session Markdown logging ENABLED -> `{self.session_logger.filepath}`[/success]")

            if resume_latest:
                latest = self.session_manager.get_latest_session_name()
                if latest:
                    success, msg = self.session_manager.load_session(latest)
                    console.print(f"[{'success' if success else 'error'}]{msg}[/{'success' if success else 'error'}]")
                else:
                    console.print("[warning]No saved sessions found to resume.[/warning]")
            elif session_name:
                if os.path.exists(os.path.join("sessions", f"{session_name}.json")):
                    success, msg = self.session_manager.load_session(session_name)
                    console.print(f"[{'success' if success else 'error'}]{msg}[/{'success' if success else 'error'}]")
                else:
                    self.session_manager.active_session_name = session_name
                    console.print(f"[success]Active session set to '[accent]{session_name}[/accent]'.[/success]")

            console.print("[dim]Initializing MCP servers...[/dim]")
            await self.mcp_manager.initialize_all(self.tool_registry)
            self.update_system_message()  # adds the catalog of MCP server skills

            # Start non-blocking background symbol indexing
            symbol_search.symbol_indexer.start_background_indexing(
                ".",
                on_complete=lambda count: self.update_system_message()
            )

            if script_file:
                await self.run_script_file(script_file)
                if non_interactive:
                    console.print("\n[warning]Script execution complete in non-interactive mode. Exiting...[/warning]")
                    if self.session_manager.active_session_name:
                        self.session_manager.save_session()
                    try:
                        await jobs.job_manager.stop_all()
                        await asyncio.wait_for(self.mcp_manager.close_all(), timeout=3.0)
                    except Exception:
                        pass
                    return

            console.print("[brand]Ready.[/brand] Type [warning]/help[/warning] for commands or start chatting.\n")

            self.is_running = True
            while self.is_running:
                try:
                    item = await self._wait_for_next_action()

                    if item.kind == "resume_event":
                        await self._handle_resume_item(item.payload)
                        continue

                    user_input = item.payload
                    if not user_input:
                        continue
                    if user_input.lower() in ["exit", "quit", "/exit"]:
                        await self.cmd_registry.dispatch("/exit")
                        if not self.is_running:
                            break
                        continue

                    if user_input.startswith("!"):
                        cmd_text = user_input[1:].strip()
                        await self._run_command(f"/shell {cmd_text}")
                        continue

                    if user_input.startswith("#"):
                        code_text = user_input[1:].strip()
                        await self._run_command(f"/python {code_text}")
                        continue

                    if self.cmd_registry.is_command(user_input):
                        handled = await self._run_command(user_input)
                        if not self.is_running:
                            break
                        if not handled:
                            console.print("[error]Unknown command. Type /help for options.[/error]")
                        continue

                    await self._submit_user_message(user_input)

                except (KeyboardInterrupt, EOFError):
                    console.print("\n[warning]Exiting...[/warning]")
                    await self._shutdown()
                    self.is_running = False
                    break
        finally:
            # Also reached when the main task is cancelled (e.g. a real
            # SIGINT during startup) without passing through the except
            # above. MCP subprocesses must be reaped while the loop is still
            # alive, or their transports are finalized after asyncio.run()
            # closes it ("RuntimeError: Event loop is closed").
            await self._shutdown()
            self.event_registry.shutdown()
            session_end_result = await hooks.hook_manager.run_event("session_end", {})
            for line in session_end_result["feedback"]:
                console.print(f"[dim]{line}[/dim]")

    async def _wait_for_next_action(self):
        """Blocks until either the user finishes typing something, or an
        item becomes available on the turn queue (most importantly, a
        resume event an MCP server/tool was waiting on firing while Mesh
        sat idle at the prompt) - whichever happens first. See
        turn_queue.py for why both go through one queue."""
        from turn_queue import QueueItem

        if not self.turn_queue.empty():
            return await self.turn_queue.get()

        async def _read_input():
            # A KeyboardInterrupt raised inside a Task escapes the event loop
            # outright instead of reaching the awaiting coroutine (asyncio
            # special-cases it), which skips Mesh's shutdown path entirely.
            # Hand it back as a value and re-raise it below, in the caller's
            # own frame, where run()'s except clause can catch it.
            try:
                return await get_ui().read_prompt(self), None
            except (KeyboardInterrupt, EOFError) as e:
                return None, type(e)

        input_task = asyncio.create_task(_read_input())
        queue_task = asyncio.create_task(self.turn_queue.get())
        try:
            done, _ = await asyncio.wait({input_task, queue_task}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            input_task.cancel()
            queue_task.cancel()
            raise

        if queue_task in done:
            # A resume event won the race - cancel the now-stale prompt
            # rather than leave it dangling; the prompt simply redraws on
            # the next loop iteration.
            input_task.cancel()
            try:
                await input_task
            except (asyncio.CancelledError, KeyboardInterrupt, EOFError, Exception):
                pass
            return queue_task.result()

        queue_task.cancel()
        try:
            await queue_task
        except asyncio.CancelledError:
            pass
        user_input, interrupt = input_task.result()
        if interrupt is not None:
            raise interrupt()  # KeyboardInterrupt/EOFError -> run()'s exit path
        return QueueItem(kind="user_input", payload=user_input)

    async def _shutdown(self) -> None:
        """Saves the active session and stops background jobs and MCP
        servers. Idempotent: reached from both the Ctrl+C/EOF handler and
        run()'s finally."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        if self.session_manager.active_session_name:
            try:
                self.session_manager.save_session()
            except Exception:
                pass
        try:
            await jobs.job_manager.stop_all()
        except (Exception, asyncio.CancelledError):
            pass
        try:
            await asyncio.wait_for(self.mcp_manager.close_all(), timeout=5.0)
        except (Exception, asyncio.CancelledError):
            pass

    async def _submit_user_message(self, user_input: str) -> None:
        formatted_input, _ = context_mentions.process_prompt_context_mentions(user_input, ".")

        prompt_hook_result = await hooks.hook_manager.run_event("user_prompt_submit", {"prompt": formatted_input})
        if prompt_hook_result["modified_prompt"] is not None:
            formatted_input = prompt_hook_result["modified_prompt"]
        for line in prompt_hook_result["feedback"]:
            console.print(f"[dim]{line}[/dim]")

        pre_prompt_count = len(self.messages)
        self.messages.append({"role": "user", "content": formatted_input})
        self.session_logger.log_user_prompt(formatted_input)
        await self._run_turn(pre_prompt_count)

    async def _handle_resume_item(self, payload: dict) -> None:
        """A pending tool call's event just fired - inject a message
        describing what happened and resume inference automatically. The
        user never has to say "continue"."""
        event_id = payload.get("event_id", "")
        note = payload.get("note", "")
        message = f"[Event '{event_id}' fired] {note}".strip()
        console.print(f"[success]{LIGHTNING} Resuming:[/success] {message}")

        pre_prompt_count = len(self.messages)
        self.messages.append({"role": "user", "content": message})
        self.session_logger.log_user_prompt(message)
        await self._run_turn(pre_prompt_count)

    async def _run_turn(self, pre_prompt_count: int) -> None:
        """Runs process_inference as a cancellable task, so Ctrl+C during
        an active turn interrupts just that turn and returns control to
        the queue, rather than quitting Mesh entirely (see turn_queue.py's
        docstring for what is and isn't covered)."""
        await self._run_interruptible(self.process_inference(pre_prompt_count), "Turn")

    async def _run_command(self, text: str) -> bool:
        """Dispatches a slash command so that it can be interrupted like a turn.
        Returns False if there is no such command."""
        return await self._run_interruptible(self.cmd_registry.dispatch(text), "Command") is not False

    async def _run_interruptible(self, coro, what: str):
        self._current_turn_task = asyncio.create_task(coro)
        try:
            return await self._current_turn_task
        except asyncio.CancelledError:
            console.print(f"\n[warning]{what} interrupted.[/warning]")
        except KeyboardInterrupt:
            self._current_turn_task.cancel()
            console.print(f"\n[warning]{what} interrupted.[/warning]")
        finally:
            self._current_turn_task = None

    def interrupt(self) -> None:
        """Stops the turn or command that is running, if any. Mesh keeps going."""
        if self._current_turn_task is not None:
            self._current_turn_task.cancel()

    async def process_inference(self, pre_prompt_count: Optional[int] = None):
        """Delegates turn inference and multi-step tool execution loop to InferenceCoordinator."""
        await self.inference_coordinator.process_inference(pre_prompt_count)
