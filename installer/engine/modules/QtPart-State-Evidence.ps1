function Get-QtEvidenceValue {
    param($Object, [string] $Name, $Default = $null)
    if ($Object -is [System.Collections.IDictionary]) {
        if ($Object.Contains($Name)) { return $Object[$Name] }
        return $Default
    }
    if ($null -ne $Object -and (Test-QtHasProperty $Object $Name)) { return $Object.$Name }
    return $Default
}

function Set-QtEvidenceValue {
    param([Parameter(Mandatory)] $Object, [string] $Name, $Value)
    if ($Object -is [System.Collections.IDictionary]) { $Object[$Name] = $Value }
    else { $Object | Add-Member -NotePropertyName $Name -NotePropertyValue $Value -Force }
}

function Get-QtTextSha256 {
    param([AllowEmptyString()][string] $Text)
    $hash = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($Text)))).Replace('-', '').ToLowerInvariant() }
    finally { $hash.Dispose() }
}

function Get-QtBootIdentity {
    $os = @(Get-QtCim -ClassName 'Win32_OperatingSystem')
    if ($os.Count -ne 1 -or -not $os[0].LastBootUpTime) { throw 'BOOT_ID_UNKNOWN' }
    return ([datetime]$os[0].LastBootUpTime).ToUniversalTime().ToString('o')
}

function Get-QtKernelSwitchEvidence {
    param([Parameter(Mandatory)] $State)
    if (-not (Get-QtEvidenceValue $State 'wslconfig')) {
        Set-QtEvidenceValue $State 'wslconfig' ([pscustomobject]@{})
    }
    $sw = Get-QtEvidenceValue $State.wslconfig 'switch'
    if ($null -eq $sw) {
        $sw = [pscustomobject]@{ attempt_id = [guid]::NewGuid().ToString('N'); phase = ''; original_failure = ''
            config_before_hash = ''; config_after_hash = ''; target_kernel_line = ''; baseline_uname = ''
            kcheck_identity = ''; boot_id = ''; shutdown_attempts = 0; rollback_stage = ''; rollback_result = $null; runonce_pending = $false }
        Set-QtEvidenceValue $State.wslconfig 'switch' $sw
    }
    return $sw
}

function Resolve-QtResumeAction {
    [CmdletBinding()]
    param([AllowNull()] $State, [AllowNull()] $Facts, [ValidateSet('resume','retry-kernel','rollback-kernel')][string] $Intent = 'resume')
    $result = [pscustomobject]@{ action = 'REJECT'; step = ''; index = -1; return_step = ''; reason = 'RESUME_IDENTITY_UNKNOWN'; evidence_revision = (Get-QtEvidenceValue $Facts 'evidence_revision' 0) }
    if ($null -eq $State -or $null -eq $Facts) { return $result }
    if ((Get-QtEvidenceValue $Facts 'reason' '') -eq 'FACTS_QUERY_FAILED') { $result.reason = 'FACTS_QUERY_FAILED'; return $result }
    if ((Get-QtEvidenceValue $Facts 'identity_matches' $false) -ne $true -or
        (Get-QtEvidenceValue $Facts 'package_matches' $false) -ne $true) { return $result }
    $name = [string]$State.state
    $chain = Get-QtStateChain
    $failed = Split-QtFailedState $name
    if (($name -like 'FAILED:*' -and ($null -eq $failed -or $chain -notcontains $failed.Step)) -or
        ($name -notlike 'FAILED:*' -and (Get-QtStateNames) -notcontains $name)) { $result.reason = 'RESUME_STATE_UNKNOWN'; return $result }
    $sw = Get-QtEvidenceValue $State.wslconfig 'switch'
    $phase = [string](Get-QtEvidenceValue $sw 'phase' '')
    if ($phase -notin @('','prepared','config_write_intent','target_pending','target_verified','rollback_pending','rollback_failed','rolled_back')) { $result.reason = 'SWITCH_PHASE_UNKNOWN'; return $result }
    if ($name -eq 'DONE') { $result.action = 'COMPLETE'; $result.reason = 'ALREADY_COMPLETE'; return $result }
    if ($phase -eq 'rollback_pending' -or ($Intent -eq 'rollback-kernel' -and $phase -in @('target_pending','target_verified','rollback_failed'))) {
        $result.action = 'ROLLBACK'; $result.step = 'rollback-kernel'; $result.reason = 'ROLLBACK_REQUIRED'; return $result
    }
    if ($phase -in @('rolled_back','rollback_failed') -or $name -eq 'KERNEL_ROLLED_BACK') {
        if ($Intent -eq 'retry-kernel' -and $phase -ne 'rollback_failed') { $result.step = 'KERNEL_STAGED' }
        else {
            $result.action = 'WAIT_USER'
            $result.reason = if ($phase -eq 'rollback_failed') { 'ROLLBACK_RETRY_REQUIRES_INTENT' } else { 'KERNEL_RETRY_REQUIRES_INTENT' }
            return $result
        }
    } elseif ($Intent -ne 'resume') { $result.reason = 'INTENT_NOT_APPLICABLE'; return $result }
    if ($null -ne $State.parked -and -not $result.step) { $result.action = 'WAIT_USER'; $result.reason = 'PARKED'; return $result }
    if (-not $result.step) {
        if ($name -eq 'REBOOT_PENDING') {
            if ((Get-QtEvidenceValue $Facts 'reboot_observed' $false) -eq $true) { $result.step = 'WSL_FEATURE' }
            else { $result.action = 'WAIT_REBOOT'; $result.reason = 'REBOOT_NOT_OBSERVED'; return $result }
        } elseif ($phase -eq 'config_write_intent' -or $State.substate -eq 'wslconfig_writing') {
            switch (Get-QtEvidenceValue $Facts 'config_relation' 'unknown') {
                'before' { $result.step = 'KERNEL_STAGED' }
                'target' { $result.step = 'KERNEL_VERIFIED' }
                default { $result.reason = 'CONFIG_WRITE_UNRESOLVED'; return $result }
            }
        } elseif ($phase -eq 'target_pending' -or $name -eq 'WSLCONFIG_WRITTEN') { $result.step = 'KERNEL_VERIFIED' }
        elseif ($phase -eq 'prepared') { $result.step = 'WSLCONFIG_WRITTEN' }
        else { $result.step = Get-QtResumeStep $name }
    }
    if ($result.step -eq 'KERNEL_VERIFIED' -and (Get-QtEvidenceValue $Facts 'shutdown_failed' $false) -eq $true -and
        (Get-QtEvidenceValue $Facts 'reboot_observed' $false) -ne $true) {
        $result.step = ''; $result.action = 'WAIT_REBOOT'; $result.reason = 'SHUTDOWN_FAILED'; return $result
    }
    $completed = [string](Get-QtEvidenceValue $Facts 'completed_intent' '')
    if ($completed) {
        $retryable = $completed -in @('DISTRO_IMPORTED','WINAGENT_INSTALLED','IMAGES_LOADED') -and
            $completed -ceq (Get-QtEvidenceValue $Facts 'retryable_intent' '')
        $proven = (Get-QtEvidenceValue $Facts 'intent_proven' $false) -eq $true
        if ($completed -ne $result.step -or (-not $proven -and -not $retryable)) {
            $result.step = ''; $result.reason = 'SIDE_EFFECT_UNRESOLVED'; return $result
        }
        if ($proven) {
            $result.step = Get-QtResumeStep $completed
            $name = $completed
        }
    }
    if ($result.step -in @('DISTRO_IMPORTED','WINAGENT_INSTALLED','IMAGES_LOADED','CLIENTS_CHECKED','SELFTEST_OK','DONE') -and
        (Get-QtEvidenceValue $Facts 'kernel_verified' $false) -ne $true) {
        $result.step = ''; $result.reason = 'KERNEL_EVIDENCE_MISMATCH'; return $result
    }
    if ($result.step -in @('WINAGENT_INSTALLED','IMAGES_LOADED','CLIENTS_CHECKED','SELFTEST_OK','DONE') -and
        (Get-QtEvidenceValue $Facts 'distro_complete' $false) -ne $true) {
        $result.step = ''; $result.reason = 'DISTRO_EVIDENCE_MISMATCH'; return $result
    }
    $images = (Get-QtEvidenceValue $Facts 'images_complete' $false) -eq $true -and
        (Get-QtEvidenceValue $Facts 'rootfs_valid' $false) -eq $true -and (Get-QtEvidenceValue $Facts 'bridge_valid' $false) -eq $true
    $wa = (Get-QtEvidenceValue $Facts 'winagent_complete' $false) -eq $true -and
        (Get-QtEvidenceValue $Facts 'token_bound' $false) -eq $true -and (Get-QtEvidenceValue $Facts 'firstboot_complete' $false) -eq $true
    if ($name -in @('CLIENTS_CHECKED','SELFTEST_OK') -or ($failed -and $failed.Step -in @('SELFTEST_OK','DONE'))) {
        if (-not $images) { $result.step = 'IMAGES_LOADED'; $result.return_step = 'SELFTEST_OK' }
        if (-not $wa) { $result.step = ''; $result.reason = 'WINAGENT_EVIDENCE_UNKNOWN'; return $result }
    } elseif ($name -eq 'IMAGES_LOADED') {
        if (-not $wa) { $result.step = 'WINAGENT_INSTALLED' }
        elseif (-not $images) { $result.step = 'IMAGES_LOADED' }
        elseif ((Get-QtEvidenceValue $State.resume 'return_step' '') -eq 'SELFTEST_OK') { $result.step = 'SELFTEST_OK' }
    }
    $result.index = [array]::IndexOf($chain, $result.step) - 1
    if ($result.step -eq 'PRECHECK') {
        $result.action = 'RUN_STEP'; $result.reason = 'PRECHECK_RETRY'; return $result
    }
    if ($result.index -lt 0) { $result.step = ''; $result.index = -1; $result.reason = 'RESUME_STEP_UNKNOWN'; return $result }
    $result.action = if ($result.step -eq 'KERNEL_VERIFIED') { 'VERIFY_TARGET' } else { 'RUN_STEP' }
    $result.reason = 'TRUSTED_RESUME'
    return $result
}

function Set-QtStepEvidence {
    param([Parameter(Mandatory)] $State, [Parameter(Mandatory)][string] $Step, $Identity, $Checks,
        [switch] $Complete, [switch] $NewAttempt)
    $resume = $State.resume
    Set-QtEvidenceValue $resume 'contract_version' 1
    Set-QtEvidenceValue $resume 'revision' (([int](Get-QtEvidenceValue $resume 'revision' 0)) + 1)
    if (-not (Get-QtEvidenceValue $resume 'step_evidence')) { Set-QtEvidenceValue $resume 'step_evidence' ([pscustomobject]@{}) }
    $record = Get-QtEvidenceValue $resume.step_evidence $Step
    if (-not $record -or $NewAttempt) {
        $record = [pscustomobject]@{ attempt_id = [guid]::NewGuid().ToString('N'); started_at = Get-QtIso8601; completed_at = ''
            package_hash = (Get-QtEvidenceValue $State.env 'package_manifest_sha256' (Get-QtEvidenceValue $State 'package_manifest_sha256' '')); identity = $Identity; checks = $Checks }
        Set-QtEvidenceValue $resume.step_evidence $Step $record
    }
    if ($null -ne $Identity) { $record.identity = $Identity }
    if ($null -ne $Checks) { $record.checks = $Checks }
    if ($Complete) { $record.completed_at = Get-QtIso8601 }
    return $record
}
