function Test-QtFailedImportRetry {
    param($Paths, $Record, $AllDistros, [string]$Name, [string]$PackageHash, [string]$RootfsHash)
    $recordIdentity = Get-QtEvidenceValue $Record 'identity'
    if ($Name -cne 'qtrade' -or
        (Get-QtEvidenceValue (Get-QtEvidenceValue $Record 'checks') 'import_failed' '') -notin @('DISK_FULL','IMPORT_FAILED') -or
        (Get-QtEvidenceValue $Record 'package_hash' '') -cne $PackageHash -or
        (Get-QtEvidenceValue $recordIdentity 'rootfs_hash' '') -cne $RootfsHash -or
        (Get-QtEvidenceValue $recordIdentity 'name' '') -ne $Name -or
        (Get-QtEvidenceValue $recordIdentity 'directory' '') -ne $Paths.Distro -or
        $Paths.Distro -ne (Join-Path $Paths.Root 'wsl\distro') -or
        @($AllDistros | Where-Object { $_ -and ([string]$_.base_path).Replace('\\?\','').TrimEnd('\') -eq $Paths.Distro }).Count) { return $false }
    $listed = Invoke-QtWsl -WslArgs @('--list','--quiet') -TimeoutSec 30
    if ($listed.TimedOut -or $listed.ExitCode -ne 0 -or
        $listed.StdOut -match ('(?m)^\s*' + [regex]::Escape($Name) + '\s*$')) { return $false }
    $parent = Get-Item -LiteralPath (Split-Path -Parent $Paths.Distro) -Force -ErrorAction Stop
    if (-not $parent.PSIsContainer -or ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $false }
    if (-not (Test-QtPath $Paths.Distro)) { return $true }
    $dir = Get-Item -LiteralPath $Paths.Distro -Force -ErrorAction Stop
    if (-not $dir.PSIsContainer -or ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        $dir.CreationTimeUtc.Ticks -ne (Get-QtEvidenceValue $recordIdentity 'directory_created_ticks' 0)) { return $false }
    # Only the expected WSL import file can be removed. Unknown entries are kept.
    return @(Get-ChildItem -LiteralPath $Paths.Distro -Force -ErrorAction Stop | Where-Object {
        $_.Name -ne 'ext4.vhdx' -or $_.PSIsContainer -or ($_.Attributes -band [IO.FileAttributes]::ReparsePoint)
    }).Count -eq 0
}

function Test-QtPreBindingRetry {
    param($State, $Paths, $Manifest)
    $names = Get-QtWinAgentNames
    $exe = Join-Path $Paths.WinAgent ('app\' + $names.svc_exe)
    $userExe = Join-Path $Paths.WinAgent ('app\' + $names.user_exe)
    foreach ($name in @($names.svc_exe, $names.user_exe)) {
        $entry = @($Manifest.files | Where-Object { $_.path -ceq ('winagent/app/' + $name) })
        $item = Get-Item -LiteralPath (Join-Path $Paths.WinAgent ('app\' + $name)) -Force -ErrorAction Stop
        if ($entry.Count -ne 1 -or $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
            (Get-QtFileHash $item.FullName) -cne $entry[0].sha256) { return $false }
    }
    $sc = Invoke-QtSc -ScArgs @('qc', $names.service_name)
    if ($sc.TimedOut -or $sc.ExitCode -notin @(0, 1060)) { return $false }
    if ($sc.ExitCode -eq 0) {
        $svc = @(Get-QtCim -ClassName 'Win32_Service' -Filter ("Name='{0}'" -f $names.service_name))
        $command = (@($exe,'--service','--root',$Paths.WinAgent,'--install-user-sid',[string]$State.env.install_user_sid) |
            ForEach-Object { ConvertTo-QtProcessArgument $_ }) -join ' '
        if ($svc.Count -ne 1 -or $svc[0].PathName -ne $command -or $svc[0].StartName -ne 'LocalSystem') { return $false }
    }
    $task = Get-QtCleanTask
    return -not $task.present -or (-not $task.multiple_actions -and $task.execute -eq $userExe -and
        $task.user_id -eq $State.env.install_user_sid -and -not $task.arguments)
}

function Get-QtResumeFacts {
    [CmdletBinding()]
    param([Parameter(Mandatory)] $State, [Parameter(Mandatory)] $Paths, [string] $ManifestPath = '',
        [ValidateSet('resume','retry-kernel','rollback-kernel')][string] $Intent = 'resume')
    $facts = [pscustomobject]@{ identity_matches = $false; package_matches = $false; kernel_verified = $false
        reboot_observed = $false; config_relation = 'unknown'; shutdown_failed = $false
        winagent_complete = $false; images_complete = $false; rootfs_valid = $false; bridge_valid = $false
        distro_complete = $false; token_bound = $false; firstboot_complete = $false
        completed_intent = ''; intent_proven = $false; retryable_intent = ''
        evidence_revision = (Get-QtEvidenceValue $State.resume 'revision' 0)
        checks = [ordered]@{}; identity = [ordered]@{}; reason = 'FACTS_UNAVAILABLE' }
    try {
        if (-not $ManifestPath) { $ManifestPath = $Paths.Manifest }
        if (-not (Test-QtPath $ManifestPath)) { return $facts }
        foreach ($module in @('Payload','Preflight','Wsl','Kernel','Distro','WinAgent','Acl')) {
            Import-Module (Join-Path $PSScriptRoot ('QTrade.' + $module + '.psm1')) -DisableNameChecking
        }
        $manifest = Read-QtTextFile $ManifestPath | ConvertFrom-Json -ErrorAction Stop
        $packageHash = Get-QtFileHash $ManifestPath
        $boundHash = [string](Get-QtEvidenceValue $State.env 'package_manifest_sha256' (Get-QtEvidenceValue $State 'package_manifest_sha256' ''))
        $facts.package_matches = $boundHash -and $boundHash -eq $packageHash -and
            [string]$State.package_version -ceq [string](Get-QtEvidenceValue $manifest 'package_version' '')
        $facts.identity_matches = (Get-QtEvidenceValue $State.env 'install_user_sid' '') -eq (Get-QtCurrentUserSid)
        if (-not $facts.package_matches -or -not $facts.identity_matches) { return $facts }
        $root = Get-Item -LiteralPath $Paths.Root -Force -ErrorAction Stop
        if ($root.Attributes -band [IO.FileAttributes]::ReparsePoint) { $facts.identity_matches = $false; return $facts }
        if (-not (Test-QtInstallRootAcl -Acl (Get-QtAcl $Paths.Root)).Ok) { $facts.identity_matches = $false; return $facts }
        $text = ''
        $facts.identity.root = $root.FullName
        $facts.identity.root_created_ticks = $root.CreationTimeUtc.Ticks
        $facts.identity.package_hash = $packageHash
        $sw = Get-QtEvidenceValue $State.wslconfig 'switch'
        $facts.reason = ''
        # Completion and parked decisions need installation ownership, not running services.
        if ($State.state -eq 'DONE' -or $null -ne $State.parked) { return $facts }
        $phase = [string](Get-QtEvidenceValue $sw 'phase' '')
        $failed = Split-QtFailedState ([string]$State.state)
        $next = if ($failed) { $failed.Step } else { Get-QtResumeStep ([string]$State.state) }
        if ($next -in @('PRECHECK','PAYLOAD_STAGED','WSL_FEATURE','WSL_MSI','KERNEL_STAGED') -and
            $State.state -ne 'REBOOT_PENDING' -and $phase -eq '') { return $facts }
        $boot = Get-QtBootIdentity
        $oldBoot = [string](Get-QtEvidenceValue $sw 'boot_id' (Get-QtEvidenceValue $State.resume 'boot_id' ''))
        $facts.reboot_observed = $oldBoot -and $boot -ne $oldBoot
        $facts.shutdown_failed = (Get-QtEvidenceValue $sw 'original_failure' '') -in @('KERNEL_SHUTDOWN_FAILED','KERNEL_SHUTDOWN_TIMEOUT') -or
            [string]$State.state -match ':KERNEL_SHUTDOWN_(FAILED|TIMEOUT)$'
        $configPath = [string](Get-QtEvidenceValue $State.env 'wslconfig_path' '')
        if ($configPath) {
            $text = ''; if (Test-QtPath $configPath) { $text = Read-QtTextFile $configPath }
            $configHash = Get-QtTextSha256 $text
            if ($configHash -eq (Get-QtEvidenceValue $sw 'config_before_hash' '')) { $facts.config_relation = 'before' }
            elseif ($configHash -eq (Get-QtEvidenceValue $sw 'config_after_hash' '')) { $facts.config_relation = 'target' }
            else { $facts.config_relation = 'foreign' }
        }
        $runonce = Get-QtRegistryValue -Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce' -Name 'QTradeSetupResume'
        $expectedRunonce = '"{0}" /QT_MODE=verify-kernel' -f $Paths.EngineExe
        if ($runonce -and $runonce -ne $expectedRunonce -and $runonce -ne ('"{0}" /QT_MODE=resume' -f $Paths.EngineExe)) {
            $facts.identity_matches = $false; $facts.reason = 'RUNONCE_CONFLICT'; return $facts
        }
        $facts.checks.runonce_registered = $runonce -eq $expectedRunonce
        $facts.checks.boot_id = $boot
        $facts.reason = ''
        # Kernel recovery is independent of distro, SCM, token and image availability.
        if ($phase -in @('prepared','config_write_intent','target_pending','rollback_pending','rollback_failed','rolled_back') -or
            $State.state -in @('REBOOT_PENDING','WSLCONFIG_WRITTEN','KERNEL_ROLLED_BACK') -or $Intent -ne 'resume' -or
            $next -in @('PRECHECK','PAYLOAD_STAGED','WSL_FEATURE','WSL_MSI','KERNEL_STAGED','WSLCONFIG_WRITTEN','KERNEL_VERIFIED')) { return $facts }
        $history = @($State.history | ForEach-Object { [string]$_.to })
        $kernelIdentityMatches = $false
        if (Test-QtPath $Paths.KernelPtr) {
            $pointer = Read-QtTextFile $Paths.KernelPtr | ConvertFrom-Json -ErrorAction Stop
            $kernel = Get-QtManifestKernel -Manifest $manifest -Line (Get-QtKernelLine)
            $kernelPath = Join-Path $Paths.Kernel ('bzImage-' + (Get-QtKernelLine))
            $targetLine = Format-QtKernelLine -KernelPath $kernelPath
            $kernelLines = @([regex]::Matches($text, '(?m)^[ \t]*kernel[ \t]*=[^\r\n]*') | ForEach-Object { $_.Value })
            $kernelIdentityMatches = [bool](Get-QtEvidenceValue $pointer 'verified_at' '') -and
                (Get-QtEvidenceValue $pointer 'sha256' '') -eq $kernel.sha256 -and
                (Get-QtFileHash $kernelPath) -eq $kernel.sha256 -and $kernelLines.Count -eq 1 -and $kernelLines[0] -ceq $targetLine -and
                ((Get-QtEvidenceValue $sw 'phase' '') -eq 'target_verified' -or ($null -eq $sw -and $history -contains 'KERNEL_VERIFIED'))
            $facts.kernel_verified = $kernelIdentityMatches -and [bool]$oldBoot -and $boot -eq $oldBoot
        }
        $evidence = Get-QtEvidenceValue $State.resume 'step_evidence'
        $distroEvidence = Get-QtEvidenceValue $evidence 'DISTRO_IMPORTED'
        $waEvidence = Get-QtEvidenceValue $evidence 'WINAGENT_INSTALLED'
        $imageEvidence = Get-QtEvidenceValue $evidence 'IMAGES_LOADED'
        foreach ($stepName in @('DISTRO_IMPORTED','WINAGENT_INSTALLED','IMAGES_LOADED')) {
            $record = Get-QtEvidenceValue $evidence $stepName
            if ($record -and -not (Get-QtEvidenceValue $record 'completed_at' '')) { $facts.completed_intent = $stepName; break }
        }
        $name = [string]$State.distro.name
        $allDistros = Get-QtRegisteredDistro
        $registered = @($allDistros | Where-Object { $_ -and $_.name -eq $name })
        $rf = @($manifest.files | Where-Object { $_.path -eq 'wsl/rootfs.tar' })
        $facts.checks.rootfs_archive = $rf.Count -eq 1 -and (Test-QtPath (Join-Path $Paths.Wsl 'rootfs.tar')) -and
            (Get-QtFileHash (Join-Path $Paths.Wsl 'rootfs.tar')) -eq $rf[0].sha256
        if ($registered.Count -eq 0) {
            if ($facts.kernel_verified -and $facts.checks.rootfs_archive -and $facts.completed_intent -eq 'DISTRO_IMPORTED' -and
                (Test-QtFailedImportRetry $Paths $distroEvidence $allDistros $name $packageHash $rf[0].sha256)) {
                $facts.retryable_intent = 'DISTRO_IMPORTED'
            }
            return $facts
        }
        if ($registered.Count -ne 1 -or ([string]$registered[0].base_path).Replace('\\?\','').TrimEnd('\') -ne $Paths.Distro) {
            $facts.identity_matches = $false; $facts.reason = 'DISTRO_IDENTITY_MISMATCH'; return $facts
        }
        $directory = Get-Item -LiteralPath $Paths.Distro -Force -ErrorAction Stop
        if ($directory.Attributes -band [IO.FileAttributes]::ReparsePoint) { $facts.identity_matches = $false; return $facts }
        $di = Get-QtEvidenceValue $distroEvidence 'identity'
        $facts.distro_complete = $facts.checks.rootfs_archive -and
            (Get-QtEvidenceValue $di 'directory_created_ticks' 0) -eq $directory.CreationTimeUtc.Ticks -and
            (Get-QtEvidenceValue $di 'name' '') -eq $name -and
            (Get-QtEvidenceValue $di 'rootfs_hash' '') -eq $rf[0].sha256 -and
            (Get-QtEvidenceValue $distroEvidence 'package_hash' '') -ceq $packageHash
        if (-not $distroEvidence -and $history -contains 'DISTRO_IMPORTED') {
            $facts.distro_complete = $facts.checks.rootfs_archive -and $State.distro.dir -eq $Paths.Distro -and [bool]$State.distro.imported_at
        }
        if ($facts.distro_complete -and $facts.completed_intent -eq 'DISTRO_IMPORTED' -and
            $State.distro.dir -eq $Paths.Distro -and $State.distro.imported_at) {
            $facts.retryable_intent = 'DISTRO_IMPORTED'
        }
        $facts.identity.distro = [ordered]@{ name = $name; directory = $directory.FullName; directory_created_ticks = $directory.CreationTimeUtc.Ticks; rootfs_hash = $(if ($rf.Count -eq 1) { $rf[0].sha256 } else { '' }) }
        # Never launch a stopped guest merely to collect resume evidence.
        $running = Invoke-QtWsl -WslArgs @('--list','--running','--quiet') -TimeoutSec 30
        if ($running.TimedOut -or $running.ExitCode -ne 0 -or $running.StdOut -notmatch ('(?m)^\s*' + [regex]::Escape($name) + '\s*$')) { return $facts }
        if ($kernelIdentityMatches) {
            $uname = Invoke-QtWsl -WslArgs @('-d',$name,'--exec','uname','-r') -TimeoutSec 30
            $facts.kernel_verified = -not $uname.TimedOut -and $uname.ExitCode -eq 0 -and
                (Test-QtKernelVersionExact -UnameOutput $uname.StdOut -ManifestVersion $kernel.version)
        }
        if ($next -eq 'DISTRO_IMPORTED' -and -not $facts.completed_intent) { return $facts }
        $marker = Read-QtImportedMarker -DistroName $name -TimeoutSec 30
        $contents = Get-QtEvidenceValue $manifest 'rootfs_contents'
        $legacyVersion = if ($rf.Count -eq 1) { Get-QtEvidenceValue $rf[0] 'version' }
        $rootfsVersion = Get-QtEvidenceValue $contents 'rootfs_version' $legacyVersion
        $validRootfsVersion = $facts.checks.rootfs_archive -and
            $rootfsVersion -is [string] -and -not [string]::IsNullOrWhiteSpace($rootfsVersion) -and
            ($null -eq $legacyVersion -or $legacyVersion -ceq $rootfsVersion)
        $facts.identity.rootfs_version = if ($validRootfsVersion) { $rootfsVersion } else { '' }
        $markerPackage = Get-QtEvidenceValue $marker 'package_version'
        $markerRootfs = Get-QtEvidenceValue $marker 'rootfs_version'
        $facts.firstboot_complete = $validRootfsVersion -and $markerPackage -is [string] -and
            $markerPackage -ceq $State.package_version -and $markerRootfs -is [string] -and $markerRootfs -ceq $rootfsVersion
        $localEnv = Join-Path $Paths.Install 'install.env'
        $bootstrap = Invoke-QtWsl -WslArgs @('-d',$name,'--user','root','--exec','cat','/etc/qtrade/install.env') -TimeoutSec 30
        $facts.checks.bootstrap = -not $bootstrap.TimedOut -and $bootstrap.ExitCode -eq 0 -and
            (Test-QtPath $localEnv) -and (Get-QtTextSha256 $bootstrap.StdOut.Trim()) -eq (Get-QtTextSha256 (Read-QtTextFile $localEnv).Trim())
        $facts.distro_complete = $facts.distro_complete -and $facts.checks.bootstrap
        if ($facts.completed_intent -eq 'DISTRO_IMPORTED') { $facts.intent_proven = $facts.distro_complete }
        if ($next -in @('DISTRO_IMPORTED','WINAGENT_INSTALLED') -and $facts.completed_intent -notin @('WINAGENT_INSTALLED','IMAGES_LOADED')) { return $facts }
        $waChecks = Get-QtEvidenceValue $waEvidence 'checks'
        $waRetry = $facts.kernel_verified -and $facts.distro_complete -and $facts.completed_intent -eq 'WINAGENT_INSTALLED' -and
            (Get-QtEvidenceValue $waEvidence 'package_hash' '') -ceq $packageHash
        if ($waRetry -and (Get-QtEvidenceValue $waChecks 'phase' '') -ceq 'pre_binding' -and
            -not (Get-QtEvidenceValue $waChecks 'token_binding_intent') -and
            (Test-QtPreBindingRetry $State $Paths $manifest)) {
            $facts.retryable_intent = 'WINAGENT_INSTALLED'; return $facts
        }
        Set-QtResumeWinAgentFacts $facts $State $Paths $manifest $packageHash $name $waEvidence $history
        if ($waRetry -and $validRootfsVersion -and $facts.token_bound -and $facts.checks.service) {
            $facts.retryable_intent = 'WINAGENT_INSTALLED'
        }
        if ($facts.completed_intent -eq 'IMAGES_LOADED' -and $facts.winagent_complete -and
            (Get-QtEvidenceValue $imageEvidence 'package_hash' '') -ceq $packageHash) { $facts.retryable_intent = 'IMAGES_LOADED' }
        if ($next -eq 'IMAGES_LOADED' -and -not $imageEvidence) { return $facts }
        Set-QtResumeImagesFacts $facts $State $manifest $packageHash $name $imageEvidence
    } catch { $facts.reason = 'FACTS_QUERY_FAILED' }
    return $facts
}

function Set-QtResumeWinAgentFacts {
    param($facts, $State, $Paths, $manifest, $packageHash, $name, $waEvidence, $history)
    $token = Invoke-QtWsl -WslArgs @('-d',$name,'--user','root','--exec','sh','-c',
        'test ! -L /etc/qtrade/winagent.token && test "$(stat -c %a:%u /etc/qtrade/winagent.token)" = 600:0 && sha256sum /etc/qtrade/winagent.token') -TimeoutSec 30
    $fingerprint = ''; if (-not $token.TimedOut -and $token.ExitCode -eq 0) { $fingerprint = ($token.StdOut.Trim() -split '\s+')[0] }
    $wi = Get-QtEvidenceValue $waEvidence 'identity'
    $facts.token_bound = $fingerprint -match '^[a-f0-9]{64}$' -and $fingerprint -eq (Get-QtEvidenceValue $wi 'token_fingerprint' '')
    if ($waEvidence) {
        $facts.token_bound = $facts.token_bound -and (Get-QtEvidenceValue (Get-QtEvidenceValue $waEvidence 'checks') 'token_bound' $false) -eq $true
    }
    # Use the already bound guest credential. This does not issue or rotate tokens.
    $healthProbe = @'
import asyncio,logging,tomllib
from qtrade_agent.config import AgentConfig
from qtrade_agent.winagent_client import WinAgentClient
logging.disable(logging.CRITICAL)
async def probe():
    try:
        with open('/etc/qtrade/agent.toml','rb') as f:
            cfg=AgentConfig.from_toml_dict(tomllib.load(f))
        client=WinAgentClient(cfg.winagent)
        await client.discover()
        health=await client.health()
        print('BOUND' if health and health.get('ok') is True and health.get('modules',{}).get('vault')=='ok' else 'UNKNOWN')
    except Exception:
        print('UNKNOWN')
asyncio.run(probe())
'@
    $bound = Invoke-QtWsl -WslArgs @('-d',$name,'--user','root','--exec','/opt/qtrade/agent/venv/bin/python','-c',$healthProbe) -TimeoutSec 30
    $authenticated = -not $bound.TimedOut -and $bound.ExitCode -eq 0 -and $bound.StdOut.Trim() -ceq 'BOUND'
    if (-not $waEvidence -and $history -contains 'WINAGENT_INSTALLED') { $facts.token_bound = $fingerprint -match '^[a-f0-9]{64}$' }
    $facts.token_bound = $facts.token_bound -and $authenticated
    $names = Get-QtWinAgentNames
    $exe = Join-Path $Paths.WinAgent ('app\' + $names.svc_exe)
    $scm = @(Get-QtCim -ClassName 'Win32_Service' -Filter ("Name='{0}'" -f $names.service_name))
    $expectedCommand = (@($exe,'--service','--root',$Paths.WinAgent,'--install-user-sid',[string]$State.env.install_user_sid) | ForEach-Object { ConvertTo-QtProcessArgument $_ }) -join ' '
    $file = @($manifest.files | Where-Object { $_.path -eq ('winagent/app/' + $names.svc_exe) })
    $serviceOk = $scm.Count -eq 1 -and $scm[0].PathName -eq $expectedCommand -and $scm[0].StartName -eq 'LocalSystem' -and
        $scm[0].State -eq 'Running' -and $file.Count -eq 1 -and (Get-QtFileHash $exe) -eq $file[0].sha256
    $facts.checks.service = $serviceOk
    $facts.identity.winagent = [ordered]@{ service = $names.service_name; scm_command = $expectedCommand; exe_hash = $(if ($file.Count -eq 1) { $file[0].sha256 } else { '' }); token_fingerprint = $fingerprint }
    $firewallOk = (Get-QtEvidenceValue (Get-QtEvidenceValue $waEvidence 'checks') 'firewall' '') -in @('created','updated','unchanged','blocked_by_policy')
    if (-not $waEvidence -and $history -contains 'WINAGENT_INSTALLED') { $firewallOk = $State.firewall_rules -in @('created','updated','unchanged','blocked_by_policy') }
    if ($firewallOk) {
        $ruleName = 'QTrade-WinAgent-17610-from-WSL'
        $rule = @(Get-NetFirewallRule -DisplayName $ruleName -PolicyStore ActiveStore -ErrorAction Stop)
        $firewallOk = $rule.Count -eq 1 -and [string]$rule[0].DisplayName -ceq $ruleName -and
            [string]$rule[0].Enabled -eq 'True' -and [string]$rule[0].Action -eq 'Allow' -and
            [string]$rule[0].Direction -eq 'Inbound' -and [string]$rule[0].Profile -eq 'Any'
        if ($firewallOk) {
            $ports = @(Get-NetFirewallPortFilter -AssociatedNetFirewallRule $rule[0] -ErrorAction Stop)
            $addresses = @(Get-NetFirewallAddressFilter -AssociatedNetFirewallRule $rule[0] -ErrorAction Stop)
            $programs = @(Get-NetFirewallApplicationFilter -AssociatedNetFirewallRule $rule[0] -ErrorAction Stop)
            $aliases = @(Get-NetFirewallInterfaceFilter -AssociatedNetFirewallRule $rule[0] -ErrorAction Stop)
            # Query through the existing native OS boundary, never trust a
            # saved subnet or the firewall rule as evidence of today's WSL network.
            $interfaces = @(& (Get-Module QTrade.Native) {
                Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop | Where-Object { $_.InterfaceAlias -like 'vEthernet (WSL*' }
            })
            # The registered guest was already observed running and its
            # existing credential authenticated above. Never infer mirrored
            # mode from missing adapters, a saved CIDR or a loopback address.
            $modeProbe = Invoke-QtWsl -WslArgs @('-d',$name,'--user','root','--exec','/usr/bin/wslinfo','--networking-mode') -TimeoutSec 5
            $mode = ''
            if (-not $modeProbe.TimedOut -and $modeProbe.ExitCode -eq 0) { $mode = ([string]$modeProbe.StdOut).Trim() }
            $networkOk = $false
            $expectedAlias = ''
            if ($addresses.Count -eq 1 -and @($addresses[0].RemoteAddress).Count -eq 1) {
                $remote = [string]$addresses[0].RemoteAddress
                if ($mode -ceq 'nat' -and $interfaces.Count -eq 1 -and [int]$interfaces[0].PrefixLength -gt 0) {
                    $expectedAlias = [string]$interfaces[0].InterfaceAlias
                    $wslCidr = '{0}/{1}' -f $interfaces[0].IPAddress, $interfaces[0].PrefixLength
                    $networkOk = $remote -match ('/' + $interfaces[0].PrefixLength + '$') -and
                        (Test-QtCidrOverlap -A $remote -B $wslCidr)
                } elseif ($mode -ceq 'mirrored' -and $interfaces.Count -le 1 -and $authenticated -and
                    $facts.token_bound -and $facts.distro_complete) {
                    # NetProbe clears wsl_subnet in mirrored mode. Match only
                    # its existing bounded fallback, never RemoteAddress Any.
                    $expectedAlias = if ($interfaces.Count -eq 1) { [string]$interfaces[0].InterfaceAlias } else { 'vEthernet (WSL)' }
                    $networkOk = $remote -ceq '172.16.0.0/12'
                }
            }
            $facts.checks.networking_mode = $mode
            $firewallOk = $ports.Count -eq 1 -and [string]$ports[0].Protocol -in @('TCP','6') -and
                [string]$ports[0].LocalPort -eq '17610' -and $programs.Count -eq 1 -and
                [string]$programs[0].Program -eq $exe -and $serviceOk -and $aliases.Count -eq 1 -and
                @($aliases[0].InterfaceAlias).Count -eq 1 -and [bool]$expectedAlias -and
                [string]$aliases[0].InterfaceAlias -eq $expectedAlias -and $networkOk
        }
    }
    $facts.checks.firewall = $firewallOk
    $facts.winagent_complete = $serviceOk -and $facts.token_bound -and $facts.firstboot_complete -and $firewallOk
    if ($waEvidence -and (Get-QtEvidenceValue $waEvidence 'package_hash' '') -cne $packageHash) { $facts.winagent_complete = $false }
    if ($facts.completed_intent -eq 'WINAGENT_INSTALLED') { $facts.intent_proven = $facts.winagent_complete }
}

function Set-QtResumeImagesFacts {
    param($facts, $State, $manifest, $packageHash, $name, $imageEvidence)
    $expected = Get-QtExpectedImageRefs $manifest
    $present = Get-QtDockerImages -DistroName $name
    $facts.rootfs_valid = $expected.Count -ge 2 -and (Invoke-QtRootfsContentsVerify -Manifest $manifest -DistroName $name).Ok
    $facts.checks.agent = Test-QtAgentActive -DistroName $name
    $bridge = Get-QtDockerBridgeSubnet -DistroName $name
    $network = Get-QtOccupiedNetworkPrefixes
    $cidr = [string](Get-QtEvidenceValue $State.env 'docker_cidr' '')
    $facts.bridge_valid = $network.Ok -and (Test-QtDockerPoolApplied -BridgeSubnet $bridge -SelectedCidr $cidr) -and
        -not (Select-QtDockerPool -Candidates @($cidr) -OccupiedPrefixes @($network.Prefixes | Where-Object { $_ -notin @('0.0.0.0/0','::/0') })).AllConflict
    $facts.identity.images = [ordered]@{ refs = $expected; bridge = $bridge; cidr = $cidr }
    $imageIds = [ordered]@{}
    foreach ($ref in $expected) {
        $archive = @($manifest.rootfs_contents.PSObject.Properties | ForEach-Object { $_.Value } |
            Where-Object { (Get-QtEvidenceValue $_ 'ref' '') -ceq $ref -and (Get-QtEvidenceValue $_ 'tar' '') })
        if ($archive.Count -ne 1) { $facts.rootfs_valid = $false; continue }
        $readArchiveId = @'
import hashlib,json,sys,tarfile
with tarfile.open(sys.argv[1]) as archive:
    manifest=json.load(archive.extractfile('manifest.json'))
    matches=[item for item in manifest if sys.argv[2] in item.get('RepoTags', [])]
    if len(matches)!=1: raise SystemExit(1)
    print('sha256:'+hashlib.sha256(archive.extractfile(matches[0]['Config']).read()).hexdigest())
'@
        $archiveId = Invoke-QtWsl -WslArgs @('-d',$name,'--user','root','--exec','/opt/qtrade/agent/venv/bin/python','-c',$readArchiveId,[string]$archive[0].tar,$ref) -TimeoutSec 30
        $inspect = Invoke-QtWsl -WslArgs @('-d',$name,'--exec','docker','image','inspect',$ref,'--format','{{.Id}}') -TimeoutSec 30
        if ($archiveId.TimedOut -or $archiveId.ExitCode -ne 0 -or $archiveId.StdOut.Trim() -cnotmatch '^sha256:[a-f0-9]{64}$' -or
            $inspect.TimedOut -or $inspect.ExitCode -ne 0 -or $inspect.StdOut.Trim() -cne $archiveId.StdOut.Trim()) { $facts.rootfs_valid = $false }
        else { $imageIds[$ref] = $inspect.StdOut.Trim() }
    }
    $facts.identity.images.ids = $imageIds
    $facts.images_complete = $facts.rootfs_valid -and $facts.bridge_valid -and $facts.checks.agent -and (Test-QtImageRefsPresent -Present $present -Expected $expected)
    if ($imageEvidence -and (Get-QtEvidenceValue $imageEvidence 'package_hash' '') -cne $packageHash) { $facts.images_complete = $false }
    $facts.intent_proven = switch ($facts.completed_intent) {
        'DISTRO_IMPORTED' { $facts.distro_complete }
        'WINAGENT_INSTALLED' { $facts.winagent_complete }
        'IMAGES_LOADED' { $facts.images_complete }
        default { $true }
    }
}
