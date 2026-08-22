<#
.SYNOPSIS
    Start the ASGS read-only product workbench or manage its autostart service.

.DESCRIPTION
    Thin wrapper over the native `asgs-workspace` CLI. It maps the flag interface
    to the equivalent subcommands and prints a readable summary of the JSON
    result (extra arguments, stdout and the exit code are passed through).

        start.ps1                      -> asgs-workspace start
        start.ps1 --background         -> asgs-workspace start
        start.ps1 --foreground         -> asgs-workspace start
                                           (ASGS has no separate interactive
                                           foreground server; the API and UI
                                           always run as detached loopback
                                           services)
        start.ps1 --install-service    -> asgs-workspace install-service
        start.ps1 --uninstall-service  -> asgs-workspace uninstall-service
        start.ps1 --status             -> asgs-workspace status
        start.ps1 --service-run ...    -> asgs-workspace service-run ...
        start.ps1 <subcommand> [args]  -> asgs-workspace <subcommand> [args]

    The repository root is the script's directory; `--project-root` defaults to
    it for start/install/uninstall/service-run unless an explicit one is given.

    The autostart service is registered with the internal `service-run` entry
    and never invokes `--foreground`.
#>
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments)]
    [string[]]$Rest
)

$root = $PSScriptRoot

function Show-AsgsResult($obj) {
    switch ($obj.status) {
        "ready" {
            Write-Output "ASGS workbench: ready"
            $i = $obj.instance
            if ($null -ne $obj.api_alive) {
                Write-Output ("  api: {0}   ui: {1}" -f $obj.api_alive, $obj.ui_alive)
            }
            Write-Output "  API: $($i.api_url)"
            Write-Output "  UI : $($i.ui_url)"
            Write-Output "  api log: $($i.api_log)"
            Write-Output "  ui log : $($i.ui_log)"
            if ($obj.service -and $obj.service.installed) {
                Write-Output "  service: installed ($($obj.service.kind))"
            }
        }
        "starting" {
            Write-Output "ASGS workbench: starting"
        }
        "stopped" {
            Write-Output "ASGS workbench: stopped"
            if ($obj.service -and $obj.service.installed) {
                Write-Output "  service: installed ($($obj.service.kind), $($obj.service.service_name))"
            }
            else {
                Write-Output "  service: not installed"
            }
        }
        "installed" {
            Write-Output "ASGS autostart service: installed"
            $s = $obj.service
            Write-Output "  kind: $($s.kind)   name: $($s.service_name)"
            Write-Output "  API: http://$($s.api_host):$($s.api_port)   UI: http://$($s.ui_host):$($s.ui_port)"
            Write-Output "  project: $($s.project_root)"
        }
        "uninstalled" {
            Write-Output "ASGS autostart service: uninstalled"
            if ($obj.service_name) { Write-Output "  removed: $($obj.service_name)" }
            if ($obj.stopped_pids) { Write-Output ("  stopped pids: {0}" -f ($obj.stopped_pids -join ", ")) }
        }
        "not_installed" {
            Write-Output "ASGS autostart service: not installed"
        }
        "error" {
            Write-Output "ASGS error: $($obj.error.message) [$($obj.error.code)]"
            if ($obj.error.details) {
                Write-Output ("  details: {0}" -f ($obj.error.details | ConvertTo-Json -Depth 4 -Compress))
            }
        }
        default {
            $obj | ConvertTo-Json -Depth 6 | Write-Output
        }
    }
}

function Invoke-Asgs([string[]]$Arguments) {
    $venvBin = Join-Path $root ".venv\Scripts\asgs-workspace.exe"
    Push-Location $root
    try {
        $output = & $venvBin @Arguments 2>&1
        $code = $LASTEXITCODE
    }
    finally {
        Pop-Location
    }
    $text = ($output -join [Environment]::NewLine).Trim()
    $obj = $null
    try {
        $obj = $text | ConvertFrom-Json
    }
    catch {
        $obj = $null
    }
    if ($code -eq 0) {
        if ($null -ne $obj) {
            Show-AsgsResult $obj
        }
        elseif ($text) {
            Write-Output $text
        }
    }
    else {
        if ($null -ne $obj -and $obj.status -eq "error") {
            [Console]::Error.WriteLine("ASGS error: $($obj.error.message) [$($obj.error.code)]")
        }
        elseif ($text) {
            [Console]::Error.WriteLine($text)
        }
    }
    exit $code
}

$mode = "--background"
# NOTE: keep this variable distinct from $Rest; PowerShell variable names are
# case-insensitive, so `$rest` would silently clobber the parameter above.
$tail = @()
if ($Rest.Count -gt 0) {
    $mode = $Rest[0]
}
if ($Rest.Count -gt 1) {
    $tail = $Rest[1..($Rest.Count - 1)]
}

function With-DefaultProjectRoot([string[]]$Command) {
    if ($tail -notcontains "--project-root") {
        return $Command + @("--project-root", $root)
    }
    return $Command
}

switch ($mode) {
    "--install-service" {
        $cmd = With-DefaultProjectRoot @("install-service")
    }
    "--uninstall-service" {
        $cmd = With-DefaultProjectRoot @("uninstall-service")
    }
    "--status" {
        $cmd = @("status")
    }
    "--service-run" {
        $cmd = With-DefaultProjectRoot @("service-run")
    }
    "--background" {
        $cmd = With-DefaultProjectRoot @("start")
    }
    "--foreground" {
        $cmd = With-DefaultProjectRoot @("start")
    }
    "--help" {
        Get-Help $MyInvocation.MyCommand.Path
        exit 0
    }
    default {
        $cmd = @($mode)
    }
}

Invoke-Asgs ($cmd + $tail)
