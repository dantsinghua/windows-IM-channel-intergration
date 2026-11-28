# Protocol-only OS boundary. Never a substitute for product native assembly.
#requires -Version 5.1
function Assert-B3DirectoryFakePath([string]$Path){
    $full=[IO.Path]::GetFullPath($Path).TrimEnd('\')
    if($full -ne $script:B3DirectoryRoot -and -not $full.StartsWith($script:B3DirectoryRoot+'\',[StringComparison]::OrdinalIgnoreCase)){
        throw 'DIRECTORY_FAKE_ESCAPED_TEST_ROOT'
    }
    return $full
}
function New-B3DirectoryFakeHandle([string]$Path,[string]$Role){
    $full=Assert-B3DirectoryFakePath $Path
    if(-not [IO.Directory]::Exists($full)){throw 'DIRECTORY_FAKE_PATH_MISSING'}
    if(-not $script:B3DirectoryIds.ContainsKey($full)){
        $script:B3DirectoryIds[$full]=[pscustomobject]@{VolumeSerial='fixture-volume';FileId=[guid]::NewGuid().ToString('N');CreatedTicks=[string]([IO.Directory]::GetCreationTimeUtc($full).Ticks)}
    }
    $h=[pscustomobject]@{Path=$full;Role=$Role;Identity=$script:B3DirectoryIds[$full];IsClosed=$false}
    $h | Add-Member -MemberType ScriptMethod -Name Dispose -Value {$this.IsClosed=$true}
    $script:B3DirectoryHandles.Add($h)
    return $h
}
function Initialize-B3DirectoryFakes([string]$Root,[switch]$PathAcl){
    $script:B3DirectoryRoot=[IO.Path]::GetFullPath($Root).TrimEnd('\')
    $script:B3DirectoryIds=@{}
    $script:B3DirectoryHandles=New-Object Collections.Generic.List[object]
    $script:B3DirectoryAcl=[Security.AccessControl.DirectorySecurity]::new()
    $script:B3DirectoryAcl.SetSecurityDescriptorSddlForm('O:SYG:SYD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;BU)')
    Mock -ModuleName QTrade.Stage Initialize-QtDirectoryNative { }
    Mock -ModuleName QTrade.Stage Open-QtDirectoryHandle {
        param($Path,$Role)
        New-B3DirectoryFakeHandle $Path $Role
    }
    Mock -ModuleName QTrade.Stage Get-QtDirectoryIdentity {
        param($Handle)
        if($Handle.IsClosed){throw 'DIRECTORY_FAKE_CLOSED_HANDLE'}
        $Handle.Identity
    }
    Mock -ModuleName QTrade.Stage Get-QtDirectoryHandleAcl {
        param($Handle)
        if($Handle.IsClosed){throw 'DIRECTORY_FAKE_CLOSED_HANDLE'}
        $script:B3DirectoryAcl
    }
    Mock -ModuleName QTrade.Stage New-QtSecureDirectory {
        param($ParentHandle,$Leaf)
        if($ParentHandle.IsClosed -or $Leaf -match '[\\/:]' -or $Leaf -in @('.','..','')){throw 'DIRECTORY_FAKE_INVALID_CREATE'}
        $path=Assert-B3DirectoryFakePath (Join-Path $ParentHandle.Path $Leaf)
        if(Test-Path -LiteralPath $path){throw 'DIRECTORY_FAKE_ALREADY_EXISTS'}
        [IO.Directory]::CreateDirectory($path) | Out-Null
        New-B3DirectoryFakeHandle $path 'Source'
    }
    Mock -ModuleName QTrade.Stage Invoke-QtDirectoryPublish {
        param($SourceHandle,$ParentHandle,$Leaf)
        if($SourceHandle.IsClosed -or $ParentHandle.IsClosed -or $SourceHandle.Role -ne 'Source' -or $ParentHandle.Role -ne 'Parent'){throw 'DIRECTORY_FAKE_INVALID_HANDLE'}
        if($Leaf -match '[\\/:]' -or $Leaf -in @('.','..','')){throw 'DIRECTORY_FAKE_INVALID_LEAF'}
        $source=Assert-B3DirectoryFakePath $SourceHandle.Path
        $target=Assert-B3DirectoryFakePath (Join-Path $ParentHandle.Path $Leaf)
        if(Test-Path -LiteralPath $target){return [pscustomobject]@{Ok=$false;NtStatus=-1073741771;IoStatus=-1073741771;Win32Error=183}}
        if($SourceHandle.Identity.VolumeSerial -ne $ParentHandle.Identity.VolumeSerial){return [pscustomobject]@{Ok=$false;NtStatus=-1073741612;IoStatus=-1073741612;Win32Error=17}}
        [IO.Directory]::Move($source,$target)
        foreach($key in @($script:B3DirectoryIds.Keys)){
            if($key -eq $source -or $key.StartsWith($source+'\',[StringComparison]::OrdinalIgnoreCase)){
                $record=$script:B3DirectoryIds[$key];$script:B3DirectoryIds.Remove($key)
                $script:B3DirectoryIds[$target+$key.Substring($source.Length)]=$record
            }
        }
        # A real lease retains its opening path; identity remains bound to it.
        [pscustomobject]@{Ok=$true;NtStatus=0;IoStatus=0;Win32Error=0}
    }
    if($PathAcl){
        Mock -ModuleName QTrade.Stage Get-QtAcl {param($Path);$null=Assert-B3DirectoryFakePath $Path;$script:B3DirectoryAcl}
    }
}
