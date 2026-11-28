# Narrow directory creation, identity and held-handle publication boundary.
# Author: B3 executor, 2026-11-02. Product helper; independent native gates remain separate.
#requires -Version 5.1
Set-StrictMode -Version Latest
Import-Module (Join-Path $PSScriptRoot 'QTrade.Native.psm1') -DisableNameChecking
Import-Module (Join-Path $PSScriptRoot 'QTrade.Acl.psm1') -DisableNameChecking

function Initialize-QtDirectoryNative {
    [CmdletBinding()] param()
    if (-not ('QTrade.InitialDirectory' -as [type])) {
        Add-Type -ErrorAction Stop -TypeDefinition @'
using System;
using System.IO;
using System.Text;
using System.ComponentModel;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
namespace QTrade {
    public sealed class DirectoryIdentity {
        public string VolumeSerial, FileId, CreatedTicks;
    }
    public sealed class DirectoryLease : IDisposable {
        internal readonly SafeFileHandle Handle;
        public readonly string Path, Role;
        internal DirectoryLease(SafeFileHandle handle, string path, string role) { Handle=handle; Path=path; Role=role; }
        public void Dispose() { Handle.Dispose(); }
    }
    public sealed class DirectoryPublishResult {
        public bool Ok;
        public int NtStatus, IoStatus;
        public uint Win32Error;
    }
    public static class InitialDirectory {
        [StructLayout(LayoutKind.Sequential)] struct SecurityAttributes {
            public int Length; public IntPtr Descriptor; [MarshalAs(UnmanagedType.Bool)] public bool Inherit;
        }
        [StructLayout(LayoutKind.Sequential)] struct FileInfo {
            public uint Attributes;
            public System.Runtime.InteropServices.ComTypes.FILETIME Created, Accessed, Written;
            public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
        }
        [StructLayout(LayoutKind.Sequential)] struct FileIdInfo {
            public ulong VolumeSerial; [MarshalAs(UnmanagedType.ByValArray, SizeConst=16)] public byte[] Id;
        }
        [StructLayout(LayoutKind.Sequential)] struct RenameInfo {
            public uint Flags; public IntPtr Parent; public uint NameLength; public ushort Name;
        }
        [StructLayout(LayoutKind.Sequential)] struct IoStatusBlock { public IntPtr Status; public UIntPtr Information; }
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        static extern SafeFileHandle CreateFileW(string path, uint access, uint share, IntPtr sa, uint disposition, uint flags, IntPtr template);
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        static extern bool CreateDirectoryW(string path, ref SecurityAttributes attributes);
        [DllImport("kernel32.dll", SetLastError=true)]
        static extern bool GetFileInformationByHandle(SafeFileHandle handle, out FileInfo info);
        [DllImport("kernel32.dll", SetLastError=true)]
        static extern bool GetFileInformationByHandleEx(SafeFileHandle handle, int kind, out FileIdInfo info, uint size);
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        static extern uint GetFinalPathNameByHandleW(SafeFileHandle handle, StringBuilder path, uint size, uint flags);
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        static extern bool GetVolumeInformationByHandleW(SafeFileHandle handle, StringBuilder name, uint nameSize, out uint serial, out uint maxName, out uint flags, StringBuilder fs, uint fsSize);
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] static extern IntPtr GetModuleHandleW(string name);
        [DllImport("kernel32.dll", CharSet=CharSet.Ansi, ExactSpelling=true)] static extern IntPtr GetProcAddress(IntPtr module, string name);
        [DllImport("kernel32.dll")] static extern IntPtr LocalFree(IntPtr data);
        [DllImport("advapi32.dll")] static extern uint GetSecurityInfo(SafeFileHandle handle, int type, uint flags, out IntPtr owner, out IntPtr group, out IntPtr dacl, out IntPtr sacl, out IntPtr descriptor);
        [DllImport("advapi32.dll")] static extern uint GetSecurityDescriptorLength(IntPtr descriptor);
        [DllImport("ntdll.dll", ExactSpelling=true)] static extern int NtSetInformationFile(SafeFileHandle handle, out IoStatusBlock io, IntPtr data, uint size, int kind);
        [DllImport("ntdll.dll", ExactSpelling=true)] static extern uint RtlNtStatusToDosError(int status);

        public static void Capability() {
            if(Environment.OSVersion.Platform!=PlatformID.Win32NT || IntPtr.Size!=8 ||
                Marshal.OffsetOf(typeof(RenameInfo),"Parent").ToInt32()!=8 ||
                Marshal.OffsetOf(typeof(RenameInfo),"NameLength").ToInt32()!=16 ||
                Marshal.OffsetOf(typeof(RenameInfo),"Name").ToInt32()!=20 ||
                Marshal.SizeOf(typeof(IoStatusBlock))!=16 ||
                GetProcAddress(GetModuleHandleW("ntdll.dll"),"NtSetInformationFile")==IntPtr.Zero)
                throw new InvalidOperationException("DIRECTORY_CAPABILITY_UNAVAILABLE");
        }
        static void Held(DirectoryLease lease) {
            if(lease==null || lease.Handle.IsClosed || lease.Handle.IsInvalid) throw new InvalidOperationException("DIRECTORY_HANDLE_CLOSED");
        }
        static string Full(string path) {
            string p=System.IO.Path.GetFullPath(path).TrimEnd('\\');
            if(!System.IO.Path.IsPathRooted(p) || p.Length<3 || p[1]!=':') throw new InvalidOperationException("LOCAL_DIRECTORY_REQUIRED");
            return p;
        }
        public static string CurrentPath(DirectoryLease lease) {
            Held(lease); var text=new StringBuilder(32768);
            uint size=GetFinalPathNameByHandleW(lease.Handle,text,(uint)text.Capacity,0);
            if(size==0 || size>=text.Capacity) throw new Win32Exception(Marshal.GetLastWin32Error());
            string p=text.ToString(); if(p.StartsWith("\\\\?\\")) p=p.Substring(4);
            return p.TrimEnd('\\');
        }
        public static DirectoryLease Open(string path, string role) {
            Capability(); string p=Full(path);
            uint access=0x00120080, share=7;
            if(role=="Source") { access|=0x00010000; share=1; }
            else if(role=="Parent") { access|=0x20; share=3; }
            else if(role!="Read") throw new ArgumentException("DIRECTORY_ROLE_INVALID");
            var h=CreateFileW(p,access,share,IntPtr.Zero,3,0x02200000,IntPtr.Zero);
            if(h.IsInvalid) { int error=Marshal.GetLastWin32Error(); h.Dispose(); throw new Win32Exception(error); }
            var lease=new DirectoryLease(h,p,role);
            try {
                Identity(lease);
                if(!String.Equals(CurrentPath(lease),p,StringComparison.OrdinalIgnoreCase)) throw new InvalidOperationException("DIRECTORY_PATH_CHANGED");
                var fs=new StringBuilder(32); var volume=new StringBuilder(256); uint serial,maxName,flags;
                if(!GetVolumeInformationByHandleW(h,volume,(uint)volume.Capacity,out serial,out maxName,out flags,fs,(uint)fs.Capacity)) throw new Win32Exception(Marshal.GetLastWin32Error());
                if(fs.ToString()!="NTFS" || (flags&8)==0) throw new InvalidOperationException("DIRECTORY_FILESYSTEM_UNSUPPORTED");
                return lease;
            } catch { lease.Dispose(); throw; }
        }
        public static DirectoryIdentity Identity(DirectoryLease lease) {
            Held(lease); FileInfo basic; FileIdInfo id;
            if(!GetFileInformationByHandle(lease.Handle,out basic) || !GetFileInformationByHandleEx(lease.Handle,18,out id,(uint)Marshal.SizeOf(typeof(FileIdInfo)))) throw new Win32Exception(Marshal.GetLastWin32Error());
            if((basic.Attributes&16)==0 || (basic.Attributes&1024)!=0) throw new InvalidOperationException("DIRECTORY_REPARSE_OR_TYPE_INVALID");
            long created=((long)basic.Created.dwHighDateTime<<32)|(uint)basic.Created.dwLowDateTime;
            return new DirectoryIdentity { VolumeSerial=id.VolumeSerial.ToString("x16"),FileId=BitConverter.ToString(id.Id).Replace("-","").ToLowerInvariant(),CreatedTicks=DateTime.FromFileTimeUtc(created).Ticks.ToString() };
        }
        public static byte[] Security(DirectoryLease lease) {
            Held(lease); IntPtr owner,group,dacl,sacl,descriptor;
            uint error=GetSecurityInfo(lease.Handle,1,5,out owner,out group,out dacl,out sacl,out descriptor);
            if(error!=0) throw new Win32Exception((int)error);
            try { byte[] bytes=new byte[GetSecurityDescriptorLength(descriptor)]; Marshal.Copy(descriptor,bytes,0,bytes.Length); return bytes; }
            finally { LocalFree(descriptor); }
        }
        public static void Create(DirectoryLease parent, string leaf, byte[] descriptor) {
            Held(parent); Leaf(leaf);
            Identity(parent);
            if((parent.Role!="Parent" && parent.Role!="Source") || !String.Equals(CurrentPath(parent),parent.Path,StringComparison.OrdinalIgnoreCase)) throw new InvalidOperationException("DIRECTORY_PARENT_CHANGED");
            var pin=GCHandle.Alloc(descriptor,GCHandleType.Pinned);
            try {
                var sa=new SecurityAttributes { Length=Marshal.SizeOf(typeof(SecurityAttributes)),Descriptor=pin.AddrOfPinnedObject() };
                if(!CreateDirectoryW(System.IO.Path.Combine(parent.Path,leaf),ref sa)) throw new Win32Exception(Marshal.GetLastWin32Error());
            } finally { pin.Free(); }
        }
        static void Leaf(string leaf) {
            if(String.IsNullOrEmpty(leaf) || leaf=="." || leaf==".." || leaf.EndsWith(".") || leaf.EndsWith(" ") || leaf.IndexOfAny(System.IO.Path.GetInvalidFileNameChars())>=0)
                throw new InvalidOperationException("DIRECTORY_FIXED_LEAF_REQUIRED");
            new UnicodeEncoding(false,false,true).GetBytes(leaf);
        }
        public static DirectoryPublishResult Publish(DirectoryLease source, DirectoryLease parent, string leaf) {
            Held(source); Held(parent); Leaf(leaf);
            if(source.Role!="Source" || parent.Role!="Parent") throw new InvalidOperationException("DIRECTORY_ROLE_INVALID");
            if(!String.Equals(CurrentPath(source),source.Path,StringComparison.OrdinalIgnoreCase) || !String.Equals(CurrentPath(parent),parent.Path,StringComparison.OrdinalIgnoreCase)) throw new InvalidOperationException("DIRECTORY_PATH_CHANGED");
            if(Identity(source).VolumeSerial!=Identity(parent).VolumeSerial) throw new InvalidOperationException("DIRECTORY_CROSS_VOLUME");
            byte[] name=Encoding.Unicode.GetBytes(leaf); int size=Marshal.SizeOf(typeof(RenameInfo))+name.Length;
            IntPtr buffer=Marshal.AllocHGlobal(size);
            bool parentReference=false;
            try {
                parent.Handle.DangerousAddRef(ref parentReference);
                Marshal.Copy(new byte[size],0,buffer,size);
                Marshal.WriteIntPtr(buffer,8,parent.Handle.DangerousGetHandle());
                Marshal.WriteInt32(buffer,16,name.Length); Marshal.Copy(name,0,IntPtr.Add(buffer,20),name.Length);
                IoStatusBlock io; int status=NtSetInformationFile(source.Handle,out io,buffer,(uint)size,10);
                GC.KeepAlive(parent); GC.KeepAlive(source);
                int completion=unchecked((int)io.Status.ToInt64());
                return new DirectoryPublishResult {Ok=status==0 && completion==0,NtStatus=status,IoStatus=completion,Win32Error=RtlNtStatusToDosError(status)};
            } finally { if(parentReference) parent.Handle.DangerousRelease(); Marshal.FreeHGlobal(buffer); }
        }
    }
}
'@
    }
    [QTrade.InitialDirectory]::Capability()
}

function Open-QtDirectoryHandle {
    [CmdletBinding()] param([Parameter(Mandatory)][string] $Path, [ValidateSet('Source','Parent','Read')][string] $Role = 'Read')
    Initialize-QtDirectoryNative
    return [QTrade.InitialDirectory]::Open($Path, $Role)
}
function Get-QtDirectoryIdentity {
    param([Parameter(Mandatory)] $Handle)
    return [QTrade.InitialDirectory]::Identity($Handle)
}
function Get-QtDirectoryHandleAcl {
    param([Parameter(Mandatory)] $Handle)
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetSecurityDescriptorBinaryForm([QTrade.InitialDirectory]::Security($Handle))
    return $acl
}
function Test-QtPublishParentAcl {
    [CmdletBinding()]
    param([Parameter(Mandatory)][AllowNull()] $Acl)
    $result = [pscustomobject]@{ Ok=$false; Reason='PUBLISH_PARENT_ACL_INVALID' }
    try {
        if ($null -eq $Acl) { return $result }
        $raw = [Security.AccessControl.RawSecurityDescriptor]::new($Acl.GetSecurityDescriptorBinaryForm(), 0)
        $trusted = @('S-1-5-18','S-1-5-32-544')
        if ($null -eq $raw.Owner -or $raw.Owner.Value -notin $trusted) { $result.Reason='PUBLISH_PARENT_OWNER_UNTRUSTED'; return $result }
        if (($raw.ControlFlags -band [Security.AccessControl.ControlFlags]::DiscretionaryAclProtected) -eq 0 -or
            ($raw.ControlFlags -band [Security.AccessControl.ControlFlags]::DiscretionaryAclPresent) -eq 0 -or
            $null -eq $raw.DiscretionaryAcl) { return $result }
        $full = [long]2032127
        $grants = @{'S-1-5-18'=[long]0; 'S-1-5-32-544'=[long]0}
        foreach ($ace in $raw.DiscretionaryAcl) {
            if ($ace -isnot [Security.AccessControl.CommonAce] -or $ace.IsCallback -or
                $ace.AceQualifier -notin @([Security.AccessControl.AceQualifier]::AccessAllowed,[Security.AccessControl.AceQualifier]::AccessDenied) -or
                ([int]$ace.AceFlags -band (-bnot 31)) -ne 0) { $result.Reason='PUBLISH_PARENT_ACE_UNSUPPORTED'; return $result }
            # Preserve unsigned generic bits when the managed access mask is signed.
            $mask = [long]$ace.AccessMask -band [long]4294967295
            $rights = $mask -band [long]268435455
            if ($mask -band [long]2147483648) { $rights = $rights -bor [long]0x120089 }
            if ($mask -band [long]1073741824) { $rights = $rights -bor [long]0x120116 }
            if ($mask -band [long]536870912) { $rights = $rights -bor [long]0x1200a0 }
            if ($mask -band [long]268435456) { $rights = $rights -bor $full }
            if (($rights -band (-bnot $full)) -ne 0) { $result.Reason='PUBLISH_PARENT_RIGHTS_UNKNOWN'; return $result }
            # Inherited effective ACEs still count. Inherit-only ACEs do not
            # authorize access to this directory; the new root has its own DACL.
            if (([int]$ace.AceFlags -band [int][Security.AccessControl.AceFlags]::InheritOnly) -ne 0) { continue }
            # A safety predicate is not a token membership evaluator. Do not
            # infer trusted effective FullControl across any effective Deny.
            if ($ace.AceQualifier -eq [Security.AccessControl.AceQualifier]::AccessDenied) { $result.Reason='PUBLISH_PARENT_EFFECTIVE_DENY'; return $result }
            $sid = $ace.SecurityIdentifier.Value
            if ($sid -in $trusted) { $grants[$sid] = $grants[$sid] -bor $rights }
            elseif (($rights -band [long]0xD0040) -ne 0) { $result.Reason='PUBLISH_PARENT_REPLACEMENT_RIGHTS'; return $result }
        }
        foreach ($sid in $trusted) {
            if (($grants[$sid] -band $full) -ne $full) { $result.Reason='PUBLISH_PARENT_TRUSTED_RIGHTS_MISSING'; return $result }
        }
        $result.Ok=$true; $result.Reason=''
    } catch { $result.Ok=$false; $result.Reason='PUBLISH_PARENT_ACL_INVALID' }
    return $result
}
function New-QtSecureDirectory {
    param([Parameter(Mandatory)] $ParentHandle, [Parameter(Mandatory)][string] $Leaf)
    Initialize-QtDirectoryNative
    if (-not (Test-QtAdmin)) { throw 'DIRECTORY_CREATE_REQUIRES_ADMIN' }
    if (-not (Test-QtInstallRootAcl -Acl (Get-QtDirectoryHandleAcl -Handle $ParentHandle)).Ok) { throw 'DIRECTORY_PARENT_ACL_FAILED' }
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($spec in Get-QtInstallRootAclSpec) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new([Security.Principal.SecurityIdentifier]::new($spec.Sid),
            $spec.Rights, [Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit',
            [Security.AccessControl.PropagationFlags]::None, [Security.AccessControl.AccessControlType]::Allow))
    }
    [QTrade.InitialDirectory]::Create($ParentHandle, $Leaf, $acl.GetSecurityDescriptorBinaryForm())
    return (Open-QtDirectoryHandle -Path (Join-Path $ParentHandle.Path $Leaf) -Role Source)
}
function Invoke-QtDirectoryPublish {
    param([Parameter(Mandatory)] $SourceHandle, [Parameter(Mandatory)] $ParentHandle, [Parameter(Mandatory)][string] $Leaf)
    return [QTrade.InitialDirectory]::Publish($SourceHandle, $ParentHandle, $Leaf)
}

Export-ModuleMember -Function Initialize-QtDirectoryNative, Open-QtDirectoryHandle, Get-QtDirectoryIdentity,
    Get-QtDirectoryHandleAcl, Test-QtPublishParentAcl, New-QtSecureDirectory, Invoke-QtDirectoryPublish
