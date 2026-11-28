# Real rollback state machine with persistent small files and fake OS effects.
# Contract cases were recorded in B3-tests.md before inspecting this candidate.
#requires -Version 5.1
BeforeAll {
    if(Test-Path -LiteralPath 'C:\ProgramData\QTrade'){throw 'PROTECTED_ROOT_EXISTS'}
    $engine=$env:QT_B3_ENGINE_ROOT
    if(-not $engine){$engine=Join-Path $PSScriptRoot '..\engine'}
    foreach($module in @('Native','State','Kernel')){
        Import-Module (Join-Path $engine ('modules\QTrade.'+$module+'.psm1')) -DisableNameChecking
    }
    function Read-RollbackState { Read-QtInstallState -Path $script:StatePath }
    function Save-RollbackFixture($State){
        # Initial fixture creation, before any fault is armed.
        [IO.File]::WriteAllText($script:StatePath,($State | ConvertTo-Json -Depth 20),[Text.UTF8Encoding]::new($false))
    }
    function Invoke-PersistedRollback {
        $reloaded=Read-RollbackState
        Invoke-QtKernelRollback -WslConfigPath $script:ConfigPath -ShutdownConfirmed $true -KCheckDirectory $script:KCheckPath `
            -ExpectedKernelLine $script:Expected -State $reloaded -StatePath $script:StatePath
    }
}

Describe 'B3 real conditional writer handle boundaries on temporary files' {
    BeforeEach {
        $script:WriterRoot=Join-Path $TestDrive ([guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $script:WriterRoot | Out-Null
        $script:WriterPath=Join-Path $script:WriterRoot '.wslconfig'
        $script:WriterOld="[wsl2]`r`nkernel=C:\fixture\owned`r`nmemory=7GB`r`n"
        $script:WriterNew="[wsl2]`r`nmemory=7GB`r`n"
        [IO.File]::WriteAllText($script:WriterPath,$script:WriterOld,[Text.UTF8Encoding]::new($false))
        $script:WriterModule=Get-Module QTrade.Kernel
    }
    It 'real writer compares and truncates through its private FileStream without a BOM' {
        & $script:WriterModule {param($p,$t,$e) Write-QtUtf8NoBom -Path $p -Text $t -ExpectedText $e} $script:WriterPath $script:WriterNew $script:WriterOld | Out-Null
        [IO.File]::ReadAllText($script:WriterPath) | Should -Be $script:WriterNew
        [IO.File]::ReadAllBytes($script:WriterPath).Length | Should -Be ([Text.Encoding]::UTF8.GetByteCount($script:WriterNew))
    }
    It 'real writer rejects changed expected text and keeps all current bytes' {
        {& $script:WriterModule {param($p,$t) Write-QtUtf8NoBom -Path $p -Text $t -ExpectedText 'stale'} $script:WriterPath $script:WriterNew} | Should -Throw '*KERNEL_CONFIG_CONCURRENT_CHANGE*'
        [IO.File]::ReadAllText($script:WriterPath) | Should -Be $script:WriterOld
    }
    It 'real writer refuses a competing existing writer handle without changing bytes' {
        $held=[IO.File]::Open($script:WriterPath,[IO.FileMode]::Open,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
        try{
            {& $script:WriterModule {param($p,$t,$e) Write-QtUtf8NoBom -Path $p -Text $t -ExpectedText $e} $script:WriterPath $script:WriterNew $script:WriterOld} | Should -Throw
        }finally{$held.Dispose()}
        [IO.File]::ReadAllText($script:WriterPath) | Should -Be $script:WriterOld
    }
    It 'production handle denies another write and rename while it is held before comparison' {
        $lines=[IO.File]::ReadAllLines($script:WriterModule.Path)
        $hits=@(for($i=0;$i -lt $lines.Length;$i++){if($lines[$i] -match '\$reader = \[IO.StreamReader\]::new\(\$stream,'){ $i+1 }})
        $hits.Count | Should -Be 1 -Because 'Instrumentation must bind the actual writer read boundary.'
        $probe=@{Path=$script:WriterPath;MoveTo=(Join-Path $script:WriterRoot 'race-moved');Hits=0;WriteError=0;RenameError=0}
        [AppDomain]::CurrentDomain.SetData('QtB3WriterProbe',$probe)
        $bp=Set-PSBreakpoint -Script $script:WriterModule.Path -Line $hits[0] -Action {
            $p=[AppDomain]::CurrentDomain.GetData('QtB3WriterProbe')
            $p.Hits++
            try{
                $other=[IO.File]::Open($p.Path,[IO.FileMode]::Open,[IO.FileAccess]::ReadWrite,[IO.FileShare]::ReadWrite)
                $other.Dispose()
            }catch{
                $e=$_.Exception;while($e.InnerException){$e=$e.InnerException}
                $p.WriteError=$e.HResult -band 65535
            }
            try{[IO.File]::Move($p.Path,$p.MoveTo)}catch{
                $e=$_.Exception;while($e.InnerException){$e=$e.InnerException}
                $p.RenameError=$e.HResult -band 65535
            }
        }
        try{
            & $script:WriterModule {param($p,$t,$e) Write-QtUtf8NoBom -Path $p -Text $t -ExpectedText $e} $script:WriterPath $script:WriterNew $script:WriterOld | Out-Null
        }finally{
            Remove-PSBreakpoint -Breakpoint $bp
            [AppDomain]::CurrentDomain.SetData('QtB3WriterProbe',$null)
        }
        $probe.Hits | Should -Be 1
        $probe.WriteError | Should -Be 32 -Because 'Windows sharing violation must block the competing writer.'
        $probe.RenameError | Should -Be 32 -Because 'The held handle must deny pathname replacement.'
        [IO.File]::ReadAllText($script:WriterPath) | Should -Be $script:WriterNew
    }
    It 'negative control proves the same directory permits conflicts when sharing is allowed' {
        $share=[IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
        $held=[IO.File]::Open($script:WriterPath,[IO.FileMode]::Open,[IO.FileAccess]::ReadWrite,$share)
        try{
            $other=[IO.File]::Open($script:WriterPath,[IO.FileMode]::Open,[IO.FileAccess]::ReadWrite,$share)
            $other.Dispose()
            $moved=Join-Path $script:WriterRoot 'control-moved'
            [IO.File]::Move($script:WriterPath,$moved)
            (Test-Path -LiteralPath $moved) | Should -BeTrue
        }finally{$held.Dispose()}
    }
}
AfterAll {(Test-Path -LiteralPath 'C:\ProgramData\QTrade') | Should -BeFalse}

Describe 'B3 rollback persistence boundaries survive reloading from disk' {
    BeforeEach {
        $script:Root=Join-Path $TestDrive ([guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $script:Root | Out-Null
        $script:StatePath=Join-Path $script:Root 'state.json'
        $script:ConfigPath=Join-Path $script:Root '.wslconfig'
        $script:KCheckPath=Join-Path $script:Root 'kcheck'
        $script:Expected='kernel=C:\fixture\owned-kernel'
        $script:InitialConfig="[wsl2]`r`n"+$script:Expected+"`r`nmemory=7GB`r`nprocessors=3`r`n"
        [IO.File]::WriteAllText($script:ConfigPath,$script:InitialConfig,[Text.UTF8Encoding]::new($false))
        $state=New-QtInstallState -PackageVersion '1.0.7'
        $state.state='FAILED:IMAGES_LOADED:DOCKER_NOT_READY'
        $state.wslconfig | Add-Member -Force -NotePropertyName switch -NotePropertyValue ([pscustomobject]@{
            attempt_id='original-attempt';phase='rollback_pending';original_failure='DOCKER_NOT_READY'
            config_before_hash=('a'*64);config_after_hash=(Get-QtTextSha256 $script:InitialConfig)
            target_kernel_line=$script:Expected;baseline_uname='6.6.90.1-microsoft-standard-WSL2'
            kcheck_identity=$script:KCheckPath;boot_id='boot-1';shutdown_attempts=1;rollback_stage='config';rollback_result=$null;runonce_pending=$true
        })
        Save-RollbackFixture $state
        $script:Events=New-Object Collections.Generic.List[string]
        $script:Commits=New-Object Collections.Generic.List[object]
        $script:FailAfter='';$script:FailFirstCommit=$false;$script:EffectFault=''
        $script:Race='';$script:RaceInjected=$false;$script:RacingBytes=''
        $script:Boot='boot-1';$script:Uname='6.6.90.1-microsoft-standard-WSL2'
        $script:KCheckPresent=$true;$script:DestructiveRemovals=0
        Mock -ModuleName QTrade.Kernel Write-QtInstallState {
            if($Path -ne $script:StatePath){throw 'STATE_WRITE_ESCAPED_FIXTURE'}
            if($script:FailFirstCommit -or ($script:FailAfter -and $script:Events.Contains($script:FailAfter))){throw 'INJECTED_STATE_COMMIT_FAILURE'}
            # Persistence is the explicit fault seam. Disk bytes and reloading
            # are real; the product writer's atomic replace is a separate gate.
            [IO.File]::WriteAllText($Path,($State | ConvertTo-Json -Depth 20),[Text.UTF8Encoding]::new($false))
            $script:Commits.Add(([IO.File]::ReadAllText($Path) | ConvertFrom-Json))
            # Inject a real small-file edit after the read/compare and before
            # the config write, at the durable config intent boundary.
            if($script:Race -and -not $script:RaceInjected -and
                $State.wslconfig.switch.rollback_stage -eq 'config' -and
                $State.wslconfig.switch.PSObject.Properties.Name -contains 'rollback_config_hash'){
                $script:RaceInjected=$true
                $script:RacingBytes=if($script:Race -eq 'foreign-kernel'){
                    "[wsl2]`r`nkernel=C:\foreign\kernel`r`nmemory=9GB`r`n"
                }else{"[wsl2]`r`n"+$script:Expected+"`r`nmemory=9GB`r`n"}
                if($script:Race -eq 'replacement'){
                    [IO.File]::Move($script:ConfigPath,(Join-Path $script:Root 'retained-original-config'))
                }
                [IO.File]::WriteAllText($script:ConfigPath,$script:RacingBytes,[Text.UTF8Encoding]::new($false))
            }
        }
        Mock -ModuleName QTrade.Kernel Write-QtUtf8NoBom {
            if($Path -ne $script:ConfigPath){throw 'CONFIG_WRITE_ESCAPED_FIXTURE'}
            if($script:EffectFault -eq 'config'){throw 'INJECTED_CONFIG_WRITE_FAILURE'}
            $script:Events.Add('config')
            [IO.File]::WriteAllText($Path,$Text,[Text.UTF8Encoding]::new($false))
        }
        Mock -ModuleName QTrade.Kernel Get-QtBootIdentity {$script:Boot}
        Mock -ModuleName QTrade.Kernel Invoke-QtWslShutdown {
            $script:Events.Add('shutdown')
            [pscustomobject]@{Ok=($Confirmed -and $script:EffectFault -ne 'shutdown');Reason='KERNEL_SHUTDOWN_TIMEOUT';Process=$null}
        }
        Mock -ModuleName QTrade.Kernel Invoke-QtWsl {
            if(($WslArgs -join ' ') -notmatch '^\-d qtrade-kcheck --exec uname -r$'){throw 'UNEXPECTED_WSL_ACTION'}
            $script:Events.Add('uname')
            [pscustomobject]@{ExitCode=$(if($script:EffectFault -eq 'uname'){1}else{0});TimedOut=$false;StdOut=$script:Uname;StdErr='';DurationMs=1}
        }
        Mock -ModuleName QTrade.Kernel Remove-QtKCheck {
            if($Directory -ne $script:KCheckPath){throw 'CLEANUP_ESCAPED_FIXTURE'}
            $script:Events.Add('cleanup')
            if($script:EffectFault -eq 'cleanup'){return [pscustomobject]@{Ok=$false;Reason='KCHECK_OWNERSHIP_UNKNOWN';Records=@()}}
            if($script:KCheckPresent){$script:KCheckPresent=$false;$script:DestructiveRemovals++}
            [pscustomobject]@{Ok=$true;Reason='';Records=@()}
        }
        Mock -ModuleName QTrade.Kernel Get-QtProcessDiagnostic {[pscustomobject]@{stage='fake-uname'}}
        foreach($module in @('Native','Kernel','State')){Mock -ModuleName ('QTrade.'+$module) Invoke-QtProcess {throw 'FORBIDDEN_NATIVE'}}
    }
    It 'completes only after config, shutdown, uname and cleanup with durable original failure' {
        (Invoke-PersistedRollback).Ok | Should -BeTrue
        $script:Events -join ',' | Should -Be 'config,shutdown,uname,cleanup'
        $saved=Read-RollbackState
        $saved.wslconfig.switch.rollback_stage | Should -Be 'complete'
        $saved.wslconfig.switch.original_failure | Should -Be 'DOCKER_NOT_READY'
        $saved.state | Should -Be 'FAILED:IMAGES_LOADED:DOCKER_NOT_READY'
        $script:Commits.Count | Should -BeGreaterThan 0
        [IO.File]::ReadAllText($script:ConfigPath) | Should -Be "[wsl2]`r`nmemory=7GB`r`nprocessors=3`r`n"
    }
    It 'does not perform any effect before the initial intent commit succeeds' {
        $script:FailFirstCommit=$true
        {Invoke-PersistedRollback} | Should -Throw '*INJECTED_STATE_COMMIT_FAILURE*'
        $script:Events.Count | Should -Be 0
        [IO.File]::ReadAllText($script:ConfigPath) | Should -Be $script:InitialConfig
    }
    It 'configuration write failure leaves original bytes and does not shutdown' {
        $script:EffectFault='config'
        {Invoke-PersistedRollback} | Should -Throw '*INJECTED_CONFIG_WRITE_FAILURE*'
        $script:Events.Count | Should -Be 0
        [IO.File]::ReadAllText($script:ConfigPath) | Should -Be $script:InitialConfig
    }
    It 'stops after <Boundary> when its result checkpoint cannot commit' -ForEach @(
        @{Boundary='config';ExpectedEvents='config'},@{Boundary='shutdown';ExpectedEvents='config,shutdown'},
        @{Boundary='uname';ExpectedEvents='config,shutdown,uname'},@{Boundary='cleanup';ExpectedEvents='config,shutdown,uname,cleanup'}
    ) {
        $script:FailAfter=$Boundary
        {Invoke-PersistedRollback} | Should -Throw '*INJECTED_STATE_COMMIT_FAILURE*'
        $script:Events -join ',' | Should -Be $ExpectedEvents
        $saved=Read-RollbackState
        $saved.wslconfig.switch.rollback_stage | Should -Not -Be 'complete'
        $saved.wslconfig.switch.original_failure | Should -Be 'DOCKER_NOT_READY'
    }
    It 'resumes a removed owned line from disk without rewriting configuration' {
        $script:FailAfter='config'
        {Invoke-PersistedRollback} | Should -Throw '*INJECTED_STATE_COMMIT_FAILURE*'
        $script:FailAfter=''
        (Invoke-PersistedRollback).Ok | Should -BeTrue
        @($script:Events | Where-Object {$_ -eq 'config'}).Count | Should -Be 1
        @($script:Events | Where-Object {$_ -eq 'shutdown'}).Count | Should -Be 1
    }
    It 'retains user keys edited after config restore and before resume' {
        $script:FailAfter='config'
        {Invoke-PersistedRollback} | Should -Throw '*INJECTED_STATE_COMMIT_FAILURE*'
        [IO.File]::AppendAllText($script:ConfigPath,'swap=2GB')
        $script:FailAfter=''
        (Invoke-PersistedRollback).Ok | Should -BeTrue
        [IO.File]::ReadAllText($script:ConfigPath) | Should -Match 'swap=2GB'
        @($script:Events | Where-Object {$_ -eq 'config'}).Count | Should -Be 1
    }
    It 'refuses a foreign kernel inserted after config restore without more effects' {
        $script:FailAfter='config'
        {Invoke-PersistedRollback} | Should -Throw '*INJECTED_STATE_COMMIT_FAILURE*'
        [IO.File]::AppendAllText($script:ConfigPath,"kernel=C:\foreign\kernel`r`n")
        $script:FailAfter='';$script:Events.Clear()
        (Invoke-PersistedRollback).Ok | Should -BeFalse
        $script:Events.Count | Should -Be 0
        [IO.File]::ReadAllText($script:ConfigPath) | Should -Match 'C:\\foreign\\kernel'
    }
    It 'does not repeat shutdown after its success checkpoint was lost in the same boot' {
        $script:FailAfter='shutdown'
        {Invoke-PersistedRollback} | Should -Throw '*INJECTED_STATE_COMMIT_FAILURE*'
        $script:FailAfter=''
        (Invoke-PersistedRollback).Ok | Should -BeFalse
        @($script:Events | Where-Object {$_ -eq 'shutdown'}).Count | Should -Be 1
        $script:KCheckPresent | Should -BeTrue
    }
    It 'continues verification after reboot evidence without another shutdown' {
        $script:FailAfter='shutdown'
        {Invoke-PersistedRollback} | Should -Throw '*INJECTED_STATE_COMMIT_FAILURE*'
        $script:FailAfter='';$script:Boot='boot-2'
        (Invoke-PersistedRollback).Ok | Should -BeTrue
        @($script:Events | Where-Object {$_ -eq 'shutdown'}).Count | Should -Be 1
    }
    It 'does not clear kcheck when shutdown failed' {
        $script:EffectFault='shutdown'
        (Invoke-PersistedRollback).Ok | Should -BeFalse
        $script:Events -join ',' | Should -Be 'config,shutdown'
        $script:KCheckPresent | Should -BeTrue
    }
    It 'does not clear kcheck when uname verification failed' {
        $script:EffectFault='uname'
        (Invoke-PersistedRollback).Ok | Should -BeFalse
        $script:KCheckPresent | Should -BeTrue
        @($script:Events | Where-Object {$_ -eq 'cleanup'}).Count | Should -Be 0
    }
    It 'does not accept the failed target kernel as restored baseline' {
        $script:Uname='6.6.123.2-binder'
        (Invoke-PersistedRollback).Ok | Should -BeFalse
        $script:KCheckPresent | Should -BeTrue
    }
    It 'resumes cleanup alone after its durable uname checkpoint' {
        $script:EffectFault='cleanup'
        (Invoke-PersistedRollback).Ok | Should -BeFalse
        (Read-RollbackState).wslconfig.switch.rollback_stage | Should -Be 'cleanup'
        $script:Events.Clear();$script:EffectFault=''
        (Invoke-PersistedRollback).Ok | Should -BeTrue
        $script:Events -join ',' | Should -Be 'cleanup'
    }
    It 'reconciles an already absent kcheck after cleanup commit failure without another destructive removal' {
        $script:FailAfter='cleanup'
        {Invoke-PersistedRollback} | Should -Throw '*INJECTED_STATE_COMMIT_FAILURE*'
        $script:FailAfter='';$script:Events.Clear()
        (Invoke-PersistedRollback).Ok | Should -BeTrue
        $script:DestructiveRemovals | Should -Be 1
        @($script:Events | Where-Object {$_ -in @('config','shutdown','uname')}).Count | Should -Be 0
    }
    It 'refuses <Stage> without durable successful uname before cleanup or success' -ForEach @(@{Stage='cleanup'},@{Stage='complete'}) {
        $s=Read-RollbackState;$s.wslconfig.switch.rollback_stage=$Stage
        Save-RollbackFixture $s
        [IO.File]::WriteAllText($script:ConfigPath,"[wsl2]`r`nmemory=7GB`r`n")
        $r=$null;$failure=$null
        try{$r=Invoke-PersistedRollback}catch{$failure=$_.Exception.Message}
        $script:Events.Count | Should -Be 0 -Because ('Missing durable uname must block effects. Product error: '+$failure)
        $failure | Should -BeNullOrEmpty
        $r.Ok | Should -BeFalse
        $script:KCheckPresent | Should -BeTrue
    }
    It 'binds ExpectedKernelLine to the persisted attempt instead of trusting the caller override' {
        $script:Expected='kernel=C:\foreign\kernel'
        [IO.File]::WriteAllText($script:ConfigPath,"[wsl2]`r`n"+$script:Expected+"`r`n")
        (Invoke-PersistedRollback).Ok | Should -BeFalse
        $script:Events.Count | Should -Be 0
    }
    It 'requires explicit shutdown consent before modifying any configuration' {
        $s=Read-RollbackState
        $r=Invoke-QtKernelRollback -WslConfigPath $script:ConfigPath -ShutdownConfirmed $false -KCheckDirectory $script:KCheckPath -ExpectedKernelLine $script:Expected -State $s -StatePath $script:StatePath
        $r.Ok | Should -BeFalse
        [IO.File]::ReadAllText($script:ConfigPath) | Should -Be $script:InitialConfig
    }
    It 'preserves a concurrent <RaceKind> change between comparison and write' -ForEach @(
        @{RaceKind='foreign-kernel'},@{RaceKind='user-key'},@{RaceKind='replacement'}
    ) {
        $script:Race=$RaceKind
        $r=$null;$failure=$null
        try{$r=Invoke-PersistedRollback}catch{$failure=$_.Exception.Message}
        $script:RaceInjected | Should -BeTrue -Because 'The race must reach the real read/write window.'
        $observed=[IO.File]::ReadAllText($script:ConfigPath)
        $observed | Should -Match 'memory=9GB'
        if($RaceKind -eq 'foreign-kernel'){
            $observed | Should -Be $script:RacingBytes
            if($null -ne $r){$r.Ok | Should -BeFalse}
            @($script:Events | Where-Object {$_ -eq 'shutdown'}).Count | Should -Be 0
        }
        # A conflict may be returned or raised; preserving the concurrent bytes
        # is invariant. Re-reading and merging owned-line removal is allowed.
    }
}
