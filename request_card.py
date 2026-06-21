import asyncio
import json
import os

from dotenv import load_dotenv
from mcp import ClientSession
from mcp.client.sse import sse_client


MCP_URL = "https://card.straitsx.ai/sandbox/sse"


async def main() -> None:
    load_dotenv()

    wallet_address = os.getenv("WALLET_ADDRESS")
    if not wallet_address:
        raise RuntimeError("WALLET_ADDRESS is missing from the .env file")

    async with sse_client(MCP_URL) as streams:
        async with ClientSession(*streams) as session:
            await session.initialize()

            result = await session.call_tool(
                "get_card_sandbox",
                arguments={
                    "wallet_address": wallet_address,
                    "cardholder_name": "Shaune Chua",
                    "amount_sgd": 5,
                },
            )

            for item in result.content:
                text = getattr(item, "text", None)

                if text:
                    try:
                        print(json.dumps(json.loads(text), indent=2))
                    except json.JSONDecodeError:
                        print(text)


if __name__ == "__main__":
    asyncio.run(main())