function Invoke-QtBootstrapPipe {
    [CmdletBinding()]
    param([ValidateRange(1, 120)][int] $TimeoutSec = 30, [ValidateSet('issue_bootstrap','issue_console_token')][string] $Operation = 'issue_bootstrap')
    $result = [pscustomobject]@{ Ok = $false; Reason = 'BOOTSTRAP_PIPE_FAILED'; Response = $null }
    $pipe = $null
    $clock = [Diagnostics.Stopwatch]::StartNew()
    try {
        $servicePid = Get-QtServiceProcessId -Name $script:QtServiceName
        if ($servicePid -le 0) { $result.Reason = 'WINAGENT_NOT_READY'; return $result }
        if (-not ('QTrade.InstallerPipeIdentity' -as [type])) {
            Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
namespace QTrade {
    public static class InstallerPipeIdentity {
        [DllImport("kernel32.dll", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        public static extern bool GetNamedPipeServerProcessId(IntPtr pipe, out uint processId);
    }
}
'@ -ErrorAction Stop
        }
        $pipe = New-Object IO.Pipes.NamedPipeClientStream('.', 'qtrade-winagent', [IO.Pipes.PipeDirection]::InOut, [IO.Pipes.PipeOptions]::Asynchronous, [Security.Principal.TokenImpersonationLevel]::Identification)
        $pipe.Connect([Math]::Max(1, $TimeoutSec * 1000 - [int]$clock.ElapsedMilliseconds))
        [uint32]$serverPid = 0
        if (-not [QTrade.InstallerPipeIdentity]::GetNamedPipeServerProcessId($pipe.SafePipeHandle.DangerousGetHandle(), [ref]$serverPid) -or $serverPid -ne $servicePid -or $serverPid -ne (Get-QtServiceProcessId -Name $script:QtServiceName)) {
            $result.Reason = 'BOOTSTRAP_PIPE_UNTRUSTED'; return $result
        }
        $request = [Text.Encoding]::UTF8.GetBytes((@{op=$Operation}|ConvertTo-Json -Compress) + "`n")
        $write = $pipe.WriteAsync($request, 0, $request.Length)
        if (-not $write.Wait([Math]::Max(0, $TimeoutSec * 1000 - [int]$clock.ElapsedMilliseconds))) { $result.Reason = 'BOOTSTRAP_PIPE_TIMEOUT'; return $result }
        $bytes = New-Object 'System.Collections.Generic.List[byte]'
        $buffer = New-Object byte[] 1024
        $complete = $false
        while (-not $complete) {
            $read = $pipe.ReadAsync($buffer, 0, $buffer.Length)
            if (-not $read.Wait([Math]::Max(0, $TimeoutSec * 1000 - [int]$clock.ElapsedMilliseconds))) { $result.Reason = 'BOOTSTRAP_PIPE_TIMEOUT'; return $result }
            $count = $read.Result
            if ($count -eq 0) { return $result }
            for ($i = 0; $i -lt $count; $i++) {
                if ($buffer[$i] -eq 10) { $complete = $true; break }
                $bytes.Add($buffer[$i])
                if ($bytes.Count -gt 16384) { $result.Reason = 'BOOTSTRAP_PIPE_INVALID'; return $result }
            }
        }
        $encoding = New-Object Text.UTF8Encoding($false, $true)
        $response = $encoding.GetString($bytes.ToArray()) | ConvertFrom-Json -ErrorAction Stop
        if ($null -eq $response -or $response -is [array] -or $response -isnot [pscustomobject]) { $result.Reason = 'BOOTSTRAP_PIPE_INVALID'; return $result }
        $result.Ok = $true; $result.Reason = ''; $result.Response = $response
        return $result
    } catch {
        # Never expose exception text, request bytes, or a response credential.
        return $result
    } finally {
        if ($null -ne $pipe) { $pipe.Dispose() }
        $clock.Stop()
    }
}

function Get-QtBootstrapTokens {
    [CmdletBinding()]
    param([ValidateRange(1, 120)][int] $TimeoutSec = 30)
    $result = [pscustomobject]@{ Ok = $false; Reason = 'BOOTSTRAP_TOKEN_INVALID'; ConsoleToken = ''; WinAgentToken = '' }
    $deadline = (Get-QtNow).AddSeconds($TimeoutSec)
    while ($true) {
        $remaining = [int][Math]::Ceiling(($deadline - (Get-QtNow)).TotalSeconds)
        if ($remaining -le 0) { return $result }
        $reply = Invoke-QtBootstrapPipe -TimeoutSec ([Math]::Min(5, $remaining))
        $retry = $false
        if (-not $reply.Ok) {
            $result.Reason = $reply.Reason
            $retry = $reply.Reason -in @('WINAGENT_NOT_READY', 'BOOTSTRAP_PIPE_FAILED', 'BOOTSTRAP_PIPE_TIMEOUT')
        } elseif (Test-QtHasProperty -Object $reply.Response -Name 'error') {
            $result.Reason = 'BOOTSTRAP_TOKEN_INVALID'
            if ([string]$reply.Response.error -in @('FORBIDDEN', 'NOT_READY', 'INVALID_ARGS')) { $result.Reason = [string]$reply.Response.error }
            $retry = $result.Reason -eq 'NOT_READY'
        } else { break }
        if (-not $retry -or (Get-QtNow) -ge $deadline) { return $result }
        Start-QtSleep -Seconds 1
    }
    $result.Reason = 'BOOTSTRAP_TOKEN_INVALID'
    foreach ($key in @('console_token', 'winagent_token')) {
        if (-not (Test-QtHasProperty -Object $reply.Response -Name $key) -or $reply.Response.$key -isnot [string] -or $reply.Response.$key -cnotmatch '^[A-Za-z0-9_-]{32,4096}$') { return $result }
    }
    $result.Ok = $true; $result.Reason = ''
    $result.ConsoleToken = $reply.Response.console_token; $result.WinAgentToken = $reply.Response.winagent_token
    return $result
}

function Set-QtAgentConsoleToken {
    [CmdletBinding()][OutputType([bool])]
    param([Parameter(Mandatory)][string] $Token, [string] $DistroName = 'qtrade', [int] $TimeoutSec = 60)
    if ($DistroName -cne 'qtrade' -or $Token -cnotmatch '^[A-Za-z0-9_-]{32,4096}$') { return $false }
    $r = Invoke-QtWsl -WslArgs @('-d', $DistroName, '--user', 'root', '--exec', '/opt/qtrade/agent/venv/bin/python', '-m', 'qtrade_agent.main', '--bootstrap-console-token-stdin') -StandardInput $Token -TimeoutSec $TimeoutSec
    return (-not $r.TimedOut -and $r.ExitCode -eq 0)
}
