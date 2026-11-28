function Get-QtPreflightThresholds {
    [CmdletBinding()]
    param()
    return [ordered]@{
        min_windows_build = $script:QtMinWindowsBuild
        disk_hard_gb      = $script:QtDiskHardGB
        disk_recommend_gb = $script:QtDiskRecommendGB
        sfx_disk_rough_gb = $script:QtSfxDiskRoughGB
        min_memory_gb     = $script:QtMinMemoryGB
        warn_memory_gb    = $script:QtWarnMemoryGB
    }
}
function Get-QtPolicyReasons { [CmdletBinding()] param() return , $script:QtPolicyReasons }
function Get-QtPrecheckTargets { [CmdletBinding()] param() return , $script:QtPrecheckTargets }

function Get-QtWindowsFacts {
    [CmdletBinding()]
    param()
    $cv = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion'
    $build = 0
    [void][int]::TryParse([string](Get-QtRegistryValue -Path $cv -Name 'CurrentBuildNumber'), [ref]$build)
    $ubr = Get-QtRegistryValue -Path $cv -Name 'UBR'
    $edition = [string](Get-QtRegistryValue -Path $cv -Name 'EditionID')
    return [pscustomobject]@{
        win_build       = $build
        win_ubr         = if ($null -eq $ubr) { 0 } else { [int]$ubr }
        display_version = [string](Get-QtRegistryValue -Path $cv -Name 'DisplayVersion')
        edition         = $edition
        product_name    = [string](Get-QtRegistryValue -Path $cv -Name 'ProductName')
        ltsc            = ($edition -in @('EnterpriseS', 'IoTEnterpriseS'))
        x64             = ([Environment]::Is64BitOperatingSystem -and $env:PROCESSOR_ARCHITECTURE -eq 'AMD64')
        uac_enabled     = ((Get-QtRegistryValue -Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' -Name 'EnableLUA') -ne 0)
    }
}

function Get-QtWslPolicyFacts {
    [CmdletBinding()]
    param()
    $values = [ordered]@{}
    foreach ($k in $script:QtWslPolicyKeys) {
        $values[$k] = Get-QtRegistryValue -Path $script:QtWslPolicyPath -Name $k
    }
    $wsus = ((Get-QtRegistryValue -Path 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU' -Name 'UseWUServer') -eq 1) -and
            ((Get-QtRegistryValue -Path 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate' -Name 'RepairContentServerSource') -ne 1)
    return [pscustomobject]@{
        Values                = $values
        CustomKernelForbidden = ($null -ne $values['AllowCustomKernelUserSetting'] -and [int]$values['AllowCustomKernelUserSetting'] -eq 0)
        WsusBlocksFod         = [bool]$wsus
    }
}

function Set-QtPreflightDistroFacts {
    param($Facts, $VmpState, $WslState)
    $distros = Get-QtRegisteredDistro
    $Facts.distros = $distros
    $Facts.other_distros = @($distros | Where-Object { $_.name -ne 'qtrade' -and $_.name -notlike 'docker-*' } | ForEach-Object { $_.name })
    $coex = Get-QtCoexistenceFacts -DistroNames @($distros | ForEach-Object { $_.name })
    $Facts.docker_desktop = $coex.docker_desktop
    $Facts.vmware = $coex.vmware
    $Facts.virtualbox = $coex.virtualbox

    $ver = Invoke-QtWsl -WslArgs @('--version') -TimeoutSec 30
    $status = Invoke-QtWsl -WslArgs @('--status') -TimeoutSec 30
    $wslVersion = Get-QtWslVersionString -Output $ver.StdOut
    $Facts.wsl_version = $wslVersion
    $Facts.wsl_state = Get-QtWslStateFromProbe -Probe ([pscustomobject]@{
            VirtOk         = $true
            PolicyBlocked  = $false
            FeatureVmp     = $vmpState
            FeatureWsl     = $wslState
            WslExeExists   = (Test-QtPath -Path (Join-Path (Get-QtEnvironmentPath -Name 'SystemRoot') 'System32\wsl.exe'))
            VersionOk      = ($ver.ExitCode -eq 0 -and $wslVersion -ne '')
            VersionString  = $wslVersion
            StatusOk       = ($status.ExitCode -eq 0)
            AllDistrosV1   = ($distros.Count -gt 0 -and @($distros | Where-Object { $_.version -ne 1 }).Count -eq 0)
            DefaultVersion = 2
        })
}
