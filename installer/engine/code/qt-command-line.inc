function GetSwitchValue(const Prefix: String; const Default: String): String;
var
  I: Integer;
  S: String;
begin
  Result := Default;
  for I := 1 to ParamCount do
  begin
    S := ParamStr(I);
    if (Length(S) >= Length(Prefix)) and
       (CompareText(Copy(S, 1, Length(Prefix)), Prefix) = 0) then
    begin
      Result := Copy(S, Length(Prefix) + 1, Length(S));
      Exit;
    end;
  end;
end;

function GetSwitchBool(const Prefix: String; const Default: Boolean): Boolean;
var
  V: String;
begin
  if Default then V := GetSwitchValue(Prefix, '1') else V := GetSwitchValue(Prefix, '0');
  Result := (V = '1') or (CompareText(V, 'true') = 0) or (CompareText(V, 'yes') = 0);
end;

function GetPairedArgValue(const Name: String): String;
var
  I: Integer;
begin
  Result := '';
  for I := 1 to ParamCount - 1 do
    if CompareText(ParamStr(I), Name) = 0 then
    begin
      Result := ParamStr(I + 1);
      Exit;
    end;
end;

function IsSilentRun(): Boolean;
begin
  Result := WizardSilent();
end;
