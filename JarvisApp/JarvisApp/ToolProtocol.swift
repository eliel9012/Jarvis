import Foundation

/// Contrato de ferramentas nativas em Swift (expansão futura). Ferramentas
/// do LLM hoje vêm de servidores MCP no backend (Config/mcp.json).
protocol ToolProtocol {
    var name: String { get }
    var description: String { get }
    func execute(input: [String: Any]) async throws -> String
}
