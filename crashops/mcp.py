from __future__ import annotations

import json
import queue
import subprocess
import threading
from pathlib import Path
from typing import Any

from .util import CrashopsError, debug

PROTOCOL_VERSION = "2025-06-18"


class McpError(CrashopsError):
    pass


class StdioClient:
    def __init__(self, command: list[str], cwd: Path | None = None, timeout: int = 120):
        self.command = command
        self.cwd = cwd
        self.timeout = timeout
        self._process: subprocess.Popen[str] | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._stderr: list[str] = []
        self._next_id = 0

    def __enter__(self) -> "StdioClient":
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def start(self) -> None:
        debug(f"mcp: spawning {' '.join(self.command)}")
        try:
            self._process = subprocess.Popen(
                self.command,
                cwd=str(self.cwd) if self.cwd else None,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except FileNotFoundError as error:
            raise McpError(f"cannot start MCP server: {self.command[0]} not found") from error

        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

        self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "crashops", "version": "0.1.0"},
            },
        )
        self.notify("notifications/initialized")

    def _pump_stdout(self) -> None:
        assert self._process and self._process.stdout
        for line in self._process.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _pump_stderr(self) -> None:
        assert self._process and self._process.stderr
        for line in self._process.stderr:
            self._stderr.append(line.rstrip())
            del self._stderr[:-50]

    def _send(self, payload: dict[str, Any]) -> None:
        if not self._process or not self._process.stdin:
            raise McpError("MCP server is not running")
        self._process.stdin.write(json.dumps(payload) + "\n")
        self._process.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})

        while True:
            try:
                line = self._lines.get(timeout=self.timeout)
            except queue.Empty:
                raise McpError(
                    f"MCP server did not answer '{method}' within {self.timeout}s. "
                    f"Last stderr: {self._tail()}"
                ) from None
            if line is None:
                raise McpError(
                    f"MCP server exited while handling '{method}'. Last stderr: {self._tail()}"
                )
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("id") != request_id:
                continue
            if "error" in message:
                error = message["error"]
                raise McpError(f"{method} failed: {error.get('message', error)}")
            return message.get("result", {})

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise McpError(f"{name}: {text_content(result) or 'tool reported an error'}")
        return result

    def list_tool_names(self) -> list[str]:
        result = self.request("tools/list", {})
        return [tool.get("name", "") for tool in result.get("tools", [])]

    def _tail(self) -> str:
        return " | ".join(self._stderr[-3:]) or "(no stderr)"

    def close(self) -> None:
        if not self._process:
            return
        process = self._process
        self._process = None
        try:
            if process.stdin:
                process.stdin.close()
            process.terminate()
            process.wait(timeout=10)
        except Exception:
            process.kill()
            try:
                process.wait(timeout=10)
            except Exception:
                pass
        finally:
            for stream in (process.stdout, process.stderr):
                if stream:
                    try:
                        stream.close()
                    except Exception:
                        pass


def text_content(result: dict[str, Any]) -> str:
    parts = [
        block.get("text", "")
        for block in result.get("content", [])
        if block.get("type") == "text"
    ]
    return "\n".join(part for part in parts if part).strip()
