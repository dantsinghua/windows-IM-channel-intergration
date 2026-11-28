function JsonInt(const Json, Key: String; const Default: Integer): Integer;
var
  P, Q: Integer;
  Pat, S: String;
begin
  Result := Default;
  Pat := '"' + Key + '":';
  P := Pos(Pat, Json);
  if P = 0 then Exit;
  P := P + Length(Pat);
  Q := P;
  while (Q <= Length(Json)) and (Pos(Json[Q], '-0123456789') > 0) do Q := Q + 1;
  S := Copy(Json, P, Q - P);
  if S <> '' then Result := StrToIntDef(S, Default);
end;

function JsonBool(const Json, Key: String): Boolean;
begin
  Result := Pos('"' + Key + '":true', Json) > 0;
end;

function JsonQuoted(const Value: String): String;
var
  I, Code: Integer;
  Hex: String;
begin
  Hex := '0123456789abcdef';
  Result := '"';
  for I := 1 to Length(Value) do begin
    Code := Ord(Value[I]);
    if Value[I] = '"' then Result := Result + '\"'
    else if Value[I] = '\' then Result := Result + '\\'
    else if (Code < 32) or (Code > 126) then
      Result := Result + '\u' + Hex[(Code div 4096) + 1] +
        Hex[((Code div 256) mod 16) + 1] + Hex[((Code div 16) mod 16) + 1] + Hex[(Code mod 16) + 1]
    else Result := Result + Value[I];
  end;
  Result := Result + '"';
end;

function ReadLastLine(const FileName: String): String;
var
  Lines: TArrayOfString;
  I: Integer;
begin
  Result := '';
  if not LoadStringsFromFile(FileName, Lines) then Exit;
  for I := GetArrayLength(Lines) - 1 downto 0 do
    if Trim(Lines[I]) <> '' then
    begin
      Result := Trim(Lines[I]);
      Exit;
    end;
end;
