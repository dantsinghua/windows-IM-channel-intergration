# Selected Nt primitive gates and independent raw controls.
# Selected Nt Primitive/RawNt tests; product helper assembly is still required.
#requires -Version 5.1
BeforeAll {
    if(Test-Path -LiteralPath 'C:\ProgramData\QTrade'){throw 'PROTECTED_ROOT_EXISTS'}
    $script:NativeRoot=Join-Path $TestDrive ('b3-i3-native-'+[guid]::NewGuid().ToString('N'))
    if(Test-Path -LiteralPath $script:NativeRoot){throw 'TEST_ROOT_ALREADY_EXISTS'}
    if(-not ([IO.Path]::GetFullPath($script:NativeRoot)).StartsWith(([IO.Path]::GetFullPath($TestDrive)).TrimEnd('\')+'\')){throw 'TEST_ROOT_OUTSIDE_TESTDRIVE'}
    [IO.Directory]::CreateDirectory($script:NativeRoot) | Out-Null
    $script:NativeToken=[guid]::NewGuid().ToString('N')
    $script:SecondRoot=$null;$script:SecondToken=$null;$script:SecondId=$null
    $script:NativeMarker=Join-Path $script:NativeRoot '.b3-i3-owner.json'
    [IO.File]::WriteAllText($script:NativeMarker,(@{token=$script:NativeToken;pid=$PID;root=$script:NativeRoot} | ConvertTo-Json),[Text.UTF8Encoding]::new($false))
    $script:NativeSid=[Security.Principal.WindowsIdentity]::GetCurrent().User
    $script:NativeAcl=[Security.AccessControl.DirectorySecurity]::new()
    $script:NativeAcl.SetOwner($script:NativeSid)
    $script:NativeAcl.SetAccessRuleProtection($true,$false)
    foreach($nativeAclSid in @($script:NativeSid,[Security.Principal.SecurityIdentifier]::new('S-1-5-18'),[Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'))){
        $rule=[Security.AccessControl.FileSystemAccessRule]::new($nativeAclSid,[Security.AccessControl.FileSystemRights]::FullControl,
            [Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit',[Security.AccessControl.PropagationFlags]::None,[Security.AccessControl.AccessControlType]::Allow)
        $script:NativeAcl.AddAccessRule($rule)
    }
    [IO.Directory]::SetAccessControl($script:NativeRoot,$script:NativeAcl)
    $script:NativeSd=$script:NativeAcl.GetSecurityDescriptorBinaryForm()
    $compiler=Join-Path $script:NativeRoot 'compiler'
    [IO.Directory]::CreateDirectory($compiler) | Out-Null
    $savedTemp=$env:TEMP;$savedTmp=$env:TMP
    try{
        $env:TEMP=$compiler;$env:TMP=$compiler
        Add-Type -TypeDefinition @'
using System;
using System.IO;
using System.Text;
using System.Collections.Generic;
using System.ComponentModel;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
public sealed class QtB3NativeDirectoryProbe {
    [StructLayout(LayoutKind.Sequential)] struct RenameLayout {
        public uint Flags; public IntPtr RootDirectory; public uint FileNameLength; public ushort FirstCharacter;
    }
    [StructLayout(LayoutKind.Sequential)] struct IoStatusBlock {
        public IntPtr StatusOrPointer; public UIntPtr Information;
    }
    public sealed class NtRenameResult {
        public int Status, IoStatus, BufferLength;
        public uint Win32Error;
        public ulong Information;
    }
    [StructLayout(LayoutKind.Sequential)] struct SA {
        public int Length; public IntPtr Descriptor;
        [MarshalAs(UnmanagedType.Bool)] public bool Inherit;
    }
    [StructLayout(LayoutKind.Sequential)] struct Info {
        public uint Attributes;
        public System.Runtime.InteropServices.ComTypes.FILETIME Created, Accessed, Written;
        public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool CreateDirectoryW(string path, ref SA attributes);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern SafeFileHandle CreateFileW(string path, uint access, uint share, IntPtr sa, uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool GetFileInformationByHandle(SafeFileHandle handle, out Info info);
    [DllImport("ntdll.dll", ExactSpelling=true)]
    static extern int NtSetInformationFile(SafeFileHandle handle, out IoStatusBlock iosb, IntPtr data, uint size, int kind);
    [DllImport("ntdll.dll", ExactSpelling=true)]
    static extern uint RtlNtStatusToDosError(int status);
    readonly string root;
    string secondRoot;
    readonly HashSet<IntPtr> handles = new HashSet<IntPtr>();
    public QtB3NativeDirectoryProbe(string ownedRoot) {
        root=Path.GetFullPath(ownedRoot).TrimEnd(Path.DirectorySeparatorChar);
        if(!Directory.Exists(root) || !File.Exists(Path.Combine(root,".b3-i3-owner.json"))) throw new InvalidOperationException("OWNED_TEST_ROOT_REQUIRED");
    }
    string Bound(string path) {
        string p=Path.GetFullPath(path).TrimEnd(Path.DirectorySeparatorChar);
        bool primary=p.Equals(root,StringComparison.OrdinalIgnoreCase) || p.StartsWith(root+"\\",StringComparison.OrdinalIgnoreCase);
        bool secondary=secondRoot!=null && (p.Equals(secondRoot,StringComparison.OrdinalIgnoreCase) || p.StartsWith(secondRoot+"\\",StringComparison.OrdinalIgnoreCase));
        if(!primary && !secondary) throw new InvalidOperationException("OUTSIDE_OWNED_TEST_ROOT");
        return p;
    }
    void Owned(SafeFileHandle h) {
        if(h.IsInvalid || h.IsClosed || !handles.Contains(h.DangerousGetHandle())) throw new InvalidOperationException("UNOWNED_HANDLE");
    }
    public void CreateSecure(string path, byte[] descriptor) {
        string p=Bound(path);
        var pin=GCHandle.Alloc(descriptor,GCHandleType.Pinned);
        try {
            SA sa=new SA(); sa.Length=Marshal.SizeOf(typeof(SA)); sa.Descriptor=pin.AddrOfPinnedObject();
            if(!CreateDirectoryW(p,ref sa)) throw new Win32Exception(Marshal.GetLastWin32Error());
        } finally {pin.Free();}
    }
    public SafeFileHandle Open(string path) { return OpenAccess(path,0x00110080,1); }
    public string CreateSecondFixtureRoot(string driveRoot, byte[] descriptor, string token) {
        Guid parsed;
        string drive=Path.GetPathRoot(Path.GetFullPath(driveRoot));
        if(secondRoot!=null || !Guid.TryParseExact(token,"N",out parsed) ||
            !Path.GetFullPath(driveRoot).TrimEnd('\\').Equals(drive.TrimEnd('\\'),StringComparison.OrdinalIgnoreCase) ||
            drive.Equals(Path.GetPathRoot(root),StringComparison.OrdinalIgnoreCase)) throw new InvalidOperationException("INVALID_SECOND_TEST_ROOT");
        string p=Path.Combine(drive,"b3-i3-native-"+token);
        var pin=GCHandle.Alloc(descriptor,GCHandleType.Pinned);
        try {
            SA sa=new SA();sa.Length=Marshal.SizeOf(typeof(SA));sa.Descriptor=pin.AddrOfPinnedObject();
            if(!CreateDirectoryW(p,ref sa)) throw new Win32Exception(Marshal.GetLastWin32Error());
        } finally {pin.Free();}
        secondRoot=p;
        string proof="{\"token\":\""+token+"\",\"pid\":"+System.Diagnostics.Process.GetCurrentProcess().Id+
            ",\"root\":\""+p.Replace("\\","\\\\")+"\"}";
        File.WriteAllText(Path.Combine(p,".b3-i3-owner.json"),proof,new UTF8Encoding(false));
        return p;
    }
    public SafeFileHandle OpenParentTraverse(string path) { return OpenAccess(path,0x001000A0,3); }
    public SafeFileHandle OpenIdentityRead(string path) { return OpenAccess(path,0x00100080,7); }
    public static int[] Layout() {
        return new int[]{IntPtr.Size,Marshal.OffsetOf(typeof(RenameLayout),"RootDirectory").ToInt32(),
            Marshal.OffsetOf(typeof(RenameLayout),"FileNameLength").ToInt32(),
            Marshal.OffsetOf(typeof(RenameLayout),"FirstCharacter").ToInt32(),Marshal.SizeOf(typeof(RenameLayout))};
    }
    public static int IoStatusSize() { return Marshal.SizeOf(typeof(IoStatusBlock)); }
    public NtRenameResult NtRenameNoReplace(SafeFileHandle source, SafeFileHandle parent, string leaf) {
        Owned(source);Owned(parent);
        if(String.IsNullOrEmpty(leaf) || leaf=="." || leaf==".." || leaf.IndexOfAny(new char[]{'\\','/',':'})>=0) throw new InvalidOperationException("FIXED_LEAF_ONLY");
        byte[] name=Encoding.Unicode.GetBytes(leaf);
        int[] layout=Layout();int size=layout[4]+name.Length;
        IntPtr buffer=Marshal.AllocHGlobal(size);
        try {
            Marshal.Copy(new byte[size],0,buffer,size);
            Marshal.WriteIntPtr(buffer,layout[1],parent.DangerousGetHandle());
            Marshal.WriteInt32(buffer,layout[2],name.Length);
            Marshal.Copy(name,0,IntPtr.Add(buffer,layout[3]),name.Length);
            IoStatusBlock io;
            // Standard user-mode native API; same owned handles and token.
            int status=NtSetInformationFile(source,out io,buffer,(uint)size,10);
            GC.KeepAlive(parent);
            return new NtRenameResult {Status=status,IoStatus=unchecked((int)io.StatusOrPointer.ToInt64()),
                Information=io.Information.ToUInt64(),BufferLength=size,
                Win32Error=status==0 ? 0 : RtlNtStatusToDosError(status)};
        } finally {Marshal.FreeHGlobal(buffer);}
    }
    SafeFileHandle OpenAccess(string path, uint access, uint share) {
        string p=Bound(path);
        // DELETE | READ_ATTRIBUTES | SYNCHRONIZE, read sharing only.
        var h=CreateFileW(p,access,share,IntPtr.Zero,3,0x02200000,IntPtr.Zero);
        if(h.IsInvalid) {int e=Marshal.GetLastWin32Error();h.Dispose();throw new Win32Exception(e);}
        Info i;
        if(!GetFileInformationByHandle(h,out i)) {int e=Marshal.GetLastWin32Error();h.Dispose();throw new Win32Exception(e);}
        if((i.Attributes & 0x400)!=0 || (i.Attributes & 0x10)==0) {h.Dispose();throw new InvalidOperationException("NON_DIRECTORY_OR_REPARSE");}
        handles.Add(h.DangerousGetHandle());return h;
    }
    public string Identity(SafeFileHandle h) {
        Owned(h);Info i;
        if(!GetFileInformationByHandle(h,out i)) throw new Win32Exception(Marshal.GetLastWin32Error());
        return i.Volume.ToString("X8")+":"+i.IndexHigh.ToString("X8")+i.IndexLow.ToString("X8");
    }

}
'@
    }finally{$env:TEMP=$savedTemp;$env:TMP=$savedTmp}
    $script:NativeProbe=[QtB3NativeDirectoryProbe]::new($script:NativeRoot)
    $script:NativeAudit=New-Object Collections.Generic.List[object]
    $rootHandle=$script:NativeProbe.Open($script:NativeRoot)
    try{$script:NativeRootId=$script:NativeProbe.Identity($rootHandle)}finally{$rootHandle.Dispose()}
    $script:NativeAudit.Add([pscustomobject]@{kind='owned-root';path=$script:NativeRoot;pid=$PID;identity=$script:NativeRootId
        owner_matches=((Get-Acl -LiteralPath $script:NativeRoot).GetOwner([Security.Principal.SecurityIdentifier]).Value -eq $script:NativeSid.Value)
        filesystem=([IO.DriveInfo]::new([IO.Path]::GetPathRoot($script:NativeRoot))).DriveFormat
        os_version=[Environment]::OSVersion.Version.ToString();pointer_bytes=[IntPtr]::Size
        layer='Primitive/RawNt';product_helper_exercised=$false})
    function Assert-I3NativeOwner {
        $marker=[IO.File]::ReadAllText($script:NativeMarker) | ConvertFrom-Json
        if($marker.token -ne $script:NativeToken -or $marker.pid -ne $PID -or $marker.root -ne $script:NativeRoot){throw 'OWNERSHIP_MARKER_CHANGED'}
        $h=$script:NativeProbe.Open($script:NativeRoot)
        try{if($script:NativeProbe.Identity($h) -ne $script:NativeRootId){throw 'TEST_ROOT_IDENTITY_CHANGED'}}finally{$h.Dispose()}
    }
    function Invoke-I3SelectedPrimitive($Source,$Parent,[string]$Leaf){
        # Explicit OS primitive seam. No automatic product-helper fallback.
        $script:NativeProbe.NtRenameNoReplace($Source,$Parent,$Leaf)
    }
}
AfterAll {
    if($script:SecondRoot){
        $proof=[IO.File]::ReadAllText((Join-Path $script:SecondRoot '.b3-i3-owner.json')) | ConvertFrom-Json
        if($proof.token -ne $script:SecondToken -or $proof.pid -ne $PID -or $proof.root -ne $script:SecondRoot){throw 'SECOND_ROOT_OWNERSHIP_CHANGED'}
        $h=$script:NativeProbe.OpenIdentityRead($script:SecondRoot)
        try{if($script:NativeProbe.Identity($h) -ne $script:SecondId){throw 'SECOND_ROOT_IDENTITY_CHANGED'}}finally{$h.Dispose()}
        foreach($entry in @(Get-ChildItem -LiteralPath $script:SecondRoot -Force -Recurse)){
            if($entry.Attributes -band [IO.FileAttributes]::ReparsePoint){throw 'UNEXPECTED_REPARSE_IN_SECOND_ROOT'}
            if(-not $entry.PSIsContainer -and $entry.FullName -ne (Join-Path $script:SecondRoot '.b3-i3-owner.json')){throw 'UNEXPECTED_SECOND_ROOT_CONTENT'}
        }
        Write-Output ('OWNED_SECOND_ROOT_REMOVE='+$script:SecondRoot)
        [IO.Directory]::Delete($script:SecondRoot,$true)
        $script:NativeAudit.Add([pscustomobject]@{kind='second-root-cleanup';path=$script:SecondRoot;exists=(Test-Path -LiteralPath $script:SecondRoot)})
    }
    if($script:NativeAudit -and $env:QT_B3_I3_EVIDENCE){
        $auditName=if($env:QT_B3_I3_NATIVE_LABEL){'native-observations-'+$env:QT_B3_I3_NATIVE_LABEL+'.json'}else{'native-observations.json'}
        $script:NativeAudit | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $env:QT_B3_I3_EVIDENCE $auditName) -Encoding UTF8
    }
    (Test-Path -LiteralPath 'C:\ProgramData\QTrade') | Should -BeFalse
}

Describe 'Selected Nt Primitive contract (product helper not yet exercised)' -Tag 'Primitive' {
    BeforeEach {
        Assert-I3NativeOwner
        $script:NtCase=Join-Path $script:NativeRoot ([guid]::NewGuid().ToString('N'))
        $script:NativeProbe.CreateSecure($script:NtCase,$script:NativeSd)
        $script:NtStage=Join-Path $script:NtCase 'protected-stage'
        $script:NtParent=Join-Path $script:NtCase 'protected-parent'
        $script:NativeProbe.CreateSecure($script:NtStage,$script:NativeSd)
        $script:NativeProbe.CreateSecure($script:NtParent,$script:NativeSd)
        $script:NtCandidate=Join-Path $script:NtStage 'candidate'
        $script:NativeProbe.CreateSecure($script:NtCandidate,$script:NativeSd)
        [IO.File]::WriteAllText((Join-Path $script:NtCandidate '.qtrade-clean-owner.json'),'{"fixture":true}',[Text.UTF8Encoding]::new($false))
        [IO.Directory]::CreateDirectory((Join-Path $script:NtCandidate 'install')) | Out-Null
        [IO.File]::WriteAllText((Join-Path $script:NtCandidate 'install\install_state.json'),'{"state":"PRECHECK"}',[Text.UTF8Encoding]::new($false))
    }
    It 'uses the x64 IO_STATUS_BLOCK layout without querying or changing privileges' {
        [IntPtr]::Size | Should -Be 8
        [QtB3NativeDirectoryProbe]::IoStatusSize() | Should -Be 16
    }
    It 'publishes Unicode across protected directories using held source and parent handles' {
        $source=$script:NativeProbe.Open($script:NtCandidate);$parent=$null
        try{
            $parent=$script:NativeProbe.OpenParentTraverse($script:NtParent)
            $before=$script:NativeProbe.Identity($source);$parentBefore=$script:NativeProbe.Identity($parent)
            $before.Split(':')[0] | Should -Be $parentBefore.Split(':')[0]
            $leaf='live-'+[char]0x6D4B+[char]0x8BD5
            (Test-Path -LiteralPath $script:NtCandidate) | Should -BeTrue
            (Test-Path -LiteralPath (Join-Path $script:NtParent $leaf)) | Should -BeFalse
            $script:NativeProbe.Identity($source) | Should -Be $before
            $r=Invoke-I3SelectedPrimitive -Source $source -Parent $parent -Leaf $leaf
            $after=$script:NativeProbe.Identity($source)
            $script:NativeAudit.Add([pscustomobject]@{kind='selected-nt-unicode-publish';status=('0x'+$r.Status.ToString('X8'));io_status=('0x'+$r.IoStatus.ToString('X8'));error=$r.Win32Error;buffer_bytes=$r.BufferLength;source_before=$before;source_after=$after;parent_before=$parentBefore;parent_after=$script:NativeProbe.Identity($parent);parent_access='001000A0';parent_share=3;relative_leaf=$true;replace=$false})
            $r.Status | Should -Be 0
            $r.IoStatus | Should -Be 0
            $after | Should -Be $before
            $script:NativeProbe.Identity($parent) | Should -Be $parentBefore
            $live=Join-Path $script:NtParent $leaf
            (Test-Path -LiteralPath $script:NtCandidate) | Should -BeFalse
            $liveHandle=$script:NativeProbe.OpenIdentityRead($live)
            try{
                $liveId=$script:NativeProbe.Identity($liveHandle)
                $liveId | Should -Be $before
                $script:NativeAudit.Add([pscustomobject]@{kind='selected-nt-live-identity';source_identity=$before;live_identity=$liveId;source_handle_still_held=(-not $source.IsClosed)})
            }finally{$liveHandle.Dispose()}
            [IO.File]::ReadAllText((Join-Path $live 'install\install_state.json')) | Should -Be '{"state":"PRECHECK"}'
            @(Get-ChildItem -LiteralPath $live -File -Recurse | Measure-Object -Property Length -Sum)[0].Sum | Should -BeLessThan 4096
        }finally{if($parent){$parent.Dispose()};$source.Dispose()}
    }
    It 'refuses a target occupied after both handles are held without replacing its contents' {
        $source=$script:NativeProbe.Open($script:NtCandidate);$parent=$null
        try{
            $parent=$script:NativeProbe.OpenParentTraverse($script:NtParent)
            $before=$script:NativeProbe.Identity($source)
            $occupied=Join-Path $script:NtParent 'occupied'
            $script:NativeProbe.CreateSecure($occupied,$script:NativeSd)
            [IO.File]::WriteAllText((Join-Path $occupied 'keep.txt'),'target-owner')
            $r=Invoke-I3SelectedPrimitive -Source $source -Parent $parent -Leaf 'occupied'
            $script:NativeAudit.Add([pscustomobject]@{kind='selected-nt-target-occupied';status=('0x'+$r.Status.ToString('X8'));io_status=('0x'+$r.IoStatus.ToString('X8'));error=$r.Win32Error;source_identity=$before})
            $r.Status | Should -Not -Be 0
            $r.Win32Error | Should -BeIn @(5,80,183)
            $script:NativeProbe.Identity($source) | Should -Be $before
            [IO.File]::ReadAllText((Join-Path $occupied 'keep.txt')) | Should -Be 'target-owner'
            (Test-Path -LiteralPath $script:NtCandidate) | Should -BeTrue
        }finally{if($parent){$parent.Dispose()};$source.Dispose()}
    }
    It 'blocks source substitution and then publishes the original identity through the same handle' {
        $source=$script:NativeProbe.Open($script:NtCandidate);$parent=$null
        try{
            $parent=$script:NativeProbe.OpenParentTraverse($script:NtParent)
            $before=$script:NativeProbe.Identity($source);$errorCode=0
            try{[IO.Directory]::Move($script:NtCandidate,(Join-Path $script:NtStage 'substitute'))}catch{
                $e=$_.Exception;while($e.InnerException){$e=$e.InnerException};$errorCode=$e.HResult -band 65535
            }
            $errorCode | Should -Be 32
            $r=Invoke-I3SelectedPrimitive -Source $source -Parent $parent -Leaf 'live'
            $script:NativeAudit.Add([pscustomobject]@{kind='selected-nt-source-substitution';blocked_error=$errorCode;status=('0x'+$r.Status.ToString('X8'));source_before=$before;source_after=$script:NativeProbe.Identity($source)})
            $r.Status | Should -Be 0
            $script:NativeProbe.Identity($source) | Should -Be $before
        }finally{if($parent){$parent.Dispose()};$source.Dispose()}
    }
    It 'pins the minimal-access parent against replacement while permitting the held-handle publish' {
        $source=$script:NativeProbe.Open($script:NtCandidate);$parent=$null
        try{
            $parent=$script:NativeProbe.OpenParentTraverse($script:NtParent)
            $parentId=$script:NativeProbe.Identity($parent);$errorCode=0
            try{[IO.Directory]::Move($script:NtParent,(Join-Path $script:NtCase 'parent-substitute'))}catch{
                $e=$_.Exception;while($e.InnerException){$e=$e.InnerException};$errorCode=$e.HResult -band 65535
            }
            $errorCode | Should -Be 32
            $r=Invoke-I3SelectedPrimitive -Source $source -Parent $parent -Leaf 'live'
            $script:NativeAudit.Add([pscustomobject]@{kind='selected-nt-parent-substitution';blocked_error=$errorCode;status=('0x'+$r.Status.ToString('X8'));parent_before=$parentId;parent_after=$script:NativeProbe.Identity($parent)})
            $r.Status | Should -Be 0
            $script:NativeProbe.Identity($parent) | Should -Be $parentId
        }finally{if($parent){$parent.Dispose()};$source.Dispose()}
    }
}

Describe 'Selected Nt Primitive root and cross-volume boundaries' -Tag 'Primitive' {
    BeforeEach {
        Assert-I3NativeOwner
        $script:ExtraCase=Join-Path $script:NativeRoot ([guid]::NewGuid().ToString('N'))
        $script:NativeProbe.CreateSecure($script:ExtraCase,$script:NativeSd)
        $script:ExtraCandidate=Join-Path $script:ExtraCase 'candidate'
        $script:NativeProbe.CreateSecure($script:ExtraCandidate,$script:NativeSd)
        [IO.File]::WriteAllText((Join-Path $script:ExtraCandidate '.qtrade-clean-owner.json'),'{"fixture":true}',[Text.UTF8Encoding]::new($false))
    }
    It 'creates with protected DACL and refuses to claim an existing candidate' {
        $acl=Get-Acl -LiteralPath $script:ExtraCandidate
        $acl.AreAccessRulesProtected | Should -BeTrue
        ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -eq $script:NativeSid.Value) | Should -BeTrue
        $rules=$acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])
        @($rules | Where-Object {$_.IdentityReference.Value -notin @($script:NativeSid.Value,'S-1-5-18','S-1-5-32-544')}).Count | Should -Be 0
        $before=[IO.File]::ReadAllText((Join-Path $script:ExtraCandidate '.qtrade-clean-owner.json'))
        {$script:NativeProbe.CreateSecure($script:ExtraCandidate,$script:NativeSd)} | Should -Throw
        [IO.File]::ReadAllText((Join-Path $script:ExtraCandidate '.qtrade-clean-owner.json')) | Should -Be $before
        ([QtB3NativeDirectoryProbe]::Layout() -join ',') | Should -Be '8,8,16,20,24'
    }
    It 'rejects path traversal before invoking the selected native entry' {
        $source=$script:NativeProbe.Open($script:ExtraCandidate);$parent=$null
        try{
            $parent=$script:NativeProbe.OpenParentTraverse($script:ExtraCase)
            {Invoke-I3SelectedPrimitive $source $parent '..\foreign'} | Should -Throw '*FIXED_LEAF_ONLY*'
        }finally{if($parent){$parent.Dispose()};$source.Dispose()}
    }
    It 'rejects a real crossing to another existing NTFS volume without copying or removing source' {
        $drive=@([IO.DriveInfo]::GetDrives() | Where-Object {$_.IsReady -and $_.DriveType -eq 'Fixed' -and $_.DriveFormat -eq 'NTFS' -and $_.Name -ne [IO.Path]::GetPathRoot($script:NativeRoot)}) | Select-Object -First 1
        if(-not $drive){throw 'NATIVE_SECOND_VOLUME_UNAVAILABLE_NOT_A_NATIVE_PASS'}
        $script:SecondToken=[guid]::NewGuid().ToString('N')
        Write-Output ('OWNED_SECOND_ROOT_INTENT='+(Join-Path $drive.Name ('b3-i3-native-'+$script:SecondToken)))
        $script:SecondRoot=$script:NativeProbe.CreateSecondFixtureRoot($drive.Name,$script:NativeSd,$script:SecondToken)
        $h=$script:NativeProbe.OpenIdentityRead($script:SecondRoot)
        try{$script:SecondId=$script:NativeProbe.Identity($h)}finally{$h.Dispose()}
        $ownerMatches=(Get-Acl -LiteralPath $script:SecondRoot).GetOwner([Security.Principal.SecurityIdentifier]).Value -eq $script:NativeSid.Value
        $ownerMatches | Should -BeTrue
        $script:NativeAudit.Add([pscustomobject]@{kind='owned-second-root';path=$script:SecondRoot;identity=$script:SecondId;owner_matches=$ownerMatches;pid=$PID})
        $targetParent=Join-Path $script:SecondRoot ('cross-parent-'+[guid]::NewGuid().ToString('N'))
        $script:NativeProbe.CreateSecure($targetParent,$script:NativeSd)
        $source=$script:NativeProbe.Open($script:ExtraCandidate);$parent=$null
        try{
            $parent=$script:NativeProbe.OpenParentTraverse($targetParent)
            $before=$script:NativeProbe.Identity($source);$parentId=$script:NativeProbe.Identity($parent)
            $before.Split(':')[0] | Should -Not -Be $parentId.Split(':')[0]
            $r=Invoke-I3SelectedPrimitive $source $parent 'live'
            $r.Status | Should -Not -Be 0;$r.Win32Error | Should -Be 17
            $script:NativeProbe.Identity($source) | Should -Be $before
            (Test-Path -LiteralPath $script:ExtraCandidate) | Should -BeTrue
            (Test-Path -LiteralPath (Join-Path $targetParent 'live')) | Should -BeFalse
            $script:NativeAudit.Add([pscustomobject]@{kind='selected-cross-volume';ntstatus=('0x'+$r.Status.ToString('X8'));error=$r.Win32Error;source_identity=$before;parent_identity=$parentId;not_native=$false})
        }finally{if($parent){$parent.Dispose()};$source.Dispose()}
    }
}

Describe 'RawNt five controls (OS only, not product assembly)' -Tag 'RawNt' {
    BeforeEach {
        Assert-I3NativeOwner
        $script:NtCase=Join-Path $script:NativeRoot ([guid]::NewGuid().ToString('N'))
        $script:NativeProbe.CreateSecure($script:NtCase,$script:NativeSd)
        $script:NtStage=Join-Path $script:NtCase 'protected-stage'
        $script:NtParent=Join-Path $script:NtCase 'protected-parent'
        $script:NativeProbe.CreateSecure($script:NtStage,$script:NativeSd)
        $script:NativeProbe.CreateSecure($script:NtParent,$script:NativeSd)
        $script:NtCandidate=Join-Path $script:NtStage 'candidate'
        $script:NativeProbe.CreateSecure($script:NtCandidate,$script:NativeSd)
        [IO.File]::WriteAllText((Join-Path $script:NtCandidate '.qtrade-clean-owner.json'),'{"fixture":true}',[Text.UTF8Encoding]::new($false))
        [IO.Directory]::CreateDirectory((Join-Path $script:NtCandidate 'install')) | Out-Null
        [IO.File]::WriteAllText((Join-Path $script:NtCandidate 'install\install_state.json'),'{"state":"PRECHECK"}',[Text.UTF8Encoding]::new($false))
    }
    It 'uses the x64 IO_STATUS_BLOCK layout without querying or changing privileges' {
        [IntPtr]::Size | Should -Be 8
        [QtB3NativeDirectoryProbe]::IoStatusSize() | Should -Be 16
    }
    It 'publishes Unicode across protected directories using held source and parent handles' {
        $source=$script:NativeProbe.Open($script:NtCandidate);$parent=$null
        try{
            $parent=$script:NativeProbe.OpenParentTraverse($script:NtParent)
            $before=$script:NativeProbe.Identity($source);$parentBefore=$script:NativeProbe.Identity($parent)
            $before.Split(':')[0] | Should -Be $parentBefore.Split(':')[0]
            $leaf='live-'+[char]0x6D4B+[char]0x8BD5
            (Test-Path -LiteralPath $script:NtCandidate) | Should -BeTrue
            (Test-Path -LiteralPath (Join-Path $script:NtParent $leaf)) | Should -BeFalse
            $script:NativeProbe.Identity($source) | Should -Be $before
            $r=$script:NativeProbe.NtRenameNoReplace($source,$parent,$leaf)
            $after=$script:NativeProbe.Identity($source)
            $script:NativeAudit.Add([pscustomobject]@{kind='raw-nt-unicode-publish';status=('0x'+$r.Status.ToString('X8'));io_status=('0x'+$r.IoStatus.ToString('X8'));error=$r.Win32Error;buffer_bytes=$r.BufferLength;source_before=$before;source_after=$after;parent_before=$parentBefore;parent_after=$script:NativeProbe.Identity($parent);parent_access='001000A0';parent_share=3;relative_leaf=$true;replace=$false})
            $r.Status | Should -Be 0
            $r.IoStatus | Should -Be 0
            $after | Should -Be $before
            $script:NativeProbe.Identity($parent) | Should -Be $parentBefore
            $live=Join-Path $script:NtParent $leaf
            (Test-Path -LiteralPath $script:NtCandidate) | Should -BeFalse
            $liveHandle=$script:NativeProbe.OpenIdentityRead($live)
            try{
                $liveId=$script:NativeProbe.Identity($liveHandle)
                $liveId | Should -Be $before
                $script:NativeAudit.Add([pscustomobject]@{kind='raw-nt-live-identity';source_identity=$before;live_identity=$liveId;source_handle_still_held=(-not $source.IsClosed)})
            }finally{$liveHandle.Dispose()}
            [IO.File]::ReadAllText((Join-Path $live 'install\install_state.json')) | Should -Be '{"state":"PRECHECK"}'
            @(Get-ChildItem -LiteralPath $live -File -Recurse | Measure-Object -Property Length -Sum)[0].Sum | Should -BeLessThan 4096
        }finally{if($parent){$parent.Dispose()};$source.Dispose()}
    }
    It 'refuses a target occupied after both handles are held without replacing its contents' {
        $source=$script:NativeProbe.Open($script:NtCandidate);$parent=$null
        try{
            $parent=$script:NativeProbe.OpenParentTraverse($script:NtParent)
            $before=$script:NativeProbe.Identity($source)
            $occupied=Join-Path $script:NtParent 'occupied'
            $script:NativeProbe.CreateSecure($occupied,$script:NativeSd)
            [IO.File]::WriteAllText((Join-Path $occupied 'keep.txt'),'target-owner')
            $r=$script:NativeProbe.NtRenameNoReplace($source,$parent,'occupied')
            $script:NativeAudit.Add([pscustomobject]@{kind='raw-nt-target-occupied';status=('0x'+$r.Status.ToString('X8'));io_status=('0x'+$r.IoStatus.ToString('X8'));error=$r.Win32Error;source_identity=$before})
            $r.Status | Should -Not -Be 0
            $r.Win32Error | Should -BeIn @(5,80,183)
            $script:NativeProbe.Identity($source) | Should -Be $before
            [IO.File]::ReadAllText((Join-Path $occupied 'keep.txt')) | Should -Be 'target-owner'
            (Test-Path -LiteralPath $script:NtCandidate) | Should -BeTrue
        }finally{if($parent){$parent.Dispose()};$source.Dispose()}
    }
    It 'blocks source substitution and then publishes the original identity through the same handle' {
        $source=$script:NativeProbe.Open($script:NtCandidate);$parent=$null
        try{
            $parent=$script:NativeProbe.OpenParentTraverse($script:NtParent)
            $before=$script:NativeProbe.Identity($source);$errorCode=0
            try{[IO.Directory]::Move($script:NtCandidate,(Join-Path $script:NtStage 'substitute'))}catch{
                $e=$_.Exception;while($e.InnerException){$e=$e.InnerException};$errorCode=$e.HResult -band 65535
            }
            $errorCode | Should -Be 32
            $r=$script:NativeProbe.NtRenameNoReplace($source,$parent,'live')
            $script:NativeAudit.Add([pscustomobject]@{kind='raw-nt-source-substitution';blocked_error=$errorCode;status=('0x'+$r.Status.ToString('X8'));source_before=$before;source_after=$script:NativeProbe.Identity($source)})
            $r.Status | Should -Be 0
            $script:NativeProbe.Identity($source) | Should -Be $before
        }finally{if($parent){$parent.Dispose()};$source.Dispose()}
    }
    It 'pins the minimal-access parent against replacement while permitting the held-handle publish' {
        $source=$script:NativeProbe.Open($script:NtCandidate);$parent=$null
        try{
            $parent=$script:NativeProbe.OpenParentTraverse($script:NtParent)
            $parentId=$script:NativeProbe.Identity($parent);$errorCode=0
            try{[IO.Directory]::Move($script:NtParent,(Join-Path $script:NtCase 'parent-substitute'))}catch{
                $e=$_.Exception;while($e.InnerException){$e=$e.InnerException};$errorCode=$e.HResult -band 65535
            }
            $errorCode | Should -Be 32
            $r=$script:NativeProbe.NtRenameNoReplace($source,$parent,'live')
            $script:NativeAudit.Add([pscustomobject]@{kind='raw-nt-parent-substitution';blocked_error=$errorCode;status=('0x'+$r.Status.ToString('X8'));parent_before=$parentId;parent_after=$script:NativeProbe.Identity($parent)})
            $r.Status | Should -Be 0
            $script:NativeProbe.Identity($parent) | Should -Be $parentId
        }finally{if($parent){$parent.Dispose()};$source.Dispose()}
    }
}
