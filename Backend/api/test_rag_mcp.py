import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp_client import MCPHub, parse_tool_calls
from rag import KnowledgeBase, chunk_text, format_context, tokenize

FAKE_SERVER = textwrap.dedent(
    """
    import json, sys
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        method = msg["method"]
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fake", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "somar", "description": "Soma a e b",
                      "inputSchema": {"type": "object", "properties": {
                          "a": {"type": "number"}, "b": {"type": "number"}}}}]}
        elif method == "tools/call":
            args = msg["params"]["arguments"]
            result = {"content": [{"type": "text", "text": str(args["a"] + args["b"])}]}
        else:
            print(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                              "error": {"code": -32601, "message": "nope"}}), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}), flush=True)
    """
)


class RagTests(unittest.TestCase):
    def test_tokenize_folds_accents_and_drops_stopwords(self):
        self.assertEqual(tokenize("A senha do Wi-Fi é Café123"), ["senha", "wi", "fi", "cafe123"])

    def test_chunk_text_splits_long_paragraph(self):
        chunks = chunk_text("x" * 2000, max_chars=800, overlap=100)
        self.assertTrue(all(len(c) <= 800 for c in chunks))
        self.assertGreaterEqual(len(chunks), 3)

    def test_search_ranks_relevant_note_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "casa.md").write_text("A senha do Wi-Fi de casa é jarvis2026.")
            (root / "carro.txt").write_text("O carro faz revisão em março na oficina.")
            kb = KnowledgeBase(root)

            hits = kb.search("qual a senha do wifi?")

            self.assertEqual(hits[0]["source"], "casa.md")
            self.assertIn("casa.md", format_context(hits))

    def test_index_refreshes_when_file_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kb = KnowledgeBase(root)
            self.assertEqual(kb.search("dentista"), [])
            (root / "agenda.md").write_text("Dentista na terça às 15h.")
            self.assertEqual(kb.search("dentista")[0]["source"], "agenda.md")

    def test_no_hits_gives_empty_context(self):
        self.assertEqual(format_context([]), "")


class ParseToolCallTests(unittest.TestCase):
    def test_qwen35_xml_format(self):
        text = (
            "Vou somar.\n<tool_call>\n<function=calc__somar>\n<parameter=a>\n2\n</parameter>\n"
            "<parameter=b>\n3\n</parameter>\n</function>\n</tool_call>"
        )
        spoken, calls = parse_tool_calls(text)
        self.assertEqual(spoken, "Vou somar.")
        self.assertEqual(calls, [{"name": "calc__somar", "arguments": {"a": 2, "b": 3}}])

    def test_qwen3_json_format(self):
        _, calls = parse_tool_calls('<tool_call>{"name": "x__y", "arguments": {"q": "oi"}}</tool_call>')
        self.assertEqual(calls, [{"name": "x__y", "arguments": {"q": "oi"}}])

    def test_plain_text_has_no_calls(self):
        self.assertEqual(parse_tool_calls("Bom dia."), ("Bom dia.", []))


class MCPHubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "fake.py").write_text(FAKE_SERVER)
        config = {"mcpServers": {"calc": {"command": sys.executable, "args": [str(root / "fake.py")]}}}
        (root / "mcp.json").write_text(json.dumps(config))
        self.hub = MCPHub(root / "mcp.json")
        self.hub.start()

    def tearDown(self):
        self.hub.stop()
        self.tmp.cleanup()

    def test_lists_and_calls_tools(self):
        names = [t["function"]["name"] for t in self.hub.tool_schemas()]
        self.assertEqual(names, ["calc__somar"])
        self.assertEqual(self.hub.call("calc__somar", {"a": 2, "b": 40}), "42")

    def test_unknown_tool_returns_error_text(self):
        self.assertTrue(self.hub.call("nada__x", {}).startswith("ERRO"))

    def test_chat_loop_runs_tool_and_answers(self):
        import server

        replies = iter([
            {"content": "<tool_call>\n<function=calc__somar>\n<parameter=a>\n2\n</parameter>\n"
                        "<parameter=b>\n2\n</parameter>\n</function>\n</tool_call>",
             "reasoning": "", "usage": None},
            {"content": "Dá quatro.", "reasoning": "", "usage": None},
        ])
        with patch.object(server, "MCP_HUB", self.hub), patch("server.load_llm") as load_llm:
            load_llm.return_value.generate.side_effect = lambda *a, **k: next(replies)
            result = server.chat_llm([{"role": "user", "content": "2+2?"}], None, 64, 0.0)

        self.assertEqual(result["content"], "Dá quatro.")
        self.assertEqual(result["tool_calls"][0]["result"], "4")
        second_call_messages = load_llm.return_value.generate.call_args_list[1].args[0]
        self.assertEqual(second_call_messages[-1], {"role": "tool", "name": "calc__somar", "content": "4"})


if __name__ == "__main__":
    unittest.main()
