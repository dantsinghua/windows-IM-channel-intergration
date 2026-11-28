# QTrade staged clean reinstall. No backup, migration, or foreign-object removal.
#requires -Version 5.1
Set-StrictMode -Version Latest
foreach ($name in @('Native', 'State', 'Payload', 'Acl', 'Preflight', 'WinAgent', 'Wsl', 'Console')) {
    Import-Module (Join-Path $PSScriptRoot ('QTrade.' + $name + '.psm1')) -DisableNameChecking
}
Import-Module (Join-Path $PSScriptRoot 'QTrade.Directory.psm1') -DisableNameChecking

. (Join-Path $PSScriptRoot 'QtPart-Stage-Ownership.ps1')


. (Join-Path $PSScriptRoot 'QtPart-Stage-InitialState.ps1')

function Publish-QtInitialRoot {
    [CmdletBinding()]
    param([Parameter(Mandatory)] $Journal, [Parameter(Mandatory)] $CandidateHandle,
        [Parameter(Mandatory)] $ParentHandle, [string] $JournalPath = '')
    if (-not $JournalPath) { $JournalPath = [string](Get-QtEvidenceValue $Journal 'journal_path' '') }
    if (-not $JournalPath) { throw 'INITIAL_JOURNAL_PATH_REQUIRED' }
    if ($Journal.init_phase -notin @('ready','publish_intent')) { throw 'INITIAL_PHASE_INVALID' }
    $source = Assert-QtInitialHandle -Handle $CandidateHandle -Volume $Journal.candidate_volume_serial -FileId $Journal.candidate_file_id
    $parent = Assert-QtInitialHandle -Handle $ParentHandle -Volume $Journal.parent_volume_serial -FileId $Journal.parent_file_id -PublishParent
    if ($source.VolumeSerial -cne $parent.VolumeSerial -or $CandidateHandle.Path -cne $Journal.candidate_path -or
        $ParentHandle.Path -ine (Split-Path -Parent $Journal.live_root)) { throw 'INITIAL_ROOT_IDENTITY_CHANGED' }
    Assert-QtInitialHashes -Journal $Journal -Root $Journal.candidate_path
    $Journal.init_phase = 'publish_intent'
    Write-QtStageJournal -Journal $Journal -Path $JournalPath
    # Recheck after the checkpoint, then publish with the same held handles.
    Assert-QtInitialHashes -Journal $Journal -Root $Journal.candidate_path
    $null = Assert-QtInitialHandle -Handle $CandidateHandle -Volume $source.VolumeSerial -FileId $source.FileId
    $null = Assert-QtInitialHandle -Handle $ParentHandle -Volume $parent.VolumeSerial -FileId $parent.FileId -PublishParent
    $published = Invoke-QtDirectoryPublish -SourceHandle $CandidateHandle -ParentHandle $ParentHandle -Leaf (Split-Path -Leaf $Journal.live_root)
    if (-not $published.Ok) { throw ('INITIAL_PUBLISH_FAILED:NT={0:X8}:IO={1:X8}:WIN32={2}' -f $published.NtStatus,$published.IoStatus,$published.Win32Error) }
    $live = Open-QtDirectoryHandle -Path $Journal.live_root -Role Read
    try {
        $null = Assert-QtInitialHandle -Handle $live -Volume $source.VolumeSerial -FileId $source.FileId
        $null = Assert-QtInitialHandle -Handle $ParentHandle -Volume $parent.VolumeSerial -FileId $parent.FileId -PublishParent
        Assert-QtInitialHashes -Journal $Journal -Root $Journal.live_root
    } finally { $live.Dispose() }
    $Journal.init_phase = 'published'
    Write-QtStageJournal -Journal $Journal -Path $JournalPath
    return $published
}

function Write-QtCleanMarker {
    [CmdletBinding()]
    param([Parameter(Mandatory)] $Journal, [Parameter(Mandatory)][string] $Path)
    $marker = [ordered]@{}
    foreach ($key in @('cleanup_id', 'manifest_sha256', 'install_sid', 'live_root', 'root_created_ticks','package_version',
            'init_protocol','candidate_path','parent_volume_serial','parent_file_id','candidate_volume_serial','candidate_file_id','initial_state_sha256')) {
        if (Test-QtHasProperty $Journal $key) { $marker[$key] = $Journal.$key }
    }
    Write-QtStageJournal -Journal $marker -Path $Path
}

function Clear-QtOwnedStageTargets {
    param($id, $sid, $old, $journal)
    # Revalidate all targets before the first effect on every retry.
    $ownership = Get-QtCleanOwnership -LiveRoot $id.LiveRoot -InstalledState $old -InstallSid $sid
    if ($ownership.Exists -and -not $journal.accepted) { throw 'CLEAN_REINSTALL_CONFIRM_REQUIRED' }
    if ($ownership.Exists) { Assert-QtCleanRootIdentity -Journal $journal }
    # Prove the new publication capability before removing the old root.
    Initialize-QtDirectoryNative
    $publicationParent = Open-QtDirectoryHandle -Path (Split-Path -Parent $id.LiveRoot) -Role Parent
    try { $null = Assert-QtInitialHandle -Handle $publicationParent -PublishParent } finally { $publicationParent.Dispose() }
    if ($ownership.Task) {
        foreach ($verb in @('/Change', '/Delete')) {
            $taskArgs = @($verb, '/TN', ($ownership.Names.task_path + $ownership.Names.task_name))
            if ($verb -eq '/Change') { $taskArgs += '/Disable' }
            if ($verb -eq '/Delete') { $taskArgs += '/F' }
            $r = Invoke-QtProcess -FilePath 'schtasks.exe' -ArgumentList $taskArgs -TimeoutSec 30
            if ($r.TimedOut -or $r.ExitCode -ne 0) { throw 'TASK_REMOVE_FAILED' }
        }
    }
    if ($ownership.Service) {
        $r = Invoke-QtSc -ScArgs @('stop', $ownership.Names.service_name)
        if ($r.TimedOut -or $r.ExitCode -notin @(0, 1062)) { throw 'SERVICE_STOP_FAILED' }
        $stopped = $false
        for ($i = 0; $i -lt 30; $i++) {
            if ((Get-QtServiceStatus -Name $ownership.Names.service_name) -eq 'Stopped') { $stopped = $true; break }
            Start-QtSleep -Seconds 1
        }
        if (-not $stopped) { throw 'SERVICE_STOP_TIMEOUT' }
    }
    # Re-query each PID immediately before termination to avoid PID reuse.
    foreach ($p in $ownership.Processes) {
        $now = @(Get-QtCim -ClassName 'Win32_Process' -Filter ('ProcessId=' + [int]$p.ProcessId))
        if ($now.Count -eq 0) { continue }
        if ($now.Count -ne 1 -or $now[0].ExecutablePath -ne $p.ExecutablePath) { throw 'PROCESS_IDENTITY_CHANGED' }
        $r = Invoke-QtProcess -FilePath 'taskkill.exe' -ArgumentList @('/PID', [string]$p.ProcessId, '/F') -TimeoutSec 30
        if ($r.TimedOut -or $r.ExitCode -ne 0) { throw 'PROCESS_STOP_FAILED' }
    }
    foreach ($d in $ownership.Distros) {
        foreach ($verb in @('--terminate', '--unregister')) {
            $r = Invoke-QtWsl -WslArgs @($verb, [string]$d.name) -TimeoutSec 300
            if ($r.TimedOut -or $r.ExitCode -ne 0) { throw 'DISTRO_REMOVE_FAILED' }
        }
    }
    if ($ownership.Service) {
        $r = Invoke-QtSc -ScArgs @('delete', $ownership.Names.service_name)
        if ($r.TimedOut -or $r.ExitCode -ne 0) { throw 'SERVICE_REMOVE_FAILED' }
    }
    if ($ownership.UninstallKey) {
        Remove-QtItem -Path $ownership.UninstallKey -Recurse
        if (Test-QtRegistryKey -Path $ownership.UninstallKey) { throw 'UNINSTALL_ENTRY_REMOVE_FAILED' }
    }
    if ($ownership.Exists) {
        if ($null -ne $ownership.ConfigText) {
            if ((Read-QtTextFile -Path $ownership.ConfigPath) -cne $ownership.ConfigOriginalText) {
                throw 'KERNEL_CONFIG_CHANGED'
            }
            Write-QtUtf8NoBom -Path $ownership.ConfigPath -Text $ownership.ConfigText | Out-Null
        }
        Assert-QtCleanRootIdentity -Journal $journal
        $markerPath = Join-Path $id.LiveRoot '.qtrade-clean-owner.json'
        if (Test-QtPath -Path $markerPath) {
            $existingMarker = Read-QtTextFile -Path $markerPath | ConvertFrom-Json -ErrorAction Stop
            if ($existingMarker.cleanup_id -cne $journal.cleanup_id -and $null -ne $old -and $old.state -eq 'DONE') {
                if ($existingMarker.install_sid -cne $sid -or $existingMarker.live_root -cne $id.LiveRoot -or
                    $existingMarker.root_created_ticks -cne $journal.root_created_ticks -or
                    -not (Test-QtHasProperty $old 'package_manifest_sha256') -or
                    $existingMarker.manifest_sha256 -cne $old.package_manifest_sha256) { throw 'CLEAN_MARKER_MISMATCH' }
                # Replace only the completed installation marker after clean consent.
                Write-QtCleanMarker -Journal $journal -Path $markerPath
            }
            Assert-QtCleanMarker -Journal $journal -Path $markerPath
        } else {
            $marker = [ordered]@{}
            foreach ($key in @('cleanup_id', 'manifest_sha256', 'install_sid', 'live_root', 'root_created_ticks')) {
                $marker[$key] = $journal.$key
            }
            Write-QtStageJournal -Journal $marker -Path $markerPath
        }
        $journal.phase = 'removing'
    } else {
        $journal.phase = 'copying'
    }
    Write-QtStageJournal -Journal $journal -Path $id.Journal
}

function Remove-QtOwnedStageRoot {
    param($id, $sid, $journal)
    # Only this journal and its private-root marker can replace a deleted state file.
    $ownership = Get-QtCleanOwnership -LiveRoot $id.LiveRoot -InstalledState $journal.old_state -InstallSid $sid
    if ($ownership.Service -or $ownership.Task -or $ownership.Distros.Count -or
        $ownership.Processes.Count -or $ownership.UninstallKey -or
        $null -ne $ownership.ConfigText) { throw 'CLEAN_TARGET_REAPPEARED' }
    if ($ownership.Exists) {
        if (-not $journal.accepted) { throw 'CLEAN_REINSTALL_CONFIRM_REQUIRED' }
        Assert-QtCleanRootIdentity -Journal $journal
        $markerPath = Join-Path $id.LiveRoot '.qtrade-clean-owner.json'
        if ($journal.phase -eq 'removing') {
            Assert-QtCleanMarker -Journal $journal -Path $markerPath
            foreach ($item in @(Get-ChildItem -LiteralPath $id.LiveRoot -Force -ErrorAction Stop)) {
                if ($item.FullName -eq $markerPath) { continue }
                if (-not (Test-QtStagePath -Path $item.FullName -Tree)) { throw 'REPARSE_POINT_REFUSED' }
                Remove-QtItem -Path $item.FullName -Recurse
                if (Test-QtPath -Path $item.FullName) { throw 'LIVE_ROOT_REMOVE_FAILED' }
            }
            # Persist the narrow final boundary before removing the last in-root proof.
            $journal.phase = 'root_empty'
            Write-QtStageJournal -Journal $journal -Path $id.Journal
        }
        $left = @(Get-ChildItem -LiteralPath $id.LiveRoot -Force -ErrorAction Stop)
        if (@($left | Where-Object { $_.FullName -ne $markerPath }).Count) { throw 'CLEAN_ROOT_NOT_EMPTY' }
        if (Test-QtPath -Path $markerPath) {
            Assert-QtCleanMarker -Journal $journal -Path $markerPath
            Remove-QtItem -Path $markerPath
            if (Test-QtPath -Path $markerPath) { throw 'LIVE_ROOT_REMOVE_FAILED' }
        }
        # No recursive removal after losing the marker: new contents must block removal.
        Remove-QtItem -Path $id.LiveRoot
        if (Test-QtPath -Path $id.LiveRoot) { throw 'LIVE_ROOT_REMOVE_FAILED' }
    } elseif ($journal.phase -ne 'root_empty') { throw 'CLEAN_ROOT_IDENTITY_CHANGED' }
    $journal.phase = 'copying'
    Write-QtStageJournal -Journal $journal -Path $id.Journal
}

function Invoke-QtCleanReinstall {
    [CmdletBinding()]
    param([Parameter(Mandatory)][string] $StageRoot, [Parameter(Mandatory)][string] $LiveRoot,
        [Parameter(Mandatory)][string] $PackageVersion, [bool] $AcceptCleanReinstall = $false)
    $result = [ordered]@{ Ok = $false; Reason = ''; RequiresConsent = $false; Resumed = $false; State = $null }
    $initialOwner = $null
    try {
        $id = Get-QtStageIdentity -StageRoot $StageRoot -LiveRoot $LiveRoot
        $acl = Set-QtInstallRootAcl -Path $id.StageRoot
        if (-not $acl.Ok) { throw 'STAGE_ACL_FAILED' }
        $manifest = Read-QtManifest -Path $id.Manifest
        if ($manifest.package_version -ne $PackageVersion) { throw 'PACKAGE_VERSION_MISMATCH' }
        $verified = Invoke-QtPayloadVerify -Manifest $manifest -StageRoot $id.StageRoot -DestinationRoot $id.LiveRoot
        if (-not $verified.Ok -or -not (Test-QtManifestCoredumpL2 -Manifest $manifest)) { throw 'PAYLOAD_CORRUPT' }
        $hash = Get-QtFileHash -Path $id.Manifest
        $sid = Get-QtCurrentUserSid
        if ($sid -notmatch '\AS-1-(?:5-21|12-1)(?:-\d+){4}\z') { throw 'INSTALL_USER_SID_INVALID' }
        $livePaths = Get-QtPaths -Root $id.LiveRoot
        $old = Read-QtStageState -Path $livePaths.StateFile
        $journal = $null
        $previousJournal = Find-QtResumeStage -StageRoot $id.StageRoot -LiveRoot $id.LiveRoot -ManifestHash $hash -InstallSid $sid
        if ($previousJournal) { $id.Journal = $previousJournal }
        if (Test-QtPath -Path $id.Journal) {
            $journal = Read-QtTextFile -Path $id.Journal | ConvertFrom-Json
            if ($journal.manifest_sha256 -ne $hash -or $journal.install_sid -ne $sid -or
                $journal.live_root -ne $id.LiveRoot -or
                (Get-QtEvidenceValue $journal 'package_version' '') -cne $PackageVersion) { throw 'STAGE_IDENTITY_MISMATCH' }
            if ($journal.phase -eq 'prepared') {
                if ($null -eq $old -or -not (Test-QtHasProperty $old 'package_manifest_sha256') -or
                    $old.package_manifest_sha256 -ne $hash -or $old.env.install_user_sid -ne $sid) {
                    throw 'RESUME_IDENTITY_MISMATCH'
                }
                if ($old.state -ne 'DONE') {
                    Get-QtCleanOwnership -LiveRoot $id.LiveRoot -InstalledState $old -InstallSid $sid | Out-Null
                    $result.Ok = $true; $result.Resumed = $true; $result.State = $old
                    return [pscustomobject]$result
                }
                $journal = $null
            }
        }
        if ($null -eq $journal) {
            $ownership = Get-QtCleanOwnership -LiveRoot $id.LiveRoot -InstalledState $old -InstallSid $sid
            if ($ownership.Exists -and -not $AcceptCleanReinstall) {
                $result.Reason = 'CLEAN_REINSTALL_CONFIRM_REQUIRED'; $result.RequiresConsent = $true
                return [pscustomobject]$result
            }
            $journal = [pscustomobject]@{ manifest_sha256 = $hash; install_sid = $sid; package_version = $PackageVersion
                live_root = $id.LiveRoot; phase = 'cleaning'; old_state = $old; accepted = $AcceptCleanReinstall
                cleanup_id = [guid]::NewGuid().ToString('N')
                root_created_ticks = $(if ($ownership.Exists) { [string](Get-Item -LiteralPath $id.LiveRoot -Force -ErrorAction Stop).CreationTimeUtc.Ticks } else { '' }) }
            Write-QtStageJournal -Journal $journal -Path $id.Journal
            Write-QtCleanMarker -Journal $journal -Path (Join-Path (Split-Path -Parent $id.Journal) 'clean-owner.json')
        }
        if ($journal.phase -eq 'cleaning') {
            Clear-QtOwnedStageTargets $id $sid $old $journal
        }
        if ($journal.phase -in @('removing', 'root_empty')) {
            Remove-QtOwnedStageRoot $id $sid $journal
        }
        if ($journal.phase -ne 'copying') { throw 'STAGE_PHASE_INVALID' }
        if ((Test-QtHasProperty $journal 'init_protocol') -or -not (Test-Path -LiteralPath $id.LiveRoot -ErrorAction Stop)) {
            $initialState = Read-QtStageState -Path $livePaths.StateFile
            if ($null -ne $initialState) { Assert-QtInitialStateIdentity -State $initialState -Journal $journal }
            $initialResources = Get-QtCleanOwnership -LiveRoot $id.LiveRoot -InstalledState $initialState -InstallSid $sid
            Assert-QtNoInitialResources -Ownership $initialResources
        }
        if (Test-QtHasProperty $journal 'init_protocol') {
            $initialOwner = New-QtInitialRoot -Journal $journal -LiveRoot $id.LiveRoot -JournalPath $id.Journal
        } elseif (Test-Path -LiteralPath $id.LiveRoot -ErrorAction Stop) {
            $fresh = Restore-QtMissingInitialState -Journal $journal -JournalPath $id.Journal
        } else {
            $initialOwner = New-QtInitialRoot -Journal $journal -LiveRoot $id.LiveRoot -JournalPath $id.Journal
        }
        if ($null -ne $initialOwner) {
            if ($initialOwner.Action -eq 'PUBLISH') {
                Publish-QtInitialRoot -Journal $journal -CandidateHandle $initialOwner.CandidateHandle -ParentHandle $initialOwner.ParentHandle -JournalPath $id.Journal | Out-Null
            } elseif ($initialOwner.Action -ne 'COPY') { throw 'INITIAL_ACTION_INVALID' }
            if ($journal.init_phase -ne 'published') { throw 'INITIAL_ROOT_NOT_PUBLISHED' }
            $fresh = Read-QtStageState -Path $livePaths.StateFile
            Assert-QtInitialStateIdentity -State $fresh -Journal $journal
        }
        foreach ($entry in $verified.Entries) {
            $relative = [string]$entry.path -replace '/', '\'
            $target = Join-Path $id.LiveRoot $relative
            if (-not (Test-QtStagePath -Path $target)) { throw 'REPARSE_POINT_REFUSED' }
            New-QtDirectory -Path (Split-Path -Parent $target) | Out-Null
            Copy-Item -LiteralPath (Join-Path $id.StageRoot $relative) -Destination $target -Force -ErrorAction Stop
        }
        Copy-Item -LiteralPath $id.Manifest -Destination $livePaths.Manifest -Force -ErrorAction Stop
        $copied = Invoke-QtPayloadVerify -Manifest $manifest -StageRoot $id.LiveRoot
        if (-not $copied.Ok) { throw 'COPIED_PAYLOAD_CORRUPT' }
        if ($fresh.resume.engine -cne $livePaths.EngineExe) {
            $fresh.resume.engine = $livePaths.EngineExe
            Write-QtInstallState -State $fresh -Path $livePaths.StateFile | Out-Null
        }
        $journal.phase = 'prepared'; $journal.old_state = $null
        Write-QtStageJournal -Journal $journal -Path $id.Journal
        $result.Ok = $true; $result.State = $fresh
    } catch { $result.Reason = $_.Exception.Message }
    finally {
        if ($null -ne $initialOwner) {
            foreach ($handle in @($initialOwner.CandidateHandle,$initialOwner.ParentHandle,$initialOwner.SourceParentHandle,$initialOwner.LiveHandle)) {
                if ($null -ne $handle) { $handle.Dispose() }
            }
        }
    }
    return [pscustomobject]$result
}

Export-ModuleMember -Function Test-QtStagePath, Get-QtStageIdentity, Get-QtCleanTask, Get-QtCleanOwnership,
    Write-QtStageJournal, Find-QtResumeStage, Invoke-QtCleanReinstall, New-QtInitialRoot, Publish-QtInitialRoot, Resolve-QtInitialRoot
