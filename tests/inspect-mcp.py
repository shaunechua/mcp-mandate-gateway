import asyncio
import json

from mcp import ClientSession
from mcp.client.sse import sse_client


MCP_URL = "https://card.straitsx.ai/sandbox/sse"


async def main() -> None:
    async with sse_client(MCP_URL) as streams:
        read_stream, write_stream = streams

        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            result = await session.list_tools()

            for tool in result.tools:
                print(json.dumps(tool.model_dump(by_alias=True), indent=2))


if __name__ == "__main__":
    asyncio.run(main())



    