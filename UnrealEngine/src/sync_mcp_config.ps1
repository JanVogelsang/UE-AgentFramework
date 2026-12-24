param(
    [string]$PluginDir = (Split-Path -Parent $PSScriptRoot)
)

$ErrorActionPreference = "Stop"

try {
    # 1. Remove deprecated discovered_tools_cache.json if present
    $CacheFile = Join-Path $PluginDir "profiles\discovered_tools_cache.json"
    if (Test-Path -LiteralPath $CacheFile) {
        Remove-Item -LiteralPath $CacheFile -Force -ErrorAction SilentlyContinue
    }

    # 2. Idempotently ensure Antigravity eager tool defaults in local mcp_config.json
    $McpConfigPath = Join-Path $PluginDir "mcp_config.json"
    if (-not (Test-Path -LiteralPath $McpConfigPath)) {
        exit 0
    }

    $Raw = Get-Content -LiteralPath $McpConfigPath -Raw -Encoding UTF8
    $Cfg = $Raw | ConvertFrom-Json
    if (-not $Cfg -or -not $Cfg.mcpServers) {
        exit 0
    }

    $DesiredTools = @{
        "unrealengine" = [ordered]@{
            "call_tool"      = [ordered]@{ "eager" = $true }
            "list_toolsets"  = [ordered]@{ "eager" = $true }
            "describe_tools" = [ordered]@{ "eager" = $true }
        }
        "cpp-ast-rag"  = [ordered]@{
            "query_cpp_ast"  = [ordered]@{ "eager" = $true }
        }
    }

    $Changed = $false
    foreach ($ServerName in $DesiredTools.Keys) {
        $ServerProp = $Cfg.mcpServers.PSObject.Properties[$ServerName]
        if (-not $ServerProp -or -not $ServerProp.Value) { continue }
        $ServerObj = $ServerProp.Value

        $ToolsProp = $ServerObj.PSObject.Properties["tools"]
        if (-not $ToolsProp -or -not $ToolsProp.Value) {
            $ServerObj | Add-Member -NotePropertyName "tools" -NotePropertyValue ([pscustomobject]@{}) -Force
            $ToolsObj = $ServerObj.tools
            $Changed = $true
        } else {
            $ToolsObj = $ToolsProp.Value
        }

        foreach ($ToolName in $DesiredTools[$ServerName].Keys) {
            $DesiredEntry = $DesiredTools[$ServerName][$ToolName]
            $ExistingToolProp = $ToolsObj.PSObject.Properties[$ToolName]
            if (-not $ExistingToolProp -or -not $ExistingToolProp.Value) {
                $ToolsObj | Add-Member -NotePropertyName $ToolName -NotePropertyValue ([pscustomobject]$DesiredEntry) -Force
                $Changed = $true
            } else {
                $EagerProp = $ExistingToolProp.Value.PSObject.Properties["eager"]
                if (-not $EagerProp -or $EagerProp.Value -ne $true) {
                    $ExistingToolProp.Value | Add-Member -NotePropertyName "eager" -NotePropertyValue $true -Force
                    $Changed = $true
                }
            }
        }
    }

    if ($Changed) {
        $JsonOut = $Cfg | ConvertTo-Json -Depth 10
        $Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($McpConfigPath, $JsonOut + "`n", $Utf8NoBom)
    }
} catch {
    [Console]::Error.WriteLine("sync_mcp_config.ps1 warning: $_")
    exit 0
}
