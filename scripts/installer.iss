#ifndef AppVersion
  #define AppVersion "0.2.1"
#endif

[Setup]
AppId={{8D6B4F41-6C74-4D3E-9A1D-2B4C6D8E0F12}
AppName=ShetabPy CLI
AppVersion={#AppVersion}
AppPublisher=Desi Script
AppPublisherURL=https://github.com/shadmanhere/ShetabPy
DefaultDirName={localappdata}\ShetabPy
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ChangesEnvironment=yes
OutputDir=..\dist
OutputBaseFilename=shetabpy-{#AppVersion}-setup
Compression=lzma2
SolidCompression=yes

[Files]
Source: "..\dist\shetabpy-windows-x86_64.exe"; DestDir: "{app}\bin"; DestName: "shetabpy.exe"; Flags: ignoreversion

[Registry]
Root: HKCU; Subkey: "Environment"; ValueType: expandsz; ValueName: "Path"; ValueData: "{olddata};{app}\bin"; Check: NeedsAddPath(ExpandConstant('{app}\bin'))

[Code]
function NeedsAddPath(Param: string): boolean;
var
  OrigPath: string;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', OrigPath) then
  begin
    Result := True;
    exit;
  end;
  Result := Pos(';' + Lowercase(Param) + ';', ';' + Lowercase(OrigPath) + ';') = 0;
end;
