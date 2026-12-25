"""Live MCP stdio verification against Lazada SG through mandate-gateway serve."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from eth_account import Account
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

REPO_ROOT = Path(__file__).resolve().parents[1]


def _extract_json_payload(result: object) -> dict:
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured
    for item in getattr(result, "content", []):
        text = getattr(item, "text", None)
        if text:
            return json.loads(text)
    raise RuntimeError(f"Tool result had no JSON payload: {result!r}")


async def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    throwaway_treasury = Account.create().address
    with tempfile.TemporaryDirectory(prefix="mandate-gateway-live-") as temp_home:
        env = {
            key: value
            for key, value in os.environ.items()
            if key != "WALLET_PRIVATE_KEY"
        }
        env["MANDATE_GATEWAY_TREASURY"] = throwaway_treasury
        env["MANDATE_GATEWAY_HOME"] = temp_home
        env["MANDATE_GATEWAY_MODE"] = "mock"

        cli_bin = shutil.which("mandate-gateway")
        if cli_bin is None:
            candidate = Path(sys.executable).with_name(
                "mandate-gateway.exe" if os.name == "nt" else "mandate-gateway"
            )
            cli_bin = str(candidate)

        server_params = StdioServerParameters(
            command=cli_bin,
            args=["serve"],
            env=env,
            cwd=str(REPO_ROOT),
        )

        async with stdio_client(server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()

                tools = await session.list_tools()
                print("MCP tools:", sorted(tool.name for tool in tools.tools))

                status_res = await session.call_tool("status", arguments={})
                status_data = _extract_json_payload(status_res)
                print("Status mode:", status_data.get("mode"))
                if status_data.get("mode") != "mock":
                    print(f"FAIL: expected status mode 'mock', got {status_data}", file=sys.stderr)
                    return 1

                search_res = await session.call_tool(
                    "search",
                    arguments={"query": "roasted chestnuts", "limit": 5},
                )
                search_data = _extract_json_payload(search_res)
                results = search_data.get("results", [])
                print(f"Search status: {search_data.get('status')} ({len(results)} results)")
                required_fields = (
                    "rating",
                    "review_count",
                    "sold_count",
                    "ships_from",
                    "in_stock",
                    "original_price_sgd",
                    "discount_pct",
                    "brand",
                    "store_badge",
                    "has_variants",
                )
                for item in results[:3]:
                    print(
                        f"  - {item['product_ref']} | S${item['price_sgd']}"
                        f" (orig={item.get('original_price_sgd')}, disc={item.get('discount_pct')}%)"
                        f" | badge={item.get('store_badge')} | brand={item.get('brand')}"
                        f" | rating={item.get('rating')} ({item.get('review_count')} rev,"
                        f" {item.get('sold_count')} sold) | from={item.get('ships_from')}"
                        f" | stock={item.get('in_stock')} | variants={item.get('has_variants')}"
                        f" | {item['title'][:50]}"
                    )

                if search_data.get("status") != "ok" or not results:
                    print("FAIL: search returned no Lazada products", file=sys.stderr)
                    return 1
                missing = [field for field in required_fields if field not in results[0]]
                if missing:
                    print(f"FAIL: search result missing fields: {missing}", file=sys.stderr)
                    return 1

                first_ref = results[0]["product_ref"]
                add_res = await session.call_tool(
                    "add_to_cart",
                    arguments={"product_ref": first_ref, "qty": 1},
                )
                add_data = _extract_json_payload(add_res)
                print("add_to_cart result:", json.dumps(add_data))

                if (
                    add_data.get("status") != "human_action_required"
                    or add_data.get("reason") != "login"
                ):
                    print(
                        f"FAIL: expected human_action_required/login, got {add_data}",
                        file=sys.stderr,
                    )
                    return 1

                print("PASS: live Lazada SG search and logged-out add_to_cart verified via MCP stdio.")
                return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
