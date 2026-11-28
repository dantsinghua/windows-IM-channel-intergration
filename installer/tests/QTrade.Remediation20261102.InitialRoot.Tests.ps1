# I3 protocol tests execute current Stage entry points, never missing APIs.
# External resource and ACL observations are fake; all disk bytes are tiny.
#requires -Version 5.1
BeforeAll {
    if(Test-Path -LiteralPath 'C:\ProgramData\QTrade'){throw 'PROTECTED_ROOT_EXISTS'}
    $modules=$env:QT_B3_I3_MODULES
    if(-not $modules){$modules=Join-Path $PSScriptRoot '..\engine\modules'}
    foreach($stageModuleName in @('Native','State','Stage','Acl')){
        Import-Module (Join-Path $modules ('QTrade.'+$stageModuleName+'.psm1')) -DisableNameChecking
    }
    . (Join-Path $PSScriptRoot 'QTrade.Remediation20261102.DirectoryFakes.ps1')
    function Save-I3Json($Path,$Value){
        if(-not ([IO.Path]::GetFullPath($Path)).StartsWith($script:Fixture+'\')){throw 'WRITE_ESCAPED_FIXTURE'}
        New-Item -ItemType Directory -Path (Split-Path -Parent $Path) -Force | Out-Null
        [IO.File]::WriteAllText($Path,($Value | ConvertTo-Json -Depth 20),[Text.UTF8Encoding]::new($false))
    }
    function Save-I3Journal {Save-I3Json $script:JournalPath $script:Journal}
    function New-I3State {
        $s=New-QtInstallState -PackageVersion '1.0.7'
        $s | Add-Member -NotePropertyName package_manifest_sha256 -NotePropertyValue $script:PackageHash
        $s.env | Add-Member -NotePropertyName install_user_sid -NotePropertyValue $script:Sid
        $s.distro.dir=Join-Path $script:Live 'wsl\distro';$s.distro.imported_at='2026-11-02T00:00:00Z'
        return $s
    }
    function New-I3Live([switch]$WithState){
        New-Item -ItemType Directory -Path $script:Live -Force | Out-Null
        $script:Journal.root_created_ticks=[string](Get-Item -LiteralPath $script:Live).CreationTimeUtc.Ticks
        Save-I3Journal
        Save-I3Json (Join-Path $script:Live '.qtrade-clean-owner.json') $script:Journal
        Save-I3Json (Join-Path $script:Stage 'install\clean-owner.json') $script:Journal
        if($WithState){Save-I3Json $script:StatePath (New-I3State)}
    }
    function Invoke-I3Old {Invoke-QtCleanReinstall -StageRoot $script:Stage -LiveRoot $script:Live -PackageVersion '1.0.7' -AcceptCleanReinstall $false}
    function Find-I3Old {
        Find-QtResumeStage -StageRoot $script:FreshStage -LiveRoot $script:Live -ManifestHash $script:PackageHash -InstallSid $script:Sid
    }
}
AfterAll {(Test-Path -LiteralPath 'C:\ProgramData\QTrade') | Should -BeFalse}

Describe 'I3 current recovery entry: narrow evidence, phase boundaries and discovery' {
    BeforeEach {
        $script:Fixture=Join-Path $TestDrive ([guid]::NewGuid().ToString('N'))
        $script:Stage=Join-Path $script:Fixture '11111111-1111-1111-1111-111111111111'
        $script:FreshStage=Join-Path $script:Fixture '22222222-2222-2222-2222-222222222222'
        $script:Live=Join-Path $script:Fixture 'live'
        $script:JournalPath=Join-Path $script:Stage 'install\clean-reinstall.json'
        $script:StatePath=Join-Path $script:Live 'install\install_state.json'
        New-Item -ItemType Directory -Path $script:FreshStage -Force | Out-Null
        $script:Sid='S-1-5-21-11-22-33-1001'
        $manifest=[pscustomobject]@{package_version='1.0.7';files=@();coredump_l2='D'}
        Save-I3Json (Join-Path $script:Stage 'install\manifest.json') $manifest
        $script:PackageHash=(Get-FileHash -LiteralPath (Join-Path $script:Stage 'install\manifest.json')).Hash.ToLowerInvariant()
        $script:Journal=[pscustomobject]@{phase='copying';package_version='1.0.7';manifest_sha256=$script:PackageHash
            install_sid=$script:Sid;live_root=$script:Live;cleanup_id=('a'*32);root_created_ticks='';old_state=$null;accepted=$false}
        Save-I3Journal
        $script:Effects=New-Object Collections.Generic.List[string]
        Initialize-B3DirectoryFakes -Root $script:Fixture
        $script:QueryFault='';$script:BadAcl=$false;$script:Reparse=$false;$script:FailPhase='';$script:StopAfterPhase=''
        $script:CopyChecks=$false;$script:PayloadAttempts=0
        $script:GoodAcl=[pscustomobject]@{AreAccessRulesProtected=$true;Access=@(
            foreach($acePair in @(@('S-1-5-32-544','FullControl'),@('S-1-5-18','FullControl'),@('S-1-5-32-545','ReadAndExecute'))){
                [pscustomobject]@{IdentityReference=[Security.Principal.SecurityIdentifier]::new($acePair[0]);FileSystemRights=[Security.AccessControl.FileSystemRights]$acePair[1]
                    InheritanceFlags=[Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit';AccessControlType=[Security.AccessControl.AccessControlType]::Allow}
            }
        )}
        Mock -ModuleName QTrade.Stage Get-QtCurrentUserSid {$script:Sid}
        Mock -ModuleName QTrade.Stage Invoke-QtPayloadVerify {[pscustomobject]@{Ok=$true;Entries=@()}}
        Mock -ModuleName QTrade.Stage Test-QtManifestCoredumpL2 {$true}
        Mock -ModuleName QTrade.Stage Set-QtInstallRootAcl {$script:Effects.Add('acl:'+$Path);[pscustomobject]@{Ok=$true;Problems=@()}}
        Mock -ModuleName QTrade.Stage Get-QtAcl {
            if($script:BadAcl -and $Path -eq $script:Live){return [pscustomobject]@{AreAccessRulesProtected=$false;Access=@()}}
            $script:GoodAcl
        }
        Mock -ModuleName QTrade.Stage Get-Item {
            param($LiteralPath)
            $item=Microsoft.PowerShell.Management\Get-Item -LiteralPath $LiteralPath -Force
            if($script:Reparse -and $LiteralPath -eq $script:Live){return [pscustomobject]@{FullName=$LiteralPath;PSIsContainer=$true;CreationTimeUtc=$item.CreationTimeUtc;Attributes=[IO.FileAttributes]'Directory,ReparsePoint'}}
            $item
        }
        Mock -ModuleName QTrade.Stage Invoke-QtSc {
            if($ScArgs[0] -ne 'qc'){throw 'FORBIDDEN_SERVICE_EFFECT'}
            if($script:QueryFault -eq 'service'){throw 'SERVICE_QUERY_UNKNOWN'}
            [pscustomobject]@{ExitCode=1060;TimedOut=$false;StdOut='';StdErr=''}
        }
        Mock -ModuleName QTrade.Stage Invoke-QtProcess {
            if([IO.Path]::GetFileName($FilePath) -ne 'powershell.exe'){throw 'FORBIDDEN_NATIVE'}
            if($script:QueryFault -eq 'task'){throw 'TASK_QUERY_UNKNOWN'}
            [pscustomobject]@{ExitCode=0;TimedOut=$false;StdOut='{"present":false,"multiple_actions":false}';StdErr=''}
        }
        Mock -ModuleName QTrade.Stage Get-QtRegisteredDistro {if($script:QueryFault -eq 'distro'){throw 'DISTRO_QUERY_UNKNOWN'};return ,@()}
        Mock -ModuleName QTrade.Stage Get-QtCim {if($script:QueryFault -eq 'process'){throw 'PROCESS_QUERY_UNKNOWN'};return @()}
        Mock -ModuleName QTrade.Stage Test-QtRegistryKey {if($script:QueryFault -eq 'registry'){throw 'REGISTRY_QUERY_UNKNOWN'};$false}
        Mock -ModuleName QTrade.Stage Get-QtEnvironmentPath {Join-Path $script:Fixture 'profile'}
        Mock -ModuleName QTrade.Stage Write-QtStageJournal {
            if($script:FailPhase -and $Journal.PSObject.Properties.Name -contains 'init_phase' -and $Journal.init_phase -eq $script:FailPhase){throw ('FAULT_INIT_'+$script:FailPhase)}
            $script:Effects.Add('journal')
            Save-I3Json $Path $Journal
            if($script:StopAfterPhase -and $Path -eq $script:JournalPath -and $Journal.init_phase -eq $script:StopAfterPhase){
                $script:StopAfterPhase=''
                throw 'FIXTURE_COMMITTED_INIT_PHASE'
            }
        }
        Mock -ModuleName QTrade.Stage Write-QtInstallState {$script:Effects.Add('state');Save-I3Json $Path $State}
        Mock -ModuleName QTrade.Stage Copy-Item {
            param($LiteralPath,$Destination)
            if(-not $Destination.StartsWith($script:Live+'\')){throw 'COPY_ESCAPED_FIXTURE'}
            $script:PayloadAttempts++
            if($script:CopyChecks){
                $saved=Get-Content -LiteralPath $script:JournalPath -Raw | ConvertFrom-Json
                if($saved.init_phase -ne 'published'){throw 'PAYLOAD_BEFORE_PUBLISHED'}
            }
            # Only this tiny manifest is ever copied; no payload assets exist.
            if($LiteralPath -ne (Join-Path $script:Stage 'install\manifest.json')){throw 'NO_LARGE_PAYLOAD_ALLOWED'}
            Microsoft.PowerShell.Management\Copy-Item -LiteralPath $LiteralPath -Destination $Destination
        }
        Mock -ModuleName QTrade.Stage Remove-QtItem {throw 'FORBIDDEN_ROOT_REMOVAL'}
        Mock -ModuleName QTrade.Stage Invoke-QtWsl {throw 'FORBIDDEN_WSL'}
        Mock -ModuleName QTrade.Native Invoke-QtProcess {throw 'FORBIDDEN_NATIVE'}
    }
    It 'allows trusted missing state with <Allowed> and no destructive reinstall' -ForEach @(
        @{Allowed='markers-only'},@{Allowed='empty-install'},@{Allowed='complete-state-tmp'}
    ) {
        New-I3Live
        if($Allowed -eq 'empty-install'){New-Item -ItemType Directory -Path (Split-Path -Parent $script:StatePath) | Out-Null}
        if($Allowed -eq 'complete-state-tmp'){Save-I3Json ($script:StatePath+'.tmp') (New-I3State)}
        $r=Invoke-I3Old
        $r.Ok | Should -BeTrue -Because $r.Reason
        $r.State.state | Should -Be 'PRECHECK'
        Should -Invoke -ModuleName QTrade.Stage Remove-QtItem -Times 0 -Exactly
    }
    It 'does not treat <BadState> as genuinely absent state' -ForEach @(@{BadState='empty'},@{BadState='json'},@{BadState='denied'}) {
        New-I3Live -WithState
        switch($BadState){
            'empty'{[IO.File]::WriteAllText($script:StatePath,'')}
            'json'{[IO.File]::WriteAllText($script:StatePath,'{bad')}
            'denied'{Mock -ModuleName QTrade.Stage Read-QtInstallState {throw 'STATE_ACCESS_DENIED'}}
        }
        (Invoke-I3Old).Ok | Should -BeFalse
        Should -Invoke -ModuleName QTrade.Stage Write-QtInstallState -Times 0 -Exactly
        @($script:Effects | Where-Object {$_ -eq ('acl:'+$script:Live)}).Count | Should -Be 0
    }
    It 'refuses an untrusted state temporary file with <Mismatch>' -ForEach @(
        @{Mismatch='sid'},@{Mismatch='hash'},@{Mismatch='truncated'}
    ) {
        New-I3Live
        $tmp=New-I3State
        if($Mismatch -eq 'sid'){$tmp.env.install_user_sid='S-1-5-21-11-22-33-2002'}
        if($Mismatch -eq 'hash'){$tmp.package_manifest_sha256='f'*64}
        Save-I3Json ($script:StatePath+'.tmp') $tmp
        if($Mismatch -eq 'truncated'){[IO.File]::WriteAllText(($script:StatePath+'.tmp'),'{')}
        (Invoke-I3Old).Ok | Should -BeFalse
        Should -Invoke -ModuleName QTrade.Stage Write-QtInstallState -Times 0 -Exactly
    }
    It 'rejects <Field> contradiction even with an otherwise valid partial state' -ForEach @(
        @{Field='manifest_sha256'},@{Field='install_sid'},@{Field='live_root'},@{Field='cleanup_id'},@{Field='root_created_ticks'},@{Field='package_version'}
    ) {
        New-I3Live -WithState
        $script:Journal.$Field='foreign';Save-I3Journal
        (Invoke-I3Old).Ok | Should -BeFalse
        Should -Invoke -ModuleName QTrade.Stage Write-QtInstallState -Times 0 -Exactly
    }
    It 'rejects changed marker identity instead of overwriting it' {
        New-I3Live -WithState
        $marker=Join-Path $script:Live '.qtrade-clean-owner.json'
        $bad=$script:Journal | ConvertTo-Json -Depth 20 | ConvertFrom-Json;$bad.cleanup_id='b'*32
        Save-I3Json $marker $bad
        $before=[IO.File]::ReadAllText($marker)
        (Invoke-I3Old).Ok | Should -BeFalse
        [IO.File]::ReadAllText($marker) | Should -Be $before
    }
    It 'rejects a widened live ACL before attempting to repair it' {
        New-I3Live -WithState;$script:BadAcl=$true
        (Invoke-I3Old).Ok | Should -BeFalse
        @($script:Effects | Where-Object {$_ -eq ('acl:'+$script:Live)}).Count | Should -Be 0
    }
    It 'rejects a reparse root before live writes' {
        New-I3Live -WithState;$script:Reparse=$true
        (Invoke-I3Old).Ok | Should -BeFalse
        Should -Invoke -ModuleName QTrade.Stage Write-QtInstallState -Times 0 -Exactly
    }
    It 'does not continue after unknown <Query> resource observation' -ForEach @(
        @{Query='service'},@{Query='task'},@{Query='distro'},@{Query='process'},@{Query='registry'}
    ) {
        New-I3Live -WithState;$script:QueryFault=$Query
        $r=Invoke-I3Old
        $r.Ok | Should -BeFalse
        $r.Reason | Should -Match 'QUERY_UNKNOWN'
        Should -Invoke -ModuleName QTrade.Stage Write-QtInstallState -Times 0 -Exactly
    }
    It 'discovers exactly one same-package journal without state' {
        New-I3Live
        (Find-I3Old) | Should -Be $script:JournalPath
    }
    It 'rejects two matching journals rather than picking the first' {
        New-I3Live
        $other=Join-Path $script:Fixture '33333333-3333-3333-3333-333333333333'
        Save-I3Json (Join-Path $other 'install\clean-reinstall.json') $script:Journal
        [IO.File]::Copy((Join-Path $script:Stage 'install\manifest.json'),(Join-Path $other 'install\manifest.json'))
        {Find-I3Old} | Should -Throw '*STAGE_RESUME_AMBIGUOUS*'
    }
    It 'does not resume an old package when current manifest bytes differ' {
        New-I3Live
        {Find-QtResumeStage -StageRoot $script:FreshStage -LiveRoot $script:Live -ManifestHash ('f'*64) -InstallSid $script:Sid} | Should -Throw '*STAGE_IDENTITY_MISMATCH*'
    }
    It 'does not recursively discover an unapproved nested journal' {
        New-I3Live
        $nested=Join-Path $script:Fixture 'nested'
        New-Item -ItemType Directory -Path $nested | Out-Null
        Move-Item -LiteralPath $script:Stage -Destination $nested
        {Find-I3Old} | Should -Throw '*CLEAN_RECOVERY_EVIDENCE_MISSING*'
    }
    It 'fails before success when initialization phase <Phase> cannot persist' -ForEach @(
        @{Phase='intent'},@{Phase='building'},@{Phase='ready'},@{Phase='publish_intent'},@{Phase='published'}
    ) {
        $script:Journal | Add-Member -NotePropertyMembers @{init_protocol=1;init_phase='intent';candidate_path=(Join-Path $script:Stage ('initial-'+$script:Journal.cleanup_id))}
        Save-I3Journal;$script:FailPhase=$Phase
        $r=Invoke-I3Old
        $r.Ok | Should -BeFalse
        $r.Reason | Should -Be ('FAULT_INIT_'+$Phase)
        if($Phase -ne 'published'){(Test-Path -LiteralPath $script:Live) | Should -BeFalse}
        Should -Invoke -ModuleName QTrade.Stage Remove-QtItem -Times 0 -Exactly
    }
    It 'does not enter payload copy before durable published from <Phase>' -ForEach @(
        @{Phase='intent'},@{Phase='building'},@{Phase='ready'},@{Phase='publish_intent'}
    ) {
        $script:Journal | Add-Member -NotePropertyMembers @{init_protocol=1;init_phase='intent';candidate_path=(Join-Path $script:Stage ('initial-'+$script:Journal.cleanup_id))}
        Save-I3Journal;$script:StopAfterPhase=$Phase
        $interrupted=Invoke-I3Old
        $interrupted.Ok | Should -BeFalse
        $interrupted.Reason | Should -Be 'FIXTURE_COMMITTED_INIT_PHASE'
        (Get-Content -LiteralPath $script:JournalPath -Raw | ConvertFrom-Json).init_phase | Should -Be $Phase
        $script:CopyChecks=$true
        $r=Invoke-I3Old
        $r.Reason | Should -Not -Be 'PAYLOAD_BEFORE_PUBLISHED'
        $r.Ok | Should -BeTrue -Because $r.Reason
    }
    It 'rejects <Conflict> publication evidence instead of completing the legacy copy path' -ForEach @(
        @{Conflict='source-id'},@{Conflict='parent-id'},@{Conflict='different-volume'},@{Conflict='target-occupied'}
    ) {
        if($Conflict -eq 'target-occupied'){New-I3Live -WithState}
        $candidate=Join-Path $script:Fixture 'candidate'
        New-Item -ItemType Directory -Path $candidate | Out-Null
        [IO.File]::WriteAllText((Join-Path $candidate 'keep.txt'),'candidate-must-survive')
        $script:Journal | Add-Member -NotePropertyMembers @{init_protocol=1;init_phase='publish_intent';candidate_path=$candidate
            parent_volume_serial='volume-a';candidate_volume_serial='volume-a';parent_file_id='old-parent';candidate_file_id='old-source';initial_state_sha256=('c'*64);marker_sha256=('d'*64)}
        if($Conflict -eq 'different-volume'){$script:Journal.candidate_volume_serial='volume-b'}
        Save-I3Journal
        (Invoke-I3Old).Ok | Should -BeFalse
        [IO.File]::ReadAllText((Join-Path $candidate 'keep.txt')) | Should -Be 'candidate-must-survive'
        Should -Invoke -ModuleName QTrade.Stage Remove-QtItem -Times 0 -Exactly
    }
}
