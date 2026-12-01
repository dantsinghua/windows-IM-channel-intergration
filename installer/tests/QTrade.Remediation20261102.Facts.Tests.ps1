# Real resume collector, real local bytes, synthetic OS observations only.
# No helper implementing a product completeness decision is mocked.
#requires -Version 5.1
BeforeAll {
    if(Test-Path -LiteralPath 'C:\ProgramData\QTrade'){throw 'PROTECTED_ROOT_EXISTS'}
    $script:Engine=$env:QT_B3_ENGINE_ROOT
    if(-not $script:Engine){$script:Engine=Join-Path $PSScriptRoot '..\engine'}
    foreach($module in @('Native','State','Payload','Preflight','Wsl','Kernel','Distro','WinAgent','Acl')){
        Import-Module (Join-Path $script:Engine ('modules\QTrade.'+$module+'.psm1')) -DisableNameChecking -Force:($module -eq 'State')
    }
    # Preload the same dependencies the collector imports, so mocks belong to
    # the real module scope before its first invocation.
    & (Get-Module QTrade.State) {
        param($directory)
        foreach($module in @('Payload','Preflight','Wsl','Kernel','Distro','WinAgent','Acl')){
            Import-Module (Join-Path $directory ('QTrade.'+$module+'.psm1')) -DisableNameChecking
        }
    } (Join-Path $script:Engine 'modules')
    function Write-FactsFile($Path,[string]$Text){
        if(-not $Path.StartsWith($script:Fixture+'\')){throw 'WRITE_OUTSIDE_FIXTURE'}
        New-Item -ItemType Directory -Path (Split-Path -Parent $Path) -Force | Out-Null
        [IO.File]::WriteAllText($Path,$Text,[Text.UTF8Encoding]::new($false))
        return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
    }
    function Save-FactsManifest {
        $hash=Write-FactsFile $script:Paths.Manifest ($script:Manifest | ConvertTo-Json -Depth 20)
        $script:State.env.package_manifest_sha256=$hash
        foreach($step in @('DISTRO_IMPORTED','WINAGENT_INSTALLED','IMAGES_LOADED')){
            $script:State.resume.step_evidence[$step].package_hash=$hash
        }
    }
    function Invoke-FactsGuest([string[]]$Arguments){
        $command=$Arguments -join ' '
        $script:Probes.Add($command)
        $stdout=''; $code=0; $timedOut=$false
        if($Arguments -contains '--networking-mode'){$stdout=$script:NetworkMode}
        elseif($Arguments -contains '--running'){$stdout=$script:Running}
        elseif($Arguments -contains 'uname'){$stdout=$script:Uname}
        elseif($Arguments -contains '/etc/qtrade/.imported'){$stdout=$script:Imported}
        elseif($Arguments -contains '/etc/qtrade/install.env'){$stdout=$script:GuestEnv}
        elseif($command -match 'stat -c %a:%u'){$stdout=$script:TokenFingerprint+'  /etc/qtrade/winagent.token';$code=$script:TokenExit}
        elseif($command -match 'async def probe'){$stdout=$script:Bound}
        elseif($command -match 'systemctl is-active'){$stdout=$script:Agent;$code=$script:AgentExit}
        elseif($command -match 'docker network inspect'){$stdout=$script:Bridge}
        elseif($command -match 'docker images --format'){$stdout=$script:ImageRefs -join "`n"}
        elseif($Arguments -contains 'sha256sum'){
            $p=$Arguments[-1]
            if(-not $script:GuestHashes.ContainsKey($p)){throw 'UNEXPECTED_GUEST_HASH'}
            $stdout=$script:GuestHashes[$p]+'  '+$p
        }
        elseif($command -match 'tarfile.open'){
            $ref=$Arguments[-1]
            if(-not $script:ArchiveIds.ContainsKey($ref)){throw 'UNEXPECTED_ARCHIVE_ID'}
            $stdout=$script:ArchiveIds[$ref]
        }
        elseif($command -match 'docker image inspect'){
            $offset=[array]::IndexOf($Arguments,'inspect')
            $ref=$Arguments[$offset+1]
            if(-not $script:ImageIds.ContainsKey($ref)){throw 'UNEXPECTED_IMAGE_ID'}
            $stdout=$script:ImageIds[$ref]
        }
        else {throw ('UNEXPECTED_GUEST_PROBE: '+$command)}
        if($script:GuestFault -and $command -match $script:GuestFault){$code=1;$timedOut=$true}
        [pscustomobject]@{ExitCode=$code;TimedOut=$timedOut;StdOut=$stdout;StdErr='';DurationMs=1}
    }
    function Read-Facts { Get-QtResumeFacts -State $script:State -Paths $script:Paths }
    function New-FactsFirewallRule {
        # Local in-memory CIM object only. No New-CimInstance or CIM session.
        $null=Get-Command Get-NetFirewallRule
        $rule=[Microsoft.Management.Infrastructure.CimInstance]::new('MSFT_NetFirewallRule','root/standardcimv2')
        foreach($pair in @(@('Enabled',[uint16]1),@('Action',[uint16]2),@('Direction',[uint16]1),@('Profiles',[uint16]0),
            @('InstanceID','QTrade-WinAgent-17610-from-WSL'),@('DisplayName','QTrade-WinAgent-17610-from-WSL'))){
            $rule.CimInstanceProperties.Add([Microsoft.Management.Infrastructure.CimProperty]::Create($pair[0],$pair[1],[Microsoft.Management.Infrastructure.CimFlags]::None))
        }
        return $rule
    }
}
AfterAll {(Test-Path -LiteralPath 'C:\ProgramData\QTrade') | Should -BeFalse}

Describe 'B3 actual resume facts from observed bytes and resources' {
    BeforeEach {
        $script:Fixture=Join-Path $TestDrive ([guid]::NewGuid().ToString('N'))
        $script:Paths=Get-QtPaths -Root (Join-Path $script:Fixture 'live')
        $script:State=New-QtInstallState -PackageVersion '1.0.7'
        $script:State.state='CLIENTS_CHECKED'
        $script:Sid='S-1-5-21-11-22-33-1001'
        $script:State.env | Add-Member -Force -NotePropertyMembers @{
            install_user_sid=$script:Sid; package_manifest_sha256=''; wslconfig_path=(Join-Path $script:Fixture '.wslconfig'); docker_cidr='10.213.0.0/16'; wsl_cidr='192.168.10.0/24'
        }
        $script:State.resume | Add-Member -Force -NotePropertyMembers @{contract_version=1;revision=17;return_step='';step_evidence=@{}}
        $script:State.wslconfig | Add-Member -Force -NotePropertyName switch -NotePropertyValue ([pscustomobject]@{
            phase='target_verified';boot_id='2026-11-01T00:00:00.0000000Z';original_failure='';config_before_hash='';config_after_hash=''
        })
        $kernelPath=Join-Path $script:Paths.Kernel 'bzImage-6.6'
        $kernelHash=Write-FactsFile $kernelPath 'small-kernel-never-booted'
        $rootfsHash=Write-FactsFile (Join-Path $script:Paths.Wsl 'rootfs.tar') 'small-rootfs-never-imported'
        $svc=Join-Path $script:Paths.WinAgent 'app\qtrade-winagent-svc.exe'
        $svcHash=Write-FactsFile $svc 'small-service-never-executed'
        $redHash=Write-FactsFile (Join-Path $script:Fixture 'redroid.tar') 'small-redroid-archive-observation'
        $napHash=Write-FactsFile (Join-Path $script:Fixture 'napcat.tar') 'small-napcat-archive-observation'
        $redId='sha256:'+(Write-FactsFile (Join-Path $script:Fixture 'redroid.config.json') '{"fixture":"redroid"}')
        $napId='sha256:'+(Write-FactsFile (Join-Path $script:Fixture 'napcat.config.json') '{"fixture":"napcat"}')
        $script:ImageRefs=@('redroid/redroid:test','mlikiowa/napcat-docker:test')
        $script:ArchiveIds=@{$script:ImageRefs[0]=$redId;$script:ImageRefs[1]=$napId}
        $script:ImageIds=@{$script:ImageRefs[0]=$redId;$script:ImageRefs[1]=$napId}
        $script:GuestHashes=@{'/fixture/redroid.tar'=$redHash;'/fixture/napcat.tar'=$napHash;'/opt/qtrade/tool'=('d'*64)}
        $script:Manifest=[pscustomobject]@{package_version='1.0.7';files=@(
            [pscustomobject]@{path='kernel/bzImage-6.6';sha256=$kernelHash;version='6.6.123.2-binder'}
            [pscustomobject]@{path='wsl/rootfs.tar';sha256=$rootfsHash}
            [pscustomobject]@{path='winagent/app/qtrade-winagent-svc.exe';sha256=$svcHash}
        );rootfs_contents=[pscustomobject]@{
            rootfs_version='rootfs-fixture-1'
            redroid_image=[pscustomobject]@{ref=$script:ImageRefs[0];tar='/fixture/redroid.tar';sha256=$redHash}
            napcat_image=[pscustomobject]@{ref=$script:ImageRefs[1];tar='/fixture/napcat.tar';sha256=$napHash}
            tool=[pscustomobject]@{path='/opt/qtrade/tool';sha256=('d'*64)}
        }}
        New-Item -ItemType Directory -Path $script:Paths.Distro -Force | Out-Null
        $script:State.distro.dir=$script:Paths.Distro;$script:State.distro.imported_at='2026-11-01T00:00:00Z'
        $script:TokenFingerprint='e'*64
        foreach($evidenceStep in @('DISTRO_IMPORTED','WINAGENT_INSTALLED','IMAGES_LOADED')){
            $script:State.resume.step_evidence[$evidenceStep]=[pscustomobject]@{
                attempt_id='attempt-1';started_at='2026-11-01T00:00:00Z';completed_at='2026-11-01T00:01:00Z';package_hash=''
                identity=[pscustomobject]@{};checks=[pscustomobject]@{}
            }
        }
        $script:State.resume.step_evidence.DISTRO_IMPORTED.identity=[pscustomobject]@{
            name='qtrade';directory=$script:Paths.Distro;directory_created_ticks=(Get-Item -LiteralPath $script:Paths.Distro).CreationTimeUtc.Ticks;rootfs_hash=$rootfsHash
        }
        $script:State.resume.step_evidence.WINAGENT_INSTALLED.identity=[pscustomobject]@{token_fingerprint=$script:TokenFingerprint}
        $script:State.resume.step_evidence.WINAGENT_INSTALLED.checks=[pscustomobject]@{token_bound=$true;firewall='created'}
        $script:State.firewall_rules='created'
        Save-FactsManifest
        $line=Format-QtKernelLine -KernelPath $kernelPath
        $null=Write-FactsFile $script:State.env.wslconfig_path ("[wsl2]`r`n"+$line+"`r`nmemory=7GB`r`n")
        $script:State.wslconfig.switch.config_after_hash=Get-QtTextSha256 ([IO.File]::ReadAllText($script:State.env.wslconfig_path))
        $null=Write-FactsFile $script:Paths.KernelPtr (@{sha256=$kernelHash;verified_at='2026-11-01T00:01:00Z'} | ConvertTo-Json)
        $script:GuestEnv='FIXTURE_BINDING=never-a-real-token'
        $null=Write-FactsFile (Join-Path $script:Paths.Install 'install.env') $script:GuestEnv
        $script:Service=[pscustomobject]@{PathName=(@($svc,'--service','--root',$script:Paths.WinAgent,'--install-user-sid',$script:Sid)|ForEach-Object{ConvertTo-QtProcessArgument $_}) -join ' ';StartName='LocalSystem';State='Running'}
        $script:Acl=[pscustomobject]@{AreAccessRulesProtected=$true;Access=@(
            foreach($pair in @(@('S-1-5-32-544','FullControl'),@('S-1-5-18','FullControl'),@('S-1-5-32-545','ReadAndExecute'))){
                [pscustomobject]@{IdentityReference=[Security.Principal.SecurityIdentifier]::new($pair[0]);FileSystemRights=[Security.AccessControl.FileSystemRights]$pair[1];InheritanceFlags=[Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit';AccessControlType=[Security.AccessControl.AccessControlType]::Allow}
            }
        )}
        $script:RegisteredPath=$script:Paths.Distro;$script:RegistryFault=$false;$script:RunOnce=$null
        $script:Running='qtrade';$script:Uname='6.6.123.2-binder';$script:TokenExit=0;$script:Bound='BOUND';$script:Agent='active';$script:AgentExit=0
        $script:Bridge='10.213.0.0/24';$script:Routes=@('192.168.10.0/24');$script:GuestFault=''
        $script:Imported='{"package_version":"1.0.7","rootfs_version":"rootfs-fixture-1","imported_at":"2026-11-01T00:00:00Z"}'
        $script:Probes=New-Object Collections.Generic.List[string]
        $script:Firewall=New-FactsFirewallRule
        $script:FirewallPort='17610';$script:FirewallRemote='192.168.10.0/24'
        $script:FirewallProgram=$svc;$script:FirewallAlias='vEthernet (WSL fixture)'
        $script:NetworkMode='nat'
        $script:ObservedIPs=@([pscustomobject]@{IPAddress='192.168.10.4';PrefixLength=24;InterfaceAlias='vEthernet (WSL fixture)';InterfaceIndex=17})
        $script:RuleReads=New-Object Collections.Generic.List[object]
        Mock -ModuleName QTrade.State Get-QtCurrentUserSid {$script:Sid}
        Mock -ModuleName QTrade.State Get-QtAcl {$script:Acl}
        Mock -ModuleName QTrade.State Get-QtCim {
            if($ClassName -eq 'Win32_OperatingSystem'){return [pscustomobject]@{LastBootUpTime=[datetime]'2026-11-02T00:00:00Z'}}
            if($ClassName -eq 'Win32_Service'){return $script:Service}
            throw 'UNEXPECTED_CIM'
        }
        Mock -ModuleName QTrade.State Get-QtRegistryValue {if($script:RegistryFault){throw 'REGISTRY_UNKNOWN'}; $script:RunOnce}
        Mock -ModuleName QTrade.Preflight Test-QtRegistryKey {if($script:RegistryFault){throw 'REGISTRY_UNKNOWN'}; $true}
        Mock -ModuleName QTrade.Preflight Get-QtRegistrySubKeyName {,'fixture-guid'}
        Mock -ModuleName QTrade.Preflight Get-QtRegistryValue {
            switch($Name){'DefaultDistribution'{'fixture-guid'};'DistributionName'{'qtrade'};'Version'{2};'BasePath'{$script:RegisteredPath};default{throw 'UNEXPECTED_REGISTRY_READ'}}
        }
        Mock -ModuleName QTrade.State Invoke-QtWsl {Invoke-FactsGuest $WslArgs}
        Mock -ModuleName QTrade.Distro Invoke-QtWsl {Invoke-FactsGuest $WslArgs}
        Mock -ModuleName QTrade.State Get-NetFirewallRule {
            param($Name,$DisplayName,$PolicyStore)
            $script:RuleReads.Add([pscustomobject]@{Name=$Name;DisplayName=$DisplayName;PolicyStore=$PolicyStore})
            if(-not $Name -and -not $DisplayName){throw 'UNBOUNDED_RULE_QUERY'}
            if($Name -and @($Name) -notcontains [string]$script:Firewall.Name){throw 'RULE_IDENTITY_NOT_FOUND'}
            if($DisplayName -and @($DisplayName) -notcontains [string]$script:Firewall.DisplayName){throw 'RULE_IDENTITY_NOT_FOUND'}
            $script:Firewall
        }
        Mock -ModuleName QTrade.State Get-NetFirewallPortFilter {[pscustomobject]@{Protocol='TCP';LocalPort=$script:FirewallPort}}
        Mock -ModuleName QTrade.State Get-NetFirewallAddressFilter {[pscustomobject]@{RemoteAddress=$script:FirewallRemote}}
        Mock -ModuleName QTrade.State Get-NetFirewallApplicationFilter {[pscustomobject]@{Program=$script:FirewallProgram}}
        Mock -ModuleName QTrade.State Get-NetFirewallInterfaceFilter {[pscustomobject]@{InterfaceAlias=$script:FirewallAlias}}
        Mock -ModuleName QTrade.Native Get-NetRoute {$script:Routes | ForEach-Object{[pscustomobject]@{DestinationPrefix=$_}}}
        Mock -ModuleName QTrade.Native Get-NetIPAddress {,$script:ObservedIPs}
        foreach($module in @('Native','Wsl','State','Distro','Preflight','WinAgent')){
            Mock -ModuleName ('QTrade.'+$module) Invoke-QtProcess {throw 'FORBIDDEN_NATIVE'}
        }
    }
    It 'accepts complete independently observed evidence and real local hashes' {
        $f=Read-Facts
        $f.reason | Should -BeNullOrEmpty
        foreach($field in @('identity_matches','package_matches','kernel_verified','distro_complete','token_bound','firstboot_complete','winagent_complete','rootfs_valid','bridge_valid','images_complete')){$f.$field | Should -BeTrue -Because $field}
        $f.identity.images.ids.Count | Should -Be 2
        (Resolve-QtResumeAction -State $script:State -Facts $f).step | Should -Be 'SELFTEST_OK'
    }
    It 'refuses altered <File> bytes without updating the bound manifest' -ForEach @(
        @{File='manifest';Field='package_matches'},@{File='kernel';Field='kernel_verified'},@{File='rootfs';Field='distro_complete'},@{File='service';Field='winagent_complete'}
    ) {
        $path=switch($File){'manifest'{$script:Paths.Manifest};'kernel'{Join-Path $script:Paths.Kernel 'bzImage-6.6'};'rootfs'{Join-Path $script:Paths.Wsl 'rootfs.tar'};'service'{Join-Path $script:Paths.WinAgent 'app\qtrade-winagent-svc.exe'}}
        [IO.File]::AppendAllText($path,'changed')
        (Read-Facts).$Field | Should -BeFalse
    }
    It 'rejects the same manifest bound to a different installer version' {
        $script:State.package_version='0.9.0'
        (Read-Facts).package_matches | Should -BeFalse
    }
    It 'rejects foreign install SID before guest observations' {
        $script:Sid='S-1-5-21-11-22-33-2002'
        (Read-Facts).identity_matches | Should -BeFalse
        $script:Probes.Count | Should -Be 0
    }
    It 'refuses writable root ACL before guest observations' {
        $script:Acl.Access[2].FileSystemRights=[Security.AccessControl.FileSystemRights]::Modify
        (Read-Facts).identity_matches | Should -BeFalse
        $script:Probes.Count | Should -Be 0
    }
    It 'rejects conflicting RunOnce ownership' {
        $script:RunOnce='"C:\foreign\engine.exe" /QT_MODE=verify-kernel'
        $f=Read-Facts;$f.identity_matches | Should -BeFalse;$f.reason | Should -Be 'RUNONCE_CONFLICT'
    }
    It 'records matching RunOnce without writing registry' {
        $script:RunOnce='"'+$script:Paths.EngineExe+'" /QT_MODE=verify-kernel'
        (Read-Facts).checks.runonce_registered | Should -BeTrue
    }
    It 'never treats a registry query failure as trustworthy complete evidence' {
        $script:RegistryFault=$true
        (Resolve-QtResumeAction -State $script:State -Facts (Read-Facts)).action | Should -Be 'REJECT'
    }
    It 'rejects a distro registered to another directory' {
        $script:RegisteredPath=Join-Path $script:Fixture 'foreign'
        (Read-Facts).identity_matches | Should -BeFalse
    }
    It 'rejects changed imported directory identity' {
        $script:State.resume.step_evidence.DISTRO_IMPORTED.identity.directory_created_ticks=1
        (Read-Facts).distro_complete | Should -BeFalse
    }
    It 'does not reuse <Step> evidence bound to another package' -ForEach @(
        @{Step='DISTRO_IMPORTED';Field='distro_complete'},@{Step='WINAGENT_INSTALLED';Field='winagent_complete'},@{Step='IMAGES_LOADED';Field='images_complete'}
    ) {
        $script:State.resume.step_evidence[$Step].package_hash='f'*64
        (Read-Facts).$Field | Should -BeFalse
    }
    It 'does not launch a stopped guest to collect facts' {
        $script:Running='other-distro'
        $f=Read-Facts;$f.images_complete | Should -BeFalse
        @($script:Probes | Where-Object {$_ -match '--exec'}).Count | Should -Be 0
    }
    It 'does not trust a kernel pointer without running-kernel evidence' {
        $script:Running=''
        (Read-Facts).kernel_verified | Should -BeFalse
    }
    It 'rejects guest kernel mismatch' {$script:Uname='6.6.foreign';(Read-Facts).kernel_verified | Should -BeFalse}
    It 'does not accept stale firstboot marker for a different rootfs' {
        $script:Imported='{"package_version":"1.0.7","rootfs_version":"foreign"}'
        (Read-Facts).firstboot_complete | Should -BeFalse
    }
    It 'does not rebind when bootstrap data differs' {$script:GuestEnv='FOREIGN_BINDING';(Read-Facts).distro_complete | Should -BeFalse}
    It 'rejects <Fault> token evidence' -ForEach @(@{Fault='fingerprint'},@{Fault='permissions'},@{Fault='authentication'}) {
        switch($Fault){'fingerprint'{$script:TokenFingerprint='f'*64};'permissions'{$script:TokenExit=1};'authentication'{$script:Bound='UNKNOWN'}}
        (Read-Facts).token_bound | Should -BeFalse
    }
    It 'rejects foreign SCM <Field>' -ForEach @(@{Field='PathName'},@{Field='StartName'},@{Field='State'}) {
        $script:Service.$Field='foreign'
        (Read-Facts).winagent_complete | Should -BeFalse
    }
    It 'rejects firewall <Fault> instead of trusting the rule name' -ForEach @(@{Fault='disabled'},@{Fault='outbound'},@{Fault='port'},@{Fault='remote'}) {
        switch($Fault){'disabled'{$script:Firewall.CimInstanceProperties['Enabled'].Value=[uint16]2};'outbound'{$script:Firewall.CimInstanceProperties['Direction'].Value=[uint16]2};'port'{$script:FirewallPort='9'};'remote'{$script:FirewallRemote='Any'}}
        (Read-Facts).winagent_complete | Should -BeFalse
    }
    It 'checks each image archive hash for <Image>' -ForEach @(@{Image='redroid'},@{Image='napcat'}) {
        $script:GuestHashes['/fixture/'+$Image+'.tar']='0'*64
        (Read-Facts).images_complete | Should -BeFalse
    }
    It 'compares actual image ID with authenticated archive ID for <Index>' -ForEach @(@{Index=0},@{Index=1}) {
        $script:ImageIds[$script:ImageRefs[$Index]]='sha256:'+('f'*64)
        (Read-Facts).images_complete | Should -BeFalse
    }
    It 'rejects a valid-looking image ID changed between verification and final observation' {
        Mock -ModuleName QTrade.State Invoke-QtWsl {
            if(($WslArgs -join ' ') -match 'docker image inspect'){return [pscustomobject]@{ExitCode=0;TimedOut=$false;StdOut=('sha256:'+('f'*64));StdErr=''}}
            Invoke-FactsGuest $WslArgs
        }
        (Read-Facts).images_complete | Should -BeFalse
    }
    It 'rejects corrupt guest rootfs content despite intact image tags' {$script:GuestHashes['/opt/qtrade/tool']='0'*64;(Read-Facts).rootfs_valid | Should -BeFalse}
    It 'rejects nonzero agent-health command even if stdout says active' {$script:AgentExit=1;(Read-Facts).images_complete | Should -BeFalse}
    It 'rejects <Fault> bridge/network observation' -ForEach @(@{Fault='default'},@{Fault='foreign'},@{Fault='collision'},@{Fault='query'}) {
        switch($Fault){'default'{$script:Bridge='172.17.0.0/16'};'foreign'{$script:Bridge='10.231.0.0/24'};'collision'{$script:Routes=@('10.213.0.0/16')};'query'{Mock -ModuleName QTrade.Native Get-NetRoute {throw 'NETWORK_UNKNOWN'}}}
        (Read-Facts).bridge_valid | Should -BeFalse
    }
    It 'rejects unavailable guest probe <Probe>' -ForEach @(@{Probe='docker image inspect'},@{Probe='sha256sum'},@{Probe='docker network inspect'}) {
        $script:GuestFault=$Probe
        (Read-Facts).images_complete | Should -BeFalse
    }
    It 'proves completed import intent only from observed resource identity' {
        $script:State.resume.step_evidence.DISTRO_IMPORTED.completed_at=''
        $f=Read-Facts;$f.completed_intent | Should -Be 'DISTRO_IMPORTED';$f.intent_proven | Should -BeTrue
    }
    It '<Mode> is not blocked by unrelated <Probe> query failure' -ForEach @(
        @{Mode='DONE';Probe='service';Action='COMPLETE'},@{Mode='DONE';Probe='distro';Action='COMPLETE'},@{Mode='DONE';Probe='image';Action='COMPLETE'}
        @{Mode='rollback';Probe='service';Action='ROLLBACK'},@{Mode='rollback';Probe='distro';Action='ROLLBACK'},@{Mode='rollback';Probe='image';Action='ROLLBACK'}
    ) {
        if($Mode -eq 'DONE'){$script:State.state='DONE'}
        else{
            $script:State.state='FAILED:IMAGES_LOADED:DOCKER_NOT_READY'
            $script:State.wslconfig.switch.phase='rollback_pending'
            $script:State.wslconfig.switch | Add-Member -NotePropertyMembers @{
                attempt_id='attempt-1';target_kernel_line=(Format-QtKernelLine -KernelPath (Join-Path $script:Paths.Kernel 'bzImage-6.6'))
                rollback_stage='config';kcheck_identity=$script:Paths.KCheck
            }
        }
        switch($Probe){
            'service'{Mock -ModuleName QTrade.State Get-QtCim {
                if($ClassName -eq 'Win32_OperatingSystem'){return [pscustomobject]@{LastBootUpTime=[datetime]'2026-11-02T00:00:00Z'}}
                throw 'SERVICE_QUERY_UNAVAILABLE'
            }}
            'distro'{Mock -ModuleName QTrade.Preflight Get-QtRegistrySubKeyName {throw 'DISTRO_QUERY_UNAVAILABLE'}}
            'image'{Mock -ModuleName QTrade.Distro Invoke-QtWsl {
                if($WslArgs -contains 'sha256sum'){throw 'IMAGE_QUERY_UNAVAILABLE'}
                Invoke-FactsGuest $WslArgs
            }}
        }
        $f=Read-Facts
        $f.identity_matches | Should -BeTrue
        $f.package_matches | Should -BeTrue
        (Resolve-QtResumeAction -State $script:State -Facts $f).action | Should -Be $Action
    }
    It 'DONE remains complete after normal payload cleanup and a stopped guest' {
        $script:State.state='DONE';$script:Running=''
        [IO.File]::Move((Join-Path $script:Paths.Wsl 'rootfs.tar'),(Join-Path $script:Fixture 'retained-rootfs.tar'))
        (Resolve-QtResumeAction -State $script:State -Facts (Read-Facts)).action | Should -Be 'COMPLETE'
        @($script:Probes | Where-Object {$_ -match '--exec'}).Count | Should -Be 0
    }
    It 'accepts trusted legacy history without inventing a switch record' {
        $script:State.wslconfig.PSObject.Properties.Remove('switch')
        $script:State.resume.PSObject.Properties.Remove('step_evidence')
        $script:State.history=@('KERNEL_VERIFIED','DISTRO_IMPORTED','WINAGENT_INSTALLED','IMAGES_LOADED','CLIENTS_CHECKED' | ForEach-Object{[pscustomobject]@{to=$_}})
        $f=Read-Facts
        $f.reason | Should -BeNullOrEmpty
        $f.kernel_verified | Should -BeTrue
        $f.distro_complete | Should -BeTrue
        $f.winagent_complete | Should -BeTrue
        (Resolve-QtResumeAction -State $script:State -Facts $f).step | Should -Be 'SELFTEST_OK'
        $script:State.wslconfig.PSObject.Properties.Name | Should -Not -Contain 'switch'
    }
    It 'legacy history does not substitute for missing full image verification' {
        $script:State.wslconfig.PSObject.Properties.Remove('switch')
        $script:State.resume.PSObject.Properties.Remove('step_evidence')
        $script:State.history=@('KERNEL_VERIFIED','DISTRO_IMPORTED','WINAGENT_INSTALLED','IMAGES_LOADED','CLIENTS_CHECKED' | ForEach-Object{[pscustomobject]@{to=$_}})
        $script:GuestHashes['/fixture/napcat.tar']='0'*64
        $r=Resolve-QtResumeAction -State $script:State -Facts (Read-Facts)
        $r.action | Should -Be 'RUN_STEP'
        $r.step | Should -Be 'IMAGES_LOADED'
        $r.index | Should -Be 8
        $r.return_step | Should -Be 'SELFTEST_OK'
    }
    It 'accepts the NAT rule created by WinFirewall with generated Name and fixed DisplayName' {
        $script:Firewall.CimInstanceProperties['InstanceID'].Value='{11111111-2222-3333-4444-555555555555}'
        $script:FirewallRemote='172.23.16.0/20';$script:FirewallAlias='vEthernet (WSL)'
        $script:ObservedIPs=@([pscustomobject]@{IPAddress='172.23.16.1';PrefixLength=20;InterfaceAlias='vEthernet (WSL)';InterfaceIndex=17})
        $f=Read-Facts
        $f.winagent_complete | Should -BeTrue -Because ('Producer uses DisplayName; internal Name is generated. '+$f.reason)
        @($script:RuleReads | Where-Object {$_.DisplayName -eq 'QTrade-WinAgent-17610-from-WSL'}).Count | Should -BeGreaterThan 0
    }
    It 'rejects an internal-Name decoy whose DisplayName belongs to another product' {
        $script:Firewall.CimInstanceProperties['DisplayName'].Value='Foreign-Application'
        (Read-Facts).winagent_complete | Should -BeFalse
    }
    It 'rejects rule <Field> drift even when Name, port and subnet still match' -ForEach @(
        @{Field='program'},@{Field='interface'},@{Field='profile'}
    ) {
        switch($Field){
            'program'{$script:FirewallProgram=Join-Path $script:Fixture 'foreign.exe'}
            'interface'{$script:FirewallAlias='Ethernet'}
            'profile'{$script:Firewall.CimInstanceProperties['Profiles'].Value=[uint16]2}
        }
        (Read-Facts).winagent_complete | Should -BeFalse
    }
    It 'does not reject the producer mirrored fallback merely because no NAT interface exists' {
        # Same producer policy as test_remediation_b3_firewall_20261102.py:
        # mirrored refresh clears subnet; rule uses the documented fallback.
        # Keep legacy fixed Name here to isolate mode policy from name lookup.
        $script:NetworkMode='mirrored'
        $script:ObservedIPs=@([pscustomobject]@{IPAddress='192.168.3.20';PrefixLength=24;InterfaceAlias='Ethernet';InterfaceIndex=3})
        $script:FirewallRemote='172.16.0.0/12';$script:FirewallAlias='vEthernet (WSL)'
        $f=Read-Facts
        $f.winagent_complete | Should -BeTrue -Because 'Authenticated guest is reachable; the producer fallback is lawful under the existing contract.'
    }

    It 'accepts verified legacy rootfs version without treating a missing marker as complete' {
        $script:Manifest.rootfs_contents.PSObject.Properties.Remove('rootfs_version')
        $script:Manifest.files[1] | Add-Member -NotePropertyName version -NotePropertyValue 'rootfs-fixture-1'
        Save-FactsManifest
        (Read-Facts).firstboot_complete | Should -BeTrue
        $script:Imported=''
        (Read-Facts).firstboot_complete | Should -BeFalse
    }
    It 'compares the canonical version without accepting disagreement with a legacy version' {
        $script:Manifest.files[1] | Add-Member -NotePropertyName version -NotePropertyValue 'another-image'
        Save-FactsManifest
        (Read-Facts).firstboot_complete | Should -BeFalse
    }
    It 'retries an unregistered failed import only with an exact unchanged directory' {
        $script:State.wslconfig.switch.boot_id='2026-11-02T00:00:00.0000000Z'
        $script:State.state='FAILED:DISTRO_IMPORTED:DISK_FULL'
        $script:State.distro.imported_at=''
        $script:State.distro.dir=''
        $record=$script:State.resume.step_evidence.DISTRO_IMPORTED
        $record.completed_at=''
        $record.identity | Add-Member -NotePropertyName directory -NotePropertyValue $script:Paths.Distro -Force
        $record.checks=@{import_failed='DISK_FULL'}
        $null=Write-FactsFile (Join-Path $script:Paths.Distro 'ext4.vhdx') 'fixture'
        Mock -ModuleName QTrade.State Get-QtRegisteredDistro { @() }
        Mock -ModuleName QTrade.State Invoke-QtWsl {
            if (($WslArgs -join ' ') -cne '--list --quiet') { throw 'UNEXPECTED_GUEST_PROBE' }
            [pscustomobject]@{ExitCode=0;TimedOut=$false;StdOut='';StdErr=''}
        }
        $facts=Read-Facts
        $facts.retryable_intent | Should -Be 'DISTRO_IMPORTED'
        (Resolve-QtResumeAction -State $script:State -Facts $facts).step | Should -Be 'DISTRO_IMPORTED'
        (Test-Path (Join-Path $script:Paths.Distro 'ext4.vhdx')) | Should -BeTrue
        $null=Write-FactsFile (Join-Path $script:Paths.Distro 'foreign.bin') 'foreign'
        (Resolve-QtResumeAction -State $script:State -Facts (Read-Facts)).reason | Should -Be 'SIDE_EFFECT_UNRESOLVED'
    }
    It 'retries bootstrap of the owned distro without treating an unverified import as committed' {
        $script:State.state='FAILED:DISTRO_IMPORTED:INTERNAL'
        $record=$script:State.resume.step_evidence.DISTRO_IMPORTED
        $record.completed_at=''
        $script:GuestEnv='NOT_LOCAL_YET'
        $facts=Read-Facts
        $facts.intent_proven | Should -BeFalse
        $facts.retryable_intent | Should -Be 'DISTRO_IMPORTED'
        $script:State.distro.imported_at=''
        (Read-Facts).retryable_intent | Should -BeNullOrEmpty
    }
    It 'resumes bound WinAgent without accepting incomplete credential writes' {
        $script:State.state='FAILED:WINAGENT_INSTALLED:FIRSTBOOT_FAILED'
        $record=$script:State.resume.step_evidence.WINAGENT_INSTALLED
        $record.completed_at=''
        $script:Imported=''
        $facts=Read-Facts
        $facts.intent_proven | Should -BeFalse
        $facts.token_bound | Should -BeTrue
        $facts.retryable_intent | Should -Be 'WINAGENT_INSTALLED'
        $record.checks.token_bound=$false
        (Resolve-QtResumeAction -State $script:State -Facts (Read-Facts)).reason | Should -Be 'SIDE_EFFECT_UNRESOLVED'
    }
    It 'rechecks a legacy read-only images attempt after a transient read failure' {
        $script:State.state='FAILED:IMAGES_LOADED:IMAGE_LOAD_FAILED'
        $record=$script:State.resume.step_evidence.IMAGES_LOADED
        $record.completed_at=''
        $script:AgentExit=1
        $facts=Read-Facts
        $facts.intent_proven | Should -BeFalse
        $facts.retryable_intent | Should -Be 'IMAGES_LOADED'
        $script:Bound='UNKNOWN'
        (Resolve-QtResumeAction -State $script:State -Facts (Read-Facts)).reason | Should -Be 'SIDE_EFFECT_UNRESOLVED'
    }

    It 'retries a verified WinAgent pre-binding attempt and rejects a foreign service' {
        Import-Module (Join-Path $script:Engine 'modules\QTrade.Stage.psm1') -DisableNameChecking
        $script:State.state='FAILED:WINAGENT_INSTALLED:VCREDIST_FAILED'
        $record=$script:State.resume.step_evidence.WINAGENT_INSTALLED
        $record.completed_at=''
        $record.checks=@{phase='pre_binding'}
        $userExe=Join-Path $script:Paths.WinAgent 'app\qtrade-winagent-user.exe'
        $userHash=Write-FactsFile $userExe 'small-user-service-never-executed'
        $script:Manifest.files+= [pscustomobject]@{path='winagent/app/qtrade-winagent-user.exe';sha256=$userHash}
        Save-FactsManifest
        Mock -ModuleName QTrade.State Invoke-QtSc { [pscustomobject]@{TimedOut=$false;ExitCode=0} }
        Mock -ModuleName QTrade.State Get-QtCleanTask { [pscustomobject]@{present=$false} }
        $facts=Read-Facts
        $facts.retryable_intent | Should -Be 'WINAGENT_INSTALLED'
        $facts.token_bound | Should -BeFalse
        $script:Service.PathName='foreign'
        (Resolve-QtResumeAction -State $script:State -Facts (Read-Facts)).reason | Should -Be 'SIDE_EFFECT_UNRESOLVED'
    }
}
