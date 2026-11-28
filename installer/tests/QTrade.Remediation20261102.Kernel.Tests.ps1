# B3 I2: current dispatcher AST, real state transitions and rollback function.
# All process, registry and configuration effects are fake boundaries.
#requires -Version 5.1
BeforeAll {
    if (Test-Path -LiteralPath 'C:\ProgramData\QTrade') { throw 'PROTECTED_ROOT_EXISTS' }
    $engine = $env:QT_B3_ENGINE_ROOT
    if (-not $engine) { $engine = Join-Path $PSScriptRoot '..\engine' }
    $modules = Join-Path $engine 'modules'
    foreach ($name in @('Kernel','Payload','Native','Exit','State','Log','Wsl','Preflight','Console')) {
        Import-Module (Join-Path $modules ('QTrade.' + $name + '.psm1')) -Force -DisableNameChecking
    }
    $tokens=$null; $errors=$null
    $source = $env:QT_B3_TEST_RUNSTEP
    if (-not $source) { $source = Join-Path $engine 'run-step.ps1' }
    $ast = [Management.Automation.Language.Parser]::ParseFile($source, [ref]$tokens, [ref]$errors)
    if ($errors.Count) { throw 'DISPATCHER_PARSE_FAILED' }
    $stepTransition = $ast.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Save-QtStepTransition' }, $true)
    . ([scriptblock]::Create($stepTransition.Extent.Text))
    foreach ($helper in @($ast.FindAll({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Remove-QtStepKCheck'}, $true))) {
        . ([scriptblock]::Create($helper.Extent.Text))
    }
    $script:Dispatcher = @($ast.FindAll({param($n) $n -is [Management.Automation.Language.SwitchStatementAst] -and $n.Condition.Extent.Text -eq '$Step'}, $true))[0]
    $iss = [IO.File]::ReadAllText((Join-Path $engine 'qtrade-setup-engine.iss'))
    $button = [regex]::Match($iss, '(?s)if Answer = IDYES then RunStep\(''(?<step>[^'']+)''\);')
    $script:ButtonStep = $button.Groups['step'].Value
    function script:Get-QtOpt { param($Name,$Default); if ($Name -eq 'accept_shutdown') { return $true }; return $Default }
    function script:Write-QtStepResult {
        param($Ok,$State,$Reason,$Message,$Data,$ExitName)
        $script:Result = [pscustomobject]@{Ok=$Ok; State=$State; Reason=$Reason; Data=$Data; ExitName=$ExitName}
        throw 'B3_CAPTURED_RESULT'
    }
    function Invoke-B3Kernel([string] $Name) {
        $script:Step = $Name
        $clause = @($script:Dispatcher.Clauses | Where-Object { $_.Item1.Value -eq $Name })
        $clause.Count | Should -Be 1 -Because 'The actual button target must have one dispatcher branch.'
        $body = $clause[0].Item2.Extent.Text
        try { & ([scriptblock]::Create($body.Substring(1,$body.Length-2))); throw 'NO_RESULT' }
        catch { if ($_.Exception.Message -ne 'B3_CAPTURED_RESULT') { throw } }
    }
}
AfterAll { (Test-Path -LiteralPath 'C:\ProgramData\QTrade') | Should -BeFalse }

Describe 'B3 kernel failures retain truth across both dispatcher exits' {
    BeforeEach {
        $script:state = New-QtInstallState -PackageVersion '1.0.7'
        $script:state.state = 'KERNEL_STAGED'
        $script:state.env = [pscustomobject]@{wslconfig_path=(Join-Path $TestDrive '.wslconfig'); mem_total_mb=16384; kernel_state='DEFAULT'; distros=@()}
        $script:state.wslconfig | Add-Member -NotePropertyName switch -NotePropertyValue ([pscustomobject]@{
            attempt_id='attempt-1'; phase='prepared'; original_failure=''; rollback_stage=''; rollback_result=$null
            baseline_uname='6.6.official'; kcheck_identity='kcheck-1'; boot_id='boot-1'; shutdown_attempts=0
            config_before_hash=('a'*64); config_after_hash=('b'*64); target_kernel_line='kernel=C:\fixture\kernel'; runonce_pending=$false
        })
        $script:paths = Get-QtPaths -Root (Join-Path $TestDrive 'live')
        $script:Result = $null
        $script:Snapshots = New-Object Collections.Generic.List[string]
        $script:Events = New-Object Collections.Generic.List[string]
        $script:Verify = [pscustomobject]@{Ok=$false; Reason='KERNEL_NO_BINDER'; Uname='6.6.target'; Records=@(); UserDistroFailures=@()}
        $script:Rollback = [pscustomobject]@{Ok=$false; Reason='KERNEL_ROLLBACK_FAILED'; OfficialKernel=''; Stage='shutdown'; Records=@()}
        Mock Read-QtManifest { [pscustomobject]@{} }
        Mock Get-QtManifestKernel { [pscustomobject]@{sha256='fake'; version='6.6.target'} }
        Mock Get-QtWslPolicyFacts { [pscustomobject]@{CustomKernelForbidden=$false} }
        Mock Get-QtBootIdentity { 'fixture-boot' }
        Mock Test-QtKernelPreconditions { [pscustomobject]@{Ok=$true} }
        Mock Test-QtKCheckBaseline { $script:Events.Add('baseline'); [pscustomobject]@{Ok=$true; Uname='6.6.official'; Records=@()} }
        Mock Import-QtKCheck { $script:Events.Add('import'); [pscustomobject]@{Ok=$true; Reason=''; Records=@()} }
        Mock Remove-QtKCheck { [pscustomobject]@{Ok=$true; Reason=''; Records=@()} }
        Mock Set-QtRunOnce { $script:Events.Add('runonce') }
        Mock Clear-QtRunOnce { $script:Events.Add('clear-runonce') }
        Mock Write-QtInstallState { $script:Events.Add('checkpoint'); $script:Snapshots.Add(($State | ConvertTo-Json -Depth 20 -Compress)) }
        Mock Backup-QtWslConfig { Join-Path $TestDrive 'backup' }
        Mock Test-QtPath { $false }
        Mock Write-QtUtf8NoBom { $script:Events.Add('config-write') }
        Mock Invoke-QtKernelVerify { $script:Events.Add('verify'); $script:Verify }
        Mock Invoke-QtKernelRollback { $script:Events.Add('rollback'); $script:Rollback }
        Mock Save-QtKCheckDmesg { Join-Path $TestDrive 'fake-dmesg.txt' }
        Mock Write-QtLog { }
        Mock Write-QtKernelPointer { }
        Mock Install-QtResumeShortcut { }
        Mock Invoke-QtWsl { throw 'FORBIDDEN_REAL_WSL' }
        Mock Invoke-QtProcess { throw 'FORBIDDEN_NATIVE' }
        Mock -ModuleName QTrade.Native Invoke-QtProcess { throw 'FORBIDDEN_NATIVE' }
    }
    It '<Entry> never records successful rollback when rollback fails at <Stage>' -ForEach @(
        @{Entry='KERNEL_SWITCH'; Stage='shutdown'}, @{Entry='KERNEL_SWITCH'; Stage='verify'}, @{Entry='KERNEL_SWITCH'; Stage='cleanup'},
        @{Entry='verify-kernel'; Stage='shutdown'}, @{Entry='verify-kernel'; Stage='verify'}, @{Entry='verify-kernel'; Stage='cleanup'}
    ) {
        $script:Rollback.Stage=$Stage
        Invoke-B3Kernel $Entry
        $script:Result.Ok | Should -BeFalse
        @($script:state.history | Where-Object to -eq 'KERNEL_ROLLED_BACK').Count | Should -Be 0
        $switch = $script:state.wslconfig.switch
        $switch.phase | Should -Be 'rollback_failed'
        $switch.original_failure | Should -Be 'KERNEL_NO_BINDER'
        $switch.rollback_stage | Should -Be $Stage
    }
    It '<Entry> successful rollback preserves original failure and waits for explicit retry' -ForEach @(@{Entry='KERNEL_SWITCH'},@{Entry='verify-kernel'}) {
        $script:Rollback = [pscustomobject]@{Ok=$true; Reason=''; OfficialKernel='6.6.official'; Stage=''; Records=@()}
        Invoke-B3Kernel $Entry
        $script:Result.Ok | Should -BeFalse
        $script:Result.Reason | Should -Be 'KERNEL_NO_BINDER'
        $script:state.wslconfig.switch.phase | Should -Be 'rolled_back'
        $script:state.wslconfig.switch.original_failure | Should -Be 'KERNEL_NO_BINDER'
    }
    It '<Entry> shutdown failure does not trigger a second shutdown via rollback' -ForEach @(@{Entry='KERNEL_SWITCH'},@{Entry='verify-kernel'}) {
        $script:Verify.Reason='KERNEL_SHUTDOWN_TIMEOUT'
        Invoke-B3Kernel $Entry
        Should -Invoke Invoke-QtKernelRollback -Times 0 -Exactly
        $script:Result.Reason | Should -Be 'KERNEL_SHUTDOWN_TIMEOUT'
    }
    It 'persists RunOnce intent before touching RunOnce' {
        Mock Write-QtInstallState { throw 'CHECKPOINT_IO_FAILED' }
        { Invoke-B3Kernel 'KERNEL_SWITCH' } | Should -Throw '*CHECKPOINT_IO_FAILED*'
        Should -Invoke Set-QtRunOnce -Times 0 -Exactly
        Should -Invoke Write-QtUtf8NoBom -Times 0 -Exactly
        Should -Invoke Invoke-QtKernelVerify -Times 0 -Exactly
    }
    It 'RunOnce registration failure leaves configuration and shutdown untouched' {
        Mock Set-QtRunOnce { throw 'RUNONCE_IO_FAILED' }
        { Invoke-B3Kernel 'KERNEL_SWITCH' } | Should -Throw '*RUNONCE_IO_FAILED*'
        Should -Invoke Write-QtUtf8NoBom -Times 0 -Exactly
        Should -Invoke Invoke-QtKernelVerify -Times 0 -Exactly
    }
    It 'keeps switch evidence when recording a normal state transition' {
        $before = $script:state.wslconfig.switch | ConvertTo-Json -Depth 10 -Compress
        Set-QtState -State $script:state -To 'WSLCONFIG_WRITTEN' | Out-Null
        ($script:state.wslconfig.switch | ConvertTo-Json -Depth 10 -Compress) | Should -Be $before
    }
    It 'configuration merge does not discard the persisted switch attempt' {
        Invoke-B3Kernel 'KERNEL_SWITCH'
        $script:state.wslconfig.switch.attempt_id | Should -Be 'attempt-1'
    }
    It 'actual image-failure button performs rollback even if target verification would pass' {
        $script:state.state='FAILED:IMAGES_LOADED:DOCKER_NOT_READY'
        $script:state.wslconfig.switch.phase='target_verified'
        $script:state.wslconfig.switch.original_failure='DOCKER_NOT_READY'
        $script:Verify.Ok=$true
        Invoke-B3Kernel $script:ButtonStep
        Should -Invoke Invoke-QtKernelRollback -Times 1 -Exactly
        Should -Invoke Invoke-QtKernelVerify -Times 0 -Exactly
        $script:Result.Ok | Should -BeFalse
        $script:state.wslconfig.switch.original_failure | Should -Be 'DOCKER_NOT_READY'
    }
    It 'retry preparation cannot proceed with a missing kcheck baseline' {
        Mock Test-QtKCheckBaseline { [pscustomobject]@{Ok=$false; Reason='KCHECK_BOOT_FAILED'; Records=@()} }
        Invoke-B3Kernel 'KERNEL_SWITCH'
        $script:Result.Reason | Should -Be 'KCHECK_BOOT_FAILED'
        Should -Invoke Write-QtUtf8NoBom -Times 0 -Exactly
        Should -Invoke Invoke-QtKernelVerify -Times 0 -Exactly
    }
    It 'explicit retry staging imports kcheck before taking a fresh baseline' {
        Mock Test-QtPath { $true }
        Mock Get-QtFileHash { 'fake' }
        Mock Set-QtKernelAcl { [pscustomobject]@{Ok=$true; Problems=@()} }
        $script:state.wslconfig.switch.phase='rolled_back'
        Invoke-B3Kernel 'KERNEL_STAGED'
        $script:Result.Ok | Should -BeTrue
        @($script:Events | Where-Object { $_ -in @('import','baseline') }) -join ',' | Should -Be 'import,baseline'
        Should -Invoke Write-QtUtf8NoBom -Times 0 -Exactly
        Should -Invoke Invoke-QtKernelVerify -Times 0 -Exactly
    }
    It 'retry import failure does not bless a baseline or write configuration' {
        Mock Test-QtPath { $true }
        Mock Get-QtFileHash { 'fake' }
        Mock Set-QtKernelAcl { [pscustomobject]@{Ok=$true; Problems=@()} }
        Mock Import-QtKCheck { [pscustomobject]@{Ok=$false; Reason='KCHECK_IMPORT_FAILED'; Records=@()} }
        Invoke-B3Kernel 'KERNEL_STAGED'
        $script:Result.Reason | Should -Be 'KCHECK_IMPORT_FAILED'
        Should -Invoke Test-QtKCheckBaseline -Times 0 -Exactly
        Should -Invoke Write-QtUtf8NoBom -Times 0 -Exactly
    }
    It 'retry staging records the new baseline in durable switch evidence' {
        Mock Test-QtPath { $true }
        Mock Get-QtFileHash { 'fake' }
        Mock Set-QtKernelAcl { [pscustomobject]@{Ok=$true; Problems=@()} }
        $script:state.wslconfig.switch.baseline_uname='old-baseline'
        Invoke-B3Kernel 'KERNEL_STAGED'
        $saved=$script:Snapshots[-1] | ConvertFrom-Json
        $saved.wslconfig.switch.baseline_uname | Should -Be '6.6.official'
    }
}

Describe 'B3 real rollback function CAS and phased failure boundaries' {
    BeforeEach {
        $script:Config = "[wsl2]`r`nkernel=C:\fixture\kernel`r`nmemory=7GB`r`nprocessors=3`r`n[experimental]`r`nautoMemoryReclaim=gradual`r`n"
        $script:ConfigWrites = New-Object Collections.Generic.List[string]
        Mock -ModuleName QTrade.Kernel Test-QtPath { $true }
        Mock -ModuleName QTrade.Kernel Read-QtTextFile { $script:Config }
        Mock -ModuleName QTrade.Kernel Write-QtUtf8NoBom { $script:ConfigWrites.Add($Text) }
        Mock -ModuleName QTrade.Kernel Invoke-QtWslShutdown { [pscustomobject]@{Ok=$true; Reason=''; Process=$null} }
        Mock -ModuleName QTrade.Kernel Invoke-QtWsl { [pscustomobject]@{ExitCode=0; TimedOut=$false; StdOut='6.6.90.1-microsoft-standard-WSL2'; StdErr=''} }
        Mock -ModuleName QTrade.Kernel Remove-QtKCheck { [pscustomobject]@{Ok=$true; Records=@()} }
        Mock -ModuleName QTrade.Kernel Get-QtProcessDiagnostic { [pscustomobject]@{stage='fake'} }
        Mock -ModuleName QTrade.Native Invoke-QtProcess { throw 'FORBIDDEN_NATIVE' }
    }
    It 'preserves current user keys while removing the owned kernel line' {
        $r=Invoke-QtKernelRollback -WslConfigPath (Join-Path $TestDrive '.wslconfig') -ShutdownConfirmed $true -KCheckDirectory (Join-Path $TestDrive 'kcheck')
        $r.Ok | Should -BeTrue
        $script:ConfigWrites.Count | Should -Be 1
        $script:ConfigWrites[0] | Should -Match 'memory=7GB'
        $script:ConfigWrites[0] | Should -Match 'processors=3'
        $script:ConfigWrites[0] | Should -Match 'autoMemoryReclaim=gradual'
        $script:ConfigWrites[0] | Should -Not -Match '(?m)^kernel='
    }
    It 'rejects externally replaced kernel before write or shutdown' {
        $script:Config=$script:Config.Replace('kernel=C:\fixture\kernel','kernel=C:\foreign\kernel')
        $args=@{WslConfigPath=(Join-Path $TestDrive '.wslconfig'); ShutdownConfirmed=$true; KCheckDirectory=(Join-Path $TestDrive 'kcheck')}
        # Candidate compatibility: bind expected ownership only if supported.
        # Legacy code still executes and demonstrably removes the foreign line.
        if ((Get-Command Invoke-QtKernelRollback).Parameters.ContainsKey('ExpectedKernelLine')) { $args.ExpectedKernelLine='kernel=C:\fixture\kernel' }
        $r=Invoke-QtKernelRollback @args
        $script:ConfigWrites.Count | Should -Be 0
        Should -Invoke -ModuleName QTrade.Kernel Invoke-QtWslShutdown -Times 0 -Exactly
        $r.Ok | Should -BeFalse
    }
    It 'does not report recovery success from configuration write alone when <Boundary> fails' -ForEach @(
        @{Boundary='shutdown'}, @{Boundary='uname'}, @{Boundary='cleanup'}
    ) {
        switch ($Boundary) {
            'shutdown' { Mock -ModuleName QTrade.Kernel Invoke-QtWslShutdown { [pscustomobject]@{Ok=$false; Reason='KERNEL_SHUTDOWN_TIMEOUT'; Process=$null} } }
            'uname' { Mock -ModuleName QTrade.Kernel Invoke-QtWsl { [pscustomobject]@{ExitCode=1; TimedOut=$false; StdOut=''; StdErr='fake-failure'} } }
            'cleanup' { Mock -ModuleName QTrade.Kernel Remove-QtKCheck { [pscustomobject]@{Ok=$false; Records=@()} } }
        }
        $r=Invoke-QtKernelRollback -WslConfigPath (Join-Path $TestDrive '.wslconfig') -ShutdownConfirmed $true -KCheckDirectory (Join-Path $TestDrive 'kcheck')
        $r.Ok | Should -BeFalse
        $r.OfficialKernel | Should -BeNullOrEmpty
        $r.Stage | Should -Be $(if($Boundary -eq 'uname'){'verify'}else{$Boundary})
    }
}
