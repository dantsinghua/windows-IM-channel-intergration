# Parent ACL contract: pure managed descriptors and fake handle observations.
# No Set-Acl, native creation, registry, service or ProgramData writes.
#requires -Version 5.1
BeforeAll {
    if(Test-Path -LiteralPath 'C:\ProgramData\QTrade'){throw 'PROTECTED_ROOT_EXISTS'}
    $modules=$env:QT_B3_I3_MODULES
    if(-not $modules){$modules=Join-Path $PSScriptRoot '..\engine\modules'}
    foreach($m in @('Native','State','Acl','Directory','Stage')){Import-Module (Join-Path $modules ('QTrade.'+$m+'.psm1')) -DisableNameChecking}
    function New-ParentAcl([string]$Sddl){
        $acl=[Security.AccessControl.DirectorySecurity]::new()
        $acl.SetSecurityDescriptorSddlForm($Sddl)
        return $acl
    }
    function Invoke-ParentAclObservation($Acl){
        if(Get-Command Test-QtPublishParentAcl -ErrorAction SilentlyContinue){
            return Test-QtPublishParentAcl -Acl $Acl
        }
        # The existing candidate really applies its exact root check here.
        # Missing new API is not the reason these behavior tests turn red.
        $script:ObservedParentAcl=$Acl
        try{
            & (Get-Module QTrade.Stage) {param($h) Assert-QtInitialHandle -Handle $h} $script:ParentHandle | Out-Null
            return [pscustomobject]@{Ok=$true;Reason=''}
        }catch{return [pscustomobject]@{Ok=$false;Reason=$_.Exception.Message}}
    }
    $script:Exact='O:SYG:SYD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;BU)'
    # Matches the read-only ProgramData observation supplied by the controller.
    $script:SystemLayout='O:SYG:SYD:P(A;OICIIO;GA;;;CO)(A;OICI;0x1f01ff;;;SY)(A;OICI;0x1f01ff;;;BA)(A;OICI;0x1200a9;;;BU)(A;CI;0x116;;;BU)'
}
AfterAll {(Test-Path -LiteralPath 'C:\ProgramData\QTrade') | Should -BeFalse}

Describe 'I3 target parent safety differs from the exact candidate ACL' {
    BeforeEach {
        $script:ParentHandle=[pscustomobject]@{Path=(Join-Path $TestDrive 'parent');Role='Parent'}
        Mock -ModuleName QTrade.Stage Get-QtDirectoryIdentity {[pscustomobject]@{VolumeSerial='fixture-volume';FileId='fixture-parent';CreatedTicks='1'}}
        Mock -ModuleName QTrade.Stage Get-QtDirectoryHandleAcl {$script:ObservedParentAcl}
        Mock -ModuleName QTrade.Stage Set-QtInstallRootAcl {throw 'FORBIDDEN_PARENT_ACL_WRITE'}
        Mock -ModuleName QTrade.Native Invoke-QtProcess {throw 'FORBIDDEN_NATIVE'}
    }
    It 'accepts the observed protected ProgramData layout without changing its descriptor' {
        $acl=New-ParentAcl $script:SystemLayout
        $before=[Convert]::ToBase64String($acl.GetSecurityDescriptorBinaryForm())
        $r=Invoke-ParentAclObservation $acl
        $r.Ok | Should -BeTrue -Because $r.Reason
        [Convert]::ToBase64String($acl.GetSecurityDescriptorBinaryForm()) | Should -Be $before
        Should -Invoke -ModuleName QTrade.Stage Set-QtInstallRootAcl -Times 0 -Exactly
    }
    It 'accepts Creator Owner generic-all when it is inherit-only rather than current-parent authority' {
        (Invoke-ParentAclObservation (New-ParentAcl ($script:Exact+'(A;OICIIO;GA;;;CO)'))).Ok | Should -BeTrue
    }
    It 'expands trusted generic-all to effective full control' {
        $s='O:SYG:SYD:P(A;OICI;GA;;;SY)(A;OICI;GA;;;BA)(A;OICI;0x1200a9;;;BU)'
        (Invoke-ParentAclObservation (New-ParentAcl $s)).Ok | Should -BeTrue
    }
    It 'permits known generic read/write/execute without replacement rights for an untrusted principal' {
        $s=$script:Exact+'(A;;GRGWGX;;;S-1-5-21-11-22-33-2002)'
        (Invoke-ParentAclObservation (New-ParentAcl $s)).Ok | Should -BeTrue
    }
    It 'rejects current-parent dangerous mask <Mask> granted to <Sid>' -ForEach @(
        @{Mask='0x40';Sid='BU'},@{Mask='0x10000';Sid='BU'},@{Mask='0x40000';Sid='BU'},@{Mask='0x80000';Sid='BU'},
        @{Mask='0x40';Sid='S-1-5-21-11-22-33-2002'},@{Mask='0x10000';Sid='S-1-5-21-11-22-33-2002'},
        @{Mask='0x40000';Sid='S-1-5-21-11-22-33-2002'},@{Mask='0x80000';Sid='S-1-5-21-11-22-33-2002'}
    ) {
        (Invoke-ParentAclObservation (New-ParentAcl ($script:Exact+'(A;;'+$Mask+';;;'+$Sid+')'))).Ok | Should -BeFalse
    }
    It 'does not ignore untrusted generic-all grants' {
        (Invoke-ParentAclObservation (New-ParentAcl ($script:Exact+'(A;;GA;;;S-1-5-21-11-22-33-2002)'))).Ok | Should -BeFalse
    }
    It 'rejects unknown access-mask bits even when familiar read rights are present' {
        (Invoke-ParentAclObservation (New-ParentAcl ($script:Exact.Replace('0x1200a9','0x1202a9')))).Ok | Should -BeFalse
    }
    It 'rejects an untrusted owner despite a familiar exact DACL' {
        (Invoke-ParentAclObservation (New-ParentAcl ($script:Exact.Replace('O:SY','O:S-1-5-21-11-22-33-2002')))).Ok | Should -BeFalse
    }
    It 'rejects an unprotected parent DACL' {
        (Invoke-ParentAclObservation (New-ParentAcl ($script:Exact.Replace('D:P','D:')))).Ok | Should -BeFalse
    }
    It 'rejects a null DACL rather than treating no listed ACEs as safe' {
        $flags=[Security.AccessControl.ControlFlags]'DiscretionaryAclPresent,DiscretionaryAclProtected,SelfRelative'
        $sid=[Security.Principal.SecurityIdentifier]::new('S-1-5-18')
        $raw=[Security.AccessControl.RawSecurityDescriptor]::new($flags,$sid,$sid,$null,$null)
        $bytes=New-Object byte[] $raw.BinaryLength;$raw.GetBinaryForm($bytes,0)
        $acl=[Security.AccessControl.DirectorySecurity]::new();$acl.SetSecurityDescriptorBinaryForm($bytes)
        (Invoke-ParentAclObservation $acl).Ok | Should -BeFalse
    }
    It 'does not infer effective trusted full control from Allow ACEs while a Deny removes it' {
        $s=$script:Exact.Replace('D:P','D:P(D;;0x10000;;;BA)')
        (Invoke-ParentAclObservation (New-ParentAcl $s)).Ok | Should -BeFalse
    }
    It 'rejects callback ACEs rather than guessing their condition' {
        $raw=[Security.AccessControl.RawSecurityDescriptor]::new($script:Exact)
        $ace=[Security.AccessControl.CommonAce]::new([Security.AccessControl.AceFlags]::None,
            [Security.AccessControl.AceQualifier]::AccessAllowed,1,[Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'),$true,[byte[]]@(0,0,0,0))
        $raw.DiscretionaryAcl.InsertAce($raw.DiscretionaryAcl.Count,$ace)
        $bytes=New-Object byte[] $raw.BinaryLength;$raw.GetBinaryForm($bytes,0)
        $acl=[Security.AccessControl.DirectorySecurity]::new();$acl.SetSecurityDescriptorBinaryForm($bytes)
        (Invoke-ParentAclObservation $acl).Ok | Should -BeFalse
    }
}
