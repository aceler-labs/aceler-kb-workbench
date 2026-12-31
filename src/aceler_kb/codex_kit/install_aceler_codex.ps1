# Aceler 业务员 Codex 一键配置脚本（Windows PowerShell 5.1 & 7+ · 新编辑保护与零暂存残留版 v6）
# QA-16 加固：
#   1) 控制台强制 UTF-8 输出（避免重定向捕获中文出现 U+FFFD）
#   2) 阶段 4 文件级受管叠加更新，绝不整目录替换或删除个人自建文件/子目录
#   3) 同名受管文件发生本地修改时保留原件至 %USERPROFILE%\.codex\skills_conflicts.<tag>\
#   4) 首次回滚与 restore.ps1 均先校验候选副本 SHA-256 再原子写回；首选损坏自动切备用完好副本；全部缺失/损坏时绝不覆盖目标、保留全部备份并退出 12
#   5) created_file_cleanup 按删除动作独立重试（文件已移除判完成，仍存在则核实摘要后清理）；持久化 rollback_temp_path 所在目录直至恢复成功

param(
    [string]$Token = "",
    [string]$McpUrl = "https://kb.aceler-demo.example.com/mcp"
)

$ErrorActionPreference = "Stop"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
try { [Console]::OutputEncoding = $Utf8NoBom } catch {}
$OutputEncoding = $Utf8NoBom

if ([string]::IsNullOrWhiteSpace($McpUrl) -or -not ($McpUrl -match '^https?://')) {
    Write-Host "[ERROR] [config_error] 非法 MCP URL：$McpUrl（须以 http:// 或 https:// 开头）" -ForegroundColor Red
    exit 2
}
$McpUrl = $McpUrl.TrimEnd('/')
$BaseUrl = $McpUrl -replace '/mcp$', ''
$HealthUrl = "$BaseUrl/healthz"

if ([string]::IsNullOrWhiteSpace($Token)) {
    $Sec = Read-Host -Prompt "请输入总管理员发给你的个人 Token（输入隐藏）" -AsSecureString
    $Bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($Sec)
    try {
        $Token = [System.Runtime.InteropServices.Marshal]::PtrToStringAuto($Bstr)
    } finally {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($Bstr)
    }
}
$Token = ($Token -replace "[\r\n]", "")
if ([string]::IsNullOrWhiteSpace($Token)) {
    Write-Host "[ERROR] [auth_missing] 未输入 Token，已中止（未修改任何本地配置）。" -ForegroundColor Red
    exit 1
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$KitAgentsFile = Join-Path $ScriptDir "AGENTS.md"
$SkillsList = @("aceler-email", "aceler-doc-maker", "aceler-quote-check", "aceler-linkedin")

# 阶段 1：前置完整性校验（零写入）
if (-not (Test-Path -LiteralPath $KitAgentsFile -PathType Leaf)) {
    Write-Host "[ERROR] [package_corrupt] 缺少 $KitAgentsFile，已中止。" -ForegroundColor Red
    exit 3
}
foreach ($Skill in $SkillsList) {
    $SkillMd = Join-Path (Join-Path (Join-Path $ScriptDir "skills") $Skill) "SKILL.md"
    if (-not (Test-Path -LiteralPath $SkillMd -PathType Leaf)) {
        Write-Host "[ERROR] [package_corrupt] 缺少 Skill：$Skill\SKILL.md，已中止。" -ForegroundColor Red
        exit 3
    }
}

# 阶段 2：先探活与真实 MCP 握手（任何失败立即非零退出，不写入本地文件）
try {
    $HealthResp = Invoke-WebRequest -Uri $HealthUrl -TimeoutSec 10 -UseBasicParsing
    if ($HealthResp.StatusCode -ne 200) {
        Write-Host "[ERROR] [healthz] $HealthUrl 返回 HTTP $($HealthResp.StatusCode)。未修改任何本地配置。" -ForegroundColor Red
        exit 4
    }
    Write-Host "[OK] [1/4] 服务器健康探活通过：$HealthUrl" -ForegroundColor Green
} catch {
    Write-Host "[ERROR] [network] 无法连接到 $HealthUrl。请检查网络或代理；未修改任何本地配置。" -ForegroundColor Red
    exit 4
}

function Parse-JsonRpcPayload([string]$RawText) {
    $Trim = $RawText.Trim()
    if ($Trim.StartsWith("{")) {
        return ($Trim | ConvertFrom-Json)
    }
    foreach ($Line in ($Trim -split "\r?\n")) {
        if ($Line.StartsWith("data:")) {
            $Cand = $Line.Substring(5).Trim()
            if ($Cand.StartsWith("{")) {
                return ($Cand | ConvertFrom-Json)
            }
        }
    }
    return $null
}

$CommonHeaders = @{
    "Authorization" = "Bearer $Token"
    "Accept" = "application/json, text/event-stream"
}
try {
    $InitBody = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"aceler-kit-check","version":"3.0"}}}'
    $InitResp = Invoke-WebRequest -Uri $McpUrl -Method Post -Headers $CommonHeaders -ContentType "application/json" -Body $InitBody -TimeoutSec 12 -UseBasicParsing
    $InitJson = Parse-JsonRpcPayload $InitResp.Content
    if ($null -eq $InitJson -or $null -ne $InitJson.error -or $null -eq $InitJson.result) {
        Write-Host "[ERROR] [jsonrpc_error] MCP initialize 响应异常或包含错误。未修改任何本地配置。" -ForegroundColor Red
        exit 8
    }
    $Sid = $InitResp.Headers["Mcp-Session-Id"]
    if ($Sid) { $CommonHeaders["Mcp-Session-Id"] = [string]$Sid }

    $ToolsBody = '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'
    $ToolsResp = Invoke-WebRequest -Uri $McpUrl -Method Post -Headers $CommonHeaders -ContentType "application/json" -Body $ToolsBody -TimeoutSec 12 -UseBasicParsing
    $ToolsJson = Parse-JsonRpcPayload $ToolsResp.Content
    if ($null -eq $ToolsJson -or $null -ne $ToolsJson.error -or -not $ToolsJson.result.tools -or $ToolsJson.result.tools.Count -eq 0) {
        Write-Host "[ERROR] [tools_list] MCP tools/list 返回空清单或错误。未修改任何本地配置。" -ForegroundColor Red
        exit 9
    }
    Write-Host "[OK] [2/4] 鉴权、MCP initialize 与 tools/list 校验通过（检测到 $($ToolsJson.result.tools.Count) 个工具）" -ForegroundColor Green
} catch {
    $Status = if ($_.Exception.Response) { [int]$_.Exception.Response.StatusCode } else { 0 }
    if ($Status -eq 401 -or $Status -eq 403) {
        Write-Host "[ERROR] [auth_$Status] Token 无效、已过期或无权限（HTTP $Status）。未修改任何本地配置。" -ForegroundColor Red
        exit 6
    }
    Write-Host "[ERROR] [mcp_handshake] MCP 握手失败（HTTP $Status）：$($_.Exception.Message)。未修改任何本地配置。" -ForegroundColor Red
    exit 7
}

# 阶段 3 & 4：全事务化配置合并 + 文件级 Skill 叠加更新（预校验恢复 + 自动故障转移 + 清理重试）
function Escape-TomlString([string]$Val) {
    return '"' + $Val.Replace('\', '\\').Replace('"', '\"').Replace("`r", '\r').Replace("`n", '\n') + '"'
}

function Get-BytesSha256([byte[]]$Bytes) {
    $Sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $Hash = $Sha.ComputeHash($Bytes)
        return ([System.BitConverter]::ToString($Hash).Replace("-", "").ToLower())
    } finally {
        $Sha.Dispose()
    }
}

$CodexDir = Join-Path $env:USERPROFILE ".codex"
$SkillsDir = Join-Path $CodexDir "skills"
$ConfigFile = Join-Path $CodexDir "config.toml"
$AgentsFile = Join-Path $CodexDir "AGENTS.md"
$Rand = [guid]::NewGuid().ToString("N").Substring(0, 8)
$BackupTag = "$(Get-Date -Format 'yyyyMMdd_HHmmss')_${PID}_${Rand}"
$ConflictRoot = Join-Path $CodexDir "skills_conflicts.$BackupTag"
$RollbackRoot = Join-Path ([System.IO.Path]::GetTempPath()) "aceler_kit_rb_$BackupTag"

$CreatedDirs = New-Object System.Collections.Generic.List[string]
$CreatedFiles = New-Object System.Collections.Generic.List[object]
$OverwrittenFiles = New-Object System.Collections.Generic.List[object]
$TempFiles = New-Object System.Collections.Generic.List[string]
$ConflictSaved = New-Object System.Collections.Generic.List[string]
$ConflictRootCreated = $false
$InterleavedSkillEdited = $false

$FaultInject = ([string]$env:ACELER_QA_FAULT_INJECT).Trim().ToLower()
$KeepRollbackRoot = $false

$CfgExisted = Test-Path -LiteralPath $ConfigFile -PathType Leaf
$AgentsExisted = Test-Path -LiteralPath $AgentsFile -PathType Leaf
$CfgBak = $null
$CfgOldSha = ""
$CfgNewSha = ""
$AgentsBak = $null
$AgentsOldSha = ""
$AgentsNewSha = ""
$CfgWritten = $false
$AgentsWritten = $false

function Ensure-DirTracked([string]$DirPath) {
    if (Test-Path -LiteralPath $DirPath) {
        if (-not (Test-Path -LiteralPath $DirPath -PathType Container)) {
            throw "目标路径不是目录（被同名文件占用）：$DirPath"
        }
        return
    }
    $Missing = New-Object System.Collections.Generic.List[string]
    $Cur = $DirPath
    while (-not [string]::IsNullOrEmpty($Cur) -and -not (Test-Path -LiteralPath $Cur)) {
        [void]$Missing.Add($Cur)
        $Parent = Split-Path -Parent $Cur
        if ($Parent -eq $Cur) { break }
        $Cur = $Parent
    }
    if (-not [string]::IsNullOrEmpty($Cur) -and (Test-Path -LiteralPath $Cur) -and -not (Test-Path -LiteralPath $Cur -PathType Container)) {
        throw "父路径不是目录（被同名文件占用）：$Cur"
    }
    [void](New-Item -ItemType Directory -Force -Path $DirPath)
    for ($i = $Missing.Count - 1; $i -ge 0; $i--) {
        [void]$CreatedDirs.Add($Missing[$i])
    }
}

function Write-BytesAtomic([string]$TargetPath, [byte[]]$Data, [string]$ReplaceFaultTag = "") {
    if (Test-Path -LiteralPath $TargetPath -PathType Container) {
        throw "目标文件路径被目录占用：$TargetPath"
    }
    $ParentDir = Split-Path -Parent $TargetPath
    $Leaf = Split-Path -Leaf $TargetPath
    $TmpPath = Join-Path $ParentDir ".$Leaf.tmp.$PID"
    [void]$TempFiles.Add($TmpPath)
    try {
        [System.IO.File]::WriteAllBytes($TmpPath, $Data)
        if (-not [string]::IsNullOrEmpty($ReplaceFaultTag) -and $FaultInject -eq $ReplaceFaultTag) {
            throw "QA 故障注入：模拟原子替换失败 ($ReplaceFaultTag)"
        }
        Move-Item -LiteralPath $TmpPath -Destination $TargetPath -Force -ErrorAction Stop
    } catch {
        try {
            if (Test-Path -LiteralPath $TmpPath -PathType Leaf) {
                Remove-Item -LiteralPath $TmpPath -Force -ErrorAction SilentlyContinue
            }
        } catch {}
        throw
    } finally {
        [void]$TempFiles.Remove($TmpPath)
    }
}

function Get-RelativeSubPath([string]$BasePath, [string]$FullPath) {
    $BaseNorm = $BasePath.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
    if ($FullPath.StartsWith($BaseNorm, [System.StringComparison]::OrdinalIgnoreCase)) {
        return $FullPath.Substring($BaseNorm.Length)
    }
    return (Split-Path -Leaf $FullPath)
}

function Get-FileSha256Safe([string]$FilePath) {
    if ([string]::IsNullOrEmpty($FilePath) -or -not (Test-Path -LiteralPath $FilePath -PathType Leaf)) { return "" }
    return (Get-BytesSha256 ([System.IO.File]::ReadAllBytes($FilePath)))
}

function Get-UniqueNonEmptyPaths([string[]]$Paths) {
    $Seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $Out = New-Object System.Collections.Generic.List[string]
    foreach ($P in $Paths) {
        if (-not [string]::IsNullOrEmpty($P) -and $Seen.Add($P)) {
            [void]$Out.Add($P)
        }
    }
    return $Out.ToArray()
}

function Test-IsReparsePoint([string]$PathToCheck) {
    if (-not (Test-Path -LiteralPath $PathToCheck)) { return $false }
    try {
        $ItInfo = Get-Item -LiteralPath $PathToCheck -Force -ErrorAction Stop
        return (($ItInfo.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
    } catch {
        return $false
    }
}

function Restore-FromVerifiedCandidates([string]$TargetPath, [string]$ExpectedSha, [string]$WrittenSha, [string[]]$Candidates, [string]$FaultTag, [string]$ReplaceFaultTag = "") {
    if (-not [string]::IsNullOrEmpty($FaultTag) -and $FaultInject -eq $FaultTag) {
        throw "QA 故障注入：模拟回滚复制失败 ($FaultTag)"
    }
    if (Test-Path -LiteralPath $TargetPath -PathType Container) {
        throw "回滚目标被目录占用：$TargetPath"
    }
    if (Test-IsReparsePoint $TargetPath) {
        throw "[CONFLICT] [target_is_symlink] 回滚目标已变为链接/重解析点，拒绝覆盖：$TargetPath"
    }
    if (-not (Test-Path -LiteralPath $TargetPath -PathType Leaf)) {
        throw "[CONFLICT] [target_missing_after_install] 恢复目标已不存在（原为已存在文件），未静默写回：$TargetPath"
    }
    $CurSha = Get-FileSha256Safe $TargetPath
    if (-not [string]::IsNullOrEmpty($ExpectedSha) -and $CurSha -eq $ExpectedSha) {
        return "already_original"
    }
    if (-not [string]::IsNullOrEmpty($WrittenSha) -and $CurSha -ne $WrittenSha) {
        throw "[CONFLICT] [target_modified_after_install] 目标文件在安装写入后已被修改（current=$($CurSha.Substring(0,[math]::Min(12,$CurSha.Length))) != written=$($WrittenSha.Substring(0,[math]::Min(12,$WrittenSha.Length)))），已保留新编辑、旧备份与恢复清单：$TargetPath"
    }
    $Reasons = New-Object System.Collections.Generic.List[string]
    $ChosenSrc = ""
    [byte[]]$ChosenBytes = $null
    foreach ($Cand in (Get-UniqueNonEmptyPaths $Candidates)) {
        if (-not (Test-Path -LiteralPath $Cand -PathType Leaf)) {
            [void]$Reasons.Add("${Cand}: missing")
            continue
        }
        try {
            $Bytes = [System.IO.File]::ReadAllBytes($Cand)
        } catch {
            [void]$Reasons.Add("${Cand}: unreadable ($($_.Exception.Message))")
            continue
        }
        $CandSha = Get-BytesSha256 $Bytes
        if (-not [string]::IsNullOrEmpty($ExpectedSha) -and $CandSha -ne $ExpectedSha) {
            [void]$Reasons.Add("${Cand}: corrupt ($($CandSha.Substring(0,12)) != $($ExpectedSha.Substring(0,12)))")
            continue
        }
        $ChosenSrc = $Cand
        $ChosenBytes = $Bytes
        break
    }
    if ([string]::IsNullOrEmpty($ChosenSrc) -or $null -eq $ChosenBytes) {
        $Detail = if ($Reasons.Count -gt 0) { $Reasons.ToArray() -join "; " } else { "no candidates" }
        throw "无通过 SHA-256 校验的可用备份源（未覆盖当前目标）：$Detail"
    }
    Write-BytesAtomic $TargetPath $ChosenBytes $ReplaceFaultTag
    $AfterSha = Get-FileSha256Safe $TargetPath
    if (-not [string]::IsNullOrEmpty($ExpectedSha) -and $AfterSha -ne $ExpectedSha) {
        throw "回滚写入后 SHA-256 不一致：$AfterSha != $ExpectedSha"
    }
    return $ChosenSrc
}

function Remove-CreatedFileSafe([string]$TargetPath, [string]$WrittenSha, [string]$FaultTag = "") {
    if (-not [string]::IsNullOrEmpty($FaultTag) -and $FaultInject -eq $FaultTag) {
        throw "QA 故障注入：模拟新建文件清理失败 ($FaultTag)"
    }
    if (-not (Test-Path -LiteralPath $TargetPath)) { return }
    if (Test-Path -LiteralPath $TargetPath -PathType Container) {
        throw "清理目标为目录，拒绝删除：$TargetPath"
    }
    if (Test-IsReparsePoint $TargetPath) {
        throw "[CONFLICT] [target_is_symlink] 新建文件已变为链接/重解析点，拒绝删除：$TargetPath"
    }
    if (-not [string]::IsNullOrEmpty($WrittenSha)) {
        $CurSha = Get-FileSha256Safe $TargetPath
        if ($CurSha -ne $WrittenSha) {
            throw "[CONFLICT] [target_modified_after_creation] 新建文件在写入后已被修改（current=$($CurSha.Substring(0,[math]::Min(12,$CurSha.Length))) != written=$($WrittenSha.Substring(0,[math]::Min(12,$WrittenSha.Length)))），拒绝删除并已保留新内容与恢复清单：$TargetPath"
        }
    }
    Remove-Item -LiteralPath $TargetPath -Force -ErrorAction Stop
    if (Test-Path -LiteralPath $TargetPath) {
        throw "新建文件删除后仍存在：$TargetPath"
    }
}

function Persist-RecoveryBundle($FailuresList, [string]$PrimaryErr) {
    $RecRoot = Join-Path $CodexDir "recovery.$BackupTag"
    $RecFilesDir = Join-Path $RecRoot "files"
    try {
        [void](New-Item -ItemType Directory -Force -Path $RecFilesDir)
    } catch {
        $RecRoot = Join-Path ([System.IO.Path]::GetTempPath()) "aceler_codex_recovery.$BackupTag"
        $RecFilesDir = Join-Path $RecRoot "files"
        [void](New-Item -ItemType Directory -Force -Path $RecFilesDir)
    }

    $ManifestItems = New-Object System.Collections.Generic.List[object]
    for ($i = 0; $i -lt $FailuresList.Count; $i++) {
        $fi = $FailuresList[$i]
        $KindStr = [string]$fi.kind
        $ActionStr = [string]$fi.action
        $IsCleanup = ($KindStr -eq "created_file_cleanup" -or $ActionStr -eq "delete_created_file")
        $OrigBak = [string]$fi.original_backup_path
        $TempBak = [string]$fi.rollback_temp_path
        $ExpSha = [string]$fi.expected_sha256
        $SafeCopyPath = ""
        $SafeCopySha = ""
        $SafeCopyErr = ""
        if (-not $IsCleanup) {
            $Reasons = New-Object System.Collections.Generic.List[string]
            foreach ($Cand in (Get-UniqueNonEmptyPaths @($OrigBak, $TempBak))) {
                if (-not (Test-Path -LiteralPath $Cand -PathType Leaf)) {
                    [void]$Reasons.Add("${Cand}: missing")
                    continue
                }
                try {
                    $Raw = [System.IO.File]::ReadAllBytes($Cand)
                    $CandSha = Get-BytesSha256 $Raw
                    if (-not [string]::IsNullOrEmpty($ExpSha) -and $CandSha -ne $ExpSha) {
                        [void]$Reasons.Add("${Cand}: corrupt ($($CandSha.Substring(0,12)) != $($ExpSha.Substring(0,12)))")
                        continue
                    }
                    $LeafName = Split-Path -Leaf ([string]$fi.target_path)
                    $DstSafe = Join-Path $RecFilesDir ("{0:D2}_{1}" -f $i, $LeafName)
                    [System.IO.File]::WriteAllBytes($DstSafe, $Raw)
                    $VerSha = Get-FileSha256Safe $DstSafe
                    if (-not [string]::IsNullOrEmpty($ExpSha) -and $VerSha -ne $ExpSha) {
                        Remove-Item -LiteralPath $DstSafe -Force -ErrorAction SilentlyContinue
                        [void]$Reasons.Add("${DstSafe}: copy_mismatch")
                        continue
                    }
                    $SafeCopyPath = $DstSafe
                    $SafeCopySha = $VerSha
                    break
                } catch {
                    [void]$Reasons.Add("${Cand}: $($_.Exception.Message)")
                }
            }
            if ([string]::IsNullOrEmpty($SafeCopyPath)) {
                $SafeCopyErr = "无通过 SHA-256 校验的完好备份源" + $(if ($Reasons.Count -gt 0) { " ($($Reasons.ToArray() -join '; '))" } else { "" })
            }
        }
        $ItemObj = New-Object System.Collections.Specialized.OrderedDictionary
        $ItemObj["kind"] = $KindStr
        $ItemObj["action"] = $ActionStr
        $ItemObj["target_path"] = [string]$fi.target_path
        $ItemObj["expected_sha256"] = $ExpSha
        $ItemObj["written_sha256"] = [string]$fi.written_sha256
        $ItemObj["current_sha256_at_failure"] = [string]$fi.current_sha256_at_failure
        $ItemObj["original_backup_path"] = $OrigBak
        $ItemObj["rollback_temp_path"] = $TempBak
        $ItemObj["safe_copy_path"] = $SafeCopyPath
        $ItemObj["safe_copy_sha256"] = $SafeCopySha
        $ItemObj["error"] = [string]$fi.error
        $ItemObj["safe_copy_error"] = $SafeCopyErr
        [void]$ManifestItems.Add($ItemObj)
    }

    $Preserved = New-Object System.Collections.Generic.List[string]
    if ($CfgBak -and (Test-Path -LiteralPath $CfgBak -PathType Leaf)) { [void]$Preserved.Add($CfgBak) }
    if ($AgentsBak -and (Test-Path -LiteralPath $AgentsBak -PathType Leaf)) { [void]$Preserved.Add($AgentsBak) }
    if ($ConflictRootCreated -and (Test-Path -LiteralPath $ConflictRoot)) { [void]$Preserved.Add($ConflictRoot) }
    if (Test-Path -LiteralPath $RollbackRoot) { [void]$Preserved.Add($RollbackRoot) }

    $CreatedManifest = New-Object System.Collections.Generic.List[object]
    foreach ($cfEntry in $CreatedFiles) {
        $Co = New-Object System.Collections.Specialized.OrderedDictionary
        $Co["path"] = [string]$cfEntry.Path
        $Co["sha256"] = [string]$cfEntry.Sha256
        $Co["written_sha256"] = [string]$cfEntry.Sha256
        [void]$CreatedManifest.Add($Co)
    }

    $ManObj = New-Object System.Collections.Specialized.OrderedDictionary
    $ManObj["schema"] = "aceler_codex_recovery_v3"
    $ManObj["backup_tag"] = $BackupTag
    $ManObj["primary_error"] = $PrimaryErr
    $ManObj["recovery_root"] = $RecRoot
    $ManObj["preserved_backups"] = $Preserved.ToArray()
    $ManObj["created_files"] = $CreatedManifest.ToArray()
    $ManObj["created_dirs"] = $CreatedDirs.ToArray()
    $ManObj["failures"] = $ManifestItems.ToArray()

    $ManifestPath = Join-Path $RecRoot "RECOVERY_MANIFEST.json"
    $ManJson = [string]($ManObj | ConvertTo-Json -Depth 8)
    [System.IO.File]::WriteAllText($ManifestPath, $ManJson, $Utf8NoBom)

    $RestorePs1 = Join-Path $RecRoot "restore.ps1"
    $RestoreBody = @'
$ErrorActionPreference = "Stop"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
try { [Console]::OutputEncoding = $Utf8NoBom } catch {}
$OutputEncoding = $Utf8NoBom

function Get-ShaBytes([byte[]]$B) {
    $Sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        return ([System.BitConverter]::ToString($Sha.ComputeHash($B)).Replace("-", "").ToLower())
    } finally {
        $Sha.Dispose()
    }
}

function Get-Sha([string]$P) {
    if ([string]::IsNullOrEmpty($P) -or -not (Test-Path -LiteralPath $P -PathType Leaf)) { return "" }
    return (Get-ShaBytes ([System.IO.File]::ReadAllBytes($P)))
}

function Test-IsReparseRestore([string]$P) {
    if (-not (Test-Path -LiteralPath $P)) { return $false }
    try {
        $Ii = Get-Item -LiteralPath $P -Force -ErrorAction Stop
        return (($Ii.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
    } catch {
        return $false
    }
}

function Write-BytesAtomicRestore([string]$TargetPath, [byte[]]$Data) {
    if (Test-Path -LiteralPath $TargetPath -PathType Container) {
        throw "恢复目标路径被目录占用：$TargetPath"
    }
    $Parent = Split-Path -Parent $TargetPath
    if (-not (Test-Path -LiteralPath $Parent)) { [void](New-Item -ItemType Directory -Force -Path $Parent) }
    $Leaf = Split-Path -Leaf $TargetPath
    $Tmp = Join-Path $Parent ".$Leaf.restore_tmp.$PID"
    $RestoreFault = ([string]$env:ACELER_QA_RESTORE_FAULT_INJECT).Trim().ToLower()
    try {
        [System.IO.File]::WriteAllBytes($Tmp, $Data)
        if ($RestoreFault -eq "restore_replace_fail") {
            throw "QA 故障注入：模拟 restore 原子替换失败 (restore_replace_fail)"
        }
        Move-Item -LiteralPath $Tmp -Destination $TargetPath -Force -ErrorAction Stop
    } catch {
        try {
            if (Test-Path -LiteralPath $Tmp -PathType Leaf) {
                Remove-Item -LiteralPath $Tmp -Force -ErrorAction SilentlyContinue
            }
        } catch {}
        throw
    }
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ManPath = Join-Path $ScriptDir "RECOVERY_MANIFEST.json"
$Data = [System.IO.File]::ReadAllText($ManPath, [System.Text.Encoding]::UTF8) | ConvertFrom-Json
$Errs = New-Object System.Collections.Generic.List[string]

foreach ($It in @($Data.failures)) {
    if ($null -eq $It) { continue }
    $Target = [string]$It.target_path
    $ExpSha = [string]$It.expected_sha256
    $WrittenSha = [string]$It.written_sha256
    $KindStr = [string]$It.kind
    $ActionStr = [string]$It.action
    if ([string]::IsNullOrEmpty($ActionStr)) {
        $ActionStr = if ($KindStr -eq "created_file_cleanup") { "delete_created_file" } else { "restore_file" }
    }

    if ($ActionStr -eq "delete_created_file" -or $KindStr -eq "created_file_cleanup") {
        $CheckSha = if (-not [string]::IsNullOrEmpty($WrittenSha)) { $WrittenSha } else { $ExpSha }
        if (-not (Test-Path -LiteralPath $Target)) { continue }
        if (Test-Path -LiteralPath $Target -PathType Container) {
            [void]$Errs.Add("清理目标为目录，拒绝删除: $Target")
            continue
        }
        if (Test-IsReparseRestore $Target) {
            [void]$Errs.Add("[CONFLICT] [target_is_symlink] 新建文件已变为链接/重解析点，拒绝删除: $Target")
            continue
        }
        try {
            if (-not [string]::IsNullOrEmpty($CheckSha)) {
                $GotDelSha = Get-Sha $Target
                if ($GotDelSha -ne $CheckSha) {
                    [void]$Errs.Add("[CONFLICT] [target_modified_after_creation] 新建文件在写入后已被修改（current=$($GotDelSha.Substring(0,[math]::Min(12,$GotDelSha.Length))) != written=$($CheckSha.Substring(0,[math]::Min(12,$CheckSha.Length)))），拒绝删除并已保留新内容与恢复清单: $Target")
                    continue
                }
            }
            Remove-Item -LiteralPath $Target -Force -ErrorAction Stop
            if (Test-Path -LiteralPath $Target) {
                [void]$Errs.Add("新建文件删除后仍存在: $Target")
            }
        } catch {
            [void]$Errs.Add("新建文件清理失败: $Target : $($_.Exception.Message)")
        }
        continue
    }

    if (Test-Path -LiteralPath $Target -PathType Container) {
        [void]$Errs.Add("恢复目标路径被目录占用（未覆盖）: $Target")
        continue
    }
    if (Test-IsReparseRestore $Target) {
        [void]$Errs.Add("[CONFLICT] [target_is_symlink] 恢复目标已变为链接/重解析点，拒绝覆盖: $Target")
        continue
    }
    if (-not (Test-Path -LiteralPath $Target -PathType Leaf)) {
        [void]$Errs.Add("[CONFLICT] [target_missing_after_install] 恢复目标已不存在（原为已存在文件），未静默写回: $Target")
        continue
    }
    $CurSha = Get-Sha $Target
    if (-not [string]::IsNullOrEmpty($ExpSha) -and $CurSha -eq $ExpSha) {
        continue
    }
    if (-not [string]::IsNullOrEmpty($WrittenSha) -and $CurSha -ne $WrittenSha) {
        [void]$Errs.Add("[CONFLICT] [target_modified_after_install] 目标文件在安装写入后已被修改（current=$($CurSha.Substring(0,[math]::Min(12,$CurSha.Length))) != written=$($WrittenSha.Substring(0,[math]::Min(12,$WrittenSha.Length)))），已保留新编辑、旧备份与恢复清单: $Target")
        continue
    }

    $Seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $Cands = New-Object System.Collections.Generic.List[string]
    foreach ($C in @([string]$It.safe_copy_path, [string]$It.original_backup_path, [string]$It.rollback_temp_path)) {
        if (-not [string]::IsNullOrEmpty($C) -and $Seen.Add($C)) { [void]$Cands.Add($C) }
    }

    $Reasons = New-Object System.Collections.Generic.List[string]
    [byte[]]$ChosenBytes = $null
    foreach ($Cand in $Cands) {
        if (-not (Test-Path -LiteralPath $Cand -PathType Leaf)) {
            [void]$Reasons.Add("${Cand}: missing")
            continue
        }
        try {
            $Raw = [System.IO.File]::ReadAllBytes($Cand)
        } catch {
            [void]$Reasons.Add("${Cand}: unreadable ($($_.Exception.Message))")
            continue
        }
        $CandSha = Get-ShaBytes $Raw
        if (-not [string]::IsNullOrEmpty($ExpSha) -and $CandSha -ne $ExpSha) {
            [void]$Reasons.Add("${Cand}: corrupt ($($CandSha.Substring(0,12)) != $($ExpSha.Substring(0,12)))")
            continue
        }
        $ChosenBytes = $Raw
        break
    }

    if ($null -eq $ChosenBytes) {
        $Detail = if ($Reasons.Count -gt 0) { $Reasons.ToArray() -join "; " } else { "none" }
        [void]$Errs.Add("无通过 SHA-256 校验的可用备份源（未覆盖当前目标）: $Target [$Detail]")
        continue
    }

    try {
        Write-BytesAtomicRestore $Target $ChosenBytes
        $GotSha = Get-Sha $Target
        if (-not [string]::IsNullOrEmpty($ExpSha) -and $GotSha -ne $ExpSha) {
            [void]$Errs.Add("恢复后摘要不一致: $Target ($GotSha != $ExpSha)")
        }
    } catch {
        [void]$Errs.Add("恢复失败: $Target : $($_.Exception.Message)")
    }
}

if ($Errs.Count -gt 0) {
    Write-Host "[ERROR] [restore_failed] 部分文件仍未恢复（或检测到人工新编辑冲突），所有备份与恢复清单继续保留：" -ForegroundColor Red
    foreach ($E in $Errs) { Write-Host "   - $E" -ForegroundColor Red }
    exit 12
}

$CfToDelete = New-Object System.Collections.Generic.List[string]
$CreatedArr = @($Data.created_files)
for ($i = $CreatedArr.Count - 1; $i -ge 0; $i--) {
    $Entry = $CreatedArr[$i]
    if ($null -eq $Entry) { continue }
    $Cf = if ($Entry -is [string]) { $Entry } else { [string]$Entry.path }
    $CfSha = if ($Entry -is [string]) { "" } elseif ($Entry.written_sha256) { [string]$Entry.written_sha256 } else { [string]$Entry.sha256 }
    if ([string]::IsNullOrEmpty($Cf) -or -not (Test-Path -LiteralPath $Cf)) { continue }
    if (Test-IsReparseRestore $Cf) {
        [void]$Errs.Add("[CONFLICT] [target_is_symlink] 新建文件已变为链接/重解析点，拒绝删除: $Cf")
        continue
    }
    if (Test-Path -LiteralPath $Cf -PathType Leaf) {
        $GotCfSha = Get-Sha $Cf
        if (-not [string]::IsNullOrEmpty($CfSha) -and $GotCfSha -ne $CfSha) {
            [void]$Errs.Add("[CONFLICT] [target_modified_after_creation] 新建文件在写入后已被修改（current=$($GotCfSha.Substring(0,[math]::Min(12,$GotCfSha.Length))) != written=$($CfSha.Substring(0,[math]::Min(12,$CfSha.Length)))），拒绝删除并已保留新内容与恢复清单: $Cf")
            continue
        }
        [void]$CfToDelete.Add($Cf)
    }
}
if ($Errs.Count -gt 0) {
    Write-Host "[ERROR] [restore_failed] 清理新建文件前检测到人工新编辑冲突，所有备份与恢复清单继续保留：" -ForegroundColor Red
    foreach ($E in $Errs) { Write-Host "   - $E" -ForegroundColor Red }
    exit 12
}
foreach ($CfDel in $CfToDelete) {
    try {
        Remove-Item -LiteralPath $CfDel -Force -ErrorAction Stop
    } catch {
        [void]$Errs.Add("新建文件清理失败: $CfDel : $($_.Exception.Message)")
    }
}
if ($Errs.Count -gt 0) {
    Write-Host "[ERROR] [restore_failed] 清理新建文件时发生错误，所有备份与恢复清单继续保留：" -ForegroundColor Red
    foreach ($E in $Errs) { Write-Host "   - $E" -ForegroundColor Red }
    exit 12
}
foreach ($Bp in @($Data.preserved_backups)) {
    $BpS = [string]$Bp
    if (-not [string]::IsNullOrEmpty($BpS) -and (Test-Path -LiteralPath $BpS)) {
        Remove-Item -LiteralPath $BpS -Recurse -Force -ErrorAction SilentlyContinue
    }
}
$DirArr = @($Data.created_dirs)
for ($i = $DirArr.Count - 1; $i -ge 0; $i--) {
    $Cd = [string]$DirArr[$i]
    if (-not [string]::IsNullOrEmpty($Cd) -and (Test-Path -LiteralPath $Cd -PathType Container)) {
        if (@(Get-ChildItem -LiteralPath $Cd -Force).Count -eq 0) {
            Remove-Item -LiteralPath $Cd -Force -ErrorAction SilentlyContinue
        }
    }
}
Write-Host "[OK] [restore_ok] 所有失败文件已恢复/清理并通过 SHA-256 校验。" -ForegroundColor Green
Remove-Item -LiteralPath $ScriptDir -Recurse -Force -ErrorAction SilentlyContinue
exit 0
'@
    $RestoreCrlf = ($RestoreBody -replace "`r`n", "`n") -replace "`n", "`r`n"
    $Utf8BomLoc = New-Object System.Text.UTF8Encoding($true)
    [System.IO.File]::WriteAllText($RestorePs1, $RestoreCrlf + "`r`n", $Utf8BomLoc)
    return @{ RecRoot = $RecRoot; ManifestPath = $ManifestPath; RestoreScript = $RestorePs1 }
}

function Invoke-Rollback([string]$PrimaryErr) {
    $RestoreFailures = New-Object System.Collections.Generic.List[object]

    foreach ($Tmp in $TempFiles) {
        try {
            if (Test-Path -LiteralPath $Tmp) { Remove-Item -LiteralPath $Tmp -Force -ErrorAction SilentlyContinue }
        } catch {}
    }

    for ($i = $OverwrittenFiles.Count - 1; $i -ge 0; $i--) {
        $Entry = $OverwrittenFiles[$i]
        $BestBak = if ($Entry.ConflictCopy -and (Test-Path -LiteralPath $Entry.ConflictCopy -PathType Leaf)) { [string]$Entry.ConflictCopy } else { [string]$Entry.RollbackCopy }
        try {
            $null = Restore-FromVerifiedCandidates ([string]$Entry.Target) ([string]$Entry.OldSha) ([string]$Entry.WrittenSha) @([string]$Entry.RollbackCopy, [string]$Entry.ConflictCopy) "rollback_skill" "rollback_skill_replace_fail"
        } catch {
            [void]$RestoreFailures.Add([PSCustomObject]@{
                kind = "managed_skill_file"
                action = "restore_file"
                target_path = [string]$Entry.Target
                expected_sha256 = [string]$Entry.OldSha
                written_sha256 = [string]$Entry.WrittenSha
                current_sha256_at_failure = (Get-FileSha256Safe ([string]$Entry.Target))
                original_backup_path = $BestBak
                rollback_temp_path = [string]$Entry.RollbackCopy
                error = $_.Exception.Message
            })
        }
    }

    $FailedTargets = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    foreach ($rf in $RestoreFailures) { [void]$FailedTargets.Add([string]$rf.target_path) }

    for ($i = $CreatedFiles.Count - 1; $i -ge 0; $i--) {
        $CfEntry = $CreatedFiles[$i]
        $Cf = [string]$CfEntry.Path
        $CfSha = [string]$CfEntry.Sha256
        if ($FailedTargets.Contains($Cf)) { continue }
        try {
            Remove-CreatedFileSafe $Cf $CfSha "rollback_cleanup"
        } catch {
            [void]$RestoreFailures.Add([PSCustomObject]@{
                kind = "created_file_cleanup"
                action = "delete_created_file"
                target_path = $Cf
                expected_sha256 = $CfSha
                written_sha256 = $CfSha
                current_sha256_at_failure = (Get-FileSha256Safe $Cf)
                original_backup_path = ""
                rollback_temp_path = ""
                error = $_.Exception.Message
            })
        }
    }

    if ($AgentsWritten) {
        if ($AgentsExisted) {
            if ($FaultInject -eq "rollback_agents_missing" -and $AgentsBak -and (Test-Path -LiteralPath $AgentsBak -PathType Leaf)) {
                Remove-Item -LiteralPath $AgentsBak -Force -ErrorAction SilentlyContinue
            } elseif ($FaultInject -eq "rollback_agents_corrupt" -and $AgentsBak -and (Test-Path -LiteralPath $AgentsBak -PathType Leaf)) {
                [System.IO.File]::WriteAllBytes($AgentsBak, [System.Text.Encoding]::UTF8.GetBytes("# CORRUPT_QA16_AGENTS`n"))
            }
            try {
                $null = Restore-FromVerifiedCandidates $AgentsFile $AgentsOldSha $AgentsNewSha @([string]$AgentsBak) "rollback_agents" "rollback_agents_replace_fail"
            } catch {
                [void]$RestoreFailures.Add([PSCustomObject]@{
                    kind = "agents_md"
                    action = "restore_file"
                    target_path = [string]$AgentsFile
                    expected_sha256 = $AgentsOldSha
                    written_sha256 = $AgentsNewSha
                    current_sha256_at_failure = (Get-FileSha256Safe $AgentsFile)
                    original_backup_path = if ($AgentsBak) { [string]$AgentsBak } else { "" }
                    rollback_temp_path = ""
                    error = $_.Exception.Message
                })
            }
        } else {
            try {
                Remove-CreatedFileSafe $AgentsFile $AgentsNewSha ""
            } catch {
                [void]$RestoreFailures.Add([PSCustomObject]@{
                    kind = "created_file_cleanup"
                    action = "delete_created_file"
                    target_path = [string]$AgentsFile
                    expected_sha256 = $AgentsNewSha
                    written_sha256 = $AgentsNewSha
                    current_sha256_at_failure = (Get-FileSha256Safe $AgentsFile)
                    original_backup_path = ""
                    rollback_temp_path = ""
                    error = $_.Exception.Message
                })
            }
        }
    }

    if ($CfgWritten) {
        if ($CfgExisted) {
            if ($FaultInject -eq "rollback_config_missing" -and $CfgBak -and (Test-Path -LiteralPath $CfgBak -PathType Leaf)) {
                Remove-Item -LiteralPath $CfgBak -Force -ErrorAction SilentlyContinue
            } elseif ($FaultInject -eq "rollback_config_corrupt" -and $CfgBak -and (Test-Path -LiteralPath $CfgBak -PathType Leaf)) {
                [System.IO.File]::WriteAllBytes($CfgBak, [System.Text.Encoding]::UTF8.GetBytes("# CORRUPT_QA16_CONFIG`n"))
            }
            try {
                $null = Restore-FromVerifiedCandidates $ConfigFile $CfgOldSha $CfgNewSha @([string]$CfgBak) "rollback_config" "rollback_config_replace_fail"
            } catch {
                [void]$RestoreFailures.Add([PSCustomObject]@{
                    kind = "config_toml"
                    action = "restore_file"
                    target_path = [string]$ConfigFile
                    expected_sha256 = $CfgOldSha
                    written_sha256 = $CfgNewSha
                    current_sha256_at_failure = (Get-FileSha256Safe $ConfigFile)
                    original_backup_path = if ($CfgBak) { [string]$CfgBak } else { "" }
                    rollback_temp_path = ""
                    error = $_.Exception.Message
                })
            }
        } else {
            try {
                Remove-CreatedFileSafe $ConfigFile $CfgNewSha ""
            } catch {
                [void]$RestoreFailures.Add([PSCustomObject]@{
                    kind = "created_file_cleanup"
                    action = "delete_created_file"
                    target_path = [string]$ConfigFile
                    expected_sha256 = $CfgNewSha
                    written_sha256 = $CfgNewSha
                    current_sha256_at_failure = (Get-FileSha256Safe $ConfigFile)
                    original_backup_path = ""
                    rollback_temp_path = ""
                    error = $_.Exception.Message
                })
            }
        }
    }

    if ($RestoreFailures.Count -gt 0) {
        $script:KeepRollbackRoot = $true
        $Bundle = Persist-RecoveryBundle $RestoreFailures $PrimaryErr
        Write-Host "[CRITICAL] [rollback_incomplete] 升级失败且回滚阶段发生二次错误（已保留全部可用备份与恢复清单，严禁静默误报或覆盖目标）！" -ForegroundColor Red
        Write-Host "   失败项数量：$($RestoreFailures.Count)" -ForegroundColor Red
        foreach ($fi in $RestoreFailures) {
            Write-Host "   - $($fi.kind): $($fi.target_path) | 错误：$($fi.error) | 备份：$($fi.original_backup_path)" -ForegroundColor Red
        }
        Write-Host "   恢复清单：$($Bundle.ManifestPath)" -ForegroundColor Yellow
        Write-Host "   排障后请执行一键重试恢复：powershell -NoProfile -ExecutionPolicy Bypass -File `"$($Bundle.RestoreScript)`"" -ForegroundColor Yellow
        return 12
    }

    if ($ConflictRootCreated -and (Test-Path -LiteralPath $ConflictRoot)) {
        try { Remove-Item -LiteralPath $ConflictRoot -Recurse -Force -ErrorAction SilentlyContinue } catch {}
    }
    if ($AgentsBak -and (Test-Path -LiteralPath $AgentsBak -PathType Leaf)) {
        try { Remove-Item -LiteralPath $AgentsBak -Force -ErrorAction SilentlyContinue } catch {}
    }
    if ($CfgBak -and (Test-Path -LiteralPath $CfgBak -PathType Leaf)) {
        try { Remove-Item -LiteralPath $CfgBak -Force -ErrorAction SilentlyContinue } catch {}
    }
    for ($i = $CreatedDirs.Count - 1; $i -ge 0; $i--) {
        $Cd = $CreatedDirs[$i]
        try {
            if ((Test-Path -LiteralPath $Cd -PathType Container) -and @(Get-ChildItem -LiteralPath $Cd -Force).Count -eq 0) {
                Remove-Item -LiteralPath $Cd -Force -ErrorAction SilentlyContinue
            }
        } catch {}
    }
    return 11
}

try {
    [void](New-Item -ItemType Directory -Force -Path $RollbackRoot)
    Ensure-DirTracked $CodexDir
    Ensure-DirTracked $SkillsDir

    if ($CfgExisted) {
        $CfgOldSha = Get-FileSha256Safe $ConfigFile
        $CfgBak = "$ConfigFile.bak.$BackupTag"
        Copy-Item -LiteralPath $ConfigFile -Destination $CfgBak -Force
    }
    if ($AgentsExisted) {
        $AgentsOldSha = Get-FileSha256Safe $AgentsFile
        $AgentsBak = "$AgentsFile.bak.$BackupTag"
        Copy-Item -LiteralPath $AgentsFile -Destination $AgentsBak -Force
    }

    $ExistingCfg = if ($CfgExisted) { [System.IO.File]::ReadAllText($ConfigFile, $Utf8NoBom) } else { "" }
    $Pattern = '(?ms)^\[mcp_servers\.aceler[-_]kb\]\s*\r?\n(.*?)(?=^\[|\z)'
    $CustomLines = New-Object System.Collections.Generic.List[string]
    foreach ($M in [regex]::Matches($ExistingCfg, $Pattern)) {
        foreach ($Line in ($M.Groups[1].Value -split "\r?\n")) {
            $St = $Line.Trim()
            if (-not $St -or $St.StartsWith("#")) { continue }
            $Key = ($St -split '=', 2)[0].Trim()
            if ($Key -ne "url" -and $Key -ne "http_headers" -and -not $CustomLines.Contains($Line)) {
                [void]$CustomLines.Add($Line)
            }
        }
    }
    $CleanedCfg = [regex]::Replace($ExistingCfg, $Pattern, "").TrimEnd()

    $EscUrl = Escape-TomlString $McpUrl
    $EscAuth = Escape-TomlString "Bearer $Token"
    $BlockLines = @("[mcp_servers.aceler-kb]", "url = $EscUrl", "http_headers = { `"Authorization`" = $EscAuth }") + $CustomLines
    $NewBlock = ($BlockLines -join "`n") + "`n"
    $UpdatedCfg = if ([string]::IsNullOrWhiteSpace($CleanedCfg)) { $NewBlock } else { "$CleanedCfg`n`n$NewBlock" }

    $CfgBytes = $Utf8NoBom.GetBytes($UpdatedCfg)
    $CfgNewSha = Get-BytesSha256 $CfgBytes
    Write-BytesAtomic $ConfigFile $CfgBytes
    $CfgWritten = $true
    if ((-not $CfgExisted) -and $FaultInject -eq "interleaved_edit_created_config") {
        $EditBytesC = $Utf8NoBom.GetBytes("`n# USER_INTERLEAVED_EDIT_CONFIG`n")
        $StreamC = [System.IO.File]::Open($ConfigFile, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write)
        try { $StreamC.Write($EditBytesC, 0, $EditBytesC.Length) } finally { $StreamC.Dispose() }
    }
    Write-Host "[OK] [3/4] 已写入 MCP 配置：$ConfigFile（唯一备份 $BackupTag）" -ForegroundColor Green

    $KitAgentsText = [System.IO.File]::ReadAllText($KitAgentsFile, $Utf8NoBom).Trim()
    $Wrapped = "<!-- ACELER-KIT-START -->`n$KitAgentsText`n<!-- ACELER-KIT-END -->`n"
    $ExistingAgents = if ($AgentsExisted) { [System.IO.File]::ReadAllText($AgentsFile, $Utf8NoBom) } else { "" }
    $AgentsPat = '(?s)<!-- ACELER-KIT-START -->.*?<!-- ACELER-KIT-END -->\r?\n?'
    $AgentsRegex = New-Object System.Text.RegularExpressions.Regex($AgentsPat)
    if ($AgentsRegex.IsMatch($ExistingAgents)) {
        $UpdatedAgents = $AgentsRegex.Replace($ExistingAgents, $Wrapped, 1)
    } else {
        $UpdatedAgents = if ([string]::IsNullOrWhiteSpace($ExistingAgents)) { $Wrapped } else { $ExistingAgents.TrimEnd() + "`n`n" + $Wrapped }
    }
    $AgentsBytes = $Utf8NoBom.GetBytes($UpdatedAgents)
    $AgentsNewSha = Get-BytesSha256 $AgentsBytes
    Write-BytesAtomic $AgentsFile $AgentsBytes
    $AgentsWritten = $true
    if ((-not $AgentsExisted) -and $FaultInject -eq "interleaved_edit_created_agents") {
        $EditBytesA = $Utf8NoBom.GetBytes("`n# USER_INTERLEAVED_EDIT_AGENTS`n")
        $StreamA = [System.IO.File]::Open($AgentsFile, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write)
        try { $StreamA.Write($EditBytesA, 0, $EditBytesA.Length) } finally { $StreamA.Dispose() }
    }

    foreach ($Skill in $SkillsList) {
        $SrcSkillDir = Join-Path (Join-Path $ScriptDir "skills") $Skill
        $DstSkillDir = Join-Path $SkillsDir $Skill
        Ensure-DirTracked $DstSkillDir

        $SrcFiles = Get-ChildItem -LiteralPath $SrcSkillDir -Recurse -File | Where-Object {
            $_.Name -ne ".DS_Store" -and
            $_.Extension -notin @(".pyc", ".pyo") -and
            $_.FullName -notmatch '[\\/]__pycache__[\\/]'
        } | Sort-Object FullName

        foreach ($Sf in $SrcFiles) {
            $RelSub = Get-RelativeSubPath $SrcSkillDir $Sf.FullName
            $DstFile = Join-Path $DstSkillDir $RelSub
            $DstParent = Split-Path -Parent $DstFile
            Ensure-DirTracked $DstParent

            if (Test-Path -LiteralPath $DstFile -PathType Container) {
                throw "受管文件路径被目录占用：$DstFile"
            }

            $NewBytes = [System.IO.File]::ReadAllBytes($Sf.FullName)
            $NewSha = Get-BytesSha256 $NewBytes
            $IsNewSkillFile = $false

            if (Test-Path -LiteralPath $DstFile -PathType Leaf) {
                $ItemInfo = Get-Item -LiteralPath $DstFile -Force
                if ($ItemInfo.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
                    throw "受管文件路径为链接/重解析点，已拒绝覆盖并回滚：$DstFile"
                }
                $OldBytes = [System.IO.File]::ReadAllBytes($DstFile)
                $OldSha = Get-BytesSha256 $OldBytes
                if ($OldSha -eq $NewSha) {
                    continue
                }
                $RbCopy = Join-Path (Join-Path (Join-Path $RollbackRoot "skills") $Skill) $RelSub
                [void](New-Item -ItemType Directory -Force -Path (Split-Path -Parent $RbCopy))
                [System.IO.File]::WriteAllBytes($RbCopy, $OldBytes)

                if (-not $ConflictRootCreated) {
                    [void](New-Item -ItemType Directory -Force -Path $ConflictRoot)
                    $ConflictRootCreated = $true
                }
                $ConfCopy = Join-Path (Join-Path $ConflictRoot $Skill) $RelSub
                [void](New-Item -ItemType Directory -Force -Path (Split-Path -Parent $ConfCopy))
                [System.IO.File]::WriteAllBytes($ConfCopy, $OldBytes)
                [void]$ConflictSaved.Add($ConfCopy)

                [void]$OverwrittenFiles.Add([PSCustomObject]@{ Target = $DstFile; RollbackCopy = $RbCopy; OldSha = $OldSha; WrittenSha = $NewSha; ConflictCopy = $ConfCopy })
            } else {
                [void]$CreatedFiles.Add([PSCustomObject]@{ Path = $DstFile; Sha256 = $NewSha })
                $IsNewSkillFile = $true
            }

            Write-BytesAtomic $DstFile $NewBytes
            if ($IsNewSkillFile -and (-not $InterleavedSkillEdited) -and $FaultInject -eq "interleaved_edit_created_skill") {
                $EditBytesS = $Utf8NoBom.GetBytes("`n# USER_INTERLEAVED_EDIT_SKILL`n")
                $StreamS = [System.IO.File]::Open($DstFile, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write)
                try { $StreamS.Write($EditBytesS, 0, $EditBytesS.Length) } finally { $StreamS.Dispose() }
                $InterleavedSkillEdited = $true
            }
        }
    }

    Write-Host "[OK] [4/4] 已安全叠加更新 $($SkillsList.Count) 个业务 Skill（保留全部个人自建文件）：$($SkillsList -join ' / ')" -ForegroundColor Green
    if ($ConflictSaved.Count -gt 0) {
        Write-Host "[INFO] 检测到 $($ConflictSaved.Count) 份已修改的受管文件，原件已备份至：$ConflictRoot" -ForegroundColor Yellow
    }
    Write-Host "[DONE] 安装与自检全部通过！请重启 Codex，首次打开请说：「连一下 aceler-kb，帮我登记我的对外名片」" -ForegroundColor Cyan
} catch {
    $PrimErr = $_.Exception.Message
    Write-Host "[ERROR] 写入/升级过程中发生异常，正在回滚至更新前状态：$PrimErr" -ForegroundColor Red
    $RbExit = Invoke-Rollback $PrimErr
    exit $RbExit
} finally {
    if ((-not $KeepRollbackRoot) -and (Test-Path -LiteralPath $RollbackRoot)) {
        Remove-Item -LiteralPath $RollbackRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
