function Assert-QtInitialStateIdentity {
    param([Parameter(Mandatory)] $State, [Parameter(Mandatory)] $Journal)
    if ($State -isnot [pscustomobject] -or (Get-QtEvidenceValue $State 'schema' 0) -ne 1 -or
        (Get-QtEvidenceValue $State 'package_version' '') -cne $Journal.package_version -or
        (Get-QtEvidenceValue $State 'package_manifest_sha256' '') -cne $Journal.manifest_sha256 -or
        (Get-QtEvidenceValue $State 'state' '') -cne 'PRECHECK' -or
        (Get-QtEvidenceValue (Get-QtEvidenceValue $State 'env') 'install_user_sid' '') -cne $Journal.install_sid -or
        $null -eq (Get-QtEvidenceValue $State 'resume') -or -not (Test-QtHasProperty $State 'history')) {
        throw 'PARTIAL_COPY_OWNERSHIP_UNKNOWN'
    }
    if (Test-QtHasProperty $State 'initial_root') {
        foreach ($key in @('cleanup_id','live_root','root_created_ticks','parent_volume_serial','parent_file_id','candidate_volume_serial','candidate_file_id')) {
            if ([string](Get-QtEvidenceValue $State.initial_root $key '') -cne [string](Get-QtEvidenceValue $Journal $key '')) { throw 'INITIAL_STATE_IDENTITY_MISMATCH' }
        }
    }
}

function Assert-QtNoInitialResources {
    param([Parameter(Mandatory)] $Ownership)
    if ($Ownership.Service -or $Ownership.Task -or $Ownership.Distros.Count -or $Ownership.Processes.Count -or
        $Ownership.UninstallKey -or $null -ne $Ownership.ConfigText) { throw 'PARTIAL_COPY_IN_USE' }
}

function Assert-QtInitialContents {
    param([Parameter(Mandatory)] $Journal, [Parameter(Mandatory)][string] $Root,
        [switch] $Building, [switch] $AllowPayload)
    if (-not (Test-QtStagePath -Path $Root -Tree)) { throw 'REPARSE_POINT_REFUSED' }
    if (-not (Test-QtInstallRootAcl -Acl (Get-QtAcl -Path $Root)).Ok) { throw 'LIVE_ACL_FAILED' }
    foreach ($item in @(Get-ChildItem -LiteralPath $Root -Force -ErrorAction Stop)) {
        if ($item.Name -eq '.qtrade-clean-owner.json' -and -not $item.PSIsContainer) {
            Assert-QtResumeEvidenceAcl -Path $item.FullName
            Assert-QtCleanMarker -Journal $Journal -Path $item.FullName
        } elseif ($item.Name -eq 'install' -and $item.PSIsContainer) {
            Assert-QtResumeEvidenceAcl -Path $item.FullName
            foreach ($child in @(Get-ChildItem -LiteralPath $item.FullName -Force -ErrorAction Stop)) {
                if (-not $child.PSIsContainer -and $child.Name -in @('install_state.json','install_state.json.tmp')) {
                    Assert-QtResumeEvidenceAcl -Path $child.FullName
                    $partial = Read-QtStageState -Path $child.FullName
                    if ($null -eq $partial) { throw 'INSTALL_STATE_INVALID' }
                    Assert-QtInitialStateIdentity -State $partial -Journal $Journal
                } elseif (-not $AllowPayload) { throw 'INITIAL_ROOT_CONTENT_UNKNOWN' }
            }
        } elseif (-not $AllowPayload) { throw 'INITIAL_ROOT_CONTENT_UNKNOWN' }
    }
}

function New-QtInitialState {
    param([Parameter(Mandatory)] $Journal)
    $fresh = New-QtInstallState -PackageVersion $Journal.package_version
    Set-QtEvidenceValue $fresh 'package_manifest_sha256' $Journal.manifest_sha256
    Set-QtEvidenceValue $fresh.env 'install_user_sid' $Journal.install_sid
    Set-QtEvidenceValue $fresh.env 'package_manifest_sha256' $Journal.manifest_sha256
    $fresh.resume.engine = (Get-QtPaths -Root $Journal.live_root).EngineExe
    $identity = [ordered]@{}
    foreach ($key in @('cleanup_id','live_root','root_created_ticks','parent_volume_serial','parent_file_id','candidate_volume_serial','candidate_file_id')) {
        $identity[$key] = Get-QtEvidenceValue $Journal $key ''
    }
    Set-QtEvidenceValue $fresh 'initial_root' ([pscustomobject]$identity)
    return $fresh
}

function Restore-QtMissingInitialState {
    param([Parameter(Mandatory)] $Journal, [Parameter(Mandatory)][string] $JournalPath)
    if ($Journal.phase -cne 'copying') { throw 'STAGE_PHASE_INVALID' }
    Assert-QtCleanRootIdentity -Journal $Journal
    $path = (Get-QtPaths -Root $Journal.live_root).StateFile
    $partial = Read-QtStageState -Path $path
    if ($null -ne $partial) { Assert-QtInitialStateIdentity -State $partial -Journal $Journal }
    Assert-QtInitialContents -Journal $Journal -Root $Journal.live_root -AllowPayload:($null -ne $partial)
    $markers = @((Join-Path $Journal.live_root '.qtrade-clean-owner.json'), (Join-Path (Split-Path -Parent $JournalPath) 'clean-owner.json'))
    $seen = 0
    foreach ($marker in $markers) {
        if (Test-Path -LiteralPath $marker -ErrorAction Stop) {
            Assert-QtResumeEvidenceAcl -Path $marker
            Assert-QtCleanMarker -Journal $Journal -Path $marker
            $seen++
        }
    }
    if (-not $seen) { throw 'CLEAN_RECOVERY_EVIDENCE_MISSING' }
    if ($null -eq $partial) { $partial = New-QtInitialState -Journal $Journal }
    Assert-QtInitialStateIdentity -State $partial -Journal $Journal
    $owner = Get-QtCleanOwnership -LiveRoot $Journal.live_root -InstalledState $partial -InstallSid $Journal.install_sid
    Assert-QtNoInitialResources -Ownership $owner
    # Ownership and all resource queries precede the first recovery write.
    if (-not (Test-Path -LiteralPath $path -ErrorAction Stop)) {
        Write-QtInstallState -State $partial -Path $path | Out-Null
    }
    return $partial
}

function Resolve-QtInitialRoot {
    [CmdletBinding()]
    param([Parameter(Mandatory)] $Journal, [Parameter(Mandatory)] $Facts)
    $decision = [pscustomobject]@{ action = 'REJECT'; reason = 'INITIAL_ROOT_EVIDENCE_INVALID' }
    if ((Get-QtEvidenceValue $Journal 'init_protocol' 0) -ne 1 -or
        (Get-QtEvidenceValue $Facts 'parent_matches' $false) -ne $true -or
        (Get-QtEvidenceValue $Facts 'same_volume' $false) -ne $true) { return $decision }
    $candidate = Get-QtEvidenceValue $Facts 'candidate_exists'
    $live = Get-QtEvidenceValue $Facts 'live_exists'
    if ($candidate -isnot [bool] -or $live -isnot [bool] -or ($candidate -and $live)) { return $decision }
    switch ([string]$Journal.init_phase) {
        'intent' {
            if (-not $candidate -and -not $live) { $decision.action = 'CREATE' }
        }
        'building' {
            if ($candidate -and -not $live -and (Get-QtEvidenceValue $Facts 'candidate_matches' $false)) { $decision.action = 'BUILD' }
        }
        'ready' {
            if ($candidate -and -not $live -and (Get-QtEvidenceValue $Facts 'candidate_matches' $false) -and
                (Get-QtEvidenceValue $Facts 'contents_valid' $false)) { $decision.action = 'PUBLISH' }
        }
        'publish_intent' {
            if ((Get-QtEvidenceValue $Facts 'contents_valid' $false)) {
                if ($candidate -and -not $live -and (Get-QtEvidenceValue $Facts 'candidate_matches' $false)) { $decision.action = 'PUBLISH' }
                elseif ($live -and -not $candidate -and (Get-QtEvidenceValue $Facts 'live_matches' $false)) { $decision.action = 'RECORD_PUBLISHED' }
            }
        }
        'published' {
            if ($live -and -not $candidate -and (Get-QtEvidenceValue $Facts 'live_matches' $false) -and
                (Get-QtEvidenceValue $Facts 'contents_valid' $false)) { $decision.action = 'COPY' }
        }
    }
    if ($decision.action -ne 'REJECT') { $decision.reason = '' }
    return $decision
}

function Assert-QtInitialHandle {
    param([Parameter(Mandatory)] $Handle, [string] $Volume = '', [string] $FileId = '', [switch] $PublishParent)
    $identity = Get-QtDirectoryIdentity -Handle $Handle
    if (($Volume -and $identity.VolumeSerial -cne $Volume) -or ($FileId -and $identity.FileId -cne $FileId)) { throw 'INITIAL_ROOT_IDENTITY_CHANGED' }
    $acl = Get-QtDirectoryHandleAcl -Handle $Handle
    if ($PublishParent) {
        $check = Test-QtPublishParentAcl -Acl $acl
        if (-not $check.Ok) { throw $check.Reason }
    } elseif (-not (Test-QtInstallRootAcl -Acl $acl).Ok) { throw 'INITIAL_ROOT_ACL_FAILED' }
    return $identity
}

function Assert-QtInitialHashes {
    param([Parameter(Mandatory)] $Journal, [Parameter(Mandatory)][string] $Root)
    Assert-QtInitialContents -Journal $Journal -Root $Root -AllowPayload:($Journal.init_phase -eq 'published')
    $statePath = (Get-QtPaths -Root $Root).StateFile
    $markerPath = Join-Path $Root '.qtrade-clean-owner.json'
    foreach ($entry in @(@($statePath,'initial_state_sha256'),@($markerPath,'marker_sha256'))) {
        $expected = [string](Get-QtEvidenceValue $Journal $entry[1] '')
        if ($expected -cnotmatch '^[a-f0-9]{64}$' -or (Get-QtFileHash -Path $entry[0]) -cne $expected) { throw 'INITIAL_ROOT_HASH_MISMATCH' }
    }
}

function New-QtInitialRoot {
    [CmdletBinding()]
    param([Parameter(Mandatory)] $Journal, [Parameter(Mandatory)][string] $LiveRoot,
        [string] $JournalPath = '')
    if (-not $JournalPath) { $JournalPath = [string](Get-QtEvidenceValue $Journal 'journal_path' '') }
    if (-not $JournalPath) { throw 'INITIAL_JOURNAL_PATH_REQUIRED' }
    Initialize-QtDirectoryNative
    $owner = [pscustomobject]@{ CandidateHandle=$null; ParentHandle=$null; SourceParentHandle=$null; LiveHandle=$null
        CandidateIdentity=$null; ParentIdentity=$null; InitialStateSha256=''; MarkerSha256=''; State=$null; Action=''; JournalPath=$JournalPath }
    try {
        if ($Journal.live_root -cne $LiveRoot -or $Journal.cleanup_id -cnotmatch '^[a-f0-9]{32}$') { throw 'STAGE_IDENTITY_MISMATCH' }
        $stageRoot = Split-Path -Parent (Split-Path -Parent $JournalPath)
        $targetParent = Split-Path -Parent $LiveRoot
        $defaultCandidate = Join-Path $stageRoot ('initial-' + $Journal.cleanup_id)
        if (-not (Test-QtHasProperty $Journal 'init_protocol')) {
            if (Test-Path -LiteralPath $LiveRoot -ErrorAction Stop) { throw 'INITIAL_LIVE_ROOT_OCCUPIED' }
            foreach ($pair in @(@('init_protocol',1),@('init_phase','intent'),@('candidate_path',$defaultCandidate),
                    @('parent_volume_serial',''),@('parent_file_id',''),@('candidate_volume_serial',''),@('candidate_file_id',''),
                    @('initial_state_sha256',''),@('marker_sha256',''))) { Set-QtEvidenceValue $Journal $pair[0] $pair[1] }
        }
        if ($Journal.init_protocol -ne 1 -or $Journal.init_phase -notin @('intent','building','ready','publish_intent','published')) { throw 'INITIAL_PHASE_INVALID' }
        $candidatePath = [IO.Path]::GetFullPath([string]$Journal.candidate_path)
        $sourceParent = Split-Path -Parent $candidatePath
        if ($candidatePath -eq $LiveRoot -or $sourceParent -ine $stageRoot) { throw 'INITIAL_CANDIDATE_PATH_INVALID' }
        foreach ($path in @($sourceParent,$targetParent,$candidatePath,$LiveRoot)) {
            if (-not (Test-QtStagePath -Path $path)) { throw 'REPARSE_POINT_REFUSED' }
        }
        $owner.ParentHandle = Open-QtDirectoryHandle -Path $targetParent -Role Parent
        $parentId = Assert-QtInitialHandle -Handle $owner.ParentHandle -PublishParent
        $owner.SourceParentHandle = Open-QtDirectoryHandle -Path $sourceParent -Role Parent
        $sourceParentId = Assert-QtInitialHandle -Handle $owner.SourceParentHandle
        if ($sourceParentId.VolumeSerial -cne $parentId.VolumeSerial) { throw 'INITIAL_CROSS_VOLUME' }
        $candidateExists = Test-Path -LiteralPath $candidatePath -ErrorAction Stop
        $liveExists = Test-Path -LiteralPath $LiveRoot -ErrorAction Stop
        if ($Journal.init_phase -eq 'intent' -and -not $candidateExists -and -not $liveExists) {
            # This checkpoint is the only authority to create a new small root.
            Set-QtEvidenceValue $Journal 'parent_volume_serial' $parentId.VolumeSerial
            Set-QtEvidenceValue $Journal 'parent_file_id' $parentId.FileId
            Write-QtStageJournal -Journal $Journal -Path $JournalPath
        }
        $facts = [pscustomobject]@{ candidate_exists=$candidateExists; live_exists=$liveExists; same_volume=$true
            parent_matches=($parentId.VolumeSerial -ceq (Get-QtEvidenceValue $Journal 'parent_volume_serial' '') -and $parentId.FileId -ceq (Get-QtEvidenceValue $Journal 'parent_file_id' ''))
            candidate_matches=$false; live_matches=$false; contents_valid=$false }
        if ($candidateExists -and -not $liveExists -and $Journal.init_phase -ne 'intent') {
            if (-not (Get-QtEvidenceValue $Journal 'candidate_file_id' '')) { throw 'INITIAL_ROOT_EVIDENCE_MISSING' }
            $owner.CandidateHandle = Open-QtDirectoryHandle -Path $candidatePath -Role Source
            $identity = Assert-QtInitialHandle -Handle $owner.CandidateHandle -Volume $Journal.candidate_volume_serial -FileId $Journal.candidate_file_id
            $facts.same_volume = $identity.VolumeSerial -ceq $parentId.VolumeSerial
            $facts.candidate_matches = [string]$identity.CreatedTicks -ceq [string]$Journal.root_created_ticks
            if ($Journal.init_phase -eq 'building') { Assert-QtInitialContents -Journal $Journal -Root $candidatePath -Building }
            else { Assert-QtInitialHashes -Journal $Journal -Root $candidatePath; $facts.contents_valid=$true }
        } elseif ($liveExists -and -not $candidateExists -and $Journal.init_phase -in @('publish_intent','published')) {
            $owner.LiveHandle = Open-QtDirectoryHandle -Path $LiveRoot -Role Source
            $identity = Assert-QtInitialHandle -Handle $owner.LiveHandle -Volume $Journal.candidate_volume_serial -FileId $Journal.candidate_file_id
            $facts.same_volume = $identity.VolumeSerial -ceq $parentId.VolumeSerial
            $facts.live_matches = [string]$identity.CreatedTicks -ceq [string]$Journal.root_created_ticks
            Assert-QtInitialHashes -Journal $Journal -Root $LiveRoot
            $facts.contents_valid = $true
        }
        $decision = Resolve-QtInitialRoot -Journal $Journal -Facts $facts
        if ($decision.action -eq 'REJECT') { throw $decision.reason }
        if ($decision.action -eq 'CREATE') {
            $null = Assert-QtInitialHandle -Handle $owner.ParentHandle -Volume $parentId.VolumeSerial -FileId $parentId.FileId -PublishParent
            $null = Assert-QtInitialHandle -Handle $owner.SourceParentHandle -Volume $sourceParentId.VolumeSerial -FileId $sourceParentId.FileId
            $owner.CandidateHandle = New-QtSecureDirectory -ParentHandle $owner.SourceParentHandle -Leaf (Split-Path -Leaf $candidatePath)
            $identity = Assert-QtInitialHandle -Handle $owner.CandidateHandle
            if ($identity.VolumeSerial -cne $parentId.VolumeSerial) { throw 'INITIAL_CROSS_VOLUME' }
            Set-QtEvidenceValue $Journal 'candidate_volume_serial' $identity.VolumeSerial
            Set-QtEvidenceValue $Journal 'candidate_file_id' $identity.FileId
            $Journal.root_created_ticks = $identity.CreatedTicks
            $Journal.init_phase = 'building'
            Write-QtStageJournal -Journal $Journal -Path $JournalPath
            $decision.action = 'BUILD'
        }
        if ($decision.action -eq 'BUILD') {
            Assert-QtInitialContents -Journal $Journal -Root $candidatePath -Building
            $candidatePaths = Get-QtPaths -Root $candidatePath
            if (-not (Test-Path -LiteralPath $candidatePaths.Install -ErrorAction Stop)) {
                $installHandle = New-QtSecureDirectory -ParentHandle $owner.CandidateHandle -Leaf 'install'
                $installHandle.Dispose()
            }
            $owner.State = Read-QtStageState -Path $candidatePaths.StateFile
            if ($null -eq $owner.State) {
                $owner.State = New-QtInitialState -Journal $Journal
                Write-QtInstallState -State $owner.State -Path $candidatePaths.StateFile | Out-Null
            }
            Assert-QtInitialStateIdentity -State $owner.State -Journal $Journal
            Set-QtEvidenceValue $Journal 'initial_state_sha256' (Get-QtFileHash -Path $candidatePaths.StateFile)
            Write-QtStageJournal -Journal $Journal -Path $JournalPath
            $marker = Join-Path $candidatePath '.qtrade-clean-owner.json'
            if (Test-Path -LiteralPath $marker -ErrorAction Stop) { Assert-QtCleanMarker -Journal $Journal -Path $marker }
            else { Write-QtCleanMarker -Journal $Journal -Path $marker }
            Set-QtEvidenceValue $Journal 'marker_sha256' (Get-QtFileHash -Path $marker)
            $stageMarker = Join-Path (Split-Path -Parent $JournalPath) 'clean-owner.json'
            if (Test-Path -LiteralPath $stageMarker -ErrorAction Stop) {
                Assert-QtResumeEvidenceAcl -Path $stageMarker
                $previous = Read-QtTextFile -Path $stageMarker | ConvertFrom-Json -ErrorAction Stop
                foreach ($key in @('cleanup_id','manifest_sha256','install_sid','live_root')) {
                    if ([string](Get-QtEvidenceValue $previous $key '') -cne [string]$Journal.$key) { throw 'CLEAN_MARKER_MISMATCH' }
                }
            }
            Write-QtCleanMarker -Journal $Journal -Path $stageMarker
            Assert-QtInitialHashes -Journal $Journal -Root $candidatePath
            $Journal.init_phase = 'ready'
            Write-QtStageJournal -Journal $Journal -Path $JournalPath
            $decision.action = 'PUBLISH'
        }
        if ($decision.action -eq 'RECORD_PUBLISHED') {
            $Journal.init_phase = 'published'
            Write-QtStageJournal -Journal $Journal -Path $JournalPath
            $decision.action = 'COPY'
        }
        $owner.Action = $decision.action
        $owner.ParentIdentity = $parentId
        $rootHandle = if ($null -ne $owner.CandidateHandle) { $owner.CandidateHandle } else { $owner.LiveHandle }
        $owner.CandidateIdentity = Get-QtDirectoryIdentity -Handle $rootHandle
        $owner.InitialStateSha256 = [string]$Journal.initial_state_sha256
        $owner.MarkerSha256 = [string]$Journal.marker_sha256
        if ($null -eq $owner.State) {
            $rootPath = if ($null -ne $owner.CandidateHandle) { $candidatePath } else { $LiveRoot }
            $owner.State = Read-QtStageState -Path (Get-QtPaths -Root $rootPath).StateFile
        }
        return $owner
    } catch {
        foreach ($h in @($owner.CandidateHandle,$owner.ParentHandle,$owner.SourceParentHandle,$owner.LiveHandle)) { if ($null -ne $h) { $h.Dispose() } }
        throw
    }
}
