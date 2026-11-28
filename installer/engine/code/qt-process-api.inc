type
  TQtStartupInfo = record
    cb: Cardinal;
    lpReserved, lpDesktop, lpTitle: Cardinal;
    dwX, dwY: Cardinal;
    dwXSize, dwYSize: Cardinal;
    dwXCountChars, dwYCountChars: Cardinal;
    dwFillAttribute: Cardinal;
    dwFlags: Cardinal;
    wShowWindow, cbReserved2: Word;
    lpReserved2: Cardinal;
    hStdInput, hStdOutput, hStdError: Cardinal;
  end;
  TQtProcessInfo = record
    hProcess, hThread: Cardinal;
    dwProcessId, dwThreadId: Cardinal;
  end;
  TQtMsg = record
    hwnd: Cardinal;
    message: Cardinal;
    wParam, lParam: Cardinal;
    time: Cardinal;
    ptX, ptY: Integer;
  end;

function CreateProcessW(lpApplicationName: Cardinal; lpCommandLine: String;
  lpProcessAttributes, lpThreadAttributes: Cardinal; bInheritHandles: Cardinal;
  dwCreationFlags: Cardinal; lpEnvironment: Cardinal; lpCurrentDirectory: Cardinal;
  var lpStartupInfo: TQtStartupInfo; var lpProcessInformation: TQtProcessInfo): Cardinal;
  external 'CreateProcessW@kernel32.dll stdcall';
function WaitForSingleObject(hHandle: Cardinal; dwMilliseconds: Cardinal): Cardinal;
  external 'WaitForSingleObject@kernel32.dll stdcall';
function GetExitCodeProcess(hProcess: Cardinal; var lpExitCode: Cardinal): Cardinal;
  external 'GetExitCodeProcess@kernel32.dll stdcall';
function TerminateProcess(hProcess: Cardinal; uExitCode: Cardinal): Cardinal;
  external 'TerminateProcess@kernel32.dll stdcall';
function CloseHandle(hObject: Cardinal): Cardinal;
  external 'CloseHandle@kernel32.dll stdcall';
function PeekMessageW(var lpMsg: TQtMsg; hWnd: Cardinal; wMsgFilterMin, wMsgFilterMax, wRemoveMsg: Cardinal): Cardinal;
  external 'PeekMessageW@user32.dll stdcall';
function TranslateMessage(var lpMsg: TQtMsg): Cardinal;
  external 'TranslateMessage@user32.dll stdcall';
function DispatchMessageW(var lpMsg: TQtMsg): Cardinal;
  external 'DispatchMessageW@user32.dll stdcall';
