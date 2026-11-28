# B3 I1: execute current resolver and dispatcher clauses with isolated boundaries.
# Candidate Facts fields are test-facing input names, not a shipped API claim.
#requires -Version 5.1
BeforeAll {
    if (Test-Path -LiteralPath 'C:\ProgramData\QTrade') { throw 'PROTECTED_ROOT_EXISTS' }
    $engine = $env:QT_B3_ENGINE_ROOT
    if (-not $engine) { $engine = Join-Path $PSScriptRoot '..\engine' }
    $modules = $env:QT_B3_TEST_MODULES
    if (-not $modules) { $modules = Join-Path $engine 'modules' }
    foreach ($name in @('Native', 'Preflight', 'State', 'Upgrade', 'Log', 'Stage')) {
        Import-Module (Join-Path $modules ('QTrade.' + $name + '.psm1')) -Force -DisableNameChecking
    }
    $script:Steps = @('PAYLOAD_STAGED','WSL_FEATURE','WSL_MSI','KERNEL_STAGED','WSLCONFIG_WRITTEN',
        'KERNEL_VERIFIED','DISTRO_IMPORTED','WINAGENT_INSTALLED','IMAGES_LOADED','CLIENTS_CHECKED','SELFTEST_OK','DONE')
    function New-B3State([string] $Name) {
        $s = New-QtInstallState -PackageVersion '1.0.7'
        $s.state = $Name
        $s.env | Add-Member -NotePropertyMembers @{ install_user_sid = 'S-1-5-21-11-22-33-1001'; package_manifest_sha256 = ('a' * 64) }
        $s.resume | Add-Member -NotePropertyMembers @{ contract_version = 1; revision = 17; return_step = ''; step_evidence = @{} }
        $s.wslconfig | Add-Member -NotePropertyName switch -NotePropertyValue ([pscustomobject]@{
            attempt_id = 'attempt-1'; phase = ''; original_failure = 'KERNEL_NO_BINDER'; shutdown_attempts = 0
            rollback_stage = ''; rollback_result = $null; runonce_pending = $false
            config_before_hash = ('b' * 64); config_after_hash = ('c' * 64); target_kernel_line = 'kernel=C:\fixture\kernel'
            baseline_uname = '6.6.official'; kcheck_identity = 'fixture-kcheck'; boot_id = 'boot-1'
        })
        return $s
    }
    function New-B3Facts {
        # Complete positive evidence; one field is changed per counterexample.
        return [pscustomobject]@{ identity_matches = $true; package_matches = $true; kernel_verified = $true
            reboot_observed = $false; config_relation = 'target'; shutdown_failed = $false
            winagent_complete = $true; images_complete = $true; rootfs_valid = $true; bridge_valid = $true
            distro_complete = $true; token_bound = $true; firstboot_complete = $true
            completed_intent = ''; intent_proven = $true; evidence_revision = 17; reason = '' }
    }
    function Invoke-B3Resume($State, $Facts, [string] $Intent = 'resume') {
        if (Get-Command Resolve-QtResumeAction -ErrorAction SilentlyContinue) {
            return Resolve-QtResumeAction -State $State -Facts $Facts -Intent $Intent
        }
        # Legacy adapter invokes the actual old entry. It intentionally does not
        # implement missing facts/intent handling or manufacture evidence.
        try { $next = Get-QtResumeStep -State $(if ($null -eq $State) { '' } else { [string]$State.state }) }
        catch { return [pscustomobject]@{ action = 'REJECT'; step = ''; index = -1; return_step = ''; reason = $_.Exception.Message; evidence_revision = $null } }
        $action = if (-not $next) { 'COMPLETE' } elseif ($next -eq 'KERNEL_VERIFIED') { 'VERIFY_TARGET' } else { 'RUN_STEP' }
        return [pscustomobject]@{ action = $action; step = [string]$next; index = [array]::IndexOf($script:Steps, $next)
            return_step = ''; reason = ''; evidence_revision = $null }
    }
    $tokens = $null; $errors = $null
    $ast = [Management.Automation.Language.Parser]::ParseFile((Join-Path $engine 'run-step.ps1'), [ref]$tokens, [ref]$errors)
    if ($errors.Count) { throw 'DISPATCHER_PARSE_FAILED' }
    $script:Dispatcher = @($ast.FindAll({ param($n)
        $n -is [Management.Automation.Language.SwitchStatementAst] -and $n.Condition.Extent.Text -eq '$Step'
    }, $true))[0]
    function script:Get-QtOpt { param($Name, $Default); if ($Name -eq 'package_version') { return '1.0.7' }; return $Default }
    function script:Write-QtStepResult {
        param($Ok, $State, $Reason, $Message, $Data, $ExitName)
        $script:Result = [pscustomobject]@{ Ok = $Ok; State = $State; Reason = $Reason; Data = $Data; ExitName = $ExitName }
        throw 'B3_CAPTURED_RESULT'
    }
    function Invoke-B3Consumer([string] $Name) {
        $clause = @($script:Dispatcher.Clauses | Where-Object { $_.Item1.Value -eq $Name })
        $clause.Count | Should -Be 1
        $body = $clause[0].Item2.Extent.Text
        try { & ([scriptblock]::Create($body.Substring(1, $body.Length - 2))); throw 'NO_RESULT' }
        catch { if ($_.Exception.Message -ne 'B3_CAPTURED_RESULT') { throw } }
        return $script:Result
    }
}
AfterAll { (Test-Path -LiteralPath 'C:\ProgramData\QTrade') | Should -BeFalse }

Describe 'B3 complete resume table through current entry' {
    It '<Name> resolves to <Action> <Next> with index <Index>' -ForEach @(
        @{Name='PRECHECK'; Action='RUN_STEP'; Next='PAYLOAD_STAGED'; Index=0}
        @{Name='PAYLOAD_STAGED'; Action='RUN_STEP'; Next='WSL_FEATURE'; Index=1}
        @{Name='WSL_FEATURE'; Action='RUN_STEP'; Next='WSL_MSI'; Index=2}
        @{Name='WSL_MSI'; Action='RUN_STEP'; Next='KERNEL_STAGED'; Index=3}
        @{Name='KERNEL_STAGED'; Action='RUN_STEP'; Next='WSLCONFIG_WRITTEN'; Index=4}
        @{Name='WSLCONFIG_WRITTEN'; Action='VERIFY_TARGET'; Next='KERNEL_VERIFIED'; Index=5}
        @{Name='KERNEL_VERIFIED'; Action='RUN_STEP'; Next='DISTRO_IMPORTED'; Index=6}
        @{Name='DISTRO_IMPORTED'; Action='RUN_STEP'; Next='WINAGENT_INSTALLED'; Index=7}
        @{Name='WINAGENT_INSTALLED'; Action='RUN_STEP'; Next='IMAGES_LOADED'; Index=8}
        @{Name='IMAGES_LOADED'; Action='RUN_STEP'; Next='CLIENTS_CHECKED'; Index=9}
        @{Name='CLIENTS_CHECKED'; Action='RUN_STEP'; Next='SELFTEST_OK'; Index=10}
        @{Name='SELFTEST_OK'; Action='RUN_STEP'; Next='DONE'; Index=11}
        @{Name='DONE'; Action='COMPLETE'; Next=''; Index=-1}
        @{Name='REBOOT_PENDING'; Action='WAIT_REBOOT'; Next=''; Index=-1}
        @{Name='KERNEL_ROLLED_BACK'; Action='WAIT_USER'; Next=''; Index=-1}
        @{Name='FAILED:NOT_A_STEP:BAD'; Action='REJECT'; Next=''; Index=-1}
        @{Name='UNKNOWN'; Action='REJECT'; Next=''; Index=-1}
    ) {
        $r = Invoke-B3Resume (New-B3State $Name) (New-B3Facts)
        $r.action | Should -Be $Action
        $r.step | Should -Be $Next
        $r.index | Should -Be $Index
    }
    It 'retries each known failed step <Next> only with trustworthy complete facts' -ForEach @(
        @{Next='PAYLOAD_STAGED'}, @{Next='WSL_FEATURE'}, @{Next='WSL_MSI'}, @{Next='KERNEL_STAGED'},
        @{Next='WSLCONFIG_WRITTEN'}, @{Next='KERNEL_VERIFIED'}, @{Next='DISTRO_IMPORTED'},
        @{Next='WINAGENT_INSTALLED'}, @{Next='IMAGES_LOADED'}, @{Next='CLIENTS_CHECKED'}, @{Next='SELFTEST_OK'}, @{Next='DONE'}
    ) {
        (Invoke-B3Resume (New-B3State ('FAILED:' + $Next + ':INTERNAL')) (New-B3Facts)).step | Should -Be $Next
    }
    It 'rejects missing state without inventing PRECHECK' {
        (Invoke-B3Resume $null (New-B3Facts)).action | Should -Be 'REJECT'
    }
    It 'retries the known FAILED PRECHECK step without classifying it as unknown' {
        $r=Invoke-B3Resume (New-B3State 'FAILED:PRECHECK:DISK_LOW') (New-B3Facts)
        $r.action | Should -Be 'RUN_STEP'
        $r.step | Should -Be 'PRECHECK'
    }
    It 'rechecks features only after observed reboot' {
        $f = New-B3Facts; $f.reboot_observed = $true
        (Invoke-B3Resume (New-B3State 'REBOOT_PENDING') $f).step | Should -Be 'WSL_FEATURE'
    }
    It 'keeps parked state waiting despite a resumable chain position' {
        $s = New-B3State 'DISTRO_IMPORTED'; $s.parked = @{step='WINAGENT_INSTALLED'; reason='WAIT_USER'}
        (Invoke-B3Resume $s (New-B3Facts)).action | Should -Be 'WAIT_USER'
    }
    It 'rejects <Field> mismatch before importing the distro' -ForEach @(
        @{Field='identity_matches'}, @{Field='package_matches'}, @{Field='kernel_verified'}
    ) {
        $f = New-B3Facts; $f.$Field = $false
        (Invoke-B3Resume (New-B3State 'KERNEL_VERIFIED') $f).action | Should -Be 'REJECT'
    }
    It 'preserves return point and repairs missing image evidence from <Name>' -ForEach @(
        @{Name='CLIENTS_CHECKED'}, @{Name='SELFTEST_OK'}
    ) {
        $f = New-B3Facts; $f.images_complete = $false
        $r = Invoke-B3Resume (New-B3State $Name) $f
        $r.step | Should -Be 'IMAGES_LOADED'
        $r.return_step | Should -Be 'SELFTEST_OK'
    }
    It 'does not bypass full image gate with invalid <Field>' -ForEach @(@{Field='rootfs_valid'}, @{Field='bridge_valid'}) {
        $f = New-B3Facts; $f.$Field = $false
        (Invoke-B3Resume (New-B3State 'CLIENTS_CHECKED') $f).step | Should -Be 'IMAGES_LOADED'
    }
    It 'repairs trusted legacy image-first ordering by installing WinAgent first' {
        $f = New-B3Facts; $f.winagent_complete = $false
        (Invoke-B3Resume (New-B3State 'IMAGES_LOADED') $f).step | Should -Be 'WINAGENT_INSTALLED'
    }
    It 'does not repeat completed <Completed> after checkpoint loss' -ForEach @(
        @{Name='KERNEL_VERIFIED'; Completed='DISTRO_IMPORTED'; Next='WINAGENT_INSTALLED'}
        @{Name='DISTRO_IMPORTED'; Completed='WINAGENT_INSTALLED'; Next='IMAGES_LOADED'}
        @{Name='WINAGENT_INSTALLED'; Completed='IMAGES_LOADED'; Next='CLIENTS_CHECKED'}
    ) {
        $f = New-B3Facts; $f.completed_intent = $Completed
        (Invoke-B3Resume (New-B3State $Name) $f).step | Should -Be $Next
    }
    It 'refuses an unproven interrupted side effect instead of repeating import' {
        $f = New-B3Facts; $f.completed_intent = 'DISTRO_IMPORTED'; $f.intent_proven = $false
        (Invoke-B3Resume (New-B3State 'KERNEL_VERIFIED') $f).action | Should -BeIn @('REJECT','WAIT_USER')
    }
    It 'resolves switch phase <Phase> using explicit <Intent>' -ForEach @(
        @{Phase='prepared'; Intent='resume'; Action='RUN_STEP'; Next='WSLCONFIG_WRITTEN'}
        @{Phase='target_pending'; Intent='resume'; Action='VERIFY_TARGET'; Next='KERNEL_VERIFIED'}
        @{Phase='rollback_pending'; Intent='resume'; Action='ROLLBACK'; Next='rollback-kernel'}
        @{Phase='rollback_failed'; Intent='resume'; Action='WAIT_USER'; Next=''}
        @{Phase='rollback_failed'; Intent='rollback-kernel'; Action='ROLLBACK'; Next='rollback-kernel'}
        @{Phase='rolled_back'; Intent='resume'; Action='WAIT_USER'; Next=''}
        @{Phase='rolled_back'; Intent='retry-kernel'; Action='RUN_STEP'; Next='KERNEL_STAGED'}
    ) {
        $s = New-B3State 'FAILED:KERNEL_VERIFIED:KERNEL_NO_BINDER'; $s.wslconfig.switch.phase = $Phase
        $r = Invoke-B3Resume $s (New-B3Facts) $Intent
        $r.action | Should -Be $Action
        $r.step | Should -Be $Next
    }
    It 'resolves incomplete config write by <Relation> facts' -ForEach @(
        @{Relation='before'; Action='RUN_STEP'; Next='KERNEL_STAGED'}
        @{Relation='target'; Action='VERIFY_TARGET'; Next='KERNEL_VERIFIED'}
        @{Relation='foreign'; Action='REJECT'; Next=''}
    ) {
        $s = New-B3State 'KERNEL_STAGED'; $s.substate = 'wslconfig_writing'; $s.wslconfig.switch.phase = 'config_write_intent'
        $f = New-B3Facts; $f.config_relation = $Relation
        $r = Invoke-B3Resume $s $f
        $r.action | Should -Be $Action
        $r.step | Should -Be $Next
    }
    It 'does not repeat shutdown when previous shutdown failed' {
        $s = New-B3State 'FAILED:KERNEL_VERIFIED:KERNEL_SHUTDOWN_TIMEOUT'; $s.wslconfig.switch.phase = 'target_pending'
        $f = New-B3Facts; $f.shutdown_failed = $true
        (Invoke-B3Resume $s $f).action | Should -Be 'WAIT_REBOOT'
    }
    It 'returns traceable evidence revision and reason for the decision' {
        $r = Invoke-B3Resume (New-B3State 'WINAGENT_INSTALLED') (New-B3Facts)
        $r.evidence_revision | Should -Be 17
        $r.reason | Should -Not -BeNullOrEmpty
    }
}

Describe 'B3 bootstrap and clean-reinstall consume the same complete resume decision' {
    BeforeEach {
        $script:state = New-B3State 'WINAGENT_INSTALLED'
        $script:paths = Get-QtPaths -Root (Join-Path $TestDrive 'live')
        $script:StageRoot = Join-Path $TestDrive 'stage'
        $script:ConsumerFacts = New-B3Facts
        Mock Get-QtResumeFacts { $script:ConsumerFacts }
        Mock Write-QtLog { }
        Mock Get-QtLogPath { Join-Path $TestDrive 'fake.log' }
        Mock Write-QtInstallState { throw 'UNEXPECTED_STATE_WRITE' }
        Mock Get-QtCurrentUserSid { 'S-1-5-21-11-22-33-1001' }
        Mock Invoke-QtCleanReinstall { [pscustomobject]@{ Ok=$true; Resumed=$true; State=$script:state } }
        Mock -ModuleName QTrade.Native Invoke-QtProcess { throw 'FORBIDDEN_NATIVE' }
    }
    It '<Consumer> resumes images without rebinding the existing token' -ForEach @(@{Consumer='bootstrap'}, @{Consumer='clean-reinstall'}) {
        $r = Invoke-B3Consumer $Consumer
        $r.Ok | Should -BeTrue
        $r.Data.resume_step | Should -Be 'IMAGES_LOADED'
    }
    It '<Consumer> passes the full state, facts and intent to the shared resolver' -ForEach @(@{Consumer='bootstrap'}, @{Consumer='clean-reinstall'}) {
        # The current entry actually runs even when the candidate API is absent.
        if (Get-Command Resolve-QtResumeAction -ErrorAction SilentlyContinue) {
            Mock Resolve-QtResumeAction { [pscustomobject]@{action='WAIT_USER'; step=''; index=-1; return_step=''; reason='B3_SENTINEL'; evidence_revision=17} }
            $null = Invoke-B3Consumer $Consumer
            Should -Invoke Resolve-QtResumeAction -Times 1 -Exactly -ParameterFilter {
                $State.state -eq 'WINAGENT_INSTALLED' -and $null -ne $Facts -and $Intent -eq 'resume'
            }
        } else {
            $r = Invoke-B3Consumer $Consumer
            $r.Data.Contains('resume_action') | Should -BeTrue -Because 'Legacy consumers expose only a string and discard facts/intent.'
        }
    }
    It '<Consumer> honors completed checkpoint <Name> -> <Next>' -ForEach @(
        foreach ($consumer in @('bootstrap','clean-reinstall')) {
            foreach ($row in @(
                @('PRECHECK','PAYLOAD_STAGED'), @('PAYLOAD_STAGED','WSL_FEATURE'), @('WSL_FEATURE','WSL_MSI'),
                @('WSL_MSI','KERNEL_STAGED'), @('KERNEL_STAGED','WSLCONFIG_WRITTEN'), @('WSLCONFIG_WRITTEN','KERNEL_VERIFIED'),
                @('KERNEL_VERIFIED','DISTRO_IMPORTED'), @('DISTRO_IMPORTED','WINAGENT_INSTALLED'),
                @('WINAGENT_INSTALLED','IMAGES_LOADED'), @('IMAGES_LOADED','CLIENTS_CHECKED'),
                @('CLIENTS_CHECKED','SELFTEST_OK'), @('SELFTEST_OK','DONE'), @('DONE','')
            )) { @{Consumer=$consumer; Name=$row[0]; Next=$row[1]} }
        }
    ) {
        $script:state.state=$Name
        $r=Invoke-B3Consumer $Consumer
        $r.Ok | Should -BeTrue
        [string]$r.Data.resume_step | Should -Be $Next
        $r.Data.resume_index | Should -Be ([array]::IndexOf($script:Steps,$Next))
        $r.Data.resume_action | Should -Be $(if(-not $Next){'COMPLETE'}elseif($Next -eq 'KERNEL_VERIFIED'){'VERIFY_TARGET'}else{'RUN_STEP'})
        Should -Invoke Get-QtResumeFacts -Times 1 -Exactly -ParameterFilter { $State -eq $script:state -and $Paths.Root -eq $script:paths.Root }
    }
    It '<Consumer> does not turn rolled-back failure into another implicit verification' -ForEach @(@{Consumer='bootstrap'},@{Consumer='clean-reinstall'}) {
        $script:state.state='FAILED:KERNEL_VERIFIED:KERNEL_NO_BINDER'
        $script:state.wslconfig.switch.phase='rolled_back'
        $r=Invoke-B3Consumer $Consumer
        [string]$r.Data.resume_step | Should -BeNullOrEmpty
        $r.Data.resume_action | Should -Be 'WAIT_USER'
        $r.Data.resume_index | Should -Be -1
    }
    It '<Consumer> does not infer a successful config write from substate alone' -ForEach @(@{Consumer='bootstrap'},@{Consumer='clean-reinstall'}) {
        $script:state.state='KERNEL_STAGED'
        $script:state.substate='wslconfig_writing'
        $script:state.wslconfig.switch.phase='config_write_intent'
        $script:ConsumerFacts.config_relation='unknown'
        $r=Invoke-B3Consumer $Consumer
        # With no target hash/resource observation available, automatic target
        # verification is not authorized merely by this stale substate.
        [string]$r.Data.resume_step | Should -Not -Be 'KERNEL_VERIFIED'
        $r.Data.resume_action | Should -Be 'REJECT'
        $r.Data.resume_index | Should -Be -1
    }
    It '<Consumer> persists the return point before repairing missing image evidence' -ForEach @(@{Consumer='bootstrap'},@{Consumer='clean-reinstall'}) {
        $script:state.state='CLIENTS_CHECKED'
        $script:ConsumerFacts.images_complete=$false
        Mock Write-QtInstallState { }
        $r=Invoke-B3Consumer $Consumer
        $r.Data.resume_action | Should -Be 'RUN_STEP'
        $r.Data.resume_step | Should -Be 'IMAGES_LOADED'
        $r.Data.resume_index | Should -Be 8
        $r.Data.return_step | Should -Be 'SELFTEST_OK'
        Should -Invoke Write-QtInstallState -Times 1 -Exactly -ParameterFilter {$State.resume.return_step -eq 'SELFTEST_OK'}
    }
    It '<Consumer> rejects contradictory <Field> observation without a checkpoint write' -ForEach @(
        @{Consumer='bootstrap';Field='identity_matches'},@{Consumer='bootstrap';Field='package_matches'}
        @{Consumer='clean-reinstall';Field='identity_matches'},@{Consumer='clean-reinstall';Field='package_matches'}
    ) {
        $script:ConsumerFacts.$Field=$false
        $r=Invoke-B3Consumer $Consumer
        $r.Data.resume_action | Should -Be 'REJECT'
        $r.Data.resume_index | Should -Be -1
        [string]$r.Data.resume_step | Should -BeNullOrEmpty
        Should -Invoke Write-QtInstallState -Times 0 -Exactly
    }
    It '<Consumer> retries a failed PRECHECK instead of rejecting a known step' -ForEach @(@{Consumer='bootstrap'},@{Consumer='clean-reinstall'}) {
        $script:state.state='FAILED:PRECHECK:DISK_LOW'
        $r=Invoke-B3Consumer $Consumer
        $r.Data.resume_action | Should -Be 'RUN_STEP'
        $r.Data.resume_step | Should -Be 'PRECHECK'
    }
}
