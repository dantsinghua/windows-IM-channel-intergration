# B3 I3: tiny TestDrive roots, fake OS facts, no installed assets or ACL changes.
# These tests prove legacy entry behavior, not NTFS handle publication safety.
#requires -Version 5.1
BeforeAll {
    if (Test-Path -LiteralPath 'C:\ProgramData\QTrade') { throw 'PROTECTED_ROOT_EXISTS' }
    $modules=$env:QT_B3_I3_MODULES
    if(-not $modules){$modules=Join-Path $PSScriptRoot '..\engine\modules'}
    Import-Module (Join-Path $modules 'QTrade.Native.psm1') -Force -DisableNameChecking
    Import-Module (Join-Path $modules 'QTrade.State.psm1') -Force -DisableNameChecking
    Import-Module (Join-Path $modules 'QTrade.Stage.psm1') -Force -DisableNameChecking
    . (Join-Path $PSScriptRoot 'QTrade.Remediation20261102.DirectoryFakes.ps1')
    function Write-B3Json($Path, $Value) {
        New-Item -ItemType Directory -Path (Split-Path -Parent $Path) -Force | Out-Null
        [IO.File]::WriteAllText($Path, ($Value | ConvertTo-Json -Depth 20), [Text.UTF8Encoding]::new($false))
    }
    function Save-B3Journal {
        Write-B3Json (Join-Path $script:Stage 'install\clean-reinstall.json') $script:Journal
    }
    function Invoke-B3Stage {
        Invoke-QtCleanReinstall -StageRoot $script:Stage -LiveRoot $script:Live -PackageVersion '1.0.7' -AcceptCleanReinstall $false
    }
    function New-B3LiveEvidence {
        New-Item -ItemType Directory -Path (Join-Path $script:Live 'install') -Force | Out-Null
        $script:Journal.root_created_ticks=[string](Get-Item -LiteralPath $script:Live).CreationTimeUtc.Ticks
        Save-B3Journal
        Write-B3Json (Join-Path $script:Live '.qtrade-clean-owner.json') $script:Journal
        Write-B3Json (Join-Path $script:Stage 'install\clean-owner.json') $script:Journal
    }
}
AfterAll { (Test-Path -LiteralPath 'C:\ProgramData\QTrade') | Should -BeFalse }

Describe 'B3 trusted copying recovery and initialization persistence boundaries' {
    BeforeEach {
        $base=Join-Path $TestDrive ([guid]::NewGuid().ToString('N'))
        $script:Stage=Join-Path $base '11111111-1111-1111-1111-111111111111'
        $script:Live=Join-Path $base 'live'
        $script:Sid='S-1-5-21-11-22-33-1001'
        $script:Effects=New-Object Collections.Generic.List[string]
        $script:Fault=''
        $script:Resource=''
        $script:Manifest=[pscustomobject]@{package_version='1.0.7'; coredump_l2='D'; files=@()}
        Write-B3Json (Join-Path $script:Stage 'install\manifest.json') $script:Manifest
        $script:Hash=(Get-FileHash -LiteralPath (Join-Path $script:Stage 'install\manifest.json')).Hash.ToLowerInvariant()
        $script:Journal=[pscustomobject]@{
            manifest_sha256=$script:Hash; package_version='1.0.7'; install_sid=$script:Sid; live_root=$script:Live
            phase='copying'; old_state=$null; accepted=$false; cleanup_id=('1'*32); root_created_ticks=''
        }
        Save-B3Journal
        Initialize-B3DirectoryFakes -Root $base
        Mock -ModuleName QTrade.Stage Invoke-QtPayloadVerify { [pscustomobject]@{Ok=$true; Entries=@()} }
        Mock -ModuleName QTrade.Stage Test-QtManifestCoredumpL2 { $true }
        Mock -ModuleName QTrade.Stage Get-QtCurrentUserSid { $script:Sid }
        Mock -ModuleName QTrade.Stage Set-QtInstallRootAcl {
            $script:Effects.Add(('acl:'+$Path))
            [pscustomobject]@{Ok=$true; Problems=@()}
        }
        Mock -ModuleName QTrade.Stage Get-QtAcl { [pscustomobject]@{Access=@()} }
        Mock -ModuleName QTrade.Stage Test-QtInstallRootAcl { [pscustomobject]@{Ok=$true} }
        Mock -ModuleName QTrade.Stage Get-QtCleanOwnership {
            if($script:Resource -eq 'unknown'){throw 'RESOURCE_QUERY_UNKNOWN'}
            [pscustomobject]@{Exists=(Test-Path -LiteralPath $script:Live); Service=($script:Resource -eq 'service')
                Task=($script:Resource -eq 'task'); Distros=@($(if($script:Resource -eq 'distro'){'foreign'}))
                Processes=@($(if($script:Resource -eq 'process'){'foreign'})); UninstallKey=''; ConfigText=$null}
        }
        # Writes are limited to this case's tiny paths. Persistence faults leave
        # the real preceding bytes in place for the next call to inspect.
        Mock -ModuleName QTrade.Stage Write-QtStageJournal {
            if (-not $Path.StartsWith((Split-Path -Parent $script:Stage)+'\')) { throw 'WRITE_ESCAPED_FIXTURE' }
            if ($script:Fault -eq 'root-identity' -and $Path.EndsWith('clean-reinstall.json') -and
                $Journal.init_phase -eq 'building' -and $Journal.candidate_file_id -and $Journal.root_created_ticks) { throw 'FAULT_ROOT_IDENTITY' }
            if ($script:Fault -eq 'live-marker' -and $Path.EndsWith('.qtrade-clean-owner.json')) { throw 'FAULT_LIVE_MARKER' }
            if ($script:Fault -eq 'stage-marker' -and $Path.EndsWith('\clean-owner.json')) { throw 'FAULT_STAGE_MARKER' }
            $script:Effects.Add(('journal:'+$Path))
            [IO.File]::WriteAllText($Path, ($Journal | ConvertTo-Json -Depth 20), [Text.UTF8Encoding]::new($false))
        }
        Mock -ModuleName QTrade.Stage Write-QtInstallState {
            if ($script:Fault -eq 'initial-state') { throw 'FAULT_INITIAL_STATE' }
            $script:Effects.Add('state')
            Write-B3Json $Path $State
        }
        Mock -ModuleName QTrade.Stage Invoke-QtProcess { throw 'FORBIDDEN_NATIVE' }
        Mock -ModuleName QTrade.Stage Invoke-QtWsl { throw 'FORBIDDEN_WSL' }
        Mock -ModuleName QTrade.Stage Invoke-QtSc { throw 'FORBIDDEN_SCM' }
        Mock -ModuleName QTrade.Stage Get-QtCim { throw 'FORBIDDEN_CIM' }
        Mock -ModuleName QTrade.Stage Get-QtRegisteredDistro { throw 'FORBIDDEN_DISTRO_QUERY' }
        Mock -ModuleName QTrade.Stage Get-QtEnvironmentPath { throw 'FORBIDDEN_HOST_PATH' }
        Mock -ModuleName QTrade.Stage Remove-QtItem { throw 'FORBIDDEN_REMOVAL' }
        Mock -ModuleName QTrade.Native Invoke-QtProcess { throw 'FORBIDDEN_NATIVE' }
    }
    It 'recovers genuinely missing state from consistent journal and marker without clean consent' {
        New-B3LiveEvidence
        $r=Invoke-B3Stage
        $r.Ok | Should -BeTrue -Because $r.Reason
        $r.State.state | Should -Be 'PRECHECK'
        $r.State.env.install_user_sid | Should -Be $script:Sid
        Should -Invoke -ModuleName QTrade.Stage Remove-QtItem -Times 0 -Exactly
    }
    It 'does not confuse <Corruption> with missing state' -ForEach @(@{Corruption='empty'},@{Corruption='json'},@{Corruption='denied'}) {
        New-B3LiveEvidence
        $path=Join-Path $script:Live 'install\install_state.json'
        if($Corruption -eq 'empty'){[IO.File]::WriteAllText($path,'')}
        if($Corruption -eq 'json'){[IO.File]::WriteAllText($path,'{broken')}
        if($Corruption -eq 'denied'){ Mock -ModuleName QTrade.Stage Read-QtInstallState { throw 'STATE_ACCESS_DENIED' } }
        $r=Invoke-B3Stage
        $r.Ok | Should -BeFalse
        @($script:Effects | Where-Object { $_ -eq ('acl:'+$script:Live) -or $_ -eq 'state' }).Count | Should -Be 0
    }
    It 'rejects mismatched <Field> without changing the live root' -ForEach @(
        @{Field='manifest_sha256'},@{Field='install_sid'},@{Field='live_root'},@{Field='cleanup_id'},@{Field='root_created_ticks'}
    ) {
        New-B3LiveEvidence
        $script:Journal.$Field='foreign'
        Save-B3Journal
        $r=Invoke-B3Stage
        $r.Ok | Should -BeFalse
        @($script:Effects | Where-Object { $_ -eq ('acl:'+$script:Live) -or $_ -eq 'state' }).Count | Should -Be 0
    }
    It 'refuses <Resource> evidence instead of initializing over resources' -ForEach @(
        @{Resource='service'},@{Resource='task'},@{Resource='distro'},@{Resource='process'},@{Resource='unknown'}
    ) {
        New-B3LiveEvidence
        $script:Resource=$Resource
        $r=Invoke-B3Stage
        $r.Ok | Should -BeFalse
        Should -Invoke -ModuleName QTrade.Stage Write-QtInstallState -Times 0 -Exactly
    }
    It 'refuses extra root contents without deleting or changing their bytes' {
        New-B3LiveEvidence
        $extra=Join-Path $script:Live 'unknown.db'
        [IO.File]::WriteAllText($extra,'keep-this')
        (Invoke-B3Stage).Ok | Should -BeFalse
        [IO.File]::ReadAllText($extra) | Should -Be 'keep-this'
        Should -Invoke -ModuleName QTrade.Stage Remove-QtItem -Times 0 -Exactly
    }
    It 'leaves no partially initialized live root after <Boundary> persistence failure' -ForEach @(
        @{Boundary='root-identity'},@{Boundary='live-marker'},@{Boundary='stage-marker'},@{Boundary='initial-state'}
    ) {
        $script:Fault=$Boundary
        $r=Invoke-B3Stage
        $r.Ok | Should -BeFalse
        $r.Reason | Should -Match '^FAULT_'
        # A complete candidate may be retained. An incomplete live root must
        # never be published; deleting a bad live root is not an accepted fix.
        (Test-Path -LiteralPath $script:Live) | Should -BeFalse
        Should -Invoke -ModuleName QTrade.Stage Remove-QtItem -Times 0 -Exactly
    }
    It 'a successful publication starts with a complete small root before payload copy' {
        Mock -ModuleName QTrade.Stage Copy-Item {
            $journal=Get-Content -LiteralPath (Join-Path $script:Stage 'install\clean-reinstall.json') -Raw | ConvertFrom-Json
            $journal.init_protocol | Should -Be 1
            $journal.init_phase | Should -Be 'published'
            (Test-Path -LiteralPath (Join-Path $script:Live '.qtrade-clean-owner.json')) | Should -BeTrue
            (Test-Path -LiteralPath (Join-Path $script:Live 'install\install_state.json')) | Should -BeTrue
        }
        $r=Invoke-B3Stage
        $r.Ok | Should -BeTrue -Because $r.Reason
    }
    It 'refuses ambiguous initialization evidence at <Case> without publishing or merging' -ForEach @(
        @{Case='orphan-candidate'; InitPhase='intent'; Candidate=$true; LiveExists=$false}
        @{Case='unknown-building-content'; InitPhase='building'; Candidate=$true; LiveExists=$false}
        @{Case='incomplete-ready'; InitPhase='ready'; Candidate=$true; LiveExists=$false}
        @{Case='both-missing'; InitPhase='publish_intent'; Candidate=$false; LiveExists=$false}
        @{Case='both-present'; InitPhase='publish_intent'; Candidate=$true; LiveExists=$true}
        @{Case='published-identity-changed'; InitPhase='published'; Candidate=$false; LiveExists=$true}
    ) {
        $candidatePath=Join-Path (Split-Path -Parent $script:Live) ('initial-'+$script:Journal.cleanup_id)
        $script:Journal | Add-Member -NotePropertyMembers @{
            init_protocol=1; init_phase=$InitPhase; candidate_path=$candidatePath
            parent_volume_serial='test-volume'; parent_file_id='parent-1'
            candidate_volume_serial='test-volume'; candidate_file_id='unproven-candidate'
            initial_state_sha256=('a'*64); marker_sha256=('b'*64)
        }
        if($Case -eq 'orphan-candidate'){ $script:Journal.candidate_file_id='' }
        if($Candidate){
            New-Item -ItemType Directory -Path $candidatePath | Out-Null
            [IO.File]::WriteAllText((Join-Path $candidatePath 'unknown.txt'),'keep-candidate')
        }
        if($LiveExists){
            New-B3LiveEvidence
            $s=New-QtInstallState -PackageVersion '1.0.7'
            $s | Add-Member -NotePropertyName package_manifest_sha256 -NotePropertyValue $script:Hash
            $s.env | Add-Member -NotePropertyName install_user_sid -NotePropertyValue $script:Sid
            Write-B3Json (Join-Path $script:Live 'install\install_state.json') $s
        }
        Save-B3Journal
        $r=Invoke-B3Stage
        $r.Ok | Should -BeFalse -Because ('Ambiguous initialization must be preserved: '+$Case)
        Should -Invoke -ModuleName QTrade.Stage Remove-QtItem -Times 0 -Exactly
        Should -Invoke -ModuleName QTrade.Stage Write-QtInstallState -Times 0 -Exactly
        if($Candidate){[IO.File]::ReadAllText((Join-Path $candidatePath 'unknown.txt')) | Should -Be 'keep-candidate'}
        if(-not $LiveExists){(Test-Path -LiteralPath $script:Live) | Should -BeFalse}
    }
}

Describe 'B3 actual old ownership entry refuses an unknown empty root' {
    BeforeEach {
        Mock -ModuleName QTrade.Stage Invoke-QtSc { throw 'NO_RESOURCE_QUERY_WITHOUT_OWNER' }
        Mock -ModuleName QTrade.Stage Set-QtInstallRootAcl { throw 'NO_ACL_LAUNDERING' }
        Mock -ModuleName QTrade.Native Invoke-QtProcess { throw 'FORBIDDEN_NATIVE' }
    }
    It 'does not treat an empty existing directory as ownership proof' {
        $root=Join-Path $TestDrive 'unknown-root'
        New-Item -ItemType Directory -Path $root | Out-Null
        { Get-QtCleanOwnership -LiveRoot $root -InstalledState $null -InstallSid 'S-1-5-21-11-22-33-1001' } | Should -Throw '*INSTALL_OWNERSHIP_UNKNOWN*'
        Should -Invoke -ModuleName QTrade.Stage Invoke-QtSc -Times 0 -Exactly
        Should -Invoke -ModuleName QTrade.Stage Set-QtInstallRootAcl -Times 0 -Exactly
        (Test-Path -LiteralPath $root) | Should -BeTrue
    }
}
