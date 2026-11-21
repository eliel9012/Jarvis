"""Cliente MCP caveman: JSON-RPC 2.0 por stdio, uma linha por mensagem. Sem SDK.

Servidores ficam em Config/mcp.json no mesmo formato do Claude Desktop:

    {"mcpServers": {"nome": {"command": "...", "args": [...], "env": {...}}}}

Cada tool vira "nome__tool" para o LLM. Só stdio local: nada de HTTP/SSE.
"""

import json
import os
import queue
import re
import subprocess
import threading
from pathlib import Path

PROTOCOL_VERSION = "2025-06-18"
SEPARATOR = "__"


class MCPError(RuntimeError):
    pass


class MCPServer:
    def __init__(self, name: str, command: str, args: list[str] | None = None,
                 env: dict | None = None, cwd: str | None = None, timeout: float = 30.0):
        self.name = name
        self.command = command
        self.args = args or []
        self.env = env or {}
        self.cwd = cwd
        self.timeout = timeout
        self.tools: list[dict] = []
        self.proc: subprocess.Popen | None = None
        self._next_id = 0
        self._responses: dict[int, queue.Queue] = {}
        self._lock = threading.Lock()

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [os.path.expanduser(self.command), *self.args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, **self.env},
            cwd=self.cwd,
            text=True,
            bufsize=1,
        )
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._drain_stderr, daemon=True).start()
        self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "jarvis", "version": "0.2.0"},
        })
        self.notify("notifications/initialized")
        self.tools = self.request("tools/list", {}).get("tools", [])

    def stop(self) -> None:
        if self.proc and self.alive:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if self.proc:
            for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                try:
                    if pipe:
                        pipe.close()
                except OSError:
                    pass

    def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                print(f"[mcp:{self.name}] lixo no stdout: {line[:120]}")
                continue
            if "id" in message and ("result" in message or "error" in message):
                waiter = self._responses.get(message["id"])
                if waiter:
                    waiter.put(message)
            elif "id" in message and "method" in message:
                # Pedido do servidor (sampling, roots...). Não suportado: responde erro.
                self._send({"jsonrpc": "2.0", "id": message["id"],
                            "error": {"code": -32601, "message": "não suportado pelo Jarvis"}})

    def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        for line in self.proc.stderr:
            if line.strip():
                print(f"[mcp:{self.name}] {line.rstrip()}")

    def _send(self, payload: dict) -> None:
        if not self.alive:
            raise MCPError(f"servidor MCP '{self.name}' não está rodando")
        assert self.proc and self.proc.stdin
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def notify(self, method: str, params: dict | None = None) -> None:
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)

    def request(self, method: str, params: dict) -> dict:
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
        waiter: queue.Queue = queue.Queue(maxsize=1)
        self._responses[request_id] = waiter
        try:
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            try:
                message = waiter.get(timeout=self.timeout)
            except queue.Empty:
                raise MCPError(f"'{self.name}' não respondeu {method} em {self.timeout:.0f}s")
        finally:
            self._responses.pop(request_id, None)
        if "error" in message:
            raise MCPError(f"'{self.name}' {method}: {message['error'].get('message')}")
        return message.get("result", {})

    def call_tool(self, tool: str, arguments: dict) -> str:
        result = self.request("tools/call", {"name": tool, "arguments": arguments})
        parts = []
        for item in result.get("content", []):
            if item.get("type") == "text":
                parts.append(item.get("text", ""))
            else:
                parts.append(f"[{item.get('type')} omitido]")
        if not parts and "structuredContent" in result:
            parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
        text = "\n".join(parts).strip() or "(sem saída)"
        return f"ERRO: {text}" if result.get("isError") else text


class MCPHub:
    """Liga todos os servidores do config e expõe tools no formato do Qwen."""

    def __init__(self, config_path: Path, max_result_chars: int = 4000):
        self.config_path = config_path
        self.max_result_chars = max_result_chars
        self.servers: dict[str, MCPServer] = {}
        self.errors: dict[str, str] = {}

    def start(self) -> None:
        if not self.config_path.exists():
            return
        config = json.loads(self.config_path.read_text())
        for name, spec in config.get("mcpServers", {}).items():
            if spec.get("disabled"):
                continue
            server = MCPServer(name, spec["command"], spec.get("args"), spec.get("env"),
                               spec.get("cwd"), float(spec.get("timeout", 30)))
            try:
                server.start()
                self.servers[name] = server
                print(f"[mcp] '{name}' ligado: {len(server.tools)} tools")
            except Exception as error:
                server.stop()
                self.errors[name] = str(error)
                print(f"[mcp] '{name}' falhou: {error}")

    def stop(self) -> None:
        for server in self.servers.values():
            server.stop()

    def tool_schemas(self) -> list[dict]:
        schemas = []
        for name, server in self.servers.items():
            if not server.alive:
                continue
            for tool in server.tools:
                schemas.append({
                    "type": "function",
                    "function": {
                        "name": f"{name}{SEPARATOR}{tool['name']}",
                        "description": tool.get("description", ""),
                        "parameters": tool.get("inputSchema") or {"type": "object", "properties": {}},
                    },
                })
        return schemas

    def call(self, qualified_name: str, arguments: dict) -> str:
        server_name, _, tool = qualified_name.partition(SEPARATOR)
        server = self.servers.get(server_name)
        if not server or not tool:
            return f"ERRO: ferramenta desconhecida {qualified_name}"
        try:
            text = server.call_tool(tool, arguments)
        except MCPError as error:
            text = f"ERRO: {error}"
        if len(text) > self.max_result_chars:
            text = text[: self.max_result_chars] + "\n[...cortado]"
        return text

    def status(self) -> dict:
        return {
            "servers": {
                name: {"alive": s.alive, "tools": [t["name"] for t in s.tools]}
                for name, s in self.servers.items()
            },
            "errors": self.errors,
        }


# Formato de saída do Qwen 3.5:
# <tool_call>\n<function=nome>\n<parameter=x>\nvalor\n</parameter>\n</function>\n</tool_call>
_TOOL_CALL = re.compile(r"<tool_call>(.*?)(?:</tool_call>|$)", re.DOTALL)
_FUNCTION = re.compile(r"<function=([^>\s]+)>(.*?)(?:</function>|$)", re.DOTALL)
_PARAMETER = re.compile(r"<parameter=([^>\s]+)>\n?(.*?)\n?</parameter>", re.DOTALL)


def _coerce(value: str):
    """Valor de parâmetro chega como texto; tenta JSON (número, bool, lista)."""
    stripped = value.strip()
    try:
        return json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return value


def parse_tool_calls(text: str) -> tuple[str, list[dict]]:
    """Separa texto falado das chamadas. Aceita XML do Qwen 3.5 e JSON do Qwen 3."""
    calls: list[dict] = []
    for block in _TOOL_CALL.findall(text):
        function = _FUNCTION.search(block)
        if function:
            arguments = {k: _coerce(v) for k, v in _PARAMETER.findall(function.group(2))}
            calls.append({"name": function.group(1), "arguments": arguments})
            continue
        try:
            payload = json.loads(block.strip())
            calls.append({"name": payload["name"], "arguments": payload.get("arguments", {})})
        except (json.JSONDecodeError, KeyError, TypeError):
            continue
    spoken = _TOOL_CALL.sub("", text).strip()
    return spoken, calls
