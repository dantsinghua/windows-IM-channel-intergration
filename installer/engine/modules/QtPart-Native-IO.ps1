function New-QtProcessResult {
    [CmdletBinding()]
    param([int] $ExitCode = 0, [string] $StdOut = '', [string] $StdErr = '', [bool] $TimedOut = $false, [double] $DurationMs = 0)
    return [pscustomobject]@{
        ExitCode   = $ExitCode
        StdOut     = $StdOut
        StdErr     = $StdErr
        TimedOut   = $TimedOut
        DurationMs = $DurationMs
    }
}

function ConvertTo-QtProcessArgument {
    [CmdletBinding()][OutputType([string])]
    param([AllowNull()][AllowEmptyString()][string] $Value)
    if ($Value -and $Value -notmatch '[\s"]') { return $Value }
    # CRT argv: double backslashes before a quote and before the closing quote.
    $escaped = [regex]::Replace($Value, '(\\*)"', '$1$1\"')
    $escaped = [regex]::Replace($escaped, '(\\+)$', '$1$1')
    return '"' + $escaped + '"'
}

function ConvertFrom-QtProcessBytes {
    [CmdletBinding()][OutputType([string])]
    param([byte[]] $Bytes)
    if ($Bytes.Length -eq 0) { return '' }
    # Preserve ReadAllText's BOM detection as well as WSL's UTF-8 default.
    $stream = New-Object IO.MemoryStream(, $Bytes)
    $reader = New-Object IO.StreamReader($stream, [Text.Encoding]::UTF8, $true)
    try { return $reader.ReadToEnd() } finally { $reader.Dispose() }
}

function Invoke-QtProcess {
    # Own the process handle; drain both pipes before waiting for its exit.
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string] $FilePath,
        [string[]] $ArgumentList = @(),
        [ValidateRange(1, 2147483)][int] $TimeoutSec = 120,
        [string] $WorkingDirectory,
        [AllowEmptyString()][string] $StandardInput,
        [hashtable] $Environment = @{}
    )
    $p = New-Object Diagnostics.Process
    $so = New-Object IO.MemoryStream
    $se = New-Object IO.MemoryStream
    $started = $false
    $sw = [Diagnostics.Stopwatch]::StartNew()
    try {
        $si = $p.StartInfo
        $si.FileName = $FilePath
        $si.Arguments = (@($ArgumentList | ForEach-Object { ConvertTo-QtProcessArgument -Value $_ }) -join ' ')
        $si.UseShellExecute = $false
        $si.CreateNoWindow = $true
        $si.RedirectStandardOutput = $true
        $si.RedirectStandardError = $true
        $si.RedirectStandardInput = $PSBoundParameters.ContainsKey('StandardInput')
        if ($WorkingDirectory) { $si.WorkingDirectory = $WorkingDirectory }
        foreach ($key in $Environment.Keys) { $si.EnvironmentVariables[$key] = [string]$Environment[$key] }
        # .NET Framework derives the stdin writer encoding from Console.InputEncoding.
        # UTF8Encoding(true) emits a preamble even when bytes are written via BaseStream.
        $originalInputEncoding = [Console]::InputEncoding
        try {
            if ($si.RedirectStandardInput) { [Console]::InputEncoding = New-Object Text.UTF8Encoding($false) }
            $started = $p.Start()
        } finally {
            if ($si.RedirectStandardInput) { [Console]::InputEncoding = $originalInputEncoding }
        }
        if (-not $started) { throw 'Process did not start.' }
        $outTask = $p.StandardOutput.BaseStream.CopyToAsync($so)
        $errTask = $p.StandardError.BaseStream.CopyToAsync($se)
        $timedOut = $false
        $inputError = ''
        if ($si.RedirectStandardInput) {
            $bytes = (New-Object Text.UTF8Encoding($false)).GetBytes($StandardInput)
            $inputTask = $p.StandardInput.BaseStream.WriteAsync($bytes, 0, $bytes.Length)
            $remaining = [Math]::Max(0, $TimeoutSec * 1000 - [int]$sw.ElapsedMilliseconds)
            try { $timedOut = -not $inputTask.Wait($remaining) }
            catch { $inputError = 'Standard input was not fully consumed.' }
            if (-not $timedOut) { try { $p.StandardInput.Close() } catch { $inputError = 'Standard input was not fully consumed.' } }
        }
        if (-not $timedOut) {
            $remaining = [Math]::Max(0, $TimeoutSec * 1000 - [int]$sw.ElapsedMilliseconds)
            $timedOut = -not $p.WaitForExit($remaining)
        }
        if ($timedOut) {
            # Only terminate this owned handle, never a name or a process group.
            if (-not $p.HasExited) { $p.Kill() }
            if (-not $p.WaitForExit(5000)) { throw 'Timed-out child did not exit.' }
        }
        $exitCode = if ($timedOut) { -1 } else { $p.ExitCode }
        if ($inputError -and $exitCode -eq 0) { $exitCode = -1 }
        # A descendant may retain an inherited pipe. Do not wait indefinitely.
        foreach ($task in @($outTask, $errTask)) {
            try { [void]$task.Wait(1000) } catch { }
        }
        $p.StandardOutput.Close()
        $p.StandardError.Close()
        $out = ConvertFrom-QtProcessBytes -Bytes $so.ToArray()
        $err = ConvertFrom-QtProcessBytes -Bytes $se.ToArray()
        if ($inputError) { $err += "`n" + $inputError }
        return (New-QtProcessResult -ExitCode $exitCode -StdOut $out -StdErr $err -TimedOut $timedOut -DurationMs $sw.Elapsed.TotalMilliseconds)
    } finally {
        if ($started) {
            try {
                if (-not $p.HasExited) { $p.Kill(); [void]$p.WaitForExit(5000) }
            } catch { }
        }
        $p.Dispose()
        $so.Dispose()
        $se.Dispose()
        $sw.Stop()
    }
}

function Set-QtWslLogContext {
    [CmdletBinding()]
    param([AllowEmptyString()][string] $Path = '', [string] $Step = '')
    $script:QtWslLogPath = $Path
    $script:QtWslLogStep = $Step
}

function Get-QtProcessDiagnostic {
    [CmdletBinding()]
    param([Parameter(Mandatory)] $Result, [string] $Stage = '', [switch] $Sensitive)
    $out = Protect-QtLogText -Text ([string]$Result.StdOut)
    $err = Protect-QtLogText -Text ([string]$Result.StdErr)
    if ($Sensitive) { $out = '[redacted: sensitive stdin]'; $err = '[redacted: sensitive stdin]' }
    if ($out.Length -gt 32768) { $out = $out.Substring(0, 32768) + '[truncated]' }
    if ($err.Length -gt 32768) { $err = $err.Substring(0, 32768) + '[truncated]' }
    return [pscustomobject]@{ stage = $Stage; exit = $Result.ExitCode; timed_out = $Result.TimedOut; duration_ms = $Result.DurationMs; stdout = $out; stderr = $err }
}

function Get-QtProcessByName {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string[]] $Name)
    return @(Get-Process -Name $Name -ErrorAction SilentlyContinue)
}

function Test-QtPath {
    [CmdletBinding()][OutputType([bool])]
    param([Parameter(Mandatory)][AllowEmptyString()][string] $Path)
    if ([string]::IsNullOrEmpty($Path)) { return $false }
    return [bool](Test-Path -LiteralPath $Path)
}

function New-QtDirectory {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string] $Path)
    if (-not (Test-QtPath -Path $Path)) { New-Item -ItemType Directory -Path $Path -Force | Out-Null }
    return $Path
}

function Remove-QtItem {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string] $Path, [switch] $Recurse)
    if (Test-QtPath -Path $Path) { Remove-Item -LiteralPath $Path -Force -Recurse:$Recurse -ErrorAction Stop }
}

function Read-QtFileBytes {
    [CmdletBinding()][OutputType([byte[]])]
    param([Parameter(Mandatory)][string] $Path, [int] $First = 0)
    $b = [IO.File]::ReadAllBytes($Path)
    if ($First -gt 0 -and $b.Length -gt $First) { return $b[0..($First - 1)] }
    return $b
}

function Get-QtFileHash {
    [CmdletBinding()][OutputType([string])]
    param([Parameter(Mandatory)][string] $Path)
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Get-QtFileSize {
    [CmdletBinding()][OutputType([long])]
    param([Parameter(Mandatory)][string] $Path)
    return [long](Get-Item -LiteralPath $Path).Length
}

function Get-QtFileVersion {
    [CmdletBinding()][OutputType([string])]
    param([Parameter(Mandatory)][string] $Path)
    if (-not (Test-QtPath -Path $Path)) { return '' }
    return [string](Get-Item -LiteralPath $Path).VersionInfo.FileVersion
}

function Get-QtChildDirectory {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string] $Path)
    if (-not (Test-QtPath -Path $Path)) { return @() }
    return @(Get-ChildItem -LiteralPath $Path -Directory -ErrorAction SilentlyContinue)
}
