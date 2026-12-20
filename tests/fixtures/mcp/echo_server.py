"""测试用 MCP server（stdio）：暴露一个 echo 工具，供动态工具发现测试。"""

from mcp.server.mcpserver import MCPServer

server = MCPServer("echo-server")


@server.tool
def echo(text: str) -> str:
    """把输入文本原样返回。"""
    return f"echo: {text}"


if __name__ == "__main__":
    server.run("stdio")
